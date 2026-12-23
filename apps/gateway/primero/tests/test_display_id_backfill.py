"""Display-ID backfill (System Design Document, 10.6) and the scheduler that runs it."""

import pytest
from django.core.management import call_command

from primero.mock_primero import store
from primero.models import ClientCredential, GatewayState, JobRun, Operation, Referral
from primero.services.display_ids import backfill_display_ids, missing_display_ids
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def delivered(make_client):
    """Two delivered referrals; the second keeps its display ID, the first loses it (as after a failed read)."""
    create_client_key()
    credential = ClientCredential.objects.get()
    for n in (1, 2):
        submit_create_referral(
            credential, f"idem-key-000{n}", referral_body(referral={"openchs_referral_id": f"R-00000{n}"})
        )
    Worker(poll_seconds=0.1, client=make_client(read_timeout=1)).tick()
    assert Operation.objects.filter(status="delivered").count() == 2
    first = Referral.objects.order_by("created_at").first()
    expected = first.primero_case_display_id
    Referral.objects.filter(pk=first.pk).update(primero_case_display_id=None)
    return first.pk, expected


def test_fills_only_the_missing_display_id(delivered, make_client):
    pk, expected = delivered
    assert list(missing_display_ids().values_list("pk", flat=True)) == [pk]
    report = backfill_display_ids(make_client(read_timeout=1))
    assert (report.checked, report.filled, report.stopped) == (1, 1, "")
    assert Referral.objects.get(pk=pk).primero_case_display_id == expected
    assert not missing_display_ids().exists()


def test_dry_run_reads_nothing(delivered, make_client):
    report = backfill_display_ids(make_client(read_timeout=1), dry_run=True)
    assert (report.checked, report.filled) == (1, 0)
    assert missing_display_ids().exists()


def test_does_not_overwrite_a_value_set_meanwhile(delivered, make_client):
    pk, _ = delivered
    client = make_client(read_timeout=1)
    real_get = client.get_case

    def get_case(case_uuid, fields=None):
        Referral.objects.filter(pk=pk).update(primero_case_display_id="OPERATOR-SET")
        return real_get(case_uuid, fields)

    client.get_case = get_case
    assert backfill_display_ids(client).filled == 0
    assert Referral.objects.get(pk=pk).primero_case_display_id == "OPERATOR-SET"


def test_case_missing_in_primero_is_counted_not_filled(delivered, make_client):
    store.reset()
    report = backfill_display_ids(make_client(read_timeout=1))
    assert (report.case_missing, report.filled) == (1, 0)


def test_nothing_is_read_while_the_circuit_is_open(delivered, make_client):
    GatewayState.objects.update_or_create(key="circuit", defaults={"value": {"state": "open"}})
    report = backfill_display_ids(make_client(read_timeout=1))
    assert (report.checked, report.stopped) == (0, "circuit_open")


def test_stops_at_the_first_primero_error(delivered):
    from primero.connectors.errors import ConnectFailed

    class Down:
        calls = 0

        def get_case(self, *a, **k):
            Down.calls += 1
            raise ConnectFailed("down")

    report = backfill_display_ids(Down())
    assert (report.stopped, Down.calls, report.filled) == ("primero_error", 1, 0)


def test_command_reports_counts(delivered, make_client, monkeypatch, capsys):
    monkeypatch.setattr(
        "primero.management.commands.primero_backfill_display_ids.PrimeroClient.from_settings", lambda: make_client()
    )
    call_command("primero_backfill_display_ids")
    assert "filled 1" in capsys.readouterr().out


def test_scheduler_runs_each_job_once_per_interval(delivered, settings, monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    calls = []
    monkeypatch.setattr(sched, "run_alerts", lambda: calls.append("alerts") or "ok")
    monkeypatch.setattr(sched, "run_backfill", lambda: calls.append("backfill") or "ok")
    monkeypatch.setattr(sched, "run_audit_verify", lambda: calls.append("audit") or "ok")
    assert set(sched.run_due_jobs()) == {"scheduler_alerts", "display_id_backfill", "audit_chain_verify"}
    assert sched.run_due_jobs() == {}  # claimed: not due again within the interval
    assert calls == ["alerts", "backfill", "audit"]
    assert JobRun.objects.get(job_name="display_id_backfill").last_result == "ok"


def test_scheduler_survives_a_failing_job(settings, monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    def boom():
        raise RuntimeError("synthetic")

    monkeypatch.setattr(sched, "run_alerts", boom)
    monkeypatch.setattr(sched, "run_backfill", lambda: "ok")
    monkeypatch.setattr(sched, "run_audit_verify", lambda: "ok")
    results = sched.run_due_jobs()
    assert results["scheduler_alerts"] == "failed: RuntimeError" and results["display_id_backfill"] == "ok"


def test_backfill_can_be_switched_off(settings, monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    settings.PRIMERO = {**settings.PRIMERO, "DISPLAY_ID_BACKFILL_MINUTES": 0}
    monkeypatch.setattr(sched, "run_alerts", lambda: "ok")
    monkeypatch.setattr(sched, "run_audit_verify", lambda: "ok")
    assert set(sched.run_due_jobs()) == {"scheduler_alerts", "audit_chain_verify"}


def _kill_connection():
    from django.db import connection

    connection.ensure_connection()
    connection.connection.close()  # what a database restart does to a persistent connection


def test_scheduler_recovers_after_the_database_connection_dies(monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    monkeypatch.setattr(sched, "run_backfill", lambda: "ok")
    assert "scheduler_alerts" in sched.tick()
    JobRun.objects.update(last_started_at=None)  # make the jobs due again
    _kill_connection()
    results = [sched.tick() for _ in range(3)]  # at most one pass is lost; then it reconnects
    JobRun.objects.update(last_started_at=None)
    assert "scheduler_alerts" in sched.tick()
    assert any("scheduler_alerts" in r for r in results) or results[0] == {}


def test_alert_loop_recovers_after_the_database_connection_dies(settings, monkeypatch):
    from primero.management.commands import primero_alerts as cmd

    settings.PRIMERO = {**settings.PRIMERO, "ALERT_EVAL_SECONDS": 10}
    outcomes, sleeps = [], []
    real = cmd.evaluate_backend

    def evaluate():
        try:
            result = real()
        except Exception:
            outcomes.append(False)
            raise
        outcomes.append(True)
        return result

    class Stop(Exception):
        pass

    def sleep(_):
        sleeps.append(1)
        if len(sleeps) == 1:
            _kill_connection()
        if len(sleeps) >= 30:
            raise Stop

    monkeypatch.setattr(cmd, "evaluate_backend", evaluate)
    monkeypatch.setattr(cmd.time, "sleep", sleep)
    with pytest.raises(Stop):
        call_command("primero_alerts", "--loop")
    assert outcomes == [True, False, True]
