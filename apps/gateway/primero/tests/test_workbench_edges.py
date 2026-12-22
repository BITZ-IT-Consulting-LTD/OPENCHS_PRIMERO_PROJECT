"""Edge cases of the mapping workbench (System Design Document, section 8.3): guards, validation and views.

Every sample, reference tree and destination here is synthetic; REST destinations use `destination.test`.
"""

import base64
import json
import re
from pathlib import Path

import pytest
import yaml
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from primero.connectors.errors import ConnectorError
from primero.connectors.primero.connector import PrimeroConnector
from primero.connectors.rest_schema import extract_document
from primero.enums import OperationType
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.models import AuditEvent, Destination, MappingDraft, Route, SamplePayload
from primero.services.reference_sets import parse_rows, save_version
from primero.services.workbench import apply, prepared, snapshot, start, suggested_version
from primero.services.workbench_samples import (
    SampleEnvelopeError,
    flatten,
    parse_sample,
    read_sample,
    save_sample,
)

from .test_rest_connector import proposal
from .test_rest_schema import JSON_SCHEMA
from .test_source_routing import add_route, add_source

APPROVAL = {"reference": "Synthetic approval", "confirm": "on"}


def example(settings, kind="create"):
    """The synthetic example payload of an operation, as text."""
    name = "create_referral.json" if kind == "create" else "send_update.json"
    return (Path(settings.BASE_DIR) / "docs/examples" / name).read_text(encoding="utf-8")


def act(draft, user, name, **details):
    """Apply one action to the draft at its current revision, then reload the draft."""
    draft.refresh_from_db()
    outcome = apply(draft.pk, user, {"action": name, "revision": str(draft.revision), **details})
    draft.refresh_from_db()
    return outcome


def refused(draft, user, name, message, **details):
    """Assert the action is refused with the message and leaves the stored draft unchanged."""
    draft.refresh_from_db()
    before = (draft.content, draft.revision, draft.state, dict(draft.checked))
    with pytest.raises(MappingConfigError, match=re.escape(message)):
        act(draft, user, name, **details)
    draft.refresh_from_db()
    assert (draft.content, draft.revision, draft.state, dict(draft.checked)) == before


def content_of(draft):
    draft.refresh_from_db()
    return yaml.safe_load(draft.content)


def tree_rows(text):
    return parse_rows(text.encode(), "csv")


def last_audit():
    return AuditEvent.objects.filter(event_type="mapping_workbench").latest("id").data


def staff_with(django_user_model, username, *codenames):
    """A staff user holding only the named permissions (fresh instance, so no stale permission cache)."""
    user = django_user_model.objects.create_user(username=username, is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return django_user_model.objects.get(pk=user.pk)


def primero_destination(settings, code="wb-primero"):
    """A Primero destination without a usable connection."""
    return Destination.objects.create(
        code=code,
        name="Synthetic Primero",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection={},
    )


def rest_route(settings, *, schema=True, code="wb-rest"):
    """A REST route (create only) whose destination may carry the approved synthetic request schema."""
    source, _ = add_source(code + "-source")
    values = {**proposal(settings), "code": code}
    if schema:
        contract = extract_document(json.dumps(JSON_SCHEMA).encode(), "jsonschema", {})
        values["connection"] = {**values["connection"], "request_schema": contract}
    return add_route(source, code, Destination.objects.create(**values))


@pytest.fixture
def seeded(settings):
    return activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic")


@pytest.fixture
def draft(seeded, admin_user):
    return start(admin_user)


@pytest.fixture
def reviewer(django_user_model):
    return django_user_model.objects.create_superuser(username="synthetic-reviewer")


@pytest.fixture
def source():
    return add_source("wb-tree-source")[0]


def pass_dry_runs(draft, user, kinds=("create", "update")):
    for kind in kinds:
        result = act(draft, user, "dry_run", kind=kind)[1]
        assert result.ok, result.issues


# -- starting a draft -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "used", "expected"),
    [
        ("lesotho-0.2.0", set(), "lesotho-0.2.1"),
        ("lesotho-0.2.0", {"lesotho-0.2.1", "lesotho-0.2.2"}, "lesotho-0.2.3"),
        ("v09-final", set(), "v10-final"),
        ("rest-draft", set(), "rest-draft.1"),
        ("x" * 40, set(), "x" * 39 + "1"),
    ],
)
def test_suggested_version_takes_the_next_unused_label(monkeypatch, label, used, expected):
    """The last number in the label is incremented (or `.1` appended), skipping used labels, within 40 chars."""
    monkeypatch.setattr(activation, "used_versions", lambda route_id: used)
    assert suggested_version(label, None) == expected


@pytest.mark.django_db
def test_start_pins_the_active_tree_version_and_route_drafts_drop_inherited_trees(settings, admin_user, source):
    """A new draft pins the attached tree to the version in the active snapshot, not a newer import.

    A route without its own mapping starts from the global mapping without its tree options.
    """
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic")
    first = save_version(source.pk, "categories", tree_rows("code,label,parent_code\nP,Parent,\n362263,Child,P\n"), "u")
    seed = start(admin_user)
    raw = yaml.safe_load(seed.content)
    raw["lookup_options"] = {"protection_concern": {"reference_set": "categories", "inherit": True}}
    seed.content = yaml.safe_dump(raw)
    seed.save()
    cfg, raw_bytes, csvs = prepared(seed)
    activation.activate_prepared(cfg, raw_bytes, csvs, by="synthetic")
    save_version(source.pk, "categories", tree_rows("code,label,parent_code\nQ,Newer,\n"), "u")

    draft = start(admin_user)
    option = content_of(draft)["lookup_options"]["protection_concern"]
    assert option == {"reference_set": "categories", "inherit": True, "source": source.name, "version": first.version}
    assert {row["code"] for row in prepared(draft)[0].reference_rows["protection_concern"]} == {"P", "362263"}
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "start"}

    route = add_route(source, "wb-primero", primero_destination(settings))
    route_draft = start(admin_user, route)
    assert content_of(route_draft)["lookup_options"] == {}
    assert route_draft.base_hash == activation.active_pointer()["hash"]
    assert route_draft.route_base_hash == ""


