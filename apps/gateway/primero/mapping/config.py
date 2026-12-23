"""Mapping configuration: load, validate and identify the business mapping file.

System Design Document, sections 8.3 and 12.3.

The file is validated in two passes: structure against `schema.json`, then
semantics (known transforms, existing lookups, recipients for active services,
no rule writing a protected or denied field, reporter fields guarded by the
anonymity condition). Validation happens when a file is *activated*
(`primero.mapping.activation`); the running gateway only ever uses the active,
immutable snapshot, so editing a file on disk changes nothing until activation.
"""

import csv
import dataclasses
import hashlib
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import jsonschema
import yaml

from primero.enums import UpdateType

from .transforms import TRANSFORMS, date_zone, parse_transform

SCHEMA_PATH = Path(__file__).with_name("schema.json")
CSV_HEADER = ["openchs_code", "openchs_label", "primero_id", "expected_label", "approved"]
# Optional provenance columns (who approved the row, when, under which Ministry reference).
PROVENANCE_COLUMNS = ["approved_by", "approved_on", "ministry_ref", "note"]
REPORTER_GUARD = "not referral.reporter_anonymous"
_TRUE = {"yes", "true", "1"}
_FALSE = {"no", "false", "0"}
CONDITION = re.compile(r"^(not )?(case|referral)\.[A-Za-z0-9_.\[\]]+$")
# A rule may depend on what an earlier rule mapped, e.g. "mapped.protection_concerns has other"
# fills "If other, please specify" only when the concern came out as Other.
MAPPED_CONDITION = re.compile(r"^mapped\.([A-Za-z0-9_]+) has ([A-Za-z0-9_.-]+)$")


