import logging
import uuid

import pytest
from django.db import transaction

from primero.audit import writer as audit
from primero.audit.chain import GENESIS_HASH
from primero.audit.redaction import RedactingFilter, redact
from primero.audit.verify import verify_chain
from primero.models import AuditEvent

pytestmark = pytest.mark.django_db


def test_events_form_a_verifiable_chain():
    operation_id = uuid.uuid4()
    first = audit.record(
        "operation_queued", "client", "openchs-test", operation=operation_id, data={"status": "queued"}
    )
    second = audit.record("delivered", "system", "worker-1", operation=operation_id, data={"status": "delivered"})

    assert first.prev_hash == GENESIS_HASH
    assert second.prev_hash == first.hash
    assert verify_chain().ok
    assert verify_chain().events_checked == 2


def test_non_allow_listed_keys_are_dropped():
    event = audit.record("referral_submitted", "client", "openchs-test", data={"status": "queued", "name": "Child"})
    assert event.data == {"status": "queued"}


def test_unknown_event_type_is_refused():
    with pytest.raises(ValueError):
        audit.record("something_else", "system", "worker-1")


def test_tampering_is_detected():
    audit.record("operation_queued", "client", "openchs-test", data={"status": "queued"})
    tampered = audit.record("delivered", "system", "worker-1", data={"status": "delivered"})
    audit.record("purge_run", "system", "worker-1", data={"count": 0})

    with transaction.atomic():
        audit.allow_purge()  # the trigger refuses this otherwise (see test_audit_table_is_append_only)
        AuditEvent.objects.filter(pk=tampered.pk).update(data={"status": "failed"})
    report = verify_chain()
    assert not report.ok
    assert report.first_broken_id == tampered.pk


def test_a_broken_chain_opens_the_alert_and_a_whole_one_resolves_it():
    from primero.audit.verify import ALERT_KEY, verify_and_alert
    from primero.models import Alert

    audit.record("operation_queued", "client", "openchs-test", data={"status": "queued"})
    tampered = audit.record("delivered", "system", "worker-1", data={"status": "delivered"})
    assert verify_and_alert().ok and not Alert.objects.filter(dedup_key=ALERT_KEY).exists()

    with transaction.atomic():
        audit.allow_purge()
        AuditEvent.objects.filter(pk=tampered.pk).update(data={"status": "failed"})
    assert not verify_and_alert().ok
    alert = Alert.objects.get(dedup_key=ALERT_KEY, resolved_at__isnull=True)
    assert alert.kind == "audit_chain_broken"

    with transaction.atomic():
        audit.allow_purge()
        AuditEvent.objects.filter(pk=tampered.pk).update(data={"status": "delivered"})
    assert verify_and_alert().ok
    alert.refresh_from_db()
    assert alert.resolved_at is not None


@pytest.mark.parametrize(
    ("raw", "leaked"),
    [
        ("Authorization: Bearer eyJhbGciOi.abc.def", "eyJhbGciOi"),
        ('login body {"user": {"user_name": "x", "password": "hunter2"}}', "hunter2"),
        ("password=hunter2 retry", "hunter2"),
        ('payload {"name_first": "Synthetic", "age": 12}', "Synthetic"),
    ],
)
def test_redaction_removes_secrets_and_content(raw, leaked):
    assert leaked not in redact(raw)


def test_filter_redacts_formatted_arguments():
    record = logging.LogRecord("primero", logging.INFO, __file__, 1, "sent %s", ({"name_first": "Synthetic"},), None)
    RedactingFilter().filter(record)
    assert "Synthetic" not in record.getMessage()
