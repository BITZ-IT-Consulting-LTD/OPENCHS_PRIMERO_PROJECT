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


class ActorType(models.TextChoices):
    CLIENT = "client"
    SYSTEM = "system"
    OPERATOR = "operator"


class CallbackStatus(models.TextChoices):
    PENDING = "pending"
    DELIVERED = "delivered"
    EXPIRED = "expired"
