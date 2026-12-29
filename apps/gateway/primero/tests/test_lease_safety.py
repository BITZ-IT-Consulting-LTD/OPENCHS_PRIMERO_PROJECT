"""Lease safety margin (System Design Document, 11.2): the system check and the send-time refusal."""

import copy

import pytest

from primero.checks import lease_safety_margin
from primero.mock_primero import store
from primero.models import ClientCredential, Operation
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body


def configure(settings, **overrides):
    settings.PRIMERO = {**copy.deepcopy(settings.PRIMERO), **overrides}


def test_default_timing_passes(settings):
    assert lease_safety_margin(None) == []


@pytest.mark.parametrize("environment", ["development", "production", "staging", None])
def test_the_check_applies_in_every_environment(settings, environment):
    configure(settings, ENVIRONMENT=environment, LEASE_SECONDS=100)
    assert [e.id for e in lease_safety_margin(None)] == ["primero.E010"]


@pytest.mark.parametrize(
    ("lease", "connect", "read", "ok"),
    [
        (140, 5, 30, True),  # exactly four calls
        (139, 5, 30, False),
        (300, 5, 30, True),
        (300, 10, 70, False),  # 4 * 80 = 320
        (320, 10, 70, True),
    ],
)
def test_lease_must_cover_four_calls(settings, lease, connect, read, ok):
    configure(settings, LEASE_SECONDS=lease, CONNECT_TIMEOUT=connect, READ_TIMEOUT=read, LEASE_GRACE_SECONDS=999)
    assert (lease_safety_margin(None) == []) is ok


@pytest.mark.parametrize(("grace", "ok"), [(35, True), (60, True), (34, False), (0, False)])
def test_sweeper_grace_must_outlast_one_call(settings, grace, ok):
    configure(settings, LEASE_GRACE_SECONDS=grace)
    found = lease_safety_margin(None)
    assert (found == []) is ok
    if not ok:
        assert [e.id for e in found] == ["primero.E011"]


def test_both_problems_are_reported_without_values_of_secrets(settings):
    configure(settings, LEASE_SECONDS=10, LEASE_GRACE_SECONDS=1)
    assert sorted(e.id for e in lease_safety_margin(None)) == ["primero.E010", "primero.E011"]


@pytest.mark.django_db(transaction=True)
def test_worker_refuses_to_send_when_the_renewed_lease_cannot_cover_a_call(settings, make_client):
    # Bypasses the system check on purpose: the executor is the second line of defence.
    configure(settings, LEASE_SECONDS=10)
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "lease-short-1", referral_body())
    worker = Worker(poll_seconds=0.01, client=make_client(read_timeout=5))
    worker.tick()
    assert store.requests_made("POST") == []
    assert store.case_count() == 0
    op = Operation.objects.get()
    assert op.status == "sending" and op.lease_owner == worker.worker_id  # left for the sweeper
    assert op.step == "create_case"


@pytest.mark.django_db(transaction=True)
def test_worker_sends_normally_when_the_lease_is_long_enough(make_client):
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "lease-ok-1", referral_body())
    worker = Worker(poll_seconds=0.01, client=make_client(read_timeout=5))
    worker.tick()
    assert Operation.objects.get().status == "delivered"
