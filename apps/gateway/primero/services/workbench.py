"""Human-reviewed edits to value tables. Only approval publishes a draft."""

import base64
import json
from pathlib import Path

import yaml
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from primero.api.serializers import CreateReferralSerializer, SendUpdateSerializer
from primero.mapping import activation
from primero.mapping.config import MappingConfigError, build_mapping
from primero.mapping.engine import build_create, build_update
from primero.mapping.hierarchy import coverage
from primero.models import GatewayState, MappingDraft, ReferenceSet


def refuse(message):
    raise MappingConfigError([message])


def snapshot(digest):
    return GatewayState.objects.get(key=activation.snapshot_key(digest)).value


def start(user):
    cfg = activation.active_mapping()
    raw = yaml.safe_load(base64.b64decode(snapshot(cfg.hash)["yaml"]))
    for table, tree in cfg.reference_trees.items():
        raw["lookup_options"][table].update(source=tree["source"], version=tree["version"])
    return MappingDraft.objects.create(base_hash=cfg.hash, editor=user, content=yaml.safe_dump(raw))


def prepared(draft):
    stored = snapshot(draft.base_hash)["csvs"]

    def read_file(name):
        if name not in stored:
            raise OSError("Missing snapshot table")
        return base64.b64decode(stored[name])

    raw = draft.content.encode()
    cfg, csvs = build_mapping(raw, read_file)
    return cfg, raw, csvs


def destination_options(cfg, schema):
    result = {}
    for rule in cfg.case_rules:
        transform, _, table = rule.transform.partition(":")
        if transform in ("lookup", "multi_lookup"):
            choices = schema.options(rule.target) or {}
            previous = result.get(table)
            result[table] = choices if previous is None else {k: v for k, v in previous.items() if choices.get(k) == v}
    return result


def dry_run(cfg, kind, sample):
    if kind not in ("create", "update"):
        refuse("Choose create or update.")
    if not sample:
        file = "create_referral.json" if kind == "create" else "send_update.json"
        sample = (Path(settings.BASE_DIR) / "docs/examples" / file).read_text(encoding="utf-8")
    try:
        payload = json.loads(sample)
    except (TypeError, ValueError, RecursionError):
        refuse("Invalid synthetic JSON.")
    serializer = (CreateReferralSerializer if kind == "create" else SendUpdateSerializer)(data=payload)
    if not serializer.is_valid():
        refuse("The sample does not match the operation envelope.")
    return (
        build_create(serializer.validated_data, cfg, "SYNTHETIC-PREVIEW")
        if kind == "create"
        else build_update(serializer.validated_data, cfg)
    )


@transaction.atomic
def apply(pk, user, data, options=None):
    draft = MappingDraft.objects.select_for_update().get(pk=pk)
    if str(draft.revision) != data.get("revision"):
        refuse("Draft changed. Reload before editing.")
    action = data.get("action")
    approval = action in ("approve", "reject")
    if not user.has_perm("primero.approve_mappingdraft" if approval else "primero.change_mappingdraft"):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    if not approval and draft.editor_id != user.pk:
        refuse("Only the draft editor may edit or submit it.")
    if draft.state != ("submitted" if approval else "draft"):
        refuse("This action is unavailable in the current state.")
    cfg, raw, csvs = prepared(draft)
    content = yaml.safe_load(raw)
    table = data.get("table", "")
    result = None
    if action in ("tree", "row", "remove_row") and table not in cfg.lookups:
        refuse("Unknown value table.")
    if action == "tree":
        ref_id = data.get("refset", "")
        ref = (
            ReferenceSet.objects.filter(pk=int(ref_id)).first()
            if ref_id.isascii() and ref_id.isdecimal() and len(ref_id) < 19
            else None
        )
        if ref is None:
            refuse("Choose a reference version.")
        content.setdefault("lookup_options", {})[table] = {
            "reference_set": ref.name,
            "source": ref.source.name,
            "version": ref.version,
            "inherit": data.get("inherit") == "yes",
        }
    elif action in ("row", "remove_row"):
        code = data.get("code", "")
        codes = {r["code"] for r in cfg.reference_trees.get(table, {}).get("rows", [])}
        if code not in codes and code != "*":
            refuse("Choose a code from the tree.")
        if not isinstance(content["lookups"][table], dict):
            content["lookups"][table] = {
                r["openchs_code"]: {
                    k: v for k, v in r.items() if k not in ("openchs_code", "openchs_label") and v != ""
                }
                for r in cfg.sheets[table]
                if r.get("primero_id")
            }
        rows = content["lookups"][table]
        if action == "remove_row":
            rows.pop(code, None)
        else:
            target = data.get("target")
            choices = draft.options.get(table, {})
            reference = data.get("reference", "").strip()
            if (
                target not in choices
                or not 0 < len(reference) <= 150
                or not reference.isprintable()
                or not data.get("confirm")
            ):
                refuse("Choose a discovered option and confirm it with an approval reference.")
            rows[code] = {
                "primero_id": target,
                "expected_label": choices[target],
                "approved": True,
                "approved_by": user.get_username(),
                "approved_on": timezone.localdate().isoformat(),
                "ministry_ref": reference,
            }
    elif action == "discover" and options is not None:
        draft.options = options
    elif action == "dry_run":
        kind = data.get("kind")
        result = dry_run(cfg, kind, data.get("sample"))
        if result.ok:
            draft.checked[kind] = cfg.hash
        else:
            draft.checked.pop(kind, None)
    elif action == "submit":
        if any(draft.checked.get(k) != cfg.hash for k in ("create", "update")):
            refuse("Pass create and update dry runs on the current draft first.")
        for name in cfg.reference_trees:
            if any(r["origin"] == "unmapped" for r in coverage(cfg, name)):
                refuse("Resolve uncovered source codes before submission.")
        draft.state = "submitted"
    elif action == "approve":
        if draft.editor_id == user.pk and activation.is_production():
            refuse("A different approver is required.")
        new = activation.activate_prepared(
            cfg,
            raw,
            csvs,
            by=draft.editor.get_username(),
            approved_by=user.get_username(),
            expected_base=draft.base_hash,
        )
        draft.state = "active"
        draft.activated_hash = new["hash"]
    elif action == "reject":
        draft.state = "draft"
    else:
        refuse("Unknown action.")
    if action in ("tree", "row", "remove_row"):
        draft.content = yaml.safe_dump(content)
        prepared(draft)
        draft.checked = {}
    draft.revision += 1
    draft.save()
    return draft, result
