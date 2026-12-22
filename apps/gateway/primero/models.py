"""Gateway data model (System Design Document, section 5).

Timestamps that drive ordering, leases and retries are set from the database
clock (`now()`), never from the application server.
"""

import uuid

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Func, Q, Value
from django.db.models.functions import Now

from .enums import (
    ActorType,
    AttemptOutcome,
    CallbackStatus,
    CaseProgress,
    ConsentStatus,
    ErrorClass,
    EventKind,
    LawfulBasis,
    LinkageState,
    NeedsActionCode,
    OperationStatus,
    OperationType,
    ReferralProgress,
    Step,
    UpdateType,
)

OPERATION_SEQUENCE = "primero_operation_seq"


class ClientCredential(models.Model):
    """A system allowed to call the inbound API (normally the OPENCHS server of one environment)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, unique=True)
    display_name = models.CharField(max_length=100, blank=True)
    environment = models.CharField(max_length=24, blank=True)
    routing_enabled = models.BooleanField(default=False)
    contract_version = models.PositiveSmallIntegerField(default=1)
    key_prefix = models.CharField(max_length=8, unique=True)
    key_hash = models.CharField(max_length=64)
    allowed_ips = ArrayField(models.GenericIPAddressField(), default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(db_default=Now())
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Optional status callback (section 6.4). Off unless callback_enabled; the signing secret is
    # encrypted with the payload key (it must be readable to sign) and is never returned by any endpoint.
    callback_enabled = models.BooleanField(default=False)
    callback_url = models.CharField(max_length=500, blank=True, default="")
    callback_secret_ciphertext = models.BinaryField(null=True, blank=True)
    callback_secret_key_id = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "primero_client_credential"

    def __str__(self):
        return self.name


class Destination(models.Model):
    """One gateway destination. The legacy Primero connection still reads its environment settings."""

    code = models.SlugField(max_length=48, primary_key=True)
    name = models.CharField(max_length=100)
    connector_type = models.SlugField(max_length=40)
    enabled = models.BooleanField(default=False)
    environment = models.CharField(max_length=24, default="development")
    connection = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return self.name


class Route(models.Model):
    """An approved route from one source to one destination: permitted operation types and data-sharing reference."""

    source = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="routes")
    destination = models.ForeignKey(Destination, on_delete=models.PROTECT, related_name="routes")
    code = models.CharField(max_length=64)
    enabled = models.BooleanField(default=False)
    legacy = models.BooleanField(default=False, editable=False)
    operation_types = ArrayField(models.CharField(max_length=20), default=list, blank=True)
    data_sharing_reference = models.CharField(max_length=150, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)
    envelope_profile = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "code"], name="uq_route_source_code")]

    def __str__(self):
        return self.code


class Referral(models.Model):
    """Permanent link between an OPENCHS referral and the Primero case."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    referral_ref = models.CharField(max_length=32, unique=True)
    client = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="referrals")
    destination = models.ForeignKey(Destination, null=True, on_delete=models.PROTECT)
    route = models.ForeignKey(Route, on_delete=models.PROTECT, null=True)
    routing_scope = models.PositiveBigIntegerField(default=0, editable=False)
    openchs_case_id = models.CharField(max_length=64, db_index=True)
    openchs_referral_id = models.CharField(max_length=64)
    service_code = models.CharField(max_length=64)
    primero_case_uuid = models.UUIDField()
    primero_case_display_id = models.CharField(max_length=64, null=True, blank=True)
    linkage_state = models.CharField(max_length=16, choices=LinkageState.choices, default=LinkageState.PENDING)
    parent_referral = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="re_referrals"
    )
    created_by = models.CharField(max_length=150)
    # Consent and lawful-basis decision (v2.9 section 7.3). Metadata only; blank on rows that pre-date it.
    consent_status = models.CharField(max_length=16, choices=ConsentStatus.choices, blank=True, default="")
    lawful_basis = models.CharField(max_length=16, choices=LawfulBasis.choices, blank=True, default="")
    consent_obtained_from = models.CharField(max_length=16, blank=True, default="")
    consent_authorised_by = models.CharField(max_length=150, blank=True, default="")
    consent_updated_at = models.DateTimeField(null=True, blank=True)
    emergency = models.BooleanField(default=False)
    partial = models.BooleanField(default=False)
    supervisor_consulted = models.BooleanField(default=False)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # Case progress read from Primero (section 8.12). Status only; blank until the poller has read it.
    progress_referral_status = models.CharField(max_length=16, choices=ReferralProgress.choices, blank=True, default="")
    progress_case_status = models.CharField(max_length=16, choices=CaseProgress.choices, blank=True, default="")
    progress_changed_at = models.DateTimeField(null=True, blank=True)
    progress_checked_at = models.DateTimeField(null=True, blank=True)
    progress_business_status = models.CharField(max_length=24, blank=True, db_default="")
    created_at = models.DateTimeField(db_default=Now())
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "primero_referral"
        constraints = [
            models.UniqueConstraint(
                fields=["client", "routing_scope", "openchs_referral_id"], name="uq_referral_client_ref"
            ),
            # Re-referrals share the original case UUID; only original referrals must be unique.
            models.UniqueConstraint(
                fields=["primero_case_uuid"],
                condition=Q(parent_referral__isnull=True),
                name="uq_referral_case_uuid_original",
            ),
        ]

    def __str__(self):
        return self.referral_ref


