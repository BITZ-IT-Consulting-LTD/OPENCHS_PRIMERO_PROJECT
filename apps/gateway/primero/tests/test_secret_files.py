"""Secrets from `NAME` or `NAME_FILE` (Docker/Kubernetes secrets, vault-agent files); synthetic values only."""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.core.checks import Error

from gateway import settings as gateway_settings
from gateway.secret_store import (
    MAX_SECRET_BYTES,
    SecretError,
    problem_with,
    read_optional,
    read_or_empty,
    read_secret,
    source_of,
)
from primero import checks
from primero.connectors import errors
from primero.connectors.auth import (
    OutboundAuth,
    OutboundAuthConfig,
    certificate_pair,
    env_status,
    missing_env,
)
from primero.connectors.primero.client.auth import settings_credential_source
from primero.connectors.primero.config import PrimeroConfig

GATEWAY_DIR = Path(__file__).resolve().parents[2]
VALUE = "synthetic-secret-value-123"  # not a real credential


@pytest.fixture
def secret_file(tmp_path):
    def write(content, name="secret"):
        path = tmp_path / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return str(path)

    return write


# -- the reader -----------------------------------------------------------------------


def test_direct_variable_is_used():
    assert read_secret("X", environ={"X": VALUE}) == VALUE
    assert source_of("X", {"X": VALUE}) == "env"


def test_file_variable_is_used(secret_file):
    environ = {"X_FILE": secret_file(VALUE)}
    assert read_secret("X", environ=environ) == VALUE
    assert source_of("X", environ) == "file"


def test_unset_gives_default_and_none():
    assert read_secret("X", "fallback", environ={}) == "fallback"
    assert read_optional("X", {}) is None
    assert read_optional("X", {"X": "", "X_FILE": ""}) is None  # empty entries of a .env template are "not set"
    assert source_of("X", {}) == "none"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (VALUE + "\n", VALUE),
        (VALUE + "\r\n", VALUE),
        (VALUE + "\n\n", VALUE + "\n"),  # exactly one newline is removed
        (VALUE, VALUE),
        (" " + VALUE + " ", " " + VALUE + " "),  # nothing else is trimmed
        ("", ""),
        ("\n", ""),
    ],
)
def test_one_trailing_newline_is_stripped(secret_file, content, expected):
    assert read_secret("X", environ={"X_FILE": secret_file(content)}) == expected


def test_empty_file_is_an_empty_value_not_unset(secret_file):
    """An emptied file is how a secret is revoked, so it must not fall back to a default."""
    assert read_optional("X", {"X_FILE": secret_file("")}) == ""
    assert read_secret("X", "default", {"X_FILE": secret_file("")}) == ""


def test_both_forms_set_is_an_error_naming_the_variable_only(secret_file):
    environ = {"X": VALUE, "X_FILE": secret_file("other-value-456")}
    with pytest.raises(SecretError) as caught:
        read_secret("X", environ=environ)
    assert "X" in str(caught.value) and "X_FILE" in str(caught.value)
    assert VALUE not in str(caught.value) and "other-value-456" not in str(caught.value)


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(SecretError) as caught:
        read_secret("X", environ={"X_FILE": str(tmp_path / "absent")})
    assert "X_FILE" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_directory_oversized_and_binary_files_are_errors(tmp_path, secret_file):
    for environ in (
        {"X_FILE": str(tmp_path)},
        {"X_FILE": secret_file(b"a" * (MAX_SECRET_BYTES + 1))},
        {"X_FILE": secret_file(b"\xff\xfe\x00\x80")},
    ):
        with pytest.raises(SecretError):
            read_secret("X", environ=environ)


def test_problem_with_and_read_or_empty_never_raise(secret_file, caplog, monkeypatch):
    monkeypatch.setenv("TEST_BOTH", VALUE)
    monkeypatch.setenv("TEST_BOTH_FILE", secret_file(VALUE))
    with caplog.at_level(logging.DEBUG):
        assert read_or_empty("TEST_BOTH") == ""
    assert "TEST_BOTH" in problem_with("TEST_BOTH")
    assert problem_with("TEST_UNSET_ANYWHERE") == ""
    assert VALUE not in caplog.text


