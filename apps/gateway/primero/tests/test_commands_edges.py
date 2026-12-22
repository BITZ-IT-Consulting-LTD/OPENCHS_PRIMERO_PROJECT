"""Edge cases of the operator commands: refusals, loop control, audit actors and output contracts.

Synthetic data only; hosts are *.test or loopback, and nothing here reaches a network.
"""

import io
import json
import logging
import signal
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from primero.alerts import raise_alert
from primero.api.keys import parse_token, secret_matches
from primero.audit import writer as audit
from primero.management import actors
from primero.management.commands import primero_callbacks, primero_scheduler
from primero.models import (
    Alert,
    AuditEvent,
    ClientCredential,
    JobRun,
    ReferenceConnection,
    ReferenceSet,
    WorkerHeartbeat,
)
from primero.services.reference_sets import parse_rows, save_version

pytestmark = pytest.mark.django_db

CSV = b"code,label,parent_code\nA,Parent,\nB,Child,A\n"
TOKEN_ENV = "SYNTHETIC_REFERENCE_TOKEN"
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"


def run(*args, **kw):
    out = io.StringIO()
    call_command(*args, stdout=out, **kw)
    return out.getvalue()


def break_chain():
    """Tamper with one audit event the way test_audit does, so the hash chain no longer verifies."""
    audit.record("operation_queued", "client", "openchs-test", data={"status": "queued"})
    tampered = audit.record("delivered", "system", "worker-1", data={"status": "delivered"})
    with transaction.atomic():
        audit.allow_purge()
        AuditEvent.objects.filter(pk=tampered.pk).update(data={"status": "failed"})
    return tampered


def fresh_worker():
    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w-edge", hostname="h", started_at=now, last_seen_at=now)


@pytest.fixture
def sigterm(monkeypatch):
    """Capture the SIGTERM handler a command installs, so a test can deliver it without signalling the process."""
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda signum, handler: handlers.__setitem__(signum, handler))
    return handlers


class FakeClock:
    """Stands in for `time` in a loop command: counts one-second sleeps and can deliver SIGTERM on a given one."""

    def __init__(self, handlers, stop_on):
        self.handlers = handlers
        self.stop_on = stop_on
        self.sleeps = 0

    def sleep(self, seconds):
        assert seconds == 1
        self.sleeps += 1
        if self.sleeps == self.stop_on:
            self.handlers[signal.SIGTERM](signal.SIGTERM, None)


# -- actors ----------------------------------------------------------------------------------


def test_actor_name_prefers_a_trimmed_by_and_never_says_cli(monkeypatch):
    """An explicit --by is used (trimmed); a blank one falls back to the operating-system user."""
    monkeypatch.setattr(actors.getpass, "getuser", lambda: "synthetic-operator")
    assert actors.actor_name("  ops.lead  ") == "ops.lead"
    assert actors.actor_name("   ") == "os:synthetic-operator"
    assert actors.actor_name(None) == "os:synthetic-operator"


def test_os_user_without_a_passwd_entry_falls_back_to_the_uid(monkeypatch):
    """In a container without a passwd entry the actor is the numeric uid, not an error."""

    def no_entry():
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(actors.getpass, "getuser", no_entry)
    monkeypatch.setattr(actors.os, "getuid", lambda: 4242, raising=False)
    assert actors.actor_name(None) == "os:uid-4242"


def test_os_user_without_uid_support_is_unknown(monkeypatch):
    """Where the platform has no uid at all, the actor is the explicit 'unknown', never empty."""

    def no_entry():
        raise OSError("no user")

    monkeypatch.setattr(actors.getpass, "getuser", no_entry)
    monkeypatch.delattr(actors.os, "getuid", raising=False)
    assert actors.os_user() == "unknown"


# -- primero_callbacks -----------------------------------------------------------------------


def test_callbacks_once_prints_counts_only(sigterm):
    """A single pass with nothing due reports each outcome count and exits."""
    assert run("primero_callbacks").strip() == "delivered 0, retry 0, expired 0"


def test_callbacks_once_reraises_and_logs_the_error_class_only(sigterm, monkeypatch, caplog):
    """Without --loop a failed pass propagates; the log names the error class, never its message."""

    def broken():
        raise RuntimeError("synthetic detail that must not be logged")

    monkeypatch.setattr(primero_callbacks, "run_once", broken)
    with caplog.at_level(logging.ERROR, logger="primero.callbacks"), pytest.raises(RuntimeError):
        run("primero_callbacks")
    assert "callback run failed (RuntimeError)" in caplog.text
    assert "synthetic detail" not in caplog.text


