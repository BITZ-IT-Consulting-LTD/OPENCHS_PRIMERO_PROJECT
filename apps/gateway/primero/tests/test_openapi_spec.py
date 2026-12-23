"""The OpenAPI document (`docs/openapi.yaml`) describes the inbound API as it is built.

The spec is written by hand, so these tests keep it from drifting: it parses and is structurally valid,
every `$ref` resolves, every schema is valid JSON Schema, every example matches its schema, every URL
pattern of the API is documented (and every documented path exists, with the same methods), the error
codes and status values equal the code's own lists, and the shared example is the evidence input file.
"""

import json
import re
import uuid
from pathlib import Path

import pytest
import yaml
from django.conf import settings
from django.urls import resolve, reverse
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from primero.api import urls as api_urls
from primero.api.errors import MESSAGES
from primero.api.serializers import IDEMPOTENCY_KEY
from primero.enums import DISPLAY_STATUS, BusinessStatus, NeedsActionCode, OperationStatus
from primero.services.envelope import OPENCHS_ID_PATTERN

GATEWAY = Path(settings.BASE_DIR)
SPEC_PATH = GATEWAY / "docs" / "openapi.yaml"
PREFIX = "/api/primero/v1"
METHODS = ("get", "post", "put", "patch", "delete")
SPEC_ID = "urn:gateway-openapi"


@pytest.fixture(scope="module")
def spec() -> dict:
    return yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))


def walk(node, path=()):
    """Every (path, value) pair in the document, depth first."""
    yield path, node
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, (*path, key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from walk(value, (*path, i))


def pointer(path) -> str:
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in path)


def resolve_ref(spec: dict, ref: str):
    assert ref.startswith("#/"), f"external reference {ref}"
    node = spec
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def operations(spec: dict):
    for path, item in spec["paths"].items():
        for method in METHODS:
            if method in item:
                yield path, method, item[method]


def route_to_template(route: str) -> str:
    return "/" + re.sub(r"<\w+:(\w+)>", r"{\1}", route)


def api_routes():
    """`(template, route name, converter by parameter)` for each documented URL pattern; the catch-all is skipped."""
    found = []
    for entry in api_urls.urlpatterns:
        route = getattr(entry.pattern, "_route", None)
        if route is None:  # the regular-expression catch-all that answers unknown paths in the error envelope
            continue
        converters = {name: kind for kind, name in re.findall(r"<(\w+):(\w+)>", route)}
        found.append((route_to_template(route), entry.name, converters))
    return found


# -- Structure -------------------------------------------------------------------------------------


def test_the_document_is_an_openapi_31_description_with_its_required_parts(spec):
    assert re.fullmatch(r"3\.1\.\d+", spec["openapi"])
    assert spec["info"]["title"] and spec["info"]["version"]
    assert spec["paths"] and spec["components"]["schemas"] and spec["components"]["securitySchemes"]
    assert spec["servers"][0]["url"].endswith(PREFIX)
    for path in spec["paths"]:
        assert path.startswith("/") and not path.endswith("/")


def test_every_reference_resolves(spec):
    refs = [(p, v) for p, v in walk(spec) if p and p[-1] == "$ref" and isinstance(v, str)]
    assert len(refs) > 50
    for path, ref in refs:
        assert resolve_ref(spec, ref) is not None, f"{pointer(path)} -> {ref}"


def test_every_component_is_used(spec):
    refs = {v for p, v in walk(spec) if p and p[-1] == "$ref"}
    for kind, items in spec["components"].items():
        for name in items:
            if kind == "securitySchemes":
                continue
            assert f"#/components/{kind}/{name}" in refs, f"components/{kind}/{name} is never referenced"


