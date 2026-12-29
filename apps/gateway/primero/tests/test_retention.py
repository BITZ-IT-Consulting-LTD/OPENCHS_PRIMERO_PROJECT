"""Retention purge and key rotation (System Design Document, 5.3 and 13.2)."""

import uuid
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from django.db import transaction
from django.utils import timezone

from primero.audit.verify import verify_chain
from primero.audit.writer import allow_purge, record
from primero.crypto import payload as payload_module
from primero.enums import OperationStatus, OperationType, Step
from primero.models import AuditEvent, ClientCredential, Operation, Referral
from primero.services import retention

pytestmark = pytest.mark.django_db(transaction=True)

S = OperationStatus
DAY = timedelta(days=1)


@pytest.fixture
def credential():
    return ClientCredential.objects.create(name="openchs-test", key_prefix="abcd1234", key_hash="0" * 64)


@pytest.fixture
def cipher():
    return payload_module.cipher()


_counter = iter(range(1, 10_000))


def make_referral(credential, parent=None):
    n = next(_counter)
    return Referral.objects.create(
        referral_ref=f"LSR-{n}",
        client=credential,
        openchs_case_id="C-1",
        openchs_referral_id=f"R-{n}",
        service_code="health_medical_service",
        primero_case_uuid=uuid.uuid4(),
        parent_referral=parent,
        created_by="agent-1",
    )


def make_operation(
    credential,
    cipher,
    *,
    status=S.QUEUED,
    age_days=0,
    completed_days_ago=None,
    referral=None,
    with_payload=True,
    lease=False,
):
    referral = referral or make_referral(credential)
    ciphertext, key_id = cipher.encrypt({"case": {"narrative": "synthetic"}}) if with_payload else (None, None)
    now = timezone.now()
    op = Operation.objects.create(
        referral=referral,
        client=credential,
        type=OperationType.CREATE_REFERRAL,
        idempotency_key=f"key-{next(_counter)}",
        request_fingerprint="f" * 64,
        status=status,
        step=Step.CREATE_CASE,
        mapping_version="test",
        mapping_hash="h" * 64,
        initiated_by="agent-1",
        payload_ciphertext=ciphertext,
        payload_key_id=key_id,
        lease_owner="worker-1" if lease else None,
        lease_until=now + timedelta(minutes=5) if lease else None,
    )
    # `created_at` is a database default, so age the row afterwards.
    Operation.objects.filter(pk=op.pk).update(
        created_at=now - age_days * DAY,
        completed_at=None if completed_days_ago is None else now - completed_days_ago * DAY,
    )
    return Operation.objects.get(pk=op.pk)


def age_audit_events(days, ids):
    """Back-date audit rows through the purge path (their hashes no longer match; they are purged anyway)."""
    with transaction.atomic():
        allow_purge()
        AuditEvent.objects.filter(pk__in=list(ids)).update(occurred_at=timezone.now() - days * DAY)


def purge(**kw):
    kw.setdefault("actor", "maint")
    kw.setdefault("retention_days", 730)
    return retention.purge(**kw)


# -- stale undelivered payloads --------------------------------------------------------


@pytest.mark.parametrize("status", retention.PAYLOAD_PURGE_STATUSES)
def test_stale_undelivered_payload_is_cleared_and_the_operation_failed(credential, cipher, status):
    op = make_operation(credential, cipher, status=status, age_days=40)
    counts = purge(undelivered_payload_days=30)
    op.refresh_from_db()
    assert counts["payloads"] == 1
    assert op.payload_ciphertext is None
    assert op.payload_key_id is None
    assert op.status == S.FAILED
    assert op.failed_at is not None


def test_a_sending_operation_is_left_alone_because_a_worker_owns_it(credential, cipher):
    assert S.SENDING not in retention.PAYLOAD_PURGE_STATUSES
    op = make_operation(credential, cipher, status=S.SENDING, age_days=400, lease=True)
    counts = purge(undelivered_payload_days=30)
    op.refresh_from_db()
    assert counts["payloads"] == 0
    assert op.status == S.SENDING
    assert bytes(op.payload_ciphertext)
    assert op.lease_owner == "worker-1"


