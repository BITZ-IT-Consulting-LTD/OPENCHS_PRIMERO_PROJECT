"""End-to-end delivery against the mock Primero API (evidence level 2)."""

import pytest
from django.db.models.functions import Now

from primero.audit.verify import verify_chain
from primero.mock_primero import store
from primero.models import Alert, AuditEvent, ClientCredential, GatewayState, Operation, Outage
from primero.services.submission import submit_create_referral
from primero.worker import circuit
from primero.worker.loop import Worker
from primero.worker.queue import after

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def submit():
    create_client_key()
    client = ClientCredential.objects.get()

    def do(key="idem-key-0001", **overrides):
        submit_create_referral(client, key, referral_body(**overrides))
        return Operation.objects.get(idempotency_key=key)

    return do


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def make_due():
    Operation.objects.update(next_attempt_at=Now())


def reload(op):
    op.refresh_from_db()
    op.referral.refresh_from_db()
    return op


def test_referral_is_delivered_end_to_end(submit, worker):
    op = submit()
    assert worker.tick() == 1

    op = reload(op)
    assert op.status == "delivered" and op.step == "done"
    assert op.payload_ciphertext is None
    assert op.referral.linkage_state == "referred"
    case_uuid = str(op.referral.primero_case_uuid)

    case = store.get_case(case_uuid)
    assert op.referral.primero_case_display_id == case["case_id_display"]
    assert case["data"]["name_first"] == "Test"
    assert case["referrals"][0]["transitioned_to"] == "mock.case.worker"
    assert store.case_count() == 1
    assert list(op.attempts.order_by("id").values_list("step", "outcome")) == [
        ("create_case", "ok"),
        ("refer", "ok"),  # the read of the referral list before sending
        ("refer", "ok"),
        ("fetch_display_id", "ok"),
    ]
    assert verify_chain().ok
    assert worker.tick() == 0  # nothing left to do


def test_lost_response_is_reconciled_without_a_second_case(submit, worker):
    store.set_scenario("lost_after_commit:1500")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and op.last_error_class == "uncertain"
    assert store.case_count() == 1  # Primero committed; the gateway does not know yet

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    op = reload(op)
    assert op.status == "delivered"
    assert store.case_count() == 1
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="found").exists()


def test_timeout_before_commit_is_resent_after_check(submit, worker):
    store.set_scenario("timeout_before_commit:1500")
    op = submit()
    worker.tick()
    assert reload(op).status == "unresolved"
    assert store.case_count() == 0

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.case_count() == 1
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="resend").exists()


def test_transient_failure_retries_on_schedule(submit, worker):
    store.set_scenario("rate_limited")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "retry_wait" and op.retries_used == 1
    assert worker.tick() == 0  # not due yet

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"


def test_retry_budget_exhausted_marks_failed(submit, worker, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 100}
    store.set_scenario("rate_limited")
    op = submit()
    for _ in range(5):
        make_due()
        worker.tick()
    op = reload(op)
    assert op.status == "failed" and op.retries_used == 4
    assert op.payload_ciphertext is not None  # kept for an operator retry
    assert Alert.objects.filter(kind="operation_failed", resolved_at__isnull=True).exists()


def test_validation_refusal_needs_action(submit, worker):
    store.set_scenario("unprocessable:name_first")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "needs_action"
    assert (op.needs_action_code, op.needs_action_detail) == ("validation", "/name_first")


def test_refused_referral_keeps_the_created_case(submit, worker):
    store.set_scenario("referral_refused")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "needs_action" and op.needs_action_code == "referral_refused"
    assert op.step == "refer" and op.referral.linkage_state == "case_created"


def test_existing_case_with_our_reference_continues(submit, worker):
    """DD-05: after a gateway restore, the same UUID meets a 409 and delivery continues."""
    op = submit()
    store.create_case(
        str(op.referral.primero_case_uuid),
        {
            "module_id": "primeromodule-cp",
            "other_org_reference_no": "900001",
            "consent_for_services": True,
            "disclosure_other_orgs": True,
        },
    )
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.case_count() == 1


def test_existing_case_that_is_not_ours_needs_action(submit, worker):
    op = submit()
    store.create_case(str(op.referral.primero_case_uuid), {"other_org_reference_no": "someone-else"})
    worker.tick()
    op = reload(op)
    assert op.status == "needs_action" and op.needs_action_code == "uuid_conflict"


def test_outage_pauses_sending_without_using_retries(submit, worker, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 1, "CIRCUIT_COOLDOWN_SECONDS": 60}
    store.set_scenario("down_for:3600")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and op.retries_used == 0  # a 503 on a POST is uncertain
    assert circuit.current_state() == "open"
    assert Outage.objects.filter(closed_at__isnull=True).count() == 1

    make_due()
    assert worker.tick() == 0  # circuit open: nothing claimed, probe not due yet

    store.set_scenario("ok_204")
    state = GatewayState.objects.get(key="circuit")
    state.value["next_probe_at"] = "2000-01-01T00:00:00+00:00"
    state.save()
    assert worker.tick() == 1  # probe succeeds, half-open lets one operation through
    assert reload(op).status == "delivered"
    assert circuit.current_state() == "closed"
    assert Outage.objects.get().closed_at is not None


def test_expired_lease_becomes_unresolved(submit, worker):
    op = submit()
    Operation.objects.filter(id=op.id).update(status="sending", lease_owner="dead-worker", lease_until=after(-3600))
    worker.tick()  # sweeps the lease, then reconciles (case not found) and delivers
    op = reload(op)
    assert op.status == "delivered"
    assert AuditEvent.objects.filter(event_type="marked_unresolved", data__reason_code="lease_expired").exists()
