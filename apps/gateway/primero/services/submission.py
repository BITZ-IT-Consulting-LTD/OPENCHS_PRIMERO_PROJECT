"""Intake of Create Referral, Send Update and consent decisions (System Design Document, sections 6.3, 8.2).

Each request is checked and mapped synchronously. Structural problems (a missing or
wrongly typed field) are reported first; once the structure is valid, every field problem
is reported at once. Accepted work is persisted with its encrypted payload in one
transaction and delivered later by the worker.
"""

import hashlib
import json
import logging
import unicodedata
import uuid
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Now

from primero.api.errors import ApiError
from primero.audit.writer import record
from primero.crypto.binding import bind
from primero.crypto.payload import cipher
from primero.enums import (
    CONSENT_STOPS_UPDATES,
    ActorType,
    LinkageState,
    OperationStatus,
    OperationType,
    Step,
    UpdateType,
)
from primero.identifiers import new_referral_ref
from primero.mapping.config import MappingConfig, MappingConfigError, get_mapping
from primero.mapping.engine import Issue, build_create, build_update
from primero.models import ClientCredential, ConsentRecord, Operation, Referral

from .queries import consent_body, get_referral, intake_body
from .routes import (
    checked_profile,
    choose_route,
    legacy_route,
    require_route,
    require_source_contract,
    route_connector,
    route_mapping,
)
from .safeguarding import create_issues, decision_issues, update_issues

log = logging.getLogger("primero.submission")


@dataclass(frozen=True)
class SubmissionResult:
    """The response body and HTTP status of an intake request: 202 when newly accepted, otherwise 200."""

    body: dict
    http_status: int


def fingerprint(body: dict) -> str:
    """SHA-256 of the canonical JSON of a request, used to detect a reused idempotency key."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def active_mapping() -> MappingConfig:
    """The active global mapping, or 503 `not_ready` when none can be loaded."""
    try:
        return get_mapping()
    except (MappingConfigError, OSError):
        raise ApiError(503, "not_ready") from None


def _encrypt(bundle: dict, operation_id: uuid.UUID, case_uuid: uuid.UUID) -> tuple[bytes, int]:
    """Encrypt the mapped bundle, bound to its operation and case (the worker checks both before sending)."""
    try:
        return cipher().encrypt(bind(bundle, operation_id, case_uuid))
    except ImproperlyConfigured:
        log.error("payload encryption keys are not configured; refusing intake")
        raise ApiError(503, "not_ready") from None


def check_create(body: dict, client=None, *, expected_profile=None) -> tuple[MappingConfig, list[dict]]:
    """Dry run of the create checks: the same mapping and rules as a real submission, nothing stored."""
    route = choose_route(client, body["referral"]) if client else None
    if route:
        require_route(route, OperationType.CREATE_REFERRAL)
    confirm_profile(route, expected_profile)
    cfg = route_mapping(route) if route else active_mapping()
    result = prepare_create(body, cfg, "LSR-VALIDATE", route=route)
    if route and result.ok:
        route_connector(route)
    issues = [issue.as_dict() for issue in result.issues]
    return cfg, [
        {"path": "referral.service_code", "code": "inactive"} if i["code"] == "service_inactive" else i for i in issues
    ]


def is_rest(route) -> bool:
    """Whether the route delivers to a REST destination."""
    return route is not None and route.destination.connector_type == "rest"


def confirm_profile(route, expected_profile):
    """Answer 503 `not_ready` when the route's envelope profile is not the one the request was validated against."""
    if expected_profile is not None and checked_profile(route) != expected_profile:
        raise ApiError(503, "not_ready")


def prepare_create(body, cfg, referral_ref, *, route=None, trace=False):
    """Map and check a create request under the route's consent rules; nothing is stored or sent."""
    profile = checked_profile(route)
    issues = create_issues(
        body["referral"].get("consent"),
        required=profile.consent_required,
        allow_vital_interests=profile.allow_vital_interests,
    )
    return build_create(body, cfg, referral_ref, trace=trace, rest=is_rest(route), safeguarding=issues)


