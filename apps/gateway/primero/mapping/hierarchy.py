"""Resolve table-specific mappings from the immutable source tree that accompanies a snapshot."""

import json
from collections import Counter
from dataclasses import dataclass, replace

from primero.models import ReferenceSet


def load_tree(options):
    """One imported reference set version as a plain tree: source, name, version and rows ordered by code.

    `options` names the `reference_set` and may give its `source` and `version`; without a version the
    latest import is used. Raises ValueError when the set is unknown, or exists under more than one
    source and none is named.
    """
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


def combined_rows(table, trees):
    """The rows of every tree attached to one table, each tagged with the tree it came from.

    Raises ValueError when a code appears in two trees or a chain of parent codes loops back on itself.
    """
    rows = {}
    for tree in trees:
        name = f"{tree['source']}/{tree['name']} v{tree['version']}"
        for row in tree["rows"]:
            code = row["code"]
            if code in rows:
                raise ValueError(f"{table}: code {code} appears in {rows[code]['tree']} and {name}.")
            rows[code] = {**row, "tree": name, "tree_name": tree["name"], "tree_source": tree["source"]}
    processed = {""}
    for code in rows:
        visited = set()
        current = code
        while current in rows and current not in processed:
            if current in visited:
                raise ValueError(f"{table}: a reference-tree cycle reaches code {current}.")
            visited.add(current)
            current = rows[current]["parent_code"]
        processed.update(visited)
    return list(rows.values())


def tree_bytes(trees):
    """Canonical JSON bytes of the attached trees, hashed into the mapping hash."""
    return json.dumps(trees, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Resolution:
    """How a code resolved: `origin` (set, inherited, fallback or unmapped), the code whose row applied, the target."""

    origin: str
    code: str | None
    target: str | None


def inherits(cfg, table) -> bool:
    """True when this table resolves a code through its pinned source tree (`inherit: true`)."""
    return bool((getattr(cfg, "lookup_options", {}).get(table) or {}).get("inherit"))


def resolve(cfg, table, code, *, fallback=True):
    """The row for `code`, or its nearest ancestor's row; then the explicit `"*"` row when `fallback`."""
    rows = cfg.lookups[table]
    parents = cfg.parents.get(table, {})
    current, seen = code, set()
    while current and current not in seen:
        seen.add(current)
        if current in rows:
            row = rows[current]
            if not row["approved"] or not row["primero_id"]:
                return Resolution("unmapped", current, None)
            return Resolution("set" if current == code else "inherited", current, row["primero_id"])
        current = parents.get(current)
    if not fallback:
        return Resolution("unmapped", None, None)
    fallback = rows.get("*")
    if fallback and fallback["approved"]:
        return Resolution("fallback", "*", fallback["primero_id"])
    return Resolution("unmapped", None, None)


def coverage(cfg, table):
    """Every reference row of a table with how it resolves: origin, the code it took its row from, and target."""
    return [
        {**row, "origin": result.origin, "from_code": result.code, "target": result.target}
        for row in cfg.reference_rows.get(table, [])
        for result in [resolve(cfg, table, row["code"])]
    ]


def resolution_value(cfg, table, code):
    """The (Primero ID, expected label) a code resolves to, fallback included, or None when it is unmapped."""
    result = resolve(cfg, table, code)
    if result.target is None:
        return None
    return result.target, cfg.lookups[table][result.code]["expected_label"]


def without_rows(cfg, table, codes):
    """A copy of the mapping without the given codes' rows in one table, to compare resolutions without them."""
    rows = {code: row for code, row in cfg.lookups[table].items() if code not in codes}
    return replace(cfg, lookups={**cfg.lookups, table: rows})


def coverage_report(cfg, table):
    """One table's coverage for the workbench: each row's resolution, counts by origin, orphans, redundant rows.

    Orphans are worksheet codes that are not in the attached reference trees. Redundant rows (`inherit` tables
    only) are explicit rows that resolve to the same Primero ID and label as their parent code.
    """
    rows = coverage(cfg, table)
    indexed = {row["code"]: row for row in rows}
    counts = dict.fromkeys(("set", "inherited", "fallback", "unmapped"), 0)
    counts.update(Counter(row["origin"] for row in rows))
    orphans = (
        [sheet for sheet in cfg.sheets[table] if sheet["openchs_code"] not in indexed and sheet["openchs_code"] != "*"]
        if table in cfg.reference_trees
        else []
    )
    redundant = []
    if inherits(cfg, table):
        for row in rows:
            code = row["code"]
            if row["origin"] != "set" or not row["parent_code"]:
                continue
            parent = resolve(cfg, table, row["parent_code"], fallback=False)
            if parent.target and resolution_value(cfg, table, code) == resolution_value(cfg, table, row["parent_code"]):
                redundant.append({**row, "inherits_from": parent.code})
    return {"rows": rows, "counts": counts, "orphans": orphans, "redundant": redundant}
