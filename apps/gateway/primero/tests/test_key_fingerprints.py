"""Escrow fingerprints (System Design Document, 16.6)."""

import importlib.util
import io
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.core.management import CommandError, call_command

from primero.crypto.fingerprint import fingerprint, namespace_fingerprint, payload_key_fingerprints

NAMESPACE = "00000000-0000-4000-8000-000000000000"


@pytest.fixture
def keys(settings):
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": f"2:{k2},1:{k1}", "UUID_NAMESPACE": NAMESPACE}
    return k1, k2


def run(*args):
    out = io.StringIO()
    call_command("primero_keys", *args, stdout=out)
    return out.getvalue()


def test_fingerprints_are_short_stable_and_do_not_contain_the_key(keys):
    k1, k2 = keys
    text = run("fingerprint")
    assert k1 not in text and k2 not in text
    assert f"payload_key:2 {fingerprint(k2)}" in text and f"payload_key:1 {fingerprint(k1)}" in text
    assert f"uuid_namespace {namespace_fingerprint(NAMESPACE)}" in text
    assert len(fingerprint(k1)) == 16


def test_namespace_fingerprint_ignores_case_and_whitespace():
    assert namespace_fingerprint(" " + NAMESPACE.upper() + "\n") == namespace_fingerprint(NAMESPACE)


def test_verify_passes_and_detects_a_difference(keys, tmp_path):
    recorded = tmp_path / "escrow.txt"
    recorded.write_text("# recorded at escrow\n" + run("fingerprint"))
    assert "MISMATCH" not in run("verify", str(recorded))

    recorded.write_text(run("fingerprint").replace("payload_key:1 ", "payload_key:1 0000"))
    with pytest.raises(CommandError):
        run("verify", str(recorded))


def test_verify_detects_a_key_missing_from_the_escrow_list(keys, tmp_path):
    recorded = tmp_path / "escrow.txt"
    recorded.write_text("\n".join(line for line in run("fingerprint").splitlines() if "payload_key:1" not in line))
    with pytest.raises(CommandError):
        run("verify", str(recorded))


def test_standalone_script_matches_the_application(keys):
    path = Path(__file__).resolve().parents[2] / "scripts" / "key_fingerprint.py"
    spec = importlib.util.spec_from_file_location("key_fingerprint", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    k1, _ = keys
    assert module.fingerprint(k1) == payload_key_fingerprints(f"1:{k1}")[1]


def test_malformed_payload_key_is_a_configuration_error_not_a_crash():
    from django.core.exceptions import ImproperlyConfigured

    from primero.crypto.payload import PayloadCipher

    with pytest.raises(ImproperlyConfigured) as exc:
        PayloadCipher.from_setting("1:not-a-fernet-key-value")
    assert "not-a-fernet" not in str(exc.value)


def test_duplicate_payload_key_ids_are_rejected():
    from django.core.exceptions import ImproperlyConfigured

    from primero.crypto.payload import PayloadCipher

    k = Fernet.generate_key().decode()
    with pytest.raises(ImproperlyConfigured):
        PayloadCipher.from_setting(f"1:{k},1:{Fernet.generate_key().decode()}")


def test_system_check_reports_a_malformed_key(settings):
    from primero.crypto.checks import payload_keys_are_valid

    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": "1:short"}
    assert [e.id for e in payload_keys_are_valid(None)] == ["primero.E012"]
    settings.PRIMERO = {**settings.PRIMERO, "PAYLOAD_KEYS": ""}
    assert payload_keys_are_valid(None) == []