class ConsentRecord(models.Model):
    """One recorded consent decision (history and idempotency of the consent endpoint). No case content."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    referral = models.ForeignKey(Referral, on_delete=models.PROTECT, related_name="consent_records")
    client = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="consent_records")
    routing_scope = models.PositiveBigIntegerField(default=0, editable=False)
    idempotency_key = models.CharField(max_length=100)
    request_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=ConsentStatus.choices)
    lawful_basis = models.CharField(max_length=16, choices=LawfulBasis.choices)
    authorised_by = models.CharField(max_length=150, blank=True, default="")
    recorded_by = models.CharField(max_length=150)
    cancelled_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "primero_consent_record"
        constraints = [
            models.UniqueConstraint(
                fields=["client", "routing_scope", "idempotency_key"], name="uq_consent_client_key"
            ),
        ]
        indexes = [models.Index(fields=["referral", "created_at"], name="ix_consent_referral")]


class Operation(models.Model):
    """The unit of work and the queue entry."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seq = models.BigIntegerField(
        unique=True,
        editable=False,
        db_default=Func(Value(OPERATION_SEQUENCE), function="nextval", output_field=models.BigIntegerField()),
    )
    referral = models.ForeignKey(Referral, on_delete=models.PROTECT, related_name="operations")
    client = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="operations")
    destination = models.ForeignKey(Destination, null=True, on_delete=models.PROTECT)
    route = models.ForeignKey(Route, on_delete=models.PROTECT, null=True)
    routing_scope = models.PositiveBigIntegerField(default=0, editable=False)
    type = models.CharField(max_length=20, choices=OperationType.choices)
    update_type = models.CharField(max_length=40, choices=UpdateType.choices, null=True, blank=True)
    idempotency_key = models.CharField(max_length=100)
    request_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=OperationStatus.choices, default=OperationStatus.QUEUED)
    step = models.CharField(max_length=24, choices=Step.choices)
    attempt_count = models.PositiveIntegerField(default=0)
    retries_used = models.PositiveSmallIntegerField(default=0)
    failed_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_default=Now())
    lease_owner = models.CharField(max_length=64, null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error_class = models.CharField(max_length=16, choices=ErrorClass.choices, null=True, blank=True)
    last_http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    needs_action_code = models.CharField(max_length=48, choices=NeedsActionCode.choices, null=True, blank=True)
    needs_action_detail = models.CharField(max_length=300, null=True, blank=True)
    mapping_version = models.CharField(max_length=40)
    mapping_hash = models.CharField(max_length=64)
    payload_ciphertext = models.BinaryField(null=True, blank=True)
    payload_key_id = models.PositiveSmallIntegerField(null=True, blank=True)
    subform_ids = models.JSONField(default=dict, blank=True)
    initiated_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(db_default=Now())
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "primero_operation"
        constraints = [
            models.UniqueConstraint(
                fields=["client", "routing_scope", "idempotency_key"], name="uq_operation_client_key"
            ),
        ]
        indexes = [
            models.Index(
                fields=["next_attempt_at"],
                condition=Q(
                    status__in=[OperationStatus.QUEUED, OperationStatus.RETRY_WAIT, OperationStatus.UNRESOLVED]
                ),
                name="ix_op_due",
            ),
            models.Index(fields=["lease_until"], condition=Q(status=OperationStatus.SENDING), name="ix_op_lease"),
            models.Index(fields=["referral", "seq"], name="ix_op_referral_seq"),
            models.Index(fields=["status"], name="ix_op_status"),
        ]

    def __str__(self):
        return f"{self.type} {self.id}"


class Attempt(models.Model):
    """Evidence of every attempt. No request or response bodies are stored."""

    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name="attempts")
    attempt_no = models.PositiveIntegerField()
    step = models.CharField(max_length=24, choices=Step.choices)
    started_at = models.DateTimeField(db_default=Now())
    finished_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=16, choices=AttemptOutcome.choices, null=True, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    error_code = models.CharField(max_length=64, null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    worker_id = models.CharField(max_length=64)

    class Meta:
        db_table = "primero_attempt"
        indexes = [models.Index(fields=["operation", "attempt_no"], name="ix_attempt_operation")]


class AuditEvent(models.Model):
    """Append-only, hash-chained audit trail. Written only through `primero.audit.writer`."""

    occurred_at = models.DateTimeField(db_default=Now())
    event_type = models.CharField(max_length=40)
    actor_type = models.CharField(max_length=10, choices=ActorType.choices)
    actor_id = models.CharField(max_length=150)
    referral_id = models.UUIDField(null=True, blank=True)
    operation_id = models.UUIDField(null=True, blank=True)
    data = models.JSONField(default=dict)
    prev_hash = models.CharField(max_length=64)
    hash = models.CharField(max_length=64)

    class Meta:
        db_table = "primero_audit_event"
        indexes = [
            models.Index(fields=["referral_id"], name="ix_audit_referral"),
            models.Index(fields=["operation_id"], name="ix_audit_operation"),
        ]


class GatewayState(models.Model):
    """Gateway-wide runtime state held as single rows (`circuit`, which also holds the login pause, and `drain`)."""

    key = models.CharField(max_length=80, primary_key=True)
    value = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "primero_gateway_state"


class WorkerHeartbeat(models.Model):
    """One row per worker process; the health check and alerts read it."""

    worker_id = models.CharField(max_length=100, primary_key=True)
    hostname = models.CharField(max_length=255)
    pid = models.PositiveIntegerField(null=True, blank=True)
    version = models.CharField(max_length=40, blank=True, default="")
    started_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()

    class Meta:
        db_table = "primero_worker_heartbeat"


class JobRun(models.Model):
    """Single-run guard for periodic jobs."""

    job_name = models.CharField(max_length=80, primary_key=True)
    last_started_at = models.DateTimeField(null=True, blank=True)
    last_finished_at = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        db_table = "primero_job_run"


class StatusEvent(models.Model):
    """One status change of an operation: the `changed_since` feed and the callback source (section 6.4).

    Rows are written only by the database triggers `primero_status_event` and `primero_progress_event`,
    in the transaction of the change itself, so a rolled-back change leaves no event. `txid` is the writing
    transaction's id; the feed orders by (`txid`, `id`) and shows a row only once every lower transaction has
    finished, so a late commit can never be skipped. `event_uid` is the stable event id that OPENCHS
    deduplicates on (also the callback `webhook-id`). Status data only, never case content.
    """

    id = models.BigAutoField(primary_key=True)
    txid = models.BigIntegerField(editable=False)
    event_uid = models.UUIDField(unique=True, editable=False)
    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name="status_events")
    client = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="status_events")
    destination = models.ForeignKey(Destination, on_delete=models.PROTECT, null=True, blank=True)
    status = models.CharField(max_length=16, choices=OperationStatus.choices)
    # "status": the operation's status changed; "progress": the referral's progress changed (section 8.12).
    kind = models.CharField(max_length=8, choices=EventKind.choices, db_default=EventKind.STATUS)
    occurred_at = models.DateTimeField()

    class Meta:
        db_table = "primero_status_event"
        indexes = [models.Index(fields=["client", "txid", "id"], name="ix_event_feed")]


