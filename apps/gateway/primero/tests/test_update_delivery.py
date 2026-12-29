"""Send Update delivery against the mock Primero API."""

import pytest
from django.db.models.functions import Now

from primero.crypto.binding import bind
from primero.crypto.payload import cipher
from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, Operation
from primero.services.submission import submit_create_referral, submit_update
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


@pytest.fixture
def referred(client_cred, worker):
    """A delivered Create Referral, so the case exists in the mock."""
    submit_create_referral(client_cred, "create-key-01", referral_body())
    worker.tick()
    op = Operation.objects.get(type="create_referral")
    assert op.status == "delivered"
    return op.referral


@pytest.fixture
def send(client_cred):
    def do(referral, key="upd-key-0001", type="supplementary_information", reason=None, **case):
        body = {
            "update": {"type": type, "reason": reason, "initiated_by": "agent.test01"},
            "case": case or {"narrative": "Synthetic follow-up."},
        }
        submit_update(client_cred, referral.referral_ref, key, body)
        return Operation.objects.get(idempotency_key=key)

    return do


def reload(op):
    op.refresh_from_db()
    return op


def notes(referral):
    return store.get_case(str(referral.primero_case_uuid))["data"]["notes_section"]


def make_due():
    Operation.objects.update(next_attempt_at=Now())


def test_update_is_delivered_and_note_is_appended(referred, send, worker):
    op = send(referred)
    assert worker.tick() == 1
    op = reload(op)
    assert op.status == "delivered" and op.step == "done" and op.payload_ciphertext is None
    rows = notes(referred)
    assert len(rows) == 2 and rows[1]["unique_id"] == op.subform_ids["notes_section"][0]
    assert list(op.attempts.values_list("step", "outcome")) == [("patch", "ok")]
    assert store.case_count() == 1


def test_update_waits_for_an_undelivered_create(referred, send, worker):
    """Linkage is `referred` but the create operation is not finished: the update must not overtake it."""
    create = Operation.objects.get(type="create_referral")
    bundle = bind({"readback_fields": ["case_id_display"]}, create.id, create.referral.primero_case_uuid)
    ciphertext, key_id = cipher().encrypt(bundle)
    Operation.objects.filter(id=create.id).update(
        status="retry_wait",
        step="fetch_display_id",
        completed_at=None,
        payload_ciphertext=ciphertext,
        payload_key_id=key_id,
    )
    op = send(referred)
    make_due()
    assert worker.tick() == 2  # the create first; the update only once the create is delivered
    assert reload(create).status == "delivered" and reload(op).status == "delivered"


def test_update_stays_blocked_behind_a_needs_action_create(referred, send, worker):
    create = Operation.objects.get(type="create_referral")
    Operation.objects.filter(id=create.id).update(status="needs_action")
    op = send(referred)
    assert worker.tick() == 0
    assert reload(op).status == "queued"


def test_lost_patch_response_is_reconciled_without_duplicate_row(referred, send, worker):
    op = send(referred)
    store.set_scenario("lost_after_commit:1500")
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and op.last_error_class == "uncertain"
    assert len(notes(referred)) == 2  # Primero applied it; the gateway did not hear back

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert len(notes(referred)) == 2
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="found").exists()


def test_timeout_before_commit_is_resent_after_check(referred, send, worker):
    op = send(referred)
    store.set_scenario("timeout_before_commit:1500")
    worker.tick()
    assert reload(op).status == "unresolved"
    assert len(notes(referred)) == 1

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert len(notes(referred)) == 2
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="resend").exists()


def test_refused_update_needs_action(referred, send, worker):
    op = send(referred)
    store.set_scenario("unprocessable:notes_section")
    worker.tick()
    op = reload(op)
    assert op.status == "needs_action"
    assert (op.needs_action_code, op.needs_action_detail) == ("validation", "/notes_section")
    assert len(notes(referred)) == 1


def test_transient_failure_retries(referred, send, worker):
    op = send(referred)
    store.set_scenario("unavailable_n:1")
    worker.tick()
    assert reload(op).status == "unresolved"  # a 503 on a PATCH may have been applied: reconcile first
    make_due()
    worker.tick()
    assert reload(op).status == "delivered" and len(notes(referred)) == 2


def test_field_update_reconciles_by_value(referred, send, worker):
    op = send(referred, type="correction", reason="Synthetic correction.", cat_id_1="362271")
    store.set_scenario("lost_after_commit:1500")
    worker.tick()
    assert reload(op).status == "unresolved"
    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.get_case(str(referred.primero_case_uuid))["data"]["protection_concerns"] == ["sexual_abuse"]
