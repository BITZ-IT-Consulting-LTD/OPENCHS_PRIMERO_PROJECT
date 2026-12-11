"""Intake and queue safety: one referral per case, payload binding, Unicode, age and date of birth, claim index."""

import threading

import pytest
from django.db import connection

from primero.api.errors import ApiError
from primero.crypto.binding import bind, unbind
from primero.crypto.payload import cipher
from primero.identifiers import primero_case_uuid
from primero.mapping.config import get_mapping
from primero.mapping.engine import build_create
from primero.mock_primero import store
from primero.models import ClientCredential, Operation, Referral
from primero.services.submission import record_consent, submit_create_referral
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body
from .test_concurrency import WAIT, run_threads

pytestmark = pytest.mark.django_db(transaction=True)

E_ACUTE = chr(0xE9)
E_COMBINING = "e" + chr(0x301)


@pytest.fixture(autouse=True)
def quiet(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0, "DRAIN_RATE_PER_MINUTE": 0}


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


def body_for(referral_id, case_id, **referral):
    return referral_body(referral={"openchs_referral_id": referral_id, **referral}, case={"id": case_id})


# -- one live referral per OPENCHS case --------------------------------------------------------


def test_second_referral_for_the_same_case_is_refused_with_the_existing_reference(client_cred):
    submit_create_referral(client_cred, "case-key-0001", body_for("R-A", "CASE-1"))
    first = Referral.objects.get()
    with pytest.raises(ApiError) as exc:
        submit_create_referral(client_cred, "case-key-0002", body_for("R-B", "CASE-1"))
    assert exc.value.status_code == 409 and exc.value.error_code == "case_already_referred"
    assert exc.value.fields == [{"path": "case.id", "code": "already_referred", "referral_ref": first.referral_ref}]
    assert Referral.objects.count() == 1 and Operation.objects.count() == 1


def test_the_same_referral_id_is_still_a_duplicate_not_a_second_case(client_cred):
    submit_create_referral(client_cred, "case-key-0003", body_for("R-A", "CASE-1"))
    with pytest.raises(ApiError) as exc:
        submit_create_referral(client_cred, "case-key-0004", body_for("R-A", "CASE-1"))
    assert exc.value.error_code == "duplicate_referral"


def test_a_different_case_or_a_different_client_is_not_blocked(client_cred):
    submit_create_referral(client_cred, "case-key-0005", body_for("R-A", "CASE-1"))
    submit_create_referral(client_cred, "case-key-0006", body_for("R-B", "CASE-2"))
    create_client_key("openchs-other")
    other = ClientCredential.objects.get(name="openchs-other")
    submit_create_referral(other, "case-key-0007", body_for("R-C", "CASE-1"))
    assert Referral.objects.count() == 3


def test_a_referral_cancelled_before_it_reached_primero_does_not_block_a_new_one(client_cred):
    submit_create_referral(client_cred, "case-key-0008", body_for("R-A", "CASE-1"))
    first = Referral.objects.get()
    record_consent(
        client_cred,
        first.referral_ref,
        "case-consent-1",
        {
            "status": "withdrawn",
            "lawful_basis": "consent",
            "supervisor_authorised_by": None,
            "recorded_by": "agent.test01",
        },
    )
    assert Operation.objects.get().status == "cancelled"
    submit_create_referral(client_cred, "case-key-0009", body_for("R-B", "CASE-1"))
    assert Referral.objects.count() == 2


def test_concurrent_submissions_for_one_case_with_different_referral_ids_make_one_referral(client_cred):
    barrier = threading.Barrier(6)

    def submit(n):
        def go():
            barrier.wait(WAIT)
            try:
                submit_create_referral(client_cred, f"case-race-{n:04d}", body_for(f"R-RACE-{n}", "CASE-RACE"))
                return 202
            except ApiError as exc:
                return exc.status_code, exc.error_code

        return go

    results = run_threads([submit(n) for n in range(6)])
    assert results.count(202) == 1
    assert results.count((409, "case_already_referred")) == 5
    assert Referral.objects.filter(openchs_case_id="CASE-RACE").count() == 1
    assert Operation.objects.count() == 1


# -- the payload is bound to its operation and case -------------------------------------------


def test_bind_round_trip_and_mismatch():
    import uuid

    op_id, case = uuid.uuid4(), uuid.uuid4()
    bundle = {"case": {"data": {"a": 1}}}
    assert unbind(bind(bundle, op_id, case), op_id, case) == bundle
    with pytest.raises(ValueError):
        unbind(bind(bundle, op_id, case), uuid.uuid4(), case)
    with pytest.raises(ValueError):
        unbind(bind(bundle, op_id, case), op_id, uuid.uuid4())
    with pytest.raises(ValueError):
        unbind(bundle, op_id, case)  # no binding at all


def test_stored_payload_carries_the_binding(client_cred):
    submit_create_referral(client_cred, "bind-key-0001", body_for("R-A", "CASE-1"))
    op = Operation.objects.select_related("referral").get()
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    assert payload["_bind"] == {"operation_id": str(op.id), "case_uuid": str(op.referral.primero_case_uuid)}


