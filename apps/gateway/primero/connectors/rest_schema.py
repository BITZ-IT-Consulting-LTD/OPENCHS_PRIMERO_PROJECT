"""Extract a bounded, offline request-field contract for REST mapping discovery."""

import hashlib
import json
import re
from dataclasses import dataclass, field

import yaml

MAX_DOCUMENT_BYTES = 131_072
MAX_FIELDS = 200
MAX_OPTIONS = 100
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
METHOD_PARAM = re.compile(r"\{[^{}]+\}")
JSON_TYPES = {"string", "integer", "number", "boolean", "object", "array", "null"}
PYTHON_TYPES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    dict: "object",
    list: "array",
    type(None): "null",
}
DISPLAY_TYPES = {
    "integer": "numeric_field",
    "number": "numeric_field",
    "boolean": "tick_box",
    "string": "text_field",
    "object": "object",
    "array": "array",
    "null": "null",
}


class SchemaError(ValueError):
    """Fixed validation messages suitable for the connection proposal form."""


def _object(value):
    if not isinstance(value, dict):
        raise SchemaError("The schema must describe a JSON object.")
    return value


def _reject_constant(_):
    raise SchemaError("Use finite JSON values in the schema document.")


def _read_document(blob):
    if not blob or len(blob) > MAX_DOCUMENT_BYTES:
        raise SchemaError("Choose a schema file of up to 128 KiB.")
    try:
        source = blob.decode("utf-8-sig")
        try:
            data = json.loads(source, parse_constant=_reject_constant)
        except json.JSONDecodeError:
            if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(source)):
                raise SchemaError("YAML aliases are not supported in REST schema uploads.") from None
            data = yaml.safe_load(source)
    except SchemaError:
        raise  # already a specific message (a non-finite constant, a YAML alias); SchemaError is a ValueError
    except (UnicodeError, RecursionError, ValueError, yaml.YAMLError):
        # ValueError covers integers past Python's digit limit, which json and yaml raise unwrapped.
        raise SchemaError("Choose a valid JSON or YAML file.") from None
    return _object(data)


def _resolve(document, node):
    seen = set()
    node = _object(node)
    while "$ref" in node:
        annotations = {
            "$ref",
            "$id",
            "$schema",
            "$defs",
            "$comment",
            "definitions",
            "title",
            "summary",
            "description",
            "example",
            "examples",
            "deprecated",
        }
        if set(node) - annotations:
            raise SchemaError("Put field constraints in the referenced schema.")
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen or len(seen) >= 16:
            raise SchemaError("Use local, non-cyclic schema references.")
        seen.add(ref)
        node = document
        for part in ref[2:].split("/"):
            node = _object(node).get(part.replace("~1", "/").replace("~0", "~"))
        node = _object(node)
    return node


def _openapi_request(document, method, path):
    paths = _object(document.get("paths"))
    shape = METHOD_PARAM.sub("{}", path)
    candidates = [
        item for name, item in paths.items() if isinstance(name, str) and METHOD_PARAM.sub("{}", name) == shape
    ]
    if len(candidates) != 1:
        raise SchemaError("OpenAPI must describe the configured REST write paths unambiguously.")
    operation = _object(_resolve(document, candidates[0]).get(method.lower()))
    body = _resolve(document, operation.get("requestBody"))
    media = _object(_object(body.get("content")).get("application/json"))
    return _resolve(document, media.get("schema"))


def _field_contract(document, node, required):
    spec = _resolve(document, node)
    if any(k in spec for k in ("allOf", "oneOf", "anyOf")):
        raise SchemaError("Declare each request field directly without schema composition.")
    types = spec.get("type")
    types = list(types) if isinstance(types, list) else [types]
    if spec.get("nullable") is True and "null" not in types:
        types.append("null")
    if not types or not all(isinstance(t, str) and t in JSON_TYPES for t in types):
        raise SchemaError("Give each schema property an explicit JSON type.")
    item = {"types": list(dict.fromkeys(types)), "required": required, "read_only": spec.get("readOnly") is True}
    if "enum" in spec:
        values = spec["enum"]
        if not isinstance(values, list) or not values or len(values) > MAX_OPTIONS:
            raise SchemaError("Use at most 100 choices per schema property.")
        if not all(_valid_choice(value) for value in values):
            raise SchemaError("Use short scalar values for schema choices.")
        item["enum"] = values
    return item


