"""Queue primitives on PostgreSQL (System Design Document, sections 9.4, 11.2, Appendix C).

- Claim uses `FOR UPDATE SKIP LOCKED`, so several workers never take the same row.
- An operation waits while an earlier operation of the same referral is not finished.
- Every later state change is guarded by the lease, so a worker that lost its lease
  can never overwrite what another worker or the sweeper decided.
- The lease is per operation (the worker claims one at a time) and is renewed before every
  Primero call; ownership is checked again by the guarded update that records each result.
- The sweeper acts only after expiry plus a grace period, and parks an operation as
  needs_action after repeated expiries or crashes (poison guard).
- All times come from the database clock.
"""

from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, Value
from django.db.models.functions import Now

from primero.alerts import raise_alert
from primero.audit.writer import record
from primero.destinations import LEGACY_DESTINATION
from primero.enums import ActorType, ErrorClass, NeedsActionCode, OperationStatus
from primero.models import AuditEvent, Destination, Operation

from .reconcile import claimable_statuses

CLAIM_SQL = """
WITH due AS (
    SELECT o.id FROM primero_operation o
    JOIN primero_referral r ON r.id = o.referral_id
    WHERE o.status = ANY(%(statuses)s)
      AND o.next_attempt_at <= now()
      AND (o.destination_id = %(destination)s OR (%(legacy)s AND o.destination_id IS NULL))
      AND (%(legacy)s OR EXISTS (
          SELECT 1 FROM primero_route route WHERE route.id = o.route_id
            AND route.enabled AND route.approved_by <> '' AND route.data_sharing_reference <> ''
            AND route.destination_id = o.destination_id AND route.source_id = o.client_id
            AND r.route_id = route.id AND r.destination_id = o.destination_id AND r.client_id = o.client_id
            AND o.type = ANY(route.operation_types)))
      AND (NOT %(emergency_only)s OR r.emergency)
      AND NOT EXISTS (
          SELECT 1 FROM primero_operation p
          WHERE p.referral_id = o.referral_id AND p.seq < o.seq
            AND p.status NOT IN ('delivered', 'cancelled'))
    ORDER BY o.next_attempt_at, o.seq
    LIMIT %(batch)s
    FOR UPDATE OF o SKIP LOCKED)
UPDATE primero_operation o
SET status = 'sending', lease_owner = %(worker)s,
    lease_until = now() + make_interval(secs => %(lease)s),
    attempt_count = LEAST(o.attempt_count + 1, 30000), updated_at = now()
FROM due WHERE o.id = due.id
RETURNING o.id, o.seq
"""


POISON_CODE = NeedsActionCode.POISON_OPERATION


class LeaseLost(Exception):
    """The guarded update matched nothing: another actor now owns the operation."""


class LeaseTooShort(LeaseLost):
    """The lease left after renewal cannot cover one Primero call (connect plus read timeout).

    Nothing was sent; the operation stays leased and the sweeper and reconciliation take over.
    """


def after(seconds: float):
    """A database-clock timestamp `seconds` from now."""
    return ExpressionWrapper(Now() + Value(timedelta(seconds=seconds)), output_field=DateTimeField())


def claim(
    worker_id: str,
    batch: int,
    lease_seconds: int,
    *,
    emergency_only: bool = False,
    destination_id: str = LEGACY_DESTINATION,
    expected_destination: Destination | None = None,
) -> list[Operation]:
    """Lease up to `batch` due operations to this worker, in sequence order (section 11.2).

    One statement selects with `FOR UPDATE SKIP LOCKED`, sets `sending`, the lease and the attempt
    count, so two workers never claim the same row. An operation is skipped while an earlier
    operation of its referral is neither delivered nor cancelled (section 11.3), and, outside the
    legacy destination, unless an enabled, approved route allows its type. With
    `expected_destination` nothing is claimed unless the destination is still enabled on the same
    connection; the row is locked for the claim so that cannot change mid-way.
    """
    if batch <= 0:
        return []
    with transaction.atomic(), connection.cursor() as cursor:
        if (
            expected_destination is not None
            and not Destination.objects.select_for_update()
            .filter(
                pk=destination_id,
                enabled=True,
                connection=expected_destination.connection,
            )
            .exists()
        ):
            return []
        cursor.execute(
            CLAIM_SQL,
            {
                "batch": batch,
                "worker": worker_id,
                "lease": lease_seconds,
                "statuses": list(claimable_statuses()),
                "emergency_only": emergency_only,
                "destination": destination_id,
                "legacy": destination_id == LEGACY_DESTINATION,
            },
        )
        rows = sorted(cursor.fetchall(), key=lambda row: row[1])
    ids = [row[0] for row in rows]
    ops = Operation.objects.select_related("referral").in_bulk(ids)
    return [ops[i] for i in ids]


