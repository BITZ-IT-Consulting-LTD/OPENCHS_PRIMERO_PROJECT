"""Backlog drain rate after an outage (System Design Document, 10.6)."""

import threading
from datetime import timedelta

import pytest
from django.utils.dateparse import parse_datetime

from primero.models import ClientCredential, GatewayState, Operation
from primero.services.submission import submit_create_referral
from primero.worker import circuit, drain
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def quiet_settings(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0, "DRAIN_RATE_PER_MINUTE": 30}


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


def submit(client_cred, n, **referral):
    body = referral_body(referral={"openchs_referral_id": f"R-DR-{n}", **referral})
    submit_create_referral(client_cred, f"drain-key-{n:04d}", body)


def drain_row():
    return GatewayState.objects.get(key=drain.KEY).value


def rewind(seconds):
    """Make the bucket think the last refill was `seconds` ago."""
    row = GatewayState.objects.get(key=drain.KEY)
    row.value["refilled_at"] = (parse_datetime(row.value["refilled_at"]) - timedelta(seconds=seconds)).isoformat()
    row.value["tokens"] = 0.0 if row.value["tokens"] < 1 else row.value["tokens"]
    row.save()


def empty_bucket():
    row = GatewayState.objects.get(key=drain.KEY)
    row.value["tokens"] = 0.0
    row.save()


def start_drain():
    GatewayState.objects.filter(key=drain.KEY).delete()
    drain.start()


def worker(make_client):
    return Worker(poll_seconds=0.01, client=make_client(read_timeout=5))


# -- when the drain starts ----------------------------------------------------------------------


def test_closing_the_circuit_after_an_outage_starts_the_drain():
    GatewayState.objects.create(key=circuit.KEY, value={"state": circuit.OPEN, "failures": 5})
    circuit.record_success("w1")
    assert drain_row()["active"] is True
    assert circuit.current_state() == circuit.CLOSED


def test_a_success_on_a_closed_circuit_starts_nothing():
    circuit.record_success("w1")
    assert not GatewayState.objects.filter(key=drain.KEY).exists()


def test_rate_zero_turns_the_limit_off(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRAIN_RATE_PER_MINUTE": 0}
    drain.start()
    assert not GatewayState.objects.filter(key=drain.KEY).exists()
    assert not drain.active()
    assert drain.take_token() and drain.take_token()


# -- the bucket -----------------------------------------------------------------------------------


def test_tokens_are_spaced_by_the_rate():
    start_drain()
    assert drain.take_token() is True
    assert drain.take_token() is False  # the next one is due 2 s later at 30 per minute
    rewind(1)
    assert drain.take_token() is False
    rewind(2)
    assert drain.take_token() is True


def test_the_bucket_never_holds_more_than_one_token():
    start_drain()
    rewind(3600)  # an hour idle does not allow a burst afterwards
    assert drain.take_token() is True
    assert drain.take_token() is False


def test_a_refunded_token_can_be_taken_again():
    start_drain()
    assert drain.take_token() is True
    drain.refund()
    assert drain.take_token() is True


def test_outside_a_drain_there_is_no_limit():
    assert drain.take_token() and drain.take_token() and drain.take_token()


def test_workers_share_one_bucket():
    start_drain()
    barrier = threading.Barrier(4)
    results = []

    def go():
        from django.db import connections

        try:
            barrier.wait(30)
            results.append(drain.take_token())
        finally:
            connections.close_all()

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == [False, False, False, True]


# -- the worker ------------------------------------------------------------------------------------


def test_worker_sends_at_the_drain_rate_and_then_waits(make_client, client_cred):
    for n in range(3):
        submit(client_cred, n)
    start_drain()
    w = worker(make_client)
    assert w.tick() == 1  # one token: one operation, although the batch allows five
    assert w.tick() == 0  # no token yet
    assert Operation.objects.filter(status="delivered").count() == 1
    rewind(2)
    assert w.tick() == 1
    assert Operation.objects.filter(status="delivered").count() == 2


def test_emergencies_never_wait_for_a_token(make_client, client_cred):
    submit(client_cred, 1)
    submit(client_cred, 2, emergency=True)
    start_drain()
    empty_bucket()
    w = worker(make_client)
    assert w.tick() == 1
    delivered = Operation.objects.get(status="delivered")
    assert delivered.referral.emergency is True  # the emergency went, the ordinary one waits
    assert Operation.objects.get(status="queued").referral.emergency is False


def test_emergencies_go_first_even_with_a_token(make_client, client_cred):
    submit(client_cred, 1)
    submit(client_cred, 2, emergency=True)
    start_drain()
    w = worker(make_client)
    assert w.tick() == 2  # the emergency without a token, then the ordinary one with it
    assert list(Operation.objects.order_by("completed_at").values_list("referral__emergency", flat=True)) == [
        True,
        False,
    ]


def test_the_drain_ends_when_nothing_is_waiting(make_client, client_cred):
    submit(client_cred, 1)
    start_drain()
    w = worker(make_client)
    assert w.tick() == 1
    rewind(2)
    assert w.tick() == 0
    assert drain_row()["active"] is False
    assert not drain.active()
    submit(client_cred, 2)
    submit(client_cred, 3)
    assert w.tick() == 2  # back to the normal rate


def test_an_idle_claim_gives_the_token_back(make_client, client_cred):
    start_drain()
    w = worker(make_client)
    assert w.tick() == 0
    # The drain ended; had it not, the unused token must still be there.
    assert drain.take_token() is True
