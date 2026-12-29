"""Mapping activation, production gate, startup checks, auth-failure detection, retention, alerts, redaction."""

import io
import logging
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.checks import run_checks
from django.core.management import CommandError, call_command
from django.utils import timezone

from primero.audit.redaction import RedactingFormatter
from primero.audit.verify import verify_chain
from primero.audit.writer import record
from primero.mapping import activation, config
from primero.mapping.config import MappingConfigError, load_mapping
from primero.models import Alert, AuditEvent, ClientCredential, GatewayState, Operation, WorkerHeartbeat

from .factories import create_client_key

pytestmark = pytest.mark.django_db(transaction=True)

CONFIG_DIR = Path(settings.BASE_DIR) / "primero" / "config"
MOCK = CONFIG_DIR / "mock.mapping.yaml"


def run(*args, **kw):
    out = io.StringIO()
    call_command(*args, stdout=out, **kw)
    return out.getvalue()


@pytest.fixture
def mapping_file(tmp_path):
    data = yaml.safe_load(MOCK.read_text())
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def edit(path, **changes):
    data = yaml.safe_load(path.read_text())
    data.update(changes)
    path.write_text(yaml.safe_dump(data))


@pytest.fixture
def production(settings):
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production", "MAPPING_AUTO_ACTIVATE": False}


# -- activation ----------------------------------------------------------------------


def test_nothing_active_in_production_is_not_ready_and_never_auto_activates(production):
    ok, error = config.mapping_ready()
    assert ok is False and "no mapping is active" in error
    assert activation.active_pointer() is None


def test_dev_auto_activates_the_configured_file_once():
    cfg = config.get_mapping()
    assert cfg.version == "mock-1.0.0"
    assert activation.active_pointer()["by"] == activation.AUTO_ACTOR
    assert len(activation.history()) == 1
    config.get_mapping()
    assert len(activation.history()) == 1


def test_activate_stores_immutable_snapshot_and_audits_counts_only(mapping_file):
    run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    pointer = activation.active_pointer()
    snap = GatewayState.objects.get(key=activation.snapshot_key(pointer["hash"]))
    assert snap.value["hash"] == pointer["hash"] and snap.value["yaml"]
    event = AuditEvent.objects.filter(event_type="config_loaded").latest("id")
    assert event.actor_id == "alice" and event.data["mapping_hash"] == pointer["hash"]
    assert event.data["rows_added"] > 0 and event.data["reason_code"] == "activate"


def test_file_edit_does_nothing_until_activation_and_invalid_edit_never_stops_runtime(mapping_file):
    run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    first = config.get_mapping().hash
    edit(mapping_file, version="v2")
    assert config.get_mapping().hash == first
    mapping_file.write_text("version: 1\n")
    config.clear_cache()
    assert config.mapping_ready() == (True, None)
    with pytest.raises(SystemExit):
        run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    assert config.get_mapping().hash == first


def test_activate_new_version_then_rollback_and_history(mapping_file):
    run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    first = config.get_mapping().hash
    edit(mapping_file, version="v2")
    run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    assert config.get_mapping().version == "v2"
    run("primero_mapping", "rollback", "--by", "alice")
    assert config.get_mapping().hash == first
    out = run("primero_mapping", "history")
    assert out.count("activate") == 2 and "rollback" in out
    run("primero_mapping", "rollback", "--to", config.get_mapping().hash[:10], "--by", "alice")
    with pytest.raises(CommandError):
        run("primero_mapping", "rollback", "--to", "zzzz")


def test_web_and_worker_share_the_active_hash(mapping_file):
    run("primero_mapping", "activate", "--file", str(mapping_file), "--by", "alice")
    web = config.get_mapping()
    config.clear_cache()  # a fresh process reading the database
    assert config.get_mapping().hash == web.hash


def test_by_defaults_to_the_os_user_not_cli(mapping_file):
    run("primero_mapping", "activate", "--file", str(mapping_file))
    actor = AuditEvent.objects.filter(event_type="config_loaded").latest("id").actor_id
    assert actor.startswith("os:") and actor != "cli"


# -- production gate -----------------------------------------------------------------


def approved_mapping(tmp_path, with_rows=True):
    data = yaml.safe_load(MOCK.read_text())
    data["approval"] = {"ministry_reference": "MIN-1", "approved_on": "2026-01-01", "approved_by": "Ministry"}
    for rows in data["lookups"].values():
        for row in rows.values():
            if row["approved"] and with_rows:
                row.update(approved_by="Ministry", approved_on="2026-01-01")
    path = tmp_path / "prod.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_production_refuses_incomplete_approval(production, mapping_file):
    with pytest.raises(MappingConfigError, match="approved_on|approval block"):
        activation.activate(MOCK, by="alice", approved_by="bob")
    assert activation.active_pointer() is None


