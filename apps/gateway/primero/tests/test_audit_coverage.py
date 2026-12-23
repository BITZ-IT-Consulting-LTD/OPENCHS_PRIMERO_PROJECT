"""Audit coverage (#43): each required event is recorded with the right actor and no case content,
and reading the audit trail is itself audited and role-restricted."""

import json

import pytest
from django.contrib.auth.models import Group, User
from django.db.models.functions import Now
from django.urls import reverse

from primero.admin import OPERATOR_GROUP, VIEWER_GROUP
from primero.audit.verify import verify_chain
from primero.audit.writer import ALLOWED_DATA_KEYS
from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, Operation
from primero.services import operator_actions
from primero.services.submission import submit_create_referral, submit_update
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body
from .test_delivery_safety import seed_case

pytestmark = pytest.mark.django_db(transaction=True)

OPERATOR = "operator.test01"
CONTENT = ("Synthetic narrative", "Test Child Example", "0000000000", "900001", "R-000123")


@pytest.fixture
def cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def worker(make_client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 100}
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def submit(cred, key="audit-cov-1"):
    submit_create_referral(cred, key, referral_body())
    return Operation.objects.get(idempotency_key=key)


def events(event_type, **filters):
    return list(AuditEvent.objects.filter(event_type=event_type, **filters).order_by("id"))


def assert_metadata_only(*found):
    """Every stored key is allow-listed and no case value appears anywhere in the event."""
    assert found
    for event in found:
        assert set(event.data) <= ALLOWED_DATA_KEYS
        text = json.dumps(event.data, default=str) + event.actor_id
        assert not any(value in text for value in CONTENT)


def due():
    Operation.objects.update(next_attempt_at=Now())


# -- AC2: one test per required event ----------------------------------------------------------


def test_initiate_and_confirm_are_recorded_on_the_submitted_event(cred):
    submit(cred)
    (event,) = events("referral_submitted")
    assert event.actor_type == "client" and event.actor_id == "agent.test01"  # who initiated
    assert event.data["initiated_by"] == "agent.test01"
    assert event.data["confirmed_at"].startswith("2000-01-01T10:00:00")  # when it was confirmed
    assert event.data["openchs_client"] == "openchs-test"
    assert_metadata_only(event)


def test_submit_to_the_queue_is_recorded(cred):
    op = submit(cred)
    (event,) = events("operation_queued", operation_id=op.pk)
    assert event.actor_type == "client" and event.data["status"] == "queued"
    assert_metadata_only(event)


def test_acknowledge_is_recorded_when_primero_accepts(cred, worker):
    op = submit(cred)
    worker.tick()
    (event,) = events("delivered", operation_id=op.pk)
    assert event.actor_type == "system" and event.actor_id == worker.worker_id
    assert_metadata_only(event)


def test_fail_is_recorded_per_attempt_and_at_the_end(cred, worker, settings):
    op = submit(cred)
    store.set_scenario("rate_limited:0")
    for _ in range(5):
        due()
        worker.tick()
    attempts = events("attempt_failed", operation_id=op.pk)
    assert len(attempts) == 4 and attempts[0].data["http_status"] == 429
    (final,) = events("failed", operation_id=op.pk)
    assert final.actor_id == worker.worker_id
    assert_metadata_only(final, *attempts)


def test_each_automatic_retry_is_recorded_with_its_number_and_wait(cred, worker):
    op = submit(cred)
    store.set_scenario("rate_limited:0")
    for _ in range(4):
        due()
        worker.tick()
    scheduled = events("retry_scheduled", operation_id=op.pk)
    assert [e.data["attempt_no"] for e in scheduled] == [1, 2, 3, 4]
    assert all(e.actor_type == "system" and e.actor_id == worker.worker_id for e in scheduled)
    assert [e.data["duration_seconds"] for e in scheduled] == [15, 30, 60, 120]  # the mock mapping's waits
    assert_metadata_only(*scheduled)


def test_manual_retry_is_recorded_with_operator_and_reason(cred, worker):
    op = submit(cred)
    store.set_scenario("rate_limited:0")
    for _ in range(5):
        due()
        worker.tick()
    operator_actions.retry_now(op.pk, OPERATOR, "primero_recovered")
    (event,) = events("manual_retry", operation_id=op.pk)
    assert event.actor_type == "operator" and event.actor_id == OPERATOR
    assert event.data["reason_code"] == "primero_recovered"
    assert_metadata_only(event)


