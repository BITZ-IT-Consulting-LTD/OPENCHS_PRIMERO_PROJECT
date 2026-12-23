"""Outage recovery, steps 1 to 4 (System Design Document, section 10.6)."""

import threading
from datetime import timedelta

import pytest
from django.db import connections
from django.utils import timezone

from primero.mock_primero import store
from primero.models import Alert, AuditEvent, ClientCredential, GatewayState, Operation, Outage, Referral
from primero.services.submission import submit_create_referral
from primero.worker import circuit, drain, recovery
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


@pytest.fixture
def submit(client_cred):
    def do(n):
        body = referral_body(referral={"openchs_referral_id": f"R-OR-{n}"})
        submit_create_referral(client_cred, f"outage-key-{n:04d}", body)
        return Operation.objects.get(idempotency_key=f"outage-key-{n:04d}")

    return do


def open_outage(failures=5, streak_minutes=30, opened_minutes=20):
    now = timezone.now()
    Outage.objects.create(opened_at=now - timedelta(minutes=opened_minutes), failures_seen=failures)
    GatewayState.objects.update_or_create(
        key=circuit.KEY,
        defaults={
            "value": {
                "state": circuit.OPEN,
                "failures": failures,
                "streak_started_at": (now - timedelta(minutes=streak_minutes)).isoformat(),
            }
        },
    )


def mark(op, status, error_class="transient", failed_minutes_ago=25, **extra):
    Operation.objects.filter(pk=op.pk).update(
        status=status,
        last_error_class=error_class,
        failed_at=timezone.now() - timedelta(minutes=failed_minutes_ago),
        **extra,
    )


def reload(op):
    op.refresh_from_db()
    return op


def events(event_type):
    return AuditEvent.objects.filter(event_type=event_type)


def run_in_threads(target, n=4):
    barrier = threading.Barrier(n)
    results, errors = [], []

    def go(name):
        try:
            barrier.wait(30)
            results.append(target(name))
        except Exception as exc:  # surfaced by the assertion below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=go, args=(f"w{i}",)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    return results


def test_closing_closes_the_outage_and_audits_it():
    open_outage(failures=7)
    circuit.record_success("w1")
    outage = Outage.objects.get()
    assert outage.closed_at is not None and outage.failures_seen == 7
    event = events("outage_recovered").get()
    assert event.data["duration_seconds"] >= 20 * 60 and event.data["failures_seen"] == 7


def test_retry_wait_operations_get_their_full_budget(submit):
    waiting, queued = submit(1), submit(2)
    Operation.objects.filter(pk=waiting.pk).update(status="retry_wait", retries_used=3)
    Operation.objects.filter(pk=queued.pk).update(retries_used=2)
    open_outage()
    circuit.record_success("w1")
    assert reload(waiting).retries_used == 0 and waiting.status == "retry_wait"
    assert reload(queued).retries_used == 2  # only retry_wait is reset
    assert events("outage_recovered").get().data["retries_reset"] == 1


def test_transient_failures_of_the_streak_are_requeued_and_audited(submit):
    inside, before = submit(1), submit(2)
    mark(inside, "failed", failed_minutes_ago=25, retries_used=4)
    mark(before, "failed", failed_minutes_ago=300)  # long before the streak began
    open_outage(streak_minutes=30)
    circuit.record_success("w1")
    inside = reload(inside)
    assert inside.status == "queued" and inside.retries_used == 0 and inside.failed_at is None
    assert reload(before).status == "failed"
    assert events("requeued_after_outage").filter(operation_id=inside.id).count() == 1
    assert events("requeued_after_outage").count() == 1
    assert Outage.objects.get().operations_requeued == 1


def test_operations_that_must_not_move_stay(submit):
    withdrawn, cancelled, needs_action, permanent, auth = (submit(i) for i in range(1, 6))
    mark(withdrawn, "failed")
    Referral.objects.filter(pk=withdrawn.referral_id).update(consent_status="withdrawn")
    mark(cancelled, "cancelled")
    mark(needs_action, "needs_action")
    mark(permanent, "failed", error_class="permanent")
    mark(auth, "failed", error_class="auth")
    open_outage()
    circuit.record_success("w1")
    expected = {"failed": [withdrawn, permanent, auth], "cancelled": [cancelled], "needs_action": [needs_action]}
    for status, ops in expected.items():
        assert all(reload(o).status == status for o in ops)
    assert not events("requeued_after_outage").exists()


def test_backlog_alert_opens_with_the_drain_and_closes_when_it_finishes(submit):
    op = submit(1)
    open_outage()
    circuit.record_success("w1")
    assert Alert.objects.filter(kind="backlog_draining", resolved_at__isnull=True).count() == 1
    assert drain.active()
    Operation.objects.filter(pk=op.pk).update(status="delivered")
    drain.finish_if_idle()
    assert not Alert.objects.filter(kind="backlog_draining", resolved_at__isnull=True).exists()


def test_no_backlog_no_alert():
    open_outage()
    circuit.record_success("w1")
    assert not Alert.objects.filter(kind="backlog_draining").exists()


def test_recovery_runs_once_when_four_workers_close_at_the_same_moment(submit):
    op = submit(1)
    mark(op, "failed", failed_minutes_ago=25)
    open_outage()
    results = run_in_threads(
        lambda name: recovery.run(
            name, closed_at=timezone.now(), failures=5, streak_started_at=timezone.now() - timedelta(minutes=30)
        )
    )
    assert len(results) == 4 and len([r for r in results if r is not None]) == 1
    assert events("outage_recovered").count() == 1
    assert events("requeued_after_outage").count() == 1
    assert Alert.objects.filter(kind="backlog_draining").count() == 1


def test_record_success_from_four_threads_recovers_once(submit):
    op = submit(1)
    mark(op, "failed", failed_minutes_ago=25)
    open_outage()
    run_in_threads(circuit.record_success)
    assert events("outage_recovered").count() == 1 and events("requeued_after_outage").count() == 1
    assert events("circuit_closed").count() == 1


def test_first_failure_of_the_streak_is_remembered():
    circuit.record_transient_failure("w1")
    first = GatewayState.objects.get(key=circuit.KEY).value["streak_started_at"]
    circuit.record_transient_failure("w1")
    assert GatewayState.objects.get(key=circuit.KEY).value["streak_started_at"] == first


def test_requeued_operation_after_an_uncertain_failure_reconciles_instead_of_resending(submit, make_client):
    op = submit(1)
    worker = Worker(poll_seconds=0.1, client=make_client(read_timeout=1))
    store.set_scenario("refer_lost_response:1500")  # the referral is committed, the response is lost
    worker.tick()
    reload(op)
    assert op.status == "unresolved" and op.last_error_class == "uncertain"
    case_id = str(op.referral.primero_case_uuid)
    assert store.referral_count(case_id) == 1
    posts_before = len(store.requests_made("POST", f"/cases/{case_id}/referrals"))

    # The budget later ran out on a transient failure during the outage.
    mark(op, "failed", failed_minutes_ago=5)
    open_outage(streak_minutes=30, opened_minutes=20)
    circuit.record_success("w1")
    reload(op)
    assert op.status == "queued" and op.last_error_class == "uncertain"

    store.set_scenario("ok_204")
    Operation.objects.filter(pk=op.pk).update(next_attempt_at=timezone.now())
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1
    assert len(store.requests_made("POST", f"/cases/{case_id}/referrals")) == posts_before  # reconciled, not resent
    assert store.case_count() == 1