def prepare_update(body, cfg, *, route=None, trace=False):
    """Map and check an update request under the route's consent rules; nothing is stored or sent."""
    profile = checked_profile(route)
    issues = update_issues(body.get("consent"), allow_vital_interests=profile.allow_vital_interests)
    return build_update(body, cfg, trace=trace, rest=is_rest(route), safeguarding=issues)


def _nfc(value) -> str:
    return unicodedata.normalize("NFC", str(value))


def _referral_id_for_intake(client: ClientCredential, raw: str, scope: int = 0) -> str:
    """The OPENCHS referral id as stored and used for the case UUID.

    New ids are NFC-normalised, so the same text typed or composed differently is one referral.
    An id already stored in another form keeps that form (its `primero_case_uuid` was derived
    from it, and changing the derivation for stored ids would break reconciliation).
    """
    normalised = _nfc(raw)
    if normalised == raw:
        return raw
    stored = (
        Referral.objects.filter(client=client, routing_scope=scope, openchs_referral_id__in=[raw, normalised])
        .values_list("openchs_referral_id", flat=True)
        .first()
    )
    return stored or normalised


def _lock_case(client: ClientCredential, case_id: str, scope: int = 0) -> None:
    """Serialise intake for one (client, case id) until the transaction ends (section 6.3, one referral per case)."""
    namespace = f"{client.pk}:{scope}" if scope else str(client.pk)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"referral-case:{namespace}:{case_id}"]
        )


def _refuse_second_referral(client: ClientCredential, case_id: str, referral_id: str, scope: int = 0) -> None:
    """One live referral per OPENCHS case until re-referral is defined: a second one would open a second Primero case.

    A referral whose create operations were all cancelled never reached Primero and does not count.
    Must run after `_lock_case`, in the transaction that creates the referral.
    """
    live_create = Operation.objects.filter(referral=OuterRef("pk"), type=OperationType.CREATE_REFERRAL).exclude(
        status=OperationStatus.CANCELLED
    )
    existing = (
        Referral.objects.filter(client=client, routing_scope=scope, openchs_case_id=case_id)
        .exclude(openchs_referral_id=referral_id)
        .filter(Exists(live_create))
        .order_by("created_at")
        .first()
    )
    if existing:
        raise ApiError(
            409,
            "case_already_referred",
            [{"path": "case.id", "code": "already_referred", "referral_ref": existing.referral_ref}],
        )


