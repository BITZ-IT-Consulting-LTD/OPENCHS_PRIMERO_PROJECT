"""Gateway-wide circuit breaker for Primero outages (System Design Document, section 10.4, layer 2).

closed     normal sending; consecutive transient failures are counted.
open       nothing is claimed and no retry budget is used; a probe runs after a
           delay that doubles up to a cap, for as long as the outage lasts.
half_open  the probe succeeded; exactly one operation is sent (a token in the state row,
           so two workers never both test). Success, or any definite answer from Primero
           (even a 4xx), closes the circuit; a circuit-signal failure opens it again.

Only failures that say "unreachable or overloaded" (connection errors, timeouts, 502-504)
are counted; a 4xx or a plain 500 never is. Probe and retry delays carry full jitter, and
an auth refusal pauses probing for the whole lockout window.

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

from . import drain, recovery
from .backoff import full_jitter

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
            return 1 if _take_half_open_token(row, actor) else 0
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
            row.value.pop("half_open_until", None)
            _take_half_open_token(row, actor)
            log.info("circuit half-open: probe succeeded")
            return 1
    return 0


def _take_half_open_token(row: GatewayState, actor: str) -> bool:
    """Single-flight: one worker at a time may test the half-open circuit.

    The token expires after a lease plus grace, so a crashed tester cannot block it forever.
    """
    until = parse_datetime(row.value.get("half_open_until") or "")
    now = _db_now()
    if until and now < until:
        return False
    hold = settings.PRIMERO["LEASE_SECONDS"] + settings.PRIMERO.get("LEASE_GRACE_SECONDS", 60)
    row.value["half_open_until"] = (now + timedelta(seconds=hold)).isoformat()
    row.value["half_open_owner"] = actor
    row.save()
    return True


def record_reachable(actor: str) -> None:
    """Primero gave a definite answer (even a 4xx): it is reachable, so a half-open test is over."""
    if current_state() != OPEN:
        record_success(actor)


def record_success(actor: str) -> None:
    with transaction.atomic():
        row = _locked_state()
        was = row.value["state"]
        if was == CLOSED and not row.value.get("failures"):
            return
        failures = int(row.value.get("failures", 0))
        streak = parse_datetime(row.value.get("streak_started_at") or "")
        row.value = {"state": CLOSED, "failures": 0}
        row.save()
        if was != CLOSED:
            recovery.run(actor, closed_at=_db_now(), failures=failures, streak_started_at=streak)
            record("circuit_closed", ActorType.SYSTEM, actor, data={"previous_status": was})
            drain.start()  # the backlog now drains at PRIMERO_DRAIN_RATE_PER_MINUTE (section 10.6)
            resolve_alert(ALERT_KEY)
            log.info("circuit closed: Primero reachable again")


def record_transient_failure(actor: str) -> bool:
    """Count a transient failure. Returns True when the circuit is (now) open."""
    with transaction.atomic():
        row = _locked_state()
        failures = int(row.value.get("failures", 0)) + 1
        row.value["failures"] = failures
        if failures == 1:
            row.value["streak_started_at"] = _db_now().isoformat()  # first failure of the streak (section 10.6)
        if row.value["state"] == OPEN:
            row.save()
            return True
        if row.value["state"] == HALF_OPEN or failures >= settings.PRIMERO["CIRCUIT_THRESHOLD"]:
            _open(row, actor, reason="transient")
            return True
        row.save()
        return False


def open_for_auth(actor: str) -> None:
    """Credentials refused: stop sending and stop probing with them for the lockout window.

    Primero locks an account for 30 minutes after 6 failed logins, so the pause is
    PRIMERO_AUTH_PAUSE_SECONDS and never shorter; fixing the secret and restarting does
    not skip it unless the operator clears the state.
    """
    pause = settings.PRIMERO.get("AUTH_PAUSE_SECONDS", 1800)
    with transaction.atomic():
        row = _locked_state()
        if row.value["state"] != OPEN:
            _open(row, actor, reason="auth", delay=pause)
            record("auth_paused", ActorType.SYSTEM, actor, data={"reason_code": "auth_refused", "count": pause})


def _open(row: GatewayState, actor: str, reason: str, delay: float | None = None) -> None:
    delay = delay or settings.PRIMERO["CIRCUIT_COOLDOWN_SECONDS"]
    was = row.value["state"]
    wait = delay if reason == "auth" else full_jitter(delay)
    row.value.pop("half_open_until", None)
    row.value.update(
        state=OPEN,
        reason=reason,
        probe_delay=delay,
        next_probe_at=(_db_now() + timedelta(seconds=wait)).isoformat(),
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
        if row.value.get("reason") == "auth":
            delay = max(delay, settings.PRIMERO.get("AUTH_PAUSE_SECONDS", 1800))
        wait = full_jitter(delay)
        row.value.update(probe_delay=delay, next_probe_at=(_db_now() + timedelta(seconds=wait)).isoformat())
        row.save()
    log.info("circuit probe failed (%s); next probe within %ss", exc.error_class, delay)
