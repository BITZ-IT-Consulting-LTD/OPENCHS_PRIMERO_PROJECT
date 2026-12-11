import io
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from primero.models import ClientCredential, ReferenceSet
from primero.services.openchs_reference import fetch_tree
from primero.services.reference_sets import ReferenceError, parse_rows

CSV = b"code,label,parent_code\nA,Parent,\nB,Child,A\n"


@pytest.mark.parametrize(
    "data",
    [
        b"code,label,parent_code\nA,First,B\nB,Second,A",
        b"code,label,parent_code\nA,First,C",
        b"code,label,parent_code\nA,First,\nA,Again,",
        b"code,label,parent_code\n*,Fallback,",
    ],
)
def test_invalid_trees(data):
    with pytest.raises(ReferenceError):
        parse_rows(data, "csv")


@pytest.mark.django_db
def test_upload_repeat_and_admin_tree(admin_client, tmp_path):
    source = ClientCredential.objects.create(name="example", key_prefix="example", key_hash="synthetic")
    path = tmp_path / "codes.csv"
    path.write_bytes(CSV)
    call_command(
        "primero_refset", "upload", "--source", "example", "--name", "codes", "--file", str(path), stdout=io.StringIO()
    )
    r = admin_client.post(
        reverse("admin:reference_upload"),
        {"source": source.pk, "name": "codes", "file": SimpleUploadedFile("codes.csv", CSV)},
    )
    assert r.status_code == 302
    assert ReferenceSet.objects.count() == 1
    ref = ReferenceSet.objects.get()
    assert ref.items.get(code="B").level == 1
    assert b"Parent" in admin_client.get(r.url).content


def test_fetch_uses_configured_tree_only(settings):
    settings.OPENCHS_REFERENCE = {"source_id": "synthetic", "base_url": "https://test.invalid", "token": "synthetic"}
    docs = [
        {
            "categories": [["1", "", "", "", "", "Root", "Root"]],
            "subcategories": [["2", "", "", "", "", "Child", "", "", "1"]],
        },
        {"subcategories": []},
    ]
    responses = []
    for doc in docs:
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(doc).encode()]
        responses.append(response)
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        get = sessions.return_value.__enter__.return_value.get
        get.side_effect = responses
        assert fetch_tree("synthetic", "1")[1]["parent_code"] == "1"
        assert [c.args[0] for c in get.call_args_list] == [
            "https://test.invalid/categories/1",
            "https://test.invalid/categories/2",
        ]
        assert all(c.kwargs["allow_redirects"] is False for c in get.call_args_list)


def _responses(docs):
    responses = []
    for doc in docs:
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(doc).encode()]
        responses.append(response)
    return responses


def _child(code, parent):
    return [code, "", "", "", "", f"Category {code}", "", "", parent]


def test_fetch_pages_through_children_beyond_the_first_page(settings):
    settings.OPENCHS_REFERENCE = {"source_id": "synthetic", "base_url": "https://test.invalid", "token": "synthetic"}
    docs = [
        {
            "categories": [["1", "", "", "", "", "Root", "Root"]],
            "subcategories": [_child("2", "1"), _child("3", "1")],
            "subcategories_ctx": [["0", "2", "1", "2", "3", "", ""]],
        },
        {"subcategories": [_child("4", "1")]},
        {"subcategories": []},
        {"subcategories": []},
        {"subcategories": []},
    ]
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        get = sessions.return_value.__enter__.return_value.get
        get.side_effect = _responses(docs)
        rows = fetch_tree("synthetic", "1")
        assert sorted(r["code"] for r in rows) == ["1", "2", "3", "4"]
        assert get.call_args_list[1].args[0] == "https://test.invalid/subcategories/?category_id_=1&_o=2&_c=100"


def test_fetch_refuses_a_short_child_listing(settings):
    settings.OPENCHS_REFERENCE = {"source_id": "synthetic", "base_url": "https://test.invalid", "token": "synthetic"}
    docs = [
        {
            "categories": [["1", "", "", "", "", "Root", "Root"]],
            "subcategories": [_child("2", "1")],
            "subcategories_ctx": [["0", "1", "1", "1", "3", "", ""]],
        },
        {"subcategories": []},
    ]
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        sessions.return_value.__enter__.return_value.get.side_effect = _responses(docs)
        with pytest.raises(ReferenceError, match="fewer child rows"):
            fetch_tree("synthetic", "1")


