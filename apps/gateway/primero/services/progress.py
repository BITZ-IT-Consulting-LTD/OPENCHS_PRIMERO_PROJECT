"""Case progress from Primero (System Design Document, section 8.12).

For delivered referrals this job reads the status of the gateway's own referral transition
(`GET /cases/{uuid}/referrals`) and the case's open or closed status (`GET /cases/{uuid}`, field
`status` only), so helpline agents can see progress. Status only: notes, rejection reasons and any
other case content are never stored, returned or logged.

Read-only toward Primero; the only writes are the four progress columns on our own referral row. A
database trigger turns a change of those columns into a status event and a callback (migration 0007).
Nothing is read while the circuit is not closed, and the run stops at the first Primero error. The job
is off unless PRIMERO_PROGRESS_ENABLED is set (inception decision OD-01).
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Now
from django.utils import timezone

from primero.audit.writer import record
from primero.client import PrimeroClient
from primero.client.errors import NotFound, PrimeroError
from primero.enums import (
    FINAL_REFERRAL_PROGRESS,
    ActorType,
    CaseProgress,
    OperationStatus,
    OperationType,
    ReferralProgress,
)
from primero.identifiers import gateway_notes_pattern
from primero.mapping.config import MappingConfig, MappingConfigError, get_mapping
from primero.models import Operation, Referral
from primero.worker import circuit

log = logging.getLogger("primero.progress")

ACTOR = "progress_poll"


@dataclass
class ProgressReport:
    checked: int = 0
    changed: int = 0
    referral_not_found: int = 0
    case_missing: int = 0
    stopped: str = ""  # "", "circuit_open" or "primero_error"


def enabled() -> bool:
    return bool(settings.PRIMERO["PROGRESS_ENABLED"])


def pollable_referrals(stop_days: int | None = None):
    """Delivered, not final referrals, least recently checked first."""
    days = stop_days if stop_days is not None else settings.PRIMERO["PROGRESS_STOP_DAYS"]
    delivered = Operation.objects.filter(
        type=OperationType.CREATE_REFERRAL,
        status=OperationStatus.DELIVERED,
        completed_at__gte=timezone.now() - timedelta(days=days),
    )
    return (
        Referral.objects.filter(pk__in=delivered.values("referral"))
        .exclude(progress_referral_status__in=FINAL_REFERRAL_PROGRESS)
        .exclude(progress_case_status=CaseProgress.CLOSED)
        .order_by(F("progress_checked_at").asc(nulls_first=True), "created_at")
    )


def own_transition_status(transitions: list[dict], cfg: MappingConfig, referral_ref: str) -> str | None:
    """Status of the gateway's own transition on the case, or None when it is not there (or unknown).

    The notes carry the gateway's reference. An exact match wins; otherwise the template with any
    gateway reference matches (a resubmission after a database restore, section 10.8). Several
    matches: the latest.
    """
    template = cfg.referral["notes_template"]
    exact = template.format(referral_ref=referral_ref).strip()
    pattern = gateway_notes_pattern(template)
    chosen = None
    for tier in ("exact", "pattern"):
        found = []
        for t in transitions:
            notes = str(t.get("notes") or "").strip()
            if (notes == exact) if tier == "exact" else bool(pattern and pattern.fullmatch(notes)):
                found.append(t)
        if found:
            chosen = max(found, key=lambda t: str(t.get("created_at") or ""))
            break
    if chosen is None:
        return None
    value = chosen.get("status")
    return value if value in ReferralProgress.values else ""


def poll_progress(
    client: PrimeroClient, batch: int | None = None, *, dry_run: bool = False, cfg: MappingConfig | None = None
) -> ProgressReport:
    report = ProgressReport()
    if circuit.current_state() != circuit.CLOSED:
        report.stopped = "circuit_open"
        return report
    limit = batch if batch is not None else settings.PRIMERO["PROGRESS_BATCH"]
    referrals = list(pollable_referrals()[:limit])
    if dry_run:
        report.checked = len(referrals)
        return report
    if not referrals:
        return report
    if cfg is None:
        try:
            cfg = get_mapping()
        except (MappingConfigError, OSError):
            log.warning("progress poll skipped (no active mapping)")
            return report
    for referral in referrals:
        report.checked += 1
        try:
            try:
                transitions = client.list_referrals(referral.primero_case_uuid)
            except NotFound:
                # The case is gone from Primero (deleted or merged). Counted and moved to the back of
                # the queue; one missing case never blocks the others.
                transitions = None
            case = client.get_case(referral.primero_case_uuid, ["status"]) if transitions is not None else None
        except PrimeroError as exc:
            log.warning("progress poll stopped (%s)", type(exc).__name__)
            report.stopped = "primero_error"
            break
        status = None if transitions is None else own_transition_status(transitions, cfg, referral.referral_ref)
        if case is None:
            report.case_missing += 1
        elif status is None:
            report.referral_not_found += 1
        case_status = (case or {}).get("status")
        if _apply(referral, status or None, case_status if case_status in CaseProgress.values else None):
            report.changed += 1
    return report


def _apply(referral: Referral, referral_status: str | None, case_status: str | None) -> bool:
    """Store what was read; True when a status changed. Unknown values (None, "") leave a field as it is."""
    new_referral = referral_status or referral.progress_referral_status
    new_case = case_status or referral.progress_case_status
    changed = (new_referral, new_case) != (referral.progress_referral_status, referral.progress_case_status)
    values = {"progress_checked_at": Now()}
    if changed:
        values.update(progress_referral_status=new_referral, progress_case_status=new_case, progress_changed_at=Now())
    with transaction.atomic():
        rows = Referral.objects.filter(pk=referral.pk)
        if changed:  # conditional: a concurrent run that stored the same change writes nothing twice
            rows = rows.filter(
                progress_referral_status=referral.progress_referral_status,
                progress_case_status=referral.progress_case_status,
            )
        updated = rows.update(**values)
        if changed and updated:
            record(
                "progress_changed",
                ActorType.SYSTEM,
                ACTOR,
                referral=referral,
                data={"referral_status": new_referral, "case_status": new_case},
            )
            return True
    return False