def test_callbacks_loop_survives_a_failed_pass_and_stops_on_sigterm(sigterm, monkeypatch, settings):
    """With --loop a failed pass is logged and the next pass still runs; SIGTERM ends the wait between passes."""
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_POLL_SECONDS": 3}
    passes = iter([RuntimeError("blip"), {"delivered": 2, "retry": 1, "expired": 0}])

    def run_once():
        outcome = next(passes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    clock = FakeClock(sigterm, stop_on=4)
    monkeypatch.setattr(primero_callbacks, "run_once", run_once)
    monkeypatch.setattr(primero_callbacks, "time", clock)
    out = run("primero_callbacks", "--loop")
    assert out.strip() == "delivered 2, retry 1, expired 0"
    # Three one-second sleeps after the failed pass, then SIGTERM on the first sleep after the second pass.
    assert clock.sleeps == 4


def test_callbacks_loop_finishes_the_pass_in_flight_then_exits(sigterm, monkeypatch, settings):
    """SIGTERM during a pass lets it finish and report, then the sender exits without waiting again."""
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_POLL_SECONDS": 0}  # floored to one second

    def run_once():
        sigterm[signal.SIGTERM](signal.SIGTERM, None)
        return {"delivered": 1, "retry": 0, "expired": 0}

    clock = FakeClock(sigterm, stop_on=None)
    monkeypatch.setattr(primero_callbacks, "run_once", run_once)
    monkeypatch.setattr(primero_callbacks, "time", clock)
    assert run("primero_callbacks", "--loop").strip() == "delivered 1, retry 0, expired 0"
    assert clock.sleeps == 0


# -- primero_scheduler -----------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)  # each pass drops stale connections, which a test transaction cannot survive
def test_scheduler_once_reports_each_job_it_ran(sigterm, monkeypatch, settings):
    """One pass prints `job: outcome` for every due job, including the daily audit verification."""
    settings.PRIMERO = {**settings.PRIMERO, "DISPLAY_ID_BACKFILL_MINUTES": 0}
    monkeypatch.setattr(primero_scheduler, "run_alerts", lambda: "raised 0, resolved 0")
    audit.record("admin_viewed", "operator", "synthetic")
    lines = run("primero_scheduler").splitlines()
    assert "scheduler_alerts: raised 0, resolved 0" in lines
    assert "audit_chain_verify: ok, 1 events" in lines


@pytest.mark.django_db(transaction=True)
def test_scheduler_reports_a_broken_audit_chain_and_records_it(sigterm, monkeypatch):
    """A tampered chain is reported by event ID, stored as the job's last result and opens the alert."""
    monkeypatch.setattr(primero_scheduler, "run_alerts", lambda: "none")
    tampered = break_chain()
    assert f"audit_chain_verify: broken at event {tampered.pk}" in run("primero_scheduler").splitlines()
    assert JobRun.objects.get(job_name="audit_chain_verify").last_result == f"broken at event {tampered.pk}"
    assert Alert.objects.filter(kind="audit_chain_broken", resolved_at__isnull=True).exists()


def test_scheduler_loop_ticks_on_its_interval_until_sigterm(sigterm, monkeypatch):
    """--loop waits TICK_SECONDS one second at a time between passes and stops promptly on SIGTERM."""
    results = iter([{"scheduler_alerts": "first"}, {"scheduler_alerts": "second"}])
    monkeypatch.setattr(primero_scheduler, "tick", lambda: next(results))
    clock = FakeClock(sigterm, stop_on=primero_scheduler.TICK_SECONDS + 2)
    monkeypatch.setattr(primero_scheduler, "time", clock)
    out = run("primero_scheduler", "--loop").splitlines()
    assert out == ["scheduler_alerts: first", "scheduler_alerts: second"]
    assert clock.sleeps == primero_scheduler.TICK_SECONDS + 2


def test_scheduler_loop_exits_after_the_pass_when_stopped_mid_pass(sigterm, monkeypatch):
    """SIGTERM during a pass ends the loop after it reports, without another wait."""

    def tick():
        sigterm[signal.SIGTERM](signal.SIGTERM, None)
        return {}

    clock = FakeClock(sigterm, stop_on=None)
    monkeypatch.setattr(primero_scheduler, "tick", tick)
    monkeypatch.setattr(primero_scheduler, "time", clock)
    assert run("primero_scheduler", "--loop") == ""
    assert clock.sleeps == 0


# -- primero_check ---------------------------------------------------------------------------


def test_check_audit_reports_an_intact_chain_and_its_length():
    """--audit adds the chain verdict and the number of events checked; a whole chain stays ready."""
    fresh_worker()
    audit.record("admin_viewed", "operator", "synthetic")
    audit.record("admin_viewed", "operator", "synthetic")
    checks = json.loads(run("primero_check", "--audit"))
    assert checks["audit_chain"] == "ok"
    assert checks["audit_events_checked"] == AuditEvent.objects.count() >= 2
    assert "mapping_version" in checks


def test_check_audit_broken_chain_is_not_ready():
    """A tampered audit chain is reported by event ID and makes the readiness check fail."""
    fresh_worker()
    tampered = break_chain()
    out = io.StringIO()
    with pytest.raises(CommandError, match="not ready"):
        call_command("primero_check", "--audit", stdout=out)
    checks = json.loads(out.getvalue())
    assert checks["audit_chain"].startswith(f"broken at event {tampered.pk}: ")


def test_check_without_a_valid_mapping_reports_it_and_skips_drift(settings, monkeypatch):
    """No active mapping: the reason is reported, drift is not attempted and the check is not ready."""
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production", "MAPPING_AUTO_ACTIVATE": False}
    fresh_worker()
    monkeypatch.setattr(
        "primero.mapping.drift.run_check", lambda *a, **k: pytest.fail("drift must not run without a mapping")
    )
    out = io.StringIO()
    with pytest.raises(CommandError, match="not ready"):
        call_command("primero_check", "--all", stdout=out)
    checks = json.loads(out.getvalue())
    assert checks["mapping_error"]
    assert "mapping_version" not in checks
    assert checks["drift"] == "not_checked"
    assert checks["audit_chain"] == "ok"


def test_check_drift_when_primero_is_unreachable_is_not_ready(settings, monkeypatch):
    """A connector failure during --drift is reported by class and error class, and the check fails."""
    from primero.connectors.errors import ConnectFailed

    fresh_worker()

    def unreachable(*_a, **_k):
        raise ConnectFailed("synthetic outage")

    monkeypatch.setattr("primero.mapping.drift.run_check", unreachable)
    out = io.StringIO()
    with pytest.raises(CommandError, match="not ready"):
        call_command("primero_check", "--drift", stdout=out)
    assert json.loads(out.getvalue())["drift"] == "not run: ConnectFailed (transient)"


# -- primero_client_key ----------------------------------------------------------------------


def test_client_key_create_refuses_a_duplicate_name():
    """Creating an existing client is refused (rotate instead) and audits nothing more."""
    run("primero_client_key", "create", "sys-dup", "--by", "ops")
    with pytest.raises(CommandError, match="already exists; use rotate"):
        run("primero_client_key", "create", "sys-dup", "--by", "ops")
    assert ClientCredential.objects.filter(name="sys-dup").count() == 1
    assert AuditEvent.objects.filter(event_type="client_key_created").count() == 1


@pytest.mark.parametrize("display_name", ["x" * 101, "Line\nbreak"])
def test_client_key_create_refuses_a_bad_display_name(display_name):
    """Display names are at most 100 printable characters; a refused create stores nothing."""
    with pytest.raises(CommandError, match="100 printable"):
        run("primero_client_key", "create", "sys-name", "--display-name", display_name)
    assert not ClientCredential.objects.filter(name="sys-name").exists()


def test_client_key_create_with_source_routing_binds_this_environment(settings):
    """--source-routing turns on routing and pins the client to this gateway's environment."""
    run("primero_client_key", "create", "sys-routed", "--source-routing", "--display-name", "Routed system")
    credential = ClientCredential.objects.get(name="sys-routed")
    assert credential.routing_enabled is True
    assert credential.environment == settings.PRIMERO["ENVIRONMENT"]
    assert credential.display_name == "Routed system"


def test_client_key_rotate_replaces_the_key_and_lifts_a_revocation():
    """Rotate issues a new key: the old one no longer matches, a revoked client is active again, and it is audited."""
    first = run("primero_client_key", "create", "sys-rot").splitlines()[-1]
    run("primero_client_key", "revoke", "sys-rot")
    second = run("primero_client_key", "rotate", "sys-rot", "--by", "rotator").splitlines()[-1]
    credential = ClientCredential.objects.get(name="sys-rot")
    assert credential.revoked_at is None
    assert not secret_matches(parse_token(first)[1], credential.key_hash)
    prefix, secret = parse_token(second)
    assert prefix == credential.key_prefix and secret_matches(secret, credential.key_hash)
    event = AuditEvent.objects.filter(event_type="client_key_created").latest("id")
    assert (event.actor_id, event.data["reason_code"]) == ("rotator", "rotate")


@pytest.mark.parametrize("action", ["rotate", "revoke"])
def test_client_key_unknown_client_is_refused(action):
    """Rotating or revoking a client that does not exist is a clean command error."""
    with pytest.raises(CommandError, match="no client named 'nobody'"):
        run("primero_client_key", action, "nobody")


def test_client_key_list_shows_state_and_ip_rules_without_secrets():
    """The list gives state and allowed IPs per client, sorted by name, and never the key hash or secret."""
    active = run("primero_client_key", "create", "b-active", "--allowed-ip", "192.0.2.10").splitlines()[-1]
    run("primero_client_key", "create", "a-revoked")
    run("primero_client_key", "revoke", "a-revoked")
    run("primero_client_key", "create", "c-inactive")
    ClientCredential.objects.filter(name="c-inactive").update(is_active=False)
    lines = run("primero_client_key", "list").splitlines()
    assert [line.split("\t")[0] for line in lines] == ["a-revoked", "b-active", "c-inactive"]
    assert "\trevoked\t" in lines[0] and "allowed_ips=any (nginx allow-list)" in lines[0]
    assert "\tactive\t" in lines[1] and "allowed_ips=192.0.2.10" in lines[1]
    assert "\tinactive\t" in lines[2]
    text = "\n".join(lines)
    assert parse_token(active)[1] not in text
    assert all(c.key_hash not in text for c in ClientCredential.objects.all())


# -- primero_rotate_keys ---------------------------------------------------------------------


@pytest.fixture
def held_payload(settings):
    """One held operation encrypted with key 1, then key 2 added in front (the documented rotation order)."""
    from cryptography.fernet import Fernet

    from primero.crypto import payload
    from primero.services.submission import submit_create_referral

    from .factories import create_client_key, referral_body

    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), "rotate-edge-0001", referral_body())
    old = settings.PRIMERO["PAYLOAD_KEYS"]
    new = "2:" + Fernet.generate_key().decode()
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": new + "," + old}
    payload._cipher_for.cache_clear()
    yield new
    payload._cipher_for.cache_clear()


