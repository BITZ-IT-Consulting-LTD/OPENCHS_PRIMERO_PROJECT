"""Discover and edit rules without offering protected targets."""

import re
from difflib import SequenceMatcher

from primero.mapping.config import MappingConfigError
from primero.mapping.transforms import TRANSFORMS, parse_transform

from .workbench_samples import sample_paths


def discover_fields(cfg, schema):
    denied = cfg.protected_targets | cfg.never_send | {"module_id", "id"}
    return {
        name: {"type": field.get("type", ""), "required": bool(field.get("required"))}
        for name, field in schema.fields.items()
        if not field.get("nested") and name.split(".")[0] not in denied
    }


def normal_name(label):
    return re.sub(r"[^a-z0-9]", "", label.lower())


def score(a, b):
    return round(100 * SequenceMatcher(None, normal_name(a), normal_name(b)).ratio())


def current_rules(cfg):
    return {r.target: r for r in cfg.case_rules if r.target}


def field_grid(draft, cfg):
    rules = current_rules(cfg)
    rows = []
    for target, field in sorted(draft.destination_fields.items()):
        rule = rules.get(target)
        transform, argument = parse_transform(rule.transform) if rule else ("trim", None)
        uses_table = transform in ("lookup", "multi_lookup")
        rows.append(
            {
                "target": target,
                **field,
                "rule": rule,
                "transform": transform,
                "table": argument if uses_table else "",
                "argument": "" if uses_table else argument,
            }
        )
    return rows


def compatible(kind, types):
    allowed = {
        "text_field": {"string"},
        "textarea": {"string"},
        "numeric_field": {"number"},
        "tick_box": {"boolean"},
        "select_box": {"string", "number"},
        "date_field": {"string", "number"},
    }
    return bool(allowed.get(kind, set()) & types)


def field_suggestions(draft, cfg, paths):
    results = []
    for field in field_grid(draft, cfg):
        if field["rule"]:
            continue
        target = field["target"]
        candidates = [
            (score(target, path.rsplit(".", 1)[-1]), path)
            for path, types in paths.items()
            if path.startswith(("case.", "referral.")) and compatible(field["type"], types)
        ]
        if candidates:
            confidence, path = max(candidates)
            if confidence >= 75:
                results.append({"table": "", "source_code": target, "target": path, "score": confidence})
    return results


def edit_rule(draft, cfg, content, data):
    target = data.get("target")
    if target not in draft.destination_fields or target.split(".")[0] in cfg.protected_targets | cfg.never_send | {
        "id",
        "module_id",
    }:
        raise MappingConfigError(["Choose a discovered, editable destination field."])
    paths = data.get("source", "").split("|")
    known = sample_paths(draft)
    existing = current_rules(cfg).get(target)
    if existing:
        known.update({p: set() for p in existing.source.split("|")})
    if len(paths) > 8 or not all(p.startswith(("case.", "referral.")) and p in known for p in paths):
        raise MappingConfigError(["Choose source paths from a synthetic sample."])
    transform = data.get("transform", "")
    if transform not in TRANSFORMS or transform == "constant":
        raise MappingConfigError(["Choose a supported transform."])
    if transform in ("lookup", "multi_lookup"):
        table = data.get("lookup", "")
        if table not in cfg.lookups:
            raise MappingConfigError(["Choose a value table."])
        transform += ":" + table
    else:
        arg = data.get("argument", "").strip()
        if arg:
            if len(arg) > 120 or not arg.isprintable():
                raise MappingConfigError(["Invalid transform argument."])
            transform += ":" + arg
    if not data.get("confirm"):
        raise MappingConfigError(["Confirm the field rule before saving."])
    previous = next((r for r in content["case_rules"] if r.get("target") == target), None)
    rule = {**(previous or {}), "target": target, "source": "|".join(paths), "transform": transform}
    if previous is None:
        content["case_rules"].append(rule)
    else:
        previous.update(rule)
    return rule