# -- settings --------------------------------------------------------------------------

SETTINGS_PROBE = (
    "import json, gateway.settings as s;"
    "print(json.dumps([s.SECRET_KEY, s.DATABASES['default']['PASSWORD'], s.PRIMERO['USERNAME'],"
    " s.PRIMERO['PASSWORD'], s.PRIMERO['BEARER_TOKEN'], s.PRIMERO['IDP_CLIENT_SECRET'], s.PRIMERO['PAYLOAD_KEYS'],"
    " s.PRIMERO['UUID_NAMESPACE'], s.PRIMERO['ALERT_WEBHOOK_SECRET'], s.PRIMERO['METRICS_TOKEN'],"
    " s.EMAIL_HOST_PASSWORD, s.SECRET_PROBLEMS]))"
)
SETTINGS_SECRETS = [
    "SECRET_KEY",
    "DB_PASSWORD",
    "PRIMERO_USERNAME",
    "PRIMERO_PASSWORD",
    "PRIMERO_BEARER_TOKEN",
    "PRIMERO_IDP_CLIENT_SECRET",
    "PRIMERO_PAYLOAD_KEYS",
    "PRIMERO_UUID_NAMESPACE",
    "PRIMERO_ALERT_WEBHOOK_SECRET",
    "PRIMERO_METRICS_TOKEN",
    "EMAIL_HOST_PASSWORD",
]


