"""Open and resolve de-duplicated alerts (System Design Document, section 14.4).

A new alert is sent to the notification channels (`primero/notify.py`); the
evaluator re-sends open alerts on the re-notify interval.
"""

import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Now

from primero.models import Alert
from primero.notify import notify_opened, notify_resolved

log = logging.getLogger("primero.alerts")


def raise_alert(kind: str, dedup_key: str) -> None:
    """Open an alert, or count one more occurrence if one is already open under `dedup_key`.

    Only the open that creates the row sends a notification; a concurrent open that loses the unique
    constraint race counts an occurrence instead.
    """
    updated = Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).update(
        occurrences=F("occurrences") + 1
    )
    if updated:
        return
    try:
        with transaction.atomic():
            alert = Alert.objects.create(kind=kind, dedup_key=dedup_key)
    except IntegrityError:  # opened concurrently by another worker
        Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).update(occurrences=F("occurrences") + 1)
        return
    log.warning("alert opened: %s (%s)", kind, dedup_key)
    notify_opened(alert.pk)


def resolve_alert(dedup_key: str) -> None:
    """Resolve the open alert under `dedup_key`, if there is one."""
    alert_id = Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).values_list("pk", flat=True).first()
    if alert_id is None:
        return
    if Alert.objects.filter(pk=alert_id, resolved_at__isnull=True).update(resolved_at=Now()):
        log.info("alert resolved: %s", dedup_key)
        notify_resolved(alert_id)


WORKER_ABSENT_KEY = "worker_absent"
# Alerts raised on a count of audit events: opened by the request path, resolved here when the burst is over.
AUDIT_BURST_ALERTS = {"client_auth_failures": "auth_failed", "admin_login_failures": "admin_login_failed"}


def evaluate_backend(now=None) -> dict:
    """Evaluate the alert rules from outside the worker (the `primero_alerts` command, run by a scheduler).

    A dead worker cannot raise its own alert, so this path also opens `worker_absent` when no
    worker heartbeat is fresh, and resolves the authentication-failure alerts once the burst is over.
    """
    from datetime import timedelta

    from django.conf import settings
    from django.utils import timezone

    from primero.models import WorkerHeartbeat
    from primero.worker import alert_eval

    now = now or timezone.now()
    result = alert_eval.evaluate(now)
    cfg = settings.PRIMERO
    fresh = WorkerHeartbeat.objects.filter(last_seen_at__gte=now - timedelta(seconds=cfg["HEARTBEAT_STALE_SECONDS"]))
    if fresh.exists():
        resolve_alert(WORKER_ABSENT_KEY)
    else:
        raise_alert("worker_down", WORKER_ABSENT_KEY)
    window_start = now - timedelta(minutes=cfg["AUTH_FAIL_WINDOW_MINUTES"])
    for key, event_type in AUDIT_BURST_ALERTS.items():
        n = failure_count(event_type, window_start)
        if n >= cfg["AUTH_FAIL_ALERT_THRESHOLD"]:
            raise_alert(key_kind(key), key)
        else:
            resolve_alert(key)
    return result


def key_kind(key: str) -> str:
    """The alert kind for an audit-burst alert key."""
    return {"client_auth_failures": "auth_failures", "admin_login_failures": "admin_login"}[key]


def failure_count(event_type: str, since) -> int:
    """Failures since `since`. Audit rows are aggregated (each carries a running count per source), so
    the total is the highest count of each source, not the number of rows."""
    from primero.models import AuditEvent

    highest: dict[str, int] = {}
    rows = AuditEvent.objects.filter(event_type=event_type, occurred_at__gte=since).values_list("actor_id", "data")
    for actor, data in rows:
        highest[actor] = max(highest.get(actor, 0), int(data.get("count", 1)))
    return sum(highest.values())
