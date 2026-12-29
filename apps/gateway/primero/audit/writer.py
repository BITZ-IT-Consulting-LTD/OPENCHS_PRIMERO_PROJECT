"""Append-only audit writer.

Events are chained: each stores the hash of the previous one. A transaction-scoped
advisory lock serialises writers so the chain never forks; it is released at commit.
Only allow-listed keys are stored in `data`, so case content can never enter the trail.
"""

import logging

from django.db import connection, transaction

from primero.models import AuditEvent

from .chain import GENESIS_HASH, compute_hash

log = logging.getLogger("primero.audit")

AUDIT_LOCK_ID = 7_310_116  # arbitrary, fixed: identifies the audit chain lock

ALLOWED_DATA_KEYS = frozenset(
    {
        "status",
        "previous_status",
        "step",
        "http_status",
        "error_class",
        "error_code",
        "needs_action_code",
        "mapping_version",
        "mapping_hash",
        "draft_id",
        "route_id",
        "reason_code",
        "resolution",
        "attempt_no",
        "update_type",
        "service_code",
        "count",
        "window_start",
        "duration_seconds",
        "last_purged_hash",
        "event_id",
        # Consent and lawful-basis decision: metadata only, never case content.
        "consent_status",
        "previous_consent_status",
        "lawful_basis",
        "authorised_by",
        "recorded_by",
        "emergency",
        "partial",
        "supervisor_consulted",
        "confirmed_at",
        "initiated_by",
        "openchs_client",
        "cancelled_count",
        "partial_missing_count",
        "partial_missing_targets",
        "fields",
        # Configuration, security and retention events: counts and short codes only.
        "client_prefix",
        "rows_added",
        "rows_removed",
        "rows_changed",
        "approved_by",
        "purged_operations",
        "purged_payloads",
        "purged_audit_events",
        "rotated_payloads",
        "rotated_callback_secrets",
        "retries_reset",
        "failures_seen",
        "client_name",
        "url_host",
        # Case progress read from Primero (section 8.12): statuses only.
        "referral_status",
        "case_status",
        "business_status",
    }
)

EVENT_TYPES = frozenset(
    {
        "referral_submitted",
        "update_submitted",
        "validation_rejected",
        "operation_queued",
        "attempt_started",
        "step_succeeded",
        "attempt_failed",
        "marked_unresolved",
        "reconciled",
        "delivered",
        "needs_action",
        "failed",
        "requeued_after_outage",
        "requeued_after_drift",
        "manual_retry",
        "revalidated",
        "verification_mismatch",
        "manual_resolve",
        "cancelled",
        "config_loaded",
        "mapping_workbench",
        "connection_config",
        "reference_connection",
        "config_drift",
        "auth_paused",
        "circuit_opened",
        "circuit_closed",
        "client_key_created",
        "client_key_revoked",
        "admin_viewed",
        "audit_viewed",
        "retry_scheduled",
        "consent_recorded",
        "purge_run",
        "purge_checkpoint",
        "auth_failed",
        "admin_login_failed",
        "payload_keys_rotated",
        "operator_created",
        "outage_recovered",
        "callback_enabled",
        "callback_secret_rotated",
        "callback_disabled",
        "callback_secrets_reencrypted",
        "progress_changed",
    }
)


def allow_purge() -> None:
    """Let the current transaction delete audit rows (purge job only; see migration 0003)."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('primero.audit_purge', 'on', true)")


def record(event_type, actor_type, actor_id, *, referral=None, operation=None, data=None) -> AuditEvent:
    """Append one event inside the caller's transaction (or a new one)."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown audit event type: {event_type}")

    clean = {key: value for key, value in (data or {}).items() if key in ALLOWED_DATA_KEYS}
    dropped = len(data or {}) - len(clean)
    if dropped:
        log.warning("audit: dropped %d non-allow-listed key(s) from %s", dropped, event_type)

    referral_id = getattr(referral, "pk", referral)
    operation_id = getattr(operation, "pk", operation)

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s), now()", [AUDIT_LOCK_ID])
            occurred_at = cursor.fetchone()[1]
        prev_hash = AuditEvent.objects.order_by("-id").values_list("hash", flat=True).first() or GENESIS_HASH
        event = AuditEvent(
            occurred_at=occurred_at,
            event_type=event_type,
            actor_type=actor_type,
            actor_id=str(actor_id)[:150],
            referral_id=referral_id,
            operation_id=operation_id,
            data=clean,
            prev_hash=prev_hash,
        )
        event.hash = compute_hash(
            prev_hash=prev_hash,
            occurred_at=occurred_at,
            event_type=event_type,
            actor_type=event.actor_type,
            actor_id=event.actor_id,
            referral_id=referral_id,
            operation_id=operation_id,
            data=clean,
        )
        event.save(force_insert=True)
    return event
