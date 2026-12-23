"""Human-reviewed edits to value tables. Only approval publishes a draft."""

import base64
import json
import re
from pathlib import Path

import yaml
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from primero.audit.writer import record
from primero.connectors.rest_schema import RestSchema
from primero.enums import OperationType
from primero.mapping import activation
from primero.mapping.config import MappingConfigError, build_mapping
from primero.mapping.engine import Issue
from primero.mapping.hierarchy import coverage, coverage_report, resolution_value, without_rows
from primero.models import Destination, GatewayState, MappingDraft, ReferenceSet

from .submission import prepare_create, prepare_update
from .workbench_fields import current_rules, discover_fields, edit_rule, field_suggestions, score
from .workbench_samples import parse_sample, read_sample, sample_paths, save_sample

BULK = frozenset({"rows", "remove_rows", "remove_redundant"})
VALUE_ACTIONS = BULK | {"row", "remove_row"}


def refuse(message):
    """Refuse the workbench action with one message for the editor."""
    raise MappingConfigError([message])


def snapshot(digest):
    """The stored snapshot (base64 mapping YAML and CSV tables) of a mapping hash."""
    return GatewayState.objects.get(key=activation.snapshot_key(digest)).value


def suggested_version(label, route_id):
    """The next version label unused on the route: the label's last number incremented, or `.1` appended.

    The label is kept within 40 characters.
    """
    versions = activation.used_versions(route_id)
    pattern = re.fullmatch(r"(.*?)([0-9]+)([^0-9]*)", label)
    if pattern:
        prefix, number, suffix = pattern.groups()
        start = int(number)
    else:
        prefix, number, suffix, start = label + ".", "", "", 0
    while True:
        start += 1
        serial = str(start).zfill(len(number))
        tail = serial + suffix
        candidate = prefix[: 40 - len(tail)] + tail if len(tail) < 40 else serial
        if candidate not in versions:
            return candidate


@transaction.atomic
def start(user, route=None):
    """Open a draft from the route's active mapping (or the global one) with the next free version label.

    A REST route without its own mapping starts from an empty REST mapping. Attached reference trees are
    pinned to their current source and version, and a route without its own mapping drops the inherited
    tree options. The start is audited.
    """
    pointer = activation.active_pointer(route.pk) if route else None
    if route and not pointer and route.destination.connector_type == "rest":
        raw = {
            "connector": "rest",
            "version": "rest-draft",
            "case_rules": [],
            "lookups": {},
            "profiles": {"standard": {"required": []}, "emergency": {"required": []}},
            "protected_targets": [],
            "never_send": ["attachments", "reporter_phone"],
            "update_types": {"supplementary_information": {"enabled": True}},
            "retry": {"intervals_minutes": [1, 5, 15]},
        }
        encoded = yaml.safe_dump(raw).encode()
        cfg, csvs = build_mapping(encoded, lambda name: b"")
        activation.store_snapshot(cfg, encoded, csvs)
    else:
        cfg = activation.load_snapshot(pointer["hash"]) if pointer else activation.active_mapping()
        raw = yaml.safe_load(base64.b64decode(snapshot(cfg.hash)["yaml"]))
    for table, attached in cfg.reference_trees.items():
        option = raw["lookup_options"][table]
        for spec, tree in zip(option.get("trees", [option]), attached, strict=True):
            spec.update(source=tree["source"], version=tree["version"])
    if route and not pointer:
        raw["lookup_options"] = {}
    raw["version"] = suggested_version(raw["version"], route.pk if route else None)
    draft = MappingDraft.objects.create(
        base_hash=cfg.hash,
        route=route,
        route_base_hash=pointer["hash"] if pointer else "",
        editor=user,
        content=yaml.safe_dump(raw),
    )
    audit(draft, user, "start")
    return draft


def prepared(draft):
    """Build the draft's mapping with the CSV tables of the snapshot it started from.

    Returns the configuration, the YAML bytes and the tables. A REST mapping must belong to a draft on a
    REST route.
    """
    stored = snapshot(draft.base_hash)["csvs"]

    def read_file(name):
        if name not in stored:
            raise OSError("Missing snapshot table")
        return base64.b64decode(stored[name])

    raw = draft.content.encode()
    cfg, csvs = build_mapping(raw, read_file)
    if cfg.connector == "rest" and (not draft.route_id or draft.route.destination.connector_type != "rest"):
        refuse("Select a REST route for this mapping.")
    return cfg, raw, csvs