class CallbackOutbox(models.Model):
    """Durable queue of status notifications to OPENCHS. Status data only, never case content.

    The trigger writes a row with the status event for a client that has the callback enabled. `body`
    is empty until the first attempt, then frozen, so every retry sends identical bytes.
    """

    operation = models.ForeignKey(Operation, on_delete=models.CASCADE, related_name="callbacks")
    client = models.ForeignKey(
        ClientCredential, on_delete=models.CASCADE, null=True, blank=True, related_name="callbacks"
    )
    event = models.OneToOneField(StatusEvent, on_delete=models.CASCADE, null=True, blank=True, related_name="callback")
    status = models.CharField(max_length=16, choices=CallbackStatus.choices, default=CallbackStatus.PENDING)
    destination = models.ForeignKey(Destination, on_delete=models.PROTECT, null=True, blank=True)
    body = models.JSONField()
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(db_default=Now())
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "primero_callback_outbox"
        indexes = [
            models.Index(
                fields=["next_attempt_at"], condition=Q(status=CallbackStatus.PENDING), name="ix_callback_due"
            ),
        ]


class CallbackAttempt(models.Model):
    """Metadata of one delivery attempt of a callback (no request or response body)."""

    outbox = models.ForeignKey(CallbackOutbox, on_delete=models.CASCADE, related_name="delivery_attempts")
    attempt_no = models.PositiveSmallIntegerField()
    attempted_at = models.DateTimeField(db_default=Now())
    outcome = models.CharField(max_length=16)  # delivered, http_error, network_error, refused
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    error_code = models.CharField(max_length=40, blank=True, default="")
    duration_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        db_table = "primero_callback_attempt"
        indexes = [models.Index(fields=["outbox", "attempt_no"], name="ix_cbattempt_outbox")]