def _load_settings(extra):
    """Import gateway.settings in a clean process with `extra` as the only secret variables."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PRIMERO_", "DB_")) and k != "SECRET_KEY"}
    env.update({"DEBUG": "True", "DJANGO_SETTINGS_MODULE": "gateway.settings", **extra})
    return subprocess.run(
        [sys.executable, "-c", SETTINGS_PROBE], cwd=GATEWAY_DIR, env=env, capture_output=True, text=True, timeout=60
    )


def test_every_settings_secret_can_come_from_a_file(secret_file):
    files = {f"{name}_FILE": secret_file(f"value-of-{name}\n", name) for name in SETTINGS_SECRETS}
    done = _load_settings(files)
    assert done.returncode == 0, done.stderr
    loaded = json.loads(done.stdout)
    assert loaded[:-1] == [f"value-of-{name}" for name in SETTINGS_SECRETS]
    assert loaded[-1] == {}


def test_settings_record_conflicts_and_unreadable_files_without_values(secret_file, tmp_path):
    done = _load_settings(
        {
            "PRIMERO_PASSWORD": VALUE,
            "PRIMERO_PASSWORD_FILE": secret_file("another-value-789"),
            "PRIMERO_USERNAME_FILE": str(tmp_path / "absent"),
        }
    )
    assert done.returncode == 0, done.stderr
    problems = json.loads(done.stdout)[-1]
    assert set(problems) == {"PRIMERO_PASSWORD", "PRIMERO_USERNAME"}
    assert VALUE not in done.stdout and "another-value-789" not in done.stdout


def test_django_secret_key_conflict_stops_startup_naming_the_variable(secret_file):
    done = _load_settings({"SECRET_KEY": VALUE, "SECRET_KEY_FILE": secret_file(VALUE)})
    assert done.returncode != 0
    assert "SECRET_KEY" in done.stderr
    assert VALUE not in done.stderr and VALUE not in done.stdout


def test_settings_secret_helper_records_the_problem(monkeypatch, secret_file):
    monkeypatch.setattr(gateway_settings, "SECRET_PROBLEMS", {})
    monkeypatch.setenv("TEST_HELPER", VALUE)
    monkeypatch.setenv("TEST_HELPER_FILE", secret_file(VALUE))
    assert gateway_settings.secret("TEST_HELPER", "dflt") == "dflt"
    assert set(gateway_settings.SECRET_PROBLEMS) == {"TEST_HELPER"}
    assert VALUE not in gateway_settings.SECRET_PROBLEMS["TEST_HELPER"]


def test_system_check_reports_secret_problems(settings):
    settings.SECRET_PROBLEMS = {"PRIMERO_PASSWORD": "PRIMERO_PASSWORD: both PRIMERO_PASSWORD and ... are set"}
    found = checks.secret_sources(None)
    assert [type(e) for e in found] == [Error]
    assert found[0].id == "primero.E015" and "PRIMERO_PASSWORD" in found[0].msg
    settings.SECRET_PROBLEMS = {}
    assert checks.secret_sources(None) == []


def test_outbound_secret_problems_are_system_check_errors(monkeypatch, secret_file):
    monkeypatch.setenv("TEST_OUT", VALUE)
    monkeypatch.setenv("TEST_OUT_FILE", secret_file(VALUE))
    found = checks._secret_problems(["TEST_OUT", "TEST_OUT_UNSET"])
    assert [e.id for e in found] == ["primero.E015"]
    assert "TEST_OUT" in found[0].msg and VALUE not in found[0].msg


def test_django_check_runs_secret_sources_in_every_environment(settings):
    settings.SECRET_PROBLEMS = {"X": "X: broken"}
    from django.core.checks import run_checks

    assert any(e.id == "primero.E015" for e in run_checks())


# -- Primero and outbound credentials -------------------------------------------------


def test_settings_credential_source_reads_files_and_falls_back_to_settings(monkeypatch, secret_file):
    conf = {"USERNAME": "from-settings", "PASSWORD": "stale", "BEARER_TOKEN": "", "IDP_CLIENT_SECRET": "s-old"}
    monkeypatch.setenv("PRIMERO_PASSWORD_FILE", secret_file("fresh\n"))
    for name in ("PRIMERO_USERNAME", "PRIMERO_BEARER_TOKEN", "PRIMERO_IDP_CLIENT_SECRET", "PRIMERO_IDP_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + "_FILE", raising=False)
    values = settings_credential_source(conf)()
    assert values["PASSWORD"] == "fresh"  # from the file
    assert values["USERNAME"] == "from-settings"  # no external source: the configured value stays
    assert values["IDP_CLIENT_SECRET"] == "s-old"


def test_primero_destination_names_resolve_to_files(monkeypatch, secret_file):
    monkeypatch.setenv("DEST_USER_FILE", secret_file("svc-user\n", "u"))
    monkeypatch.setenv("DEST_PASS_FILE", secret_file("svc-pass\n", "p"))
    config = PrimeroConfig(base_url="https://primero.example.test", username_env="DEST_USER", secret_env="DEST_PASS")
    assert config.missing_secrets() == []
    assert config.credential_source()() == {"USERNAME": "svc-user", "PASSWORD": "svc-pass"}
    bearer = PrimeroConfig(base_url="https://primero.example.test", auth_mode="bearer", secret_env="DEST_PASS")
    assert bearer.credential_source()() == {"BEARER_TOKEN": "svc-pass"}
    idp = PrimeroConfig(
        base_url="https://primero.example.test",
        auth_mode="idp",
        client_id_env="DEST_USER",
        client_secret_env="DEST_PASS",
    )
    assert idp.credential_source()() == {"IDP_CLIENT_ID": "svc-user", "IDP_CLIENT_SECRET": "svc-pass"}


def test_primero_destination_conflict_is_a_missing_secret_not_a_value(monkeypatch, secret_file):
    monkeypatch.setenv("DEST_PASS", VALUE)
    monkeypatch.setenv("DEST_PASS_FILE", secret_file(VALUE))
    monkeypatch.setenv("DEST_USER", "u")
    config = PrimeroConfig(base_url="https://primero.example.test", username_env="DEST_USER", secret_env="DEST_PASS")
    assert config.missing_secrets() == ["DEST_PASS"]
    with pytest.raises(errors.AuthError) as caught:
        config._current_values()
    assert caught.value.reason == "destination_secret_missing" and VALUE not in str(caught.value)


def _outbound(mode, monkeypatch, secret_file, **names):
    for env_name, value in names.items():
        monkeypatch.delenv(env_name, raising=False)
        monkeypatch.setenv(env_name + "_FILE", secret_file(value + "\n", env_name))
    config = OutboundAuthConfig(
        auth_mode=mode,
        secret_env="OUT_SECRET",
        username_env="OUT_USER" if mode in ("basic", "oauth") else "",
        token_url="https://issuer.example.test/token" if mode == "oauth" else "",
    )
    monkeypatch.setattr("primero.connectors.auth.validate_origin", lambda url, **kw: url)
    return OutboundAuth(config, lambda *a, **k: {"access_token": "tok", "expires_in": 600})


@pytest.mark.parametrize("mode", ["bearer", "api_key", "basic", "hmac", "oauth"])
def test_outbound_modes_accept_file_secrets(mode, monkeypatch, secret_file):
    auth = _outbound(mode, monkeypatch, secret_file, OUT_SECRET="file-secret", OUT_USER="file-user")
    headers, basic = auth.request(b"{}")
    sent = json.dumps([headers, basic])
    if mode == "bearer":
        assert headers == {"Authorization": "Bearer file-secret"}
    elif mode == "api_key":
        assert headers == {"X-API-Key": "file-secret"}
    elif mode == "basic":
        assert basic == ("file-user", "file-secret")
    elif mode == "hmac":
        assert "X-Gateway-Signature" in headers and "file-secret" not in sent
    else:
        assert headers == {"Authorization": "Bearer tok"}


def test_outbound_conflict_and_missing_file_are_destination_secret_missing(monkeypatch, secret_file, tmp_path, caplog):
    monkeypatch.setenv("OUT_SECRET", VALUE)
    monkeypatch.setenv("OUT_SECRET_FILE", secret_file(VALUE))
    auth = OutboundAuth(OutboundAuthConfig(auth_mode="bearer", secret_env="OUT_SECRET"), None)
    with caplog.at_level(logging.DEBUG), pytest.raises(errors.AuthError) as caught:
        auth.request()
    assert caught.value.reason == "destination_secret_missing"
    assert VALUE not in str(caught.value) and VALUE not in caplog.text
    assert "OUT_SECRET" in caplog.text  # the name is logged, the value is not
    monkeypatch.delenv("OUT_SECRET")
    monkeypatch.setenv("OUT_SECRET_FILE", str(tmp_path / "absent"))
    with pytest.raises(errors.AuthError):
        auth.request()


def test_env_name_indirection_still_works_with_plain_variables(monkeypatch):
    monkeypatch.setenv("OUT_SECRET", "plain-secret")
    auth = OutboundAuth(OutboundAuthConfig(auth_mode="bearer", secret_env="OUT_SECRET"), None)
    assert auth.request()[0] == {"Authorization": "Bearer plain-secret"}


def test_status_and_missing_helpers_understand_files(monkeypatch, secret_file):
    monkeypatch.setenv("S_FILE_ONLY_FILE", secret_file("v", "a"))
    monkeypatch.setenv("S_EMPTY_FILE", secret_file("", "b"))
    monkeypatch.setenv("S_BOTH", "v")
    monkeypatch.setenv("S_BOTH_FILE", secret_file("v", "c"))
    monkeypatch.delenv("S_NONE", raising=False)
    names = ["S_FILE_ONLY", "S_EMPTY", "S_BOTH", "S_NONE", "lowercase-ignored"]
    assert env_status(names) == [
        ("S_FILE_ONLY", "set"),
        ("S_EMPTY", "not set"),
        ("S_BOTH", "invalid"),
        ("S_NONE", "not set"),
    ]
    assert missing_env(names[:4]) == ["S_EMPTY", "S_BOTH", "S_NONE"]


def test_client_certificate_paths_can_come_from_files(monkeypatch, secret_file, tmp_path):
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x")
    key.write_text("x")
    monkeypatch.delenv("TLS_CERT", raising=False)
    monkeypatch.delenv("TLS_KEY", raising=False)
    monkeypatch.setenv("TLS_CERT_FILE", secret_file(str(cert) + "\n", "cert-path"))
    monkeypatch.setenv("TLS_KEY_FILE", secret_file(str(key) + "\n", "key-path"))
    assert certificate_pair("TLS_CERT", "TLS_KEY") == (str(cert), str(key))


def test_no_secret_reaches_repr_or_logs_in_the_reader(secret_file, caplog):
    with caplog.at_level(logging.DEBUG):
        read_or_empty("TEST_SECRET_NOT_SET")
    assert django_settings.SECRET_KEY not in caplog.text
