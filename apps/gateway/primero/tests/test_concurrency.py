"""Real concurrency: threads, each with its own database connection, against the mock Primero.

The tests in test_delivery_safety.py simulate two workers one after the other through leases.
Here the workers really overlap. Everything is synchronised with barriers and events (no sleeps
as synchronisation), and the property asserted is the one that matters: exactly one case and
exactly one referral in Primero per OPENCHS referral, because Primero has no uniqueness check
on referrals.
"""

import logging
import threading

import pytest
from django.db import connections, transaction
from rest_framework.test import APIClient

from primero.mock_primero import store
from primero.models import Attempt, ClientCredential, Operation, Referral
from primero.services.submission import submit_create_referral, submit_update
from primero.worker.loop import Worker
from primero.worker.queue import after, claim, sweep_expired_leases

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 30  # upper bound for any wait, so a bug fails the test instead of hanging it


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def workers(make_client):
    def build(n):
        return [Worker(poll_seconds=0.01, client=make_client(read_timeout=5)) for _ in range(n)]

    return build


def start_thread(fn):
    """Start fn in its own thread (own DB connection, closed at the end); returns (thread, errors)."""
    errors = []

    def wrap():
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread by finish()
            errors.append(exc)
        finally:
            connections.close_all()

    thread = threading.Thread(target=wrap, daemon=True)
    thread.start()
    return thread, errors


def finish(thread, errors):
    thread.join(WAIT)
    assert not thread.is_alive(), "thread did not finish"
    if errors:
        raise errors[0]


def run_threads(targets):
    """Run each callable in its own thread, return their results, re-raise the first failure."""
    results = [None] * len(targets)

    def slot(i, fn):
        def go():
            results[i] = fn()

        return go

    started = [start_thread(slot(i, fn)) for i, fn in enumerate(targets)]
    for thread, errors in started:
        finish(thread, errors)
    return results


def refer_posts(case_id):
    return store.requests_made("POST", f"/cases/{case_id}/referrals")


def assert_one_case_one_referral(*referrals):
    assert store.case_count() == len(referrals)
    for ref in referrals:
        case_id = str(ref.primero_case_uuid)
        assert store.referral_count(case_id) == 1
        assert len(refer_posts(case_id)) == 1  # exactly one POST was ever sent


# -- several workers at once ---------------------------------------------------------------------


def test_four_workers_run_creates_and_updates_without_duplicates(client_cred, workers):
    creates, updates_per_case = 8, 2
    # Three referrals are delivered first, so that updates can be queued for them.
    for i in range(3):
        submit_create_referral(client_cred, f"pre-{i}", referral_body(referral={"openchs_referral_id": f"R-PRE-{i}"}))
    (seed,) = workers(1)
    while seed.tick():
        pass
    pre = list(Referral.objects.order_by("created_at"))
    assert len(pre) == 3 and Operation.objects.filter(status="delivered").count() == 3

    for i in range(creates):
        submit_create_referral(client_cred, f"new-{i}", referral_body(referral={"openchs_referral_id": f"R-NEW-{i}"}))
    for ref in pre:
        for n in range(updates_per_case):
            body = {
                "update": {"type": "supplementary_information", "reason": None, "initiated_by": "agent.test01"},
                "case": {"narrative": f"Synthetic follow-up {n}."},
            }
            submit_update(client_cred, ref.referral_ref, f"upd-{ref.referral_ref}-{n}", body)
    total = creates + 3 * updates_per_case
    queued_ids = set(Operation.objects.exclude(status="delivered").values_list("id", flat=True))
    assert len(queued_ids) == total

    barrier = threading.Barrier(4)

    def drain(worker):
        def go():
            barrier.wait(WAIT)  # all four start at the same moment
            processed = 0
            for _ in range(500):
                n = worker.tick()
                processed += n
                if n == 0 and not Operation.objects.exclude(status="delivered").exists():
                    break
            return processed

        return go

    counts = run_threads([drain(w) for w in workers(4)])

    assert sum(counts) == total  # every operation processed exactly once, by exactly one worker
    ops = Operation.objects.filter(id__in=queued_ids)
    assert set(ops.values_list("status", flat=True)) == {"delivered"}
    assert set(ops.values_list("attempt_count", flat=True)) == {1}
    # No step ran twice: one create_case per create, one patch per update, no failed call.
    ok = Attempt.objects.filter(outcome="ok")
    assert ok.filter(step="create_case").count() == 3 + creates
    assert ok.filter(step="patch").count() == 3 * updates_per_case
    assert Attempt.objects.exclude(outcome="ok").count() == 0

    referrals = list(Referral.objects.all())
    assert len(referrals) == 3 + creates
    assert all(r.linkage_state == "referred" for r in referrals)
    assert_one_case_one_referral(*referrals)
    for ref in pre:
        rows = store.get_case(str(ref.primero_case_uuid))["data"]["notes_section"]
        assert len(rows) == 1 + updates_per_case
        assert len({r["unique_id"] for r in rows}) == len(rows)


