"""Primero forms, lookup choices and referral recipients."""

from primero.connectors.errors import PermanentError


def text(value) -> str:
    """Primero sends labels either as a string or as {locale: text}."""
    if isinstance(value, dict):
        return value.get("en") or next((v for v in value.values() if v), "")
    return value or ""


def _options(values) -> dict[str, str]:
    if isinstance(values, dict):  # {locale: [options]}
        values = values.get("en") or next(iter(values.values()), [])
    return {str(v["id"]): text(v.get("display_text")) for v in values or [] if isinstance(v, dict) and "id" in v}


class PrimeroSchema:
    """The case fields of one module and the options each select field offers."""

    def __init__(self, forms: list[dict], lookups: list[dict], locations: list[dict] | None, module_id: str):
        self.fields: dict[str, dict] = {}
        for form in forms:
            if form.get("parent_form", "case") != "case" or module_id not in (form.get("module_ids") or []):
                continue
            for item in form.get("fields") or []:
                self.fields.setdefault(
                    item["name"], {**item, "form": form.get("unique_id"), "nested": bool(form.get("is_nested"))}
                )
        self.lookups = {
            lookup["unique_id"]: _options(lookup.get("values") or lookup.get("lookup_values"))
            for lookup in lookups
            if lookup.get("unique_id")
        }
        self.locations = (
            None
            if locations is None
            else {
                str(loc["code"]): text(loc.get("name") or loc.get("placename"))
                for loc in locations
                if loc.get("code") and not loc.get("disabled")
            }
        )

    def option_source(self, name: str) -> str:
        """Where a field's options come from: `inline`, Primero's option source (such as `lookup <id>`), or empty."""
        item = self.fields.get(name) or {}
        return "inline" if item.get("option_strings_text") else (item.get("option_strings_source") or "")

    def options(self, name: str) -> dict[str, str] | None:
        """Option ID -> label, or None when the options cannot be verified."""
        item = self.fields.get(name)
        if item is None:
            return None
        if item.get("option_strings_text"):
            return _options(item["option_strings_text"])
        source = item.get("option_strings_source") or ""
        if source.startswith("lookup "):
            return self.lookups.get(source.split(" ", 1)[1])
        if source == "Location":
            return self.locations
        return None

    def required_fields(self) -> set[str]:
        """Required fields of the module's case forms, excluding fields on nested (subform) forms."""
        return {name for name, item in self.fields.items() if item.get("required") and not item["nested"]}


def discover_schema(client, module_id: str) -> tuple[PrimeroSchema, list[dict] | None]:
    """Read the configuration endpoints. Optional reads that are refused become 'unverified'."""
    forms = client.get_forms()
    lookups = client.get_lookups()
    locations = _optional(client.get_locations)
    recipients = _optional(client.get_referral_recipients)
    return PrimeroSchema(forms, lookups, locations, module_id), recipients


def _optional(read):
    try:
        return read()
    except PermanentError:  # 403/404: this account or version does not offer it
        return None
