"""Queue primitives on PostgreSQL (System Design Document, sections 9.4, 11.2, Appendix C).

- Claim uses `FOR UPDATE SKIP LOCKED`, so several workers never take the same row.
- An operation waits while an earlier operation of the same referral is not finished.
- Every later state change is guarded by the lease, so a worker that lost its lease
  can never overwrite what another worker or the sweeper decided.
- All times come from the database clock.
"""

from datetime import timedelta

from django.db import connection, transaction
from django.db.models import DateTimeField, ExpressionWrapper, Value
from django.db.models.functions import Now

from primero.audit.writer import record
from primero.enums import ActorType, ErrorClass, OperationStatus
from primero.models import Operation

from .reconcile import claimable_statuses

CLAIM_SQL = """
WITH due AS (
    SELECT o.id FROM primero_operation o
    WHERE o.status = ANY(%(statuses)s)
      AND o.next_attempt_at <= now()
      AND NOT EXISTS (
          SELECT 1 FROM primero_operation p
          WHERE p.referral_id = o.referral_id AND p.seq < o.seq
            AND p.status NOT IN ('delivered', 'cancelled'))
    ORDER BY o.next_attempt_at, o.seq
    LIMIT %(batch)s
    FOR UPDATE SKIP LOCKED)
UPDATE primero_operation o
SET status = 'sending', lease_owner = %(worker)s,
    lease_until = now() + make_interval(secs => %(lease)s),
    attempt_count = o.attempt_count + 1, updated_at = now()
FROM due WHERE o.id = due.id
RETURNING o.id, o.seq
"""


class LeaseLost(Exception):
    """The guarded update matched nothing: another actor now owns the operation."""


def after(seconds: float):
    """A database-clock timestamp `seconds` from now."""
    return ExpressionWrapper(Now() + Value(timedelta(seconds=seconds)), output_field=DateTimeField())


def claim(worker_id: str, batch: int, lease_seconds: int) -> list[Operation]:
    if batch <= 0:
        return []
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            CLAIM_SQL,
            {"batch": batch, "worker": worker_id, "lease": lease_seconds, "statuses": list(claimable_statuses())},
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


def sweep_expired_leases() -> int:
    """Expired leases become `unresolved` (never re-queued blindly); reconciliation decides next."""
    with transaction.atomic():
        expired = list(
            Operation.objects.select_for_update(skip_locked=True)
            .filter(status=OperationStatus.SENDING, lease_until__lt=Now())
            .values_list("id", "referral_id", "step")
        )
        for op_id, referral_id, step in expired:
            Operation.objects.filter(id=op_id).update(
                status=OperationStatus.UNRESOLVED,
                lease_owner=None,
                lease_until=None,
                last_error_class=ErrorClass.UNCERTAIN,
                next_attempt_at=Now(),
                updated_at=Now(),
            )
            record(
                "marked_unresolved",
                ActorType.SYSTEM,
                "lease-sweeper",
                referral=referral_id,
                operation=op_id,
                data={"step": step, "reason_code": "lease_expired"},
            )
    return len(expired)
