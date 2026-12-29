"""Retention and key rotation (System Design Document, sections 5.3, 13.2).

Purge:
- metadata (operations, attempts, callbacks, then referrals left with no operations) of
  TERMINAL operations (delivered, cancelled) older than the retention period;
- audit events older than the retention period, deleted through the allowed path
  (`allow_purge`, run as the `gateway_maint` role where it exists) with a `purge_checkpoint`
  event that holds the hash of the last purged row, so the remaining chain still verifies;
- optionally (explicit opt-in) the held payload of work still undelivered after N days.
  The operation is then marked `failed` (never silently dropped) and audited;
- expired workbench samples.

Never reads or prints case content. Counts only.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from primero.audit.writer import allow_purge, record
from primero.crypto.payload import cipher
from primero.enums import TERMINAL_STATUSES, UNDELIVERED_STATUSES, OperationStatus
from primero.models import AuditEvent, ClientCredential, Operation, Referral, SamplePayload

log = logging.getLogger("primero.retention")

# A sending operation is owned by a worker; leave it alone.
PAYLOAD_PURGE_STATUSES = tuple(s for s in UNDELIVERED_STATUSES if s != OperationStatus.SENDING)


def purge(*, actor: str, retention_days: int, undelivered_payload_days: int = 0, dry_run: bool = False) -> dict:
    """Purge as the module docstring describes, plus expired workbench samples, in one transaction.

    Returns counts. A dry run deletes nothing and reports referrals as 0, since those depend on the delete.
    """
    now = timezone.now()
    cutoff = now - timedelta(days=retention_days)
    counts = {"payloads": 0, "operations": 0, "referrals": 0, "audit_events": 0}

    with transaction.atomic():
        expired = SamplePayload.objects.filter(expires_at__lte=now)
        sample_count = expired.count() if dry_run else expired.delete()[0]
        if sample_count:
            counts["samples"] = sample_count
        if undelivered_payload_days > 0:
            stale = Operation.objects.select_for_update().filter(
                status__in=PAYLOAD_PURGE_STATUSES,
                payload_ciphertext__isnull=False,
                created_at__lte=now - timedelta(days=undelivered_payload_days),
            )
            for op in stale:
                counts["payloads"] += 1
                if dry_run:
                    continue
                previous = op.status
                op.payload_ciphertext = None
                op.payload_key_id = None
                op.status = OperationStatus.FAILED
                op.failed_at = now
                op.lease_owner = op.lease_until = None
                op.save()
                record(
                    "failed",
                    "operator",
                    actor,
                    referral=op.referral_id,
                    operation=op.pk,
                    data={"previous_status": previous, "status": op.status, "reason_code": "retention_payload_purged"},
                )

        old_ops = Operation.objects.filter(status__in=TERMINAL_STATUSES, completed_at__lte=cutoff)
        counts["operations"] = old_ops.count()
        if not dry_run:
            referral_ids = list(old_ops.values_list("referral_id", flat=True).distinct())
            old_ops.delete()
            gone = Referral.objects.filter(pk__in=referral_ids, operations__isnull=True, re_referrals__isnull=True)
            counts["referrals"] = gone.count()
            gone.delete()

        last = AuditEvent.objects.filter(occurred_at__lt=cutoff).order_by("-id").first()
        if last is not None:
            counts["audit_events"] = AuditEvent.objects.filter(id__lte=last.id).count()
            if not dry_run:
                allow_purge()
                AuditEvent.objects.filter(id__lte=last.id).delete()
                # The checkpoint is appended after the delete; it names the last purged hash.
                record(
                    "purge_checkpoint",
                    "system",
                    actor,
                    data={"last_purged_hash": last.hash, "count": counts["audit_events"]},
                )
        if not dry_run:
            record(
                "purge_run",
                "operator",
                actor,
                data={
                    "purged_payloads": counts["payloads"],
                    "purged_operations": counts["operations"],
                    "purged_audit_events": counts["audit_events"],
                    "count": counts["referrals"],
                },
            )
    return counts


def rotate_keys(*, actor: str, dry_run: bool = False) -> dict:
    """Re-encrypt every held payload, client callback secret and workbench sample with the current (first) key."""
    c = cipher()
    rotated = skipped = secrets = samples = 0
    with transaction.atomic():
        held = (
            Operation.objects.select_for_update()
            .filter(payload_ciphertext__isnull=False)
            .exclude(payload_key_id=c.current_key_id)
        )
        for op in held:
            try:
                payload = c.decrypt(op.payload_ciphertext, op.payload_key_id)
            except Exception:  # key already removed: report, never guess
                skipped += 1
                continue
            rotated += 1
            if dry_run:
                continue
            op.payload_ciphertext, op.payload_key_id = c.encrypt(payload)
            op.save(update_fields=["payload_ciphertext", "payload_key_id", "updated_at"])
        for sample in SamplePayload.objects.select_for_update().exclude(key_id=c.current_key_id):
            try:
                payload = c.decrypt(sample.ciphertext, sample.key_id)
            except Exception:
                skipped += 1
                continue
            samples += 1
            if not dry_run:
                sample.ciphertext, sample.key_id = c.encrypt(payload)
                sample.save(update_fields=["ciphertext", "key_id"])
        # Callback signing secrets use the same key list: retiring a key must never orphan one.
        for client in (
            ClientCredential.objects.select_for_update()
            .exclude(callback_secret_ciphertext__isnull=True)
            .exclude(callback_secret_key_id=c.current_key_id)
        ):
            try:
                secret = c.decrypt(client.callback_secret_ciphertext, client.callback_secret_key_id)
            except Exception:  # key already removed: report, never guess
                skipped += 1
                continue
            secrets += 1
            if dry_run:
                continue
            client.callback_secret_ciphertext, client.callback_secret_key_id = c.encrypt(secret)
            client.save(update_fields=["callback_secret_ciphertext", "callback_secret_key_id"])
        if not dry_run:
            record(
                "payload_keys_rotated",
                "operator",
                actor,
                data={"rotated_payloads": rotated, "rotated_callback_secrets": secrets, "count": skipped},
            )
    counts = {"rotated": rotated, "callback_secrets": secrets, "skipped": skipped}
    if samples:
        counts["samples"] = samples
    return counts