def _valid_choice(value):
    if isinstance(value, str):
        return len(value) <= 160 and (not value or value.isprintable())
    if isinstance(value, float):
        return float("-inf") < value < float("inf")
    return value is None or type(value) in (bool, int)


def _object_contract(document, node):
    spec = _resolve(document, node)
    if spec.get("type", "object") != "object" or any(k in spec for k in ("allOf", "oneOf", "anyOf")):
        raise SchemaError("Use a request object with explicitly declared properties.")
    properties = _object(spec.get("properties"))
    required = spec.get("required", [])
    if not isinstance(required, list) or not all(isinstance(name, str) and name in properties for name in required):
        raise SchemaError("Required fields must be declared in properties.")
    _check_names(properties)
    return {
        "fields": {name: _field_contract(document, prop, name in required) for name, prop in properties.items()},
        "closed": spec.get("additionalProperties") is False,
    }


def _check_names(fields):
    if (
        not fields
        or len(fields) > MAX_FIELDS
        or not all(isinstance(name, str) and FIELD_NAME.fullmatch(name) for name in fields)
    ):
        raise SchemaError("Use 1 to 200 top-level field names made from letters, numbers and underscores.")


def extract_document(blob, kind, connection):
    """Return field metadata only. Never retain examples, URLs or whole schema documents."""
    document = _read_document(blob)
    if kind == "sample":
        _check_names(document)
        contract = {
            "create": {
                "closed": False,
                "fields": {
                    name: {"types": [PYTHON_TYPES[type(value)]], "required": False, "read_only": False}
                    for name, value in document.items()
                    if value is not None and type(value) in PYTHON_TYPES
                },
            }
        }
    elif kind == "jsonschema":
        contract = {"create": _object_contract(document, document)}
    elif kind == "openapi":
        if not str(document.get("openapi", "")).startswith("3."):
            raise SchemaError("Use an OpenAPI 3 document.")
        contract = {}
        for operation, default in (("create", "POST"), ("update", "PATCH")):
            path = connection.get(f"{operation}_path")
            method = connection.get(f"{operation}_method", default)
            if path and isinstance(path, str) and isinstance(method, str):
                contract[operation] = _object_contract(document, _openapi_request(document, method, path))
    else:
        raise SchemaError("Choose JSON Schema, OpenAPI or synthetic sample.")
    validate_contract(contract)
    return contract


def validate_contract(contract):
    """Validate the compact representation on proposal approval and before use."""
    if not isinstance(contract, dict) or "create" not in contract or set(contract) - {"create", "update"}:
        raise SchemaError("Provide valid REST request schema metadata.")
    for shape in contract.values():
        if not isinstance(shape, dict) or set(shape) != {"closed", "fields"} or type(shape["closed"]) is not bool:
            raise SchemaError("Provide valid REST request schema metadata.")
        fields = _object(shape["fields"])
        _check_names(fields)
        for prop in fields.values():
            if (
                not isinstance(prop, dict)
                or set(prop) - {"types", "required", "read_only", "enum"}
                or not isinstance(prop.get("types"), list)
                or not prop["types"]
                or len(prop["types"]) > len(JSON_TYPES)
                or not all(isinstance(t, str) and t in JSON_TYPES for t in prop["types"])
                or type(prop.get("required")) is not bool
                or type(prop.get("read_only")) is not bool
                or (
                    "enum" in prop
                    and (
                        not isinstance(prop["enum"], list)
                        or not 0 < len(prop["enum"]) <= MAX_OPTIONS
                        or not all(_valid_choice(i) for i in prop["enum"])
                    )
                )
            ):
                raise SchemaError("Provide valid REST property metadata.")
    if len(json.dumps(contract, ensure_ascii=True)) > MAX_DOCUMENT_BYTES:
        raise SchemaError("REST request schema metadata exceeds 128 KiB.")


