"""Validate-then-activate mapping governance (System Design Document, sections 3.1, 8.3).

The runtime (web and worker) uses only the ACTIVE snapshot, held in the database:

- `mapping_active`        the pointer: hash, version, who activated, who approved, when;
- `mapsnap:<hash[:32]>`   an immutable snapshot: the YAML and CSV bytes and the hash;
- `mapping_history`       the list of activations and rollbacks (most recent last).

Editing a file on disk changes nothing until `primero_mapping activate`. An invalid
file is refused at activation and never reaches a running gateway. Web and worker read
the pointer on each use and parse each snapshot once per process, so both see the same
version. Production activation needs a complete approval block, provenance on every
approved row and a second person (`--approved-by` differs from `--by`).
"""

import base64
import contextlib
import hashlib
import logging
import threading
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from primero.audit.writer import record
from primero.models import GatewayState

from .config import MappingConfig, MappingConfigError, build_mapping, read_mapping_files

log = logging.getLogger("primero.mapping")

ACTIVE_KEY = "mapping_active"
HISTORY_KEY = "mapping_history"
VERSION_KEY = "mapping_versions"
HISTORY_LIMIT = 200
AUTO_ACTOR = "auto-activate"

_lock = threading.Lock()
_parsed: dict[str, MappingConfig] = {}


def snapshot_key(digest: str) -> str:
    """The GatewayState key of the immutable snapshot for a mapping hash."""
    return f"mapsnap:{digest[:32]}"


def is_production() -> bool:
    """True when PRIMERO_ENVIRONMENT is production, where the activation gate applies."""
    return settings.PRIMERO.get("ENVIRONMENT", "development") == "production"


def clear_cache() -> None:
    """Forget the snapshots parsed by this process; the next use parses them again from the database."""
    with _lock:
        _parsed.clear()


# -- reading ------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _config_from_snapshot(snap: dict) -> MappingConfig:
    yaml_bytes = base64.b64decode(snap["yaml"])
    csvs = {spec: base64.b64decode(raw) for spec, raw in snap["csvs"].items()}

    def read(spec: str) -> bytes:
        try:
            return csvs[spec]
        except KeyError:
            raise OSError(spec) from None

    cfg, _ = build_mapping(yaml_bytes, read, pinned_trees=snap.get("reference_trees", {}))
    if cfg.hash != snap["hash"]:
        raise MappingConfigError(["stored snapshot does not match its hash"])
    return cfg


def load_snapshot(digest: str) -> MappingConfig:
    """The mapping held in a stored snapshot, parsed once per process.

    Raises MappingConfigError when the snapshot is missing or its content no longer matches its hash.
    """
    with _lock:
        cfg = _parsed.get(digest)
    if cfg is not None:
        return cfg
    row = GatewayState.objects.filter(key=snapshot_key(digest)).values_list("value", flat=True).first()
    if row is None or row.get("hash") != digest:
        raise MappingConfigError(["the active mapping snapshot is missing"])
    cfg = _config_from_snapshot(row)
    with _lock:
        _parsed[digest] = cfg
    return cfg


def _scope_key(key: str, route_id: int | None) -> str:
    return f"{key}@{route_id}" if route_id is not None else key


def active_pointer(route_id: int | None = None) -> dict | None:
    """The active pointer (hash, version, by, approved_by, at) of the default mapping or a route, or None."""
    return (
        GatewayState.objects.filter(key=_scope_key(ACTIVE_KEY, route_id)).values_list("value", flat=True).first()
        or None
    )


def active_mapping(route_id: int | None = None) -> MappingConfig:
    """The active mapping. In development and tests, the configured file is activated when nothing is."""
    pointer = active_pointer(route_id)
    if route_id is not None and not pointer:
        raise MappingConfigError(["The route has no active mapping."])
    if pointer is None:
        if not settings.PRIMERO.get("MAPPING_AUTO_ACTIVATE", False):
            raise MappingConfigError(["no mapping is active: validate and activate one with primero_mapping activate"])
        activate(settings.PRIMERO["MAPPING_FILE"], by=AUTO_ACTOR, auto=True)
        pointer = active_pointer()
        if pointer is None:  # pragma: no cover - defensive: activate() always leaves a pointer
            raise MappingConfigError(["no mapping is active"])
    return load_snapshot(pointer["hash"])


def mapping_ready() -> tuple[bool, str | None]:
    """(True, None) when the active mapping can be loaded, else (False, the reason)."""
    try:
        active_mapping()
    except (MappingConfigError, OSError, DatabaseError) as exc:
        return False, str(exc)
    return True, None


def history(route_id=None) -> list[dict]:
    """The activations and rollbacks of the default mapping or a route, most recent last."""
    row = (
        GatewayState.objects.filter(key=_scope_key(HISTORY_KEY, route_id)).values_list("value", flat=True).first() or {}
    )
    return row.get("entries", [])


