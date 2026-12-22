"""Read models returned to OPENCHS (System Design Document, section 6.3). Status data only, never case content."""

import base64
import binascii
import json

from django.conf import settings
from django.db.models import BigIntegerField, Func, Q
from django.urls import reverse

from primero.api.errors import ApiError
from primero.enums import DISPLAY_STATUS, EventKind, OperationStatus, OperationType, ReferralProgress
from primero.models import ClientCredential, Operation, Referral, StatusEvent

# Delivered means "reached Primero", never "accepted by the Ministry" (v2.9 5.3, B.11). Only a referral
# status read from Primero (section 8.12) says more than "not_confirmed".
NOT_CONFIRMED = "not_confirmed"
BUSINESS_STATUS_OF = {
    ReferralProgress.IN_PROGRESS: "awaiting_acceptance",
    ReferralProgress.ACCEPTED: "accepted",
    ReferralProgress.REJECTED: "rejected",
    ReferralProgress.DONE: "completed",
    ReferralProgress.REVOKED: "revoked",
}


def progress_enabled() -> bool:
    """Whether case progress from Primero is switched on."""
    return bool(settings.PRIMERO["PROGRESS_ENABLED"])


def business_status(referral: Referral) -> str:
    """The referral's business status for OPENCHS.

    A stored REST business status comes first; then, with progress on, the Primero referral status mapped to
    a business status. Anything else is `not_confirmed`: delivered never means accepted.
    """
    if referral.progress_business_status:
        return referral.progress_business_status
    if not progress_enabled():
        return NOT_CONFIRMED
    return BUSINESS_STATUS_OF.get(referral.progress_referral_status, NOT_CONFIRMED)


def progress_body(referral: Referral) -> dict | None:
    """Referral and case status read from Primero (section 8.12); None while the feature is off."""
    if referral.progress_business_status:
        return {
            "business_status": referral.progress_business_status,
            "changed_at": referral.progress_changed_at.isoformat() if referral.progress_changed_at else None,
            "checked_at": referral.progress_checked_at.isoformat() if referral.progress_checked_at else None,
        }
    if not progress_enabled():
        return None
    return {
        "referral_status": referral.progress_referral_status or None,
        "case_status": referral.progress_case_status or None,
        "changed_at": referral.progress_changed_at.isoformat() if referral.progress_changed_at else None,
        "checked_at": referral.progress_checked_at.isoformat() if referral.progress_checked_at else None,
    }


def consent_body(referral: Referral, record=None) -> dict:
    """The consent response body: the referral's current consent, overlaid with the decision just recorded."""
    body = {
        "referral_ref": referral.referral_ref,
        "consent": {
            "status": referral.consent_status or None,
            "lawful_basis": referral.lawful_basis or None,
            "supervisor_authorised_by": referral.consent_authorised_by or None,
            "recorded_at": referral.consent_updated_at.isoformat() if referral.consent_updated_at else None,
        },
        "business_status": business_status(referral),
    }
    if record is not None:
        body["consent"].update(
            status=record.status,
            lawful_basis=record.lawful_basis,
            supervisor_authorised_by=record.authorised_by or None,
            recorded_by=record.recorded_by,
            recorded_at=record.created_at.isoformat(),
        )
        body["cancelled_operations"] = record.cancelled_count
    return body


def intake_body(op: Operation) -> dict:
    """The body for an accepted request: operation id, status and the URL to poll."""
    return {
        "operation_id": str(op.id),
        "referral_ref": op.referral.referral_ref,
        "status": op.status,
        "business_status": business_status(op.referral),
        "progress": progress_body(op.referral),
        "status_url": reverse("primero-operation", args=[op.id]),
    }


def operation_body(op: Operation) -> dict:
    """The GET /operations/{id} body; the Needs Action detail appears only on needs_action or unresolved."""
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
        "business_status": business_status(op.referral),
        "progress": progress_body(op.referral),
        "primero_case_display_id": op.referral.primero_case_display_id,
        "attempts": op.attempt_count,
        "needs_action": needs_action,
        "updated_at": op.updated_at.isoformat(),
    }


def referral_body(referral: Referral) -> dict:
    """The GET /referrals/{referral_ref} body, with the latest operation of each type (None where none)."""
    latest = {}
    for op in referral.operations.order_by("-seq"):
        latest.setdefault(op.type, operation_body(op))
    return {
        "referral_ref": referral.referral_ref,
        "openchs_referral_id": referral.openchs_referral_id,
        "service_code": referral.service_code,
        "linkage_state": referral.linkage_state,
        "business_status": business_status(referral),
        "progress": progress_body(referral),
        "consent": {
            "status": referral.consent_status or None,
            "lawful_basis": referral.lawful_basis or None,
        },
        "emergency": referral.emergency,
        "partial": referral.partial,
        "primero_case_display_id": referral.primero_case_display_id,
        "latest_operations": {t: latest.get(t) for t in OperationType.values},
    }