def test_rotate_keys_dry_run_changes_nothing_and_audits_nothing(held_payload):
    """--dry-run reports what would be re-encrypted but leaves every payload on its old key."""
    from primero.models import Operation

    out = run("primero_rotate_keys", "--dry-run")
    assert out.startswith("would re-encrypt 1 payload(s) and 0 callback secret(s); 0 could not be read")
    assert Operation.objects.get().payload_key_id == 1
    assert not AuditEvent.objects.filter(event_type="payload_keys_rotated").exists()


def test_rotate_keys_fails_when_a_payload_key_was_removed_too_early(held_payload, settings):
    """A payload whose key is no longer configured is counted, left alone and makes the command fail."""
    from primero.crypto import payload
    from primero.models import Operation

    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": held_payload}
    payload._cipher_for.cache_clear()
    out = io.StringIO()
    with pytest.raises(CommandError, match="no longer configured"):
        call_command("primero_rotate_keys", "--by", "ops", stdout=out)
    assert "re-encrypted 0 payload(s)" in out.getvalue() and "1 could not be read" in out.getvalue()
    assert Operation.objects.get().payload_key_id == 1


def test_rotate_keys_reports_workbench_samples(settings, admin_client):
    """Encrypted workbench samples are re-encrypted too, and the command says how many."""
    from pathlib import Path

    from cryptography.fernet import Fernet
    from django.urls import reverse

    from primero.crypto import payload
    from primero.mapping import activation
    from primero.models import MappingDraft, SamplePayload
    from primero.services.workbench_samples import read_sample, save_sample

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    admin_client.post(reverse("gateway-workbench"))
    raw = (Path(settings.BASE_DIR) / "docs/examples/create_referral.json").read_bytes()
    save_sample(MappingDraft.objects.get(), "create", raw)
    old = settings.PRIMERO["PAYLOAD_KEYS"]
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": "2:" + Fernet.generate_key().decode() + "," + old}
    payload._cipher_for.cache_clear()
    try:
        out = run("primero_rotate_keys", "--by", "ops")
        sample = SamplePayload.objects.get()
        assert "re-encrypted 1 workbench sample(s)" in out
        assert sample.key_id == 2
        assert read_sample(sample)["case"]["id"] == "900001"
    finally:
        payload._cipher_for.cache_clear()


