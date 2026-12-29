"""More real-concurrency races: the circuit breaker row, consent withdrawal against a worker, update ordering.

Same approach as test_concurrency.py: threads with their own database connections, barriers and
events for synchronisation (no sleeps), against the mock Primero.
"""

import threading

import pytest

from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, ConsentRecord, GatewayState, Operation, Outage, Referral
from primero.services.submission import record_consent, submit_create_referral, submit_update
from primero.worker import circuit
from primero.worker.executors import OperationExecutor
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body
from .test_concurrency import WAIT, finish, run_threads, start_thread

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def quiet(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0, "DRAIN_RATE_PER_MINUTE": 0}


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def workers(make_client):
    def build(n):
        return [Worker(poll_seconds=0.01, client=make_client(read_timeout=5)) for _ in range(n)]

    return build


def circuit_value():
    return GatewayState.objects.get(key=circuit.KEY).value


# -- the circuit breaker row ------------------------------------------------------------------------


def test_four_workers_recording_failures_lose_no_update(settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 10_000}
    barrier = threading.Barrier(4)
    per_worker = 25

    def hammer(name):
        def go():
            barrier.wait(WAIT)
            for _ in range(per_worker):
                circuit.record_transient_failure(name)

        return go

    run_threads([hammer(f"w{i}") for i in range(4)])
    value = circuit_value()
    assert value["failures"] == 4 * per_worker  # every increment survived the concurrent updates
    assert value["state"] == circuit.CLOSED


def test_concurrent_failures_trip_the_circuit_exactly_once_and_successes_recover_it(settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 5}
    barrier = threading.Barrier(4)

    def fail(name):
        def go():
            barrier.wait(WAIT)
            return [circuit.record_transient_failure(name) for _ in range(6)]

        return go

    results = run_threads([fail(f"w{i}") for i in range(4)])
    value = circuit_value()
    assert value["state"] == circuit.OPEN
    assert value["failures"] == 24
    assert Outage.objects.count() == 1 and Outage.objects.get().closed_at is None  # tripped once, not four times
    assert AuditEvent.objects.filter(event_type="circuit_opened").count() == 1
    # Failures 1-4 report "not open"; from the fifth on every caller is told it is open.
    flat = [flag for row in results for flag in row]
    assert flat.count(False) == 4 and flat.count(True) == 20

    barrier2 = threading.Barrier(4)

    def succeed(name):
        def go():
            barrier2.wait(WAIT)
            circuit.record_success(name)

        return go

    run_threads([succeed(f"w{i}") for i in range(4)])
    value = circuit_value()
    assert value["state"] == circuit.CLOSED and value["failures"] == 0
    assert AuditEvent.objects.filter(event_type="circuit_closed").count() == 1  # one recovery, not four
    assert Outage.objects.get().closed_at is not None


def test_mixed_failures_and_successes_neither_deadlock_nor_corrupt_the_row(settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 10_000}
    barrier = threading.Barrier(4)

    def mixed(name, fail):
        def go():
            barrier.wait(WAIT)
            for _ in range(40):
                (circuit.record_transient_failure if fail else circuit.record_success)(name)

        return go

    run_threads([mixed("w0", True), mixed("w1", False), mixed("w2", True), mixed("w3", False)])
    value = circuit_value()  # the row is intact and still a valid state, whatever the interleaving
    assert value["state"] == circuit.CLOSED
    assert 0 <= value["failures"] <= 80
    circuit.record_success("final")
    assert circuit_value()["failures"] == 0


# -- consent withdrawal against a worker ------------------------------------------------------------


WITHDRAWN = {
    "status": "withdrawn",
    "lawful_basis": "consent",
    "supervisor_authorised_by": None,
    "recorded_by": "agent.test01",
}


class Gate:
    """Pauses a callable the first time it is entered, until released."""

    def __init__(self, owner, name):
        self.reached, self.proceed = threading.Event(), threading.Event()
        real = getattr(owner, name)
        calls = []

        def gated(*args, **kwargs):
            if not calls:
                calls.append(1)
                self.reached.set()
                assert self.proceed.wait(WAIT)
            return real(*args, **kwargs)

        setattr(owner, name, gated)


