"""Bulk operator actions, assisted reconcile mode and the mapping page (sections 8.7, 8.10, 10.7)."""

import dataclasses
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from primero.admin import OPERATOR_GROUP
from primero.crypto.payload import cipher
from primero.mapping import config as mapping_config
from primero.mapping import drift
from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, GatewayState, Operation
from primero.services import operator_actions as actions
from primero.services.operator_actions import OperatorActionError
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker
from primero.worker.queue import claim

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

ACTOR = "operator.test"


@pytest.fixture
def submit():
    create_client_key()
    credential = ClientCredential.objects.get()

    def do(key="idem-key-0001"):
        body = referral_body(referral={"openchs_referral_id": f"ref-{key}"})
        submit_create_referral(credential, key, body)
        return Operation.objects.get(idempotency_key=key)

    return do


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def force(op, **fields):
    Operation.objects.filter(pk=op.pk).update(**fields)
    op.refresh_from_db()
    return op


def events(op, event_type):
    return list(AuditEvent.objects.filter(operation_id=op.pk, event_type=event_type))


def run(*args):
    out = StringIO()
    call_command("primero_ops", *args, stdout=out)
    return out.getvalue()


# -- retry: failed and needs_action ------------------------------------------------------


def test_retry_needs_action_forbidden_requeues(submit):
    op = force(submit(), status="needs_action", needs_action_code="forbidden", step="create_case")
    actions.retry_now(op.pk, ACTOR, "credentials_fixed")
    op.refresh_from_db()
    assert op.status == "queued" and op.needs_action_code is None
    assert events(op, "manual_retry")[0].data["needs_action_code"] == "forbidden"


@pytest.mark.parametrize("code", ["uuid_conflict", "validation", "unmapped_value", "config_missing_target"])
def test_retry_needs_action_refuses_other_codes(submit, code):
    op = force(submit(), status="needs_action", needs_action_code=code)
    with pytest.raises(OperatorActionError):
        actions.retry_now(op.pk, ACTOR, "config_fixed")
    op.refresh_from_db()
    assert op.status == "needs_action"


def test_retry_needs_action_after_uncertain_attempt_reconciles_first(submit):
    op = force(submit(), status="needs_action", needs_action_code="forbidden", step="create_case")
    op.attempts.create(attempt_no=1, step="create_case", worker_id="w", outcome="uncertain")
    actions.retry_now(op.pk, ACTOR, "credentials_fixed")
    op.refresh_from_db()
    assert op.last_error_class == "uncertain"


def test_command_retry_dry_run_changes_nothing_then_applies(submit):
    op = force(submit(), status="failed", retries_used=5)
    out = run("retry", "--status", "failed", "--reason", "primero_recovered", "--dry-run")
    assert "would re-queue" in out and "1 would re-queue" in out
    op.refresh_from_db()
    assert op.status == "failed" and not events(op, "manual_retry")

    out = run("retry", "--status", "failed", "--reason", "primero_recovered", "--actor", "ops.cli")
    op.refresh_from_db()
    assert op.status == "queued" and "1 re-queued" in out
    assert events(op, "manual_retry")[0].actor_id == "ops.cli"


def test_command_retry_since_filters_and_validates_arguments(submit):
    op = force(submit(), status="failed")
    future = (timezone.now() + timedelta(days=1)).isoformat()
    out = run("retry", "--status", "failed", "--reason", "primero_recovered", "--since", future)
    assert "0 re-queued" in out
    op.refresh_from_db()
    assert op.status == "failed"
    with pytest.raises(CommandError):
        run("retry", "--status", "needs_action", "--reason", "primero_recovered")  # code required
    with pytest.raises(CommandError):
        run("retry", "--status", "failed", "--reason", "primero_recovered", "--since", "not a date")
    with pytest.raises(CommandError):
        run("retry", "--status", "failed", "--reason", "duplicate_submission")  # not a retry reason


# -- cancel unresolved -------------------------------------------------------------------


def test_cancel_unresolved_message_says_resolve_first(submit):
    op = force(submit(), status="unresolved", last_error_class="uncertain")
    with pytest.raises(OperatorActionError, match="Resolve the uncertain outcome first"):
        actions.cancel(op.pk, ACTOR, "submitted_in_error")
    op.refresh_from_db()
    assert op.status == "unresolved" and op.payload_ciphertext is not None


# -- revalidate --------------------------------------------------------------------------


@pytest.fixture
def changed_recipient(monkeypatch):
    real = mapping_config.get_mapping()
    services = {code: {**svc, "transitioned_to": "mock.other.worker"} for code, svc in real.services.items()}
    monkeypatch.setattr(
        mapping_config, "get_mapping", lambda: dataclasses.replace(real, services=services, hash="b" * 64)
    )


def refused_op(submit, key="idem-key-0001"):
    return force(submit(key), status="needs_action", needs_action_code="referral_refused", step="refer")


def test_revalidate_rebuilds_recipient_from_current_mapping(submit, changed_recipient):
    op = refused_op(submit)
    actions.revalidate(op.pk, ACTOR, "config_fixed")
    op.refresh_from_db()
    assert op.status == "queued" and op.step == "refer" and op.needs_action_code is None
    assert op.mapping_hash == "b" * 64
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    assert payload["referral"]["data"]["transitioned_to"] == "mock.other.worker"
    event = events(op, "revalidated")[0]
    assert event.data["reason_code"] == "config_fixed" and event.data["needs_action_code"] == "referral_refused"


def test_revalidate_refuses_when_nothing_changed(submit):
    op = refused_op(submit)
    with pytest.raises(OperatorActionError, match="nothing changed"):
        actions.revalidate(op.pk, ACTOR, "config_fixed")
    op.refresh_from_db()
    assert op.status == "needs_action"