def submit_create_referral(
    client: ClientCredential, idempotency_key: str, body: dict, *, expected_profile=None
) -> SubmissionResult:
    """Accept a Create Referral and queue it for the worker (sections 6.3, 8.2); nothing is sent here.

    A resend with the same idempotency key and body replays the stored result, and a different body under
    that key is 422. A concurrent duplicate that loses the race gets the winner's result. Only one live
    referral per OPENCHS case is allowed (409), and an OPENCHS referral ID already submitted is 409. A
    referral whose creates were all cancelled is reused with the same reference and case UUID. The payload
    is stored encrypted and bound to its operation and case, and the referral, operation and audit events
    are written in one transaction.
    """
    referral_in = body["referral"]
    explicit_route = choose_route(client, referral_in)
    scope = explicit_route.pk if explicit_route else 0
    fp = fingerprint(body)
    # A resend of an accepted request replays its stored result, even if the route's profile changed since.
    replay = _replay(client, idempotency_key, fp, scope)
    if replay:
        return replay
    confirm_profile(explicit_route, expected_profile)

    if explicit_route:
        require_route(explicit_route, OperationType.CREATE_REFERRAL)
    cfg = route_mapping(explicit_route) if explicit_route else active_mapping()
    rest = is_rest(explicit_route)
    service = cfg.services.get(referral_in["service_code"])
    if not rest and (not service or not service["active"]):
        raise ApiError(422, "service_inactive", [{"path": "referral.service_code", "code": "inactive"}])

    agent = referral_in["initiated_by"]
    referral_ref = new_referral_ref()
    result = prepare_create(body, cfg, referral_ref, route=explicit_route)
    if not result.ok:
        record(
            "validation_rejected",
            ActorType.CLIENT,
            agent,
            data={"count": len(result.issues), "mapping_version": cfg.version, "openchs_client": client.name},
        )
        raise ApiError(422, "validation_failed", [issue.as_dict() for issue in result.issues])

    openchs_referral_id = _referral_id_for_intake(client, referral_in["openchs_referral_id"], scope)
    case_id = _nfc(body["case"].get("id", ""))
    connector = route_connector(explicit_route)
    case_uuid = connector.remote_id(client.name, openchs_referral_id)
    operation_id = uuid.uuid4()
    ciphertext, key_id = _encrypt(result.payload_bundle, operation_id, case_uuid)
    consent = referral_in.get("consent") or {}
    decision = {
        "consent_status": consent.get("status", ""),
        "lawful_basis": consent.get("lawful_basis", ""),
        "consent_obtained_from": consent.get("obtained_from") or "",
        "consent_authorised_by": (consent.get("supervisor_authorised_by") or "").strip(),
        "consent_updated_at": Now() if consent else None,
        "emergency": bool(referral_in.get("emergency")),
        "partial": bool(referral_in.get("partial")),
        "supervisor_consulted": bool(referral_in.get("supervisor_consulted")),
        "confirmed_at": referral_in["confirmed_at"],
    }
    try:
        with transaction.atomic():
            route = (
                require_route(explicit_route, OperationType.CREATE_REFERRAL, locked=True) if explicit_route else None
            )
            if case_id:
                _lock_case(client, case_id, scope)
                _refuse_second_referral(client, case_id, openchs_referral_id, scope)
            route = route or legacy_route(client, referral_in["service_code"])
            resubmission = _cancelled_referral(client, openchs_referral_id, scope)
            if resubmission:
                # Same deterministic case UUID and the same referral_ref: the earlier create was cancelled
                # before any case existed. The referral notes must name the ref OPENCHS already holds.
                result = prepare_create(body, cfg, resubmission.referral_ref, route=explicit_route)
                ciphertext, key_id = _encrypt(result.payload_bundle, operation_id, case_uuid)
                Referral.objects.filter(pk=resubmission.pk).update(
                    openchs_case_id=case_id,
                    service_code=referral_in["service_code"],
                    route=route,
                    destination_id=route.destination_id,
                    created_by=agent,
                    **decision,
                )
                referral = Referral.objects.get(pk=resubmission.pk)
            else:
                referral = Referral.objects.create(
                    referral_ref=referral_ref,
                    client=client,
                    routing_scope=scope,
                    openchs_case_id=case_id,
                    openchs_referral_id=openchs_referral_id,
                    service_code=referral_in["service_code"],
                    route=route,
                    destination_id=route.destination_id,
                    primero_case_uuid=case_uuid,
                    created_by=agent,
                    **decision,
                )
            op = Operation.objects.create(
                id=operation_id,
                referral=referral,
                client=client,
                type=OperationType.CREATE_REFERRAL,
                routing_scope=scope,
                route=route,
                destination_id=route.destination_id,
                idempotency_key=idempotency_key,
                request_fingerprint=fp,
                status=OperationStatus.QUEUED,
                step=connector.steps(OperationType.CREATE_REFERRAL)[0],
                mapping_version=cfg.version,
                mapping_hash=cfg.hash,
                payload_ciphertext=ciphertext,
                payload_key_id=key_id,
                subform_ids=result.subform_ids,
                initiated_by=agent,
            )
            audit = {
                "service_code": referral.service_code,
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
                "openchs_client": client.name,
                **({"consent_status": consent["status"], "lawful_basis": consent["lawful_basis"]} if consent else {}),
                "authorised_by": decision["consent_authorised_by"],
                "emergency": decision["emergency"],
                "partial": decision["partial"],
                "supervisor_consulted": decision["supervisor_consulted"],
                "confirmed_at": referral_in["confirmed_at"].isoformat(),
                "initiated_by": agent,
            }
            if resubmission:
                audit["reason_code"] = "resubmitted_after_cancel"
            if result.partial_missing:
                audit["partial_missing_count"] = len(result.partial_missing)
                audit["partial_missing_targets"] = result.partial_missing
            record("referral_submitted", ActorType.CLIENT, agent, referral=referral, operation=op, data=audit)
            record(
                "operation_queued",
                ActorType.CLIENT,
                agent,
                referral=referral,
                operation=op,
                data={"status": op.status, "step": op.step, "openchs_client": client.name},
            )
    except IntegrityError as exc:
        # A concurrent request with the same key won the race: answer with its result.
        replay = _replay(client, idempotency_key, fp, scope)
        if replay:
            return replay
        if _constraint(exc) in ("uq_referral_client_ref", "uq_referral_case_uuid_original"):
            raise ApiError(
                409, "duplicate_referral", [{"path": "referral.openchs_referral_id", "code": "already_submitted"}]
            ) from None
        raise

    op.refresh_from_db()
    return SubmissionResult(intake_body(op), 202)


