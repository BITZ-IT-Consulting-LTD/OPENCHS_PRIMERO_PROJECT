"""CSV lookup tables (with provenance columns) and the `primero_mapping` command."""

import io
import json
from pathlib import Path

import pytest
import yaml
from django.conf import settings
from django.core.management import CommandError, call_command

from primero.mapping import config
from primero.mapping.config import MappingConfigError, load_mapping, parse_lookup_csv
from primero.mapping.engine import build_create

from .factories import referral_body

pytestmark = pytest.mark.django_db

CONFIG_DIR = Path(settings.BASE_DIR) / "primero" / "config"
HEADER = "openchs_code,openchs_label,primero_id,expected_label,approved\n"
SEX_CSV = HEADER + "121,Male,male,Male,yes\n122,Female,female,Female,yes\n361948,Unknown,,,no\n"
PC_CSV = HEADER + "362263,Physical Violence,physical_abuse,Physical abuse,yes\n362260,Others,,,no\n"


def write_mapping(tmp_path, sex=SEX_CSV, pc=PC_CSV):
    (tmp_path / "sex.csv").write_text(sex, encoding="utf-8")
    (tmp_path / "pc.csv").write_text(pc, encoding="utf-8")
    data = yaml.safe_load((CONFIG_DIR / "mock.mapping.yaml").read_text())
    data["lookups"]["sex"] = "sex.csv"
    data["lookups"]["protection_concern"] = "pc.csv"
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def active(tmp_path, settings):
    path = write_mapping(tmp_path)
    settings.PRIMERO = {**settings.PRIMERO, "MAPPING_FILE": str(path)}
    config.clear_cache()
    yield path
    config.clear_cache()


def test_csv_tables_work_end_to_end(active):
    cfg = load_mapping(active)
    assert cfg.lookups["sex"]["122"] == {"primero_id": "female", "expected_label": "Female", "approved": True}
    assert "361948" not in cfg.lookups["sex"]  # unmapped stays out
    assert [r["openchs_code"] for r in cfg.sheets["sex"]] == ["121", "122", "361948"]
    result = build_create(referral_body(), cfg, "LSR-TEST")
    assert result.ok, result.issues
    data = result.payload_bundle["case"]["data"]
    assert data["sex"] == "female" and data["protection_concerns"] == ["physical_abuse"]


def test_unmapped_csv_code_is_held(tmp_path):
    path = write_mapping(tmp_path, sex=HEADER + "121,Male,male,Male,yes\n")
    result = build_create(referral_body(), load_mapping(path), "LSR-TEST")
    assert not result.ok


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (HEADER + "1,A,a,A,yes\n1,B,b,B,yes\n", "t.csv:3: duplicate code"),
        (HEADER + "1,A,,,yes\n", "t.csv:2: code '1' is approved but has no primero_id"),
        (HEADER + "1,A,a,,no\n", "t.csv:2: code '1' has a primero_id but no expected_label"),
        (HEADER + "1,A,a,A,maybe\n", "t.csv:2: approved must be"),
        ("code,label\n1,A\n", "t.csv:1: header must be"),
    ],
)
def test_csv_validation_errors(body, fragment):
    _, _, problems = parse_lookup_csv("t.csv", body.encode())
    assert any(fragment in p for p in problems), problems


def test_invalid_csv_makes_mapping_invalid(tmp_path):
    path = write_mapping(tmp_path, sex=HEADER + "1,A,a,A,maybe\n")
    with pytest.raises(MappingConfigError) as exc:
        load_mapping(path)
    assert "sex.csv:2" in str(exc.value)


def test_missing_csv_file(tmp_path):
    path = write_mapping(tmp_path)
    (tmp_path / "sex.csv").unlink()
    with pytest.raises(MappingConfigError, match="cannot read file"):
        load_mapping(path)


@pytest.mark.parametrize("value", ["yes", "YES", "True", "1", "no", "FALSE", "0"])
def test_approved_values(value):
    primero_id = "a" if value.lower() in ("yes", "true", "1") else ""
    expected = "A" if primero_id else ""
    loaded, sheet, problems = parse_lookup_csv("t.csv", f"{HEADER}1,A,{primero_id},{expected},{value}\n".encode())
    assert not problems
    assert sheet[0]["approved"] is (value.lower() in ("yes", "true", "1"))


def test_utf8_bom_and_excel_crlf():
    raw = ("﻿" + HEADER.replace("\n", "\r\n") + "1,Café,a,A,yes\r\n").encode("utf-8")
    loaded, sheet, problems = parse_lookup_csv("t.csv", raw)
    assert not problems and sheet[0]["openchs_label"] == "Café"


def test_hash_changes_when_csv_changes(tmp_path):
    path = write_mapping(tmp_path)
    before = load_mapping(path).hash
    assert load_mapping(path).hash == before
    (tmp_path / "sex.csv").write_text(SEX_CSV.replace("361948,Unknown,,,no", "361948,Unknown,,,no\n361947,H,,,no"))
    assert load_mapping(path).hash != before


