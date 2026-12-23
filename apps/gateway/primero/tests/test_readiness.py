"""`manage.py primero_readiness`: read-only go-live checks against the mock Primero."""

import io
import json

import pytest
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command

from primero.admin import OPERATOR_GROUP, VIEWER_GROUP
from primero.management.commands import primero_readiness
from primero.mapping import drift
from primero.mapping.config import mapping_ready
from primero.models import Alert, AuditEvent, ClientCredential, GatewayState

from .conftest import MOCK_PATH
from .factories import create_client_key

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def ready(settings, live_server):
    """A fully configured gateway whose Primero is the mock served by the live test server."""
    settings.PRIMERO = {
        **settings.PRIMERO,
        "BASE_URL": live_server.url.replace("://localhost:", "://127.0.0.1:") + MOCK_PATH,
        "USERNAME": "gateway-test",
        "PASSWORD": "synthetic",
        "MOCK_ENABLED": True,  # the mock is only served in mock mode; the check still does real GETs
    }
    for name in (OPERATOR_GROUP, VIEWER_GROUP):
        Group.objects.get_or_create(name=name)
    create_client_key("openchs-readiness")
    return settings


def run(*args) -> tuple[str, str | None]:
    out = io.StringIO()
    try:
        call_command("primero_readiness", *args, stdout=out)
    except CommandError as exc:
        return out.getvalue(), str(exc)
    return out.getvalue(), None


def lines(output: str) -> dict[str, str]:
    return {line[5:].split(":")[0]: line[:4].strip() for line in output.splitlines()}


def test_everything_ready_prints_ok_lines_and_exits_zero(ready):
    output, error = run()
    assert error is None, output
    assert set(lines(output)) == {
        "database",
        "settings",
        "payload_keys",
        "mapping",
        "primero",
        "drift",
        "client_credential",
        "permission_groups",
    }
    assert set(lines(output).values()) == {"OK"}


def test_json_output(ready):
    output, error = run("--json")
    body = json.loads(output)
    assert error is None and body["ready"] is True
    assert {c["name"] for c in body["checks"]} >= {"database", "primero", "drift"}
    assert all(c["ok"] for c in body["checks"])


def test_it_is_read_only(ready):
    mapping_ready()  # a development setup activates the mapping on first read; that is not the command
    before = (Alert.objects.count(), AuditEvent.objects.count(), GatewayState.objects.count())
    run()
    assert (Alert.objects.count(), AuditEvent.objects.count(), GatewayState.objects.count()) == before
    assert drift.last_result() is None  # the comparison is not recorded


def test_no_client_credential_fails(ready):
    ClientCredential.objects.update(is_active=False)
    output, error = run()
    assert error and "client_credential" in error
    assert lines(output)["client_credential"] == "FAIL" and "primero_client_key" in output


def test_missing_permission_groups_fail(ready):
    Group.objects.filter(name=VIEWER_GROUP).delete()
    output, error = run()
    assert error and lines(output)["permission_groups"] == "FAIL"
    assert VIEWER_GROUP in output


def test_missing_settings_are_named_never_valued(ready, settings):
    settings.PRIMERO = {**settings.PRIMERO, "USERNAME": "", "PAYLOAD_KEYS": ""}
    output, error = run()
    assert error
    assert "PRIMERO_USERNAME is not set" in output and "PRIMERO_PAYLOAD_KEYS is not set" in output
    assert lines(output)["payload_keys"] == "FAIL"


def test_secret_values_are_never_printed(ready, settings):
    output, _ = run("--json")
    assert settings.PRIMERO["PASSWORD"] not in output
    assert settings.PRIMERO["PAYLOAD_KEYS"] not in output


def test_unset_certificate_variable_is_reported_by_name(ready, settings, monkeypatch):
    monkeypatch.delenv("SYNTHETIC_CLIENT_CERT", raising=False)
    settings.PRIMERO = {**settings.PRIMERO, "CLIENT_CERT_ENV": "SYNTHETIC_CLIENT_CERT"}
    output, error = run()
    assert error and "environment variable SYNTHETIC_CLIENT_CERT is not set" in output


def test_wrong_primero_credentials_fail_authentication(ready, settings):
    settings.PRIMERO = {**settings.PRIMERO, "PASSWORD": "wrong-password"}
    output, error = run()
    assert error
    assert lines(output)["primero"] == "FAIL" and "AuthError" in output
    assert lines(output)["drift"] == "FAIL"
    assert "wrong-password" not in output


def test_unreachable_primero_fails(ready, settings):
    settings.PRIMERO = {**settings.PRIMERO, "BASE_URL": "http://127.0.0.1:9/api/v2", "CONNECT_TIMEOUT": 1}
    output, error = run()
    assert error and lines(output)["primero"] == "FAIL"


def test_mock_mode_is_labelled(ready):
    output, error = run()
    assert error is None, output
    assert "the built-in mock" in output


def test_drift_blocking_finding_fails(ready, monkeypatch):
    from primero.mapping.drift import DriftReport, Finding

    finding = Finding(code="missing_form", subject="forms/x", detail="gone", scope="global")
    blocked = DriftReport(errors=[finding], warnings=[], counts={})
    monkeypatch.setattr(primero_readiness.PrimeroConnector, "check_drift", lambda self, mapping: blocked)
    output, error = run()
    assert error and lines(output)["drift"] == "FAIL" and "blocking findings: 1" in output


def test_invalid_mapping_fails_and_skips_drift_run(ready, settings, tmp_path):
    settings.PRIMERO = {**settings.PRIMERO, "MAPPING_FILE": str(tmp_path / "missing.json")}
    output, error = run()
    assert error
    assert lines(output)["mapping"] == "FAIL" and lines(output)["drift"] == "FAIL"


def test_database_failure_is_reported_without_raising(ready, monkeypatch):
    def broken():
        raise RuntimeError("connection secret=hunter2")

    monkeypatch.setattr(primero_readiness.connection, "cursor", broken)
    output, error = run()
    assert error and "database" in error
    assert "RuntimeError" in output and "hunter2" not in output
    assert lines(output)["database"] == "FAIL"
