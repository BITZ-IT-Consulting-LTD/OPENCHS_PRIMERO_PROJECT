"""The `scheduler` service: periodic jobs that must run even when no worker is alive.

    manage.py primero_scheduler [--loop]

Every tick it runs, when due: the alert rules (PRIMERO_ALERT_EVAL_SECONDS, section 14.4), the
display-ID backfill (PRIMERO_DISPLAY_ID_BACKFILL_MINUTES, section 10.6; 0 disables), the case progress
poll (PRIMERO_PROGRESS_MINUTES, section 8.12; only when PRIMERO_PROGRESS_ENABLED is set, 0 disables)
and, once a day, the audit chain verification (`audit_chain_broken` alert). A `JobRun` row claims each job, so two
schedulers never run it at once. One failing job never stops the others.
The retention purge is not here: it needs the gateway_maint database role (see `deploy/maintenance.sh`).
"""

import logging
import signal
import time
from datetime import timedelta
from functools import partial

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from primero.alerts import evaluate_backend
from primero.audit.verify import verify_and_alert
from primero.connectors.primero.client import PrimeroClient
from primero.destinations import destination_key
from primero.models import JobRun, ReferenceConnection
from primero.services.display_ids import backfill_display_ids
from primero.services.openchs_reference import refresh
from primero.services.progress import poll_progress, poll_rest_progress, rest_destinations

log = logging.getLogger("primero.scheduler")
ALERTS_JOB = "scheduler_alerts"
BACKFILL_JOB = "display_id_backfill"
PROGRESS_JOB = "progress_poll"
AUDIT_JOB = "audit_chain_verify"
AUDIT_EVERY = timedelta(hours=24)
TICK_SECONDS = 10


def claim(job: str, every: timedelta) -> bool:
    """True for exactly one caller per interval."""
    now = timezone.now()
    JobRun.objects.get_or_create(job_name=job)
    return bool(
        JobRun.objects.filter(job_name=job)
        .filter(Q(last_started_at__isnull=True) | Q(last_started_at__lte=now - every))
        .update(last_started_at=now)
    )


def finish(job: str, outcome: str) -> None:
    JobRun.objects.filter(job_name=job).update(last_finished_at=timezone.now(), last_result=outcome[:200])


def run_alerts() -> str:
    result = evaluate_backend()
    return ", ".join(f"{k} {v}" for k, v in result.items())


def run_backfill() -> str:
    report = backfill_display_ids(PrimeroClient.from_settings())
    text = f"checked {report.checked}, filled {report.filled}, not yet assigned {report.not_yet_assigned}"
    return text + (f", stopped: {report.stopped}" if report.stopped else "")


def run_progress(destination=None) -> str:
    report = poll_rest_progress(destination) if destination else poll_progress(PrimeroClient.from_settings())
    text = (
        f"checked {report.checked}, changed {report.changed}, referral not found {report.referral_not_found}, "
        f"case missing {report.case_missing}"
    )
    return text + (f", stopped: {report.stopped}" if report.stopped else "")


def run_audit_verify() -> str:
    report = verify_and_alert()
    if report.ok:
        return f"ok, {report.events_checked} events"
    return f"broken at event {report.first_broken_id}"


def run_due_jobs() -> dict[str, str]:
    cfg = settings.PRIMERO
    # Alerts are always on: a dead worker cannot raise its own alert, and ALERT_EVAL_SECONDS=0 only
    # switches off the worker's copy of the evaluator.
    jobs = [(ALERTS_JOB, timedelta(seconds=max(cfg["ALERT_EVAL_SECONDS"], TICK_SECONDS)), run_alerts)]
    if cfg["DISPLAY_ID_BACKFILL_MINUTES"] > 0:
        jobs.append((BACKFILL_JOB, timedelta(minutes=cfg["DISPLAY_ID_BACKFILL_MINUTES"]), run_backfill))
    if cfg["PROGRESS_ENABLED"] and cfg["PROGRESS_MINUTES"] > 0:
        jobs.append((PROGRESS_JOB, timedelta(minutes=cfg["PROGRESS_MINUTES"]), run_progress))
    if cfg["PROGRESS_MINUTES"] > 0:
        for destination in rest_destinations():
            jobs.append(
                (
                    destination_key(PROGRESS_JOB, destination.pk),
                    timedelta(minutes=cfg["PROGRESS_MINUTES"]),
                    partial(run_progress, destination),
                )
            )
    jobs.append((AUDIT_JOB, AUDIT_EVERY, run_audit_verify))
    references = ReferenceConnection.objects.filter(
        enabled=True, source__is_active=True, source__revoked_at__isnull=True, refresh_minutes__gte=60
    )
    for connection in references:
        jobs.append(
            (
                f"reference_refresh:{connection.pk}",
                timedelta(minutes=connection.refresh_minutes),
                partial(refresh, connection),
            )
        )
    results = {}
    for name, every, fn in jobs:
        try:
            if not claim(name, every):
                continue
            outcome = fn()
        except Exception as exc:  # one failing job must not stop the others
            outcome = f"failed: {type(exc).__name__}"
            log.error("job %s failed (%s)", name, type(exc).__name__)
        finish(name, outcome)
        results[name] = outcome
    return results


def tick() -> dict[str, str]:
    """One pass. Drops a dead connection first (a database restart) and never lets an error end the loop."""
    close_old_connections()
    try:
        return run_due_jobs()
    except Exception as exc:
        log.error("scheduler pass failed (%s)", type(exc).__name__)
        return {}


class Command(BaseCommand):
    help = (
        "Run the alert evaluation, the display-ID backfill, the case progress poll (when enabled) and the daily "
        "audit verification on their intervals."
    )

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Keep running until stopped.")

    def handle(self, *args, loop=False, **opts):
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        while True:
            for name, outcome in tick().items():
                self.stdout.write(f"{name}: {outcome}")
            if not loop or stop:
                return
            for _ in range(TICK_SECONDS):
                if stop:
                    return
                time.sleep(1)
