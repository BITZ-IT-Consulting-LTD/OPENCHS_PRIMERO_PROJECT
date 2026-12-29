"""The worker loop itself: shutdown, exception survival and back-off, heartbeat, idle and fault paths."""

import logging
import signal
from unittest.mock import MagicMock

import pytest

from primero.mapping.config import MappingConfigError
from primero.models import ClientCredential, Operation, WorkerHeartbeat
from primero.services.submission import submit_create_referral
from primero.worker import loop
from primero.worker.executors import OperationExecutor
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def queued():
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "idem-key-0001", referral_body())
    return Operation.objects.get()


@pytest.fixture
def worker():
    return Worker(poll_seconds=0.5, client=MagicMock())


@pytest.fixture
def sleeps(monkeypatch):
    """Record the loop's sleeps instead of waiting."""
    calls = []
    monkeypatch.setattr(loop.time, "sleep", calls.append)
    return calls


@pytest.fixture(autouse=True)
def restore_signal_handlers():
    old = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in old.items():
        signal.signal(sig, handler)


def test_stop_sets_the_flag_and_logs(worker, caplog):
    caplog.set_level(logging.INFO, logger="primero.worker")
    worker.stop()
    assert worker._stop is True
    assert "stopping" in caplog.text


def test_run_installs_signal_handlers_and_exits_when_stopped(worker, sleeps, monkeypatch):
    ticks = []

    def tick():
        ticks.append(1)
        if len(ticks) == 3:
            signal.raise_signal(signal.SIGTERM)  # a real SIGTERM goes through the installed handler
        return 0

    monkeypatch.setattr(worker, "tick", tick)
    worker.run()
    assert len(ticks) == 3 and worker._stop is True
    assert sleeps == [0.5, 0.5, 0.5]  # idle: one poll interval per tick
    assert signal.getsignal(signal.SIGTERM) == worker.stop and signal.getsignal(signal.SIGINT) == worker.stop


def test_run_once_does_one_tick_and_removes_the_heartbeat(worker, sleeps, monkeypatch):
    beats = []
    real = worker.heartbeat
    monkeypatch.setattr(worker, "heartbeat", lambda: (real(), beats.append(WorkerHeartbeat.objects.count())))
    worker.run(once=True)
    assert beats == [1]  # present while running
    assert not WorkerHeartbeat.objects.filter(worker_id=worker.worker_id).exists()  # gone after exit
    assert sleeps == []


def test_tick_failure_is_survived_with_backoff(worker, sleeps, monkeypatch, caplog):
    outcomes = [RuntimeError("database down"), 0]

    def tick():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        worker.stop()
        return outcome

    monkeypatch.setattr(worker, "tick", tick)
    worker.run()
    assert outcomes == []  # the loop went on after the failure
    assert sleeps == [2.5, 0.5, 0.5]  # back-off (poll x 5), then the poll interval after each tick
    assert "worker tick failed" in caplog.text


def test_backoff_is_capped_at_30_seconds(sleeps, monkeypatch):
    slow = Worker(poll_seconds=20, client=MagicMock())

    def tick():
        slow.stop()
        raise RuntimeError("boom")

    monkeypatch.setattr(slow, "tick", tick)
    slow.run()
    assert sleeps[0] == 30


def test_heartbeat_creates_then_refreshes_one_row(worker):
    worker.heartbeat()
    first = WorkerHeartbeat.objects.get(worker_id=worker.worker_id)
    worker.heartbeat()
    second = WorkerHeartbeat.objects.get(worker_id=worker.worker_id)
    assert WorkerHeartbeat.objects.count() == 1
    assert second.last_seen_at >= first.last_seen_at and second.started_at == first.started_at
    assert second.pid and second.hostname


def test_idle_tick_processes_nothing_but_beats(worker):
    assert worker.tick() == 0
    assert WorkerHeartbeat.objects.filter(worker_id=worker.worker_id).exists()


def test_invalid_mapping_claims_nothing(worker, queued, monkeypatch, caplog):
    def broken():
        raise MappingConfigError("synthetic")

    monkeypatch.setattr(loop, "get_mapping", broken)
    assert worker.tick() == 0
    queued.refresh_from_db()
    assert queued.status == "queued" and queued.attempt_count == 0
    assert "mapping file invalid" in caplog.text
    assert WorkerHeartbeat.objects.filter(worker_id=worker.worker_id).exists()  # still alive for the health check


def test_no_active_legacy_mapping_idles_quietly(worker, queued, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="primero.worker")

    def nothing_active():
        raise MappingConfigError(["no mapping is active: validate and activate one with primero_mapping activate"])

    monkeypatch.setattr(loop, "get_mapping", nothing_active)
    assert worker.tick() == 0
    assert worker.tick() == 0
    queued.refresh_from_db()
    assert queued.status == "queued" and queued.attempt_count == 0
    assert "mapping file invalid" not in caplog.text
    assert caplog.text.count("legacy destination stays idle") == 1


def test_unreadable_mapping_file_claims_nothing(worker, queued, monkeypatch):
    def missing():
        raise FileNotFoundError("mapping")

    monkeypatch.setattr(loop, "get_mapping", missing)
    assert worker.tick() == 0
    queued.refresh_from_db()
    assert queued.status == "queued"


def test_operation_without_an_executor_is_left_for_the_sweeper(worker, queued, caplog):
    Operation.objects.filter(id=queued.id).update(type="not_a_type")
    assert worker.tick() == 1
    queued.refresh_from_db()
    assert queued.status == "sending" and queued.lease_owner == worker.worker_id  # parked, never sent
    assert "no executor" in caplog.text


def test_unexpected_executor_error_does_not_kill_the_tick(worker, queued, monkeypatch, caplog):
    def explode(self, op):
        raise RuntimeError("synthetic bug")

    monkeypatch.setattr(OperationExecutor, "run", explode)
    assert worker.tick() == 1  # counted as processed, the loop carries on
    assert "unexpected error" in caplog.text
    assert worker.tick() == 0  # the op is leased, nothing else due
