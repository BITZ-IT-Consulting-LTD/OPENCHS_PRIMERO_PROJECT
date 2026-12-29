"""Operator actions (System Design Document, section 8.10).

One function per action. Each locks the row, checks the allowed-from status, demands a
reason code from a fixed list, applies the change and writes an audit event as the
operator, all in one transaction. Reasons are codes, never free text, so case content
cannot leak into the audit trail. The optional evidence for "exists" is a short,
validated Primero display ID and is stored on the referral, not in the audit data.

Sending is never done here. Actions only move an operation back to `queued`; the worker
then runs it, and reconciles first whenever `last_error_class` is `uncertain`.
"""

import logging
import re

from django.db import models, transaction
from django.db.models.functions import Now

from primero.alerts import resolve_alert
from primero.audit.writer import record
from primero.crypto.payload import cipher
from primero.destinations import LEGACY_DESTINATION, destination_filter, destination_key
from primero.enums import (
    ActorType,
    AttemptOutcome,
    ErrorClass,
    LinkageState,
    NeedsActionCode,
    OperationStatus,
    OperationType,
    Step,
)
from primero.models import Operation, Outage
from primero.worker import circuit

log = logging.getLogger("primero.operator")

EVIDENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")


class OperatorActionError(Exception):
    """The action is refused; the message is safe to show to the operator."""


class ReasonCode(models.TextChoices):
    """The fixed reasons an operator may give for an action; free text is never accepted (section 8.10)."""

    PRIMERO_RECOVERED = "primero_recovered", "Primero is available again"
    CREDENTIALS_FIXED = "credentials_fixed", "Credentials or account fixed"
    CONFIG_FIXED = "config_fixed", "Configuration or mapping fixed"
    TRANSIENT_CLEARED = "transient_cleared", "Transient problem cleared"
    DUPLICATE_SUBMISSION = "duplicate_submission", "Duplicate submission"
    SUBMITTED_IN_ERROR = "submitted_in_error", "Submitted in error"
    WITHDRAWN_BY_OPENCHS = "withdrawn_by_openchs", "Withdrawn in OPENCHS"
    CHECKED_IN_PRIMERO = "checked_in_primero", "Checked directly in Primero"
    CONFIRMED_WITH_PRIMERO_ADMIN = "confirmed_with_primero_admin", "Confirmed with the Primero administrator"
    OTHER_DOCUMENTED = "other_documented", "Other, documented outside the gateway"


R = ReasonCode
RETRY_REASONS = (R.PRIMERO_RECOVERED, R.CREDENTIALS_FIXED, R.CONFIG_FIXED, R.TRANSIENT_CLEARED, R.OTHER_DOCUMENTED)
CANCEL_REASONS = (R.DUPLICATE_SUBMISSION, R.SUBMITTED_IN_ERROR, R.WITHDRAWN_BY_OPENCHS, R.OTHER_DOCUMENTED)
RESOLVE_REASONS = (R.CHECKED_IN_PRIMERO, R.CONFIRMED_WITH_PRIMERO_ADMIN, R.OTHER_DOCUMENTED)
CIRCUIT_REASONS = (R.PRIMERO_RECOVERED, R.CREDENTIALS_FIXED, R.CONFIG_FIXED, R.OTHER_DOCUMENTED)

REVALIDATE_REASONS = (R.CONFIG_FIXED, R.OTHER_DOCUMENTED)

RETRYABLE = (OperationStatus.FAILED, OperationStatus.RETRY_WAIT)
# needs_action codes where Primero gave a definite answer and a fix outside the gateway is the cure
# (section 10.3). uuid_conflict (a case that is not ours) and validation_* (the payload itself is
# wrong) are never retried.
RETRYABLE_CODES = (
    NeedsActionCode.FORBIDDEN,
    NeedsActionCode.NOT_FOUND,
    NeedsActionCode.REFERRAL_REFUSED,
    NeedsActionCode.FIELDS_NOT_SAVED,
)
# needs_action codes that a mapping fix can clear (section 8.10, Re-validate).
REVALIDATE_CODES = (
    NeedsActionCode.UNMAPPED_VALUE,
    NeedsActionCode.CONFIG_MISSING_TARGET,
    NeedsActionCode.REFERRAL_REFUSED,
)
CANCELLABLE = (OperationStatus.QUEUED, OperationStatus.RETRY_WAIT, OperationStatus.FAILED, OperationStatus.NEEDS_ACTION)