def submit_update(client: ClientCredential, referral_ref: str, idempotency_key: str, body: dict) -> SubmissionResult:
    """Intake of Send Update (sections 6.3, 8.6). Same idempotency and error rules as Create Referral."""
    referral = get_referral(client, referral_ref)
    scope = referral.routing_scope
    fp = fingerprint({"referral_ref": referral_ref, "body": body})
    replay = _replay(client, idempotency_key, fp, scope)
    if replay:
        return replay
    if consent_blocks_updates(referral):
        # The stored decision wins over any `consent` object in the request (v2.9 7.3).
        record(
            "validation_rejected",
            ActorType.CLIENT,
            body["update"]["initiated_by"],
            referral=referral,
            data={"count": 1, "reason_code": "consent_withdrawn", "openchs_client": client.name},
        )
        raise ApiError(422, "consent_withdrawn", [{"path": "consent.status", "code": "consent_withdrawn"}])
    if referral.linkage_state != LinkageState.REFERRED:
        raise ApiError(409, "referral_not_linked")

    route = referral.route if scope else None
    update = body["update"]
    if route:
        require_source_contract(client)
        for supplied in (update.get("route_code"), update.get("service_code")):
            if supplied and supplied != route.code:
                raise ApiError(422, "service_inactive", [{"path": "update.route_code", "code": "mismatch"}])
        require_route(route, OperationType.SEND_UPDATE)
    elif update.get("route_code"):
        raise ApiError(422, "service_inactive", [{"path": "update.route_code", "code": "inactive"}])
    cfg = route_mapping(route) if route else active_mapping()
    agent = update["initiated_by"]
    result = prepare_update(body, cfg, route=route)
    if not result.ok:
        record(
            "validation_rejected",
            ActorType.CLIENT,
            agent,
            referral=referral,
            data={"count": len(result.issues), "mapping_version": cfg.version, "openchs_client": client.name},
        )
        raise ApiError(422, "validation_failed", [issue.as_dict() for issue in result.issues])

    connector = route_connector(route)
    operation_id = uuid.uuid4()
    ciphertext, key_id = _encrypt(result.payload_bundle, operation_id, referral.primero_case_uuid)
    try:
        with transaction.atomic():
            if route:
                require_route(route, OperationType.SEND_UPDATE, locked=True)
            # Lock the referral before scheduling the update: operation `seq` is allocated at insert, so updates for one
            # referral are numbered in the order they commit (section 11.3), and a consent decision that
            # committed meanwhile is seen here.
            referral = Referral.objects.select_for_update().get(pk=referral.pk)
            if consent_blocks_updates(referral):
                raise ApiError(422, "consent_withdrawn", [{"path": "consent.status", "code": "consent_withdrawn"}])
            op = Operation.objects.create(
                id=operation_id,
                referral=referral,
                client=client,
                type=OperationType.SEND_UPDATE,
                routing_scope=scope,
                route_id=referral.route_id,
                destination_id=referral.destination_id,
                update_type=update["type"],
                idempotency_key=idempotency_key,
                request_fingerprint=fp,
                status=OperationStatus.QUEUED,
                step=connector.steps(OperationType.SEND_UPDATE)[0],
                mapping_version=cfg.version,
                mapping_hash=cfg.hash,
                payload_ciphertext=ciphertext,
                payload_key_id=key_id,
                subform_ids=result.subform_ids,
                initiated_by=update["initiated_by"],
            )
            audit = {
                "update_type": update["type"],
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
                "openchs_client": client.name,
                "initiated_by": agent,
            }
            record("update_submitted", ActorType.CLIENT, agent, referral=referral, operation=op, data=audit)
            record(
                "operation_queued",
                ActorType.CLIENT,
                agent,
                referral=referral,
                operation=op,
                data={"status": op.status, "step": op.step, "openchs_client": client.name},
            )
            if update["type"] == UpdateType.COMPLETE_PARTIAL and referral.partial:
                Referral.objects.filter(pk=referral.pk).update(partial=False)
    except IntegrityError:
        replay = _replay(client, idempotency_key, fp, scope)
        if replay:
            return replay
        raise

    op.refresh_from_db()
    return SubmissionResult(intake_body(op), 202)