def test_manual_cancel_is_recorded_with_operator_and_reason(cred):
    op = submit(cred)
    operator_actions.cancel(op.pk, OPERATOR, "submitted_in_error")
    (event,) = events("cancelled", operation_id=op.pk)
    assert event.actor_type == "operator" and event.actor_id == OPERATOR
    assert event.data["reason_code"] == "submitted_in_error"
    assert_metadata_only(event)


def test_reconcile_is_recorded_when_an_existing_case_is_found(cred, worker):
    op = submit(cred)
    seed_case(op)
    worker.tick()
    (event,) = events("reconciled", operation_id=op.pk, data__reason_code="found")
    assert event.actor_type == "system" and event.actor_id == worker.worker_id
    assert_metadata_only(event)


def test_update_is_recorded_with_its_initiating_agent(cred, worker):
    op = submit(cred)
    worker.tick()
    body = {
        "update": {"type": "supplementary_information", "reason": None, "initiated_by": "agent.test02"},
        "case": {"narrative": "Synthetic follow-up."},
    }
    submit_update(cred, op.referral.referral_ref, "audit-cov-upd", body)
    (event,) = events("update_submitted")
    assert event.actor_type == "client" and event.actor_id == "agent.test02"
    assert event.data["update_type"] == "supplementary_information"
    assert_metadata_only(event)


def test_config_change_is_recorded_with_the_activating_user(settings):
    from primero.mapping import activation, config

    config.get_mapping()  # development auto-activation
    event = AuditEvent.objects.filter(event_type="config_loaded").latest("id")
    assert event.actor_id == activation.AUTO_ACTOR
    assert event.data["mapping_hash"] and event.data["rows_added"] > 0
    assert_metadata_only(event)


# -- AC4: reading the trail is restricted and recorded ----------------------------------------


def user(name, *, group=None, superuser=False):
    account = User.objects.create_user(name, password="synthetic-pass", is_staff=True, is_superuser=superuser)
    if group:
        account.groups.add(Group.objects.get_or_create(name=group)[0])
    return account


def test_opening_the_audit_list_is_recorded_with_the_staff_username(client, cred):
    submit(cred)
    client.force_login(user("viewer.test", group=VIEWER_GROUP))
    assert client.get(reverse("admin:primero_auditevent_changelist")).status_code == 200
    (event,) = events("audit_viewed")
    assert event.actor_type == "operator" and event.actor_id == "viewer.test"
    assert event.data == {"reason_code": "list"}
    assert verify_chain().ok


def test_opening_one_audit_event_is_recorded_without_its_content(client, cred):
    submit(cred)
    target = AuditEvent.objects.order_by("id").first()
    client.force_login(user("operator.view", group=OPERATOR_GROUP))
    assert client.get(reverse("admin:primero_auditevent_change", args=[target.pk])).status_code == 200
    (event,) = events("audit_viewed")
    assert event.actor_id == "operator.view"
    assert event.data == {"reason_code": "detail", "event_id": target.pk}
    assert_metadata_only(event)
    assert verify_chain().ok


def test_staff_without_a_gateway_role_gets_nothing_and_leaves_no_event(client, cred):
    submit(cred)
    target = AuditEvent.objects.order_by("id").first()
    client.force_login(user("staff.only"))
    assert client.get(reverse("admin:primero_auditevent_changelist")).status_code == 403
    assert client.get(reverse("admin:primero_auditevent_change", args=[target.pk])).status_code == 403
    assert not events("audit_viewed")


def test_an_anonymous_visitor_gets_nothing_and_leaves_no_event(client, cred):
    submit(cred)
    response = client.get(reverse("admin:primero_auditevent_changelist"))
    assert response.status_code == 302 and "login" in response["Location"]
    assert not events("audit_viewed")


def test_nobody_can_change_or_delete_audit_events_through_the_admin(client, cred):
    submit(cred)
    target = AuditEvent.objects.order_by("id").first()
    client.force_login(user("root.test", superuser=True))
    assert client.get(reverse("admin:primero_auditevent_delete", args=[target.pk])).status_code == 403
    original = target.event_type
    client.post(reverse("admin:primero_auditevent_change", args=[target.pk]), {"event_type": "x"})
    target.refresh_from_db()
    assert target.event_type == original and AuditEvent.objects.filter(pk=target.pk).exists()
