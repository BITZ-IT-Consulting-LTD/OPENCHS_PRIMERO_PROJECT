"""REST discovery takes approved request metadata from local files."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from primero.connectors.rest import RestConfig, RestConnector
from primero.connectors.rest_schema import (
    MAX_DOCUMENT_BYTES,
    RestSchema,
    SchemaError,
    extract_document,
    validate_contract,
)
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


def schema_with(**properties):
    return json.dumps({"type": "object", "properties": properties}).encode()


def field(*types, required=False, read_only=False, **extra):
    return {"types": list(types), "required": required, "read_only": read_only, **extra}


@pytest.mark.parametrize(
    ("blob", "message"),
    [
        (b"", "up to 128 KiB"),
        (b"[]", "JSON object"),
        (b"\xff\xfe not text", "valid JSON or YAML"),
        (b'{"type":"object","properties":{"a":{"type":"number","enum":[NaN]}}}', "finite JSON values"),
        (b"base: &b {type: string}\nproperties:\n  a: *b\n", "aliases are not supported"),
        (schema_with(a={}), "explicit JSON type"),
        (schema_with(a={"type": ["string", "date"]}), "explicit JSON type"),
        (schema_with(a={"type": "string", "enum": []}), "at most 100 choices"),
        (schema_with(a={"type": "string", "enum": [str(i) for i in range(101)]}), "at most 100 choices"),
        (schema_with(a={"type": "string", "enum": [{"nested": 1}]}), "short scalar"),
        (schema_with(a={"type": "string", "enum": ["x" * 161]}), "short scalar"),
        (schema_with(a={"type": "string", "enum": ["line\nbreak"]}), "short scalar"),
        (b"type: object\nproperties:\n  a: {type: number, enum: [.inf]}\n", "short scalar"),
        (b'{"type":"array","properties":{"a":{"type":"string"}}}', "request object"),
        (b'{"properties":{"a":{"type":"string"}},"oneOf":[]}', "request object"),
        (b'{"properties":{"a":{"type":"string"}},"required":"a"}', "declared in properties"),
        (b'{"properties":{"a":{"type":"string"}},"required":["b"]}', "declared in properties"),
        (b'{"properties":{}}', "1 to 200 top-level field names"),
        (schema_with(**{"first-name": {"type": "string"}}), "1 to 200 top-level field names"),
    ],
    ids=[
        "empty",
        "not-an-object",
        "not-utf8",
        "nan",
        "yaml-alias",
        "untyped",
        "unknown-type",
        "empty-enum",
        "long-enum",
        "object-choice",
        "long-choice",
        "control-choice",
        "infinite-choice",
        "array-request",
        "composed-request",
        "required-not-list",
        "required-undeclared",
        "no-properties",
        "bad-name",
    ],
)
def test_json_schema_refusals_use_fixed_messages(blob, message):
    """Each unsupported JSON Schema construct is refused with a fixed form message that never echoes the file."""
    with pytest.raises(SchemaError, match=message) as refused:
        extract_document(blob, "jsonschema", {})
    assert "line\nbreak" not in str(refused.value)


def test_json_schema_keeps_nullable_types_and_scalar_choices():
    """`nullable` adds the null type once, and scalar choices of every JSON kind are kept in order."""
    choices = [None, True, 1, 1.5, "", "ok"]
    blob = schema_with(
        note={"type": "string", "nullable": True},
        either={"type": ["string", "null"], "nullable": True},
        pick={"type": ["string", "number", "boolean", "null"], "enum": choices},
    )
    fields = extract_document(blob, "jsonschema", {})["create"]["fields"]
    assert fields["note"]["types"] == ["string", "null"]
    assert fields["either"]["types"] == ["string", "null"]
    assert fields["pick"]["enum"] == choices


def openapi(paths, version="3.1.0"):
    return json.dumps({"openapi": version, "paths": paths}).encode()


def write_operation(*names):
    schema = {"type": "object", "properties": {name: {"type": "string"} for name in names}}
    return {"requestBody": {"content": {"application/json": {"schema": schema}}}}


def test_openapi_reads_only_configured_operations():
    """Only operations with a configured path are extracted; the update method defaults to PATCH."""
    spec = openapi(
        {"/records": {"post": write_operation("subject")}, "/records/{id}": {"patch": write_operation("note")}}
    )
    assert set(extract_document(spec, "openapi", {"create_path": "/records"})) == {"create"}
    both = extract_document(spec, "openapi", {"create_path": "/records", "update_path": "/records/{remote_id}"})
    assert set(both["update"]["fields"]) == {"note"}


@pytest.mark.parametrize(
    ("blob", "connection", "message"),
    [
        (openapi({}, version="2.0"), {"create_path": "/records"}, "OpenAPI 3"),
        (
            openapi({"/records/{id}": {"put": write_operation("a")}, "/records/{key}": {"put": write_operation("b")}}),
            {"create_path": "/records/{remote_id}", "create_method": "PUT"},
            "unambiguously",
        ),
        (openapi({"/other": {"post": write_operation("a")}}), {"create_path": "/records"}, "unambiguously"),
        (openapi({"/records": {"get": write_operation("a")}}), {"create_path": "/records"}, "JSON object"),
    ],
    ids=["swagger-2", "ambiguous-path", "missing-path", "missing-method"],
)
def test_openapi_refuses_documents_that_do_not_describe_the_writes(blob, connection, message):
    """An OpenAPI document must be version 3 and describe each configured write exactly once."""
    with pytest.raises(SchemaError, match=message):
        extract_document(blob, "openapi", connection)


def test_unknown_schema_format_is_refused():
    """Only JSON Schema, OpenAPI and synthetic samples are accepted formats."""
    with pytest.raises(SchemaError, match="JSON Schema, OpenAPI or synthetic sample"):
        extract_document(b'{"a": 1}', "xml", {})


VALID_SHAPE = {"closed": False, "fields": {"subject": field("string")}}


@pytest.mark.parametrize(
    ("contract", "message"),
    [
        ([], "request schema metadata"),
        ({"update": VALID_SHAPE}, "request schema metadata"),
        ({"create": VALID_SHAPE, "delete": VALID_SHAPE}, "request schema metadata"),
        ({"create": {"fields": VALID_SHAPE["fields"]}}, "request schema metadata"),
        ({"create": {**VALID_SHAPE, "closed": 0}}, "request schema metadata"),
        ({"create": {"closed": False, "fields": {"a": {**field("string"), "example": "x"}}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": field()}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": field("date")}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": {**field("string"), "required": 1}}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": {**field("string"), "read_only": None}}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": field("string", enum=[])}}}, "property metadata"),
        ({"create": {"closed": False, "fields": {"a": field("string", enum=[["x"]])}}}, "property metadata"),
        (
            {
                "create": {
                    "closed": False,
                    "fields": {f"f{i}": field("string", enum=[f"c{j:08}" for j in range(100)]) for i in range(200)},
                }
            },
            "exceeds 128 KiB",
        ),
    ],
    ids=[
        "not-a-dict",
        "no-create",
        "extra-operation",
        "no-closed-flag",
        "closed-not-bool",
        "extra-key",
        "no-types",
        "unknown-type",
        "required-not-bool",
        "read-only-not-bool",
        "empty-enum",
        "list-choice",
        "oversized",
    ],
)
def test_stored_contract_is_revalidated(contract, message):
    """Approved metadata is checked again before use, so a tampered or oversized contract is refused."""
    with pytest.raises(SchemaError, match=message):
        validate_contract(contract)


def test_schema_issues_on_closed_contract_and_generated_id():
    """A closed contract refuses unknown fields, and on create must accept the generated ID as a writable string."""
    closed = {"create": {"closed": True, "fields": {"subject": field("string")}}}
    assert RestSchema(closed, "id").issues("create", {"subject": "x", "extra": 1}) == [
        ("extra", "schema_unknown_field"),
        ("id", "schema_unknown_field"),
    ]
    for generated, code in [
        (field("string", read_only=True), "schema_read_only"),
        (field("integer"), "schema_type"),
        (field("string", enum=["fixed"]), "schema_type"),
    ]:
        contract = {"create": {"closed": True, "fields": {"subject": field("string"), "id": generated}}}
        assert RestSchema(contract, "id").issues("create", {"subject": "x"}) == [("id", code)]
    open_contract = {"create": {"closed": False, "fields": {"subject": field("string")}}}
    assert RestSchema(open_contract, "id").issues("create", {"subject": "x", "extra": 1}) == []
    assert RestSchema(open_contract, "id").issues("update", {"anything": 1}) == []


@pytest.mark.parametrize(
    ("types", "value", "ok"),
    [
        (["integer"], 2.0, True),
        (["integer"], 2.5, False),
        (["number"], 3, True),
        (["integer"], True, False),
        (["number"], 2.0, True),
        (["string", "null"], None, True),
    ],
)
def test_schema_type_check_treats_whole_floats_as_integers(types, value, ok):
    """A whole float is an integer, an int is a number, and a boolean is never a number."""
    schema = RestSchema({"create": {"closed": False, "fields": {"a": field(*types)}}}, "id")
    assert (("a", "schema_type") not in schema.issues("create", {"a": value})) is ok


def test_schema_enum_compares_kind_as_well_as_value():
    """True does not match the choice 1, while 1.0 does: choices compare numbers by value but not booleans."""
    schema = RestSchema({"create": {"closed": False, "fields": {"a": field("integer", "boolean", enum=[1])}}}, "id")
    assert schema.issues("create", {"a": True}) == [("a", "schema_enum")]
    assert schema.issues("create", {"a": 1.0}) == []


def test_schema_fields_options_and_stamp():
    """Fields merge across operations, options intersect where declared, and the stamp tracks every input."""
    contract = {
        "create": {
            "closed": False,
            "fields": {
                "sex": field("string", enum=["female", "male", " padded"]),
                "level": field("integer", enum=[1, 2]),
                "note": field("string", "null"),
                "status": field("string", read_only=True),
            },
        },
        "update": {
            "closed": False,
            "fields": {
                "sex": field("string", enum=["female", "other"]),
                "note": field("string", required=True),
                "level": field("integer"),
            },
        },
    }
    schema = RestSchema(contract, "id")
    assert schema.fields == {
        "sex": {"type": "select_box", "required": False},
        "level": {"type": "numeric_field", "required": False},
        "note": {"type": "text_field", "required": True},
    }
    assert schema.options("sex") == {"female": "female"}
    assert schema.options("level") == {}
    assert schema.options("note") is None
    assert schema.options("status") is None
    stamp = schema.stamp("mapping-hash")
    assert stamp == RestSchema(contract, "id").stamp("mapping-hash")
    assert stamp != schema.stamp("other-hash")
    assert stamp != RestSchema(contract, "record_id").stamp("mapping-hash")