def has_vital_interests_override(referral: Referral) -> bool:
    """Whether the referral rests on vital interests with a named supervisor, on a route that allows it."""
    if referral.lawful_basis != "vital_interests" or not referral.consent_authorised_by.strip():
        return False
    return checked_profile(referral.route).allow_vital_interests


def consent_blocks_updates(referral: Referral) -> bool:
    """Withdrawn or declined consent stops further updates, unless vital interests with a named supervisor."""
    return referral.consent_status in CONSENT_STOPS_UPDATES and not has_vital_interests_override(referral)


def _cancelled_referral(client: ClientCredential, openchs_referral_id: str, scope: int = 0) -> Referral | None:
    """A referral whose create operations were all cancelled before any Primero case existed (resubmission)."""
    referral = (
        Referral.objects.select_for_update()
        .filter(
            client=client,
            routing_scope=scope,
            openchs_referral_id=openchs_referral_id,
            linkage_state=LinkageState.PENDING,
        )
        .first()
    )
    if referral is None:
        return None
    create_ops = list(referral.operations.filter(type=OperationType.CREATE_REFERRAL).values_list("status", flat=True))
    if create_ops and all(status == OperationStatus.CANCELLED for status in create_ops):
        return referral
    return None


# Update statuses that a consent withdrawal cancels: nothing was applied in Primero.
_CANCELLABLE_UPDATE_STATUSES = (
    OperationStatus.QUEUED,
    OperationStatus.RETRY_WAIT,
    OperationStatus.NEEDS_ACTION,
    OperationStatus.FAILED,
)


