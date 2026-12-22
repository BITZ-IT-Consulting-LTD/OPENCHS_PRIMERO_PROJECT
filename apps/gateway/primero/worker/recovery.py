"""Outage recovery (System Design Document, section 10.6, steps 1 to 4).

`run` is called by the circuit when it closes after an outage. In one transaction, under the
row lock of the open `primero_outage` record (so it runs exactly once however many workers close
the circuit at the same moment):

1. the outage record is closed (closing time and failures seen; the duration goes to the audit trail);
2. every operation in `retry_wait` gets its full retry budget back;
3. operations that went to `failed` with error class `transient` between the first failure of the
   streak and the close time are queued again, each audited as `requeued_after_outage`;
4. an informational `backlog_draining` alert is opened (the count goes to the log and the result);
   `drain.finish_if_idle` closes it.

Never queued again: consent-withdrawn referrals, cancelled and needs_action operations, and
failures for any other reason. A queued-again operation goes through the normal claim path; one that
had an uncertain attempt at its current step is marked uncertain, so it reconciles before anything is resent.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.db.models.functions import Now

from primero.alerts import raise_alert
from primero.audit.writer import record
from primero.destinations import LEGACY_DESTINATION, destination_filter, destination_key
from primero.enums import ActorType, AttemptOutcome, ErrorClass, OperationStatus
from primero.models import Operation, Outage

from . import drain
from .reconcile import claimable_statuses

log = logging.getLogger("primero.recovery")

BACKLOG_ALERT_KEY = "backlog_draining"


@dataclass(frozen=True)
class RecoveryResult:
    """What one outage recovery did: outage length, budgets reset, operations re-queued, backlog left."""

    duration_seconds: int
    retries_reset: int
    requeued: int
    backlog: int


def run(
    actor: str,
    *,
    closed_at: datetime,
    failures: int,
    streak_started_at: datetime | None = None,
    destination_id: str = LEGACY_DESTINATION,
):
    """Recover from the open outage. Returns None when there is none (another worker already did it)."""
    from primero.services.submission import consent_blocks_updates

    with transaction.atomic():
        outage = (
            Outage.objects.select_for_update()
            .filter(destination_filter(destination_id), closed_at__isnull=True)
            .order_by("-opened_at")
            .first()
        )
        if outage is None:
            return None
        duration = max(int((closed_at - outage.opened_at).total_seconds()), 0)
        since = min(streak_started_at or outage.opened_at, outage.opened_at)

        operations = Operation.objects.filter(destination_filter(destination_id))

        # Step 2: everything waiting gets its full retry budget again.
        reset = operations.filter(status=OperationStatus.RETRY_WAIT, retries_used__gt=0).update(retries_used=0)

        # Step 3: transient failures of the streak are queued again (their budget ran out because of the outage).
        requeued = 0
        failed = (
            operations.select_for_update(of=("self",))
            .filter(
                status=OperationStatus.FAILED,
                last_error_class=ErrorClass.TRANSIENT,
                failed_at__gte=since,
                failed_at__lte=closed_at,
                payload_ciphertext__isnull=False,
            )
            .select_related("referral")
            .order_by("seq")
        )
        for op in failed:
            if consent_blocks_updates(op.referral):
                continue
            extra = {}
            if op.attempts.filter(step=op.step, outcome=AttemptOutcome.UNCERTAIN).exists():
                extra["last_error_class"] = ErrorClass.UNCERTAIN
            Operation.objects.filter(pk=op.pk).update(
                status=OperationStatus.QUEUED,
                retries_used=0,
                next_attempt_at=Now(),
                failed_at=None,
                lease_owner=None,
                lease_until=None,
                updated_at=Now(),
                **extra,
            )
            record(
                "requeued_after_outage",
                ActorType.SYSTEM,
                actor,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "reason_code": "primero_recovered"},
            )
            requeued += 1

        # Step 1: close the record. It runs after step 3 because it stores the re-queued count.
        outage.closed_at = closed_at
        outage.failures_seen = max(outage.failures_seen, failures)
        outage.operations_requeued = requeued
        outage.save(update_fields=["closed_at", "failures_seen", "operations_requeued"])

        # Step 4: tell the operators a backlog is being delivered.
        backlog = operations.filter(status__in=claimable_statuses()).count()
        if backlog and drain.rate_per_minute() > 0:  # without a drain nothing would resolve it
            raise_alert("backlog_draining", destination_key(BACKLOG_ALERT_KEY, destination_id))
        record(
            "outage_recovered",
            ActorType.SYSTEM,
            actor,
            data={
                "duration_seconds": duration,
                "count": requeued,
                "retries_reset": reset,
                "failures_seen": outage.failures_seen,
            },
        )
    log.info(
        "outage recovered after %ss: %d budgets reset, %d requeued, %d waiting", duration, reset, requeued, backlog
    )
    return RecoveryResult(duration, reset, requeued, backlog)