@pytest.mark.parametrize("code", ["unmapped_value", "config_missing_target"])
def test_revalidate_explains_that_data_problems_need_resubmission(submit, code):
    op = force(submit(), status="needs_action", needs_action_code=code)
    with pytest.raises(OperatorActionError, match="resubmit"):
        actions.revalidate(op.pk, ACTOR, "config_fixed")


def test_revalidate_refused_without_payload_or_while_drift_blocks(submit, changed_recipient):
    gone = force(refused_op(submit), payload_ciphertext=None)
    with pytest.raises(OperatorActionError, match="no longer held"):
        actions.revalidate(gone.pk, ACTOR, "config_fixed")

    op = refused_op(submit, "idem-key-0002")
    GatewayState.objects.update_or_create(key=drift.STATE_KEY, defaults={"value": {"ok": False}})
    with pytest.raises(OperatorActionError, match="drift"):
        actions.revalidate(op.pk, ACTOR, "config_fixed")


def test_command_revalidate_dry_run_and_apply(submit, changed_recipient):
    op = refused_op(submit)
    force(submit("idem-key-0002"), status="needs_action", needs_action_code="unmapped_value")
    out = run("revalidate", "--reason", "config_fixed", "--dry-run")
    assert "1 would re-queue, 1 refused" in out
    op.refresh_from_db()
    assert op.status == "needs_action"
    out = run("revalidate", "--reason", "config_fixed")
    op.refresh_from_db()
    assert op.status == "queued" and "1 re-queued, 1 refused" in out


# -- verify-since ------------------------------------------------------------------------


def deliver(submit, worker):
    op = submit()
    worker.tick()
    op.refresh_from_db()
    assert op.status == "delivered"
    return op


def test_verify_since_reports_missing_case_and_stays_read_only(submit, worker, live_server, monkeypatch, settings):
    settings.PRIMERO = {
        **settings.PRIMERO,
        "BASE_URL": live_server.url + "/mock-primero/api/v2",
        "USERNAME": "gateway-test",
        "PASSWORD": "synthetic",
    }
    op = deliver(submit, worker)
    since = (op.completed_at - timedelta(minutes=1)).isoformat()

    assert "1 checked, 0 mismatched" in run("verify-since", since)

    store._cases.clear()  # Primero restored from an older backup
    with pytest.raises(CommandError):
        run("verify-since", since, "--dry-run")
    assert not [e for e in events(op, "verification_mismatch") if e.data.get("reason_code") == "verify_case_missing"]

    out = StringIO()
    with pytest.raises(CommandError):
        call_command("primero_ops", "verify-since", since, stdout=out)
    assert "case_missing" in out.getvalue() and store.case_count() == 0  # nothing was created
    assert events(op, "verification_mismatch")[-1].data["reason_code"] == "verify_case_missing"
    op.refresh_from_db()
    assert op.status == "delivered"


def test_verify_since_ignores_older_deliveries(submit, worker, settings, live_server):
    settings.PRIMERO = {
        **settings.PRIMERO,
        "BASE_URL": live_server.url + "/mock-primero/api/v2",
        "USERNAME": "gateway-test",
        "PASSWORD": "synthetic",
    }
    op = deliver(submit, worker)
    store._cases.clear()
    since = (op.completed_at + timedelta(minutes=1)).isoformat()
    assert "0 checked" in run("verify-since", since)


# -- assisted reconcile mode -------------------------------------------------------------


def test_assisted_mode_leaves_unresolved_to_operators(submit, settings):
    op = force(submit(), status="unresolved", last_error_class="uncertain")
    assert [o.pk for o in claim("w1", 5, 60)] == [op.pk]
    force(op, status="unresolved", lease_owner=None, lease_until=None)

    settings.PRIMERO = {**settings.PRIMERO, "RECONCILE_MODE": "assisted"}
    assert claim("w1", 5, 60) == []
    actions.resolve_uncertain(op.pk, ACTOR, "checked_in_primero", exists=False)
    assert [o.pk for o in claim("w1", 5, 60)] == [op.pk]


# -- mapping page ------------------------------------------------------------------------


def operator_client(client):
    user = User.objects.create_user("operator.map", password="synthetic-pass", is_staff=True)
    user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
    client.force_login(user)
    return client


def test_mapping_page_shows_tables_services_and_live_status(client):
    cfg = mapping_config.get_mapping()
    table = next(iter(cfg.lookups))
    code = next(iter(cfg.lookups[table]))
    GatewayState.objects.update_or_create(
        key=drift.STATE_KEY,
        defaults={
            "value": {
                "ok": True,
                "checked_at": "2026-01-01T00:00:00+00:00",
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
                "counts": {},
                "errors": [],
                "warnings": [{"code": "label_changed", "subject": f"lookups/{table}/{code}", "detail": "x"}],
            }
        },
    )
    page = operator_client(client).get("/admin/primero/mapping/").content.decode()
    assert cfg.version in page and cfg.hash[:12] in page
    assert f"Lookup: {table}" in page and "label_changed" in page and "Approved rows" in page
    first = next(iter(cfg.services))
    assert first in page and "Recipient" in page
    assert "/admin/primero/mapping/" in client.get("/admin/primero/status/").content.decode()
    assert "/admin/primero/mapping/" in client.get("/admin/").content.decode()


def test_mapping_page_is_operator_only(client):
    assert client.get("/admin/primero/mapping/").status_code == 302
    user = User.objects.create_user("plain", password="synthetic-pass", is_staff=True)
    client.force_login(user)
    assert client.get("/admin/primero/mapping/").status_code == 403
