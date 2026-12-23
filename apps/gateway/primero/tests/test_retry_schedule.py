"""The retry schedule (design 10.4): exact waits by default, full jitter only on opt-in."""

import dataclasses
from pathlib import Path

import pytest
import yaml
from django.db.models.functions import Now
from django.utils import timezone

from primero.mapping.config import get_mapping
from primero.mock_primero import store
from primero.models import ClientCredential, Operation
from primero.services.submission import submit_create_referral
from primero.worker import backoff, executors
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

LESOTHO_MAPPING = Path(executors.__file__).resolve().parents[1] / "config" / "lesotho.mapping.yaml"


@pytest.fixture
def op_and_worker(make_client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 100}  # a 429 storm must not open the circuit
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "idem-key-retry", referral_body())
    return Operation.objects.get(idempotency_key="idem-key-retry"), Worker(poll_seconds=0.1, client=make_client())


@pytest.fixture
def waits(monkeypatch):
    """Record the seconds every scheduled wait asks for, while still scheduling it for real."""
    seen: list[float] = []
    real_after = executors.after

    def spy(seconds):
        seen.append(seconds)
        return real_after(seconds)

    monkeypatch.setattr(executors, "after", spy)
    return seen


def run_until_done(op, worker, rounds):
    for _ in range(rounds):
        Operation.objects.update(next_attempt_at=Now())
        worker.tick()
    op.refresh_from_db()
    return op


def test_the_contract_schedule_is_configured_for_lesotho():
    data = yaml.safe_load(LESOTHO_MAPPING.read_text(encoding="utf-8"))
    assert data["retry"]["intervals_minutes"] == [1, 5, 30, 120]
    assert "jitter" not in data["retry"]  # exact waits unless someone opts in


def test_each_retry_waits_exactly_its_interval(op_and_worker, waits):
    op, worker = op_and_worker
    store.set_scenario("rate_limited:0")
    op = run_until_done(op, worker, 4)
    expected = [m * 60 for m in get_mapping().retry_intervals_minutes]
    assert waits == expected  # retries 1..4: failure time + interval, nothing random
    assert op.status == "retry_wait" and op.retries_used == 4


def test_the_fifth_failure_ends_in_failed_with_no_further_wait(op_and_worker, waits):
    op, worker = op_and_worker
    store.set_scenario("rate_limited:0")
    op = run_until_done(op, worker, 5)
    assert op.status == "failed" and op.retries_used == 4
    assert len(waits) == 4  # the 5th failure schedules nothing


def test_next_attempt_at_is_the_failure_time_plus_the_interval(op_and_worker):
    op, worker = op_and_worker
    store.set_scenario("rate_limited:0")
    interval = get_mapping().retry_intervals_minutes[0] * 60
    worker.tick()
    op.refresh_from_db()
    wait = (op.next_attempt_at - timezone.now()).total_seconds()
    assert interval - 5 < wait <= interval  # the only slack is the time the tick itself took


def test_a_circuit_open_failure_does_not_spend_the_budget(op_and_worker, settings):
    op, worker = op_and_worker
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 1}
    store.set_scenario("down_for:3600")
    op = run_until_done(op, worker, 3)
    assert op.retries_used == 0  # an outage is not this operation's failure


def executor_with(jitter: bool) -> executors.OperationExecutor:
    cfg = dataclasses.replace(get_mapping(), retry_intervals_minutes=(1, 5, 30, 120), retry_jitter=jitter)
    return _bare(cfg)


def _bare(cfg):
    executor = executors.OperationExecutor.__new__(executors.OperationExecutor)
    executor.cfg = cfg
    return executor


def test_default_delay_is_exact_for_every_index():
    executor = executor_with(jitter=False)
    assert [executor._retry_delay(i) for i in range(4)] == [60, 300, 1800, 7200]


def test_jitter_is_opt_in_and_stays_within_bounds():
    executor = executor_with(jitter=True)
    for index, interval in enumerate([60, 300, 1800, 7200]):
        delays = {executor._retry_delay(index) for _ in range(40)}
        assert len(delays) > 1
        assert all(backoff.MIN_DELAY_SECONDS <= d <= interval for d in delays)
