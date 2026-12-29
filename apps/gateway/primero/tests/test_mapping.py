from pathlib import Path

import pytest
import yaml
from django.conf import settings

from primero.mapping.config import MappingConfigError, load_mapping
from primero.mapping.engine import build_create, build_update, resolve_path

from .factories import referral_body

CONFIG_DIR = Path(settings.BASE_DIR) / "primero" / "config"
REF = "LSR-TEST"


@pytest.fixture
def cfg():
    return load_mapping(CONFIG_DIR / "mock.mapping.yaml")


def issues(result):
    return {(i.path, i.code) for i in result.issues}


def test_appendix_a_example_maps_to_primero_fields(cfg):
    result = build_create(referral_body(), cfg, REF)
    assert result.ok, result.issues
    data = result.payload_bundle["case"]["data"]
    assert data["name_first"] == "Test"
    assert data["name_middle"] == "Child"
    assert data["name_last"] == "Example"
    assert data["sex"] == "female"
    assert data["age"] == 12 and "estimated" not in data
    assert data["protection_concerns"] == ["physical_abuse"]
    assert data["location_current"] == "LS0107"
    assert data["other_org_reference_no"] == "900001"
    assert data["consent_for_services"] is True and data["legitimate_basis"] == ["consent"]
    note = data["notes_section"][0]
    assert note["note_text"] == "Synthetic narrative for testing only."
    assert result.subform_ids == {"notes_section": [note["unique_id"]]}
    referral = result.payload_bundle["referral"]["data"]
    assert referral == {
        "transitioned_to": "mock.case.worker",
        "service": "health_medical_service",
        "notes": "Referred by Child Helpline 116 (ref LSR-TEST)",
        "consent_overridden": False,
    }


def test_missing_values_are_reported_never_filled(cfg):
    body = referral_body(client={"contact_fullname": "Mononym", "contact_age": "", "contact_sex_id": "361948"})
    result = build_create(body, cfg, REF)
    assert issues(result) == {
        ("case.clients[0].contact_fullname", "required"),  # name_last
        ("case.clients[0].contact_age", "required"),
        ("case.clients[0].contact_sex_id", "unmapped_value"),
    }
    data = result.payload_bundle["case"]["data"]
    assert "name_last" not in data and "age" not in data and "sex" not in data


def test_unapproved_code_table_row_is_unmapped(cfg):
    result = build_create(referral_body(case={"cat_id_1": "362420"}), cfg, REF)
    assert issues(result) == {("case.cat_id_1", "unmapped_value")}


def test_invalid_age_is_rejected(cfg):
    result = build_create(referral_body(client={"contact_age": "twelve"}), cfg, REF)
    assert issues(result) == {("case.clients[0].contact_age", "invalid_age")}


def test_anonymous_reporter_details_are_never_sent(cfg):
    anonymous = build_create(referral_body(), cfg, REF).payload_bundle["case"]["data"]
    assert "reporter_phone" not in anonymous
    named = build_create(referral_body(referral={"reporter_anonymous": False}), cfg, REF)
    assert named.payload_bundle["case"]["data"]["reporter_phone"] == "0000000000"


@pytest.mark.parametrize(
    "consent, expected",
    [
        ({"status": "declined", "lawful_basis": "consent"}, {("referral.consent.status", "consent_not_given")}),
        (
            {"status": "not_obtainable", "lawful_basis": "vital_interests", "supervisor_authorised_by": None},
            {("referral.consent.supervisor_authorised_by", "required")},
        ),
    ],
)
def test_consent_rules(cfg, consent, expected):
    body = referral_body()
    body["referral"]["consent"].update(consent)
    assert issues(build_create(body, cfg, REF)) == expected


def test_vital_interests_with_supervisor_overrides_consent(cfg):
    body = referral_body()
    body["referral"]["consent"].update(
        status="not_obtainable", lawful_basis="vital_interests", supervisor_authorised_by="supervisor.test"
    )
    result = build_create(body, cfg, REF)
    assert result.ok
    assert result.payload_bundle["case"]["data"]["consent_for_services"] is False
    assert result.payload_bundle["case"]["data"]["legitimate_basis"] == ["vital_interests"]
    assert result.payload_bundle["referral"]["data"]["consent_overridden"] is True