def test_five_column_files_still_load_and_have_empty_provenance(active):
    cfg = load_mapping(active)
    assert cfg.sheets["sex"][0]["approved_by"] == "" and cfg.sheets["sex"][0]["ministry_ref"] == ""


def test_provenance_columns_are_parsed():
    header = HEADER.strip() + ",approved_by,approved_on,ministry_ref,note\n"
    raw = (header + "1,A,a,A,yes,a.person,2026-01-31,MIN-7,agreed\n").encode()
    loaded, sheet, problems = parse_lookup_csv("t.csv", raw)
    assert not problems and loaded["1"]["primero_id"] == "a"
    assert sheet[0]["approved_by"] == "a.person" and sheet[0]["approved_on"] == "2026-01-31"
    assert sheet[0]["ministry_ref"] == "MIN-7" and sheet[0]["note"] == "agreed"


def test_bad_provenance_date_and_header_are_refused():
    header = HEADER.strip() + ",approved_by,approved_on\n"
    _, _, problems = parse_lookup_csv("t.csv", (header + "1,A,a,A,yes,x,31/01/2026\n").encode())
    assert any("approved_on must be an ISO date" in p for p in problems)
    _, _, problems = parse_lookup_csv("t.csv", (HEADER.strip() + ",surprise\n").encode())
    assert any("header must be" in p for p in problems)


def test_editing_a_file_does_not_change_the_active_mapping(active, tmp_path):
    from primero.mapping import activation

    activation.activate(active, by="alice")
    before = config.get_mapping().hash
    data = yaml.safe_load(active.read_text())
    data["version"] = "edited-9.9.9"
    active.write_text(yaml.safe_dump(data))
    assert config.get_mapping().hash == before and config.get_mapping().version == "mock-1.0.0"


def run(*args):
    out = io.StringIO()
    call_command("primero_mapping", *args, stdout=out)
    return out.getvalue()


def test_command_check(active):
    out = run("check")
    assert "version: mock-1.0.0" in out
    assert "table sex: 3 rows, 2 approved, 0 unapproved, 1 unmapped" in out
    assert "problems: none" in out


def test_command_check_invalid_file_exits_1(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\n")
    with pytest.raises(SystemExit) as exc:
        run("check", "--file", str(bad))
    assert exc.value.code == 1
    path = write_mapping(tmp_path, sex=HEADER + "1,A,,,yes\n")
    with pytest.raises(SystemExit):
        run("check", "--file", str(path))


def test_command_show(active):
    out = run("show", "sex")
    assert "361948" in out and "Unknown" in out and "3 rows" in out
    with pytest.raises(CommandError):
        run("show", "nope")


def test_command_worksheet_adds_missing_codes(active, tmp_path):
    codes = tmp_path / "codes.json"
    codes.write_text(
        json.dumps(
            [
                {"id": "362263", "name": "Physical Violence", "fullname": "^Abuse^Physical Violence", "level": "2"},
                {"id": "362271", "name": "Sexual Violence", "fullname": "^Abuse^Sexual Violence", "level": "2"},
                {"id": "362482", "name": "Deep", "fullname": "^Abuse^X^Deep", "level": "3"},
            ]
        )
    )
    out_path = tmp_path / "out.csv"
    run("worksheet", "protection_concern", "--out", str(out_path), "--codes", str(codes), "--level", "2")
    # The filled-in worksheet can be dropped straight back in place.
    loaded, sheet, problems = parse_lookup_csv("out.csv", out_path.read_bytes())
    assert not problems
    assert [r["openchs_code"] for r in sheet] == ["362263", "362260", "362271"]
    assert sheet[2]["primero_id"] == "" and sheet[2]["openchs_label"] == "Abuse > Sexual Violence"
    assert loaded["362263"]["primero_id"] == "physical_abuse"

    run("worksheet", "sex", "--out", str(out_path))
    assert out_path.read_text(encoding="utf-8-sig").splitlines()[0].startswith(HEADER.strip())


def test_lesotho_mapping_loads_with_the_tested_tables_approved():
    cfg = load_mapping(CONFIG_DIR / "lesotho.mapping.yaml")
    # Every row tested on the Lesotho system is approved, with who approved it and when.
    assert cfg.lookups["protection_concern"]["362263"]["primero_id"] == "physical_abuse_violence"
    rows = [row for sheet in cfg.sheets.values() for row in sheet]
    assert rows and all(row["approved"] and row["approved_by"] and row["approved_on"] for row in rows)
    assert all(row["approved"] for table in cfg.lookups.values() for row in table.values())
    assert cfg.lookups["sex"]["122"]["primero_id"] == "female"
    assert cfg.lookups["location"]["363207"]["primero_id"] == "LSB01"  # a Butha-Buthe council
    # A category without its own row goes in as "Other"; no row is left blank (blank rows hold a referral).
    assert cfg.lookups["protection_concern"]["*"]["primero_id"] == "other"
    assert all(r["primero_id"] for rows_ in cfg.sheets.values() for r in rows_)
    # Recipients are set per environment, so the public file activates no service by itself.
    assert cfg.active_services() == {} and cfg.update_types["re_referral"]["enabled"] is False
    assert {r["openchs_code"] for r in cfg.sheets["sex"]} == {"121", "122"}