def test_production_needs_provenance_on_every_approved_row(production, tmp_path):
    path = approved_mapping(tmp_path, with_rows=False)
    with pytest.raises(MappingConfigError, match="lack approved_by or approved_on"):
        activation.activate(path, by="alice", approved_by="bob")


def test_production_two_person_rule(production, tmp_path):
    path = approved_mapping(tmp_path)
    with pytest.raises(MappingConfigError, match="must differ"):
        activation.activate(path, by="alice", approved_by="Alice")
    with pytest.raises(MappingConfigError, match="required"):
        activation.activate(path, by="alice")
    result = activation.activate(path, by="alice", approved_by="bob")
    assert result["changed"] and activation.active_pointer()["approved_by"] == "bob"


def test_lesotho_file_meets_the_production_activation_rules(production):
    # Complete approval block and provenance on every approved row; still needs two different people.
    with pytest.raises(MappingConfigError, match="required"):
        activation.activate(CONFIG_DIR / "lesotho.mapping.yaml", by="alice")
    result = activation.activate(CONFIG_DIR / "lesotho.mapping.yaml", by="alice", approved_by="bob")
    assert result["changed"] and activation.active_pointer()["version"] == "lesotho-1.0.0"


# -- mapping content guards ----------------------------------------------------------


def test_estimated_is_not_invented():
    for name in ("mock.mapping.yaml", "lesotho.mapping.yaml"):
        cfg = load_mapping(CONFIG_DIR / name)
        assert "estimated" not in {r.target for r in cfg.case_rules}
        assert cfg.profiles.get("partial")


def test_reporter_rule_without_anonymity_guard_is_refused(mapping_file):
    data = yaml.safe_load(mapping_file.read_text())
    for rule in data["case_rules"]:
        if rule["target"] == "reporter_phone":
            rule.pop("when")
    mapping_file.write_text(yaml.safe_dump(data))
    with pytest.raises(MappingConfigError, match="reporter field"):
        load_mapping(mapping_file)


# -- startup checks ------------------------------------------------------------------


def ids(**overrides):
    return [m.id for m in run_checks() if m.id.startswith("primero.")]


def test_production_checks_fail_on_every_unsafe_setting(settings):
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production", "BASE_URL": "http://x", "MOCK_ENABLED": True}
    settings.DEBUG = True
    settings.ALLOWED_HOSTS = ["*"]
    settings.SESSION_COOKIE_SECURE = False
    messages = [m.msg for m in run_checks() if m.id == "primero.E001"]
    text = " ".join(messages)
    for fragment in ("DEBUG is on", "MOCK_ENABLED", "https://", "wildcard", "Secure", "HSTS", "AUTO_ACTIVATE"):
        assert fragment in text


def test_development_has_no_production_errors():
    assert ids() == []


# -- failed authentication -----------------------------------------------------------


def test_failed_client_auth_is_audited_with_prefix_only_and_alerts_at_threshold(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "AUTH_FAIL_ALERT_THRESHOLD": 3}
    create_client_key()
    for _ in range(3):
        response = client.get("/api/primero/v1/services", HTTP_AUTHORIZATION="Bearer ochs_abcd1234_secretsecret")
        assert response.status_code == 401
    events = AuditEvent.objects.filter(event_type="auth_failed")
    assert events.count() == 1  # aggregated: a row at 1, 10, 100 ... failures per source and window
    assert {k: events[0].data[k] for k in ("client_prefix", "reason_code", "count")} == {
        "client_prefix": "abcd1234",
        "reason_code": "bad_key",
        "count": 1,
    }
    assert "secret" not in str(events[0].data)
    assert Alert.objects.filter(dedup_key="client_auth_failures", resolved_at__isnull=True).exists()


def test_admin_login_failure_is_audited(client):
    client.post("/admin/login/", {"username": "ghost", "password": "wrong"})
    event = AuditEvent.objects.get(event_type="admin_login_failed")
    assert event.actor_id == "ghost" and "wrong" not in str(event.data)


# -- admin groups --------------------------------------------------------------------


def test_viewer_may_look_but_not_act(client):
    user = User.objects.create_user("viewer1", password="x", is_staff=True)
    user.groups.add(Group.objects.get_or_create(name="primero-viewers")[0])
    client.force_login(user)
    assert client.get("/admin/primero/status/").status_code == 200
    assert client.get("/admin/primero/mapping/").status_code == 200
    assert client.post("/admin/primero/status/", {"action": "test_connection"}).status_code == 403