class Outage(models.Model):
    """One row per destination outage (circuit opened, then closed)."""

    destination = models.ForeignKey(Destination, null=True, on_delete=models.PROTECT)

    opened_at = models.DateTimeField(db_default=Now())
    closed_at = models.DateTimeField(null=True, blank=True)
    failures_seen = models.PositiveIntegerField(default=0)
    operations_requeued = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "primero_outage"


class Alert(models.Model):
    """Open alerts with de-duplication."""

    kind = models.CharField(max_length=40)
    dedup_key = models.CharField(max_length=120)
    opened_at = models.DateTimeField(db_default=Now())
    last_notified_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    occurrences = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "primero_alert"
        constraints = [
            models.UniqueConstraint(
                fields=["dedup_key"], condition=Q(resolved_at__isnull=True), name="uq_alert_open_dedup"
            ),
        ]


class ReferenceSet(models.Model):
    """A version of one source vocabulary. Identical imports reuse the same version."""

    source = models.ForeignKey(ClientCredential, on_delete=models.PROTECT)
    name = models.SlugField(max_length=80)
    version = models.PositiveIntegerField()
    digest = models.CharField(max_length=64)
    origin = models.CharField(max_length=12)
    fetched_at = models.DateTimeField(db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "name", "version"], name="uq_refset_version"),
            models.UniqueConstraint(fields=["source", "name", "digest"], name="uq_refset_digest"),
        ]

    def __str__(self):
        return f"{self.source.name}/{self.name} v{self.version}"


class ReferenceItem(models.Model):
    """One code of a reference set version, with its label and parent code."""

    reference_set = models.ForeignKey(ReferenceSet, related_name="items", on_delete=models.CASCADE)
    code = models.CharField(max_length=128)
    label = models.CharField(max_length=255)
    parent_code = models.CharField(max_length=128, blank=True)
    level = models.PositiveIntegerField()
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["reference_set", "code"], name="uq_refitem_code")]