# -- primero_refset --------------------------------------------------------------------------


@pytest.fixture
def source():
    return ClientCredential.objects.create(name="ref-source", key_prefix="refsrc", key_hash="synthetic")


@pytest.fixture
def reference_policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"reference.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("reference.test", TOKEN_ENV)})
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


def configure(name="categories", root="1", source_name="ref-source", *extra):
    return run(
        "primero_refset",
        "configure",
        "--source",
        source_name,
        "--name",
        name,
        "--root",
        root,
        "--secret-env",
        TOKEN_ENV,
        "--base-url",
        "https://reference.test",
        *extra,
    )


def test_refset_list_prints_every_version_in_order(source):
    """`list` prints source/name and version for each stored set, sorted by source, name and version."""
    rows = parse_rows(CSV, "csv")
    save_version(source.pk, "zeta", rows, "uploaded")
    save_version(source.pk, "alpha", rows, "uploaded")
    save_version(source.pk, "alpha", parse_rows(b"code,label,parent_code\nA,Changed,\n", "csv"), "uploaded")
    assert run("primero_refset", "list").splitlines() == [
        "ref-source/alpha v1",
        "ref-source/alpha v2",
        "ref-source/zeta v1",
    ]


def test_refset_upload_prints_the_version_and_digest(source, tmp_path):
    """An upload stores a version and reports its code count and digest; the same file again is the same version."""
    path = tmp_path / "codes.json"
    path.write_text(json.dumps([{"code": "A", "label": "Parent", "parent_code": ""}]), encoding="utf-8")
    args = ("primero_refset", "upload", "--source", "ref-source", "--name", "codes", "--file", str(path))
    first = run(*args)
    ref = ReferenceSet.objects.get()
    assert first.strip() == f"ref-source/codes v1: 1 codes, {ref.digest}"
    assert run(*args) == first
    assert ref.origin == "uploaded"


