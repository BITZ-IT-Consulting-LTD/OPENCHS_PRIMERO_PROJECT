"""Only the approved synthetic dataset is in the repository (requirement S-08, `docs/evidence/SYNTHETIC_DATASET.md`).

Every JSON file that holds a request body for the gateway, in the evidence test data and in the
examples, must follow the rules of the dataset. A real-looking name, phone number, address, ID or
free-text narrative fails the build. The rules are in `synthetic_rules.py`; the tests below also prove
that the rules refuse the kinds of value they exist to keep out.
"""

import copy
import json
import re
from pathlib import Path

import pytest
import yaml
from django.conf import settings

from .synthetic_rules import CONTACT, violations

GATEWAY = Path(settings.BASE_DIR)
DATA_DIRS = [GATEWAY / "docs" / "evidence" / "test-data", GATEWAY / "docs" / "examples"]
FILES = sorted(f for d in DATA_DIRS for f in d.glob("*.json"))
SCENARIOS = yaml.safe_load((GATEWAY / "docs" / "evidence" / "scenarios.yaml").read_text(encoding="utf-8"))


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_dataset_is_not_empty():
    assert len(FILES) >= 25
    assert {f.parent.name for f in FILES} == {"test-data", "examples"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_file_follows_the_dataset_rules(path):
    assert violations(load(path)) == []


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_no_file_holds_a_contact_channel_in_its_raw_text(path):
    """R11 on the bytes of the file, so a key name or a comment cannot hide an address."""
    assert not CONTACT.search(path.read_text(encoding="utf-8")), path.name


def test_every_evidence_input_is_named_after_a_scenario_and_used_by_one():
    ids = {s["id"] for s in SCENARIOS["scenarios"]}
    used = {name for s in SCENARIOS["scenarios"] for name in s.get("inputs", [])}
    on_disk = {f.name for f in (GATEWAY / "docs" / "evidence" / "test-data").glob("*.json")}
    assert on_disk == used, f"unused: {sorted(on_disk - used)}, missing: {sorted(used - on_disk)}"
    for name in on_disk:
        assert re.match(r"^([A-Z]+-\d{2})_", name) and name.split("_")[0] in ids, name


# -- The rules refuse what they exist to keep out ---------------------------------------------------

BASE = load(GATEWAY / "docs" / "evidence" / "test-data" / "REF-01_complete.json")


def mutated(path: tuple, value) -> dict:
    data = copy.deepcopy(BASE)
    node = data
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = value
    return data


REAL_LOOKING = [
    (("case", "clients", 0, "contact_fullname"), "Alice Smith", "R2"),
    (("case", "clients", 0, "contact_fullname"), "Test Smith", "R2"),
    (("case", "reporter_phone"), "5551234567", "R3"),
    (("case", "reporter_phone"), "+26650000000", "R3"),
    (("referral", "initiated_by"), "alice.smith", "R4"),
    (("referral", "consent", "supervisor_authorised_by"), "Bob Jones", "R4"),
    (("case", "id"), "123456", "R5"),
    (("referral", "openchs_referral_id"), "REF-0042", "R5"),
    (("referral", "abr_id"), "987654300045", "R6"),
    (("case", "narrative"), "The child told the helpline about a problem at home.", "R7"),
    (("case", "narrative"), "Synthetic note, call 5551234567.", "R7"),
    (("case", "clients", 0, "contact_location_id_2"), "12 Main Road", "R8"),
    (("case", "clients", 0, "contact_age"), "2010-03-04", "R9"),
    (("case", "clients", 0, "contact_age"), "40", "R9"),
    (("case", "created_on"), "12/03/1999", "R9"),
    (("referral", "confirmed_at"), "2026-12-01T09:00:00", "R9"),
    (("referral", "emergency"), "yes", "R10"),
    (("case", "narrative"), "Synthetic note, write to person@example.org", "R11"),
    (("case", "narrative"), "Synthetic note, see https://host.example", "R11"),
]


@pytest.mark.parametrize(("path", "value", "rule"), REAL_LOOKING, ids=lambda v: str(v)[:40])
def test_a_real_looking_value_breaks_its_rule(path, value, rule):
    found = violations(mutated(path, value))
    assert any(f": {rule} " in line for line in found), found


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("case", "date_of_birth"), "2012-01-01"),
        (("case", "clients", 0, "contact_dob"), "1764572400"),
        (("case", "clients", 0, "contact_address"), "Synthetic place"),
        (("case", "clients", 0, "email"), "Synthetic"),
        (("referral", "national_id"), "SYN-1"),
    ],
)
def test_a_field_that_is_not_on_the_approved_list_is_refused(path, value):
    assert any(": R1 " in line for line in violations(mutated(path, value)))


def test_violations_never_repeat_the_offending_value():
    found = violations(mutated(("case", "clients", 0, "contact_fullname"), "Zebediah Quillfeather"))
    assert found and not any("Zebediah" in line or "Quillfeather" in line for line in found)


def test_the_unmodified_base_record_is_clean():
    assert violations(BASE) == []
