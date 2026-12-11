"""REST discovery takes approved request metadata from local files."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from primero.connectors.rest import RestConfig, RestConnector
from primero.connectors.rest_schema import MAX_DOCUMENT_BYTES, SchemaError, extract_document
from primero.mapping import activation
from primero.models import ConfigChange, Destination, MappingDraft, Operation, Route
from primero.worker.loop import Worker

from .test_rest_connector import MockRest, proposal
from .test_source_routing import add_source, submit

JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "subject": {"type": "string", "example": "synthetic field value"},
        "sex": {"type": "string", "enum": ["female", "male"]},
        "status": {"type": "string", "readOnly": True},
        "attachments": {"type": "array"},
    },
    "required": ["subject", "id", "status"],
}


@pytest.fixture
def policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


def test_openapi_discovers_the_configured_create_and_update():
    spec = {
        "openapi": "3.0.3",
        "paths": {
            "/records": {"post": {"requestBody": {"$ref": "#/components/requestBodies/Create"}}},
            "/records/{id}": {
                "patch": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "status_note": {"type": "string"},
                                        "subject": {"type": "string", "enum": ["updated"]},
                                    },
                                    "required": ["status_note"],
                                    "additionalProperties": False,
                                }
                            }
                        }
                    }
                }
            },
        },
        "components": {
            "requestBodies": {
                "Create": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Create"}}}}
            },
            "schemas": {"Create": JSON_SCHEMA},
        },
    }
    contract = extract_document(
        yaml.safe_dump(spec).encode(), "openapi", {"create_path": "/records", "update_path": "/records/{remote_id}"}
    )
    assert contract["update"]["fields"]["status_note"]["required"]
    assert {name for name, field in contract["create"]["fields"].items() if field["required"]} == {
        "subject",
        "id",
        "status",
    }
    assert contract["create"]["fields"]["status"]["read_only"]

    rest = RestConfig(
        "https://destination.test", "/records", update_path="/records/{remote_id}", request_schema=contract
    )
    assert rest.request_schema["update"]["closed"]
    assert "synthetic field value" not in json.dumps(contract)


def test_sample_infers_types_without_storing_values():
    doc = {"title": "Synthetic example", "priority": 5, "active": False, "empty": None}
    result = extract_document(json.dumps(doc).encode(), "sample", {})
    assert result["create"] == {
        "closed": False,
        "fields": {
            "title": {"types": ["string"], "required": False, "read_only": False},
            "priority": {"types": ["integer"], "required": False, "read_only": False},
            "active": {"types": ["boolean"], "required": False, "read_only": False},
        },
    }


@pytest.mark.parametrize(
    "blob",
    [
        b'{"$ref":"https://example.test/schema.json"}',
        b'{"$ref":"#/$defs/loop","$defs":{"loop":{"$ref":"#/$defs/loop"}}}',
        b"properties: &props { subject: { type: string } }\nother: *props",
        b"x" * (MAX_DOCUMENT_BYTES + 1),
        b'{"type":"object","properties":{"field":true}}',
        b'{"properties":{"field":{"$ref":"#/$defs/field","readOnly":true}},' b'"$defs":{"field":{"type":"string"}}}',
        b'{"properties":{"field":{"type":"string","allOf":[{"readOnly":true}]}}}',
    ],
    ids=[
        "external-reference",
        "cyclic-reference",
        "yaml-alias",
        "oversized",
        "invalid-property",
        "constraints-next-to-reference",
        "composed-field",
    ],
)
def test_schema_refuses_unsupported_files(blob):
    with pytest.raises(SchemaError):
        extract_document(blob, "jsonschema", {})


def test_connector_discovers_offline_and_checks_per_operation(policy, monkeypatch):
    schema_file = {"$ref": "#/$defs/request", "$defs": {"request": JSON_SCHEMA}}
    contract = extract_document(json.dumps(schema_file).encode(), "jsonschema", {})

    def no_network(*args, **kwargs):
        pytest.fail("REST discovery attempted a request")

    monkeypatch.setattr("requests.sessions.Session.request", no_network)
    session = RestConnector(RestConfig("https://destination.test", "/records", request_schema=contract), "synthetic")
    schema, _ = session.discover("")
    assert schema.options("sex") == {"female": "female", "male": "male"}
    assert schema.issues("update", {}) == []
    assert schema.issues("create", {"subject": "Synthetic", "sex": "female"}) == []
    assert set(schema.issues("create", {"id": "manual", "subject": 2, "sex": "other", "status": "open"})) == {
        ("id", "reserved_target"),
        ("subject", "schema_type"),
        ("sex", "schema_enum"),
        ("status", "schema_read_only"),
    }
    assert schema.issues("create", {}) == [("subject", "schema_required")]


def submit_proposal(admin, settings, spec, *, code="rest-test"):
    data = {**proposal(settings), "code": code}
    return admin.post(
        reverse("admin:primero_configchange_add"),
        {
            "kind": "destination",
            "proposed": json.dumps(data),
            "_save": "Save",
            "schema_format": "jsonschema",
            "schema_file": SimpleUploadedFile("contract.json", json.dumps(spec).encode(), "application/json"),
        },
    )


def approve_proposal(admin, pk):
    assert (
        admin.post(
            reverse("admin:primero_configchange_changelist"),
            {
                "action": "approve_proposals",
                "_selected_action": str(pk),
                "index": "0",
            },
        ).status_code
        == 302
    )


@pytest.mark.django_db(transaction=True)
def test_admin_discovery_review_and_rest_delivery(admin_client, settings, policy, monkeypatch):
    assert activation.active_pointer() is None
    assert submit_proposal(admin_client, settings, {"$ref": "https://example.test/schema.json"}).status_code == 200
    assert not ConfigChange.objects.exists()

    assert submit_proposal(admin_client, settings, JSON_SCHEMA).status_code == 302
    proposal_obj = ConfigChange.objects.get()
    assert "synthetic field value" not in json.dumps(proposal_obj.proposed)
    assert not Destination.objects.filter(pk="rest-test").exists()
    approve_proposal(admin_client, proposal_obj.pk)
    destination = Destination.objects.get(pk="rest-test")
    source, api = add_source("schema-source")
    route_data = {
        "source": source.name,
        "code": "schema-route",
        "destination": destination.pk,
        "enabled": True,
        "operation_types": ["create_referral"],
        "data_sharing_reference": "Synthetic approval",
    }
    assert (
        admin_client.post(
            reverse("admin:primero_configchange_add"),
            {
                "kind": "route",
                "proposed": json.dumps(route_data),
                "_save": "Save",
            },
        ).status_code
        == 302
    )
    approve_proposal(admin_client, ConfigChange.objects.get(kind="route").pk)
    route = Route.objects.get(source=source, code="schema-route")
    seed_response = admin_client.post(reverse("gateway-workbench"), {"route": str(route.pk)})
    assert seed_response.status_code == 302
    seed = MappingDraft.objects.get(route=route)
    assert "connector: rest" in seed.content
    assert all(field not in seed.content for field in ("module_id:", "services:", "referral:", "consent:"))
    assert activation.active_pointer() is None
    assert (
        admin_client.post(seed_response.url, {"action": "discover", "revision": str(seed.revision)}).status_code == 302
    )
    seed.refresh_from_db()
    assert set(seed.destination_fields) == {"sex", "subject"}

    # Previously activated REST routes can still build drafts from the older mapping format.
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic", route_id=route.pk)
    url = admin_client.post(reverse("gateway-workbench"), {"route": str(route.pk)}).url
    draft = MappingDraft.objects.latest("pk")

    def post(action, **extra):
        draft.refresh_from_db()
        return admin_client.post(url, {"action": action, "revision": str(draft.revision), **extra})

    transport = MockRest()
    transport.timeout_once = False
    fake_http = Mock(side_effect=AssertionError("Only approved metadata may be used in discovery."))
    with monkeypatch.context() as offline:
        offline.setattr("requests.sessions.Session.request", fake_http)
        assert post("discover").status_code == 302
        draft.refresh_from_db()
        assert set(draft.destination_fields) == {"sex", "subject"}
        assert draft.destination_fields["subject"]["required"]
        assert draft.options["sex"] == {"female": "female", "male": "male"}
        assert b"schema_required" in post("dry_run", kind="create").content
        raw = (Path(settings.BASE_DIR) / "docs/examples/create_referral.json").read_text(encoding="utf-8")
        assert post("sample", sample=raw, kind="create", synthetic="yes").status_code == 302
        assert (
            post("field", target="subject", source="case.narrative", transform="trim", confirm="yes").status_code == 302
        )
        preview = post("dry_run", kind="create")
        assert b"schema_required" not in preview.content
        assert b"&quot;subject&quot;" in preview.content
        assert post("submit").status_code == 302

        change = {**JSON_SCHEMA, "required": ["id", "subject", "sex"]}
        assert submit_proposal(admin_client, settings, change).status_code == 302
        approve_proposal(admin_client, ConfigChange.objects.latest("pk").pk)
        assert b"schema changed" in post("approve").content
        assert post("reject", comment="Repeat the checks for the revised contract").status_code == 302
        post("dry_run", kind="create")
        assert post("submit").status_code == 302
        assert post("approve").status_code == 302
        fake_http.assert_not_called()

    response = submit(api, route.code)
    assert response.status_code == 202, response.json()
    op = Operation.objects.get(pk=response.json()["operation_id"])

    def mock_connector(kind="primero", **options):
        from primero.connectors import connector_for

        if kind == "rest":
            return connector_for(kind, session=transport, **options)
        return connector_for(kind, **options)

    monkeypatch.setattr("primero.worker.loop.connector_for", mock_connector)
    assert Worker().tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"
    assert transport.records[str(op.referral.primero_case_uuid)]["subject"] == "Synthetic narrative for testing only."