@pytest.mark.django_db
def test_rest_route_without_mapping_starts_from_an_empty_rest_mapping(settings, admin_user):
    """A REST route with no mapping gets an empty REST mapping that keeps the safeguards, even without a global one."""
    assert activation.active_pointer() is None
    draft = start(admin_user, rest_route(settings))
    content = content_of(draft)
    assert content["connector"] == "rest"
    assert content["case_rules"] == []
    assert content["version"] == "rest-draft.1"
    assert {"attachments", "reporter_phone"} <= set(content["never_send"])
    assert draft.route_base_hash == ""
    assert prepared(draft)[0].connector == "rest"
    assert activation.active_pointer() is None


# -- guards on every action -------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_only_the_editor_may_edit_and_actions_follow_the_state(draft, admin_user, django_user_model):
    """Another editor is refused, approval needs a submitted draft, and an unknown action is refused."""
    other = django_user_model.objects.create_superuser(username="second-editor")
    refused(draft, other, "dry_run", "Only the draft editor may edit or submit it.", kind="create")
    refused(draft, admin_user, "approve", "This action is unavailable in the current state.")
    refused(draft, admin_user, "launch", "Unknown action.")
    refused(draft, admin_user, "row", "Unknown value table.", table="no_such_table")


@pytest.mark.django_db
def test_editing_needs_change_permission_and_review_needs_approve_permission(seeded, django_user_model, settings):
    """An editor without the approve permission cannot approve; a user without change permission cannot edit."""
    editor = staff_with(django_user_model, "synthetic-editor", "view_mappingdraft", "change_mappingdraft")
    draft = start(editor)
    pass_dry_runs(draft, editor)
    act(draft, editor, "submit")
    with pytest.raises(PermissionDenied):
        act(draft, editor, "approve")
    viewer = staff_with(django_user_model, "synthetic-viewer", "view_mappingdraft")
    with pytest.raises(PermissionDenied):
        act(draft, viewer, "reject", comment="Synthetic comment")
    draft.refresh_from_db()
    assert draft.state == "submitted"


# -- reference trees --------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_tree_selection_is_validated(draft, admin_user, source, settings):
    """At most ten numeric, distinct, existing versions are accepted, and a route only takes its own source's trees."""
    ref = save_version(source.pk, "sexes", tree_rows("code,label,parent_code\n121,Male,\n"), "u")
    limit = "Choose no more than ten reference versions."
    refused(draft, admin_user, "tree", limit, table="sex", refsets=[str(n) for n in range(1, 12)])
    refused(draft, admin_user, "tree", limit, table="sex", refsets=["1x"])
    refused(draft, admin_user, "tree", limit, table="sex", refsets="1")
    distinct = "Choose distinct reference versions from the route source."
    refused(draft, admin_user, "tree", distinct, table="sex", refsets=[ref.pk, ref.pk])
    refused(draft, admin_user, "tree", distinct, table="sex", refsets=[ref.pk + 1000])

    other_source, _ = add_source("wb-other-source")
    route = add_route(other_source, "wb-route", primero_destination(settings))
    route_draft = start(admin_user, route)
    refused(route_draft, admin_user, "tree", distinct, table="sex", refsets=[ref.pk])


@pytest.mark.django_db
def test_several_trees_attach_together_and_an_empty_selection_detaches(draft, admin_user, source):
    """Several versions are stored as `trees`; choosing none removes the table's tree option and clears dry runs."""
    first = save_version(source.pk, "sex-a", tree_rows("code,label,parent_code\n121,Male,\n"), "u")
    second = save_version(source.pk, "sex-b", tree_rows("code,label,parent_code\n122,Female,\n"), "u")
    pass_dry_runs(draft, admin_user)
    act(draft, admin_user, "tree", table="sex", refsets=[str(first.pk), str(second.pk)])
    option = content_of(draft)["lookup_options"]["sex"]
    assert option == {
        "trees": [
            {"reference_set": "sex-a", "source": source.name, "version": first.version},
            {"reference_set": "sex-b", "source": source.name, "version": second.version},
        ],
        "inherit": False,
    }
    assert draft.checked == {}
    assert {row["code"] for row in prepared(draft)[0].reference_rows["sex"]} == {"121", "122"}

    act(draft, admin_user, "tree", table="sex", refset="")
    assert "sex" not in content_of(draft)["lookup_options"]
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "tree"}


# -- value rows -------------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_value_rows_are_validated_before_anything_changes(draft, admin_user):
    """Rows need a list of 1 to 1,000 distinct known codes, a discovered target and a confirmed approval reference."""
    draft.options = {"sex": {"male": "Male", "female": "Female"}}
    draft.save(update_fields=["options"])
    count = "Choose between 1 and 1,000 value rows."
    refused(draft, admin_user, "rows", count, table="sex", rows="121", **APPROVAL)
    refused(draft, admin_user, "rows", count, table="sex", rows=[], **APPROVAL)
    refused(draft, admin_user, "remove_rows", count, table="sex", codes=["121"] * 1001)
    shape = "Choose a code and destination option for each row."
    refused(draft, admin_user, "rows", shape, table="sex", rows=[{"code": "121"}], **APPROVAL)
    codes = "Choose distinct codes from the table."
    refused(draft, admin_user, "row", codes, table="sex", code="999", target="male", **APPROVAL)
    rows = [{"code": "121", "target": "male"}] * 2
    refused(draft, admin_user, "rows", codes, table="sex", rows=rows, **APPROVAL)
    refused(draft, admin_user, "remove_row", codes, table="sex")
    confirm = "Confirm the mapping with an approval reference."
    refused(draft, admin_user, "row", confirm, table="sex", code="121", target="male", confirm="on")
    refused(draft, admin_user, "row", confirm, table="sex", code="121", target="male", reference="Synthetic")
    refused(draft, admin_user, "row", confirm, table="sex", code="121", target="male", reference="a\nb", confirm="on")
    refused(
        draft, admin_user, "row", confirm, table="sex", code="121", target="male", reference="x" * 151, confirm="on"
    )
    option = "Choose a discovered option for each code."
    refused(draft, admin_user, "row", option, table="sex", code="121", target="other", **APPROVAL)
    assert not draft.reviews.exists()