# -- claiming -------------------------------------------------------------------------------------


def test_two_workers_racing_for_one_operation_only_one_claims_it(client_cred):
    submit_create_referral(client_cred, "race-1", referral_body())
    barrier = threading.Barrier(2)

    def contender(name):
        def go():
            barrier.wait(WAIT)
            return [op.id for op in claim(name, 1, 300)]

        return go

    first, second = run_threads([contender("worker-a"), contender("worker-b")])
    assert len(first) + len(second) == 1
    op = Operation.objects.get()
    assert op.status == "sending" and op.attempt_count == 1
    assert op.lease_owner == ("worker-a" if first else "worker-b")


def test_a_row_locked_by_another_transaction_is_skipped_not_waited_for(client_cred):
    """SKIP LOCKED: the claim neither blocks on a locked row nor takes it."""
    submit_create_referral(client_cred, "lock-1", referral_body())
    locked, release = threading.Event(), threading.Event()

    def holder():
        with transaction.atomic():
            list(Operation.objects.select_for_update())
            locked.set()
            assert release.wait(WAIT)

    thread, errors = start_thread(holder)
    try:
        assert locked.wait(WAIT)
        assert claim("worker-a", 1, 300) == []  # returns at once instead of blocking
        assert Operation.objects.get().status == "queued"
    finally:
        release.set()
        finish(thread, errors)
    assert [op.id for op in claim("worker-a", 1, 300)] == [Operation.objects.get().id]


def test_concurrent_claims_never_hand_out_the_same_operation(client_cred):
    for i in range(6):
        submit_create_referral(client_cred, f"many-{i}", referral_body(referral={"openchs_referral_id": f"R-M-{i}"}))
    barrier = threading.Barrier(4)

    def grab(name):
        def go():
            barrier.wait(WAIT)
            got = []
            while ops := claim(name, 1, 300):
                got.append(ops[0].id)
            return got

        return go

    results = run_threads([grab(f"w{i}") for i in range(4)])
    flat = [op_id for got in results for op_id in got]
    assert len(flat) == 6 and len(set(flat)) == 6


# -- lease expiry mid-operation -------------------------------------------------------------------


class Stall:
    """Pauses one client method after the real call returned, until released."""

    def __init__(self, client, method):
        self.reached, self.proceed = threading.Event(), threading.Event()
        real = getattr(client, method)

        def stalled(*args, **kwargs):
            result = real(*args, **kwargs)
            self.reached.set()
            assert self.proceed.wait(WAIT)
            return result

        setattr(client, method, stalled)


