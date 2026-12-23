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

from primero.alerts import raise_alert, resolve_alert
from primero.audit.writer import record
from primero.connectors import connector_for
from primero.connectors.base import Connector, ProgressTarget
from primero.connectors.errors import ConnectorError
from primero.connectors.primero.client import PrimeroClient
from primero.connectors.primero.connector import PrimeroConnector
from primero.destinations import LEGACY_DESTINATION, destination_filter, destination_key
from primero.enums import (
    FINAL_BUSINESS_PROGRESS,
    FINAL_REFERRAL_PROGRESS,
    UNMAPPED_PROGRESS,
    ActorType,
    CaseProgress,
    OperationStatus,
    OperationType,
)
from primero.mapping.config import MappingConfig, MappingConfigError, get_mapping
from primero.models import Destination, Operation, Referral
from primero.worker import circuit

from .connection_config import ready_connection

log = logging.getLogger("primero.progress")

ACTOR = "progress_poll"


@dataclass
class ProgressReport:
    """Counts from one progress poll run, and why it stopped early if it did."""

    checked: int = 0
    changed: int = 0
    referral_not_found: int = 0
    case_missing: int = 0
    stopped: str = ""  # "", "circuit_open", "primero_error", "configuration_unavailable" or "rest_error"


def enabled() -> bool:
    """Whether the progress poller is switched on (PRIMERO_PROGRESS_ENABLED)."""
    return bool(settings.PRIMERO["PROGRESS_ENABLED"])


def pollable_referrals(stop_days: int | None = None, *, destination=LEGACY_DESTINATION):
    """Referrals delivered within the last `PROGRESS_STOP_DAYS` and not yet final, least recently checked first."""
    days = stop_days if stop_days is not None else settings.PRIMERO["PROGRESS_STOP_DAYS"]
    delivered = Operation.objects.filter(
        type=OperationType.CREATE_REFERRAL,
        status=OperationStatus.DELIVERED,
        completed_at__gte=timezone.now() - timedelta(days=days),
    )
    rows = Referral.objects.filter(destination_filter(destination), pk__in=delivered.values("referral"))
    if destination == LEGACY_DESTINATION:
        rows = rows.exclude(progress_referral_status__in=FINAL_REFERRAL_PROGRESS).exclude(
            progress_case_status=CaseProgress.CLOSED
        )
    else:
        rows = rows.exclude(progress_business_status__in=FINAL_BUSINESS_PROGRESS)
    return rows.order_by(F("progress_checked_at").asc(nulls_first=True), "created_at", "pk")


def poll_progress(
    client: PrimeroClient | Connector,
    batch: int | None = None,
    *,
    dry_run: bool = False,
    cfg: MappingConfig | None = None,
) -> ProgressReport:
    """Read the progress of up to `batch` legacy Primero referrals and store any change.

    Does nothing while the circuit is not closed and stops at the first Primero error. A dry run only counts
    the referrals due, and the run is skipped when there is no active mapping. Changes are stored with a
    conditional update, so two concurrent runs never record the same change twice.
    """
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
    connector = client if hasattr(client, "read_progress") else PrimeroConnector(client)
    for referral in referrals:
        report.checked += 1
        try:
            progress = connector.read_progress(ProgressTarget(referral.primero_case_uuid, referral.referral_ref), cfg)
        except ConnectorError as exc:
            log.warning("progress poll stopped (%s)", type(exc).__name__)
            report.stopped = "primero_error"
            break
        if not progress.case_found:
            report.case_missing += 1
        elif progress.referral_status is None:
            report.referral_not_found += 1
        if _apply(referral, progress.referral_status or None, progress.case_status):
            report.changed += 1
    return report


def rest_destinations():
    """Enabled REST destinations in this environment that have a status path configured."""
    return Destination.objects.filter(
        connector_type="rest",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection__has_key="status_path",
    ).exclude(connection__status_path="")


def poll_rest_progress(destination, batch=None):
    """Read the business status of up to `batch` referrals on one REST destination and store any change.

    Stops when the destination has no ready connection or status path, while its circuit is not closed, or at
    the first read error, which raises a `rest_progress_unavailable` alert that a later clean run clears.
    """
    report = ProgressReport()
    config = ready_connection(destination)
    if config is None or not config.status_path:
        report.stopped = "configuration_unavailable"
        return report
    if circuit.current_state(destination.pk) != circuit.CLOSED:
        report.stopped = "circuit_open"
        return report
    limit = batch if batch is not None else settings.PRIMERO["PROGRESS_BATCH"]
    connector = connector_for("rest", config=config, route_key=destination.pk)
    error_alert = destination_key("rest_progress_unavailable", destination.pk)
    unmapped_alert = destination_key("rest_progress_unmapped", destination.pk)
    saw_unmapped = False
    for referral in pollable_referrals(destination=destination.pk)[:limit]:
        report.checked += 1
        try:
            progress = connector.read_progress(ProgressTarget(referral.primero_case_uuid, referral.referral_ref), None)
        except ConnectorError:
            raise_alert("rest_progress_unavailable", error_alert)
            report.stopped = "rest_error"
            break
        if not progress.case_found:
            report.case_missing += 1
        saw_unmapped = saw_unmapped or progress.business_status == UNMAPPED_PROGRESS
        if _apply_rest(destination, referral, progress.business_status):
            report.changed += 1
    else:
        if report.checked:
            resolve_alert(error_alert)
    # One alert per destination, not per referral: a new remote status value must not notify once per record.
    # It resolves only when no referral of this destination still holds an unmapped status.
    if saw_unmapped:
        raise_alert("rest_progress_unmapped", unmapped_alert)
    elif not Referral.objects.filter(destination=destination.pk, progress_business_status=UNMAPPED_PROGRESS).exists():
        resolve_alert(unmapped_alert)
    return report


@transaction.atomic
def _apply_rest(destination, referral, status):
    approved = Destination.objects.select_for_update().filter(
        pk=destination.pk,
        enabled=True,
        connector_type="rest",
        connection=destination.connection,
        environment=destination.environment,
    )
    if not approved.first():
        return False
    changed = bool(status and status != referral.progress_business_status)
    values = {"progress_checked_at": Now()}
    if changed:
        values.update(progress_business_status=status, progress_changed_at=Now())
    updated = Referral.objects.filter(
        pk=referral.pk, progress_business_status=referral.progress_business_status
    ).update(**values)
    if not updated:
        return False
    if changed:
        record("progress_changed", ActorType.SYSTEM, ACTOR, referral=referral, data={"business_status": status})
    return changed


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