def deliver_one(client_cred, workers, ref="R-CN-1"):
    submit_create_referral(client_cred, f"cn-create-{ref}", referral_body(referral={"openchs_referral_id": ref}))
    (seed,) = workers(1)
    while seed.tick():
        pass
    referral = Referral.objects.get(openchs_referral_id=ref)
    assert referral.linkage_state == "referred"
    return referral


def withdraw(client_cred, referral_ref, key="withdraw-0001"):
    return record_consent(client_cred, referral_ref, key, dict(WITHDRAWN))


def writes():
    """Every non-GET request the mock Primero has seen."""
    return [r for r in store.requests_made() if r[0] != "GET"]


def update(n):
    return {
        "update": {"type": "supplementary_information", "reason": None, "initiated_by": "agent.test01"},
        "case": {"narrative": f"Synthetic follow-up {n}."},
    }


def test_withdrawal_before_the_worker_looks_cancels_a_queued_create(client_cred, workers):
    submit_create_referral(client_cred, "cn-1", referral_body())
    referral = Referral.objects.get()
    withdraw(client_cred, referral.referral_ref)
    (worker,) = workers(1)
    assert worker.tick() == 0
    assert Operation.objects.get().status == "cancelled"
    assert writes() == [] and store.case_count() == 0


def test_withdrawal_between_claim_and_consent_check_stops_a_create(client_cred, workers, monkeypatch):
    submit_create_referral(client_cred, "cn-2", referral_body())
    referral = Referral.objects.get()
    gate = Gate(OperationExecutor, "_stop_if_consent_withdrawn")
    (worker,) = workers(1)
    thread, errors = start_thread(worker.tick)
    assert gate.reached.wait(WAIT)  # claimed (status sending), about to check consent
    assert Operation.objects.get().status == "sending"
    withdraw(client_cred, referral.referral_ref)  # does not touch a sending operation
    gate.proceed.set()
    finish(thread, errors)

    op = Operation.objects.get()
    assert op.status == "cancelled"  # nothing had reached Primero, so it is cancelled
    assert writes() == [] and store.case_count() == 0


def test_withdrawal_while_the_case_is_being_created_holds_the_create_before_the_referral(client_cred, workers):
    submit_create_referral(client_cred, "cn-3", referral_body())
    referral = Referral.objects.get()
    (worker,) = workers(1)
    gate = Gate(worker.connector.client, "create_case")  # consent was checked; the request is about to go out
    thread, errors = start_thread(worker.tick)
    assert gate.reached.wait(WAIT)
    withdraw(client_cred, referral.referral_ref)
    sent_before = len(writes())
    gate.proceed.set()
    finish(thread, errors)

    op = Operation.objects.get()
    # The create already in flight completes (it cannot be recalled) ...
    assert store.case_count() == 1 and len(writes()) == sent_before + 1
    # ... but nothing further is sent: the referral is never made and the operation is held for an operator.
    assert store.referral_count(str(referral.primero_case_uuid)) == 0
    assert op.status == "needs_action" and op.needs_action_code == "consent_withdrawn"
    assert writes().count(("POST", f"/cases/{referral.primero_case_uuid}/referrals")) == 0


def test_withdrawal_during_an_update_in_flight_sends_nothing_after_it(client_cred, workers):
    referral = deliver_one(client_cred, workers)
    submit_update(client_cred, referral.referral_ref, "cn-upd-1", update(1))
    submit_update(client_cred, referral.referral_ref, "cn-upd-2", update(2))
    first, second = Operation.objects.filter(type="send_update").order_by("seq")
    (worker,) = workers(1)
    gate = Gate(worker.connector.client, "patch_case")
    thread, errors = start_thread(worker.tick)
    assert gate.reached.wait(WAIT)
    sent_before = len(writes())
    withdraw(client_cred, referral.referral_ref)
    gate.proceed.set()
    finish(thread, errors)

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == "delivered"  # in flight when the withdrawal arrived: not recalled
    assert second.status == "cancelled"  # still queued behind it: cancelled by the withdrawal
    assert len(writes()) == sent_before + 1  # exactly the one in-flight PATCH, nothing after it
    assert worker.tick() == 0 and len(writes()) == sent_before + 1