def _reason(code: str, allowed) -> str:
    if code not in allowed:
        raise OperatorActionError("A valid reason code is required.")
    return str(code)


def _locked(operation_id) -> Operation:
    qs = Operation.objects.select_for_update(of=("self", "referral")).select_related("referral")
    try:
        return qs.get(pk=operation_id)
    except Operation.DoesNotExist:
        raise OperatorActionError("Operation not found.") from None


def _close_alerts(op: Operation) -> None:
    resolve_alert(f"needs_action:{op.id}")
    resolve_alert(f"failed:{op.id}")


def retry_now(operation_id, actor: str, reason_code: str, *, dry_run: bool = False) -> Operation:
    """failed or retry_wait -> queued, due now, retry budget reset.

    A needs_action operation with a retryable code (forbidden, not_found, referral_refused, fields_not_saved)
    is also accepted while its payload is still held. Retry never calls Primero: the worker
    reconciles first whenever `last_error_class` is `uncertain`, and a needs_action
    operation that ever had an uncertain attempt at its current step is marked uncertain
    again, so the reconciliation read happens before anything is resent. The create always
    uses the deterministic UUID, so a resend cannot make a second case.
    With dry_run the checks run and nothing is written.
    """
    reason = _reason(reason_code, RETRY_REASONS)
    with transaction.atomic():
        op = _locked(operation_id)
        extra: dict = {}
        if op.status == OperationStatus.NEEDS_ACTION:
            if op.needs_action_code not in RETRYABLE_CODES:
                raise OperatorActionError(
                    "Retry now needs status failed or retry wait, or Needs Action with code "
                    + ", ".join(RETRYABLE_CODES)
                    + "."
                )
            if not op.payload_ciphertext:
                raise OperatorActionError("The payload is no longer held; resubmit from OPENCHS.")
            extra = {"needs_action_code": None, "needs_action_detail": None}
            if op.attempts.filter(step=op.step, outcome=AttemptOutcome.UNCERTAIN).exists():
                extra["last_error_class"] = ErrorClass.UNCERTAIN
        elif op.status not in RETRYABLE:
            raise OperatorActionError(f"Retry now needs status failed or retry wait, not {op.status}.")
        previous = op.status
        if dry_run:
            return op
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
            "manual_retry",
            ActorType.OPERATOR,
            actor,
            referral=op.referral,
            operation=op,
            data={
                "previous_status": previous,
                "status": OperationStatus.QUEUED,
                "step": op.step,
                "reason_code": reason,
                **({"needs_action_code": op.needs_action_code} if extra else {}),
            },
        )
        _close_alerts(op)
    log.info("operation %s: manual retry from %s", op.id, previous)
    op.refresh_from_db()
    return op