@pytest.mark.django_db
def test_saved_row_records_its_approval_and_removal_drops_its_review(draft, admin_user):
    """A saved row is approved with who, when and the reference; removing it deletes the row and its review."""
    draft.options = {"sex": {"male": "Male", "female": "Female"}}
    draft.save(update_fields=["options"])
    act(draft, admin_user, "row", table="sex", code="122", target="female", **APPROVAL)
    rows = content_of(draft)["lookups"]["sex"]
    assert rows["122"] == {
        "primero_id": "female",
        "expected_label": "Female",
        "approved": True,
        "approved_by": admin_user.get_username(),
        "approved_on": timezone.localdate().isoformat(),
        "ministry_ref": "Synthetic approval",
    }
    assert rows["121"] == {"primero_id": "male", "expected_label": "Male", "approved": True}
    review = draft.reviews.get()
    assert (review.table, review.source_code, review.target) == ("sex", "122", "female")
    assert review.confirmed_by == admin_user and review.confirmed_at is not None
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "row"}

    act(draft, admin_user, "remove_row", table="sex", code="122")
    assert "122" not in content_of(draft)["lookups"]["sex"]
    assert not draft.reviews.exists()


# -- discovery, samples and dry runs ----------------------------------------------------------------------------


@pytest.mark.django_db
def test_discover_needs_a_schema(draft, admin_user, settings):
    """A Primero draft must be given the schema read by the page; a REST route needs an approved request schema."""
    refused(draft, admin_user, "discover", "Read the destination schema from the workbench.")
    rest = start(admin_user, rest_route(settings, schema=False))
    message = "Attach and approve a schema for this REST destination in Connection proposals."
    refused(rest, admin_user, "discover", message)


@pytest.mark.django_db
def test_samples_and_pasted_dry_runs_need_synthetic_confirmation(draft, admin_user, settings):
    """Samples are stored and pasted samples are run only after the editor confirms they are synthetic."""
    raw = example(settings)
    refused(draft, admin_user, "sample", "Confirm that this sample contains synthetic data only.", kind="create")
    message = "Confirm that the pasted sample contains synthetic data only."
    refused(draft, admin_user, "dry_run", message, kind="create", sample=raw)
    refused(draft, admin_user, "dry_run", "Choose create or update.", kind="delete")
    assert not SamplePayload.objects.exists()


@pytest.mark.django_db
def test_dry_run_with_saved_sample_needs_an_unexpired_sample(draft, admin_user, settings):
    """`use_saved` runs the stored sample of that kind; a missing or expired sample is refused."""
    missing = "Upload a synthetic sample of this operation first."
    refused(draft, admin_user, "dry_run", missing, kind="create", use_saved="yes")
    act(draft, admin_user, "sample", kind="create", sample=example(settings), synthetic="yes")
    _, result = act(draft, admin_user, "dry_run", kind="create", use_saved="yes")
    assert result.ok
    assert draft.checked == {"create": prepared(draft)[0].hash}
    SamplePayload.objects.update(expires_at=timezone.now())
    refused(draft, admin_user, "dry_run", missing, kind="create", use_saved="yes")


@pytest.mark.django_db
def test_failing_dry_run_withdraws_an_earlier_pass(draft, admin_user, settings):
    """A dry run with issues removes that kind from the passed checks, so the draft cannot be submitted."""
    pass_dry_runs(draft, admin_user)
    sample = json.loads(example(settings))
    sample["case"]["clients"][0]["contact_sex_id"] = "999"
    _, result = act(draft, admin_user, "dry_run", kind="create", sample=json.dumps(sample), synthetic="yes")
    assert [issue.path for issue in result.issues] == ["case.clients[0].contact_sex_id"]
    assert set(draft.checked) == {"update"}
    refused(draft, admin_user, "submit", "Pass create and update dry runs on the current draft first.")


# -- submission, approval and rejection -------------------------------------------------------------------------


@pytest.mark.django_db
def test_submit_needs_required_fields_covered_codes_and_a_fresh_version(seeded, draft, admin_user, source):
    """Submission refuses unmapped required fields, invalid or used labels, and uncovered tree codes."""
    pass_dry_runs(draft, admin_user)
    draft.destination_fields = {
        "custom_required": {"type": "text_field", "required": True},
        "custom_optional": {"type": "text_field", "required": False},
        "name_first": {"type": "text_field", "required": True},
    }
    draft.save(update_fields=["destination_fields"])
    message = "Map the required destination fields before submitting: custom_required"
    refused(draft, admin_user, "submit", message)
    draft.destination_fields = {}
    draft.save(update_fields=["destination_fields"])
    label = "Enter a version label from 1 to 40 printable characters."
    for version in (" padded", "", "x" * 41, "tab\tlabel"):
        refused(draft, admin_user, "submit", label, version=version)
    used = "Choose a version label that has not been activated on this route."
    refused(draft, admin_user, "submit", used, version=seeded["version"])

    ref = save_version(source.pk, "sexes", tree_rows("code,label,parent_code\n121,Male,\nZ1,Unlisted,\n"), "u")
    act(draft, admin_user, "tree", table="sex", refsets=[str(ref.pk)])
    pass_dry_runs(draft, admin_user)
    refused(draft, admin_user, "submit", "Resolve uncovered source codes before submission.")