# -- diff ---------------------------------------------------------------------------


def row_diff(old: MappingConfig | None, new: MappingConfig) -> dict[str, int]:
    """Counts of lookup rows added, removed and changed between two mappings."""
    added = removed = changed = 0

    def rows(cfg):
        return {
            (table, r["openchs_code"]): (r["primero_id"], r["expected_label"], r["approved"])
            for table, sheet in cfg.sheets.items()
            for r in sheet
        }

    before = rows(old) if old else {}
    after = rows(new)
    for key, value in after.items():
        if key not in before:
            added += 1
        elif before[key] != value:
            changed += 1
    removed = sum(1 for key in before if key not in after)
    return {"rows_added": added, "rows_removed": removed, "rows_changed": changed}


# -- production gate -----------------------------------------------------------------


def production_problems(cfg: MappingConfig, by: str, approved_by: str | None) -> list[str]:
    """Why a production activation is refused (section 8.3); empty when it may go ahead.

    It needs a complete approval block, `approved_by` and `approved_on` on every approved lookup row,
    and an approver other than the person activating (two-person rule).
    """
    problems = []
    approval = cfg.approval or {}
    missing = [k for k in ("ministry_reference", "approved_on", "approved_by") if not approval.get(k)]
    if missing:
        problems.append(f"approval block is incomplete: missing {', '.join(missing)}")
    lacking = 0
    for sheet in cfg.sheets.values():
        for r in sheet:
            if r["approved"] and not (r.get("approved_by") and r.get("approved_on")):
                lacking += 1
    if lacking:
        problems.append(f"{lacking} approved lookup row(s) lack approved_by or approved_on")
    if not approved_by:
        problems.append("--approved-by is required (two-person rule)")
    elif approved_by.strip().lower() == (by or "").strip().lower():
        problems.append("--approved-by must differ from --by (two-person rule)")
    return problems


# -- activation ----------------------------------------------------------------------


def used_versions(route_id=None) -> set[str]:
    """Every version label activated on the default mapping or a route, including entries trimmed from history."""
    versions = (
        GatewayState.objects.filter(key=_scope_key(VERSION_KEY, route_id)).values_list("value", flat=True).first() or []
    )
    return set(versions) | {entry["version"] for entry in history(route_id)}


def _push_history(entry: dict, route_id=None) -> None:
    row, _ = GatewayState.objects.select_for_update().get_or_create(
        key=_scope_key(HISTORY_KEY, route_id), defaults={"value": {}}
    )
    entries = (row.value or {}).get("entries", [])
    entries.append(entry)
    key = _scope_key(VERSION_KEY, route_id)
    used = GatewayState.objects.filter(key=key).values_list("value", flat=True).first() or []
    versions = sorted(set(used) | {item["version"] for item in entries})
    GatewayState.objects.update_or_create(key=key, defaults={"value": versions})
    row.value = {"entries": entries[-HISTORY_LIMIT:]}
    row.save(update_fields=["value", "updated_at"])


def _point_to(digest: str, cfg_version: str, by: str, approved_by: str | None, action: str, route_id=None) -> dict:
    now = timezone.now().isoformat()
    pointer = {"hash": digest, "version": cfg_version, "by": by, "approved_by": approved_by, "at": now}
    GatewayState.objects.update_or_create(key=_scope_key(ACTIVE_KEY, route_id), defaults={"value": pointer})
    _push_history({**pointer, "action": action}, route_id)
    return pointer


def activate(path: str | Path, *, by: str, approved_by: str | None = None, auto: bool = False, route_id=None) -> dict:
    """Validate the file, store an immutable snapshot, make it active and audit it.

    Raises MappingConfigError for an invalid file or a refused production activation.
    Returns {"hash", "version", "changed", "diff"}.
    """
    cfg, yaml_bytes, csvs = read_mapping_files(path)
    return activate_prepared(cfg, yaml_bytes, csvs, by=by, approved_by=approved_by, auto=auto, route_id=route_id)


def store_snapshot(cfg, yaml_bytes, csvs):
    """Store the YAML, CSV and reference-tree content as an immutable snapshot; an existing one is kept as it is."""
    snapshot = {
        "hash": cfg.hash,
        "version": cfg.version,
        "yaml": _b64(yaml_bytes),
        "reference_trees": cfg.pinned_reference_trees,
        "csvs": {spec: _b64(raw) for spec, raw in csvs.items()},
        "sha256_yaml": hashlib.sha256(yaml_bytes).hexdigest(),
        "created_at": timezone.now().isoformat(),
    }
    GatewayState.objects.get_or_create(key=snapshot_key(cfg.hash), defaults={"value": snapshot})


