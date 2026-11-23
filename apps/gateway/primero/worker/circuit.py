"""Gateway-wide circuit breaker for Primero outages (System Design Document, section 10.4, layer 2).

closed     normal sending; consecutive transient failures are counted.
open       nothing is claimed and no retry budget is used; a probe runs after a
           delay that doubles up to a cap, for as long as the outage lasts.
half_open  the probe succeeded; one operation is sent. Success closes the circuit,
           a transient failure opens it again.

The state is one row in `primero_gateway_state`, shared by all workers.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils.dateparse import parse_datetime

from primero.alerts import raise_alert, resolve_alert
from primero.audit.writer import record
from primero.client.errors import PrimeroError
from primero.enums import ActorType
from primero.models import GatewayState, Outage

log = logging.getLogger("primero.circuit")

KEY = "circuit"
CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
ALERT_KEY = "circuit_open"


def _db_now():
    with connection.cursor() as cursor:
        cursor.execute("SELECT now()")
        return cursor.fetchone()[0]


def _locked_state() -> GatewayState:
    row, _ = GatewayState.objects.select_for_update().get_or_create(key=KEY, defaults={"value": {"state": CLOSED}})
    row.value.setdefault("state", CLOSED)
    return row


def current_state() -> str:
    row = GatewayState.objects.filter(key=KEY).first()
    return (row.value.get("state") if row else None) or CLOSED


def claim_limit(client, batch: int, actor: str) -> int:
    """How many operations this worker may claim now; runs the probe when one is due."""
    with transaction.atomic():
        row = _locked_state()
        state = row.value["state"]
        if state == CLOSED:
            return batch
        if state == HALF_OPEN:
            return 1
        next_probe = parse_datetime(row.value.get("next_probe_at") or "")
        if next_probe and _db_now() < next_probe:
            return 0
    try:
        client.probe()
    except PrimeroError as exc:
        _probe_failed(actor, exc)
        return 0
    with transaction.atomic():
        row = _locked_state()
        if row.value["state"] == OPEN:
            row.value["state"] = HALF_OPEN
            row.save()
            log.info("circuit half-open: probe succeeded")
    return 1


def record_success(actor: str) -> None:
    with transaction.atomic():
        row = _locked_state()
        was = row.value["state"]
        if was == CLOSED and not row.value.get("failures"):
            return
        row.value = {"state": CLOSED, "failures": 0}
        row.save()
        if was != CLOSED:
            outage = Outage.objects.filter(closed_at__isnull=True).order_by("-opened_at").first()
            if outage:
                outage.closed_at = _db_now()
                outage.save(update_fields=["closed_at"])
            record("circuit_closed", ActorType.SYSTEM, actor, data={"previous_status": was})
            resolve_alert(ALERT_KEY)
            log.info("circuit closed: Primero reachable again")


def record_transient_failure(actor: str) -> bool:
    """Count a transient failure. Returns True when the circuit is (now) open."""
    with transaction.atomic():
        row = _locked_state()
        failures = int(row.value.get("failures", 0)) + 1
        row.value["failures"] = failures
        if row.value["state"] == OPEN:
            row.save()
            return True
        if row.value["state"] == HALF_OPEN or failures >= settings.PRIMERO["CIRCUIT_THRESHOLD"]:
            _open(row, actor, reason="transient")
            return True
        row.save()
        return False


def open_for_auth(actor: str) -> None:
    """Login refused: stop sending until credentials are fixed (probes keep checking)."""
    with transaction.atomic():
        row = _locked_state()
        if row.value["state"] != OPEN:
            _open(row, actor, reason="auth")


def _open(row: GatewayState, actor: str, reason: str) -> None:
    delay = settings.PRIMERO["CIRCUIT_COOLDOWN_SECONDS"]
    was = row.value["state"]
    row.value.update(
        state=OPEN, reason=reason, probe_delay=delay, next_probe_at=(_db_now() + timedelta(seconds=delay)).isoformat()
    )
    row.save()
    if was == CLOSED:
        Outage.objects.create(failures_seen=row.value.get("failures", 0))
        record(
            "circuit_opened",
            ActorType.SYSTEM,
            actor,
            data={"reason_code": reason, "count": row.value.get("failures", 0)},
        )
    raise_alert("circuit_open", ALERT_KEY)
    log.warning("circuit open (%s): sending paused, probing every %ss", reason, delay)


def _probe_failed(actor: str, exc: PrimeroError) -> None:
    with transaction.atomic():
        row = _locked_state()
        delay = min(
            int(row.value.get("probe_delay", 0)) * 2 or settings.PRIMERO["CIRCUIT_COOLDOWN_SECONDS"],
            settings.PRIMERO["CIRCUIT_PROBE_MAX_SECONDS"],
        )
        row.value.update(probe_delay=delay, next_probe_at=(_db_now() + timedelta(seconds=delay)).isoformat())
        row.save()
    log.info("circuit probe failed (%s); next probe in %ss", exc.error_class, delay)