def destination_options(cfg, schema):
    """For each value table used by a lookup rule, the destination options of the rule's target field.

    A table used by several targets keeps only the options they all share with the same label.
    """
    result = {}
    for rule in cfg.case_rules:
        transform, _, table = rule.transform.partition(":")
        if transform in ("lookup", "multi_lookup"):
            choices = schema.options(rule.target) or {}
            previous = result.get(table)
            result[table] = choices if previous is None else {k: v for k, v in previous.items() if choices.get(k) == v}
    return result


def rest_schema(route):
    """The approved request schema of a REST route's destination, or None."""
    if route is None or route.destination.connector_type != "rest":
        return None
    config = route.destination.connection
    if contract := config.get("request_schema"):
        return RestSchema(contract, config.get("id_field", "id"))
    return None


def dry_run(cfg, kind, sample, *, route=None, schema=None):
    """Prepare a synthetic create or update through the mapping; nothing is stored or sent.

    Without a sample, the example payload under `docs/examples` is used. With a REST schema, the mapped body
    is also checked against it and its issues are added to the result.
    """
    if kind not in ("create", "update"):
        refuse("Choose create or update.")
    if not sample:
        file = "create_referral.json" if kind == "create" else "send_update.json"
        sample = (Path(settings.BASE_DIR) / "docs/examples" / file).read_text(encoding="utf-8")
    _, payload = parse_sample(
        sample.encode("utf-8"),
        kind,
        source_routing=route is not None,
        profile=route.envelope_profile if route else None,
    )
    result = (
        prepare_create(payload, cfg, "SYNTHETIC-PREVIEW", trace=True, route=route)
        if kind == "create"
        else prepare_update(payload, cfg, trace=True, route=route)
    )
    if schema is not None and "body" in result.payload_bundle:
        result.issues.extend(
            Issue(f"destination.{name}", code) for name, code in schema.issues(kind, result.payload_bundle["body"])
        )
    return result


