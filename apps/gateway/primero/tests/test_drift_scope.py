"""Drift findings hold only the operations they affect (System Design Document, 8.4.5)."""

import dataclasses

import pytest
from django.utils import timezone

from primero.mapping import drift
from primero.mapping.config import Rule, get_mapping
from primero.mock_primero import config_data, store
from primero.models import Alert, AuditEvent, ClientCredential, Operation
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def cfg():
    return get_mapping()


@pytest.fixture(autouse=True)
def no_scheduled_drift_check(settings):
    settings.PRIMERO = {**settings.PRIMERO, "DRIFT_CHECK_MINUTES": 0}


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


def schema():
    return drift.PrimeroSchema(config_data.FORMS, config_data.lookups(), config_data.LOCATIONS, config_data.MODULE)


def report_with(*findings):
    report = drift.DriftReport()
    for item in findings:
        report.add(True, *item[:3], scope=item[3], key=item[4])
    return report


def store_report(cfg, *findings):
    drift.save_result(report_with(*findings), cfg, "test")


def submit(client_cred, n, service="health_medical_service", **referral):
    body = referral_body(referral={"openchs_referral_id": f"R-SC-{n}", "service_code": service, **referral})
    submit_create_referral(client_cred, f"scope-key-{n:04d}", body)
    return Operation.objects.get(referral__openchs_referral_id=f"R-SC-{n}")


# -- findings carry a scope ------------------------------------------------------------------------


def test_findings_are_scoped_by_what_they_are_about(cfg):
    extra = Rule(target="village_name", source="case.village", transform="trim")
    changed = dataclasses.replace(cfg, case_rules=cfg.case_rules + (extra,))
    services = {
        **cfg.services,
        "health_medical_service": {**cfg.services["health_medical_service"], "transitioned_to": "gone.user"},
    }
    changed = dataclasses.replace(changed, services=services)
    errors = drift.check(changed, schema(), config_data.RECIPIENTS).errors
    by_code = {(f.code, f.scope, f.key) for f in errors}
    assert ("field_missing", "target", "village_name") in by_code
    assert ("recipient_missing", "service", "health_medical_service") in by_code
    assert all(f.scope != "global" for f in errors)


def test_label_change_is_scoped_to_the_option_value(cfg):
    lookups = config_data.lookups(label_changed=True)
    errors = drift.check(
        cfg,
        drift.PrimeroSchema(config_data.FORMS, lookups, config_data.LOCATIONS, config_data.MODULE),
        config_data.RECIPIENTS,
    ).errors
    assert [(f.scope, f.key.split("=")[0]) for f in errors] == [("option", "protection_concerns")]


def test_missing_module_is_global(cfg):
    empty = drift.PrimeroSchema([], config_data.lookups(), config_data.LOCATIONS, config_data.MODULE)
    errors = drift.check(cfg, empty, config_data.RECIPIENTS).errors
    assert ("module_missing", "global") in {(f.code, f.scope) for f in errors}
    assert not any(f.code == "field_missing" for f in errors)  # one global finding, not one per field


# -- which operations a finding affects ------------------------------------------------------------


class FakeOp:
    def __init__(self, type="create_referral", step="create_case", service="health_medical_service"):
        self.type, self.step = type, step
        self.referral = type_ns(service_code=service)


def type_ns(**kw):
    import types

    return types.SimpleNamespace(**kw)


def err(scope, key=""):
    return {"code": "x", "subject": "s", "scope": scope, "key": key}


def test_target_finding_affects_payloads_that_carry_the_field():
    payload = {"case": {"data": {"name_first": "A", "age": 12}}}
    assert drift.affecting([err("target", "age")], FakeOp(), payload) == ["target:age"]
    assert drift.affecting([err("target", "village_name")], FakeOp(), payload) == []


def test_target_finding_uses_the_patch_of_an_update():
    payload = {"patch": {"data": {"narrative": "x"}}}
    update = FakeOp(type="send_update", step="patch")
    assert drift.affecting([err("target", "narrative")], update, payload) == ["target:narrative"]
    assert drift.affecting([err("target", "age")], update, payload) == []


def test_option_finding_affects_only_payloads_with_that_value():
    payload = {"case": {"data": {"protection_concerns": ["a", "b"], "sex": "female"}}}
    assert drift.affecting([err("option", "protection_concerns=b")], FakeOp(), payload) == [
        "option:protection_concerns=b"
    ]
    assert drift.affecting([err("option", "protection_concerns=c")], FakeOp(), payload) == []
    assert drift.affecting([err("option", "sex=female")], FakeOp(), payload) == ["option:sex=female"]
    assert drift.affecting([err("option", "sex=male")], FakeOp(), payload) == []


def test_service_finding_affects_only_unreferred_creates_for_that_service():
    finding = [err("service", "health_medical_service")]
    assert drift.affecting(finding, FakeOp(step="create_case"), {}) == ["service:health_medical_service"]
    assert drift.affecting(finding, FakeOp(step="refer"), {}) == ["service:health_medical_service"]
    assert drift.affecting(finding, FakeOp(step="fetch_display_id"), {}) == []
    assert drift.affecting(finding, FakeOp(service="psychosocial_service"), {}) == []
    assert drift.affecting(finding, FakeOp(type="send_update", step="patch"), {}) == []


def test_global_and_unscoped_findings_affect_everything():
    assert drift.affecting([err("global")], FakeOp(), {}) == ["global"]
    legacy = {"code": "field_missing", "subject": "target x", "detail": ""}  # stored before scopes existed
    assert drift.affecting([legacy], FakeOp(type="send_update", step="patch"), {}) == ["global"]


