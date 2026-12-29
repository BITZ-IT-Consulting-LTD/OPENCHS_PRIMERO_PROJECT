"""Case progress from Primero (System Design Document, section 8.12) and its API surface."""

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from primero.connectors.errors import ConnectFailed
from primero.mapping.config import get_mapping
from primero.mock_primero import store
from primero.models import AuditEvent, CallbackOutbox, GatewayState, JobRun, Operation, Referral, StatusEvent
from primero.services.progress import poll_progress
from primero.services.queries import BUSINESS_STATUS_OF
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body
from .feed_helpers import FeedClient

pytestmark = pytest.mark.django_db(transaction=True)

BASE = "/api/primero/v1"
CONTROL = "/mock-primero/api/v2/_progress"
NO_CASE = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def on(settings):
    settings.PRIMERO = {**settings.PRIMERO, "PROGRESS_ENABLED": True}


@pytest.fixture
def api():
    client = FeedClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('openchs-a')}")
    return client


def submit(api, ref="R-000123", key="idem-key-0001"):
    body = referral_body(referral={"openchs_referral_id": ref})
    response = api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert response.status_code == 202
    return response.json()["operation_id"]


@pytest.fixture
def delivered(api, make_client):
    """One delivered referral, as (operation id, referral)."""
    op_id = submit(api)
    Worker(poll_seconds=0.1, client=make_client(read_timeout=1)).tick()
    op = Operation.objects.get(pk=op_id)
    assert op.status == "delivered"
    return op_id, op.referral


def progress(referral, referral_status=None, case_status=None):
    store.set_progress(str(referral.primero_case_uuid), referral_status, case_status)


def reload(referral):
    return Referral.objects.get(pk=referral.pk)


def transitions(referral):
    return store.get_case(str(referral.primero_case_uuid))["referrals"]


def notes_for(ref):
    return get_mapping().referral["notes_template"].format(referral_ref=ref)


# -- off by default ----------------------------------------------------------------------


def test_off_by_default_bodies_say_not_confirmed(api, delivered, settings):
    op_id, referral = delivered
    assert settings.PRIMERO["PROGRESS_ENABLED"] is False
    progress(referral, "accepted", "closed")
    for url in (f"{BASE}/operations/{op_id}", f"{BASE}/referrals/{referral.referral_ref}"):
        body = api.get(url).json()
        assert body["business_status"] == "not_confirmed" and body["progress"] is None
    assert api.get(f"{BASE}/operations").json()["data"][0]["progress"] is None


