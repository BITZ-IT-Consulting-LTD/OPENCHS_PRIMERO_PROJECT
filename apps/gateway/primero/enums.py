"""Enumerations shared by the models, services and worker (System Design Document, sections 5 and 9)."""

from django.db import models


class OperationType(models.TextChoices):
    """Kind of outbound operation: the first delivery of a referral, or an update to it."""

    CREATE_REFERRAL = "create_referral"
    SEND_UPDATE = "send_update"


class UpdateType(models.TextChoices):
    """Why a client sends an update for a referral the gateway already holds."""

    SUPPLEMENTARY_INFORMATION = "supplementary_information"
    COMPLETE_PARTIAL = "complete_partial"
    CORRECTION = "correction"
    RE_REFERRAL = "re_referral"


class OperationStatus(models.TextChoices):
    """Lifecycle state of an operation (state machine, section 9.3)."""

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
    """The step of the delivery sequence an operation has reached; work resumes from it."""

    CREATE_CASE = "create_case"
    REFER = "refer"
    PATCH = "patch"
    FETCH_DISPLAY_ID = "fetch_display_id"
    SEND = "send"
    DONE = "done"


class ErrorClass(models.TextChoices):
    """Classification of an operation's last error, which decides the next action (section 10.2)."""

    TRANSIENT = "transient"
    PERMANENT = "permanent"
    AUTH = "auth"
    UNCERTAIN = "uncertain"
    CONFIG = "config"


class AttemptOutcome(models.TextChoices):
    """Result recorded for one delivery attempt."""

    OK = "ok"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    AUTH = "auth"
    UNCERTAIN = "uncertain"


class LinkageState(models.TextChoices):
    """How far the referral's destination record is known to exist: pending, case created, referred or unresolved."""

    PENDING = "pending"
    CASE_CREATED = "case_created"
    REFERRED = "referred"
    UNRESOLVED = "unresolved"


class NeedsActionCode(models.TextChoices):
    """Reason an operation stopped and waits for a person (section 10.3)."""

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


class BusinessStatus(models.TextChoices):
    """Referral status read from a REST destination through its configured status map."""

    NOT_CONFIRMED = "not_confirmed", "Not confirmed"
    AWAITING_ACCEPTANCE = "awaiting_acceptance", "Awaiting acceptance"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"
    COMPLETED = "completed", "Completed"
    REVOKED = "revoked", "Revoked"


UNMAPPED_PROGRESS = "unmapped"
# Statuses after which a referral cannot change again: progress polling stops there.
FINAL_BUSINESS_PROGRESS = (BusinessStatus.REJECTED, BusinessStatus.COMPLETED, BusinessStatus.REVOKED)
FINAL_REFERRAL_PROGRESS = (ReferralProgress.REJECTED, ReferralProgress.REVOKED)


class EventKind(models.TextChoices):
    """What a status event records: a change of operation status, or of referral progress."""

    STATUS = "status"
    PROGRESS = "progress"


class ActorType(models.TextChoices):
    """Who caused an audited event: a client system, the gateway itself or an operator."""

    CLIENT = "client"
    SYSTEM = "system"
    OPERATOR = "operator"


class CallbackStatus(models.TextChoices):
    """Delivery state of a status callback to the calling system (section 6.4)."""

    PENDING = "pending"
    DELIVERED = "delivered"
    EXPIRED = "expired"


class ConsentStatus(models.TextChoices):
    """Consent state recorded for a referral."""

    GIVEN = "given"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"
    NOT_OBTAINABLE = "not_obtainable"


class LawfulBasis(models.TextChoices):
    """Lawful basis recorded for sharing a referral."""

    CONSENT = "consent"
    VITAL_INTERESTS = "vital_interests"


# Consent states that stop further updates (unless a vital-interests basis with a named supervisor is recorded).
CONSENT_STOPS_UPDATES = (ConsentStatus.WITHDRAWN, ConsentStatus.DECLINED)
