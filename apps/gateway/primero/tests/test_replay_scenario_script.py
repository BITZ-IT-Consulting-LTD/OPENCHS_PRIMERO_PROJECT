"""The scenario replay script used for Lesotho runs, against a live test gateway with synthetic data."""

import importlib.util
import sys
from pathlib import Path

import pytest

from primero.mock_primero import store
from primero.models import Operation

from .factories import create_client_key

pytestmark = pytest.mark.django_db(transaction=True)

GATEWAY = Path(__file__).resolve().parents[2]
SCRIPT = GATEWAY / "scripts" / "replay_scenario.py"
DATA = GATEWAY / "docs" / "evidence" / "test-data"


@pytest.fixture
def script(live_server, monkeypatch):
    spec = importlib.util.spec_from_file_location("replay_scenario", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("GATEWAY_URL", live_server.url)
    monkeypatch.setenv("GATEWAY_KEY", create_client_key("replay-test"))
    return module


def run(script, monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["replay_scenario.py", *args])
    return script.main()


def test_create_queues_the_scenario_with_a_run_suffix_and_prints_no_content(script, monkeypatch, capsys):
    code = run(script, monkeypatch, "create", str(DATA / "REF-01_complete.json"), "--suffix", "r1", "--wait", "0")
    printed = capsys.readouterr().out
    assert code == 0
    op = Operation.objects.select_related("referral").get()
    assert op.referral.openchs_referral_id == "SYN-REF-01-1-r1" and op.referral.openchs_case_id == "SYN-REF-01-r1"
    assert "HTTP 202" in printed and f"operation_id: {op.pk}" in printed and "queued" in printed
    assert "Test Child Example" not in printed and "Synthetic narrative" not in printed
    assert store.requests_made() == []  # no worker in this test: nothing reached Primero


def test_validate_prints_field_codes_and_sends_nothing(script, monkeypatch, capsys):
    code = run(script, monkeypatch, "validate", str(DATA / "ABR-03_invalid.json"))
    printed = capsys.readouterr().out
    assert code == 0
    assert "valid: False" in printed and "referral.abr_id -> invalid_abr_id" in printed
    assert not Operation.objects.exists()


def test_refused_create_exits_non_zero_with_the_field_codes(script, monkeypatch, capsys):
    assert run(script, monkeypatch, "create", str(DATA / "ABR-03_invalid.json"), "--wait", "0") == 1
    assert "referral.abr_id -> invalid_abr_id" in capsys.readouterr().out


def test_update_needs_a_referral_reference(script, monkeypatch):
    with pytest.raises(SystemExit):
        run(script, monkeypatch, "update", str(DATA / "UPD-01_extra_information.update.json"))