def test_withdrawal_between_claim_and_consent_check_cancels_an_update(client_cred, workers):
    referral = deliver_one(client_cred, workers)
    submit_update(client_cred, referral.referral_ref, "cn-upd-3", update(3))
    gate = Gate(OperationExecutor, "_stop_if_consent_withdrawn")
    (worker,) = workers(1)
    sent_before = len(writes())
    thread, errors = start_thread(worker.tick)
    assert gate.reached.wait(WAIT)
    withdraw(client_cred, referral.referral_ref)
    gate.proceed.set()
    finish(thread, errors)
    assert Operation.objects.get(type="send_update").status == "cancelled"
    assert len(writes()) == sent_before  # no PATCH


def race_withdrawal_against_worker(client_cred, workers, i):
    ref = f"R-RACE-{i}"
    submit_create_referral(client_cred, f"race-c-{i}", referral_body(referral={"openchs_referral_id": ref}))
    referral = Referral.objects.get(openchs_referral_id=ref)
    (worker,) = workers(1)
    barrier = threading.Barrier(2)
    seen = []

    def do_worker():
        barrier.wait(WAIT)
        while worker.tick():
            pass

    def do_withdraw():
        barrier.wait(WAIT)
        withdraw(client_cred, referral.referral_ref, f"race-w-{i}")
        seen.append(len(writes()))

    run_threads([do_worker, do_withdraw])
    return referral, seen[0]


def test_concurrent_withdrawal_and_worker_end_in_an_allowed_state_for_every_interleaving(client_cred, workers):
    """No gates: a real race, repeated. Whatever the order, nothing is sent after the worker has seen it."""
    for i in range(6):
        referral, at_withdrawal = race_withdrawal_against_worker(client_cred, workers, i)
        op = Operation.objects.get(referral=referral)
        assert op.status in {"cancelled", "needs_action", "delivered"}, op.status
        if op.status == "needs_action":
            assert op.needs_action_code == "consent_withdrawn"
        if op.status == "cancelled":
            assert not store.get_case(str(referral.primero_case_uuid))  # nothing of it ever reached Primero
        # What was in flight at the withdrawal may complete; nothing starts afterwards.
        later = len(writes())
        assert later >= at_withdrawal
        (worker,) = workers(1)
        worker.tick()
        assert len(writes()) == later
    assert ConsentRecord.objects.count() == 6


# -- update ordering ----------------------------------------------------------------------------------


def submit_two_updates_together(client_cred, referral, round_no):
    barrier = threading.Barrier(2)

    def submit(n):
        def go():
            barrier.wait(WAIT)
            return submit_update(
                client_cred, referral.referral_ref, f"ord-{round_no}-{n}", update(f"{round_no}-{n}")
            ).http_status

        return go

    return run_threads([submit(1), submit(2)])


def drain_with_two_workers(workers, referral):
    barrier = threading.Barrier(2)

    def drain(worker):
        def go():
            barrier.wait(WAIT)
            for _ in range(200):
                worker.tick()
                if not Operation.objects.filter(referral=referral).exclude(status="delivered").exists():
                    break

        return go

    run_threads([drain(w) for w in workers(2)])


def test_two_concurrent_updates_are_applied_in_seq_order(client_cred, workers):
    for round_no in range(5):
        referral = deliver_one(client_cred, workers, ref=f"R-ORD-{round_no}")
        assert submit_two_updates_together(client_cred, referral, round_no) == [202, 202]
        ops = list(Operation.objects.filter(referral=referral, type="send_update").order_by("seq"))
        assert len(ops) == 2 and ops[0].seq < ops[1].seq

        drain_with_two_workers(workers, referral)
        assert {o.status for o in Operation.objects.filter(referral=referral)} == {"delivered"}
        rows = store.get_case(str(referral.primero_case_uuid))["data"]["notes_section"]
        # The note of the update with the lower seq was written first (the create's own note comes before both).
        wanted = [f"Synthetic follow-up {round_no}-{op.idempotency_key.rsplit('-', 1)[1]}." for op in ops]
        assert [r["note_text"] for r in rows][-2:] == wanted
