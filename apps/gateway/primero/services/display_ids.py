"""Display-ID backfill (System Design Document, section 10.6).

`fetch_display_id` is deliberately non-blocking: when Primero cannot be read at that moment the
operation still ends `done` and the referral keeps an empty `primero_case_display_id`. This job
reads such cases later (`GET /cases/{uuid}`, field `case_id_display` only) and fills the gap.

Only referrals whose create operation was delivered are read. Read-only toward Primero; the only
write is the display ID on our own referral row, set once (a conditional update, so a concurrent
operator resolution is never overwritten). Nothing is read while the circuit is not closed, and the
run stops at the first Primero error, so a recovering Primero is not hammered. No case content is
handled or logged.
"""

import logging
from dataclasses import dataclass

from django.conf import settings
from django.db.models import Q

from primero.connectors.errors import ConnectorError
from primero.connectors.primero.client import PrimeroClient
from primero.destinations import LEGACY_DESTINATION, destination_filter
from primero.enums import OperationStatus, OperationType
from primero.models import Operation, Referral
from primero.worker import circuit

log = logging.getLogger("primero.backfill")

FIELD = "case_id_display"
MAX_LENGTH = 64


@dataclass
class BackfillReport:
    """Counts from one display-ID backfill run, and why it stopped early if it did."""

    checked: int = 0
    filled: int = 0
    not_yet_assigned: int = 0
    case_missing: int = 0
    stopped: str = ""  # "", "circuit_open" or "primero_error"


def missing_display_ids():
    """Referrals whose create operation was delivered but whose display ID is still empty, oldest first."""
    delivered = Operation.objects.filter(type=OperationType.CREATE_REFERRAL, status=OperationStatus.DELIVERED)
    return (
        Referral.objects.filter(Q(primero_case_display_id__isnull=True) | Q(primero_case_display_id=""))
        .filter(destination_filter(LEGACY_DESTINATION), pk__in=delivered.values("referral"))
        .order_by("created_at")
    )


def backfill_display_ids(client: PrimeroClient, batch: int | None = None, *, dry_run: bool = False) -> BackfillReport:
    """Fill missing display IDs from Primero, at most `batch` referrals per run.

    Does nothing while the circuit is not closed and stops at the first Primero error. A dry run only counts
    the candidates and reads nothing. A referral is written only while its display ID is still empty.
    """
    report = BackfillReport()
    if circuit.current_state() != circuit.CLOSED:
        report.stopped = "circuit_open"
        return report
    limit = batch if batch is not None else settings.PRIMERO["DISPLAY_ID_BACKFILL_BATCH"]
    for referral in missing_display_ids()[:limit]:
        report.checked += 1
        if dry_run:
            continue
        try:
            case = client.get_case(referral.primero_case_uuid, [FIELD])
        except ConnectorError as exc:
            log.warning("display-id backfill stopped (%s)", type(exc).__name__)
            report.stopped = "primero_error"
            break
        if case is None:
            report.case_missing += 1
            continue
        value = str(case.get(FIELD) or "").strip()
        if not value:
            report.not_yet_assigned += 1
            continue
        updated = (
            Referral.objects.filter(pk=referral.pk)
            .filter(Q(primero_case_display_id__isnull=True) | Q(primero_case_display_id=""))
            .update(primero_case_display_id=value[:MAX_LENGTH])
        )
        report.filled += updated
    return report
