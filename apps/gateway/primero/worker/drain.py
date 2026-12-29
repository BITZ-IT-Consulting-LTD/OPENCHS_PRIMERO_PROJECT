"""Backlog drain rate after an outage (System Design Document, section 10.6).

When the circuit closes after an outage, the queue is delivered at no more than
`PRIMERO_DRAIN_RATE_PER_MINUTE` operations per minute across all workers, so a recovering
Primero is not flooded. The limit is a token bucket in the `primero_gateway_state` row `drain`
(one token, refilled continuously on the database clock), taken with a row lock so several
workers share it. Operations of an emergency referral never wait for a token.

The drain ends when no operation is due; later work is sent at the normal rate. A rate of 0
turns the limit off.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils.dateparse import parse_datetime

from primero.alerts import resolve_alert
from primero.destinations import LEGACY_DESTINATION, destination_filter, destination_key
from primero.models import GatewayState, Operation

from .reconcile import claimable_statuses

log = logging.getLogger("primero.worker")

KEY = "drain"
CAPACITY = 1.0  # one token: the spacing is smooth, never a burst


def rate_per_minute() -> int:
    """The configured drain limit in operations per minute; 0 or less turns the limit off."""
    return int(settings.PRIMERO["DRAIN_RATE_PER_MINUTE"])


def _now():
    from .circuit import _db_now

    return _db_now()


def start(destination_id=LEGACY_DESTINATION) -> None:
    """Called when the circuit closes after an outage (inside the closing transaction)."""
    if rate_per_minute() <= 0:
        return
    GatewayState.objects.update_or_create(
        key=destination_key(KEY, destination_id),
        defaults={"value": {"active": True, "tokens": CAPACITY, "refilled_at": _now().isoformat()}},
    )
    log.info("backlog drain started at %d operations per minute", rate_per_minute())


def active(destination_id=LEGACY_DESTINATION) -> bool:
    """True while a drain is under way for the destination and the limit is switched on."""
    row = GatewayState.objects.filter(key=destination_key(KEY, destination_id)).first()
    return bool(row and row.value.get("active")) and rate_per_minute() > 0


def take_token(destination_id=LEGACY_DESTINATION) -> bool:
    """True when one operation may be claimed now (always True outside a drain)."""
    rate = rate_per_minute()
    if rate <= 0:
        return True
    with transaction.atomic():
        row = GatewayState.objects.select_for_update().filter(key=destination_key(KEY, destination_id)).first()
        if row is None or not row.value.get("active"):
            return True
        now = _now()
        since = parse_datetime(row.value.get("refilled_at") or "") or now
        elapsed = max((now - since).total_seconds(), 0.0)
        tokens = min(CAPACITY, float(row.value.get("tokens", 0)) + elapsed * rate / 60)
        taken = tokens >= 1.0
        row.value.update(tokens=tokens - 1.0 if taken else tokens, refilled_at=now.isoformat())
        row.save()
        return taken


def refund(destination_id=LEGACY_DESTINATION) -> None:
    """Give back a token that was taken but not used (nothing could be claimed with it)."""
    with transaction.atomic():
        row = GatewayState.objects.select_for_update().filter(key=destination_key(KEY, destination_id)).first()
        if row and row.value.get("active"):
            row.value["tokens"] = min(CAPACITY, float(row.value.get("tokens", 0)) + 1.0)
            row.save()


def finish_if_idle(destination_id=LEGACY_DESTINATION) -> None:
    """End the drain once nothing is waiting to be claimed."""
    from django.utils import timezone

    due = Operation.objects.filter(
        destination_filter(destination_id), status__in=claimable_statuses(), next_attempt_at__lte=timezone.now()
    )
    if due.exists():
        return
    resolve_alert(
        destination_key("backlog_draining", destination_id)
    )  # raised by the outage recovery (section 10.6, step 4)
    with transaction.atomic():
        row = GatewayState.objects.select_for_update().filter(key=destination_key(KEY, destination_id)).first()
        if row and row.value.get("active"):
            row.value["active"] = False
            row.save()
            log.info("backlog drained: sending at the normal rate")
