import copy
import io
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from primero.mapping import activation
from primero.models import Destination, Operation, Referral
from primero.services.routes import legacy_route

from .factories import BASE_REFERRAL
from .test_rest_connector import proposal
from .test_source_routing import add_route, add_source


def sample_file(path, body):
    path.write_text(json.dumps(body), encoding="utf8")
    return path


@pytest.mark.django_db
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git to create a checkout")
def test_sample_real_preview_is_offline_and_values_require_gitignored_data(settings, tmp_path, monkeypatch):
    original_base = Path(settings.BASE_DIR)
    sample = json.loads((original_base / "docs/examples/generic_create.json").read_text())
    root = tmp_path / "checkout"
    root.mkdir()
    (root / ".gitignore").write_text("data/\n", encoding="utf8")
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    (root / "data").mkdir()
    ignored = sample_file(root / "data/sample.json", sample)
    external = sample_file(tmp_path / "sample.json", sample)
    settings.BASE_DIR = root
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"partner.example.org"})
    source, _ = add_source("training")
    spec = proposal(settings)
    spec["connection"]["base_url"] = "https://partner.example.org"
    route = add_route(source, "training-intake", Destination.objects.create(**spec))
    route.envelope_profile = {"name": "generic"}
    route.save(update_fields=["envelope_profile"])
    mapping = root / "mapping.yaml"
    mapping.write_text(
        """connector: rest
version: training
profiles:
  standard: {required: [subject]}
  emergency: {required: [subject]}
case_rules:
  - {target: subject, source: case.subject, transform: trim, required: true}
lookups: {}
update_types: {}
protected_targets: []
never_send: [attachments]
retry: {intervals_minutes: [1]}
""",
        encoding="utf8",
    )
    activation.activate(mapping, by="synthetic", route_id=route.pk)
    network = Mock(side_effect=AssertionError("Sample command tried network"))
    monkeypatch.setattr("requests.Session.request", network)
    with pytest.raises(CommandError, match="not a local mock"):
        call_command("primero_sample", route=route.code, file=ignored, deliver_to_mock=True)
    reports = []
    for path in (ignored, external):
        output = io.StringIO()
        call_command("primero_sample", route=route.code, file=path, allow_real_dry_run=True, stdout=output)
        reports.append(json.loads(output.getvalue()))
    assert reports[0]["bodies"]["send"]["subject"] == sample["case"]["subject"]
    assert reports[1] == {
        "paths": [{"path": "send.subject", "code": "mapped"}, {"path": "send.id", "code": "mapped"}],
        "issues": [],
    }

    del sample["case"]["subject"]
    sample_file(external, sample)
    output = io.StringIO()
    with pytest.raises(CommandError, match="Sample validation"):
        call_command("primero_sample", route=route.code, file=external, allow_real_dry_run=True, stdout=output)
    assert {"path": "case.subject", "code": "required"} in json.loads(output.getvalue())["issues"]
    network.assert_not_called()
    assert not Referral.objects.exists()
    assert not Operation.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["primero", "rest"])
def test_sample_delivery_runs_connector_steps_against_local_mock(
    settings, tmp_path, monkeypatch, mock_primero_state, kind
):
    source, _ = add_source("synthetic")
    mapping = settings.PRIMERO["MAPPING_FILE"]
    data = copy.deepcopy(BASE_REFERRAL)
    if kind == "primero":
        settings.PRIMERO = {**settings.PRIMERO, "BASE_URL": "http://localhost/mock-primero/api/v2"}
        route = legacy_route(source, data["referral"]["service_code"])
        activation.activate(mapping, by="synthetic")
    else:
        settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
        route = add_route(source, data["referral"]["service_code"], Destination.objects.create(**proposal(settings)))
        activation.activate(mapping, by="synthetic", route_id=route.pk)
    path = sample_file(tmp_path / "synthetic.json", data)
    output = io.StringIO()
    network = Mock(side_effect=AssertionError("Sample command tried network"))
    monkeypatch.setattr("requests.Session.request", network)
    call_command("primero_sample", route=route.code, file=path, deliver_to_mock=True, stdout=output)
    result = json.loads(output.getvalue())
    assert result["mock_delivery"] == "delivered"
    assert result["issues"] == []
    network.assert_not_called()
    assert not Referral.objects.exists()
    assert not Operation.objects.exists()