@dataclass
class RestSchema:
    """The destination schema of a REST connection, from its approved request contract.

    Read-only fields and the ID field are not mapping targets. A field is required if any operation
    requires it.
    """

    contract: dict
    id_field: str
    fields: dict = field(init=False)

    def __post_init__(self):
        discovered = {}
        for shape in self.contract.values():
            for name, prop in shape["fields"].items():
                if prop["read_only"] or name == self.id_field:
                    continue
                primitive = next((t for t in prop["types"] if t != "null"), "null")
                field_type = "select_box" if self._lookup_choices(prop) else DISPLAY_TYPES[primitive]
                previous = discovered.get(name, {})
                discovered[name] = {"type": field_type, "required": prop["required"] or previous.get("required", False)}
        self.fields = discovered

    @staticmethod
    def _lookup_choices(prop):
        return {v: v for v in prop.get("enum", ()) if isinstance(v, str) and 0 < len(v) <= 128 and v == v.strip()}

    def options(self, name):
        """String choices every operation that declares an enum for `name` accepts; None when none declares one."""
        if name not in self.fields:
            return None
        choices = None
        for shape in self.contract.values():
            prop = shape["fields"].get(name)
            if prop and not prop["read_only"] and "enum" in prop:
                current = self._lookup_choices(prop)
                choices = current if choices is None else {k: v for k, v in choices.items() if k in current}
        return choices

    def stamp(self, mapping_hash):
        """A hash of the mapping hash, ID field and contract; it changes when any of them does."""
        material = json.dumps([mapping_hash, self.id_field, self.contract], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(material.encode()).hexdigest()

    def issues(self, kind, body):
        """(field, code) pairs where `body` breaks the `create` or `update` contract.

        Codes: reserved target, unknown field (closed schemas only), read-only, wrong type, unknown choice and
        missing required field. On create the contract must also accept the generated ID as a writable string.
        """
        shape = self.contract.get(kind)
        if not shape:
            return []
        fields = shape["fields"]
        problems = []
        for name, value in body.items():
            prop = fields.get(name)
            if name == self.id_field:
                problems.append((name, "reserved_target"))
            elif prop is None:
                if shape["closed"]:
                    problems.append((name, "schema_unknown_field"))
            elif prop["read_only"]:
                problems.append((name, "schema_read_only"))
            elif not _matches_type(value, prop["types"]):
                problems.append((name, "schema_type"))
            elif "enum" in prop and not any(_same_choice(value, item) for item in prop["enum"]):
                problems.append((name, "schema_enum"))
        if kind == "create" and self.id_field not in body:
            generated = fields.get(self.id_field)
            if generated is None:
                if shape["closed"]:
                    problems.append((self.id_field, "schema_unknown_field"))
            elif generated["read_only"]:
                problems.append((self.id_field, "schema_read_only"))
            elif "string" not in generated["types"] or "enum" in generated:
                problems.append((self.id_field, "schema_type"))
        problems.extend(
            (name, "schema_required")
            for name, prop in fields.items()
            if prop["required"]
            and not prop["read_only"]
            and name not in body
            and not (kind == "create" and name == self.id_field)
        )
        return problems


def _matches_type(value, types):
    kind = PYTHON_TYPES.get(type(value))
    if kind == "number" and value.is_integer():
        return "integer" in types or "number" in types
    return kind in types or (kind == "integer" and "number" in types)


def _same_choice(value, choice):
    return value == choice and (
        type(value) is type(choice) or (type(value) in (int, float) and type(choice) in (int, float))
    )