def test_refset_upload_refusals_are_command_errors(source, tmp_path):
    """Unknown source, unreadable file and an invalid tree are clean refusals that store nothing."""
    good = tmp_path / "codes.csv"
    good.write_bytes(CSV)
    with pytest.raises(CommandError, match="Unknown source"):
        run("primero_refset", "upload", "--source", "nobody", "--name", "codes", "--file", str(good))
    with pytest.raises(CommandError, match="Could not read the reference file"):
        run("primero_refset", "upload", "--source", "ref-source", "--name", "codes", "--file", str(tmp_path / "no.csv"))
    cyclic = tmp_path / "cyclic.csv"
    cyclic.write_bytes(b"code,label,parent_code\nA,First,B\nB,Second,A\n")
    with pytest.raises(CommandError, match="cycle"):
        run("primero_refset", "upload", "--source", "ref-source", "--name", "codes", "--file", str(cyclic))
    assert not ReferenceSet.objects.exists()


def test_refset_fetch_uses_the_enabled_configured_connection(source, reference_policy, monkeypatch):
    """`fetch` reads through the source's enabled connection of that name and stores a 'fetched' version."""
    configure()
    connection = ReferenceConnection.objects.get()
    seen = {}

    def fake_fetch(source_id, root, *, configured):
        seen.update(source_id=source_id, root=root, configured=configured)
        return parse_rows(CSV, "csv")

    monkeypatch.setattr("primero.management.commands.primero_refset.fetch_tree", fake_fetch)
    out = run("primero_refset", "fetch", "--source", "ref-source", "--name", "categories", "--root", "1")
    assert seen == {"source_id": source.pk, "root": "1", "configured": connection}
    assert out.startswith("ref-source/categories v1: 2 codes, ")
    assert ReferenceSet.objects.get().origin == "fetched"


def test_refset_fetch_refusal_from_the_service_is_a_command_error(source, settings):
    """Without a configured connection the legacy settings must name this source; otherwise the fetch is refused."""
    settings.OPENCHS_REFERENCE = {"source_id": "another", "base_url": "https://reference.test", "token": "synthetic"}
    with pytest.raises(CommandError, match="HTTPS reference connection"):
        run("primero_refset", "fetch", "--source", "ref-source", "--name", "categories", "--root", "1")
    assert not ReferenceSet.objects.exists()


def test_refset_configure_creates_a_connection_and_audits_the_actor(source, reference_policy):
    """`configure` stores an enabled connection with its schedule and audits who configured it."""
    out = configure("categories", "1", "ref-source", "--refresh-minutes", "120", "--by", "ref.admin")
    assert out.strip() == "ref-source/categories: configured"
    connection = ReferenceConnection.objects.get()
    assert (connection.base_url, connection.root, connection.roots) == ("https://reference.test", "1", ["1"])
    assert (connection.secret_env, connection.refresh_minutes, connection.enabled) == (TOKEN_ENV, 120, True)
    event = AuditEvent.objects.get(event_type="reference_connection")
    assert (event.actor_id, event.data["reason_code"]) == ("ref.admin", "configure")


@pytest.mark.parametrize("name", ["bad name", "x" * 81])
def test_refset_configure_refuses_an_invalid_name(source, reference_policy, name):
    """Connection names are slugs of at most 80 characters."""
    with pytest.raises(CommandError, match="Invalid reference set name"):
        configure(name)
    assert not ReferenceConnection.objects.exists()


def test_refset_configure_refuses_a_bad_schedule(source, reference_policy):
    """A refresh interval outside 60 to 10080 minutes is refused before anything is stored."""
    with pytest.raises(CommandError, match="60 to 10080"):
        configure("categories", "1", "ref-source", "--refresh-minutes", "5")
    assert not ReferenceConnection.objects.exists()


def test_refset_configure_cannot_overwrite_an_approved_connection(source, reference_policy):
    """A connection approved through a proposal (it has auth settings) cannot be changed from the CLI."""
    configure()
    ReferenceConnection.objects.update(auth_config={"secret_env": TOKEN_ENV})
    with pytest.raises(CommandError, match="connection proposal"):
        configure("categories", "2")
    assert ReferenceConnection.objects.get().root == "1"
    assert AuditEvent.objects.filter(event_type="reference_connection").count() == 1


def test_refset_disable_turns_off_the_connection_and_resolves_its_alerts(source, reference_policy):
    """`disable` stops refreshes, resolves the drift and configuration alerts and audits the actor."""
    configure()
    connection = ReferenceConnection.objects.get()
    raise_alert("reference_drift", f"reference_drift:{connection.pk}")
    raise_alert("reference_configuration", f"reference_configuration:{connection.pk}")
    out = run("primero_refset", "disable", "--source", "ref-source", "--name", "categories", "--by", "ref.admin")
    assert out.strip() == "ref-source/categories: disabled"
    connection.refresh_from_db()
    assert connection.enabled is False
    assert not Alert.objects.filter(resolved_at__isnull=True).exists()
    event = AuditEvent.objects.filter(event_type="reference_connection").latest("id")
    assert (event.actor_id, event.data["reason_code"]) == ("ref.admin", "disable")