# -- the worker -------------------------------------------------------------------------------------


def run_worker(make_client):
    return Worker(poll_seconds=0.01, client=make_client(read_timeout=5))


def test_service_drift_holds_only_that_service(make_client, cfg, client_cred):
    held = submit(client_cred, 1, "health_medical_service")
    other = submit(client_cred, 2, "psychosocial_service")
    store_report(
        cfg, ("recipient_missing", "services/health_medical_service", "gone", "service", "health_medical_service")
    )
    assert not drift.sending_blocked()

    assert run_worker(make_client).tick() == 2
    held.refresh_from_db()
    other.refresh_from_db()
    assert other.status == "delivered"
    assert held.status == "needs_action" and held.needs_action_code == "mapping_drift"
    assert held.needs_action_detail == "drift: service:health_medical_service"
    assert held.attempts.count() == 0  # held before any call
    assert store.case_count() == 1


def test_target_drift_holds_the_operations_that_send_that_field(make_client, cfg, client_cred):
    held = submit(client_cred, 1)
    store_report(cfg, ("field_missing", "target age", "x", "target", "age"))
    run_worker(make_client).tick()
    held.refresh_from_db()
    assert held.status == "needs_action" and held.needs_action_detail == "drift: target:age"

    unused = submit(client_cred, 2)
    store_report(cfg, ("field_missing", "target village_name", "x", "target", "village_name"))
    run_worker(make_client).tick()
    unused.refresh_from_db()
    assert unused.status == "delivered"


def test_global_drift_claims_nothing(make_client, cfg, client_cred):
    op = submit(client_cred, 1)
    store_report(cfg, ("module_missing", "module m", "x", "global", ""))
    assert drift.sending_blocked()
    assert run_worker(make_client).tick() == 0
    op.refresh_from_db()
    assert op.status == "queued" and op.attempt_count == 0


def test_a_flood_of_findings_counts_as_global(cfg):
    findings = [("field_missing", f"target t{i}", "x", "target", f"t{i}") for i in range(drift.MAX_STORED_FINDINGS + 1)]
    store_report(cfg, *findings)
    assert drift.sending_blocked()


def test_result_stored_without_scopes_is_global(cfg):
    from primero.models import GatewayState

    GatewayState.objects.update_or_create(
        key=drift.STATE_KEY,
        defaults={
            "value": {"ok": False, "checked_at": timezone.now().isoformat(), "errors": [{"code": "x", "subject": "s"}]}
        },
    )
    assert drift.sending_blocked()


def test_emergency_held_by_drift_is_visible_not_silent(make_client, cfg, client_cred, caplog):
    op = submit(client_cred, 1, "health_medical_service", emergency=True)
    store_report(
        cfg, ("recipient_missing", "services/health_medical_service", "gone", "service", "health_medical_service")
    )
    run_worker(make_client).tick()
    op.refresh_from_db()
    assert op.status == "needs_action" and op.needs_action_code == "mapping_drift"
    assert Alert.objects.filter(dedup_key=f"needs_action:{op.id}", resolved_at__isnull=True).exists()
    event = AuditEvent.objects.get(operation_id=op.id, event_type="needs_action")
    assert event.data["emergency"] is True and event.data["needs_action_code"] == "mapping_drift"
    assert "emergency referral" in caplog.text


def test_held_operation_resumes_when_its_finding_is_gone(make_client, cfg, client_cred):
    op = submit(client_cred, 1)
    finding = ("field_missing", "target age", "x", "target", "age")
    store_report(cfg, finding)
    run_worker(make_client).tick()
    op.refresh_from_db()
    assert op.status == "needs_action"

    # Another finding does not release it.
    store_report(cfg, ("field_missing", "target other", "x", "target", "other"), finding)
    op.refresh_from_db()
    assert op.status == "needs_action"

    store_report(cfg, ("field_missing", "target other", "x", "target", "other"))
    op.refresh_from_db()
    assert op.status == "queued" and op.needs_action_code is None and op.needs_action_detail is None
    assert AuditEvent.objects.filter(operation_id=op.id, event_type="requeued_after_drift").count() == 1
    assert not Alert.objects.filter(dedup_key=f"needs_action:{op.id}", resolved_at__isnull=True).exists()

    assert run_worker(make_client).tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"


def test_a_clean_run_resumes_everything_held(make_client, cfg, client_cred):
    ops = [submit(client_cred, n) for n in (1, 2)]
    store_report(cfg, ("field_missing", "target age", "x", "target", "age"))
    run_worker(make_client).tick()
    assert {o.status for o in Operation.objects.all()} == {"needs_action"}
    drift.save_result(drift.DriftReport(), cfg, "test")
    assert {o.status for o in Operation.objects.filter(pk__in=[o.pk for o in ops])} == {"queued"}


def test_holding_keeps_the_uncertain_marker_so_reconciliation_still_runs(make_client, cfg, client_cred):
    op = submit(client_cred, 1)
    Operation.objects.filter(pk=op.pk).update(status="unresolved", last_error_class="uncertain")
    store_report(cfg, ("field_missing", "target age", "x", "target", "age"))
    run_worker(make_client).tick()
    op.refresh_from_db()
    assert op.status == "needs_action" and op.last_error_class == "uncertain"
    drift.save_result(drift.DriftReport(), cfg, "test")
    op.refresh_from_db()
    assert op.status == "queued" and op.last_error_class == "uncertain"  # reconciles before any resend