@transaction.atomic
def apply(pk, user, data, discovery=None):
    """Apply one workbench action to a draft under a row lock, and audit it. Returns the draft and any dry run.

    The revision must match, so no edit is lost. Only the editor may edit or submit, approve and reject need
    the approval permission, and each action is allowed only in its state. Any change to the rules, values,
    trees, samples or imported YAML clears the dry-run results. Submission needs every suggestion confirmed
    or dismissed, passing dry runs on the current content for each enabled operation, required fields mapped,
    every source code covered and an unused version label. Approval re-checks the dry runs, needs a different
    approver in production and activates the mapping.
    """
    draft = MappingDraft.objects.select_for_update().get(pk=pk)
    if str(draft.revision) != data.get("revision"):
        refuse("Draft changed. Reload before editing.")
    action = data.get("action")
    required_runs = ("create", "update")
    if draft.route_id:
        required_runs = tuple(
            kind
            for kind, operation in zip(
                required_runs, (OperationType.CREATE_REFERRAL, OperationType.SEND_UPDATE), strict=False
            )
            if operation in draft.route.operation_types
        )
    approval = action in ("approve", "reject")
    if not user.has_perm("primero.approve_mappingdraft" if approval else "primero.change_mappingdraft"):
        raise PermissionDenied
    if not approval and draft.editor_id != user.pk:
        refuse("Only the draft editor may edit or submit it.")
    if draft.state != ("submitted" if approval else "draft"):
        refuse("This action is unavailable in the current state.")
    if action == "approve" and draft.route_id:
        # Serialise review with a concurrent change to the approved connection/schema.
        draft.route.destination = Destination.objects.select_for_update().get(pk=draft.route.destination_id)
    cfg, raw, csvs = prepared(draft)
    schema = rest_schema(draft.route)
    check_stamp = schema.stamp(cfg.hash) if schema else cfg.hash
    content = yaml.safe_load(raw)
    table = data.get("table", "")
    result = None
    affected = []
    if (action == "tree" or action in VALUE_ACTIONS) and table not in cfg.lookups:
        refuse("Unknown value table.")
    if action == "tree":
        selected = data.get("refsets")
        if selected is None:
            selected = [data["refset"]] if data.get("refset") else []
        if (
            not isinstance(selected, list)
            or len(selected) > 10
            or not all(str(item).isascii() and str(item).isdecimal() and len(str(item)) < 19 for item in selected)
        ):
            refuse("Choose no more than ten reference versions.")
        ids = [int(item) for item in selected]
        versions = ReferenceSet.objects.select_related("source").in_bulk(ids)
        if len(versions) != len(ids) or any(
            draft.route_id and ref.source_id != draft.route.source_id for ref in versions.values()
        ):
            refuse("Choose distinct reference versions from the route source.")
        options = content.setdefault("lookup_options", {})
        specs = [
            {"reference_set": versions[pk].name, "source": versions[pk].source.name, "version": versions[pk].version}
            for pk in ids
        ]
        inherited = data.get("inherit") in (True, "yes")
        if not specs:
            options.pop(table, None)
        elif len(specs) == 1:
            options[table] = {**specs[0], "inherit": inherited}
        else:
            options[table] = {"trees": specs, "inherit": inherited}
    elif action in VALUE_ACTIONS:
        affected = edit_values(draft, user, cfg, content, table, action, data)
    elif action == "discover":
        if draft.route_id and draft.route.destination.connector_type == "rest":
            if schema is None:
                refuse("Attach and approve a schema for this REST destination in Connection proposals.")
            discovery = destination_options(cfg, schema), discover_fields(cfg, schema)
        if discovery is None:
            refuse("Read the destination schema from the workbench.")
        draft.options, draft.destination_fields = discovery
    elif action == "sample":
        if not data.get("synthetic"):
            refuse("Confirm that this sample contains synthetic data only.")
        sample = data.get("sample_file") or data.get("sample", "").encode("utf-8")
        save_sample(draft, data.get("kind"), sample)
        draft.checked = {}
    elif action == "import":
        upload_mapping(draft, data.get("yaml", ""))
    elif action == "field":
        rule = edit_rule(draft, cfg, content, data)
        confirm_row(draft, user, "", rule["target"], rule["source"])
    elif action == "suggest":
        add_suggestions(draft, cfg)
    elif action == "dismiss":
        review_id = str(data.get("review_id", ""))
        if review_id.isascii() and review_id.isdecimal() and len(review_id) < 19:
            draft.reviews.filter(pk=int(review_id), confirmed_at=None, score__isnull=False).delete()
    elif action == "dry_run":
        kind = data.get("kind")
        sample = data.get("sample")
        if sample and not data.get("synthetic"):
            refuse("Confirm that the pasted sample contains synthetic data only.")
        if not sample and data.get("use_saved"):
            saved = draft.samples.filter(kind=kind, expires_at__gt=timezone.now()).first()
            if not saved:
                refuse("Upload a synthetic sample of this operation first.")
            sample = json.dumps(read_sample(saved))
        result = dry_run(cfg, kind, sample, route=draft.route, schema=schema)
        if result.ok:
            draft.checked[kind] = check_stamp
        else:
            draft.checked.pop(kind, None)
    elif action == "submit":
        if draft.reviews.filter(confirmed_at=None).exists():
            refuse("Confirm or dismiss every suggestion before submitting.")
        if any(draft.checked.get(k) != check_stamp for k in required_runs):
            if not draft.route_id:
                refuse("Pass create and update dry runs on the current draft first.")
            refuse("Pass dry runs for all enabled operation types on the current draft first.")
        mapped = current_rules(cfg).keys() | set(cfg.consent.values())
        # REST required fields were checked on the body for each operation.
        missing = sorted(
            target
            for target, field in draft.destination_fields.items()
            if schema is None and field["required"] and target not in mapped
        )
        if missing:
            refuse("Map the required destination fields before submitting: " + ", ".join(missing))
        for name in cfg.reference_trees:
            if any(r["origin"] == "unmapped" for r in coverage(cfg, name)):
                refuse("Resolve uncovered source codes before submission.")
        version = data.get("version", cfg.version)
        if (
            not isinstance(version, str)
            or version != version.strip()
            or not (0 < len(version) <= 40)
            or not version.isprintable()
        ):
            refuse("Enter a version label from 1 to 40 printable characters.")
        if version in activation.used_versions(draft.route_id):
            refuse("Choose a version label that has not been activated on this route.")
        if version != cfg.version:
            content["version"] = version
            draft.content = yaml.safe_dump(content)
            updated = prepared(draft)[0]
            new_stamp = schema.stamp(updated.hash) if schema else updated.hash
            draft.checked = {kind: new_stamp for kind, stamp in draft.checked.items() if stamp == check_stamp}
        draft.state = "submitted"
    elif action == "approve":
        if any(draft.checked.get(k) != check_stamp for k in required_runs):
            refuse("The mapping or destination schema changed since it was checked. Return it to the editor.")
        if draft.editor_id == user.pk and activation.is_production():
            refuse("A different approver is required.")
        new = activation.activate_prepared(
            cfg,
            raw,
            csvs,
            by=draft.editor.get_username(),
            approved_by=user.get_username(),
            expected_base=draft.route_base_hash if draft.route_id else draft.base_hash,
            route_id=draft.route_id,
        )
        draft.state = "active"
        draft.activated_hash = new["hash"]
        draft.approver = user
    elif action == "reject":
        comment = data.get("comment", "").strip()
        if not 0 < len(comment) <= 300 or not comment.isprintable():
            refuse("Enter a short review comment.")
        draft.review_comment = comment
        draft.state = "draft"
    else:
        refuse("Unknown action.")
    if action in VALUE_ACTIONS or action in ("tree", "field"):
        draft.content = yaml.safe_dump(content)
        updated = prepared(draft)[0]
        if schema:
            draft.options = destination_options(updated, schema)
        draft.checked = {}
    draft.revision += 1
    draft.save()
    audit(draft, user, action, affected if action in BULK else None)
    return draft, result


