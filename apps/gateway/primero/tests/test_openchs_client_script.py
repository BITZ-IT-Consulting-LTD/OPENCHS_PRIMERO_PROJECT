"""The OPENCHS reference client: parsing and mismatch summary, with synthetic rows only."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "openchs_send_referral.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("openchs_send_referral", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rows_of_maps_columns(script):
    data = {"cases_k": {"id": [0], "narrative": [1]}, "cases": [["7", "synthetic"]]}
    assert script.rows_of(data, "cases") == [{"id": "7", "narrative": "synthetic"}]
    assert script.rows_of({}, "cases") == []


def test_read_ids_merges_file_and_dedupes(script, tmp_path):
    f = tmp_path / "ids.txt"
    f.write_text("2\n# comment\n3  # trailing\n\n1\n")
    assert script.read_ids(["1", "2"], str(f)) == ["1", "2", "3"]


def test_service_rows_accepts_both_shapes(script):
    ours = {"services": [{"code": "a", "label": "A", "active": True}]}
    theirs = {"services": [{"code": "b", "name": "B"}]}
    both = {"services": [{"code": "c", "name": "C", "label": "C"}]}
    assert script.service_rows(ours) == [("a", "A")]
    assert script.service_rows(theirs) == [("b", "B")]
    assert script.service_rows(both) == [("c", "C")]


def test_value_at(script):
    body = {"case": {"cat_id_1": "5", "clients": [{"contact_sex_id": "9"}]}}
    assert script.value_at(body, "case.cat_id_1") == "5"
    assert script.value_at(body, "case.clients[0].contact_sex_id") == "9"
    assert script.value_at(body, "case.clients[1].contact_sex_id") is None
    assert script.value_at(body, "case.nothing") is None


def test_build_request_needs_consent(script):
    args = SimpleNamespace(
        consent=None,
        basis=None,
        referral_id="R1",
        service="s",
        emergency=False,
        anonymous=False,
        supervisor=None,
        obtained_from="child",
    )
    with pytest.raises(ValueError):
        script.build_request(args, {"id": "1"}, [{}], "", "user")
    body = script.build_request(args, {"id": "1"}, [{}], "Given", "user")
    assert body["referral"]["consent"]["status"] == "given"


def test_summary_groups_and_shows_code_values_only_for_code_fields(script):
    summary = script.Summary()
    sex = {"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"}
    narrative = {"path": "case.narrative", "code": "required"}
    body1 = {"case": {"narrative": "PRIVATE", "clients": [{"contact_sex_id": "77"}]}}
    body2 = {"case": {"narrative": "PRIVATE", "clients": [{"contact_sex_id": "77"}]}}
    body3 = {"case": {"clients": [{"contact_sex_id": ""}]}}
    summary.add([sex, narrative], body1)
    summary.add([sex], body2)
    summary.add([sex], body3)
    summary.add([])
    text = "\n".join(summary.lines())
    assert "1 of 4 case(s) valid" in text
    assert "case.clients[0].contact_sex_id: unmapped_value x3" in text
    assert "OPENCHS code 77: 2" in text and "OPENCHS code (blank): 1" in text
    assert "case.narrative: required x1" in text
    assert "PRIVATE" not in text


def test_issue_text(script):
    assert script.issue_text([{"path": "a", "code": "b"}, {"path": "c", "code": "d"}]) == "a:b, c:d"