@pytest.mark.django_db
def test_submit_with_a_new_label_keeps_the_checks_and_approval_activates_it(draft, admin_user, reviewer, seeded):
    """A new label at submission is written into the draft, the passed checks carry over, and approval activates it."""
    pass_dry_runs(draft, admin_user)
    act(draft, admin_user, "submit", version="synthetic-2.0")
    assert draft.state == "submitted"
    assert content_of(draft)["version"] == "synthetic-2.0"
    assert draft.checked == dict.fromkeys(("create", "update"), prepared(draft)[0].hash)
    act(draft, reviewer, "approve")
    assert draft.state == "active" and draft.approver == reviewer
    pointer = activation.active_pointer()
    assert (pointer["version"], pointer["hash"]) == ("synthetic-2.0", draft.activated_hash)
    assert pointer["hash"] != seeded["hash"]
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "approve"}


@pytest.mark.django_db
def test_reject_needs_a_short_comment_and_returns_the_draft(draft, admin_user, reviewer):
    """A rejection needs a printable comment of 1 to 300 characters and returns the draft to its editor."""
    pass_dry_runs(draft, admin_user)
    act(draft, admin_user, "submit")
    message = "Enter a short review comment."
    for comment in ("   ", "x" * 301, "line\nbreak"):
        refused(draft, reviewer, "reject", message, comment=comment)
    act(draft, reviewer, "reject", comment="  Synthetic: repeat the checks  ")
    assert (draft.state, draft.review_comment) == ("draft", "Synthetic: repeat the checks")
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "reject"}
    pass_dry_runs(draft, admin_user)


@pytest.mark.django_db
def test_route_draft_needs_only_its_enabled_operations_and_activates_on_the_route(
    seeded, settings, admin_user, reviewer, source
):
    """A create-only route needs only the create dry run; approval activates the route, not the global mapping."""
    route = add_route(source, "wb-primero", primero_destination(settings))
    draft = start(admin_user, route)
    refused(draft, admin_user, "submit", "Pass dry runs for all enabled operation types on the current draft first.")
    pass_dry_runs(draft, admin_user, kinds=("create",))
    act(draft, admin_user, "submit")
    act(draft, reviewer, "approve")
    assert draft.state == "active"
    assert activation.active_pointer(route.pk)["hash"] == draft.activated_hash
    assert activation.active_pointer()["hash"] == seeded["hash"]


@pytest.mark.django_db
def test_rest_draft_checks_the_schema_and_approval_rechecks_a_changed_schema(settings, admin_user, reviewer):
    """REST discovery and dry runs use the approved schema; a schema change after submission blocks approval."""
    route = rest_route(settings)
    draft = start(admin_user, route)
    act(draft, admin_user, "discover")
    assert draft.destination_fields == {
        "sex": {"type": "select_box", "required": False},
        "subject": {"type": "text_field", "required": True},
    }
    _, result = act(draft, admin_user, "dry_run", kind="create")
    assert {"path": "destination.subject", "code": "schema_required"} in [i.as_dict() for i in result.issues]
    assert draft.checked == {}
    act(draft, admin_user, "sample", kind="create", sample=example(settings), synthetic="yes")
    act(draft, admin_user, "field", target="subject", source="case.narrative", transform="trim", confirm="yes")
    assert content_of(draft)["case_rules"] == [{"target": "subject", "source": "case.narrative", "transform": "trim"}]
    assert draft.options == {}
    pass_dry_runs(draft, admin_user, kinds=("create",))
    act(draft, admin_user, "submit")

    destination = route.destination
    changed = {**JSON_SCHEMA, "required": ["id", "subject", "sex"]}
    contract = extract_document(json.dumps(changed).encode(), "jsonschema", {})
    destination.connection = {**destination.connection, "request_schema": contract}
    destination.save(update_fields=["connection"])
    message = "The mapping or destination schema changed since it was checked. Return it to the editor."
    refused(draft, reviewer, "approve", message)
    assert activation.active_pointer(route.pk) is None


# -- suggestions ------------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_label_suggestions_cover_only_unmapped_tree_codes_and_can_be_dismissed(draft, admin_user, source):
    """Unmapped tree codes whose label scores at least 80 against an option become pending suggestions.

    Codes with a row, low scores and tables without a tree get none. Dismissing removes only pending suggestions.
    """
    rows = "code,label,parent_code\nS1,Physical abuse,\nS2,Completely unrelated words,\n362420,Neglect,\n"
    ref = save_version(source.pk, "concerns", tree_rows(rows), "u")
    act(draft, admin_user, "tree", table="protection_concern", refsets=[str(ref.pk)])
    draft.options = {
        "protection_concern": {"physical_abuse": "Physical Abuse!", "neglect": "Neglect"},
        "sex": {"male": "Male"},
        "location": {},
    }
    draft.save(update_fields=["options"])
    act(draft, admin_user, "suggest")
    suggestion = draft.reviews.get()
    assert (suggestion.table, suggestion.source_code, suggestion.target) == (
        "protection_concern",
        "S1",
        "physical_abuse",
    )
    assert suggestion.score == 100 and suggestion.confirmed_at is None

    act(draft, admin_user, "row", table="sex", code="121", target="male", **APPROVAL)
    confirmed = draft.reviews.get(table="sex")
    for review_id in ("not-a-number", str(confirmed.pk)):
        act(draft, admin_user, "dismiss", review_id=review_id)
    assert draft.reviews.count() == 2
    act(draft, admin_user, "dismiss", review_id=str(suggestion.pk))
    assert list(draft.reviews.values_list("pk", flat=True)) == [confirmed.pk]
    assert last_audit() == {"draft_id": draft.pk, "reason_code": "dismiss"}