def activate_prepared(cfg, yaml_bytes, csvs, *, by, approved_by=None, auto=False, expected_base=None, route_id=None):
    """Make an already validated mapping active: store its snapshot, move the pointer, record history, audit.

    A route activation must be explicit and use reference lists from the route's own source, and a REST
    mapping needs a REST route. In production the gate in `production_problems` applies. The pointer row
    is locked for the whole change, so activations are serialised. With `expected_base` (the workbench),
    the active hash must still be the draft's base and the version label must not have been activated
    there before. An auto-activation never replaces a mapping that is already active.

    Returns {"hash", "version", "changed", "diff"}.
    """
    if route_id is not None:
        from primero.models import Route

        route = (
            Route.objects.filter(pk=route_id, legacy=False)
            .values_list("source__name", "destination__connector_type")
            .first()
        )
        if auto or route is None:
            raise MappingConfigError(["Select a configured route for explicit activation."])
        source, connector = route
        if cfg.connector == "rest" and connector != "rest":
            raise MappingConfigError(["A REST mapping requires a REST destination."])
        if any(tree["source"] != source for attached in cfg.reference_trees.values() for tree in attached):
            raise MappingConfigError(["Route mappings must use reference lists from their own source."])
    elif cfg.connector == "rest":
        raise MappingConfigError(["Select a REST route for this mapping."])
    if is_production():
        problems = production_problems(cfg, by, approved_by)
        if problems:
            raise MappingConfigError(problems)
    with transaction.atomic():
        # Serialise activations: the pointer row is the lock.
        GatewayState.objects.select_for_update().get_or_create(
            key=_scope_key(ACTIVE_KEY, route_id), defaults={"value": {}}
        )
        current = active_pointer(route_id) or {}
        if expected_base is not None:
            if current.get("hash", "") != expected_base:
                raise MappingConfigError(["The active mapping changed; start a new draft."])
            if cfg.version in used_versions(route_id):
                raise MappingConfigError(["Choose a version label that has not been activated on this route."])
        if auto and current.get("hash"):
            return {"hash": current["hash"], "version": current.get("version"), "changed": False, "diff": {}}
        old = None
        if current.get("hash"):
            try:
                old = load_snapshot(current["hash"])
            except MappingConfigError:
                old = None
        # Immutable: an existing snapshot (same hash, same content) is never rewritten.
        store_snapshot(cfg, yaml_bytes, csvs)
        diff = row_diff(old, cfg)
        changed = current.get("hash") != cfg.hash
        _point_to(cfg.hash, cfg.version, by, approved_by, "auto_activate" if auto else "activate", route_id)
        record(
            "config_loaded",
            "system" if auto else "operator",
            by,
            data={
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
                "reason_code": "auto_activate" if auto else "activate",
                "approved_by": approved_by or "",
                **({"route_id": route_id} if route_id else {}),
                **diff,
            },
        )
    with _lock:
        _parsed[cfg.hash] = cfg
    log.info("mapping %s activated (%s)", cfg.version, cfg.hash[:12])
    return {"hash": cfg.hash, "version": cfg.version, "changed": changed, "diff": diff}


def rollback(*, by: str, to: str | None = None, route_id=None) -> dict:
    """Make a previous snapshot active again (default: the one active before the current one)."""
    entries = history(route_id)
    if to is None:
        current = (active_pointer(route_id) or {}).get("hash")
        previous = [e["hash"] for e in entries if e.get("hash") != current]
        if not previous:
            raise MappingConfigError(["no earlier activation to roll back to"])
        to = previous[-1]
    matches = {e["hash"] for e in entries if e["hash"].startswith(to)}
    if len(matches) != 1:
        raise MappingConfigError([f"{to!r} matches {len(matches)} activations; give a longer hash prefix"])
    digest = matches.pop()
    cfg = load_snapshot(digest)
    with transaction.atomic():
        GatewayState.objects.select_for_update().get_or_create(
            key=_scope_key(ACTIVE_KEY, route_id), defaults={"value": {}}
        )
        current = active_pointer(route_id) or {}
        old = load_snapshot(current["hash"]) if current.get("hash") else None
        diff = row_diff(old, cfg)
        _point_to(digest, cfg.version, by, None, "rollback", route_id)
        record(
            "config_loaded",
            "operator",
            by,
            data={
                "mapping_version": cfg.version,
                "mapping_hash": digest,
                "reason_code": "rollback",
                **({"route_id": route_id} if route_id else {}),
                **diff,
            },
        )
    return {"hash": digest, "version": cfg.version, "diff": diff}


def format_entry(entry: dict) -> str:
    """One history entry as a line for `primero_mapping history`."""
    at = entry.get("at", "")
    with contextlib.suppress(ValueError):
        at = datetime.fromisoformat(at).strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"{at}  {entry.get('action', ''):<13} {entry['hash'][:12]}  {entry.get('version', '')}  "
        f"by={entry.get('by', '')} approved_by={entry.get('approved_by') or '-'}"
    )
