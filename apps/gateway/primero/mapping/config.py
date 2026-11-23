"""Mapping configuration: load, validate and identify the business mapping file (System Design Document, 8.3, 12.3).

The file is validated in two passes: structure against `schema.json`, then
semantics (known transforms, existing lookups, recipients for active services,
no rule writing a protected or denied field). A file that fails either pass puts
the gateway in "not ready" mode: the API answers 503 and the worker claims nothing.
"""

import csv
import hashlib
import io
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml
from django.conf import settings

from primero.enums import UpdateType

from .transforms import TRANSFORMS, parse_transform

SCHEMA_PATH = Path(__file__).with_name("schema.json")
CSV_HEADER = ["openchs_code", "openchs_label", "primero_id", "expected_label", "approved"]
_TRUE = {"yes", "true", "1"}
_FALSE = {"no", "false", "0"}
CONDITION = re.compile(r"^(not )?(case|referral)\.[A-Za-z0-9_.\[\]]+$")


class MappingConfigError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Rule:
    target: str | None
    source: str
    transform: str
    required: bool = False
    when: str | None = None


@dataclass(frozen=True)
class MappingConfig:
    version: str
    hash: str
    module_id: str
    reference_target: str | None
    unset_values: frozenset
    profiles: dict
    case_rules: tuple[Rule, ...]
    lookups: dict
    services: dict
    referral: dict
    consent: dict
    update_types: dict
    protected_targets: frozenset
    never_send: frozenset
    retry_intervals_minutes: tuple[float, ...]
    flags: dict
    # Every row of every lookup table, including known codes that are still unmapped
    # (blank Primero ID). Not used for sending; for the worksheet and `check` tooling.
    sheets: dict = field(default_factory=dict)
    approval: dict = field(default_factory=dict)
    # Files this config was built from (the YAML first, then included CSVs).
    sources: tuple[Path, ...] = ()

    def required_targets(self, emergency: bool) -> set[str]:
        return set(self.profiles["emergency" if emergency else "standard"]["required"])

    def active_services(self) -> dict:
        return {code: s for code, s in self.services.items() if s["active"]}


def parse_lookup_csv(name: str, raw: bytes) -> tuple[dict, list[dict], list[str]]:
    """Parse one lookup worksheet. Returns (loaded rows, all sheet rows, problems).

    Loaded rows have the same shape as inline rows. A row with a blank Primero ID is a
    known but unmapped code: it stays in the sheet and out of the loaded table.
    """
    problems: list[str] = []
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {}, [], [f"{name}:1: file is not UTF-8"]
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header is None or [h.strip() for h in header] != CSV_HEADER:
        return {}, [], [f"{name}:1: header must be {','.join(CSV_HEADER)}"]

    loaded: dict = {}
    sheet: list[dict] = []
    seen: set[str] = set()
    for cells in reader:
        line = reader.line_num
        if not any(c.strip() for c in cells):
            continue
        if len(cells) != len(CSV_HEADER):
            problems.append(f"{name}:{line}: expected {len(CSV_HEADER)} columns, found {len(cells)}")
            continue
        code, label, primero_id, expected, approved_raw = (c.strip() for c in cells)
        if not code:
            problems.append(f"{name}:{line}: openchs_code is blank")
            continue
        if code in seen:
            problems.append(f"{name}:{line}: duplicate code {code!r}")
            continue
        seen.add(code)
        flag = approved_raw.lower()
        if flag in _TRUE:
            approved = True
        elif flag in _FALSE or flag == "":
            approved = False
        else:
            problems.append(f"{name}:{line}: approved must be yes/no/true/false/1/0, got {approved_raw!r}")
            continue
        if approved and not primero_id:
            problems.append(f"{name}:{line}: code {code!r} is approved but has no primero_id")
            continue
        if primero_id and not expected:
            problems.append(f"{name}:{line}: code {code!r} has a primero_id but no expected_label")
            continue
        sheet.append(
            {
                "openchs_code": code,
                "openchs_label": label,
                "primero_id": primero_id,
                "expected_label": expected,
                "approved": approved,
            }
        )
        if primero_id:
            loaded[code] = {"primero_id": primero_id, "expected_label": expected, "approved": approved}
    return loaded, sheet, problems


def _resolve_lookups(data: dict, base: Path):
    lookups: dict = {}
    sheets: dict = {}
    blobs: list[tuple[str, bytes]] = []
    problems: list[str] = []
    files: list[Path] = []
    for table, spec in data["lookups"].items():
        if isinstance(spec, dict):
            lookups[table] = spec
            sheets[table] = [{"openchs_code": code, "openchs_label": "", **row} for code, row in spec.items()]
            continue
        csv_path = (base / spec).resolve()
        try:
            raw = csv_path.read_bytes()
        except OSError:
            problems.append(f"lookups/{table}: cannot read file {spec!r}")
            continue
        files.append(csv_path)
        blobs.append((table, raw))
        lookups[table], sheets[table], errs = parse_lookup_csv(Path(spec).name, raw)
        problems.extend(errs)
    return lookups, sheets, blobs, problems, files