@pytest.mark.django_db
def test_scheduled_refresh_is_source_scoped_and_never_replaces_the_mapping(settings, monkeypatch, tmp_path):
    from pathlib import Path

    import yaml
    from django.db.models.functions import Now

    from primero.management.commands.primero_scheduler import run_due_jobs
    from primero.mapping import activation
    from primero.mapping.config import MappingConfigError
    from primero.models import Alert, Destination, JobRun, ReferenceConnection, Route
    from primero.services.reference_sets import save_version

    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"reference.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("reference.test", "SYNTHETIC_REFERENCE_TOKEN")})
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])
    source = ClientCredential.objects.create(name="reference-source", key_prefix="source-a", key_hash="synthetic")
    other = ClientCredential.objects.create(name="other-source", key_prefix="source-b", key_hash="synthetic")
    original = parse_rows(b"code,label,parent_code\n1,Root,\n362263,Physical abuse,1\n", "csv")
    changed = parse_rows(b"code,label,parent_code\n1,Root,\n2,Other,1\n", "csv")
    save_version(source.pk, "categories", original, "uploaded")
    save_version(other.pk, "categories", changed, "uploaded")
    raw = yaml.safe_load(Path(settings.PRIMERO["MAPPING_FILE"]).read_text(encoding="utf-8"))
    raw["lookup_options"] = {
        "protection_concern": {
            "reference_set": "categories",
            "source": source.name,
            "version": 1,
            "inherit": True,
        }
    }
    mapping = tmp_path / "synthetic.yaml"
    mapping.write_text(yaml.safe_dump(raw), encoding="utf-8")
    destination = Destination.objects.create(code="synthetic", name="Synthetic", connector_type="rest")
    route = Route.objects.create(source=source, code="synthetic", destination=destination, enabled=True)
    other_route = Route.objects.create(source=other, code="synthetic", destination=destination)
    previous = activation.activate(mapping, by="synthetic", route_id=route.pk)
    with pytest.raises(MappingConfigError, match="own source"):
        activation.activate(mapping, by="synthetic", route_id=other_route.pk)

    for client, root in ((source, "1"), (other, "2")):
        call_command(
            "primero_refset",
            "configure",
            "--source",
            client.name,
            "--name",
            "categories",
            "--root",
            root,
            "--secret-env",
            "SYNTHETIC_REFERENCE_TOKEN",
            "--base-url",
            "https://reference.test",
            stdout=io.StringIO(),
        )

    versions = {source.pk: changed, other.pk: changed}

    def mock_fetch(source_id, root, *, configured):
        assert source_id == configured.source_id
        assert root == ("1" if source_id == source.pk else "2")
        return versions[source_id]

    monkeypatch.setattr("primero.services.openchs_reference.fetch_tree", mock_fetch)
    results = run_due_jobs()
    assert run_due_jobs() == {}
    local = ReferenceConnection.objects.get(source=source)
    foreign = ReferenceConnection.objects.get(source=other)
    assert (local.latest.version, foreign.latest.version) == (2, 1)
    assert results[f"reference_refresh:{local.pk}"].endswith("1 mapped codes removed")
    assert not Alert.objects.filter(kind="reference_drift", dedup_key=f"reference_drift:{foreign.pk}").exists()
    assert Alert.objects.filter(kind="reference_drift", resolved_at=None).count() == 1
    assert activation.active_pointer(route.pk)["hash"] == previous["hash"]

    versions[source.pk] = original
    JobRun.objects.filter(job_name=f"reference_refresh:{local.pk}").update(last_started_at=Now() - timedelta(days=2))
    run_due_jobs()
    local.refresh_from_db()
    assert local.latest.version == 1
    assert not Alert.objects.filter(kind="reference_drift", resolved_at=None).exists()
    assert ReferenceSet.objects.filter(source=source).count() == 2