def edit_values(draft, user, cfg, content, table, action, data):
    """Save or remove value-table rows (1 to 1,000 distinct known codes) and return the codes affected.

    Saving needs confirmation and an approval reference, and each target must be a discovered destination
    option; each row records who approved it and when. Removing redundant rows is refused if it would
    change any mapping result.
    """
    saving = action in ("row", "rows")
    if action == "row":
        requested = [{"code": data.get("code"), "target": data.get("target")}]
    elif action == "rows":
        requested = data.get("rows")
    elif action == "remove_row":
        requested = [data.get("code")]
    else:
        requested = data.get("codes")
    report = coverage_report(cfg, table)
    redundant = {row["code"] for row in report["redundant"]}
    if action == "remove_redundant" and requested is None:
        requested = sorted(redundant)[:1000]
    if not isinstance(requested, list) or not 1 <= len(requested) <= 1000:
        refuse("Choose between 1 and 1,000 value rows.")
    if saving and not all(isinstance(row, dict) and row.keys() == {"code", "target"} for row in requested):
        refuse("Choose a code and destination option for each row.")
    codes = [row["code"] for row in requested] if saving else requested
    known = {row["code"] for row in report["rows"]} | {sheet["openchs_code"] for sheet in cfg.sheets[table]} | {"*"}
    if not all(isinstance(code, str) and code in known for code in codes) or len(set(codes)) != len(codes):
        refuse("Choose distinct codes from the table.")
    if action == "remove_redundant":
        candidate = without_rows(cfg, table, set(codes))
        if set(codes) - redundant or any(
            resolution_value(cfg, table, code) != resolution_value(candidate, table, code) for code in known
        ):
            refuse("Removing those rows would change a mapping result.")
    existing = content["lookups"][table]
    rows = (
        existing
        if isinstance(existing, dict)
        else {
            item["openchs_code"]: {
                key: value
                for key, value in item.items()
                if key not in ("openchs_code", "openchs_label") and value != ""
            }
            for item in cfg.sheets[table]
            if item.get("primero_id")
        }
    )
    content["lookups"][table] = rows
    if not saving:
        for code in codes:
            rows.pop(code, None)
        draft.reviews.filter(table=table, source_code__in=codes).delete()
        return codes
    choices = draft.options.get(table, {})
    reference = data.get("reference")
    reference = reference.strip() if isinstance(reference, str) else ""
    if not 0 < len(reference) <= 150 or not reference.isprintable() or data.get("confirm") not in (True, "on", "yes"):
        refuse("Confirm the mapping with an approval reference.")
    if not all(isinstance(row["target"], str) and row["target"] in choices for row in requested):
        refuse("Choose a discovered option for each code.")
    for item in requested:
        code, target = item["code"], item["target"]
        rows[code] = {
            "primero_id": target,
            "expected_label": choices[target],
            "approved": True,
            "approved_by": user.get_username(),
            "approved_on": timezone.localdate().isoformat(),
            "ministry_ref": reference,
        }
        confirm_row(draft, user, table, code, target)
    return codes