# -- field rules ------------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_field_rules_are_validated(draft, admin_user, settings):
    """A field rule needs a discovered editable target, sample paths, a supported transform and confirmation."""
    draft.destination_fields = {
        "narrative_text": {"type": "textarea", "required": False},
        "status": {"type": "text_field", "required": False},
        "sex": {"type": "select_box", "required": True},
    }
    draft.save(update_fields=["destination_fields"])
    rule = {"target": "narrative_text", "source": "case.narrative", "transform": "trim", "confirm": "yes"}
    editable = "Choose a discovered, editable destination field."
    refused(draft, admin_user, "field", editable, **{**rule, "target": "not_discovered"})
    refused(draft, admin_user, "field", editable, **{**rule, "target": "status"})
    paths = "Choose source paths from a synthetic sample."
    refused(draft, admin_user, "field", paths, **rule)
    act(draft, admin_user, "sample", kind="create", sample=example(settings), synthetic="yes")
    refused(draft, admin_user, "field", paths, **{**rule, "source": "|".join(["case.narrative"] * 9)})
    refused(draft, admin_user, "field", paths, **{**rule, "source": "case.not_in_sample"})
    transform = "Choose a supported transform."
    refused(draft, admin_user, "field", transform, **{**rule, "transform": "constant"})
    refused(draft, admin_user, "field", transform, **{**rule, "transform": "eval"})
    refused(draft, admin_user, "field", "Choose a value table.", **{**rule, "transform": "lookup", "lookup": "nope"})
    argument = "Invalid transform argument."
    refused(draft, admin_user, "field", argument, **{**rule, "transform": "note_entry", "argument": "x" * 121})
    refused(draft, admin_user, "field", argument, **{**rule, "transform": "note_entry", "argument": "a\x00b"})
    refused(draft, admin_user, "field", "Confirm the field rule before saving.", **{**rule, "confirm": ""})


@pytest.mark.django_db
def test_field_rules_add_or_replace_one_rule_per_target(draft, admin_user, settings):
    """A new target gets an appended rule; an existing target's rule is replaced in place, keeping its source paths."""
    draft.destination_fields = {
        "narrative_text": {"type": "textarea", "required": False},
        "sex": {"type": "select_box", "required": True},
        "telephone_current": {"type": "text_field", "required": False},
    }
    draft.save(update_fields=["destination_fields"])
    before = content_of(draft)["case_rules"]
    # The existing rule's source is accepted without any sample.
    act(
        draft,
        admin_user,
        "field",
        target="telephone_current",
        source="case.clients[0].contact_phone",
        transform="digits_only",
        confirm="yes",
    )
    act(draft, admin_user, "sample", kind="create", sample=example(settings), synthetic="yes")
    act(
        draft,
        admin_user,
        "field",
        target="sex",
        source="case.clients[0].contact_sex_id",
        transform="multi_lookup",
        lookup="sex",
        confirm="yes",
    )
    act(
        draft,
        admin_user,
        "field",
        target="narrative_text",
        source="case.narrative",
        transform="note_entry",
        argument=" Synthetic heading ",
        confirm="yes",
    )
    rules = {rule["target"]: rule for rule in content_of(draft)["case_rules"] if rule["target"]}
    assert len(content_of(draft)["case_rules"]) == len(before) + 1
    assert rules["telephone_current"]["transform"] == "digits_only"
    assert rules["sex"] == {
        "target": "sex",
        "source": "case.clients[0].contact_sex_id",
        "transform": "multi_lookup:sex",
    }
    assert rules["narrative_text"]["transform"] == "note_entry:Synthetic heading"
    targets = dict(draft.reviews.filter(table="").values_list("source_code", "target"))
    assert targets == {
        "telephone_current": "case.clients[0].contact_phone",
        "sex": "case.clients[0].contact_sex_id",
        "narrative_text": "case.narrative",
    }


@pytest.mark.django_db
def test_field_suggestions_need_a_compatible_well_scoring_sample_path(draft, admin_user, settings):
    """Only unmapped fields get a suggestion, from a path of a compatible type scoring at least 75."""
    draft.destination_fields = {
        "narrative": {"type": "textarea", "required": False},
        "telephone_current": {"type": "text_field", "required": False},
        "zzqq": {"type": "text_field", "required": False},
        "count_of_things": {"type": "numeric_field", "required": False},
    }
    draft.save(update_fields=["destination_fields"])
    act(draft, admin_user, "sample", kind="create", sample=example(settings), synthetic="yes")
    act(draft, admin_user, "suggest")
    assert list(draft.reviews.values_list("table", "source_code", "target", "score")) == [
        ("", "narrative", "case.narrative", 100)
    ]


# -- importing a mapping ----------------------------------------------------------------------------------------


def base_yaml(draft):
    return yaml.safe_load(base64.b64decode(snapshot(draft.base_hash)["yaml"]))


@pytest.mark.django_db
def test_import_refuses_unsafe_or_invalid_yaml(draft, admin_user, settings):
    """Imports over the size limit, with aliases or invalid YAML, or for the wrong connector are refused."""
    size = "Choose a mapping YAML within the size limit."
    refused(draft, admin_user, "import", size, yaml="")
    invalid = "Invalid mapping YAML."
    refused(draft, admin_user, "import", "YAML aliases are not supported in the workbench.", yaml="a: &x 1\nb: *x\n")
    refused(draft, admin_user, "import", invalid, yaml="a: [")
    refused(
        draft, admin_user, "import", invalid, yaml=re.sub(r"(?m)^version: .*$", "version: 2020-13-45", draft.content)
    )
    missing = base_yaml(draft)
    missing["lookups"]["sex"] = "lesotho/missing.csv"
    refused(draft, admin_user, "import", "cannot read file 'lesotho/missing.csv'", yaml=yaml.safe_dump(missing))
    rest = start(admin_user, rest_route(settings))
    refused(draft, admin_user, "import", "Select a REST route for this mapping.", yaml=rest.content)
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 100
    refused(draft, admin_user, "import", size, yaml=draft.content)


