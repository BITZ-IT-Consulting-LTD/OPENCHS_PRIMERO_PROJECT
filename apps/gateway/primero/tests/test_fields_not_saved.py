"""A write that Primero accepts but silently drops fields from is held, never referred (SDD 8.5, 10.3)."""

import pytest

from primero.crypto.payload import cipher
from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, Operation
from primero.services.operator_actions import retry_now
from primero.services.submission import submit_create_referral, submit_update
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def quiet(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0, "DRAIN_RATE_PER_MINUTE": 0}


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.01, client=make_client(read_timeout=5))


def referral_posts(op):
    return store.requests_made("POST", f"/cases/{op.referral.primero_case_uuid}/referrals")


def test_create_with_a_dropped_field_is_held_before_the_referral(client_cred, worker):
    submit_create_referral(client_cred, "fns-key-0001", referral_body())
    store.set_scenario("unwritable:age")
    assert worker.tick() == 1

    op = Operation.objects.select_related("referral").get()
    assert op.status == "needs_action" and op.needs_action_code == "fields_not_saved"
    assert op.needs_action_detail == "age"  # the field ID, never a value
    assert op.step == "create_case"  # the create did not count as done
    assert store.case_count() == 1  # the case exists in Primero
    assert referral_posts(op) == []  # but it was not referred
    event = AuditEvent.objects.get(operation_id=op.id, event_type="needs_action")
    assert event.data["fields"] == ["age"] and event.data["needs_action_code"] == "fields_not_saved"


def test_retry_after_the_role_is_fixed_writes_the_fields_and_refers_exactly_once(client_cred, worker):
    submit_create_referral(client_cred, "fns-key-0002", referral_body())
    store.set_scenario("unwritable:age")
    worker.tick()
    op = Operation.objects.select_related("referral").get()
    assert op.status == "needs_action"

    # Retrying while the role is still wrong holds it again: a 409 must never skip the read-back.
    retry_now(op.id, "operator.test", "config_fixed")
    worker.tick()
    op.refresh_from_db()
    assert op.status == "needs_action" and op.needs_action_code == "fields_not_saved"
    assert referral_posts(op) == []

    store.set_scenario("ok_204")  # the role is fixed
    retry_now(op.id, "operator.test", "config_fixed")
    assert worker.tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"
    saved = store.get_case(str(op.referral.primero_case_uuid))["data"]
    assert saved["age"] == 12
    assert store.case_count() == 1  # still one case
    assert len(referral_posts(op)) == 1 and store.referral_count(str(op.referral.primero_case_uuid)) == 1


def test_a_409_without_an_earlier_failed_read_back_is_not_verified_again(client_cred, worker, make_client):
    """A restore or replay (409 on our own UUID) must not fail because of later edits by the Ministry."""
    submit_create_referral(client_cred, "fns-key-0003", referral_body())
    op = Operation.objects.select_related("referral").get()
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    make_client().create_case(op.referral.primero_case_uuid, payload["case"]["data"])  # the case already exists
    store.set_scenario("unwritable:age")  # would fail a read-back; none may happen
    patches_before = len(store.requests_made("PATCH"))
    worker.tick()
    assert len(store.requests_made("PATCH")) == patches_before
    assert Operation.objects.get().status == "delivered"


def test_patch_with_a_dropped_field_is_held(client_cred, worker):
    submit_create_referral(client_cred, "fns-key-0004", referral_body())
    worker.tick()
    op_create = Operation.objects.select_related("referral").get()
    assert op_create.status == "delivered"
    body = {
        "update": {"type": "supplementary_information", "reason": None, "initiated_by": "agent.test01"},
        "case": {"narrative": "Synthetic follow-up."},
    }
    submit_update(client_cred, op_create.referral.referral_ref, "fns-upd-0001", body)
    store.set_scenario("unwritable:notes_section")
    worker.tick()
    update = Operation.objects.get(type="send_update")
    assert update.status == "needs_action" and update.needs_action_code == "fields_not_saved"
    assert update.needs_action_detail == "notes_section"
