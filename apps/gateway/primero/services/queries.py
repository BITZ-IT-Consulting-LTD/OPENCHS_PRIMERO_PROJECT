"""Read models returned to OPENCHS (System Design Document, section 6.3). Status data only, never case content."""

from django.urls import reverse

from primero.api.errors import ApiError
from primero.enums import DISPLAY_STATUS, OperationStatus, OperationType
from primero.models import ClientCredential, Operation, Referral


def intake_body(op: Operation) -> dict:
    return {
        "operation_id": str(op.id),
        "referral_ref": op.referral.referral_ref,
        "status": op.status,
        "status_url": reverse("primero-operation", args=[op.id]),
    }


def operation_body(op: Operation) -> dict:
    needs_action = None
    if op.status in (OperationStatus.NEEDS_ACTION, OperationStatus.UNRESOLVED) and op.needs_action_code:
        needs_action = {"code": op.needs_action_code, "detail": op.needs_action_detail}
    return {
        "operation_id": str(op.id),
        "referral_ref": op.referral.referral_ref,
        "type": op.type,
        "update_type": op.update_type,
        "status": op.status,
        "display_status": DISPLAY_STATUS[op.status],
        "primero_case_display_id": op.referral.primero_case_display_id,
        "attempts": op.attempt_count,
        "needs_action": needs_action,
        "updated_at": op.updated_at.isoformat(),
    }


def referral_body(referral: Referral) -> dict:
    latest = {}
    for op in referral.operations.order_by("-seq"):
        latest.setdefault(op.type, operation_body(op))
    return {
        "referral_ref": referral.referral_ref,
        "openchs_referral_id": referral.openchs_referral_id,
        "service_code": referral.service_code,
        "linkage_state": referral.linkage_state,
        "primero_case_display_id": referral.primero_case_display_id,
        "latest_operations": {t: latest.get(t) for t in OperationType.values},
    }


def get_operation(client: ClientCredential, operation_id) -> Operation:
    op = Operation.objects.select_related("referral").filter(client=client, id=operation_id).first()
    if op is None:
        raise ApiError(404, "not_found")
    return op


def get_referral(client: ClientCredential, referral_ref: str) -> Referral:
    referral = Referral.objects.filter(client=client, referral_ref=referral_ref).first()
    if referral is None:
        raise ApiError(404, "not_found")
    return referral
