"""Operator actions (System Design Document, section 8.10) against the mock Primero API."""

import pytest
from django.contrib.auth.models import Group, User
from django.urls import reverse

from primero.admin import OPERATOR_GROUP
from primero.mock_primero import store
from primero.models import Alert, Attempt, AuditEvent, ClientCredential, Operation
from primero.services import operator_actions as actions
from primero.services.operator_actions import OperatorActionError
from primero.services.submission import submit_create_referral
from primero.worker import circuit
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

ACTOR = "operator.test"


@pytest.fixture
def submit():
    create_client_key()
    credential = ClientCredential.objects.get()

    def do(key="idem-key-0001"):
        submit_create_referral(credential, key, referral_body())
        return Operation.objects.get(idempotency_key=key)

    return do


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def reload(op):
    op.refresh_from_db()
    op.referral.refresh_from_db()
    return op


def force(op, **fields):
    Operation.objects.filter(pk=op.pk).update(**fields)
    return reload(op)


def events(op, event_type):
    return list(AuditEvent.objects.filter(operation_id=op.pk, event_type=event_type))


def make_user(username, *, operator):
    user = User.objects.create_user(username, password="synthetic-pass", is_staff=True)
    if operator:
        user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
    return user


# -- retry now ----------------------------------------------------------------------


@pytest.mark.parametrize("status", ["failed", "retry_wait"])
def test_retry_now_requeues_and_resets_budget(submit, status):
    op = force(submit(), status=status, retries_used=3)
    Alert.objects.create(kind="operation_failed", dedup_key=f"failed:{op.id}")

    actions.retry_now(op.pk, ACTOR, "primero_recovered")

    op = reload(op)
    assert op.status == "queued" and op.retries_used == 0 and op.failed_at is None
    (event,) = events(op, "manual_retry")
    assert event.actor_type == "operator" and event.actor_id == ACTOR
    assert event.data["reason_code"] == "primero_recovered" and event.data["previous_status"] == status
    assert not Alert.objects.filter(resolved_at__isnull=True).exists()


@pytest.mark.parametrize("status", ["queued", "sending", "unresolved", "needs_action", "delivered", "cancelled"])
def test_retry_now_refused_from_other_statuses(submit, status):
    op = force(submit(), status=status)
    with pytest.raises(OperatorActionError):
        actions.retry_now(op.pk, ACTOR, "primero_recovered")
    assert reload(op).status == status and not events(op, "manual_retry")


def test_reason_code_is_required_and_fixed(submit):
    op = force(submit(), status="failed")
    for bad in ("", "free text about a child", "duplicate_submission"):
        with pytest.raises(OperatorActionError):
            actions.retry_now(op.pk, ACTOR, bad)
    assert reload(op).status == "failed"


def test_retried_operation_is_delivered_by_the_worker(submit, worker):
    op = force(submit(), status="failed", retries_used=5)
    actions.retry_now(op.pk, ACTOR, "transient_cleared")
    worker.tick()
    assert reload(op).status == "delivered"


# -- cancel -------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["queued", "retry_wait", "failed", "needs_action"])
def test_cancel_removes_payload(submit, status):
    op = force(submit(), status=status)
    assert op.payload_ciphertext is not None
    actions.cancel(op.pk, ACTOR, "duplicate_submission")

    op = reload(op)
    assert op.status == "cancelled" and op.payload_ciphertext is None and op.completed_at
    (event,) = events(op, "cancelled")
    assert event.actor_type == "operator" and event.data["reason_code"] == "duplicate_submission"


@pytest.mark.parametrize("status", ["sending", "unresolved", "delivered", "cancelled"])
def test_cancel_refused_from_other_statuses(submit, status):
    op = force(submit(), status=status)
    with pytest.raises(OperatorActionError):
        actions.cancel(op.pk, ACTOR, "duplicate_submission")
    assert reload(op).status == status


def test_cancel_refused_after_case_was_created(submit):
    op = force(submit(), status="retry_wait", step="refer")
    with pytest.raises(OperatorActionError, match="already exists"):
        actions.cancel(op.pk, ACTOR, "submitted_in_error")
    assert reload(op).payload_ciphertext is not None


# -- resolve uncertain --------------------------------------------------------------


def lost_response(submit, worker):
    store.set_scenario("lost_after_commit:1500")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and store.case_count() == 1
    store.set_scenario("ok_204")
    return op


def test_resolve_exists_continues_without_a_second_case(submit, worker):
    op = lost_response(submit, worker)
    display_id = str(op.referral.primero_case_uuid)[:7]

    actions.resolve_uncertain(op.pk, ACTOR, "checked_in_primero", exists=True, evidence_ref=display_id)

    op = reload(op)
    assert op.status == "queued" and op.step == "refer" and op.last_error_class is None
    assert op.referral.linkage_state == "case_created" and op.referral.primero_case_display_id == display_id
    (event,) = events(op, "manual_resolve")
    assert event.actor_type == "operator" and event.data["resolution"] == "exists"
    assert event.data["reason_code"] == "checked_in_primero"
    assert display_id not in str(event.data)

    worker.tick()
    assert reload(op).status == "delivered"
    assert store.case_count() == 1
    assert Attempt.objects.filter(operation=op, step="create_case").count() == 1  # never sent again