def get_operation(client: ClientCredential, operation_id) -> Operation:
    """The client's own operation; another client's operation is 404, exactly as if it did not exist."""
    op = Operation.objects.select_related("referral").filter(client=client, id=operation_id).first()
    if op is None:
        raise ApiError(404, "not_found")
    return op


def get_referral(client: ClientCredential, referral_ref: str) -> Referral:
    """The client's own referral; another client's referral is 404, exactly as if it did not exist."""
    referral = Referral.objects.filter(client=client, referral_ref=referral_ref).first()
    if referral is None:
        raise ApiError(404, "not_found")
    return referral


# Status feed and callback body (section 6.4). Status data only, never case content.
FEED_DEFAULT_LIMIT = 100
FEED_MAX_LIMIT = 500
CALLBACK_EVENT_TYPE = "operation.status_changed"


class _SettledXmin(Func):
    """Lowest transaction id still running. Events below it can no longer be joined by a late commit."""

    template = "pg_snapshot_xmin(pg_current_snapshot())::text::bigint"
    output_field = BigIntegerField()


def encode_cursor(txid: int, event_id: int) -> str:
    """Encode a feed position (transaction id, event id) as an opaque, versioned cursor."""
    return base64.urlsafe_b64encode(json.dumps([1, txid, event_id]).encode()).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[int, int]:
    """Decode a feed cursor; anything malformed is a 400 with code `invalid_cursor`."""
    try:
        version, txid, event_id = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        if version != 1 or not all(type(n) is int and n >= 0 for n in (txid, event_id)):
            raise ValueError
    except (ValueError, TypeError, binascii.Error):
        raise ApiError(400, "malformed_request", [{"path": "changed_since", "code": "invalid_cursor"}]) from None
    return txid, event_id


def parse_limit(value: str | None) -> int:
    """The feed page size: the default when absent, otherwise a whole number from 1 to FEED_MAX_LIMIT."""
    if value is None:
        return FEED_DEFAULT_LIMIT
    if not (value.isascii() and value.isdecimal()) or not 1 <= int(value) <= FEED_MAX_LIMIT:
        raise ApiError(400, "malformed_request", [{"path": "limit", "code": "invalid"}])
    return int(value)


def event_body(event: StatusEvent) -> dict:
    """The status body of GET /operations/{id} plus the event id (stable, for deduplication).

    `change` says what changed: "status" (the operation's status) or "progress" (the referral's status
    in Primero, section 8.12). `status` is the operation status at this change; the other fields are the
    operation's current values, so the latest event of an operation is identical to GET /operations/{id}.
    """
    op = event.operation
    body = operation_body(op)
    # A superseded status event shows the status as it was, the rest is current. A progress event always
    # shows the operation as it is now.
    if event.kind == EventKind.STATUS and event.status != op.status:
        body.update(status=event.status, display_status=DISPLAY_STATUS[event.status], needs_action=None)
    return {
        **body,
        "change": event.kind,
        "event_id": str(event.event_uid),
        "occurred_at": event.occurred_at.isoformat(),
        "openchs_referral_id": op.referral.openchs_referral_id,
        **({"destination": event.destination_id or op.destination_id} if op.routing_scope else {}),
    }


def callback_body(event: StatusEvent) -> dict:
    """The status callback body (section 6.4): the feed event body with its type and timestamp."""
    return {"type": CALLBACK_EVENT_TYPE, "timestamp": event.occurred_at.isoformat(), "data": event_body(event)}


def status_feed(client: ClientCredential, changed_since: str | None, limit: int) -> dict:
    """This client's status events after the cursor, in (txid, id) order, settled events only.

    The order key is the writing transaction's id, not a timestamp or a sequence value taken inside
    the transaction, and a row is shown only when every lower transaction has finished. A change
    that commits late therefore appears in its place, never behind a cursor that already moved past.
    """
    events = StatusEvent.objects.filter(client=client, txid__lt=_SettledXmin())
    if changed_since:
        txid, event_id = decode_cursor(changed_since)
        events = events.filter(Q(txid__gt=txid) | Q(txid=txid, id__gt=event_id))
    page = list(events.select_related("operation__referral").order_by("txid", "id")[: limit + 1])
    more = len(page) > limit
    page = page[:limit]
    next_cursor = encode_cursor(page[-1].txid, page[-1].id) if page else changed_since
    return {"data": [event_body(e) for e in page], "next_cursor": next_cursor, "has_more": more}