def audit(draft, user, action, affected=None):
    """Audit a workbench action by draft ID and action; bulk actions add the codes they affected."""
    data = {"draft_id": draft.pk, "reason_code": action}
    if affected is not None:
        data.update(count=len(affected), fields=affected)
    record("mapping_workbench", "operator", user.get_username(), data=data)


def confirm_row(draft, user, table, code, target):
    """Record that the user confirmed this code's or field's target, replacing any pending suggestion."""
    draft.reviews.update_or_create(
        table=table, source_code=code, defaults={"target": target, "confirmed_by": user, "confirmed_at": timezone.now()}
    )


def add_suggestions(draft, cfg):
    """Store field suggestions, and label matches scoring at least 80 for unmapped codes, as pending reviews.

    REST destinations get no label matches, because their option values are not human labels. Existing
    reviews are left as they are.
    """
    suggestions = field_suggestions(draft, cfg, sample_paths(draft))
    # REST enum literals are values, so they cannot be compared to human labels.
    destination_labels = {} if rest_schema(draft.route) else draft.options
    for table, options in destination_labels.items():
        if not options or table not in cfg.reference_trees:
            continue
        for row in coverage(cfg, table):
            if row["origin"] != "unmapped" or row["code"] in cfg.lookups[table]:
                continue
            confidence, target = max((score(row["label"], label), id_) for id_, label in options.items())
            if confidence >= 80:
                suggestions.append({"table": table, "source_code": row["code"], "target": target, "score": confidence})
    for item in suggestions:
        draft.reviews.get_or_create(
            table=item["table"],
            source_code=item["source_code"],
            defaults={"target": item["target"], "score": item["score"]},
        )


def upload_mapping(draft, content):
    """Replace the draft content with an imported mapping YAML that keeps every safeguard of its base.

    Refuses YAML over the upload limit, YAML aliases, and a mapping that drops a protected, never-send or
    reporter target of the mapping the draft started from. Every changed value row and field rule becomes a
    pending review, and the dry-run results are cleared.
    """
    if not content or len(content.encode("utf-8")) > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
        refuse("Choose a mapping YAML within the size limit.")
    try:
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(content)):
            refuse("YAML aliases are not supported in the workbench.")
    except (yaml.YAMLError, RecursionError):
        refuse("Invalid mapping YAML.")
    original = activation._config_from_snapshot(snapshot(draft.base_hash))
    draft.content = content
    try:
        candidate = prepared(draft)[0]
    except (TypeError, ValueError, RecursionError):
        refuse("Invalid mapping YAML.")
    if original.protected_targets - candidate.protected_targets or original.never_send - candidate.never_send:
        refuse("The draft must preserve the active mapping's protected fields.")
    if original.reporter_targets - candidate.reporter_targets:
        refuse("The draft must preserve the active mapping's reporter safeguards.")
    draft.checked = {}
    draft.reviews.all().delete()
    for table, rows in candidate.lookups.items():
        for code, row in rows.items():
            if row != original.lookups.get(table, {}).get(code):
                if len(table) > 120 or len(code) > 128:
                    refuse("Table names and source codes must fit within the workbench limits.")
                draft.reviews.create(table=table, source_code=code, target=row["primero_id"])
    original_rules = {r.target: r for r in original.case_rules}
    changed_rules = [rule for rule in candidate.case_rules if rule.target and rule != original_rules.get(rule.target)]
    for rule in changed_rules:
        if rule.target.split(".")[0] in {"id", "module_id"} or len(rule.target) > 128:
            refuse("The imported field is protected or exceeds the workbench limit.")
        draft.reviews.update_or_create(table="", source_code=rule.target, defaults={"target": rule.source})