def test_refset_disable_unknown_connection_is_refused(source):
    """Disabling a connection that does not exist is refused and audits nothing."""
    with pytest.raises(CommandError, match="Unknown reference connection"):
        run("primero_refset", "disable", "--source", "ref-source", "--name", "categories")
    assert not AuditEvent.objects.filter(event_type="reference_connection").exists()


def test_refset_configure_unknown_source_is_refused():
    """Configuring a connection for a source that does not exist is refused."""
    with pytest.raises(CommandError, match="Unknown source"):
        configure(source_name="nobody")


# -- primero_sample --------------------------------------------------------------------------

REST_MAPPING = """connector: rest
version: training
profiles:
  standard: {{required: [subject]}}
  emergency: {{required: [subject]}}
case_rules:
  - {{target: subject, source: case.subject, transform: trim, required: true}}
lookups: {{}}
update_types: {{}}
protected_targets: []
never_send: [{never_send}]
retry: {{intervals_minutes: [1]}}
"""


def sample_file(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf8")
    return path


def sample(route_code, path, **options):
    """Run primero_sample and return (report, error message or None)."""
    out = io.StringIO()
    try:
        call_command("primero_sample", route=route_code, file=path, stdout=out, **options)
    except CommandError as exc:
        return (json.loads(out.getvalue()) if out.getvalue() else None), str(exc)
    return json.loads(out.getvalue()), None


@pytest.fixture
def mock_on(settings):
    settings.PRIMERO = {**settings.PRIMERO, "MOCK_ENABLED": True}
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})


@pytest.fixture
def rest_route(settings, mock_on):
    """An OPENCHS-profile route to the local REST mock on *.test, with the mock mapping active."""
    from primero.mapping import activation
    from primero.models import Destination

    from .factories import BASE_REFERRAL
    from .test_rest_connector import proposal
    from .test_source_routing import add_route, add_source

    source, _ = add_source("synthetic")
    destination = Destination.objects.create(**proposal(settings))
    route = add_route(source, BASE_REFERRAL["referral"]["service_code"], destination)
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic", route_id=route.pk)
    return route


@pytest.fixture
def referral_sample(tmp_path):
    import copy

    from .factories import BASE_REFERRAL

    return lambda **referral: sample_file(
        tmp_path / "sample.json",
        {**copy.deepcopy(BASE_REFERRAL), "referral": {**BASE_REFERRAL["referral"], **referral}},
    )


def generic_rest_route(settings, tmp_path, *, never_send="attachments", connection=None):
    """A generic-profile route to the REST mock with a one-field mapping, as in the documented training setup."""
    from primero.mapping import activation
    from primero.models import Destination

    from .test_rest_connector import proposal
    from .test_source_routing import add_route, add_source

    source, _ = add_source("training")
    spec = proposal(settings)
    spec["connection"].update(connection or {})
    route = add_route(source, "training-intake", Destination.objects.create(**spec))
    route.envelope_profile = {"name": "generic"}
    route.save(update_fields=["envelope_profile"])
    mapping = tmp_path / "rest-mapping.yaml"
    mapping.write_text(REST_MAPPING.format(never_send=never_send), encoding="utf8")
    activation.activate(mapping, by="synthetic", route_id=route.pk)
    return route


def generic_sample(path):
    return sample_file(path, json.loads((EXAMPLES / "generic_create.json").read_text(encoding="utf8")))


def test_sample_needs_exactly_one_enabled_route(rest_route, referral_sample, settings):
    """An unknown code, or a code shared by two sources without --source, is refused; --source picks one."""
    from .test_source_routing import add_route, add_source

    path = referral_sample()
    _, error = sample("no-such-route", path, deliver_to_mock=True)
    assert error == "Choose one enabled route. Supply --source if its code is shared."
    other, _ = add_source("synthetic-other")
    add_route(other, rest_route.code, rest_route.destination)
    _, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert error.startswith("Choose one enabled route")
    report, error = sample(rest_route.code, path, source="synthetic", deliver_to_mock=True)
    assert error is None and report["mock_delivery"] == "delivered"


def test_sample_refuses_a_route_without_create_referral(rest_route, referral_sample):
    """A route approved only for updates cannot preview a Create Referral sample."""
    rest_route.operation_types = ["send_update"]
    rest_route.save(update_fields=["operation_types"])
    _, error = sample(rest_route.code, referral_sample(), deliver_to_mock=True)
    assert error == "This route does not accept Create Referral."


