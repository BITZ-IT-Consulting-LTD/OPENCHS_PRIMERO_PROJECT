"""Mapping engine: helpline case object -> Primero payloads (System Design Document, section 8.4).

Rules that always hold:
- missing stays missing: no placeholder, default or guessed value is ever produced;
- every problem is reported, so the agent can fix them all at once;
- issues carry the source path and a code, never the value.
"""

import re
from dataclasses import dataclass, field

from .config import MappingConfig, MappingConfigError
from .transforms import InvalidValue, UnmappedValue, apply_transform, note_entry

_SEGMENT = re.compile(r"([A-Za-z0-9_]+)(?:\[(\d+)\])?")


@dataclass(frozen=True)
class Issue:
    path: str
    code: str

    def as_dict(self) -> dict:
        return {"path": self.path, "code": self.code}


@dataclass
class MappingResult:
    payload_bundle: dict
    issues: list[Issue] = field(default_factory=list)
    subform_ids: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.issues


def resolve_path(ctx: dict, path: str):
    """`case.clients[0].contact_sex` -> value, or None when any segment is missing."""
    value = ctx
    for part in path.split("."):
        match = _SEGMENT.fullmatch(part)
        if not match or not isinstance(value, dict):
            return None
        value = value.get(match.group(1))
        if match.group(2) is not None:
            index = int(match.group(2))
            if not isinstance(value, list) or index >= len(value):
                return None
            value = value[index]
    return value


def is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


def is_absent(value, cfg: MappingConfig) -> bool:
    """Blank, or a value the calling system uses for "not recorded" (mapping `unset_values`).

    OPENCHS stores 0 in unset ID, age and date-of-birth fields. Read as data, that would
    become age 0 or a birth date of 1 January 1970, so it is treated as absent instead.
    """
    return is_blank(value) or (not isinstance(value, bool) and str(value).strip() in cfg.unset_values)


def condition_holds(condition: str, ctx: dict) -> bool:
    negate = condition.startswith("not ")
    value = resolve_path(ctx, condition.removeprefix("not "))
    truthy = not is_blank(value) and value is not False
    return not truthy if negate else truthy


def build_create(body: dict, cfg: MappingConfig, referral_ref: str) -> MappingResult:
    referral = body["referral"]
    ctx = {"referral": referral, "case": body["case"]}
    required = cfg.required_targets(bool(referral.get("emergency")))
    case_data: dict = {"module_id": cfg.module_id}
    issues: list[Issue] = []
    sources: dict[str, str] = {}

    for rule in cfg.case_rules:
        if rule.target:
            sources.setdefault(rule.target, rule.source)
        if rule.when and not condition_holds(rule.when, ctx):
            continue
        raw = resolve_path(ctx, rule.source)
        if is_absent(raw, cfg):
            continue
        if not rule.target:
            issues.append(Issue(rule.source, "config_missing_target"))
            continue
        try:
            value = apply_transform(rule.transform, raw, cfg)
        except UnmappedValue:
            issues.append(Issue(rule.source, "unmapped_value"))
            continue
        except InvalidValue as exc:
            issues.append(Issue(rule.source, exc.code))
            continue
        if not is_blank(value):
            case_data[rule.target] = value

    issues += _consent(referral, cfg, case_data)

    reported = {issue.path for issue in issues}
    rule_required = {rule.target for rule in cfg.case_rules if rule.required and rule.target}
    for target in sorted(required | rule_required):
        source = sources.get(target, target)
        if target not in case_data and source not in reported:
            issues.append(Issue(source, "required"))
            reported.add(source)

    _enforce_never_send(case_data, cfg)
    subform_ids = {
        key: [row["unique_id"] for row in rows]
        for key, rows in case_data.items()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "unique_id" in rows[0]
    }
    service = cfg.services.get(referral["service_code"])
    if not service or not service["active"]:
        issues.append(Issue("referral.service_code", "service_inactive"))
    bundle = {
        "case": {"data": case_data},
        "referral": {"data": build_referral_part(referral, service, referral_ref, cfg) if service else None},
        "readback_fields": ["case_id_display"],
    }
    return MappingResult(payload_bundle=bundle, issues=issues, subform_ids=subform_ids)


def build_referral_part(referral: dict, service: dict, referral_ref: str, cfg: MappingConfig) -> dict:
    return {
        "transitioned_to": service["transitioned_to"],
        "service": service["service_type"],
        "notes": cfg.referral["notes_template"].format(referral_ref=referral_ref),
        "consent_overridden": referral["consent"]["lawful_basis"] == "vital_interests",
    }