def test_the_lease_is_cleared_and_the_purge_is_audited(credential, cipher):
    op = make_operation(credential, cipher, status=S.RETRY_WAIT, age_days=40, lease=True)
    purge(undelivered_payload_days=30, actor="maint-1")
    op.refresh_from_db()
    assert op.lease_owner is None
    assert op.lease_until is None

    failed = AuditEvent.objects.get(event_type="failed")
    assert failed.operation_id == op.pk
    assert failed.referral_id == op.referral_id
    assert failed.actor_type == "operator"
    assert failed.actor_id == "maint-1"
    assert failed.data == {
        "previous_status": "retry_wait",
        "status": "failed",
        "reason_code": "retention_payload_purged",
    }

    run_event = AuditEvent.objects.get(event_type="purge_run")
    assert run_event.data["purged_payloads"] == 1
    assert run_event.data["purged_operations"] == 0


def test_the_audit_event_never_holds_case_content(credential, cipher):
    make_operation(credential, cipher, status=S.QUEUED, age_days=40)
    purge(undelivered_payload_days=30)
    for event in AuditEvent.objects.all():
        assert "synthetic" not in str(event.data)


def test_recent_undelivered_operations_keep_their_payload(credential, cipher):
    recent = make_operation(credential, cipher, status=S.QUEUED, age_days=10)
    counts = purge(undelivered_payload_days=30)
    recent.refresh_from_db()
    assert counts["payloads"] == 0
    assert recent.status == S.QUEUED
    assert bytes(recent.payload_ciphertext)


def test_the_age_boundary_is_inclusive(credential, cipher):
    on_the_line = make_operation(credential, cipher, status=S.QUEUED, age_days=30)
    just_inside = make_operation(credential, cipher, status=S.QUEUED, age_days=29)
    counts = purge(undelivered_payload_days=30)
    on_the_line.refresh_from_db()
    just_inside.refresh_from_db()
    assert counts["payloads"] == 1
    assert on_the_line.status == S.FAILED
    assert just_inside.status == S.QUEUED


@pytest.mark.parametrize("status", [S.DELIVERED, S.CANCELLED])
def test_terminal_statuses_are_not_payload_purged(credential, cipher, status):
    op = make_operation(credential, cipher, status=status, age_days=400)
    counts = purge(undelivered_payload_days=30)
    op.refresh_from_db()
    assert counts["payloads"] == 0
    assert op.status == status
    assert bytes(op.payload_ciphertext)


def test_operations_without_a_payload_are_not_counted(credential, cipher):
    op = make_operation(credential, cipher, status=S.QUEUED, age_days=40, with_payload=False)
    counts = purge(undelivered_payload_days=30)
    op.refresh_from_db()
    assert counts["payloads"] == 0
    assert op.status == S.QUEUED


@pytest.mark.parametrize("days", [0, -1])
def test_payload_purge_is_off_unless_the_days_are_positive(credential, cipher, days):
    op = make_operation(credential, cipher, status=S.QUEUED, age_days=4000)
    counts = purge(undelivered_payload_days=days)
    op.refresh_from_db()
    assert counts["payloads"] == 0
    assert op.status == S.QUEUED
    assert bytes(op.payload_ciphertext)


def test_payload_purge_is_off_by_default(credential, cipher):
    op = make_operation(credential, cipher, status=S.QUEUED, age_days=4000)
    assert purge()["payloads"] == 0
    op.refresh_from_db()
    assert op.status == S.QUEUED


def test_dry_run_counts_but_changes_nothing(credential, cipher):
    stale = make_operation(credential, cipher, status=S.QUEUED, age_days=40, lease=True)
    delivered = make_operation(credential, cipher, status=S.DELIVERED, age_days=900, completed_days_ago=800)
    old_event = record("admin_viewed", "operator", "x")
    age_audit_events(900, [old_event.pk])
    events_before = AuditEvent.objects.count()

    counts = purge(undelivered_payload_days=30, dry_run=True)

    assert counts == {"payloads": 1, "operations": 1, "referrals": 0, "audit_events": 1}
    stale.refresh_from_db()
    assert stale.status == S.QUEUED
    assert bytes(stale.payload_ciphertext)
    assert stale.lease_owner == "worker-1"
    assert Operation.objects.filter(pk=delivered.pk).exists()
    assert AuditEvent.objects.count() == events_before
    assert not AuditEvent.objects.filter(event_type__in=["failed", "purge_run", "purge_checkpoint"]).exists()


# -- terminal operations, referrals and audit events ---------------------------------


