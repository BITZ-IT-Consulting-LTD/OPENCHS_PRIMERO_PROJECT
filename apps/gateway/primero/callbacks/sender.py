"""Outbox sender for the status callback (System Design Document, section 6.4).

Delivery is at least once. Each outbox row is one status event; its Standard Webhooks `webhook-id`
is the event id and never changes between attempts (the receiver deduplicates on it), while
`webhook-timestamp` and the signature are fresh on every attempt. A row is claimed with a short
lease, so several senders never send the same row at once and a crashed sender's row is retried.

Failures back off exponentially with full jitter, capped. A failure also moves the client's other
due rows to the same time without using up their attempts, so a dead receiver is probed by one
row at a time instead of being hit by the whole backlog. A row is given up (`expired`) after
PRIMERO_CALLBACK_MAX_ATTEMPTS attempts or PRIMERO_CALLBACK_WINDOW_HOURS, and an alert is raised
for the client. The status stays available through the polling endpoints and the feed.
"""

import json
import logging
import random
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Now
from django.utils import timezone

from primero.alerts import raise_alert, resolve_alert
from primero.enums import CallbackStatus
from primero.models import CallbackAttempt, CallbackOutbox, ClientCredential
from primero.services.queries import callback_body

from . import transport
from .client_secrets import load_secret
from .signing import headers_for

log = logging.getLogger("primero.callbacks")


def alert_key(client_id) -> str:
    """Alert key for one client's failing callbacks, so each client's alert is raised and resolved on its own."""
    return f"callback_failed:{client_id}"


def backoff_seconds(attempt_no: int, cfg: dict | None = None, rng=random.uniform) -> float:
    """Full jitter: a random delay in [1, min(cap, base * 2^(attempt-1))] seconds."""
    cfg = cfg or settings.PRIMERO
    ceiling = min(cfg["CALLBACK_BACKOFF_CAP_SECONDS"], cfg["CALLBACK_BACKOFF_BASE_SECONDS"] * 2 ** (attempt_no - 1))
    return max(1.0, rng(0, ceiling))


def _lease_seconds(cfg: dict) -> float:
    return cfg["CALLBACK_CONNECT_TIMEOUT"] + 2 * cfg["CALLBACK_READ_TIMEOUT"] + 30


def claim_next(skip_clients=()) -> CallbackOutbox | None:
    """Claim the oldest due row: count the attempt and push `next_attempt_at` past the send time."""
    cfg = settings.PRIMERO
    lease = timedelta(seconds=_lease_seconds(cfg))
    candidates = CallbackOutbox.objects.filter(status=CallbackStatus.PENDING, next_attempt_at__lte=Now())
    if skip_clients:
        candidates = candidates.exclude(client_id__in=skip_clients)
    for row_id in candidates.order_by("id").values_list("id", flat=True)[:10]:
        claimed = CallbackOutbox.objects.filter(
            pk=row_id, status=CallbackStatus.PENDING, next_attempt_at__lte=Now()
        ).update(attempts=F("attempts") + 1, next_attempt_at=Now() + lease)
        if claimed:
            return CallbackOutbox.objects.select_related("client", "operation__referral").get(pk=row_id)
    return None


def _give_up(row: CallbackOutbox, reason: str) -> None:
    CallbackOutbox.objects.filter(pk=row.pk).update(status=CallbackStatus.EXPIRED, last_error=reason)
    log.warning("callback %s given up (%s)", row.event_id, reason)
    if row.client_id and reason != "disabled":
        raise_alert("callback_failed", alert_key(row.client_id))


def _record(row: CallbackOutbox, result: transport.SendResult, started: float) -> None:
    CallbackAttempt.objects.create(
        outbox=row,
        attempt_no=row.attempts,
        outcome=result.outcome,
        http_status=result.http_status,
        error_code=result.error_code,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


def _ensure_body(row: CallbackOutbox) -> bytes:
    """The body is rendered once, on the first attempt, then frozen: retries send the same bytes."""
    if not row.body:
        row.body = callback_body(row.event)
        CallbackOutbox.objects.filter(pk=row.pk).update(body=row.body)
    return json.dumps(row.body, sort_keys=True, separators=(",", ":")).encode()


def _enabled(client: ClientCredential | None) -> bool:
    return bool(client and client.callback_enabled and client.callback_url)


def deliver(row: CallbackOutbox, now=None, rng=random.uniform) -> str:
    """Send one claimed row and record the outcome. Returns delivered, retry or expired."""
    cfg = settings.PRIMERO
    now = now or timezone.now()
    client = row.client
    if not _enabled(client):
        _give_up(row, "disabled")
        return "expired"
    if now - row.created_at > timedelta(hours=cfg["CALLBACK_WINDOW_HOURS"]):
        _give_up(row, "window_elapsed")
        return "expired"
    secret = load_secret(client)
    if not secret:
        _give_up(row, "no_secret")
        return "expired"

    body = _ensure_body(row)
    headers = headers_for(secret, str(row.event.event_uid), body)
    started = time.monotonic()
    result = transport.post(
        client.callback_url,
        body,
        headers,
        policy=transport.Policy.from_settings(cfg),
        connect_timeout=cfg["CALLBACK_CONNECT_TIMEOUT"],
        read_timeout=cfg["CALLBACK_READ_TIMEOUT"],
        max_response_bytes=cfg["CALLBACK_MAX_RESPONSE_BYTES"],
        deadline_seconds=cfg["CALLBACK_CONNECT_TIMEOUT"] + 2 * cfg["CALLBACK_READ_TIMEOUT"],
    )
    _record(row, result, started)

    if result.outcome == "delivered":
        CallbackOutbox.objects.filter(pk=row.pk).update(
            status=CallbackStatus.DELIVERED, delivered_at=Now(), last_http_status=result.http_status, last_error=""
        )
        resolve_alert(alert_key(client.pk))
        return "delivered"

    error = result.error_code or result.outcome
    if row.attempts >= cfg["CALLBACK_MAX_ATTEMPTS"]:
        CallbackOutbox.objects.filter(pk=row.pk).update(last_http_status=result.http_status)
        _give_up(row, "max_attempts")
        return "expired"

    retry_at = now + timedelta(seconds=backoff_seconds(row.attempts, cfg, rng))
    with transaction.atomic():
        CallbackOutbox.objects.filter(pk=row.pk).update(
            next_attempt_at=retry_at, last_http_status=result.http_status, last_error=error
        )
        # One receiver, one probe: the client's other due rows wait for the same time, attempts untouched.
        CallbackOutbox.objects.filter(
            client_id=client.pk, status=CallbackStatus.PENDING, next_attempt_at__lte=retry_at
        ).exclude(pk=row.pk).update(next_attempt_at=retry_at)
    log.info("callback %s failed (%s), retry scheduled", row.event_id, error)
    return "retry"


def run_once(limit: int | None = None) -> dict:
    """Send due rows (oldest first) until none is due or `limit` is reached."""
    limit = limit or settings.PRIMERO["CALLBACK_BATCH"]
    counts = {"delivered": 0, "retry": 0, "expired": 0}
    failed_clients: set = set()
    for _ in range(limit):
        row = claim_next(failed_clients)
        if row is None:
            break
        outcome = deliver(row)
        counts[outcome] += 1
        if outcome != "delivered":
            failed_clients.add(row.client_id)
    return counts
