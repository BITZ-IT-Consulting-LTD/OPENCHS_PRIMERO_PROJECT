"""Alert notifications (System Design Document, section 14.4).

An open alert is sent to every configured channel when it opens and again each
PRIMERO_ALERT_RENOTIFY_MINUTES while it stays open. Channels: e-mail and a signed
webhook. Messages carry counts, IDs and codes only, never case content.

Sending never raises into the caller. A failure logs the error class and leaves
`last_notified_at` unset, so the next evaluation tries again.
"""

import hashlib
import hmac
import json
import logging
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from primero.models import Alert

log = logging.getLogger("primero.notify")

SIGNATURE_HEADER = "X-Gateway-Signature"
USER_AGENT = "openchs-primero-gateway/0.1"
# Alerts that are only worth a message once they have stayed open this long (settings key).
NOTIFY_AFTER = {"circuit_open": "CIRCUIT_ALERT_MINUTES"}


def channels_configured() -> bool:
    """True when at least one channel (e-mail or webhook) is configured."""
    cfg = settings.PRIMERO
    return bool(cfg["ALERT_EMAILS"] or cfg["ALERT_WEBHOOK_URL"])


def environment_name() -> str:
    """Environment label for alert messages; `gateway` when none is configured."""
    return settings.PRIMERO["ALERT_ENVIRONMENT"] or "gateway"


def admin_link() -> str:
    """Link to the alert list in the admin, or an empty string when no admin URL is configured."""
    base = settings.PRIMERO["ALERT_ADMIN_URL"]
    if not base:
        return ""
    try:
        return base + reverse("admin:primero_alert_changelist")
    except NoReverseMatch:
        return base + "/admin/"


def message_data(alert: Alert, event: str = "opened") -> dict:
    """The alert message fields: event, kind, key, counts, time, environment and admin link only.

    `event` is `opened` (also for a re-notification of an alert that is still open) or `resolved`.
    """
    return {
        "event": event,
        "kind": alert.kind,
        "dedup_key": alert.dedup_key,
        "occurrences": alert.occurrences,
        "opened_at": alert.opened_at.isoformat(),
        "resolved_at": alert.resolved_at.isoformat() if alert.resolved_at else None,
        "environment": environment_name(),
        "admin_url": admin_link(),
    }


def format_text(data: dict) -> tuple[str, str]:
    """E-mail subject and plain-text body for an alert message."""
    resolved = data.get("event") == "resolved"
    heading = "Resolved" if resolved else "Alert"
    subject = f"[{data['environment']}] {heading}: {data['kind']}"
    lines = [
        f"{heading}: {data['kind']}",
        f"Key: {data['dedup_key']}",
        f"Occurrences: {data['occurrences']}",
        f"Opened: {data['opened_at']}",
        f"Environment: {data['environment']}",
    ]
    if data.get("reason"):
        lines.append(f"Reason: {data['reason']}")
    if resolved and data.get("resolved_at"):
        lines.insert(4, f"Resolved: {data['resolved_at']}")
    if data["admin_url"]:
        lines.append(f"Admin: {data['admin_url']}")
    return subject, "\n".join(lines) + "\n"


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """Same format as the status callback (section 6.4): t=<unix>,v1=<hex HMAC-SHA256(t.body)>."""
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _send_email(data: dict) -> None:
    subject, body = format_text(data)
    send_mail(subject, body, None, settings.PRIMERO["ALERT_EMAILS"], fail_silently=False)


def _send_webhook(data: dict) -> None:
    cfg = settings.PRIMERO
    body = json.dumps(data, sort_keys=True).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if cfg["ALERT_WEBHOOK_SECRET"]:
        headers[SIGNATURE_HEADER] = sign(cfg["ALERT_WEBHOOK_SECRET"], int(time.time()), body)
    response = requests.post(
        cfg["ALERT_WEBHOOK_URL"],
        data=body,
        headers=headers,
        timeout=cfg["ALERT_WEBHOOK_TIMEOUT"],
        verify=True,
        allow_redirects=False,
    )
    response.raise_for_status()


def send_alert(alert: Alert, event: str = "opened") -> bool:
    """Send to every configured channel. True when at least one channel accepted it."""
    return deliver(message_data(alert, event), alert.kind)


def deliver(data: dict, label: str) -> bool:
    """Send one message to every configured channel; never raises. True when a channel accepted it.

    `label` names the alert in the log line. Shared by the alert evaluator and the watchdog
    command (`primero_watchdog`), which has no alert row because the gateway itself is down.
    """
    cfg = settings.PRIMERO
    sent = False
    for name, enabled, send in (
        ("email", cfg["ALERT_EMAILS"], _send_email),
        ("webhook", cfg["ALERT_WEBHOOK_URL"], _send_webhook),
    ):
        if not enabled:
            continue
        try:
            send(data)
            sent = True
        except Exception as exc:  # never break the caller; the class only, the message may hold a URL
            log.warning("alert %s: %s notification failed (%s)", label, name, type(exc).__name__)
    return sent


def _delay(alert: Alert) -> timedelta:
    key = NOTIFY_AFTER.get(alert.kind)
    return timedelta(minutes=settings.PRIMERO[key]) if key and ":" not in alert.dedup_key else timedelta(0)


def notify_if_due(alert: Alert, now=None) -> bool:
    """Notify when the alert has never been sent or the re-notify interval has passed."""
    try:
        if not channels_configured():
            return False
        now = now or timezone.now()
        delay = _delay(alert)
        if alert.resolved_at is not None or (delay and now - alert.opened_at < delay):
            return False
        cutoff = now - timedelta(minutes=settings.PRIMERO["ALERT_RENOTIFY_MINUTES"])
        previous = alert.last_notified_at
        # Claim first so two workers do not both send; undo when nothing got through.
        claimed = (
            Alert.objects.filter(pk=alert.pk, resolved_at__isnull=True)
            .filter(**({"last_notified_at__lte": cutoff} if previous else {"last_notified_at__isnull": True}))
            .update(last_notified_at=now)
        )
        if not claimed:
            return False
        alert.refresh_from_db()
        if send_alert(alert):
            return True
        Alert.objects.filter(pk=alert.pk).update(last_notified_at=previous)
        return False
    except Exception as exc:
        log.warning("alert notification failed (%s)", type(exc).__name__)
        return False


def notify_opened(alert_id: int) -> None:
    """Called when an alert opens; runs after the surrounding transaction commits."""

    def run():
        alert = Alert.objects.filter(pk=alert_id).first()
        if alert:
            notify_if_due(alert)

    try:
        transaction.on_commit(run)
    except Exception as exc:
        log.warning("alert notification failed (%s)", type(exc).__name__)


def notify_resolved(alert_id: int) -> None:
    """Tell the recipients an alert they were sent has cleared; runs after the surrounding transaction commits.

    Only alerts that were actually notified are announced (a blip that never reached anyone stays
    silent), and only when PRIMERO_ALERT_NOTIFY_RESOLVED is on.
    """

    def run():
        try:
            if not (channels_configured() and settings.PRIMERO["ALERT_NOTIFY_RESOLVED"]):
                return
            alert = Alert.objects.filter(pk=alert_id, resolved_at__isnull=False, last_notified_at__isnull=False).first()
            if alert:
                send_alert(alert, "resolved")
        except Exception as exc:
            log.warning("alert resolution notification failed (%s)", type(exc).__name__)

    try:
        transaction.on_commit(run)
    except Exception as exc:
        log.warning("alert resolution notification failed (%s)", type(exc).__name__)