def test_resolve_exists_needs_evidence_and_it_is_validated(submit, worker):
    op = lost_response(submit, worker)
    for bad in ("", "has spaces and a name", "x" * 65):
        with pytest.raises(OperatorActionError):
            actions.resolve_uncertain(op.pk, ACTOR, "checked_in_primero", exists=True, evidence_ref=bad)
    assert reload(op).status == "unresolved" and not events(op, "manual_resolve")


def test_resolve_absent_resends_from_the_same_step(submit, worker):
    store.set_scenario("timeout_before_commit:1500")
    op = submit()
    worker.tick()
    assert reload(op).status == "unresolved" and store.case_count() == 0
    store.set_scenario("ok_204")

    actions.resolve_uncertain(op.pk, ACTOR, "confirmed_with_primero_admin", exists=False)

    op = reload(op)
    assert op.status == "queued" and op.step == "create_case" and op.last_error_class is None
    assert events(op, "manual_resolve")[0].data["resolution"] == "absent"
    worker.tick()
    assert reload(op).status == "delivered" and store.case_count() == 1


@pytest.mark.parametrize("status", ["queued", "failed", "retry_wait", "needs_action", "sending"])
def test_resolve_refused_unless_unresolved(submit, status):
    op = force(submit(), status=status)
    with pytest.raises(OperatorActionError):
        actions.resolve_uncertain(op.pk, ACTOR, "checked_in_primero", exists=False)
    assert reload(op).status == status


# -- circuit ------------------------------------------------------------------------


def test_clear_circuit_resumes_sending():
    with pytest.raises(OperatorActionError):
        actions.clear_circuit(ACTOR, "credentials_fixed")  # closed already

    circuit.open_for_auth("worker-test")
    assert circuit.current_state() == "open"
    assert Alert.objects.filter(dedup_key="circuit_open", resolved_at__isnull=True).exists()

    assert actions.clear_circuit(ACTOR, "credentials_fixed") == "open"

    assert circuit.current_state() == "closed"
    assert not Alert.objects.filter(dedup_key="circuit_open", resolved_at__isnull=True).exists()
    event = AuditEvent.objects.filter(event_type="circuit_closed", actor_type="operator").get()
    assert event.actor_id == ACTOR and event.data["reason_code"] == "credentials_fixed"


# -- admin --------------------------------------------------------------------------


def changelist_post(client, action, ops_, **extra):
    data = {"action": action, "_selected_action": [str(o.pk) for o in ops_], **extra}
    return client.post(reverse("admin:primero_operation_changelist"), data)


def test_admin_retry_needs_confirmation_then_applies(client, submit):
    client.force_login(make_user("operator.test", operator=True))
    op = force(submit(), status="failed")

    page = changelist_post(client, "retry_now", [op])
    body = page.content.decode()
    assert page.status_code == 200 and op.referral.referral_ref in body and "reason_code" in body
    assert reload(op).status == "failed"  # nothing happens before confirmation

    changelist_post(client, "retry_now", [op], apply="1", reason_code="primero_recovered")
    assert reload(op).status == "queued"
    assert events(op, "manual_retry")[0].actor_id == "operator.test"


def test_admin_requires_a_valid_reason(client, submit):
    client.force_login(make_user("operator.test", operator=True))
    op = force(submit(), status="failed")
    changelist_post(client, "retry_now", [op], apply="1", reason_code="anything else")
    assert reload(op).status == "failed"


def test_admin_single_operation_cancel(client, submit):
    client.force_login(make_user("operator.test", operator=True))
    op = submit()
    url = reverse("admin:primero_operation_operate", args=[op.pk, "cancel"])
    detail = client.get(reverse("admin:primero_operation_change", args=[op.pk])).content.decode()
    assert url in detail and "payload_ciphertext" not in detail
    assert client.get(url).status_code == 200
    client.post(url, {"apply": "1", "reason_code": "submitted_in_error"})
    assert reload(op).status == "cancelled"


def test_admin_clear_circuit_action(client):
    client.force_login(make_user("operator.test", operator=True))
    circuit.open_for_auth("worker-test")
    url = reverse("admin:primero_gatewaystate_changelist")
    data = {"action": "clear_circuit", "_selected_action": ["circuit"]}
    assert client.post(url, data).status_code == 200
    client.post(url, {**data, "apply": "1", "reason_code": "primero_recovered"})
    assert circuit.current_state() == "closed"


def test_non_operators_are_refused(client, submit):
    client.force_login(make_user("staff.only", operator=False))
    op = force(submit(), status="failed")
    assert changelist_post(client, "retry_now", [op], apply="1", reason_code="primero_recovered").status_code == 403
    url = reverse("admin:primero_operation_operate", args=[op.pk, "retry"])
    assert client.post(url, {"apply": "1", "reason_code": "primero_recovered"}).status_code == 403
    gw = reverse("admin:primero_gatewaystate_changelist")
    assert client.post(gw, {"action": "clear_circuit", "_selected_action": ["circuit"]}).status_code == 403
    assert reload(op).status == "failed" and not events(op, "manual_retry")


def test_admin_stays_read_only(client, submit):
    client.force_login(make_user("operator.test", operator=True))
    op = submit()
    assert client.get(reverse("admin:primero_operation_add")).status_code == 403
    assert client.get(reverse("admin:primero_operation_delete", args=[op.pk])).status_code == 403
