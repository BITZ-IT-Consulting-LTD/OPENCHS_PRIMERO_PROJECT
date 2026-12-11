"""Resolve table-specific mappings from the immutable source tree that accompanies a snapshot."""

import json
from dataclasses import dataclass

from primero.models import ReferenceSet


def load_tree(options):
    versions = ReferenceSet.objects.filter(name=options["reference_set"])
    if source := options.get("source"):
        versions = versions.filter(source__name=source)
    if len(list(versions.values_list("source_id", flat=True).distinct()[:2])) != 1:
        raise ValueError("Unknown or ambiguous reference set; specify its source.")
    if version := options.get("version"):
        versions = versions.filter(version=version)
    ref = versions.order_by("-version").first()
    if not ref:
        raise ValueError("Unknown reference set version.")
    rows = list(ref.items.order_by("code").values("code", "label", "parent_code", "level"))
    return {"source": ref.source.name, "name": ref.name, "version": ref.version, "rows": rows}


def tree_bytes(trees):
    return json.dumps(trees, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Resolution:
    origin: str
    code: str | None
    target: str | None


def resolve(cfg, table, code):
    rows = cfg.lookups[table]
    parents = cfg.parents.get(table, {})
    current = code
    while current:
        if current in rows:
            row = rows[current]
            if not row["approved"] or not row["primero_id"]:
                return Resolution("unmapped", current, None)
            return Resolution("set" if current == code else "inherited", current, row["primero_id"])
        current = parents.get(current)
    fallback = rows.get("*")
    if fallback and fallback["approved"]:
        return Resolution("fallback", "*", fallback["primero_id"])
    return Resolution("unmapped", None, None)


def coverage(cfg, table):
    tree = cfg.reference_trees.get(table, {})
    return [
        {**row, "origin": result.origin, "from_code": result.code, "target": result.target}
        for row in tree.get("rows", [])
        for result in [resolve(cfg, table, row["code"])]
    ]
