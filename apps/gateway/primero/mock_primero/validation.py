"""Write validation of the fake Primero, mirroring upstream's record parameter handling.

Upstream behaviour reproduced here (v2.16, `record_json_validator_service`, `permitted_field_service`):
- `module_id` must be an existing module, otherwise 422; without it no form field is writable and the
  case saves empty (silently);
- keys the role cannot write, or that do not exist, are silently dropped (no error);
- a select or radio value outside the field's options, a non-integer numeric, a non-boolean tick box and
  a subform `unique_id` that is not a lowercase-hex UUID give 422 with `detail` = JSON pointers;
- a client `id` must be a lowercase-hex UUID.
"""

import re

from . import config_data

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
KNOWN_MODULES = ("primeromodule-cp", "primeromodule-gbv")
ALWAYS_PERMITTED = ("id", "module_id", "case_id_display", "last_updated_at", "enabled")


def writable_fields(module_id: str | None) -> dict[str, dict]:
    """Case fields of the module's forms, by name."""
    fields: dict[str, dict] = {}
    if not module_id:
        return fields
    for form in config_data.FORMS:
        if module_id in form["module_ids"]:
            for item in form["fields"]:
                fields.setdefault(item["name"], item)
    return fields


def _options(item: dict) -> set[str] | None:
    source = item.get("option_strings_source") or ""
    if source.startswith("lookup "):
        lookup_id = source.split(" ", 1)[1]
        for lookup in config_data.lookups():
            if lookup["unique_id"] == lookup_id:
                return {value["id"] for value in lookup["values"]}
    if source == "Location":
        return {loc["code"] for loc in config_data.LOCATIONS}
    return None


def validate(data: dict, module_id: str | None, *, created: bool, dropped: set[str] = frozenset()):
    """Return (clean data, pointers of invalid values). Unknown or unwritable keys are dropped."""
    fields = writable_fields(module_id)
    clean, bad = {}, []
    if created and "id" in data and not (isinstance(data["id"], str) and UUID_RE.match(data["id"])):
        bad.append("/id")
    if "module_id" in data and data["module_id"] not in KNOWN_MODULES:
        bad.append("/module_id")
    for key, value in data.items():
        if key in ALWAYS_PERMITTED:
            clean[key] = value
            continue
        item = fields.get(key)
        if item is None or key in dropped:
            continue  # silently dropped, exactly like upstream
        if not _valid(item, value):
            bad.append(f"/{key}")
            continue
        if item["type"] == "subform" and isinstance(value, list):
            for index, row in enumerate(value):
                uid = row.get("unique_id") if isinstance(row, dict) else None
                if uid is not None and not (isinstance(uid, str) and UUID_RE.match(uid)):
                    bad.append(f"/{key}/{index}/unique_id")
        clean[key] = value
    return clean, bad


def _valid(item: dict, value) -> bool:
    kind = item["type"]
    if value is None:
        return True
    if kind == "numeric_field":  # upstream NUMBER_VALIDATION: a 32-bit integer
        return isinstance(value, int) and not isinstance(value, bool) and -(2**31) <= value <= 2**31 - 1
    if kind == "tick_box":
        return isinstance(value, bool)
    if kind == "subform":
        return isinstance(value, list) and all(isinstance(row, dict) for row in value)
    if kind == "select_box":
        options = _options(item)
        values = value if isinstance(value, list) else [value]
        if item.get("multi_select") and not isinstance(value, list):
            return False
        return options is None or all(v in options for v in values)
    return isinstance(value, str)