def guarded_update(op: Operation, worker_id: str, **fields) -> None:
    """Apply a state change only while this worker still holds the lease."""
    updated = Operation.objects.filter(id=op.id, lease_owner=worker_id, status=OperationStatus.SENDING).update(
        updated_at=Now(), **fields
    )
    if not updated:
        raise LeaseLost(str(op.id))
    for name, value in fields.items():
        if not hasattr(value, "resolve_expression"):
            setattr(op, name, value)


def renew_lease(
    op: Operation,
    worker_id: str,
    lease_seconds: int,
    *,
    require_live: bool = False,
    min_remaining: float | None = None,
) -> None:
    """Heartbeat and ownership check in one statement, run before every Primero call.

    Matches only while this worker still owns the operation (`lease_owner = me`, status
    `sending`). With `require_live` the lease must also not have expired yet, so a worker that
    stalled past its lease never sends a non-idempotent request. Zero rows: LeaseLost.
    With `min_remaining` the time left on the database clock right after the renewal must cover
    one call, otherwise LeaseTooShort (a LeaseLost) is raised before anything is sent.
    """
    qs = Operation.objects.filter(id=op.id, lease_owner=worker_id, status=OperationStatus.SENDING)
    if require_live:
        qs = qs.filter(lease_until__gt=Now())
    if not qs.update(lease_until=after(lease_seconds), updated_at=Now()):
        raise LeaseLost(str(op.id))
    if min_remaining is not None:
        remaining = (
            Operation.objects.filter(id=op.id, lease_owner=worker_id)
            .annotate(left=ExpressionWrapper(F("lease_until") - Now(), output_field=DurationField()))
            .values_list("left", flat=True)
            .first()
        )
        if remaining is None or remaining.total_seconds() < min_remaining:
            raise LeaseTooShort(str(op.id))


POISON_REASONS = ("lease_expired", "unexpected_error")


def poison_count(operation_id) -> int:
    """How many times this operation expired a lease or crashed a worker (from the audit trail)."""
    return AuditEvent.objects.filter(
        operation_id=operation_id, event_type="marked_unresolved", data__reason_code__in=POISON_REASONS
    ).count()


def poison_limit() -> int:
    """Lease expiries or crashes allowed before an operation is parked (PRIMERO_POISON_MAX_EXPIRIES)."""
    return settings.PRIMERO.get("POISON_MAX_EXPIRIES", 3)


def sweep_expired_leases() -> int:
    """Expired leases become `unresolved` (never re-queued blindly); reconciliation decides next.

    Acts only `PRIMERO_LEASE_GRACE_SECONDS` after expiry. An operation that keeps expiring
    is parked as needs_action (`poison_operation`) instead of looping.
    """
    grace = settings.PRIMERO.get("LEASE_GRACE_SECONDS", 60)
    parked = []
    with transaction.atomic():
        expired = list(
            Operation.objects.select_for_update(skip_locked=True)
            .filter(status=OperationStatus.SENDING, lease_until__lt=after(-grace))
            .values_list("id", "referral_id", "step")
        )
        for op_id, referral_id, step in expired:
            record(
                "marked_unresolved",
                ActorType.SYSTEM,
                "lease-sweeper",
                referral=referral_id,
                operation=op_id,
                data={"step": step, "reason_code": "lease_expired"},
            )
            if poison_count(op_id) >= poison_limit():
                parked.append(op_id)
                Operation.objects.filter(id=op_id).update(
                    status=OperationStatus.NEEDS_ACTION,
                    needs_action_code=POISON_CODE,
                    needs_action_detail=f"{step}: lease expired {poison_limit()} times",
                    lease_owner=None,
                    lease_until=None,
                    last_error_class=ErrorClass.UNCERTAIN,
                    updated_at=Now(),
                )
                record(
                    "needs_action",
                    ActorType.SYSTEM,
                    "lease-sweeper",
                    referral=referral_id,
                    operation=op_id,
                    data={"step": step, "needs_action_code": POISON_CODE},
                )
                continue
            Operation.objects.filter(id=op_id).update(
                status=OperationStatus.UNRESOLVED,
                lease_owner=None,
                lease_until=None,
                last_error_class=ErrorClass.UNCERTAIN,
                next_attempt_at=Now(),
                updated_at=Now(),
            )
    for op_id in parked:
        raise_alert("needs_action", f"needs_action:{op_id}")
    return len(expired)