def test_old_terminal_operations_and_their_referrals_are_purged(credential, cipher):
    delivered = make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=800)
    cancelled = make_operation(credential, cipher, status=S.CANCELLED, completed_days_ago=800)
    counts = purge()
    assert counts["operations"] == 2
    assert counts["referrals"] == 2
    assert not Operation.objects.filter(pk__in=[delivered.pk, cancelled.pk]).exists()
    assert not Referral.objects.exists()
    assert AuditEvent.objects.get(event_type="purge_run").data["purged_operations"] == 2


def test_recent_terminal_operations_are_untouched(credential, cipher):
    recent = make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=10)
    counts = purge()
    assert counts["operations"] == 0
    assert Operation.objects.filter(pk=recent.pk).exists()
    assert Referral.objects.filter(pk=recent.referral_id).exists()


@pytest.mark.parametrize("status", [S.QUEUED, S.RETRY_WAIT, S.UNRESOLVED, S.NEEDS_ACTION, S.FAILED])
def test_old_non_terminal_operations_are_not_purged_as_metadata(credential, cipher, status):
    op = make_operation(credential, cipher, status=status, age_days=900, completed_days_ago=800)
    assert purge()["operations"] == 0
    assert Operation.objects.filter(pk=op.pk).exists()


def test_a_referral_that_still_has_an_operation_is_kept(credential, cipher):
    referral = make_referral(credential)
    old = make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=800, referral=referral)
    live = make_operation(credential, cipher, status=S.QUEUED, referral=referral)
    counts = purge()
    assert counts == {"payloads": 0, "operations": 1, "referrals": 0, "audit_events": 0}
    assert not Operation.objects.filter(pk=old.pk).exists()
    assert Operation.objects.filter(pk=live.pk).exists()
    assert Referral.objects.filter(pk=referral.pk).exists()


def test_a_referral_with_a_re_referral_is_kept(credential, cipher):
    parent = make_referral(credential)
    make_referral(credential, parent=parent)  # the child has no operations either, but references the parent
    make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=800, referral=parent)
    counts = purge()
    assert counts["operations"] == 1
    assert counts["referrals"] == 0
    assert Referral.objects.filter(pk=parent.pk).exists()


def test_old_audit_events_are_purged_with_a_checkpoint_and_the_chain_still_verifies(credential, cipher):
    old = [record("admin_viewed", "operator", "x") for _ in range(3)]
    age_audit_events(900, [e.pk for e in old])
    survivors = [record("admin_viewed", "operator", "y") for _ in range(2)]
    last_old_hash = AuditEvent.objects.get(pk=old[-1].pk).hash

    counts = purge()

    assert counts["audit_events"] == 3
    assert not AuditEvent.objects.filter(pk__in=[e.pk for e in old]).exists()
    assert AuditEvent.objects.filter(pk__in=[e.pk for e in survivors]).count() == 2
    checkpoint = AuditEvent.objects.get(event_type="purge_checkpoint")
    assert checkpoint.data["last_purged_hash"] == last_old_hash
    assert checkpoint.data["count"] == 3
    assert verify_chain().ok


def test_the_chain_verifies_after_a_payload_purge_and_a_metadata_purge(credential, cipher):
    make_operation(credential, cipher, status=S.QUEUED, age_days=40)
    make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=800)
    old = [record("admin_viewed", "operator", "x") for _ in range(2)]
    age_audit_events(900, [e.pk for e in old])
    counts = purge(undelivered_payload_days=30)
    assert counts["payloads"] == 1
    assert counts["operations"] == 1
    assert counts["audit_events"] == 2
    assert verify_chain().ok
    assert verify_chain().events_checked >= 3  # checkpoint, failed, purge_run


def test_recent_audit_events_are_kept_and_there_is_no_checkpoint(credential, cipher):
    record("admin_viewed", "operator", "x")
    counts = purge()
    assert counts["audit_events"] == 0
    assert not AuditEvent.objects.filter(event_type="purge_checkpoint").exists()
    assert AuditEvent.objects.filter(event_type="purge_run").exists()
    assert verify_chain().ok


def test_purge_run_event_records_counts_only(credential, cipher):
    make_operation(credential, cipher, status=S.DELIVERED, completed_days_ago=800)
    purge(actor="maint-2")
    event = AuditEvent.objects.get(event_type="purge_run")
    assert event.actor_id == "maint-2"
    assert event.data == {"purged_payloads": 0, "purged_operations": 1, "purged_audit_events": 0, "count": 1}