def test_sample_refuses_a_destination_that_is_not_a_local_mock(rest_route, referral_sample, settings):
    """With the mock switched off, or a destination URL that cannot be parsed, only an offline preview is allowed."""
    path = referral_sample()
    settings.PRIMERO = {**settings.PRIMERO, "MOCK_ENABLED": False}
    _, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert "not a local mock" in error
    settings.PRIMERO = {**settings.PRIMERO, "MOCK_ENABLED": True}
    destination = rest_route.destination
    destination.connection = {**destination.connection, "base_url": "https://[::1"}
    destination.save(update_fields=["connection"])
    _, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert "not a local mock" in error


def test_sample_unreadable_file_is_refused(rest_route, tmp_path):
    """A missing sample file is a clean refusal."""
    _, error = sample(rest_route.code, tmp_path / "missing.json", deliver_to_mock=True)
    assert error == "Could not read the sample file."


def test_sample_invalid_json_is_a_generic_refusal(rest_route, tmp_path):
    """A sample that is not JSON gets one fixed message and no report."""
    path = tmp_path / "broken.json"
    path.write_bytes(b"{not json")
    report, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert report is None
    assert error == "Check the approved route, mapping and JSON sample."


def test_sample_envelope_issues_outside_data_list_paths_without_values(rest_route, referral_sample):
    """An envelope failure reports paths and codes only when the file is not a git-ignored data file."""
    report, error = sample(rest_route.code, referral_sample(initiated_by=""), deliver_to_mock=True)
    assert error == "Sample validation failed."
    assert report["paths"] == []
    assert any(issue["path"] == "referral.initiated_by" for issue in report["issues"])
    assert all("value" not in issue for issue in report["issues"])


def test_sample_route_mismatch_is_reported(rest_route, referral_sample):
    """A sample whose service code names another route is refused with a route_mismatch issue."""
    report, error = sample(rest_route.code, referral_sample(service_code="other_service"), deliver_to_mock=True)
    assert error == "Sample validation failed."
    assert report["issues"] == [{"path": "referral.service_code", "code": "route_mismatch"}]


def test_sample_failed_mock_delivery_is_reported(rest_route, referral_sample, monkeypatch):
    """A connector failure during mock delivery is reported as failed and the command fails."""
    from primero.connectors.errors import ServerUnavailable

    def unavailable(*_a, **_k):
        raise ServerUnavailable("synthetic")

    monkeypatch.setattr("primero.management.commands.primero_sample.deliver_sample", unavailable)
    report, error = sample(rest_route.code, referral_sample(), deliver_to_mock=True)
    assert report["mock_delivery"] == "failed"
    assert error == "Sample validation or mock delivery failed."


@pytest.fixture
def git_ignored(settings, tmp_path, monkeypatch):
    """A checkout at tmp_path whose data/ is git-ignored, answered by a stand-in for `git check-ignore`."""
    import subprocess

    calls = []

    def check_ignore(args, **kwargs):
        calls.append((args, kwargs["cwd"]))
        return subprocess.CompletedProcess(args, 0 if args[-1].startswith("data/") else 1)

    settings.BASE_DIR = tmp_path
    monkeypatch.setattr("primero.management.commands.primero_sample.subprocess.run", check_ignore)
    return calls


def test_values_are_revealed_only_for_git_ignored_files_under_data(git_ignored, tmp_path):
    """values_allowed asks git only about files under data/, and only a git-ignored answer allows values."""
    from primero.management.commands.primero_sample import values_allowed

    assert values_allowed((tmp_path / "data" / "sample.json").resolve()) is True
    assert git_ignored == [(["git", "check-ignore", "--quiet", "--", "data/sample.json"], tmp_path.resolve())]
    assert values_allowed((tmp_path / "sample.json").resolve()) is False
    assert values_allowed((tmp_path / "data").resolve()) is False
    assert values_allowed((tmp_path.parent / "elsewhere.json").resolve()) is False
    assert len(git_ignored) == 1


def test_values_are_hidden_when_git_cannot_answer(settings, tmp_path, monkeypatch):
    """No git, or git timing out, means values stay hidden."""
    import subprocess

    from primero.management.commands.primero_sample import values_allowed

    settings.BASE_DIR = tmp_path
    path = (tmp_path / "data" / "sample.json").resolve()
    for failure in (FileNotFoundError("git"), subprocess.TimeoutExpired("git", 5)):

        def fail(*_a, error=failure, **_k):
            raise error

        monkeypatch.setattr("primero.management.commands.primero_sample.subprocess.run", fail)
        assert values_allowed(path) is False


def test_sample_in_git_ignored_data_shows_bodies_and_issue_values(git_ignored, rest_route, tmp_path):
    """From a git-ignored data file the report carries the request bodies and the offending values."""
    import copy

    from .factories import BASE_REFERRAL

    body = copy.deepcopy(BASE_REFERRAL)
    path = sample_file(tmp_path / "data" / "sample.json", body)
    report, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert error is None
    assert report["mock_delivery"] == "delivered"
    assert set(report["bodies"]) == {"send"}
    body["referral"]["confirmed_at"] = "not-a-date"
    sample_file(path, body)
    report, error = sample(rest_route.code, path, deliver_to_mock=True)
    assert error == "Sample validation failed."
    assert report["bodies"] == {}
    issue = next(i for i in report["issues"] if i["path"] == "referral.confirmed_at")
    assert issue["value"] == "not-a-date"