def load_mapping(path: str | Path) -> MappingConfig:
    raw_bytes = Path(path).read_bytes()
    try:
        data = yaml.safe_load(raw_bytes)
    except yaml.YAMLError as exc:
        raise MappingConfigError([f"not valid YAML: {exc.__class__.__name__}"]) from None

    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
    structural = sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))
    if structural:
        raise MappingConfigError(
            [f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}" for e in structural]
        )

    lookups, sheets, blobs, problems, files = _resolve_lookups(data, Path(path).resolve().parent)
    if problems:
        raise MappingConfigError(problems)
    data = {**data, "lookups": lookups}

    rules = tuple(Rule(**rule) for rule in data["case_rules"])
    problems = _semantic_problems(data, rules)
    if problems:
        raise MappingConfigError(problems)

    digest = hashlib.sha256(raw_bytes)
    for table, blob in sorted(blobs):
        digest.update(b"\0" + table.encode() + b"\0" + blob)

    return MappingConfig(
        version=data["version"],
        hash=digest.hexdigest(),
        module_id=data["module_id"],
        reference_target=data.get("reference_target"),
        unset_values=frozenset(data.get("unset_values") or ()),
        profiles=data["profiles"],
        case_rules=rules,
        lookups=data["lookups"],
        services=data["services"],
        referral=data["referral"],
        consent=data["consent"],
        update_types=data["update_types"],
        protected_targets=frozenset(data["protected_targets"]),
        never_send=frozenset(data["never_send"]),
        retry_intervals_minutes=tuple(data["retry"]["intervals_minutes"]),
        flags=data.get("flags") or {},
        sheets=sheets,
        approval=data.get("approval") or {},
        sources=(Path(path).resolve(), *files),
    )


def _semantic_problems(data: dict, rules: tuple[Rule, ...]) -> list[str]:
    problems = []
    lookups = data["lookups"]
    denied = set(data["never_send"]) | set(data["protected_targets"])
    mapped_targets = {rule.target for rule in rules if rule.target}

    for i, rule in enumerate(rules):
        name, arg = parse_transform(rule.transform)
        if name not in TRANSFORMS:
            problems.append(f"case_rules/{i}: unknown transform {rule.transform!r}")
        elif name in ("lookup", "multi_lookup") and arg not in lookups:
            problems.append(f"case_rules/{i}: lookup table {arg!r} is not defined")
        if rule.when and not CONDITION.match(rule.when):
            problems.append(f"case_rules/{i}: condition must be '[not] <path>'")
        if rule.target and rule.target.split(".")[0] in denied:
            problems.append(f"case_rules/{i}: target {rule.target!r} is protected or on the never_send list")

    consent_targets = set(data["consent"].values())
    for profile_name, profile in data["profiles"].items():
        for target in profile["required"]:
            if target not in mapped_targets and target not in consent_targets:
                problems.append(f"profiles/{profile_name}: required target {target!r} has no rule")

    for code, service in data["services"].items():
        if service["active"] and not service["transitioned_to"]:
            problems.append(f"services/{code}: active service has no recipient (transitioned_to)")

    unknown = set(data["update_types"]) - set(UpdateType.values)
    if unknown:
        problems.append(f"update_types: unknown types {sorted(unknown)}")
    return problems


_lock = threading.Lock()
_cache: dict = {"path": None, "signature": None, "config": None}


def _signature(paths) -> tuple:
    sig = []
    for p in paths:
        try:
            st = Path(p).stat()
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((str(p), None, None))
    return tuple(sig)


def clear_cache() -> None:
    with _lock:
        _cache.update(path=None, signature=None, config=None)


def get_mapping() -> MappingConfig:
    """The active mapping, reloaded when the file or an included CSV changes on disk.

    Raises MappingConfigError when the file is invalid (an invalid file is never cached).
    """
    path = str(settings.PRIMERO["MAPPING_FILE"])
    with _lock:
        cfg = _cache["config"]
        if cfg is not None and _cache["path"] == path and _cache["signature"] == _signature(cfg.sources):
            return cfg
    cfg = load_mapping(path)
    with _lock:
        _cache.update(path=path, signature=_signature(cfg.sources), config=cfg)
    return cfg


def mapping_ready() -> tuple[bool, str | None]:
    try:
        get_mapping()
    except (MappingConfigError, OSError) as exc:
        return False, str(exc)
    return True, None