class ReferenceConnection(models.Model):
    """Scheduled vocabulary import for one source and reference set."""

    source = models.ForeignKey(ClientCredential, on_delete=models.PROTECT, related_name="reference_connections")
    name = models.SlugField(max_length=80)
    base_url = models.URLField(max_length=500)
    root = models.CharField(max_length=32)
    roots = models.JSONField(default=list, blank=True)
    secret_env = models.CharField(max_length=128)
    auth_config = models.JSONField(default=dict, blank=True)
    reference_format = models.CharField(max_length=12, default="openchs")
    fetch_config = models.JSONField(default=dict, blank=True)
    refresh_minutes = models.PositiveIntegerField(default=1440)
    enabled = models.BooleanField(default=True)
    latest = models.ForeignKey("ReferenceSet", on_delete=models.PROTECT, null=True, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "name"], name="uq_reference_connection_source_name")]


class MappingDraft(models.Model):
    """A mapping edited in the workbench, for the default mapping or one route, until it is submitted and approved."""

    route_base_hash = models.CharField(max_length=64, blank=True)
    route = models.ForeignKey(Route, on_delete=models.PROTECT, null=True, blank=True)
    base_hash = models.CharField(max_length=64)
    content = models.TextField()
    editor = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    state = models.CharField(max_length=12, default="draft")
    revision = models.PositiveIntegerField(default=1)
    checked = models.JSONField(default=dict)
    options = models.JSONField(default=dict)
    activated_hash = models.CharField(max_length=64, blank=True)
    destination_fields = models.JSONField(default=dict)
    review_comment = models.CharField(max_length=300, blank=True)
    approver = models.ForeignKey(
        "auth.User", null=True, on_delete=models.PROTECT, related_name="approved_gateway_mappings"
    )
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        permissions = [("approve_mappingdraft", "Approve a submitted mapping draft")]


class ValueRowReview(models.Model):
    """A value-row decision on a draft: a scored suggestion until confirmed, or a confirmed row.

    Every unconfirmed suggestion must be confirmed or dismissed before the draft can be submitted.
    """

    draft = models.ForeignKey(MappingDraft, related_name="reviews", on_delete=models.CASCADE)
    table = models.CharField(max_length=120)
    source_code = models.CharField(max_length=128)
    target = models.TextField()
    score = models.PositiveSmallIntegerField(null=True)
    confirmed_by = models.ForeignKey("auth.User", null=True, on_delete=models.PROTECT)
    confirmed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["draft", "table", "source_code"], name="uq_draft_value_review")]


class SamplePayload(models.Model):
    """An encrypted synthetic sample of one operation kind for a draft; the retention job deletes it once expired."""

    draft = models.ForeignKey(MappingDraft, related_name="samples", on_delete=models.CASCADE)
    kind = models.CharField(max_length=6)
    key_id = models.PositiveIntegerField()
    ciphertext = models.BinaryField()
    created_at = models.DateTimeField(db_default=Now())
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["draft", "kind"], name="uq_draft_sample_kind")]


class ConfigChange(models.Model):
    """A proposed destination, route or reference-connection change, with who proposed and who approved it."""

    class Kind(models.TextChoices):
        DESTINATION = "destination"
        ROUTE = "route"
        REFERENCE = "reference"

    kind = models.CharField(max_length=12, choices=Kind.choices)
    proposed = models.JSONField()
    base_hash = models.CharField(max_length=64, blank=True, editable=False)
    created_by = models.ForeignKey("auth.User", on_delete=models.PROTECT, related_name="proposed_gateway_connections")
    approved_by = models.ForeignKey(
        "auth.User", on_delete=models.PROTECT, null=True, editable=False, related_name="approved_gateway_connections"
    )
    created_at = models.DateTimeField(db_default=Now())
    approved_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        permissions = [("approve_configchange", "Approve a gateway connection change")]