def test_stalled_worker_loses_its_lease_and_its_late_write_is_refused(client_cred, workers, caplog):
    caplog.set_level(logging.WARNING, logger="primero.worker")
    submit_create_referral(client_cred, "stall-1", referral_body())
    op = Operation.objects.get()
    worker_a, worker_b = workers(2)
    stall = Stall(worker_a.connector.client, "refer_case")  # the referral is committed upstream, then A stalls

    thread, errors = start_thread(worker_a.tick)
    assert stall.reached.wait(WAIT)
    assert store.referral_count(str(op.referral.primero_case_uuid)) == 1

    # The lease runs out (plus grace) while A is stuck: the sweeper parks the operation.
    Operation.objects.filter(id=op.id).update(lease_until=after(-3600))
    assert sweep_expired_leases() == 1
    op.refresh_from_db()
    assert op.status == "unresolved" and op.lease_owner is None

    # Another worker takes over, reconciles with a read, finds the referral and finishes.
    assert worker_b.tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"
    completed_at = op.completed_at

    # A wakes up: its write is refused by the ownership check and changes nothing.
    stall.proceed.set()
    finish(thread, errors)
    op.refresh_from_db()
    assert op.status == "delivered" and op.completed_at == completed_at and op.lease_owner is None
    assert "lease lost" in caplog.text
    assert Operation.objects.count() == 1
    assert_one_case_one_referral(op.referral)


def test_worker_past_its_lease_sends_nothing_more_after_waking(client_cred, workers):
    submit_create_referral(client_cred, "stall-2", referral_body())
    op = Operation.objects.get()
    worker_a, worker_b = workers(2)
    stall = Stall(worker_a.connector.client, "create_case")  # the case is created, then A stalls

    thread, errors = start_thread(worker_a.tick)
    assert stall.reached.wait(WAIT)
    case_id = str(op.referral.primero_case_uuid)
    Operation.objects.filter(id=op.id).update(lease_until=after(-5))  # expired; the sweeper has not acted yet
    stall.proceed.set()
    finish(thread, errors)

    assert refer_posts(case_id) == []  # A saw its lease was no longer live and sent nothing further
    assert store.referral_count(case_id) == 0 and store.case_count() == 1
    op.refresh_from_db()
    # A's completed create_case was recorded (nobody had taken the lease yet), but its next call, the
    # read of the referral list, was refused by the live-lease check: it stays leased, ready to be swept.
    assert op.status == "sending" and op.step == "refer" and op.lease_owner == worker_a.worker_id

    Operation.objects.filter(id=op.id).update(lease_until=after(-3600))
    assert sweep_expired_leases() == 1
    assert worker_b.tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"
    assert_one_case_one_referral(op.referral)


# -- duplicate submissions through the API --------------------------------------------------------


def post_concurrently(token, bodies_and_keys):
    barrier = threading.Barrier(len(bodies_and_keys))

    def submit(body, key):
        def go():
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            barrier.wait(WAIT)
            response = api.post("/api/primero/v1/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)
            return response.status_code, response.json()

        return go

    return run_threads([submit(body, key) for body, key in bodies_and_keys])


def test_concurrent_submissions_with_the_same_idempotency_key_make_one_operation():
    results = post_concurrently(create_client_key(), [(referral_body(), "same-key-0001")] * 6)
    assert sorted(code for code, _ in results) == [200] * 5 + [202]  # one accepted, the rest replays
    assert len({body["operation_id"] for _, body in results}) == 1
    assert Referral.objects.count() == 1 and Operation.objects.count() == 1


def test_concurrent_submissions_with_different_keys_make_one_referral():
    pairs = [(referral_body(), f"other-key-000{i}") for i in range(6)]  # the same OPENCHS referral id
    results = post_concurrently(create_client_key(), pairs)
    assert sorted(code for code, _ in results) == [202] + [409] * 5
    assert Referral.objects.count() == 1 and Operation.objects.count() == 1


def test_duplicate_submissions_deliver_one_case_and_one_referral(workers):
    post_concurrently(create_client_key(), [(referral_body(), f"deliver-key-{i}") for i in range(4)])
    barrier = threading.Barrier(3)

    def drain(worker):
        def go():
            barrier.wait(WAIT)
            while worker.tick():
                pass

        return go

    run_threads([drain(w) for w in workers(3)])
    assert Operation.objects.get().status == "delivered"
    assert_one_case_one_referral(Referral.objects.get())