def test_purge_with_nothing_to_do(credential, cipher):
    assert purge() == {"payloads": 0, "operations": 0, "referrals": 0, "audit_events": 0}
    assert verify_chain().ok


# -- key rotation ----------------------------------------------------------------------


def test_rotate_keys_reencrypts_held_payloads_and_audits(credential, cipher, settings):
    op = make_operation(credential, cipher)
    assert op.payload_key_id == 1
    settings.PRIMERO = {
        **settings.PRIMERO,
        "PAYLOAD_KEYS": "2:" + Fernet.generate_key().decode() + "," + settings.PRIMERO["PAYLOAD_KEYS"],
    }
    payload_module._cipher_for.cache_clear()
    try:
        assert retention.rotate_keys(actor="ops") == {"rotated": 1, "callback_secrets": 0, "skipped": 0}
        op.refresh_from_db()
        assert op.payload_key_id == 2
        assert payload_module.cipher().decrypt(op.payload_ciphertext, 2)["case"]
        event = AuditEvent.objects.get(event_type="payload_keys_rotated")
        assert event.data == {"rotated_payloads": 1, "rotated_callback_secrets": 0, "count": 0}
        assert retention.rotate_keys(actor="ops") == {
            "rotated": 0,
            "callback_secrets": 0,
            "skipped": 0,
        }  # already current
    finally:
        payload_module._cipher_for.cache_clear()


def test_rotate_keys_dry_run_changes_nothing(credential, cipher, settings):
    op = make_operation(credential, cipher)
    before = bytes(op.payload_ciphertext)
    settings.PRIMERO = {
        **settings.PRIMERO,
        "PAYLOAD_KEYS": "2:" + Fernet.generate_key().decode() + "," + settings.PRIMERO["PAYLOAD_KEYS"],
    }
    payload_module._cipher_for.cache_clear()
    try:
        assert retention.rotate_keys(actor="ops", dry_run=True) == {"rotated": 1, "callback_secrets": 0, "skipped": 0}
        op.refresh_from_db()
        assert op.payload_key_id == 1
        assert bytes(op.payload_ciphertext) == before
        assert not AuditEvent.objects.filter(event_type="payload_keys_rotated").exists()
    finally:
        payload_module._cipher_for.cache_clear()


def test_rotate_keys_skips_payloads_whose_key_was_removed(credential, cipher, settings):
    op = make_operation(credential, cipher)
    Operation.objects.filter(pk=op.pk).update(payload_key_id=9)  # a key this process does not hold
    assert retention.rotate_keys(actor="ops") == {"rotated": 0, "callback_secrets": 0, "skipped": 1}
    op.refresh_from_db()
    assert op.payload_key_id == 9
    assert AuditEvent.objects.get(event_type="payload_keys_rotated").data == {
        "rotated_payloads": 0,
        "rotated_callback_secrets": 0,
        "count": 1,
    }


def test_rotate_keys_ignores_operations_without_a_payload(credential, cipher):
    make_operation(credential, cipher, with_payload=False)
    assert retention.rotate_keys(actor="ops") == {"rotated": 0, "callback_secrets": 0, "skipped": 0}


def test_rotate_keys_also_reencrypts_callback_secrets(credential, cipher, settings):
    from primero.callbacks.client_secrets import load_secret, store_secret

    store_secret(credential, "synthetic-callback-secret")
    credential.save(update_fields=["callback_secret_ciphertext", "callback_secret_key_id"])
    old_key = settings.PRIMERO["PAYLOAD_KEYS"]
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": "2:" + Fernet.generate_key().decode() + "," + old_key}
    payload_module._cipher_for.cache_clear()
    try:
        assert retention.rotate_keys(actor="ops", dry_run=True)["callback_secrets"] == 1
        credential.refresh_from_db()
        assert credential.callback_secret_key_id == 1  # a dry run changes nothing
        assert retention.rotate_keys(actor="ops")["callback_secrets"] == 1
        credential.refresh_from_db()
        assert credential.callback_secret_key_id == 2
        assert load_secret(credential) == "synthetic-callback-secret"
        # The old key can now be retired without orphaning the secret.
        settings.PRIMERO = {
            **settings.PRIMERO,
            "PAYLOAD_KEYS": ",".join(settings.PRIMERO["PAYLOAD_KEYS"].split(",")[:1]),
        }
        payload_module._cipher_for.cache_clear()
        assert load_secret(credential) == "synthetic-callback-secret"
    finally:
        payload_module._cipher_for.cache_clear()