def test_generic_sample_envelope_issue_shows_the_alias_value(git_ignored, settings, tmp_path, mock_on):
    """For a generic sample in data/, an issue on source_record_id reports the value the sample sent."""
    route = generic_rest_route(settings, tmp_path)
    path = generic_sample(tmp_path / "data" / "generic.json")
    body = json.loads(path.read_text())
    body["referral"]["source_record_id"] = "x" * 300
    sample_file(path, body)
    report, error = sample(route.code, path, deliver_to_mock=True)
    assert error == "Sample validation failed."
    issue = next(i for i in report["issues"] if i["path"] == "referral.source_record_id")
    assert issue["value"] == "x" * 300


def test_generic_sample_flags_a_protected_rest_id_field(settings, tmp_path, mock_on):
    """A mapping that never sends the destination's ID field cannot deliver: the preview flags it."""
    route = generic_rest_route(settings, tmp_path, never_send="id")
    report, error = sample(route.code, generic_sample(tmp_path / "generic.json"), deliver_to_mock=True)
    assert error == "Sample validation or mock delivery failed."
    assert {"path": "destination.id_field", "code": "protected_rest_field"} in report["issues"]
    assert "mock_delivery" not in report


def test_generic_sample_is_checked_against_the_destination_schema(settings, tmp_path, mock_on):
    """With an approved request schema, a mapped field of the wrong type is reported against the destination."""
    from primero.connectors.rest_schema import extract_document

    contract = extract_document(json.dumps({"subject": 5}).encode(), "sample", {})
    route = generic_rest_route(settings, tmp_path, connection={"request_schema": contract})
    report, error = sample(route.code, generic_sample(tmp_path / "generic.json"), allow_real_dry_run=True)
    assert error == "Sample validation or mock delivery failed."
    assert {"path": "destination.subject", "code": "schema_type"} in report["issues"]


def test_configured_primero_route_must_require_consent(settings, tmp_path, mock_on):
    """A configured Primero route whose profile waives consent is refused before anything is mapped."""
    from primero.models import Destination

    from .test_source_routing import add_route, add_source

    source, _ = add_source("synthetic-primero")
    destination = Destination.objects.create(
        code="primero-mock",
        name="Primero mock",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection={"base_url": "http://localhost/mock-primero/api/v2"},
    )
    route = add_route(source, "training-intake", destination)
    route.envelope_profile = {"name": "generic", "consent": "not_applicable"}
    route.save(update_fields=["envelope_profile"])
    _, error = sample(route.code, generic_sample(tmp_path / "generic.json"), deliver_to_mock=True)
    assert error == "Primero routes require consent."


@pytest.fixture
def legacy_mock_route(settings):
    """A legacy route on the Primero mock, with no mapping activated yet."""
    from primero.services.routes import legacy_route

    from .factories import BASE_REFERRAL
    from .test_source_routing import add_source

    settings.PRIMERO = {
        **settings.PRIMERO,
        "MOCK_ENABLED": True,
        "BASE_URL": "http://localhost/mock-primero/api/v2",
    }
    source, _ = add_source("synthetic-legacy")
    return legacy_route(source, BASE_REFERRAL["referral"]["service_code"])


def test_legacy_sample_needs_an_active_mapping_or_a_draft(legacy_mock_route, referral_sample):
    """A legacy route without an active mapping cannot be previewed unless a draft is named."""
    _, error = sample(legacy_mock_route.code, referral_sample(), deliver_to_mock=True)
    assert error == "Activate the legacy mapping or choose a draft."


def test_legacy_sample_with_a_workbench_draft(legacy_mock_route, referral_sample, admin_client, settings):
    """--draft previews and delivers with a workbench draft; an unknown draft is a generic refusal."""
    from django.urls import reverse

    from primero.mapping import activation
    from primero.models import MappingDraft

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    admin_client.post(reverse("gateway-workbench"))
    draft = MappingDraft.objects.get()
    path = referral_sample()
    report, error = sample(legacy_mock_route.code, path, draft=draft.pk, deliver_to_mock=True)
    assert error is None and report["mock_delivery"] == "delivered"
    assert "bodies" not in report  # the sample is outside data/: field paths only, no values
    assert report["paths"] and all(entry["code"] == "mapped" for entry in report["paths"])
    assert all(entry["path"].startswith(("create_case.data.", "refer.data.")) for entry in report["paths"])
    _, error = sample(legacy_mock_route.code, path, draft=draft.pk + 1000, deliver_to_mock=True)
    assert error == "Check the approved route, mapping and JSON sample."