def test_scheduler_has_no_progress_job_by_default(monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    monkeypatch.setattr(sched, "run_alerts", lambda: "ok")
    monkeypatch.setattr(sched, "run_backfill", lambda: "ok")
    monkeypatch.setattr(sched, "run_audit_verify", lambda: "ok")
    assert "progress_poll" not in sched.run_due_jobs()


def test_scheduler_runs_the_progress_job_only_when_enabled_with_minutes(on, settings, monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    for name in ("run_alerts", "run_backfill", "run_audit_verify"):
        monkeypatch.setattr(sched, name, lambda: "ok")
    monkeypatch.setattr(sched, "run_progress", lambda: "checked 0")
    assert "progress_poll" in sched.run_due_jobs()
    assert JobRun.objects.get(job_name="progress_poll").last_result == "checked 0"
    JobRun.objects.all().delete()
    settings.PRIMERO = {**settings.PRIMERO, "PROGRESS_MINUTES": 0}
    assert "progress_poll" not in sched.run_due_jobs()


def test_scheduler_job_reports_counts(on, delivered, make_client, monkeypatch):
    from primero.management.commands import primero_scheduler as sched

    monkeypatch.setattr(sched.PrimeroClient, "from_settings", lambda: make_client(read_timeout=1))
    assert sched.run_progress() == "checked 1, changed 1, referral not found 0, case missing 0"


# -- the poller --------------------------------------------------------------------------


def test_reads_the_gateway_transition_and_the_case_status(on, api, delivered, make_client):
    op_id, referral = delivered
    progress(referral, "accepted")
    report = poll_progress(make_client(read_timeout=1))
    assert (report.checked, report.changed, report.stopped) == (1, 1, "")
    row = reload(referral)
    assert (row.progress_referral_status, row.progress_case_status) == ("accepted", "open")
    assert row.progress_changed_at and row.progress_checked_at

    body = api.get(f"{BASE}/operations/{op_id}").json()
    assert body["business_status"] == "accepted"
    assert body["progress"] == {
        "referral_status": "accepted",
        "case_status": "open",
        "changed_at": row.progress_changed_at.isoformat(),
        "checked_at": row.progress_checked_at.isoformat(),
    }
    ref_body = api.get(f"{BASE}/referrals/{referral.referral_ref}").json()
    assert ref_body["business_status"] == "accepted" and ref_body["progress"] == body["progress"]


def test_unknown_progress_is_null_while_enabled(on, api, delivered):
    op_id, _ = delivered
    body = api.get(f"{BASE}/operations/{op_id}").json()
    assert body["business_status"] == "not_confirmed"
    assert body["progress"] == {"referral_status": None, "case_status": None, "changed_at": None, "checked_at": None}


def test_another_referral_with_different_notes_on_the_case_is_ignored(on, delivered, make_client):
    _, referral = delivered
    other = {"id": "other", "status": "rejected", "notes": "Some other note", "created_at": "2999-01-01"}
    store.add_referral(str(referral.primero_case_uuid), other)
    progress(referral, "accepted")  # sets only the gateway's transition
    poll_progress(make_client(read_timeout=1))
    assert reload(referral).progress_referral_status == "accepted"


def test_another_gateway_reference_matches_by_template_and_the_latest_wins(on, delivered, make_client):
    _, referral = delivered
    first = transitions(referral)[0]
    first.update(notes=notes_for("LSR-" + "0" * 26), status="rejected", created_at="2000-01-01")
    extra = {"status": "done", "notes": notes_for("LSR-" + "1" * 26), "created_at": "2001-01-01"}
    store.add_referral(str(referral.primero_case_uuid), extra)
    poll_progress(make_client(read_timeout=1))
    assert reload(referral).progress_referral_status == "done"


def test_exact_notes_are_preferred_over_the_pattern(on, delivered, make_client):
    _, referral = delivered
    later = {"status": "revoked", "notes": notes_for("LSR-" + "1" * 26), "created_at": "2999-01-01"}
    store.add_referral(str(referral.primero_case_uuid), later)
    progress(referral)
    transitions(referral)[0]["status"] = "accepted"
    poll_progress(make_client(read_timeout=1))
    assert reload(referral).progress_referral_status == "accepted"


def test_missing_transition_and_unknown_status_leave_the_referral_status(on, delivered, make_client):
    _, referral = delivered
    transitions(referral).clear()
    Referral.objects.filter(pk=referral.pk).update(progress_case_status="open")
    report = poll_progress(make_client(read_timeout=1))
    assert (report.referral_not_found, report.changed) == (1, 0)
    assert reload(referral).progress_referral_status == "" and reload(referral).progress_checked_at

    own = {"status": "strange", "notes": notes_for(referral.referral_ref), "created_at": "2999-01-01"}
    store.add_referral(str(referral.primero_case_uuid), own)
    assert poll_progress(make_client(read_timeout=1)).referral_not_found == 0
    assert reload(referral).progress_referral_status == ""


def test_case_status_is_read_and_unknown_values_are_ignored(on, delivered, make_client):
    _, referral = delivered
    progress(referral, "done", "closed")
    assert poll_progress(make_client(read_timeout=1)).changed == 1
    assert reload(referral).progress_case_status == "closed"

    Referral.objects.filter(pk=referral.pk).update(progress_case_status="open")
    store.get_case(str(referral.primero_case_uuid))["status"] = "weird"
    poll_progress(make_client(read_timeout=1))
    assert reload(referral).progress_case_status == "open"


def test_case_missing_is_counted(on, delivered, make_client):
    client = make_client(read_timeout=1)
    client.get_case = lambda *a, **k: None
    report = poll_progress(client)
    assert (report.case_missing, report.changed) == (1, 1)  # the referral status was still read


def test_one_audit_event_per_change_with_statuses_only(on, delivered, make_client):
    _, referral = delivered
    client = make_client(read_timeout=1)
    progress(referral, "accepted")
    poll_progress(client)
    poll_progress(client)  # nothing changed
    audit = AuditEvent.objects.filter(event_type="progress_changed")
    assert audit.count() == 1
    assert audit[0].actor_type == "system"
    assert audit[0].data == {"referral_status": "accepted", "case_status": "open"}
    progress(referral, "done")
    poll_progress(client)
    assert AuditEvent.objects.filter(event_type="progress_changed").count() == 2


def test_a_change_adds_one_progress_event_to_the_feed(on, api, delivered, make_client):
    op_id, referral = delivered
    before = api.get(f"{BASE}/operations").json()
    assert {e["change"] for e in before["data"]} == {"status"}
    client = make_client(read_timeout=1)
    progress(referral, "accepted")
    poll_progress(client)
    poll_progress(client)
    assert StatusEvent.objects.filter(kind="progress").count() == 1
    page = api.get(f"{BASE}/operations?changed_since={before['next_cursor']}").json()
    assert [e["change"] for e in page["data"]] == ["progress"]
    item = page["data"][0]
    assert item["operation_id"] == op_id and item["status"] == "delivered"
    assert item["display_status"] == "Delivered" and item["business_status"] == "accepted"
    assert item["progress"]["referral_status"] == "accepted"
    assert "notes" not in item and "Referred by" not in str(page)


def test_a_progress_event_shows_the_operation_as_it_is_now(on, api, delivered, make_client):
    op_id, referral = delivered
    progress(referral, "accepted")
    poll_progress(make_client(read_timeout=1))
    Operation.objects.filter(pk=op_id).update(status="cancelled")
    data = api.get(f"{BASE}/operations").json()["data"]
    event = next(e for e in data if e["change"] == "progress")
    assert event["status"] == "cancelled" and event["display_status"] == "Cancelled"


def test_callback_row_only_when_enabled_and_changed(on, delivered, make_client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_ALLOWED_NETWORKS": ["127.0.0.0/8"], "CALLBACK_ALLOW_HTTP": True}
    _, referral = delivered
    client = make_client(read_timeout=1)
    progress(referral, "accepted")
    poll_progress(client)
    assert CallbackOutbox.objects.count() == 0

    call_command("primero_callback_config", "enable", "openchs-a", "http://127.0.0.1:9/hook")
    CallbackOutbox.objects.all().delete()
    progress(referral, "done")
    poll_progress(client)
    assert CallbackOutbox.objects.count() == 1
    poll_progress(client)  # unchanged: no new row
    assert CallbackOutbox.objects.count() == 1
    assert CallbackOutbox.objects.get().event.kind == "progress"


# -- selection and safety ----------------------------------------------------------------


def test_nothing_is_read_while_the_circuit_is_open(on, delivered, make_client):
    GatewayState.objects.update_or_create(key="circuit", defaults={"value": {"state": "open"}})
    report = poll_progress(make_client(read_timeout=1))
    assert (report.checked, report.stopped) == (0, "circuit_open")


def test_a_case_gone_from_primero_does_not_block_the_others(on, api, make_client):
    submit(api, "R-000001", "idem-key-0001")
    submit(api, "R-000002", "idem-key-0002")
    Worker(poll_seconds=0.1, client=make_client(read_timeout=1)).tick()
    gone, kept = Referral.objects.order_by("created_at")
    store._cases.pop(str(gone.primero_case_uuid))  # deleted or merged in Primero: 404 on its referrals
    progress(kept, "accepted")
    report = poll_progress(make_client(read_timeout=1))
    assert (report.stopped, report.checked, report.case_missing, report.changed) == ("", 2, 1, 1)
    assert reload(gone).progress_checked_at is not None  # moved to the back of the queue
    assert reload(kept).progress_referral_status == "accepted"


def test_stops_at_the_first_primero_error(on, delivered):
    class Down:
        calls = 0

        def list_referrals(self, *a, **k):
            Down.calls += 1
            raise ConnectFailed("down")

    report = poll_progress(Down())
    assert (report.stopped, Down.calls, report.changed) == ("primero_error", 1, 0)
    assert reload(delivered[1]).progress_checked_at is None


@pytest.mark.parametrize(
    ("referral_status", "case_status", "polled"),
    [("rejected", "open", 0), ("revoked", "open", 0), ("accepted", "closed", 0), ("done", "open", 1)],
)
def test_final_referrals_are_not_polled(on, delivered, make_client, referral_status, case_status, polled):
    _, referral = delivered
    Referral.objects.filter(pk=referral.pk).update(
        progress_referral_status=referral_status, progress_case_status=case_status
    )
    assert poll_progress(make_client(read_timeout=1)).checked == polled


def test_stop_days_are_respected(on, delivered, make_client, settings):
    op_id, _ = delivered
    Operation.objects.filter(pk=op_id).update(completed_at=timezone.now() - timedelta(days=366))
    assert poll_progress(make_client(read_timeout=1)).checked == 0
    settings.PRIMERO = {**settings.PRIMERO, "PROGRESS_STOP_DAYS": 400}
    assert poll_progress(make_client(read_timeout=1)).checked == 1


def test_undelivered_operations_are_not_polled(on, api, make_client):
    submit(api)
    assert poll_progress(make_client(read_timeout=1)).checked == 0


def test_least_recently_checked_first_within_the_batch(on, api, make_client):
    submit(api, "R-000001", "idem-key-0001")
    submit(api, "R-000002", "idem-key-0002")
    Worker(poll_seconds=0.1, client=make_client(read_timeout=1)).tick()
    first, second = Referral.objects.order_by("created_at")
    Referral.objects.filter(pk=first.pk).update(progress_checked_at=timezone.now())
    assert poll_progress(make_client(read_timeout=1), batch=1).checked == 1
    assert reload(second).progress_checked_at is not None


def test_dry_run_reads_nothing(on, delivered, make_client):
    _, referral = delivered
    progress(referral, "accepted")
    report = poll_progress(make_client(read_timeout=1), dry_run=True)
    assert (report.checked, report.changed) == (1, 0)
    assert reload(referral).progress_checked_at is None


def test_command_reports_counts(on, delivered, make_client, monkeypatch, capsys):
    monkeypatch.setattr(
        "primero.management.commands.primero_progress.PrimeroClient.from_settings", lambda: make_client()
    )
    _, referral = delivered
    progress(referral, "accepted")
    call_command("primero_progress")
    assert "checked 1, changed 1" in capsys.readouterr().out
    call_command("primero_progress", "--dry-run", "--batch", "5")
    assert "would check 1, changed 0" in capsys.readouterr().out


# -- mock control and mapping ------------------------------------------------------------


def test_mock_control_sets_statuses_and_the_case_status_is_readable(delivered, make_client):
    _, referral = delivered
    client = make_client(read_timeout=1)
    assert client.get_case(referral.primero_case_uuid, ["status"])["status"] == "open"
    body = {"case_id": str(referral.primero_case_uuid), "referral_status": "rejected", "case_status": "closed"}
    assert Client().put(CONTROL, body, content_type="application/json").status_code == 204
    assert client.get_case(referral.primero_case_uuid, ["status"])["status"] == "closed"
    assert [t["status"] for t in client.list_referrals(referral.primero_case_uuid)] == ["rejected"]
    assert Client().put(CONTROL, {"case_id": NO_CASE}, content_type="application/json").status_code == 404


@pytest.mark.parametrize(
    ("status", "business"),
    [
        ("in_progress", "awaiting_acceptance"),
        ("accepted", "accepted"),
        ("rejected", "rejected"),
        ("done", "completed"),
        ("revoked", "revoked"),
    ],
)
def test_business_status_mapping(on, api, delivered, status, business):
    op_id, referral = delivered
    Referral.objects.filter(pk=referral.pk).update(progress_referral_status=status)
    assert api.get(f"{BASE}/operations/{op_id}").json()["business_status"] == business
    assert BUSINESS_STATUS_OF[status] == business


def test_delivered_is_never_shown_as_accepted(on, api, delivered):
    op_id, _ = delivered
    body = api.get(f"{BASE}/operations/{op_id}").json()
    assert body["status"] == "delivered" and body["business_status"] == "not_confirmed"


def test_intake_body_carries_business_status_and_progress(on, api):
    body = referral_body(referral={"openchs_referral_id": "R-000555"})
    intake = api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY="idem-key-0555").json()
    assert intake["business_status"] == "not_confirmed" and intake["progress"]["referral_status"] is None