def test_operator_command_creates_viewer_and_audits_actor():
    out = run("primero_operator", "vera", "--viewer", "--by", "root.admin")
    assert "Viewer vera created" in out
    assert User.objects.get(username="vera").groups.filter(name="primero-viewers").exists()
    assert AuditEvent.objects.get(event_type="operator_created").actor_id == "root.admin"


def test_client_key_audit_uses_given_or_os_user():
    run("primero_client_key", "create", "sys-a", "--by", "carol")
    run("primero_client_key", "revoke", "sys-a")
    actors = list(
        AuditEvent.objects.filter(event_type__startswith="client_key").order_by("id").values_list("actor_id", flat=True)
    )
    assert actors[0] == "carol" and actors[1].startswith("os:")


# -- health --------------------------------------------------------------------------


def test_health_readiness_needs_a_fresh_worker():
    from primero.health import health_status

    assert health_status()[0] is False
    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w", hostname="h", started_at=now, last_seen_at=now)
    assert health_status()[0] is True
    WorkerHeartbeat.objects.update(last_seen_at=now - timedelta(hours=1))
    assert health_status()[1]["worker"] == "stale"


# -- redaction -----------------------------------------------------------------------


def test_formatter_drops_exception_message_and_locals():
    formatter = RedactingFormatter("%(levelname)s %(message)s")
    try:
        name = "Maria"
        raise ValueError(" ".join(["child", name, "said", "something"]))
    except ValueError:
        import sys

        record_ = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed token=abc123", None, sys.exc_info())
    text = formatter.format(record_)
    assert "Maria" not in text and "abc123" not in text and "said something" not in text
    assert "ValueError" in text


def test_gunicorn_loggers_use_the_redacting_handler():
    cfg = settings.LOGGING
    assert cfg["loggers"]["gunicorn.error"]["handlers"] == ["console"]
    console = cfg["handlers"]["console"]
    assert "redact" in console["filters"]  # both formats: the redacting filter runs before any formatter
    assert cfg["formatters"][console["formatter"]]["()"].endswith(("RedactingFormatter", "JsonFormatter"))


# -- alerts without the worker -------------------------------------------------------


def test_backend_alerts_raise_worker_absent_and_resolve_it():
    from primero.alerts import evaluate_backend

    evaluate_backend()
    assert Alert.objects.filter(dedup_key="worker_absent", resolved_at__isnull=True).exists()
    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w", hostname="h", started_at=now, last_seen_at=now)
    run("primero_alerts")
    assert not Alert.objects.filter(dedup_key="worker_absent", resolved_at__isnull=True).exists()


# -- retention -----------------------------------------------------------------------


def test_purge_keeps_the_chain_verifiable_via_checkpoint():
    for _ in range(3):
        record("admin_viewed", "operator", "x")
    from django.db import connection, transaction

    from primero.audit.writer import allow_purge

    with transaction.atomic():
        allow_purge()
        AuditEvent.objects.filter(pk__in=list(AuditEvent.objects.values_list("pk", flat=True)[:2])).update(
            occurred_at=timezone.now() - timedelta(days=900)
        )
    # Updating invalidates those rows' hashes, so purge them: the survivors must still verify.
    assert connection.vendor == "postgresql"
    out = run("primero_purge", "--retention-days", "730", "--by", "maint")
    assert "audit_events 2" in out
    assert verify_chain().ok
    assert AuditEvent.objects.filter(event_type="purge_checkpoint").exists()


def test_purge_dry_run_changes_nothing():
    record("admin_viewed", "operator", "x")
    before = AuditEvent.objects.count()
    run("primero_purge", "--dry-run")
    assert AuditEvent.objects.count() == before


def test_rotate_keys_reencrypts_held_payloads(settings):
    from cryptography.fernet import Fernet

    from primero.crypto import payload
    from primero.services.submission import submit_create_referral

    from .factories import referral_body

    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "rotate-key-0001", referral_body())
    old = settings.PRIMERO["PAYLOAD_KEYS"]
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": "2:" + Fernet.generate_key().decode() + "," + old}
    payload._cipher_for.cache_clear()
    assert Operation.objects.get().payload_key_id == 1
    out = run("primero_rotate_keys", "--by", "ops")
    assert "re-encrypted 1" in out
    op = Operation.objects.get()
    assert op.payload_key_id == 2
    assert payload.cipher().decrypt(op.payload_ciphertext, 2)["case"]
    assert AuditEvent.objects.filter(event_type="payload_keys_rotated").exists()
