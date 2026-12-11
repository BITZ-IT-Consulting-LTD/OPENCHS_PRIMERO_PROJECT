"""Mapping engine: helpline case object -> Primero payloads (System Design Document, section 8.4).

Rules that always hold:
- missing stays missing: no placeholder, default or guessed value is ever produced;
- every problem is reported, so the agent can fix them all at once;
- issues carry the source path and a code, never the value.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from .config import MappingConfig, MappingConfigError
from .transforms import InvalidValue, UnmappedValue, apply_transform, clean_text, note_entry

PATH_SEGMENT = re.compile(r"([A-Za-z0-9_]+)(?:\[(\d+)\])?")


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
    # Required targets (standard profile) still missing on a partial referral: names only, never values.
    partial_missing: list[str] = field(default_factory=list)
    lookup_trace: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


def resolve_path(ctx: dict, path: str):
    """`case.clients[0].contact_sex` -> value, or None when any segment is missing."""
    path = {"referral.source_record_id": "referral.openchs_referral_id", "case.source_case_id": "case.id"}.get(
        path, path
    )
    value = ctx
    for part in path.split("."):
        match = PATH_SEGMENT.fullmatch(part)
        if not match or not isinstance(value, dict):
            return None
        value = value.get(match.group(1))
        if match.group(2) is not None:
            index = int(match.group(2))
            if not isinstance(value, list) or index >= len(value):
                return None
            value = value[index]
    return value


def source_paths(source: str) -> list[str]:
    """A rule source is one path, or alternatives `a|b|c` (section 8.4.1)."""
    return source.split("|")


def resolve_source(ctx: dict, source: str, cfg: MappingConfig) -> tuple[str, object]:
    """The first alternative that holds a value, left to right, and its path.

    Used for levels of one coded value, most specific first (for example the OPENCHS
    category levels `case.cat_id_4|case.cat_id_3|...`). `map_rule` decides which level maps.
    """
    paths = source_paths(source)
    for path in paths:
        value = resolve_path(ctx, path)
        if not is_absent(value, cfg):
            return path, value
    return paths[0], None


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
    if condition == "not referral.reporter_anonymous":
        return value is False
    truthy = not is_blank(value) and value is not False
    return not truthy if negate else truthy


# Child identity targets: once a Ministry user may have edited them, only `complete_partial`
# (fill when empty, never overwrite) may touch them. Extended by every profile's required targets.
IDENTITY_TARGETS = frozenset({"name_first", "name_middle", "name_last", "sex", "age", "date_of_birth", "estimated"})


def identity_targets(cfg: MappingConfig) -> frozenset[str]:
    required = {t for profile in cfg.profiles.values() for t in profile.get("required", [])}
    about_child = {r.target for r in cfg.case_rules if r.target and r.source.startswith("case.clients[0].")}
    return IDENTITY_TARGETS | (required & about_child)


def profile_required(cfg: MappingConfig, referral: dict) -> set[str]:
    """Required targets for this referral. A partial referral uses `profiles.partial`, or the emergency
    profile when the mapping has no partial profile (never fewer fields than that)."""
    if referral.get("partial"):
        profile = cfg.profiles.get("partial") or cfg.profiles.get("emergency")
        return set((profile or {}).get("required", []))
    return cfg.required_targets(bool(referral.get("emergency")))


FALLBACK_CODE = "*"  # a lookup row that takes every code the table has no approved row for


def map_rule(ctx: dict, rule, cfg: MappingConfig, lookup_trace: list[dict] | None = None) -> tuple[str, object]:
    """Map one rule's source; returns (path, value), value None when the source is absent.

    For a source with alternatives (`a|b|c`, most specific first), the most specific level
    with an approved row wins, so a sub-category nobody mapped takes its parent's row. When no
    level maps and the lookup table has an approved fallback row (`"*"`), that row is used.
    Otherwise UnmappedValue is raised for the most specific level present (section 8.4.1).
    """
    present = []
    for path in source_paths(rule.source):
        raw = resolve_path(ctx, path)
        if not is_absent(raw, cfg):
            present.append((path, raw))
    if not present:
        return source_paths(rule.source)[0], None
    name, _, table = rule.transform.partition(":")
    if name in ("lookup", "multi_lookup") and table in cfg.lookup_options:
        path, raw = present[0]
        if lookup_trace is not None:
            from .hierarchy import resolve

            values = raw if name == "multi_lookup" and isinstance(raw, list) else [raw]
            for value in values:
                code = clean_text(str(value)).strip() if value is not None else ""
                if code:
                    resolved = resolve(cfg, table, code)
                    lookup_trace.append({"path": path, "table": table, "origin": resolved.origin})
        return path, apply_transform(rule.transform, raw, cfg)
    for path, raw in present:
        try:
            return path, apply_transform(rule.transform, raw, cfg)
        except UnmappedValue:
            continue
    name, _, table = rule.transform.partition(":")
    fallback = cfg.lookups.get(table, {}).get(FALLBACK_CODE) if name in ("lookup", "multi_lookup") else None
    if fallback and fallback.get("approved"):
        if lookup_trace is not None:
            lookup_trace.append({"path": present[0][0], "table": table, "origin": "fallback"})
        value = fallback["primero_id"]
        return present[0][0], [value] if name == "multi_lookup" else value
    raise UnmappedValue(present[0][0])


def build_create(
    body: dict, cfg: MappingConfig, referral_ref: str, *, trace: bool = False, rest: bool = False
) -> MappingResult:
    lookup_trace = [] if trace else None
    referral = body["referral"]
    ctx = {"referral": referral, "case": body["case"]}
    required = profile_required(cfg, referral)
    case_data: dict = {} if rest else {"module_id": cfg.module_id}
    issues: list[Issue] = []
    sources: dict[str, str] = {}

    for rule in cfg.case_rules:
        if rule.target:
            sources.setdefault(rule.target, rule.source)
        if rule.when and not condition_holds(rule.when, ctx):
            continue
        path, raw = resolve_source(ctx, rule.source, cfg)
        if is_absent(raw, cfg):
            continue
        if not rule.target:
            issues.append(Issue(path, "config_missing_target"))
            continue
        try:
            path, value = map_rule(ctx, rule, cfg, lookup_trace)
        except UnmappedValue:
            issues.append(Issue(path, "unmapped_value"))
            continue
        except InvalidValue as exc:
            issues.append(Issue(path, exc.code))
            continue
        if not is_blank(value):
            case_data[rule.target] = value

    if rest:
        if consent := referral.get("consent"):
            issues += consent_issues(consent, "referral.consent")
    elif referral.get("consent"):
        issues += _consent(referral, cfg, case_data)
    else:
        issues.append(Issue("referral.consent", "required"))
    issues += _age_dob_issues(case_data, {t: source_paths(src)[-1] for t, src in sources.items()})

    reported = {issue.path for issue in issues}
    rule_required = {rule.target for rule in cfg.case_rules if rule.required and rule.target}
    if referral.get("partial"):
        rule_required = set()  # the partial profile is the relaxed minimum
    for target in sorted(required | rule_required):
        paths = source_paths(sources.get(target, target))
        if target not in case_data and not reported.intersection(paths):
            # Nothing sent: name the least specific alternative, the minimum the caller must send.
            issues.append(Issue(paths[-1], "required"))
            reported.add(paths[-1])
    partial_missing = []
    if referral.get("partial"):
        partial_missing = sorted(t for t in cfg.required_targets(False) if t not in case_data)

    _enforce_never_send(case_data, cfg)
    subform_ids = {
        key: [row["unique_id"] for row in rows]
        for key, rows in case_data.items()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "unique_id" in rows[0]
    }
    service = cfg.services.get(referral["service_code"])
    if not rest and (not service or not service["active"]):
        issues.append(Issue("referral.service_code", "service_inactive"))
    bundle = {
        "case": {"data": case_data},
        "referral": {
            "data": build_referral_part(referral, service, referral_ref, cfg)
            if not rest and service and referral.get("consent")
            else None
        },
        "readback_fields": ["case_id_display"],
    }
    if rest:
        bundle = {"body": case_data}
        if not case_data and not issues:
            issues.append(Issue("case", "required"))
    return MappingResult(
        payload_bundle=bundle,
        issues=issues,
        subform_ids=subform_ids,
        partial_missing=partial_missing,
        lookup_trace=lookup_trace or [],
    )


def _age_dob_issues(data: dict, sources: dict[str, str]) -> list[Issue]:
    """Age and date of birth that disagree by more than a year are not guessed between: refused.

    Both come from the helpline record; if they contradict each other one of them is wrong and
    only the agent knows which (the code names the age field, never the values).
    """
    age, dob = data.get("age"), data.get("date_of_birth")
    if not isinstance(age, int) or not isinstance(dob, str):
        return []
    try:
        born = date.fromisoformat(dob)
    except ValueError:
        return []
    today = date.today()
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if abs(years - age) > 1:
        return [Issue(sources.get("age", "age"), "age_dob_mismatch")]
    return []


def build_referral_part(referral: dict, service: dict, referral_ref: str, cfg: MappingConfig) -> dict:
    return {
        "transitioned_to": service["transitioned_to"],
        "service": service["service_type"],
        "notes": cfg.referral["notes_template"].format(referral_ref=referral_ref),
        # Sent as true only for a vital-interests basis; never when consent was given.
        "consent_overridden": referral["consent"]["lawful_basis"] == "vital_interests"
        and referral["consent"]["status"] != "given",
    }


def consent_issues(consent: dict, prefix: str, *, on_update: bool = False) -> list[Issue]:
    """Consent and lawful-basis combinations (v2.9 7.3). Field codes, never values."""
    status, basis = consent["status"], consent["lawful_basis"]
    issues = []
    if basis == "consent" and status != "given" and not on_update:
        issues.append(Issue(f"{prefix}.status", "consent_not_given"))
    if basis == "vital_interests":
        if status == "given":
            # Vital interests is for when consent is not given; a given consent has basis consent.
            issues.append(Issue(f"{prefix}.lawful_basis", "vital_interests_requires_no_consent"))
        if is_blank(consent.get("supervisor_authorised_by")):
            issues.append(Issue(f"{prefix}.supervisor_authorised_by", "required"))
    if status == "given" and basis != "consent":
        issues.append(Issue(f"{prefix}.lawful_basis", "consent_requires_basis_consent"))
    return list(dict.fromkeys(issues))


def _consent(referral: dict, cfg: MappingConfig, case_data: dict) -> list[Issue]:
    """Consent and lawful basis (section 8.4.3). Applied in code, not configurable."""
    consent = referral["consent"]
    given = consent["status"] == "given"
    case_data[cfg.consent["services_target"]] = given
    case_data[cfg.consent["disclosure_target"]] = given
    case_data[cfg.consent["basis_target"]] = [consent["lawful_basis"]]
    return consent_issues(consent, "referral.consent")


def _enforce_never_send(case_data: dict, cfg: MappingConfig) -> None:
    """Defensive check on the final payload; the loader already rejects such rules."""
    leaked = (set(case_data) & cfg.never_send) | (set(case_data) & cfg.protected_targets)
    if leaked:
        raise MappingConfigError([f"payload would contain denied field(s): {sorted(leaked)}"])


def _update_consent(consent: dict | None) -> list[Issue]:
    """Consent stated on an update (section 8.6): withdrawn or declined consent stops the update.

    Only a vital-interests basis with a named supervisor can override it, as on create.
    """
    if not consent:
        return []
    issues = consent_issues(consent, "consent", on_update=True)
    if consent.get("status") not in ("withdrawn", "declined"):
        return issues
    if consent.get("lawful_basis") == "vital_interests" and not is_blank(consent.get("supervisor_authorised_by")):
        return issues
    return issues + [Issue("consent.status", "consent_withdrawn")]


def build_update(body: dict, cfg: MappingConfig, *, trace: bool = False, rest: bool = False) -> MappingResult:
    """Map a Send Update request to a PATCH payload (section 8.6).

    Only fields that an approved case rule maps may be sent. Rules that depend on the
    referral envelope (`referral.*` sources or `when` conditions) and the reference
    field are not applicable to updates. Protected and never-send fields are refused
    by name. New note rows get gateway-issued `unique_id`s so a repeated PATCH merges.
    """
    lookup_trace = [] if trace else None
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
        if rule.target
        and all(path.startswith("case.") for path in source_paths(rule.source))
        and not rule.when
        and rule.target != cfg.reference_target
    ]
    allowed = {path.split(".")[1].split("[")[0] for rule in rules for path in source_paths(rule.source)}
    denied = cfg.never_send | cfg.protected_targets
    for key in sorted(case):
        if key in denied:
            issues.append(Issue(f"case.{key}", "protected_field"))
        elif not rest and key not in allowed:
            issues.append(Issue(f"case.{key}", "not_updatable"))

    data: dict = {}
    identity = identity_targets(cfg)
    fill_only = update["type"] == "complete_partial"
    for rule in rules:
        path, raw = resolve_source(ctx, rule.source, cfg)
        if is_absent(raw, cfg):
            continue
        if rule.target in identity and not fill_only:
            # A Ministry user may have edited identity fields: only complete_partial may fill them.
            issues.append(Issue(path, "complete_partial_only"))
            continue
        try:
            path, value = map_rule(ctx, rule, cfg, lookup_trace)
        except UnmappedValue:
            issues.append(Issue(path, "unmapped_value"))
            continue
        except InvalidValue as exc:
            issues.append(Issue(path, exc.code))
            continue
        if not is_blank(value):
            data[rule.target] = value

    issues += _age_dob_issues(data, {rule.target: source_paths(rule.source)[0] for rule in rules})

    if not rest and update["type"] == "correction" and not is_blank(update.get("reason")):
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
    bundle = {
        "patch": {"data": data},
        "readback_fields": sorted(data),
        # The executor sets these only while empty in Primero (fill, never overwrite).
        "complete_partial_only": sorted(set(data) & identity) if fill_only else [],
    }
    if rest:
        bundle = {"body": data, "complete_partial_only": bundle["complete_partial_only"]}
    return MappingResult(
        payload_bundle=bundle,
        issues=list(dict.fromkeys(issues)),
        subform_ids=subform_ids,
        lookup_trace=lookup_trace or [],
    )
