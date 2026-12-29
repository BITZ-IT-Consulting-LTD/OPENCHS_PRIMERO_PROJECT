"""Alert evaluator (System Design Document, sections 8.11 and 14.4).

A periodic worker job. It opens and resolves the rule-based alerts that no other
code raises, resolves per-operation alerts once the operation has moved on, and
re-sends open alerts on the re-notify interval. Alerts carry counts, IDs and
codes only. Single runner: the `JobRun` row is claimed with a conditional update.

Rules not evaluated here: `operation_failed`, `needs_action` and `config_drift`
are raised where they happen; `backlog_draining` is raised by the outage recovery and
resolved when the drain finishes; `audit_chain_broken` is raised and resolved by the audit
verification (the daily scheduler job and `primero_check --audit`).
"""

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from primero.alerts import raise_alert, resolve_alert
from primero.enums import UNDELIVERED_STATUSES, OperationStatus
from primero.mapping import drift
from primero.models import Alert, CallbackOutbox, GatewayState, JobRun, Operation, Outage, WorkerHeartbeat
from primero.notify import notify_if_due

from . import circuit

log = logging.getLogger("primero.alert_eval")

JOB_NAME = "alert_eval"
# Open alerts the evaluator owns: it resolves them when the condition is gone.
RULE_PREFIXES = (
    "unresolved_stuck",
    "needs_action_backlog",
    "queue_stalled",
    "worker_down:",
    "auth_failure",
    "circuit_open:",
    "undelivered_aging:",
    "callback_backlog",
)
# Alerts raised per operation by the executors: resolved here when the operation has moved on.
PER_OPERATION = {"needs_action:": OperationStatus.NEEDS_ACTION, "failed:": OperationStatus.FAILED}
# Heartbeat rows of crashed workers are removed after this long (a clean stop deletes its own).
STALE_HEARTBEAT_PURGE = timedelta(hours=24)


def _circuit_value() -> dict:
    return GatewayState.objects.filter(key=circuit.KEY).values_list("value", flat=True).first() or {}


def desired_alerts(now) -> dict[str, tuple[str, int]]:
    """Every rule that currently holds: dedup key -> (kind, count). Reads only."""
    cfg = settings.PRIMERO
    out: dict[str, tuple[str, int]] = {}
    ops = Operation.objects

    cutoff = now - timedelta(minutes=cfg["UNRESOLVED_STUCK_MINUTES"])
    n = ops.filter(status=OperationStatus.UNRESOLVED, updated_at__lte=cutoff).count()
    if n:
        out["unresolved_stuck"] = ("unresolved_stuck", n)

    cutoff = now - timedelta(hours=cfg["NEEDS_ACTION_BACKLOG_HOURS"])
    n = ops.filter(status=OperationStatus.NEEDS_ACTION, updated_at__lte=cutoff).count()
    if n:
        out["needs_action_backlog"] = ("needs_action_backlog", n)

    state = _circuit_value()
    state_name = state.get("state", circuit.CLOSED)
    if state_name == circuit.CLOSED and not drift.sending_blocked():
        cutoff = now - timedelta(minutes=cfg["QUEUE_STALLED_MINUTES"])
        n = ops.filter(status__in=("queued", "retry_wait"), next_attempt_at__lte=cutoff).count()
        if n:
            out["queue_stalled"] = ("queue_stalled", n)

    stale = now - timedelta(seconds=cfg["HEARTBEAT_STALE_SECONDS"])
    for worker_id in WorkerHeartbeat.objects.filter(last_seen_at__lt=stale).values_list("worker_id", flat=True):
        out[f"worker_down:{worker_id}"[:120]] = ("worker_down", 1)

    if state_name != circuit.CLOSED:
        if state.get("reason") == "auth":
            out["auth_failure"] = ("auth_failure", 1)
        outage = Outage.objects.filter(closed_at__isnull=True).order_by("-opened_at").first()
        if outage:
            for hours in cfg["CIRCUIT_ESCALATE_HOURS"]:
                if now - outage.opened_at >= timedelta(hours=hours):
                    out[f"circuit_open:{hours}h"] = ("circuit_open", 1)

    for days in cfg["UNDELIVERED_ALERT_DAYS"]:
        n = ops.filter(status__in=UNDELIVERED_STATUSES, created_at__lte=now - timedelta(days=days)).count()
        if n:
            out[f"undelivered_aging:{days}d"] = ("undelivered_aging", n)

    cutoff = now - timedelta(minutes=cfg["CALLBACK_BACKLOG_MINUTES"])
    n = CallbackOutbox.objects.filter(status="pending", created_at__lte=cutoff).count()
    if n:
        out["callback_backlog"] = ("callback_backlog", n)
    return out


def _resolve_finished_operation_alerts() -> None:
    for prefix, status in PER_OPERATION.items():
        for alert in Alert.objects.filter(dedup_key__startswith=prefix, resolved_at__isnull=True):
            try:
                op_id = uuid.UUID(alert.dedup_key[len(prefix) :])
            except ValueError:
                continue
            if not Operation.objects.filter(pk=op_id, status=status).exists():
                resolve_alert(alert.dedup_key)


def evaluate(now=None) -> dict:
    """Apply every rule once. Returns counts for the job log."""
    now = now or timezone.now()
    desired = desired_alerts(now)
    open_keys = set(Alert.objects.filter(resolved_at__isnull=True).values_list("dedup_key", flat=True))
    opened = resolved = 0
    for key, (kind, _count) in desired.items():
        if key not in open_keys:
            raise_alert(kind, key)
            opened += 1
    for key in open_keys:
        if key.startswith(RULE_PREFIXES) and key not in desired:
            resolve_alert(key)
            resolved += 1
    _resolve_finished_operation_alerts()
    WorkerHeartbeat.objects.filter(last_seen_at__lt=now - STALE_HEARTBEAT_PURGE).delete()
    notified = sum(notify_if_due(a, now) for a in Alert.objects.filter(resolved_at__isnull=True))
    return {"opened": opened, "resolved": resolved, "notified": notified}


def run_if_due() -> dict | None:
    """Worker job: run every PRIMERO_ALERT_EVAL_SECONDS; only one worker runs it."""
    seconds = settings.PRIMERO["ALERT_EVAL_SECONDS"]
    if seconds <= 0:
        return None
    now = timezone.now()
    JobRun.objects.get_or_create(job_name=JOB_NAME)
    claimed = (
        JobRun.objects.filter(job_name=JOB_NAME)
        .filter(Q(last_started_at__isnull=True) | Q(last_started_at__lte=now - timedelta(seconds=seconds)))
        .update(last_started_at=now)
    )
    if not claimed:
        return None
    try:
        result = evaluate(now)
        outcome = ", ".join(f"{k} {v}" for k, v in result.items())
    except Exception as exc:  # the worker must keep delivering when alerting breaks
        result, outcome = None, f"failed: {type(exc).__name__}"
        log.error("alert evaluation failed (%s)", type(exc).__name__)
    JobRun.objects.filter(job_name=JOB_NAME).update(last_finished_at=timezone.now(), last_result=outcome[:200])
    return result