def revalidate(operation_id, actor: str, reason_code: str, *, dry_run: bool = False) -> Operation:
    """needs_action (mapping problem) -> queued, after checking the held payload against the current mapping.

    The original OPENCHS request is not stored (only the encrypted, already mapped payload,
    section 5), so case data cannot be mapped again: `unmapped_value` and
    `config_missing_target` must be fixed in OPENCHS and resubmitted. What the mapping still
    controls after intake is the referral recipient and service, so `referral_refused` is
    re-validated by rebuilding that part from the current mapping and re-encrypting. The
    operation is re-queued only if the mapping loads, the drift check is not blocking, the
    service is active and something actually changed. No Primero value is invented.
    """
    from primero.mapping import activation, drift
    from primero.mapping.config import MappingConfigError, get_mapping

    reason = _reason(reason_code, REVALIDATE_REASONS)
    with transaction.atomic():
        op = _locked(operation_id)
        if op.status != OperationStatus.NEEDS_ACTION or op.needs_action_code not in REVALIDATE_CODES:
            raise OperatorActionError("Re-validate needs Needs Action with a mapping code.")
        if op.needs_action_code != NeedsActionCode.REFERRAL_REFUSED or op.type != OperationType.CREATE_REFERRAL:
            raise OperatorActionError(
                "The original request is not kept, so this cannot be mapped again. Fix it in OPENCHS and resubmit."
            )
        if not op.payload_ciphertext:
            raise OperatorActionError("The payload is no longer held; resubmit from OPENCHS.")
        try:
            cfg = activation.active_mapping(op.routing_scope) if op.routing_scope else get_mapping()
        except (MappingConfigError, OSError):
            raise OperatorActionError("The mapping file is not valid; fix it first.") from None
        if not op.routing_scope and drift.sending_blocked():
            raise OperatorActionError("The drift check found blocking problems; clear them first.")
        service = cfg.services.get(op.referral.service_code)
        if not service or not service["active"] or not service.get("transitioned_to"):
            raise OperatorActionError("The service is not active in the current mapping.")
        payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
        part = dict(payload["referral"]["data"])
        part.update(
            transitioned_to=service["transitioned_to"],
            service=service["service_type"],
            notes=cfg.referral["notes_template"].format(referral_ref=op.referral.referral_ref),
        )
        if part == payload["referral"]["data"]:
            raise OperatorActionError("The current mapping gives the same recipient and service; nothing changed.")
        previous = op.status
        if dry_run:
            return op
        payload["referral"]["data"] = part
        ciphertext, key_id = cipher().encrypt(payload)
        Operation.objects.filter(pk=op.pk).update(
            status=OperationStatus.QUEUED,
            retries_used=0,
            next_attempt_at=Now(),
            payload_ciphertext=ciphertext,
            payload_key_id=key_id,
            mapping_version=cfg.version,
            mapping_hash=cfg.hash,
            needs_action_code=None,
            needs_action_detail=None,
            last_error_class=None,
            lease_owner=None,
            lease_until=None,
            updated_at=Now(),
        )
        record(
            "revalidated",
            ActorType.OPERATOR,
            actor,
            referral=op.referral,
            operation=op,
            data={
                "previous_status": previous,
                "status": OperationStatus.QUEUED,
                "step": op.step,
                "reason_code": reason,
                "needs_action_code": op.needs_action_code,
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
            },
        )
        _close_alerts(op)
    log.info("operation %s: re-validated and re-queued", op.id)
    op.refresh_from_db()
    return op


def cancel(operation_id, actor: str, reason_code: str) -> Operation:
    """Any non-terminal status before create_case succeeded -> cancelled, payload removed.

    `unresolved` is refused: the case may already exist in Primero. The operator resolves
    it first (section 8.10); no state shows the case absent while the operation is still
    unresolved, because a reconciliation that finds it absent resends in the same run.
    `sending` is refused: a worker holds the operation.
    """
    reason = _reason(reason_code, CANCEL_REASONS)
    with transaction.atomic():
        op = _locked(operation_id)
        if op.status == OperationStatus.UNRESOLVED:
            raise OperatorActionError(
                "Resolve the uncertain outcome first: the case may already exist in Primero, "
                "so an unresolved operation cannot be cancelled."
            )
        if op.status not in CANCELLABLE:
            raise OperatorActionError(f"Cancel is not possible from status {op.status}.")
        first_step = Step.SEND if op.step == Step.SEND else Step.CREATE_CASE
        if op.type == OperationType.CREATE_REFERRAL and (
            op.step != first_step or (op.step == Step.SEND and op.attempts.exists())
        ):
            raise OperatorActionError(
                "The case already exists in Primero, so this referral can no longer be cancelled."
            )
        previous = op.status
        Operation.objects.filter(pk=op.pk).update(
            status=OperationStatus.CANCELLED,
            payload_ciphertext=None,
            payload_key_id=None,
            lease_owner=None,
            lease_until=None,
            needs_action_code=None,
            needs_action_detail=None,
            completed_at=Now(),
            updated_at=Now(),
        )
        record(
            "cancelled",
            ActorType.OPERATOR,
            actor,
            referral=op.referral,
            operation=op,
            data={
                "previous_status": previous,
                "status": OperationStatus.CANCELLED,
                "step": op.step,
                "reason_code": reason,
            },
        )
        _close_alerts(op)
    log.info("operation %s: cancelled from %s", op.id, previous)
    op.refresh_from_db()
    return op