def test_a_ciphertext_moved_to_another_operation_is_never_sent(client_cred, make_client):
    submit_create_referral(client_cred, "bind-key-0002", body_for("R-A", "CASE-1"))
    submit_create_referral(client_cred, "bind-key-0003", body_for("R-B", "CASE-2"))
    first, second = Operation.objects.order_by("seq")
    Operation.objects.filter(pk=second.pk).update(
        payload_ciphertext=first.payload_ciphertext, payload_key_id=first.payload_key_id
    )
    Worker(poll_seconds=0.01, client=make_client(read_timeout=5)).tick()
    second.refresh_from_db()
    assert second.status == "needs_action" and second.needs_action_code == "payload_unreadable"
    assert second.needs_action_detail == "binding"
    assert second.attempts.count() == 0
    assert Operation.objects.get(pk=first.pk).status == "delivered"
    assert store.case_count() == 1  # only the first referral's own case


def test_a_payload_without_the_binding_is_never_sent(client_cred, make_client):
    submit_create_referral(client_cred, "bind-key-0004", body_for("R-A", "CASE-1"))
    op = Operation.objects.get()
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    payload.pop("_bind")
    ciphertext, key_id = cipher().encrypt(payload)
    Operation.objects.filter(pk=op.pk).update(payload_ciphertext=ciphertext, payload_key_id=key_id)
    Worker(poll_seconds=0.01, client=make_client(read_timeout=5)).tick()
    op.refresh_from_db()
    assert op.status == "needs_action"
    assert (op.needs_action_code, op.needs_action_detail) == ("payload_unreadable", "binding")
    assert op.attempts.count() == 0 and store.case_count() == 0


# -- Unicode ---------------------------------------------------------------------------------


def test_new_referral_ids_are_stored_normalised_and_the_uuid_follows(client_cred):
    submit_create_referral(client_cred, "nfc-key-0001", body_for("R-R" + E_COMBINING + "mi", "CASE-1"))
    referral = Referral.objects.get()
    assert referral.openchs_referral_id == "R-R" + E_ACUTE + "mi"
    assert referral.primero_case_uuid == primero_case_uuid(client_cred.name, "R-R" + E_ACUTE + "mi")


def test_the_same_id_typed_two_ways_is_one_referral(client_cred):
    submit_create_referral(client_cred, "nfc-key-0002", body_for("R-R" + E_ACUTE + "mi", "CASE-1"))
    with pytest.raises(ApiError) as exc:
        submit_create_referral(client_cred, "nfc-key-0003", body_for("R-R" + E_COMBINING + "mi", "CASE-1"))
    assert exc.value.error_code == "duplicate_referral"


def test_an_id_stored_unnormalised_keeps_its_uuid(client_cred):
    old_id = "R-R" + E_COMBINING + "mi"
    old_uuid = primero_case_uuid(client_cred.name, old_id)
    submit_create_referral(client_cred, "nfc-key-0004", body_for("R-OLD", "CASE-1"))
    Referral.objects.update(openchs_referral_id=old_id, primero_case_uuid=old_uuid)  # as stored before normalising
    with pytest.raises(ApiError) as exc:
        submit_create_referral(client_cred, "nfc-key-0005", body_for(old_id, "CASE-1"))
    assert exc.value.error_code == "duplicate_referral"
    referral = Referral.objects.get()
    assert referral.primero_case_uuid == old_uuid and referral.openchs_referral_id == old_id


# -- blank names, age and date of birth through the engine --------------------------------------------


def create_result(client=None, **referral):
    return build_create(referral_body(referral=referral or None, client=client), get_mapping(), "LSR-TEST")


@pytest.mark.parametrize("name", ["", "   ", None, chr(0), "\t \n"])
def test_a_blank_child_name_is_a_required_issue_never_a_crash_or_a_made_up_name(name):
    result = create_result(client={"contact_fullname": name})
    assert not result.ok
    assert ("case.clients[0].contact_fullname", "required") in {(i.path, i.code) for i in result.issues}
    data = result.payload_bundle["case"]["data"]
    assert "name_first" not in data and "name_last" not in data


def test_age_and_date_of_birth_that_disagree_by_more_than_a_year_are_refused():
    result = create_result(client={"contact_age": "5", "contact_dob": "2000-01-01"})
    assert [(i.path, i.code) for i in result.issues] == [("case.clients[0].contact_age", "age_dob_mismatch")]


def test_age_and_date_of_birth_that_agree_are_accepted():
    from datetime import date

    today = date.today()
    dob = date(today.year - 12, 1, 1).isoformat()
    assert create_result(client={"contact_age": "12", "contact_dob": dob}).ok
    assert create_result(client={"contact_age": "13", "contact_dob": dob}).ok  # a year's slack for birthdays


def test_a_future_date_of_birth_is_refused():
    result = create_result(client={"contact_dob": "2999-01-01"})
    assert ("case.clients[0].contact_dob", "invalid_date") in {(i.path, i.code) for i in result.issues}


# -- the claim query can use the partial index --------------------------------------------------


def test_the_due_index_covers_every_claimable_status():
    with connection.cursor() as cursor:
        cursor.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_op_due'")
        definition = cursor.fetchone()[0]
    for status in ("queued", "retry_wait", "unresolved"):
        assert status in definition


def test_the_claim_filter_can_use_the_due_index():
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        # Ask whether the index can satisfy the due-time range and ordering. On a
        # tiny fixture the planner may prefer the status index plus a cheap sort.
        cursor.execute("SET LOCAL enable_sort = off")
        cursor.execute(
            "EXPLAIN SELECT id FROM primero_operation WHERE status = ANY(%s) AND next_attempt_at <= now() "
            "ORDER BY next_attempt_at LIMIT 1",
            [["queued", "retry_wait", "unresolved"]],
        )
        plan = "\n".join(row[0] for row in cursor.fetchall())
    assert "ix_op_due" in plan