def test_emergency_profile_requires_less(cfg):
    body = referral_body(referral={"emergency": True}, case={"cat_id_1": ""}, client={"contact_age": ""})
    assert build_create(body, cfg, REF).ok
    body["referral"]["emergency"] = False
    assert not build_create(body, cfg, REF).ok


def test_resolve_path():
    ctx = {"case": {"clients": [{"a": 1}]}}
    assert resolve_path(ctx, "case.clients[0].a") == 1
    assert resolve_path(ctx, "case.clients[3].a") is None
    assert resolve_path(ctx, "case.missing.a") is None


def test_lesotho_mapping_maps_the_tested_values_and_holds_a_service_without_a_recipient():
    lesotho = load_mapping(CONFIG_DIR / "lesotho.mapping.yaml")
    assert lesotho.active_services() == {}  # recipients are set per environment
    result = build_create(referral_body(), lesotho, REF)
    codes = issues(result)
    assert not [code for code in codes if code[0] == "case.narrative"]  # written as a case note
    assert not [code for code in codes if code[0] == "case.clients[0].contact_sex_id"]  # approved row
    assert ("referral.service_code", "service_inactive") in codes


def _broken(tmp_path, mutate) -> Path:
    data = yaml.safe_load((CONFIG_DIR / "mock.mapping.yaml").read_text())
    mutate(data)
    path = tmp_path / "broken.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.mark.parametrize(
    "mutate, problem",
    [
        (
            lambda d: d["case_rules"].append({"target": "x", "source": "case.x", "transform": "guess"}),
            "unknown transform",
        ),
        (lambda d: d["case_rules"][3].update(transform="lookup:nope"), "lookup table 'nope'"),
        (lambda d: d["services"]["legal_assistance_service"].update(active=True), "no recipient"),
        (lambda d: d["case_rules"].append({"target": "status", "source": "case.x", "transform": "trim"}), "protected"),
        (lambda d: d["profiles"]["standard"]["required"].append("abr"), "has no rule"),
        (lambda d: d.pop("never_send"), "never_send"),
        (lambda d: d["referral"].update(notes_template="Ref {referral_ref} for {child}"), "only the placeholder"),
        (lambda d: d["referral"].update(notes_template="Ref {referral_ref"), "only the placeholder"),
        (lambda d: d["referral"].update(notes_template="Referred by the helpline"), "must contain {referral_ref}"),
    ],
)
def test_invalid_mapping_is_rejected(tmp_path, mutate, problem):
    with pytest.raises(MappingConfigError) as exc:
        load_mapping(_broken(tmp_path, mutate))
    assert problem in str(exc.value)


def test_openchs_unset_zero_is_never_sent_as_data(cfg):
    """OPENCHS stores 0 for 'not recorded'; it must not become age 0 or a 1970 birth date."""
    body = referral_body(client={"contact_age": "0", "contact_dob": "0", "contact_location_id_2": "0"})
    result = build_create(body, cfg, REF)
    assert issues(result) == {("case.clients[0].contact_age", "required")}
    data = result.payload_bundle["case"]["data"]
    assert "age" not in data and "date_of_birth" not in data and "location_current" not in data


def test_openchs_unknown_sex_is_not_mapped(cfg):
    result = build_create(referral_body(client={"contact_sex_id": "0"}), cfg, REF)
    assert issues(result) == {("case.clients[0].contact_sex_id", "required")}


# Category levels: OPENCHS sends cat_id_0 (case type) to cat_id_4; the most specific one present is mapped.


def test_most_specific_category_level_is_mapped(cfg):
    body = referral_body(case={"cat_id_1": "999999", "cat_id_2": "362263", "cat_id_3": "0", "cat_id_4": ""})
    result = build_create(body, cfg, REF)
    assert result.ok, result.issues
    assert result.payload_bundle["case"]["data"]["protection_concerns"] == ["physical_abuse"]


def test_unmapped_sub_category_takes_its_parents_row(cfg):
    result = build_create(referral_body(case={"cat_id_1": "362263", "cat_id_2": "362420"}), cfg, REF)
    assert result.ok, result.issues
    assert result.payload_bundle["case"]["data"]["protection_concerns"] == ["physical_abuse"]


def test_category_with_no_mapped_level_is_held_without_a_fallback(cfg):
    result = build_create(referral_body(case={"cat_id_1": "999998", "cat_id_2": "999999"}), cfg, REF)
    assert issues(result) == {("case.cat_id_2", "unmapped_value")}


