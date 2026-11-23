"""Intake of Create Referral requests (System Design Document, section 8.2).

The request is mapped and validated synchronously, so OPENCHS learns about every
problem at once. Accepted work is persisted with its encrypted payload in one
transaction and delivered later by the worker.
"""

import hashlib
import json
import logging
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction

from primero.api.errors import ApiError
from primero.audit.writer import record
from primero.crypto.payload import cipher
from primero.enums import ActorType, LinkageState, OperationStatus, OperationType, Step
from primero.identifiers import new_referral_ref, primero_case_uuid
from primero.mapping.config import MappingConfig, MappingConfigError, get_mapping
from primero.mapping.engine import build_create, build_update
from primero.models import ClientCredential, Operation, Referral

from .queries import get_referral, intake_body

log = logging.getLogger("primero.submission")


@dataclass(frozen=True)
class SubmissionResult:
    body: dict
    http_status: int


def fingerprint(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def active_mapping() -> MappingConfig:
    try:
        return get_mapping()
    except (MappingConfigError, OSError):
        raise ApiError(503, "not_ready") from None


def _encrypt(bundle: dict) -> tuple[bytes, int]:
    try:
        return cipher().encrypt(bundle)
    except ImproperlyConfigured:
        log.error("payload encryption keys are not configured; refusing intake")
        raise ApiError(503, "not_ready") from None


def check_create(body: dict) -> tuple[MappingConfig, list[dict]]:
    """Dry run of the create checks: the same mapping and rules as a real submission, nothing stored."""
    cfg = active_mapping()
    result = build_create(body, cfg, "LSR-VALIDATE")
    issues = [issue.as_dict() for issue in result.issues]
    return cfg, [
        {"path": "referral.service_code", "code": "inactive"} if i["code"] == "service_inactive" else i for i in issues
    ]


def submit_create_referral(client: ClientCredential, idempotency_key: str, body: dict) -> SubmissionResult:
    fp = fingerprint(body)
    replay = _replay(client, idempotency_key, fp)
    if replay:
        return replay

    cfg = active_mapping()
    referral_in = body["referral"]
    service = cfg.services.get(referral_in["service_code"])
    if not service or not service["active"]:
        raise ApiError(422, "service_inactive", [{"path": "referral.service_code", "code": "inactive"}])

    referral_ref = new_referral_ref()
    result = build_create(body, cfg, referral_ref)
    if not result.ok:
        record(
            "validation_rejected",
            ActorType.CLIENT,
            client.name,
            data={"count": len(result.issues), "mapping_version": cfg.version},
        )
        raise ApiError(422, "validation_failed", [issue.as_dict() for issue in result.issues])

    ciphertext, key_id = _encrypt(result.payload_bundle)
    try:
        with transaction.atomic():
            referral = Referral.objects.create(
                referral_ref=referral_ref,
                client=client,
                openchs_case_id=str(body["case"]["id"]),
                openchs_referral_id=referral_in["openchs_referral_id"],
                service_code=referral_in["service_code"],
                primero_case_uuid=primero_case_uuid(client.name, referral_in["openchs_referral_id"]),
                created_by=referral_in["initiated_by"],
            )
            op = Operation.objects.create(
                referral=referral,
                client=client,
                type=OperationType.CREATE_REFERRAL,
                idempotency_key=idempotency_key,
                request_fingerprint=fp,
                status=OperationStatus.QUEUED,
                step=Step.CREATE_CASE,
                mapping_version=cfg.version,
                mapping_hash=cfg.hash,
                payload_ciphertext=ciphertext,
                payload_key_id=key_id,
                subform_ids=result.subform_ids,
                initiated_by=referral_in["initiated_by"],
            )
            audit = {"service_code": referral.service_code, "mapping_version": cfg.version, "mapping_hash": cfg.hash}
            record("referral_submitted", ActorType.CLIENT, client.name, referral=referral, operation=op, data=audit)
            record(
                "operation_queued",
                ActorType.CLIENT,
                client.name,
                referral=referral,
                operation=op,
                data={"status": op.status, "step": op.step},
            )
    except IntegrityError as exc:
        # A concurrent request with the same key won the race: answer with its result.
        replay = _replay(client, idempotency_key, fp)
        if replay:
            return replay
        if _constraint(exc) == "uq_referral_client_ref":
            raise ApiError(
                409, "duplicate_referral", [{"path": "referral.openchs_referral_id", "code": "already_submitted"}]
            ) from None
        raise

    op.refresh_from_db()
    return SubmissionResult(intake_body(op), 202)


def submit_update(client: ClientCredential, referral_ref: str, idempotency_key: str, body: dict) -> SubmissionResult:
    """Intake of Send Update (sections 6.3, 8.6). Same idempotency and error rules as Create Referral."""
    referral = get_referral(client, referral_ref)
    fp = fingerprint({"referral_ref": referral_ref, "body": body})
    replay = _replay(client, idempotency_key, fp)
    if replay:
        return replay
    if referral.linkage_state != LinkageState.REFERRED:
        raise ApiError(409, "referral_not_linked")

    cfg = active_mapping()
    update = body["update"]
    result = build_update(body, cfg)
    if not result.ok:
        record(
            "validation_rejected",
            ActorType.CLIENT,
            client.name,
            referral=referral,
            data={"count": len(result.issues), "mapping_version": cfg.version},
        )
        raise ApiError(422, "validation_failed", [issue.as_dict() for issue in result.issues])

    ciphertext, key_id = _encrypt(result.payload_bundle)
    try:
        with transaction.atomic():
            op = Operation.objects.create(
                referral=referral,
                client=client,
                type=OperationType.SEND_UPDATE,
                update_type=update["type"],
                idempotency_key=idempotency_key,
                request_fingerprint=fp,
                status=OperationStatus.QUEUED,
                step=Step.PATCH,
                mapping_version=cfg.version,
                mapping_hash=cfg.hash,
                payload_ciphertext=ciphertext,
                payload_key_id=key_id,
                subform_ids=result.subform_ids,
                initiated_by=update["initiated_by"],
            )
            audit = {"update_type": update["type"], "mapping_version": cfg.version, "mapping_hash": cfg.hash}
            record("update_submitted", ActorType.CLIENT, client.name, referral=referral, operation=op, data=audit)
            record(
                "operation_queued",
                ActorType.CLIENT,
                client.name,
                referral=referral,
                operation=op,
                data={"status": op.status, "step": op.step},
            )
    except IntegrityError:
        replay = _replay(client, idempotency_key, fp)
        if replay:
            return replay
        raise

    op.refresh_from_db()
    return SubmissionResult(intake_body(op), 202)


def _replay(client, idempotency_key, fp) -> SubmissionResult | None:
    existing = (
        Operation.objects.select_related("referral").filter(client=client, idempotency_key=idempotency_key).first()
    )
    if existing is None:
        return None
    if existing.request_fingerprint != fp:
        raise ApiError(422, "idempotency_key_reused")
    return SubmissionResult(intake_body(existing), 200)


def _constraint(exc: IntegrityError) -> str | None:
    return getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