@pytest.mark.django_db
def test_import_must_keep_the_base_safeguards(draft, admin_user):
    """An import may not drop a protected, never-send or reporter target, or touch `id` or oversized names."""
    protected = "The draft must preserve the active mapping's protected fields."
    for key, value in (("protected_targets", "status"), ("never_send", "token")):
        content = base_yaml(draft)
        content[key].remove(value)
        refused(draft, admin_user, "import", protected, yaml=yaml.safe_dump(content))
    content = base_yaml(draft)
    content["reporter_targets"].remove("reporter_phone")
    refused(draft, admin_user, "import", "reporter safeguards", yaml=yaml.safe_dump(content))
    content = base_yaml(draft)
    content["case_rules"].append({"target": "id", "source": "case.id", "transform": "trim"})
    refused(draft, admin_user, "import", "The imported field is protected", yaml=yaml.safe_dump(content))
    content = base_yaml(draft)
    content["lookups"]["t" * 121] = {"A": {"primero_id": "a", "expected_label": "A", "approved": False}}
    refused(draft, admin_user, "import", "must fit within the workbench limits", yaml=yaml.safe_dump(content))


@pytest.mark.django_db
def test_import_turns_every_changed_row_and_rule_into_a_pending_review(draft, admin_user):
    """Changed value rows and field rules become pending reviews, earlier reviews go and dry runs are cleared."""
    pass_dry_runs(draft, admin_user)
    draft.options = {"sex": {"male": "Male"}}
    draft.save(update_fields=["options"])
    act(draft, admin_user, "row", table="sex", code="121", target="male", **APPROVAL)
    content = base_yaml(draft)
    content["lookups"]["sex"] = {
        "121": {"primero_id": "male", "expected_label": "Male", "approved": True},
        "122": {"primero_id": "other", "expected_label": "Other", "approved": False},
    }
    rule = next(rule for rule in content["case_rules"] if rule["target"] == "telephone_current")
    rule["transform"] = "digits_only"
    act(draft, admin_user, "import", yaml=yaml.safe_dump(content))
    pending = set(draft.reviews.values_list("table", "source_code", "target", "confirmed_at"))
    assert pending == {("sex", "122", "other", None), ("", "telephone_current", "case.clients[0].contact_phone", None)}
    assert draft.checked == {}
    refused(draft, admin_user, "submit", "Confirm or dismiss every suggestion before submitting.")


# -- samples ----------------------------------------------------------------------------------------------------


def test_parse_sample_refuses_unusable_input(settings):
    """Wrong kinds, non-bytes, oversized or deep input, invalid UTF-8 or JSON, and NaN are refused."""
    cases = [
        (b"{}", "delete", "Choose create or update."),
        ("{}", "create", "Sample exceeds the size or depth limit."),
        (b"[" * 40 + b"]" * 40, "create", "Sample exceeds the size or depth limit."),
        (b"{", "create", "Invalid synthetic JSON."),
        (b"\xff", "create", "Invalid synthetic JSON."),
        (b'{"case": NaN}', "create", "Invalid synthetic JSON."),
        (b'{"case": Infinity}', "update", "Invalid synthetic JSON."),
    ]
    for raw, kind, message in cases:
        with pytest.raises(MappingConfigError) as exc:
            parse_sample(raw, kind)
        assert exc.value.problems == [message]
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 10
    with pytest.raises(MappingConfigError, match="size or depth"):
        parse_sample(b'{"case": {"id": "1"}}', "create")


def test_parse_sample_keeps_the_payload_and_issues_of_an_envelope_mismatch():
    """Valid JSON that fails the envelope raises SampleEnvelopeError with the payload and field issues."""
    with pytest.raises(SampleEnvelopeError) as exc:
        parse_sample(b'{"case": {}}', "create")
    assert exc.value.problems == ["The sample does not match the operation envelope."]
    assert exc.value.payload == {"case": {}}
    assert exc.value.issues


@pytest.mark.django_db
def test_stored_sample_is_bound_to_its_draft_and_kind(draft, admin_user, settings):
    """A sample row moved to another draft or relabelled as another kind cannot be read."""
    save_sample(draft, "create", example(settings).encode())
    other = start(admin_user)
    message = "Stored sample could not be read. Replace it with a synthetic sample."
    SamplePayload.objects.update(kind="update")
    with pytest.raises(MappingConfigError, match=re.escape(message)):
        read_sample(SamplePayload.objects.get())
    SamplePayload.objects.update(kind="create", draft=other)
    with pytest.raises(MappingConfigError, match=re.escape(message)):
        read_sample(SamplePayload.objects.get())
    SamplePayload.objects.update(draft=draft)
    assert read_sample(SamplePayload.objects.get())["case"]["id"] == "900001"


def test_flatten_offers_only_engine_paths_under_case_and_referral():
    """Paths follow the engine syntax: keys outside it, nested list items and other roots are left out."""
    payload = {
        "case": {"a": [1, [2]], "bad key": 1, "x[0]": 2, "n": None, "flag": True, "o": {"f": 1.5}},
        "other": {"secret": "value"},
    }
    assert flatten(payload) == {
        "case": "object",
        "case.a": "array",
        "case.a[0]": "number",
        "case.a[1]": "array",
        "case.n": "null",
        "case.flag": "boolean",
        "case.o": "object",
        "case.o.f": "number",
    }


# -- views ------------------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_index_needs_permissions_and_a_configured_route(admin_client, django_user_model, seeded, source, settings):
    """Listing needs the view permission, starting a draft the add permission, and a route must be configured."""
    url = reverse("gateway-workbench")
    page = admin_client.get(url)
    assert page.status_code == 200
    assert page.context["title"] == "Mapping workbench"
    legacy = Route.objects.create(
        source=source, code="wb-legacy", destination=primero_destination(settings), legacy=True
    )
    for value in ("abc", "99999", str(legacy.pk)):
        response = admin_client.post(url, {"route": value})
        assert (response.status_code, response.content) == (400, b"Choose a configured route.")
    assert not MappingDraft.objects.exists()

    admin_client.force_login(django_user_model.objects.create_user(username="no-perms", is_staff=True))
    assert admin_client.get(url).status_code == 403
    admin_client.force_login(staff_with(django_user_model, "viewer", "view_mappingdraft"))
    assert admin_client.get(url).status_code == 200
    assert admin_client.post(url).status_code == 403
    assert not MappingDraft.objects.exists()


