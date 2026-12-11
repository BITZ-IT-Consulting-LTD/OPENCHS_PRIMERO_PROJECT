"""Enumerations shared by the models, services and worker (System Design Document, sections 5 and 9)."""

from django.db import models


class OperationType(models.TextChoices):
    CREATE_REFERRAL = "create_referral"
    SEND_UPDATE = "send_update"


class UpdateType(models.TextChoices):
    SUPPLEMENTARY_INFORMATION = "supplementary_information"
    COMPLETE_PARTIAL = "complete_partial"
    CORRECTION = "correction"
    RE_REFERRAL = "re_referral"


class OperationStatus(models.TextChoices):
    QUEUED = "queued"
    SENDING = "sending"
    RETRY_WAIT = "retry_wait"
    DELIVERED = "delivered"
    NEEDS_ACTION = "needs_action"
    UNRESOLVED = "unresolved"
    FAILED = "failed"
    CANCELLED = "cancelled"


PENDING_STATUSES = (OperationStatus.QUEUED, OperationStatus.RETRY_WAIT)
TERMINAL_STATUSES = (OperationStatus.DELIVERED, OperationStatus.CANCELLED)
UNDELIVERED_STATUSES = (
    OperationStatus.QUEUED,
    OperationStatus.SENDING,
    OperationStatus.RETRY_WAIT,
    OperationStatus.UNRESOLVED,
    OperationStatus.FAILED,
    OperationStatus.NEEDS_ACTION,
)

DISPLAY_STATUS = {
    OperationStatus.QUEUED: "Queued",
    OperationStatus.RETRY_WAIT: "Queued",
    OperationStatus.SENDING: "Sending",
    OperationStatus.DELIVERED: "Delivered",
    OperationStatus.FAILED: "Failed",
    OperationStatus.NEEDS_ACTION: "Needs Action",
    OperationStatus.UNRESOLVED: "Needs Action",
    OperationStatus.CANCELLED: "Cancelled",
}


class Step(models.TextChoices):
    CREATE_CASE = "create_case"
    REFER = "refer"
    PATCH = "patch"
    FETCH_DISPLAY_ID = "fetch_display_id"
    SEND = "send"
    DONE = "done"


class ErrorClass(models.TextChoices):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    AUTH = "auth"
    UNCERTAIN = "uncertain"
    CONFIG = "config"


class AttemptOutcome(models.TextChoices):
    OK = "ok"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    AUTH = "auth"
    UNCERTAIN = "uncertain"


class LinkageState(models.TextChoices):
    PENDING = "pending"
    CASE_CREATED = "case_created"
    REFERRED = "referred"
    UNRESOLVED = "unresolved"


class NeedsActionCode(models.TextChoices):
    UNMAPPED_VALUE = "unmapped_value"
    CONFIG_MISSING_TARGET = "config_missing_target"
    REFERRAL_REFUSED = "referral_refused"
    UUID_CONFLICT = "uuid_conflict"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    VALIDATION = "validation"
    RECONCILE_AMBIGUOUS = "reconcile_ambiguous"
    POISON_OPERATION = "poison_operation"
    PAYLOAD_UNREADABLE = "payload_unreadable"
    CONSENT_WITHDRAWN = "consent_withdrawn"
    MAPPING_DRIFT = "mapping_drift"
    FIELDS_NOT_SAVED = "fields_not_saved"


class ReferralProgress(models.TextChoices):
    """Status of the gateway's own referral transition in Primero (section 8.12)."""

    IN_PROGRESS = "in_progress"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    DONE = "done"
    REVOKED = "revoked"


class CaseProgress(models.TextChoices):
    """Open or closed status of the Primero case (section 8.12)."""

    OPEN = "open"
    CLOSED = "closed"


# Referral statuses after which the transition cannot change again.
class BusinessStatus(models.TextChoices):
    NOT_CONFIRMED = "not_confirmed", "Not confirmed"
    AWAITING_ACCEPTANCE = "awaiting_acceptance", "Awaiting acceptance"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"
    COMPLETED = "completed", "Completed"
    REVOKED = "revoked", "Revoked"


UNMAPPED_PROGRESS = "unmapped"
FINAL_BUSINESS_PROGRESS = (BusinessStatus.REJECTED, BusinessStatus.COMPLETED, BusinessStatus.REVOKED)


FINAL_REFERRAL_PROGRESS = (ReferralProgress.REJECTED, ReferralProgress.REVOKED)


class EventKind(models.TextChoices):
    STATUS = "status"
    PROGRESS = "progress"


class ActorType(models.TextChoices):
    CLIENT = "client"
    SYSTEM = "system"
    OPERATOR = "operator"


class CallbackStatus(models.TextChoices):
    PENDING = "pending"
    DELIVERED = "delivered"
    EXPIRED = "expired"


class ConsentStatus(models.TextChoices):
    GIVEN = "given"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"
    NOT_OBTAINABLE = "not_obtainable"


class LawfulBasis(models.TextChoices):
    CONSENT = "consent"
    VITAL_INTERESTS = "vital_interests"


# Consent states that stop further updates (unless a vital-interests basis with a named supervisor is recorded).
CONSENT_STOPS_UPDATES = (ConsentStatus.WITHDRAWN, ConsentStatus.DECLINED)