def _with_fallback(tmp_path, approved: bool):
    def mutate(d):
        row = {"primero_id": "other", "expected_label": "Other", "approved": approved}
        d["lookups"]["protection_concern"]["*"] = row

    return load_mapping(_broken(tmp_path, mutate))


def test_fallback_row_takes_any_category_nobody_mapped(tmp_path):
    cfg = _with_fallback(tmp_path, approved=True)
    result = build_create(referral_body(case={"cat_id_1": "999998", "cat_id_2": "999999"}), cfg, REF)
    assert result.ok, result.issues
    assert result.payload_bundle["case"]["data"]["protection_concerns"] == ["other"]
    # A mapped level still wins over the fallback.
    mapped = build_create(referral_body(case={"cat_id_1": "362263", "cat_id_2": "999999"}), cfg, REF)
    assert mapped.payload_bundle["case"]["data"]["protection_concerns"] == ["physical_abuse"]


def test_unapproved_fallback_row_is_not_used(tmp_path):
    cfg = _with_fallback(tmp_path, approved=False)
    result = build_create(referral_body(case={"cat_id_1": "999999"}), cfg, REF)
    assert issues(result) == {("case.cat_id_1", "unmapped_value")}


def test_fallback_applies_to_single_lookups(tmp_path):
    def mutate(d):
        d["lookups"]["sex"]["*"] = {"primero_id": "other", "expected_label": "Other", "approved": True}

    cfg = load_mapping(_broken(tmp_path, mutate))
    body = referral_body()
    body["case"]["clients"][0]["contact_sex_id"] = "361947"
    result = build_create(body, cfg, REF)
    assert result.ok, result.issues
    assert result.payload_bundle["case"]["data"]["sex"] == "other"


SPECIFY = {
    "target": "protection_concerns_other",
    "source": "case.cat_name_2|case.cat_name_1",
    "transform": "trim",
    "when": "mapped.protection_concerns has other",
}


def _with_specify(tmp_path):
    def mutate(d):
        d["lookups"]["protection_concern"]["*"] = {"primero_id": "other", "expected_label": "Other", "approved": True}
        d["case_rules"].append(dict(SPECIFY))

    return load_mapping(_broken(tmp_path, mutate))


def test_other_specify_is_filled_only_when_the_concern_is_other(tmp_path):
    cfg = _with_specify(tmp_path)
    names = {"cat_name_1": "Information Inquiry", "cat_name_2": "Synthetic sub-category"}
    other = build_create(referral_body(case={"cat_id_1": "999998", "cat_id_2": "999999", **names}), cfg, REF)
    assert other.ok, other.issues
    data = other.payload_bundle["case"]["data"]
    assert data["protection_concerns"] == ["other"]
    assert data["protection_concerns_other"] == "Synthetic sub-category"
    mapped = build_create(referral_body(case={"cat_id_1": "362263", **names}), cfg, REF)
    assert mapped.ok, mapped.issues
    assert "protection_concerns_other" not in mapped.payload_bundle["case"]["data"]


def test_other_specify_without_names_sends_nothing(tmp_path):
    cfg = _with_specify(tmp_path)
    result = build_create(referral_body(case={"cat_id_1": "999999"}), cfg, REF)
    assert result.ok, result.issues
    assert "protection_concerns_other" not in result.payload_bundle["case"]["data"]


@pytest.mark.parametrize(
    "when, problem",
    [
        ("mapped.protection_concerns_other has other", "which no earlier rule maps"),
        ("mapped.protection_concerns == other", "condition must be"),
    ],
)
def test_mapped_condition_is_checked(tmp_path, when, problem):
    def mutate(d):
        d["case_rules"].insert(0, {**SPECIFY, "when": when})

    with pytest.raises(MappingConfigError) as exc:
        load_mapping(_broken(tmp_path, mutate))
    assert problem in str(exc.value)


def test_update_may_carry_any_category_level(cfg):
    body = {
        "update": {"type": "supplementary_information", "initiated_by": "agent.test01"},
        "case": {"cat_id_3": "362271"},
    }
    result = build_update(body, cfg)
    assert result.ok, result.issues


def test_source_alternatives_must_each_be_a_path(tmp_path):
    def mutate(d):
        d["case_rules"].append({"target": "x", "source": "case.a|b", "transform": "trim"})

    with pytest.raises(MappingConfigError):
        load_mapping(_broken(tmp_path, mutate))