def test_every_schema_is_valid_json_schema(spec):
    for schema in spec["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
    for path, value in walk(spec):
        if path and path[-1] == "schema" and isinstance(value, dict):
            Draft202012Validator.check_schema(value)


def test_operations_are_complete_and_unique(spec):
    ids = []
    for path, method, op in operations(spec):
        where = f"{method.upper()} {path}"
        assert op.get("operationId") and op.get("summary") and op.get("tags"), where
        ids.append(op["operationId"])
        assert any(code.startswith("2") for code in op["responses"]), where
        assert all(isinstance(code, str) for code in op["responses"]), f"{where}: quote the status codes"
        names = set(re.findall(r"{(\w+)}", path))
        declared = {
            (resolve_ref(spec, p["$ref"]) if "$ref" in p else p)["name"]
            for p in [*spec["paths"][path].get("parameters", []), *op.get("parameters", [])]
            if (resolve_ref(spec, p["$ref"]) if "$ref" in p else p)["in"] == "path"
        }
        assert names == declared, f"{where}: path parameters {names} but declared {declared}"
    assert len(ids) == len(set(ids))


def test_authentication_and_idempotency_are_documented_as_built(spec):
    assert spec["security"] == [{"clientKey": []}]
    assert spec["components"]["securitySchemes"]["clientKey"]["scheme"] == "bearer"
    for path, method, op in operations(spec):
        where = f"{method.upper()} {path}"
        if path == "/health":
            assert op["security"] == [], "health needs no key"
        else:
            assert "security" not in op, f"{where} inherits the bearer key"
            assert "401" in op["responses"] and "403" in op["responses"], where
        params = [resolve_ref(spec, p["$ref"]) if "$ref" in p else p for p in op.get("parameters", [])]
        keyed = any(p["name"] == "Idempotency-Key" and p["required"] for p in params)
        assert keyed == (method == "post" and path != "/referrals/validate"), f"{where}: Idempotency-Key"
    parameter = spec["components"]["parameters"]["IdempotencyKey"]["schema"]
    assert parameter["pattern"] == IDEMPOTENCY_KEY.pattern
    assert (parameter["minLength"], parameter["maxLength"]) == (8, 100)


# -- The spec matches the code ---------------------------------------------------------------------


def test_every_url_pattern_is_documented_and_every_documented_path_exists(spec):
    routes = api_routes()
    assert len(routes) >= 9
    assert {template for template, _, _ in routes} == set(spec["paths"])
    assert reverse("primero-health") == f"{PREFIX}/health"

    samples = {"str": "LSR-SAMPLE", "uuid": str(uuid.uuid4())}
    for template, name, converters in routes:
        concrete = template
        for param, kind in converters.items():
            concrete = concrete.replace("{" + param + "}", samples[kind])
        match = resolve(PREFIX + concrete)
        assert match.url_name == name, template
        built = {m for m in METHODS if hasattr(match.func.view_class, m)}
        documented = {m for m in METHODS if m in spec["paths"][template]}
        assert built == documented, f"{template}: built {sorted(built)}, documented {sorted(documented)}"


def test_every_error_code_is_in_the_spec_enum(spec):
    enum = spec["components"]["schemas"]["ErrorCode"]["enum"]
    assert set(MESSAGES) <= set(enum)
    assert set(enum) == set(MESSAGES), "the spec lists a code the gateway never answers with"
    assert len(enum) == len(set(enum))


def test_status_vocabularies_equal_the_code(spec):
    schemas = spec["components"]["schemas"]
    assert set(schemas["OperationStatus"]["enum"]) == set(OperationStatus.values)
    assert set(schemas["DisplayStatus"]["enum"]) == set(DISPLAY_STATUS.values())
    assert set(schemas["BusinessStatus"]["enum"]) == set(BusinessStatus.values)
    assert set(schemas["NeedsActionCode"]["enum"]) == set(NeedsActionCode.values)


def test_the_abr_id_pattern_and_the_error_messages_equal_the_code(spec):
    abr = spec["components"]["schemas"]["ReferralEnvelope"]["properties"]["abr_id"]["description"]
    assert OPENCHS_ID_PATTERN.replace("\\", "") in abr.replace("\\", "")
    for _, value in walk(spec):
        if (
            isinstance(value, dict)
            and set(value) >= {"code", "message", "request_id"}
            and isinstance(value["code"], str)
        ):
            assert value["message"] == MESSAGES[value["code"]], value["code"]


# -- Examples --------------------------------------------------------------------------------------


def media_examples(spec: dict):
    """`(pointer to the media type's schema, example name, example value)` for every media type with examples."""
    for path, value in walk(spec):
        if len(path) >= 2 and path[-2] == "content" and isinstance(value, dict) and "schema" in value:
            schema_path = (*path, "schema")
            if "example" in value:
                yield schema_path, "example", value["example"]
            for name, example in (value.get("examples") or {}).items():
                yield schema_path, name, example["value"]


def test_every_example_matches_its_schema(spec):
    registry = Registry().with_resource(SPEC_ID, Resource.from_contents({"$id": SPEC_ID, **spec}, DRAFT202012))
    checked = 0
    for schema_path, name, example in media_examples(spec):
        validator = Draft202012Validator({"$ref": f"{SPEC_ID}#{pointer(schema_path)}"}, registry=registry)
        errors = sorted(validator.iter_errors(example), key=lambda e: list(e.path))
        assert not errors, f"{pointer(schema_path)} example {name}: {errors[0].message} at {list(errors[0].path)}"
        checked += 1
    assert checked >= 25


def test_the_complete_referral_example_is_the_evidence_input_file(spec):
    body = spec["components"]["requestBodies"]["CreateReferral"]["content"]["application/json"]["examples"]
    for key, name in (
        ("complete", "REF-01_complete.json"),
        ("vital_interests", "CON-02_declined_vital_interests.json"),
    ):
        file = json.loads((GATEWAY / "docs" / "evidence" / "test-data" / name).read_text(encoding="utf-8"))
        assert body[key]["value"] == file, f"{key} example differs from {name}"
    update = spec["paths"]["/referrals/{referral_ref}/consent"]["post"]["requestBody"]["content"]["application/json"]
    consent_file = (
        GATEWAY / "docs" / "evidence" / "test-data" / "CON-03_withdraw_after_referral.consent.json"
    ).read_text(encoding="utf-8")
    assert update["examples"]["withdrawn"]["value"] == json.loads(consent_file)


def test_no_example_carries_a_real_looking_host_or_number(spec):
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert not re.search(r"https?://(?!\{host\})", text), "only the placeholder host belongs in the spec"
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), "no IP address belongs in the spec"
