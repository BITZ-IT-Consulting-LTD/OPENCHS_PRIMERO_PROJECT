"""Post-incident verification (System Design Document, section 10.7).

For create-referral operations delivered since a point in time, read Primero and confirm
the case and the referral are still there. Read-only toward Primero: nothing is created,
patched or re-queued here. A missing case is reported (and audited as a `verification_mismatch`
event with a reason code), because the payload of a delivered operation is not kept: the
recovery is that OPENCHS resubmits on request, which reuses the same deterministic UUID
and so cannot duplicate.

Results carry operation and referral identifiers only, never case content.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from primero.audit.writer import record
from primero.connectors import errors as e
from primero.connectors.primero.client import PrimeroClient
from primero.destinations import LEGACY_DESTINATION, destination_filter
from primero.enums import ActorType, OperationStatus, OperationType
from primero.mapping.config import MappingConfig
from primero.models import Operation

log = logging.getLogger("primero.operator")

OK = "ok"
CASE_MISSING = "case_missing"
REFERRAL_MISSING = "referral_missing"
CHECK_FAILED = "check_failed"


@dataclass
class VerifyReport:
    """Operations checked, those that did not verify (failed reads included) and the number of failed reads."""

    checked: int = 0
    mismatches: list[tuple[str, str, str]] = field(default_factory=list)  # (operation id, referral ref, outcome)
    failures: int = 0

    @property
    def clean(self) -> bool:
        """True when every operation checked verified."""
        return not self.mismatches and not self.failures


def verify_since(
    client: PrimeroClient, cfg: MappingConfig, since: datetime, actor: str, *, dry_run: bool = False
) -> VerifyReport:
    """Check every delivered create_referral operation completed at or after `since`, in seq order."""
    report = VerifyReport()
    operations = (
        Operation.objects.filter(
            destination_filter(LEGACY_DESTINATION),
            status=OperationStatus.DELIVERED,
            type=OperationType.CREATE_REFERRAL,
            completed_at__gte=since,
        )
        .select_related("referral")
        .order_by("seq")
    )
    for op in operations:
        report.checked += 1
        outcome = _check(client, cfg, op)
        if outcome == OK:
            continue
        label = (str(op.pk), op.referral.referral_ref, outcome)
        if outcome == CHECK_FAILED:
            report.failures += 1
            report.mismatches.append(label)
            continue
        report.mismatches.append(label)
        if not dry_run:
            record(
                "verification_mismatch",
                ActorType.OPERATOR,
                actor,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "reason_code": f"verify_{outcome}"},
            )
    return report


def _check(client: PrimeroClient, cfg: MappingConfig, op: Operation) -> str:
    uuid = op.referral.primero_case_uuid
    try:
        if client.get_case(uuid, ["id"]) is None:
            return CASE_MISSING
        service = cfg.services.get(op.referral.service_code)
        if not service:
            return OK  # nothing to compare against; the case itself is present
        wanted = (service["transitioned_to"], service["service_type"])
        found = any((r.get("transitioned_to"), r.get("service")) == wanted for r in client.list_referrals(uuid))
        return OK if found else REFERRAL_MISSING
    except e.ConnectorError as exc:
        log.warning("verify %s: read failed (%s)", op.pk, exc.error_class)
        return CHECK_FAILED