class MappingConfigError(Exception):
    """The mapping is invalid or its activation is refused; `problems` lists every reason found."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Rule:
    """One case rule: the source path(s), the transform and the Primero target it fills (section 8.4.1)."""

    target: str | None
    source: str
    transform: str
    required: bool = False
    when: str | None = None


@dataclass(frozen=True)
class MappingConfig:
    """A validated, immutable mapping, identified by its `version` and content `hash` (section 8.3)."""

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
    retry_jitter: bool  # opt-in: random wait up to each interval; default exact waits
    flags: dict
    # Every row of every lookup table, including known codes that are still unmapped
    # (blank Primero ID). Not used for sending; for the worksheet and `check` tooling.
    sheets: dict = field(default_factory=dict)
    approval: dict = field(default_factory=dict)
    # Files this config was built from (the YAML first, then included CSVs). Empty for a snapshot.
    sources: tuple[Path, ...] = ()
    # Targets that carry the reporter's details; every rule writing one needs the anonymity guard.
    reporter_targets: frozenset = frozenset()

    lookup_options: dict = field(default_factory=dict)
    reference_trees: dict = field(default_factory=dict)
    reference_rows: dict = field(default_factory=dict)
    parents: dict = field(default_factory=dict)
    connector: str = "primero"

    @property
    def pinned_reference_trees(self):
        """The attached reference trees as a snapshot stores them: a list for a `trees` table, else the one tree."""
        return {
            table: attached if "trees" in self.lookup_options[table] else attached[0]
            for table, attached in self.reference_trees.items()
        }

    def required_targets(self, emergency: bool) -> set[str]:
        """The targets the emergency or the standard profile requires."""
        return set(self.profiles["emergency" if emergency else "standard"]["required"])

    def active_services(self) -> dict:
        return {code: s for code, s in self.services.items() if s["active"]}


def parse_lookup_csv(name: str, raw: bytes) -> tuple[dict, list[dict], list[str]]:
    """Parse one lookup worksheet. Returns (loaded rows, all sheet rows, problems).

    Loaded rows have the same shape as inline rows. A row with a blank Primero ID is a
    known but unmapped code: it stays in the sheet and out of the loaded table. The
    five base columns are required; the provenance columns (approved_by, approved_on,
    ministry_ref, note) are optional, so older five-column files still load.
    """
    problems: list[str] = []
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {}, [], [f"{name}:1: file is not UTF-8"]
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    cols = [h.strip() for h in header] if header else []
    extra = cols[len(CSV_HEADER) :]
    if (
        cols[: len(CSV_HEADER)] != CSV_HEADER
        or any(c not in PROVENANCE_COLUMNS for c in extra)
        or len(set(extra)) != len(extra)
    ):
        return (
            {},
            [],
            [f"{name}:1: header must be {','.join(CSV_HEADER)}, optionally followed by {','.join(PROVENANCE_COLUMNS)}"],
        )

    loaded: dict = {}
    sheet: list[dict] = []
    seen: set[str] = set()
    for cells in reader:
        line = reader.line_num
        if not any(c.strip() for c in cells):
            continue
        if len(cells) != len(cols):
            problems.append(f"{name}:{line}: expected {len(cols)} columns, found {len(cells)}")
            continue
        row = dict(zip(cols, (c.strip() for c in cells), strict=True))
        code, label, primero_id, expected, approved_raw = (row[c] for c in CSV_HEADER)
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
        approved_on = row.get("approved_on", "")
        if approved_on:
            try:
                date.fromisoformat(approved_on)
            except ValueError:
                problems.append(f"{name}:{line}: approved_on must be an ISO date (YYYY-MM-DD)")
                continue
        sheet.append(
            {
                "openchs_code": code,
                "openchs_label": label,
                "primero_id": primero_id,
                "expected_label": expected,
                "approved": approved,
                **{c: row.get(c, "") for c in PROVENANCE_COLUMNS},
            }
        )
        if primero_id:
            loaded[code] = {"primero_id": primero_id, "expected_label": expected, "approved": approved}
    return loaded, sheet, problems


def _resolve_lookups(data: dict, read_csv: Callable[[str], bytes]):
    lookups: dict = {}
    sheets: dict = {}
    blobs: list[tuple[str, str, bytes]] = []
    problems: list[str] = []
    for table, spec in data["lookups"].items():
        if isinstance(spec, dict):
            lookups[table] = {
                code: {k: v for k, v in row.items() if k not in PROVENANCE_COLUMNS} for code, row in spec.items()
            }
            sheets[table] = [
                {"openchs_code": code, "openchs_label": "", **{c: "" for c in PROVENANCE_COLUMNS}, **row}
                for code, row in spec.items()
            ]
            continue
        try:
            raw = read_csv(spec)
        except OSError:
            problems.append(f"lookups/{table}: cannot read file {spec!r}")
            continue
        blobs.append((table, spec, raw))
        lookups[table], sheets[table], errs = parse_lookup_csv(Path(spec).name, raw)
        problems.extend(errs)
    return lookups, sheets, blobs, problems


def build_mapping(
    raw_bytes: bytes, read_csv: Callable[[str], bytes], *, pinned_trees=None
) -> tuple[MappingConfig, dict[str, bytes]]:
    """Validate and build a mapping from YAML bytes; `read_csv(spec)` returns an included CSV.

    Returns the config and the included CSV bytes by spec (for the activation snapshot).
    """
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

    lookups, sheets, blobs, problems = _resolve_lookups(data, read_csv)
    if problems:
        raise MappingConfigError(problems)
    data = {**data, "lookups": lookups}

    rules = tuple(Rule(**rule) for rule in data["case_rules"])
    problems = _semantic_problems(data, rules)
    if problems:
        raise MappingConfigError(problems)

    digest = hashlib.sha256(raw_bytes)
    for table, _spec, blob in sorted(blobs):
        digest.update(b"\0" + table.encode() + b"\0" + blob)

    options = data.get("lookup_options", {})
    trees = {}
    rows = {}
    parents = {}
    for table, option in options.items():
        if table not in lookups:
            raise MappingConfigError([f"lookup_options/{table}: unknown table"])
        if "reference_set" not in option and "trees" not in option:
            continue
        from .hierarchy import combined_rows, load_tree, tree_bytes

        specs = option.get("trees", [option])
        try:
            if pinned_trees is None:
                attached = [load_tree(spec) for spec in specs]
            else:
                pinned = pinned_trees[table]
                attached = pinned if isinstance(pinned, list) else [pinned]
                if len(attached) != len(specs):
                    raise ValueError
        except (ValueError, KeyError) as exc:
            raise MappingConfigError([f"lookup_options/{table}: missing or ambiguous reference version"]) from exc
        try:
            rows[table] = combined_rows(table, attached)
        except ValueError as exc:
            raise MappingConfigError([str(exc)]) from exc
        trees[table] = attached
        if option.get("inherit"):
            parents[table] = {r["code"]: r["parent_code"] for r in rows[table]}
    if trees:
        hash_trees = {
            table: attached if "trees" in options[table] else attached[0] for table, attached in trees.items()
        }
        digest.update(b"\0reference-trees\0" + tree_bytes(hash_trees))
    cfg = MappingConfig(
        lookup_options=options,
        reference_trees=trees,
        reference_rows=rows,
        parents=parents,
        version=data["version"],
        hash=digest.hexdigest(),
        module_id=data.get("module_id", ""),
        connector=data.get("connector", "primero"),
        reference_target=data.get("reference_target"),
        unset_values=frozenset(data.get("unset_values") or ()),
        profiles=data["profiles"],
        case_rules=rules,
        lookups=data["lookups"],
        services=data.get("services", {}),
        referral=data.get("referral", {}),
        consent=data.get("consent", {}),
        update_types=data["update_types"],
        protected_targets=frozenset(data["protected_targets"]),
        never_send=frozenset(data["never_send"]),
        retry_intervals_minutes=tuple(data["retry"]["intervals_minutes"]),
        retry_jitter=bool(data["retry"].get("jitter", False)),
        flags=data.get("flags") or {},
        sheets=sheets,
        approval=data.get("approval") or {},
        reporter_targets=frozenset(data.get("reporter_targets") or ()),
    )
    return cfg, {spec: raw for _t, spec, raw in blobs}


def read_mapping_files(path: str | Path) -> tuple[MappingConfig, bytes, dict[str, bytes]]:
    """Validate a mapping file on disk. Returns the config, the YAML bytes and the CSV bytes by spec."""
    path = Path(path).resolve()
    raw_bytes = path.read_bytes()
    cfg, csvs = build_mapping(raw_bytes, lambda spec: (path.parent / spec).resolve().read_bytes())
    sources = (path, *((path.parent / spec).resolve() for spec in csvs))
    return dataclasses.replace(cfg, sources=sources), raw_bytes, csvs


def load_mapping(path: str | Path) -> MappingConfig:
    """Validate and build a mapping straight from files (for `check` and tests)."""
    return read_mapping_files(path)[0]


def _known_zone(name: str) -> bool:
    try:
        date_zone(name)
    except Exception:  # unknown or malformed zone name
        return False
    return True


def _semantic_problems(data: dict, rules: tuple[Rule, ...]) -> list[str]:
    problems = []
    lookups = data["lookups"]
    denied = set(data["never_send"]) | set(data["protected_targets"])
    mapped_targets = {rule.target for rule in rules if rule.target}
    reporters = set(data.get("reporter_targets") or ())

    for i, rule in enumerate(rules):
        name, arg = parse_transform(rule.transform)
        if name not in TRANSFORMS:
            problems.append(f"case_rules/{i}: unknown transform {rule.transform!r}")
        elif name == "epoch_or_iso_to_date" and arg and not _known_zone(arg):
            problems.append(f"case_rules/{i}: unknown time zone {arg!r}")
        elif name in ("lookup", "multi_lookup") and arg not in lookups:
            problems.append(f"case_rules/{i}: lookup table {arg!r} is not defined")
        mapped = MAPPED_CONDITION.match(rule.when or "")
        if rule.when and not (CONDITION.match(rule.when) or mapped):
            problems.append(f"case_rules/{i}: condition must be '[not] <path>' or 'mapped.<target> has <value>'")
        elif mapped and mapped.group(1) not in {earlier.target for earlier in rules[:i]}:
            problems.append(f"case_rules/{i}: condition names {mapped.group(1)!r}, which no earlier rule maps")
        is_reporter = rule.target in reporters or any(
            path.startswith(("case.reporter", "referral.reporter_")) for path in rule.source.split("|")
        )
        if is_reporter and rule.target and rule.when != REPORTER_GUARD:
            problems.append(f"case_rules/{i}: a rule for a reporter field must carry 'when: {REPORTER_GUARD}'")
        if rule.target and rule.target.split(".")[0] in denied:
            problems.append(f"case_rules/{i}: target {rule.target!r} is protected or on the never_send list")

    if "referral" in data:
        problems.extend(_referral_problems(data["referral"]))
    consent_targets = set(data.get("consent", {}).values())
    for profile_name, profile in data["profiles"].items():
        for target in profile["required"]:
            if target not in mapped_targets and target not in consent_targets:
                problems.append(f"profiles/{profile_name}: required target {target!r} has no rule")

    for code, service in data.get("services", {}).items():
        if service["active"] and not service["transitioned_to"]:
            problems.append(f"services/{code}: active service has no recipient (transitioned_to)")

    unknown = set(data["update_types"]) - set(UpdateType.values)
    if unknown:
        problems.append(f"update_types: unknown types {sorted(unknown)}")
    return problems


def _referral_problems(referral):
    problems = []
    template = referral.get("notes_template", "")
    try:
        template.format(referral_ref="LSR-TEST")
    except (KeyError, IndexError, ValueError):
        problems.append("referral/notes_template: only the placeholder {referral_ref} may appear in braces")
    if "{referral_ref}" not in template:
        problems.append("referral/notes_template: must contain {referral_ref} (it identifies the gateway's referrals)")

    return problems


# Runtime access: the active snapshot (see `activation`). Kept here so callers have one import.
def get_mapping() -> MappingConfig:
    """The active mapping snapshot. Raises MappingConfigError when none is active."""
    from . import activation

    return activation.active_mapping()


def clear_cache() -> None:
    """Forget the snapshots parsed by this process; the next use parses the active one again."""
    from . import activation

    activation.clear_cache()


def mapping_ready() -> tuple[bool, str | None]:
    """(True, None) when the active mapping can be loaded, else (False, the reason)."""
    from . import activation

    return activation.mapping_ready()