def record_consent(client: ClientCredential, referral_ref: str, idempotency_key: str, body: dict) -> SubmissionResult:
    """Record a consent decision after the referral (v2.9 7.3, design 6.3). Never recalls delivered data."""
    referral = get_referral(client, referral_ref)
    fp = fingerprint({"referral_ref": referral_ref, "consent": body})
    existing = ConsentRecord.objects.filter(
        client=client, routing_scope=referral.routing_scope, idempotency_key=idempotency_key
    ).first()
    if existing:
        if existing.request_fingerprint != fp:
            raise ApiError(422, "idempotency_key_reused")
        return SubmissionResult(consent_body(existing.referral, existing), 200)

    shape = {
        "status": body["status"],
        "lawful_basis": body["lawful_basis"],
        "supervisor_authorised_by": body.get("supervisor_authorised_by"),
    }
    issues = decision_issues(shape, allow_vital_interests=checked_profile(referral.route).allow_vital_interests)
    if issues:
        raise ApiError(422, "validation_failed", [Issue(*issue).as_dict() for issue in issues])
    authorised_by = (body.get("supervisor_authorised_by") or "").strip()
    if body["lawful_basis"] != "vital_interests":
        authorised_by = ""
    agent = body["recorded_by"]

    try:
        with transaction.atomic():
            referral = Referral.objects.select_for_update().get(pk=referral.pk)
            previous = referral.consent_status
            Referral.objects.filter(pk=referral.pk).update(
                consent_status=body["status"],
                lawful_basis=body["lawful_basis"],
                consent_authorised_by=authorised_by,
                consent_updated_at=Now(),
            )
            referral.refresh_from_db()
            cancelled = _cancel_pending_updates(referral, agent, client) if consent_blocks_updates(referral) else 0
            rec = ConsentRecord.objects.create(
                referral=referral,
                client=client,
                routing_scope=referral.routing_scope,
                idempotency_key=idempotency_key,
                request_fingerprint=fp,
                status=body["status"],
                lawful_basis=body["lawful_basis"],
                authorised_by=authorised_by,
                recorded_by=agent,
                cancelled_count=cancelled,
            )
            record(
                "consent_recorded",
                ActorType.CLIENT,
                agent,
                referral=referral,
                data={
                    "consent_status": body["status"],
                    "previous_consent_status": previous,
                    "lawful_basis": body["lawful_basis"],
                    "authorised_by": authorised_by,
                    "recorded_by": agent,
                    "cancelled_count": cancelled,
                    "openchs_client": client.name,
                },
            )
    except IntegrityError:
        existing = ConsentRecord.objects.filter(
            client=client, routing_scope=referral.routing_scope, idempotency_key=idempotency_key
        ).first()
        if existing:
            if existing.request_fingerprint != fp:
                raise ApiError(422, "idempotency_key_reused") from None
            return SubmissionResult(consent_body(existing.referral, existing), 200)
        raise
    return SubmissionResult(consent_body(referral, rec), 200)


def _cancel_pending_updates(referral: Referral, agent: str, client: ClientCredential) -> int:
    updates = Q(type=OperationType.SEND_UPDATE, status__in=_CANCELLABLE_UPDATE_STATUSES)
    # A create that has not reached Primero at all (no create attempt) is not sent either. One that
    # may have created the case is left to the worker, which holds it as needs_action (never refers).
    unsent_creates = Q(
        type=OperationType.CREATE_REFERRAL,
        step__in=(Step.CREATE_CASE, Step.SEND),
        status__in=(OperationStatus.QUEUED, OperationStatus.RETRY_WAIT),
    ) & ~Q(attempts__step__in=(Step.CREATE_CASE, Step.SEND))
    wanted = updates | unsent_creates if referral.linkage_state == LinkageState.PENDING else updates
    ops = list(Operation.objects.select_for_update().filter(Q(referral=referral) & wanted).order_by("seq"))
    for op in ops:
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
            ActorType.CLIENT,
            agent,
            referral=referral,
            operation=op,
            data={
                "previous_status": previous,
                "status": OperationStatus.CANCELLED,
                "step": op.step,
                "reason_code": "consent_withdrawn",
                "openchs_client": client.name,
            },
        )
    return len(ops)


def _replay(client, idempotency_key, fp, scope=0) -> SubmissionResult | None:
    existing = (
        Operation.objects.select_related("referral")
        .filter(client=client, routing_scope=scope, idempotency_key=idempotency_key)
        .first()
    )
    if existing is None:
        return None
    if existing.request_fingerprint != fp:
        raise ApiError(422, "idempotency_key_reused")
    return SubmissionResult(intake_body(existing), 200)


def _constraint(exc: IntegrityError) -> str | None:
    return getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