@pytest.mark.django_db
def test_detail_refuses_unreadable_drafts_and_unknown_tables(admin_client, draft):
    """A draft whose pinned tree is gone, or an unknown table, is a 400 rather than a server error."""
    url = reverse("gateway-draft", args=[draft.pk])
    assert admin_client.get(url, {"table": "nope"}).content == b"Unknown table."
    content = yaml.safe_load(draft.content)
    content["lookup_options"] = {"sex": {"reference_set": "missing-set"}}
    draft.content = yaml.safe_dump(content)
    draft.save(update_fields=["content"])
    response = admin_client.get(url)
    assert response.status_code == 400
    assert b"cannot be opened" in response.content


@pytest.mark.django_db
def test_detail_form_posts_lists_and_filters_unmapped_rows(admin_client, admin_user, draft, source):
    """Tree versions and codes are posted as lists, the page returns to the edited section and filters unmapped rows."""
    ref = save_version(source.pk, "sexes", tree_rows("code,label,parent_code\n121,Male,\nZ1,Unlisted,\n"), "u")
    url = reverse("gateway-draft", args=[draft.pk]) + "?table=sex"

    def post(action, **extra):
        draft.refresh_from_db()
        return admin_client.post(url, {"action": action, "revision": str(draft.revision), **extra})

    response = post("tree", refsets=[str(ref.pk)], tree_picker="1")
    assert response.status_code == 302 and response.url.endswith("#value-mapping")
    assert content_of(draft)["lookup_options"]["sex"]["reference_set"] == "sexes"
    draft.options = {"sex": {"male": "Male"}}
    draft.save(update_fields=["options"])
    assert post("row", code="121", target="male", **APPROVAL).status_code == 302
    assert [row["code"] for row in admin_client.get(url).context["tree"]] == ["121", "Z1"]
    page = admin_client.get(url + "&unmapped=1")
    assert [row["code"] for row in page.context["tree"]] == ["Z1"]
    assert page.context["attached_versions"] == {ref.pk}
    assert "no-store" in page["Cache-Control"]
    assert post("remove_rows", codes=["121"]).status_code == 302
    assert "121" not in content_of(draft)["lookups"]["sex"]
    assert post("dry_run", kind="create").context["preview"]


@pytest.mark.django_db
def test_detail_reports_import_discovery_and_sample_problems(admin_client, draft, monkeypatch, settings):
    """Undecodable imports, unreadable schemas and unreadable samples are reported without changing the draft."""
    url = reverse("gateway-draft", args=[draft.pk])
    bad = SimpleUploadedFile("mapping.yaml", b"\xff\xfe")
    response = admin_client.post(url, {"action": "import", "revision": "1", "mapping_file": bad})
    assert (response.status_code, response.content) == (400, b"Mapping file must use UTF-8.")

    def unreachable(*_):
        raise ConnectorError("synthetic outage")

    monkeypatch.setattr(PrimeroConnector, "discover", unreachable)
    page = admin_client.post(url, {"action": "discover", "revision": "1"})
    assert page.context["error"] == "Destination schema could not be read."
    draft.refresh_from_db()
    assert (draft.revision, draft.destination_fields) == (1, {})

    save_sample(draft, "create", example(settings).encode())
    SamplePayload.objects.update(kind="update")
    page = admin_client.get(url)
    assert page.context["error"] == "Stored sample could not be read. Replace it with a synthetic sample."
    assert page.context["paths"] == []


@pytest.mark.django_db
def test_detail_discovery_is_for_the_editor_and_needs_a_usable_route_destination(
    admin_client, admin_user, django_user_model, seeded, source, settings
):
    """Only the editor may read a Primero schema, an unusable route destination is reported, and the page
    offers only reference versions of the route's own source.
    """
    own = save_version(source.pk, "sexes", tree_rows("code,label,parent_code\n121,Male,\n"), "u")
    other_source, _ = add_source("wb-other-source")
    save_version(other_source.pk, "sexes", tree_rows("code,label,parent_code\n121,Male,\n"), "u")
    route = add_route(source, "wb-primero", primero_destination(settings))
    draft = start(admin_user, route)
    url = reverse("gateway-draft", args=[draft.pk])
    page = admin_client.post(url, {"action": "discover", "revision": "1"})
    assert page.context["error"] == "The route destination is unavailable."
    assert [item.pk for item in page.context["sets"]] == [own.pk]
    draft.refresh_from_db()
    assert (draft.revision, draft.destination_fields) == (1, {})
    admin_client.force_login(django_user_model.objects.create_superuser(username="not-the-editor"))
    assert admin_client.post(url, {"action": "discover", "revision": "1"}).status_code == 403


@pytest.mark.django_db
def test_export_needs_view_permission_and_an_active_route_mapping(
    admin_client, django_user_model, seeded, source, settings
):
    """Export returns the active YAML of the default mapping or a route; a route without a mapping is a 400."""
    url = reverse("gateway-mapping-export")
    route = add_route(source, "wb-primero", primero_destination(settings))
    assert admin_client.get(url, {"route": "abc"}).content == b"Choose a configured route."
    response = admin_client.get(url, {"route": str(route.pk)})
    assert (response.status_code, response.content) == (400, b"The route has no active mapping.")
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic", route_id=route.pk)
    response = admin_client.get(url, {"route": str(route.pk)})
    assert response.status_code == 200
    assert response["Content-Disposition"] == 'attachment; filename="active-mapping.yaml"'
    assert yaml.safe_load(response.content)["version"] == seeded["version"]
    admin_client.force_login(django_user_model.objects.create_user(username="no-perms", is_staff=True))
    assert admin_client.get(url).status_code == 403