def resolve_uncertain(operation_id, actor: str, reason_code: str, *, exists: bool, evidence_ref: str = "") -> Operation:
    """unresolved -> queued, continuing from the right step.

    exists=True: the uncertain call took effect, so the operation moves to the next step
    and the call is never repeated. A create_case step needs the Primero display ID as
    evidence. exists=False: the call did not take effect and is sent again from the same
    step (same deterministic UUID). Either way the operator's answer replaces the
    worker's reconciliation read (`last_error_class` is cleared).
    """
    reason = _reason(reason_code, RESOLVE_REASONS)
    evidence = (evidence_ref or "").strip()
    if evidence and not EVIDENCE_PATTERN.match(evidence):
        raise OperatorActionError(
            "The evidence reference must be a short Primero display ID (letters, digits, . _ / -)."
        )
    with transaction.atomic():
        op = _locked(operation_id)
        rest_write = op.step == Step.SEND
        rest_ambiguous = (
            rest_write
            and op.status == OperationStatus.NEEDS_ACTION
            and op.needs_action_code == NeedsActionCode.RECONCILE_AMBIGUOUS
        )
        if op.status != OperationStatus.UNRESOLVED and not rest_ambiguous:
            raise OperatorActionError(f"Resolve needs status unresolved, not {op.status}.")
        previous = op.status
        fields: dict = {}
        if rest_ambiguous:
            fields.update(needs_action_code=None, needs_action_detail=None)
        referral = op.referral
        if exists and rest_write:
            if not evidence:
                raise OperatorActionError("Enter a short evidence reference for the confirmed destination write.")
            fields["step"] = Step.DONE
            if op.type == OperationType.CREATE_REFERRAL:
                referral.linkage_state = LinkageState.REFERRED
        elif exists:
            if op.type != OperationType.CREATE_REFERRAL:
                raise OperatorActionError("Only a Create Referral operation can be resolved as existing.")
            if op.step == Step.CREATE_CASE:
                if not evidence:
                    raise OperatorActionError("The Primero display ID of the existing case is required as evidence.")
                fields["step"] = Step.REFER
                referral.linkage_state = LinkageState.CASE_CREATED
            elif op.step == Step.REFER:
                fields["step"] = Step.FETCH_DISPLAY_ID
                referral.linkage_state = LinkageState.REFERRED
            # fetch_display_id is a read and is simply repeated.
            if evidence:
                referral.primero_case_display_id = evidence
        elif referral.linkage_state == LinkageState.UNRESOLVED:
            referral.linkage_state = (
                LinkageState.PENDING if op.step in (Step.CREATE_CASE, Step.SEND) else LinkageState.CASE_CREATED
            )
        referral.save(update_fields=["primero_case_display_id", "linkage_state", "updated_at"])
        Operation.objects.filter(pk=op.pk).update(
            status=OperationStatus.QUEUED,
            last_error_class=None,
            retries_used=0,
            next_attempt_at=Now(),
            lease_owner=None,
            lease_until=None,
            updated_at=Now(),
            **fields,
        )
        record(
            "manual_resolve",
            ActorType.OPERATOR,
            actor,
            referral=referral,
            operation=op,
            data={
                "previous_status": previous,
                "status": OperationStatus.QUEUED,
                "step": fields.get("step", op.step),
                "resolution": "exists" if exists else "absent",
                "reason_code": reason,
            },
        )
        _close_alerts(op)
    log.info("operation %s: resolved as %s", op.id, "exists" if exists else "absent")
    op.refresh_from_db()
    return op


def clear_circuit(actor: str, reason_code: str, *, destination_id: str = LEGACY_DESTINATION) -> str:
    """open or half_open -> closed (also clears an authentication pause). Returns the previous state."""
    reason = _reason(reason_code, CIRCUIT_REASONS)
    with transaction.atomic():
        row = circuit._locked_state(destination_id)
        previous = row.value["state"]
        if previous == circuit.CLOSED:
            raise OperatorActionError("The circuit is already closed.")
        row.value = {"state": circuit.CLOSED, "failures": 0}
        row.save()
        Outage.objects.filter(destination_filter(destination_id), closed_at__isnull=True).update(closed_at=Now())
        record(
            "circuit_closed",
            ActorType.OPERATOR,
            actor,
            data={"previous_status": previous, "status": circuit.CLOSED, "reason_code": reason},
        )
        resolve_alert(destination_key(circuit.ALERT_KEY, destination_id))
    log.info("circuit cleared by operator (was %s)", previous)
    return previous