def _consent(referral: dict, cfg: MappingConfig, case_data: dict) -> list[Issue]:
    """Consent and lawful basis (section 8.4.3). Applied in code, not configurable."""
    consent = referral["consent"]
    basis = consent["lawful_basis"]
    issues = []
    if basis == "consent" and consent["status"] != "given":
        issues.append(Issue("referral.consent.status", "consent_not_given"))
    if basis == "vital_interests" and is_blank(consent.get("supervisor_authorised_by")):
        issues.append(Issue("referral.consent.supervisor_authorised_by", "required"))
    given = consent["status"] == "given"
    case_data[cfg.consent["services_target"]] = given
    case_data[cfg.consent["disclosure_target"]] = given
    case_data[cfg.consent["basis_target"]] = [basis]
    return issues


def _enforce_never_send(case_data: dict, cfg: MappingConfig) -> None:
    """Defensive check on the final payload; the loader already rejects such rules."""
    leaked = (set(case_data) & cfg.never_send) | (set(case_data) & cfg.protected_targets)
    if leaked:
        raise MappingConfigError([f"payload would contain denied field(s): {sorted(leaked)}"])


def _update_consent(consent: dict | None) -> list[Issue]:
    """Consent stated on an update (section 8.6): withdrawn or declined consent stops the update.

    Only a vital-interests basis with a named supervisor can override it, as on create.
    """
    if not consent or consent.get("status") not in ("withdrawn", "declined"):
        return []
    if consent.get("lawful_basis") == "vital_interests" and not is_blank(consent.get("supervisor_authorised_by")):
        return []
    return [Issue("consent.status", "consent_withdrawn")]


def build_update(body: dict, cfg: MappingConfig) -> MappingResult:
    """Map a Send Update request to a PATCH payload (section 8.6).

    Only fields that an approved case rule maps may be sent. Rules that depend on the
    referral envelope (`referral.*` sources or `when` conditions) and the reference
    field are not applicable to updates. Protected and never-send fields are refused
    by name. New note rows get gateway-issued `unique_id`s so a repeated PATCH merges.
    """
    update, case = body["update"], body["case"]
    ctx = {"case": case}
    issues: list[Issue] = _update_consent(body.get("consent"))

    type_cfg = cfg.update_types.get(update["type"])
    if not type_cfg or not type_cfg["enabled"]:
        issues.append(Issue("update.type", "disabled"))
    elif update["type"] == "re_referral":
        issues.append(Issue("update.type", "not_supported"))
    elif type_cfg.get("requires_reason") and is_blank(update.get("reason")):
        issues.append(Issue("update.reason", "required"))

    rules = [
        rule
        for rule in cfg.case_rules
        if rule.target and rule.source.startswith("case.") and not rule.when and rule.target != cfg.reference_target
    ]
    allowed = {rule.source.split(".")[1].split("[")[0] for rule in rules}
    denied = cfg.never_send | cfg.protected_targets
    for key in sorted(case):
        if key in denied:
            issues.append(Issue(f"case.{key}", "protected_field"))
        elif key not in allowed:
            issues.append(Issue(f"case.{key}", "not_updatable"))

    data: dict = {}
    for rule in rules:
        raw = resolve_path(ctx, rule.source)
        if is_absent(raw, cfg):
            continue
        try:
            value = apply_transform(rule.transform, raw, cfg)
        except UnmappedValue:
            issues.append(Issue(rule.source, "unmapped_value"))
            continue
        except InvalidValue as exc:
            issues.append(Issue(rule.source, exc.code))
            continue
        if not is_blank(value):
            data[rule.target] = value

    if update["type"] == "correction" and not is_blank(update.get("reason")):
        notes_target = next((r.target for r in rules if r.transform.startswith("note_entry")), None)
        if notes_target is None:
            issues.append(Issue("update.reason", "config_missing_target"))
        else:
            data.setdefault(notes_target, []).extend(note_entry(update["reason"], "Correction", cfg))

    if not data and not issues:
        issues.append(Issue("case", "required"))
    _enforce_never_send(data, cfg)
    subform_ids = {
        key: [row["unique_id"] for row in rows]
        for key, rows in data.items()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "unique_id" in rows[0]
    }
    bundle = {"patch": {"data": data}, "readback_fields": sorted(data)}
    return MappingResult(payload_bundle=bundle, issues=issues, subform_ids=subform_ids)