@pytest.mark.django_db
def test_rollback_needs_approve_permission_and_a_known_snapshot(admin_client, admin_user, django_user_model, seeded):
    """Rollback takes a full previously activated hash, restores it, and is audited; others are refused."""
    cfg, raw, csvs = prepared(start(admin_user))
    activation.activate_prepared(cfg, raw, csvs, by="synthetic")
    url = reverse("gateway-mapping-rollback")
    assert admin_client.post(url, {"hash": "xyz"}).content == b"Choose a previously activated snapshot."
    assert admin_client.post(url, {"hash": seeded["hash"].upper()}).status_code == 400
    response = admin_client.post(url, {"hash": "0" * 64})
    assert (response.status_code, response.content) == (400, b"The selected historical mapping is unavailable.")
    assert activation.active_pointer()["hash"] == cfg.hash

    viewer = staff_with(django_user_model, "viewer", "view_mappingdraft")
    admin_client.force_login(viewer)
    assert admin_client.post(url, {"hash": seeded["hash"]}).status_code == 403
    assert activation.active_pointer()["hash"] == cfg.hash

    admin_client.force_login(admin_user)
    assert admin_client.post(url, {"hash": seeded["hash"]}).url == reverse("gateway-workbench")
    assert activation.active_pointer()["hash"] == seeded["hash"]
    event = AuditEvent.objects.filter(event_type="config_loaded").latest("id")
    assert (event.data["reason_code"], event.data["mapping_hash"]) == ("rollback", seeded["hash"])


@pytest.mark.django_db
def test_draft_api_validates_the_request_and_reports_issues(admin_client, draft, django_user_model):
    """The JSON API takes an object of string values, reports refusals as issues and returns the dry-run preview."""
    url = reverse("gateway-draft-api", args=[draft.pk])

    def post(body):
        return admin_client.post(url, body, content_type="application/json")

    assert post("{").json() == {"error": "Invalid JSON."}
    assert post([]).json() == {"error": "Expected an object of form values."}
    response = post({"action": "dry_run", "revision": 1})
    assert (response.status_code, response.json()) == (400, {"error": "Expected an object of form values."})
    response = post({"action": "dry_run", "revision": "1", "kind": "delete"})
    assert (response.status_code, response.json()) == (400, {"issues": ["Choose create or update."]})
    response = post({"action": "dry_run", "revision": "1", "kind": "create"})
    body = response.json()
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert (body["revision"], body["checked"], body["preview"]["issues"]) == (2, ["create"], [])
    assert body["preview"]["bodies"]
    admin_client.force_login(django_user_model.objects.create_user(username="no-perms", is_staff=True))
    assert admin_client.get(url).status_code == 403


@pytest.mark.django_db
def test_route_requiring_both_operations_needs_both_dry_runs(seeded, settings, admin_user, source):
    """A route enabled for create and update needs both dry runs before submission."""
    route = add_route(source, "wb-both", primero_destination(settings))
    route.operation_types = [OperationType.CREATE_REFERRAL, OperationType.SEND_UPDATE]
    route.save(update_fields=["operation_types"])
    draft = start(admin_user, route)
    pass_dry_runs(draft, admin_user, kinds=("create",))
    refused(draft, admin_user, "submit", "Pass dry runs for all enabled operation types on the current draft first.")


@pytest.mark.django_db
def test_route_discovery_reads_the_schema_through_the_route_destination(
    admin_client, admin_user, seeded, source, settings, monkeypatch
):
    """A route draft reads the Primero schema with a client built from its own destination's connection."""
    from primero.connectors.primero.config import PrimeroConfig
    from primero.mapping.drift import PrimeroSchema

    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", "SYNTHETIC_PRIMERO_TOKEN")})
    monkeypatch.setenv("SYNTHETIC_PRIMERO_TOKEN", "synthetic-token")
    destination = Destination.objects.create(
        code="wb-configured",
        name="Synthetic Primero",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection={
            "base_url": "https://destination.test",
            "auth_mode": "bearer",
            "secret_env": "SYNTHETIC_PRIMERO_TOKEN",
        },
    )
    route_client = object()
    monkeypatch.setattr(PrimeroConfig, "make_client", lambda _: route_client)
    form = {
        "module_ids": ["primeromodule-cp"],
        "fields": [
            {"name": "sex", "type": "select_box", "option_strings_text": [{"id": "male", "display_text": "Male"}]}
        ],
    }
    clients = []

    def discover(connector, module_id):
        clients.append((connector.client, module_id))
        return PrimeroSchema([form], [], [], module_id), []

    monkeypatch.setattr(PrimeroConnector, "discover", discover)
    draft = start(admin_user, add_route(source, "wb-primero", destination))
    response = admin_client.post(reverse("gateway-draft", args=[draft.pk]), {"action": "discover", "revision": "1"})
    assert response.status_code == 302
    assert clients == [(route_client, "primeromodule-cp")]
    draft.refresh_from_db()
    assert draft.options["sex"] == {"male": "Male"}
    assert "sex" in draft.destination_fields


@pytest.mark.django_db
def test_value_edit_on_a_worksheet_table_keeps_the_worksheet_rows(settings, admin_user):
    """A draft of a CSV-backed mapping is built from the snapshot tables; saving a row keeps the other rows."""
    activation.activate(Path(settings.BASE_DIR) / "primero/config/lesotho.mapping.yaml", by="synthetic")
    draft = start(admin_user)
    assert content_of(draft)["lookups"]["sex"] == "lesotho/sex.csv"
    draft.options = {"sex": {"male": "Male", "female": "Female"}}
    draft.save(update_fields=["options"])
    act(draft, admin_user, "row", table="sex", code="361947", target="female", **APPROVAL)
    rows = content_of(draft)["lookups"]["sex"]
    assert rows["121"] == {"primero_id": "male", "expected_label": "Male", "approved": False}
    assert rows["122"] == {"primero_id": "female", "expected_label": "Female", "approved": False}
    assert rows["361947"]["approved"] is True and rows["361947"]["ministry_ref"] == "Synthetic approval"
    assert prepared(draft)[0].lookups["sex"]["361947"]["primero_id"] == "female"
