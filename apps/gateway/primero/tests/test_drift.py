"""Drift check and discovery against the mock Primero configuration (System Design Document, 8.4.5)."""

import dataclasses
import io

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from primero.health import health_status
from primero.mapping import drift
from primero.mapping.config import Rule, get_mapping
from primero.mock_primero import config_data, store
from primero.models import Alert, AuditEvent, ClientCredential, Operation, WorkerHeartbeat
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker

from .conftest import MOCK_PATH
from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def cfg():
    return get_mapping()


def schema(locations=config_data.LOCATIONS, lookups=None):
    return drift.PrimeroSchema(config_data.FORMS, lookups or config_data.lookups(), locations, config_data.MODULE)


def codes(findings):
    return {(f.code, f.subject) for f in findings}


@pytest.fixture
def live_primero(settings, live_server):
    """Point PrimeroClient.from_settings() at the mock served by the live test server."""
    settings.PRIMERO = {
        **settings.PRIMERO,
        "BASE_URL": live_server.url + MOCK_PATH,
        "USERNAME": "gateway-test",
        "PASSWORD": "synthetic",
    }
    return settings


# -- comparison --------------------------------------------------------------------


def test_mock_mapping_matches_mock_primero(cfg):
    report = drift.check(cfg, schema(), config_data.RECIPIENTS)
    assert report.ok, report.errors
    assert report.warnings == []
    assert report.counts == {"fields_checked": 16, "lookup_rows_checked": 6, "services_checked": 5}


def test_changed_label_on_approved_row_blocks(cfg):
    report = drift.check(cfg, schema(lookups=config_data.lookups(label_changed=True)), config_data.RECIPIENTS)
    assert codes(report.errors) == {("label_changed", "lookups/protection_concern/362263")}
    assert "Domestic violence" in report.errors[0].detail


def test_unknown_target_field_blocks(cfg):
    extra = Rule(target="village_name", source="case.village", transform="trim")
    changed = dataclasses.replace(cfg, case_rules=cfg.case_rules + (extra,))
    assert ("field_missing", "target village_name") in codes(
        drift.check(changed, schema(), config_data.RECIPIENTS).errors
    )


def test_unapproved_rows_only_warn(cfg):
    lookups = {
        **cfg.lookups,
        "protection_concern": {
            **cfg.lookups["protection_concern"],
            "362420": {"primero_id": "no_such_concern", "expected_label": "X", "approved": False},
        },
    }
    report = drift.check(dataclasses.replace(cfg, lookups=lookups), schema(), config_data.RECIPIENTS)
    assert report.ok
    assert ("option_missing", "lookups/protection_concern/362420") in codes(report.warnings)


def test_active_service_recipient_must_exist(cfg):
    services = {
        **cfg.services,
        "health_medical_service": {**cfg.services["health_medical_service"], "transitioned_to": "left.the.agency"},
    }
    report = drift.check(dataclasses.replace(cfg, services=services), schema(), config_data.RECIPIENTS)
    assert codes(report.errors) == {("recipient_missing", "services/health_medical_service")}


def test_unreadable_lists_and_unmapped_required_fields_warn(cfg):
    rules = tuple(r for r in cfg.case_rules if r.target != "age")
    changed = dataclasses.replace(
        cfg, case_rules=rules, profiles={"standard": {"required": []}, "emergency": {"required": []}}
    )
    report = drift.check(changed, schema(locations=None), recipients=None)
    assert report.ok
    assert {
        ("primero_required_unmapped", "field age"),
        ("options_unverifiable", "target location_current"),
        ("recipients_unverified", "services"),
    } <= codes(report.warnings)


# -- recorded result, blocking and recovery ----------------------------------------


def test_drift_blocks_sending_until_a_check_passes(make_client, cfg):
    client = make_client()
    store.set_scenario("lookup_label_changed")
    assert not drift.run_check(client, cfg, actor="test").ok
    assert drift.blocking_findings()
    assert not drift.sending_blocked()  # an option finding holds only the operations that use it (8.4.5)
    assert health_status()[1]["drift"] == "blocked"
    assert Alert.objects.get(dedup_key="config_drift").resolved_at is None
    assert AuditEvent.objects.filter(event_type="config_drift").count() == 1

    store.set_scenario("ok_204")
    assert drift.run_check(client, cfg, actor="test").ok
    assert not drift.blocking_findings()
    assert Alert.objects.get(dedup_key="config_drift").resolved_at is not None
    assert AuditEvent.objects.filter(event_type="config_loaded", data__reason_code="drift_cleared").exists()


def test_worker_holds_an_operation_that_uses_the_drifted_option(make_client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 60}
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "drift-key-0001", referral_body())
    worker = Worker(poll_seconds=0.1, client=make_client(read_timeout=1))

    store.set_scenario("lookup_label_changed")
    assert worker.tick() == 1  # claimed, found affected before any call, held
    op = Operation.objects.get()
    assert op.status == "needs_action" and op.needs_action_code == "mapping_drift"
    assert store.requests_made("POST") == []

    store.set_scenario("ok_204")
    assert worker.tick() == 0  # the hourly job is not due again yet: still held
    drift.run_check(make_client(), get_mapping(), actor="operator")
    assert Operation.objects.get().status == "queued"
    assert worker.tick() == 1
    assert Operation.objects.get().status == "delivered"


def test_scheduled_check_runs_once_per_interval(make_client, cfg, settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 60}
    client = make_client()
    assert drift.run_if_due(client, cfg, actor="w1").ok
    assert drift.run_if_due(client, cfg, actor="w2") is None

    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0}
    assert drift.run_if_due(client, cfg, actor="w1") is None


def test_unreachable_primero_keeps_previous_result(make_client, cfg, settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 60}
    store.set_scenario("down_for:60")
    assert drift.run_if_due(make_client(), cfg, actor="w1") is None
    assert drift.last_result() is None


# -- commands ----------------------------------------------------------------------


def test_primero_check_drift(live_primero):
    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w-test", hostname="h", started_at=now, last_seen_at=now)
    out = io.StringIO()
    call_command("primero_check", "--drift", stdout=out)
    assert '"drift": "ok"' in out.getvalue()

    store.set_scenario("lookup_label_changed")
    with pytest.raises(CommandError):
        call_command("primero_check", "--drift", stdout=io.StringIO())
    assert drift.blocking_findings()


def test_discover_writes_fields_options_and_draft_rows(live_primero, tmp_path):
    target = tmp_path / "primero-config.md"
    call_command("primero_discover", "--out", str(target), stdout=io.StringIO())
    report = target.read_text()
    assert "| basic_identity | `sex` | Sex | select_box | yes | lookup lookup-gender |" in report
    assert "### lookup-protection-concerns" in report
    assert (
        '"<OPENCHS value>": {primero_id: "physical_abuse", expected_label: "Physical abuse", approved: false}' in report
    )
    assert "`mock.case.worker`" in report
    assert "Passed: nothing blocks sending." in report
    assert "gbv_field" not in report  # other modules are left out
    assert drift.last_result() is None  # discovery never changes the drift state
