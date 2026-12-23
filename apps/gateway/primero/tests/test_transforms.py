"""Pure value transforms (System Design Document, 8.4.1)."""

import contextlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from primero.mapping import transforms
from primero.mapping.transforms import InvalidValue, UnmappedValue, apply_transform, parse_transform

ARABIC_INDIC_THREE_FOUR = chr(0x663) + chr(0x664)
LONE_SURROGATE = chr(0xD800)
EMOJI = chr(0x1F600)
NUL = chr(0)
E_ACUTE = chr(0xE9)
E_COMBINING_ACUTE = "e" + chr(0x301)


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("lookup:sex", ("lookup", "sex")),
        ("split_name.first", ("split_name.first", None)),
        ("constant:", ("constant", "")),
        ("constant:a:b", ("constant", "a:b")),
    ],
)
def test_parse_transform(spec, expected):
    assert parse_transform(spec) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("946720800", "2000-01-01"),  # 10-digit epoch seconds
        (946720800, "2000-01-01"),
        ("  946720800  ", "2000-01-01"),
        ("100000000", "1973-03-03"),  # 9 digits
        ("644104800", "1990-05-31"),  # local midnight in Lesotho (UTC+2) is still the 31st, not the 30th
        ("2000-01-01", "2000-01-01"),
        ("2000-01-01T10:00:00Z", "2000-01-01"),
        ("2000-01-01 10:00:00", "2000-01-01"),
        ("20000101", "2000-01-01"),  # ISO basic format is a date, not an epoch (8 digits)
    ],
)
def test_epoch_or_iso_to_date_accepts(raw, expected):
    assert transforms.epoch_or_iso_to_date(raw, None, None) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "not a date",
        "",
        "2000-13-45",
        "12345",
        "1234567890123",
        "2000-1-1",
        "0000-00-00",
        "99999999999",  # the year 5138: in the future
        "9999-12-31",
        "1899-12-31",  # before 1900
    ],
)
def test_epoch_or_iso_to_date_rejects(raw):
    with pytest.raises(InvalidValue) as exc:
        transforms.epoch_or_iso_to_date(raw, None, None)
    assert exc.value.code == "invalid_date"


def test_epoch_is_read_in_the_rule_time_zone():
    # 1990-05-30T22:00Z: the 31st in Lesotho (UTC+2), the 30th in UTC.
    assert transforms.epoch_or_iso_to_date("644104800", None, None) == "1990-05-31"
    assert transforms.epoch_or_iso_to_date("644104800", "Africa/Maseru", None) == "1990-05-31"
    assert transforms.epoch_or_iso_to_date("644104800", "UTC", None) == "1990-05-30"


def test_unknown_time_zone_is_invalid_not_a_crash():
    with pytest.raises(InvalidValue):
        transforms.epoch_or_iso_to_date("644104800", "Mars/Olympus", None)


def test_tomorrow_is_refused_and_today_is_accepted():
    today = datetime.now(ZoneInfo("Africa/Maseru")).date()
    assert transforms.epoch_or_iso_to_date(today.isoformat(), None, None) == today.isoformat()
    with pytest.raises(InvalidValue):
        transforms.epoch_or_iso_to_date((today + timedelta(days=1)).isoformat(), None, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0", 0), ("12", 12), (" 7 ", 7), (130, 130), ("007", 7), ("129", 129)],
)
def test_age_from_value_accepts(raw, expected):
    assert transforms.age_from_value(raw, None, None) == expected


@pytest.mark.parametrize("raw", ["131", "999", "1000", "12a", "abc", "", "-1", "1.5", "12 3"])
def test_age_from_value_rejects(raw):
    with pytest.raises(InvalidValue) as exc:
        transforms.age_from_value(raw, None, None)
    assert exc.value.code == "invalid_age"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+266 5000 0000", "26650000000"),
        ("(000) 000-0000", "0000000000"),
        ("0000000000", "0000000000"),
        (50000000, "50000000"),
    ],
)
def test_digits_only_strips_formatting(raw, expected):
    assert transforms.digits_only(raw, None, None) == expected


@pytest.mark.parametrize("raw", ["", "   ", "n/a", "+-()"])
def test_digits_only_rejects_when_no_digit_remains(raw):
    with pytest.raises(InvalidValue) as exc:
        transforms.digits_only(raw, None, None)
    assert exc.value.code == "invalid_value"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        ("True", True),
        ("1", True),
        (1, True),
        ("yes", True),
        ("YES", True),
        (" yes ", True),
        ("false", False),
        ("False", False),
        ("0", False),
        (0, False),
        ("no", False),
        ("No", False),
    ],
)
def test_to_bool_accepts(raw, expected):
    assert transforms.to_bool(raw, None, None) is expected


@pytest.mark.parametrize("raw", ["", "maybe", "2", "y", "n", None, "truee"])
def test_to_bool_rejects(raw):
    with pytest.raises(InvalidValue) as exc:
        transforms.to_bool(raw, None, None)
    assert exc.value.code == "invalid_boolean"


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("true", True),
        ("false", False),
        ("42", 42),
        ("0", 0),
        ("text", "text"),
        ("True", "True"),  # only the exact lowercase words are booleans
        ("-5", "-5"),  # isdigit is false for a sign
        ("1.5", "1.5"),
        ("", ""),
        (None, None),
    ],
)
def test_constant(arg, expected):
    result = transforms.constant("ignored", arg, None)
    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    ("raw", "first", "middle", "last"),
    [
        ("Test Child Example", "Test", "Child", "Example"),
        ("  Test   Example  ", "Test", None, "Example"),
        ("Test", "Test", None, None),
        ("A B C D", "A", "B C", "D"),
    ],
)
def test_name_splitters(raw, first, middle, last):
    assert transforms.split_first(raw, None, None) == first
    assert transforms.split_middle(raw, None, None) == middle
    assert transforms.split_last(raw, None, None) == last


def test_split_first_of_blank_name_is_none_rather_than_a_crash_or_invented_value():
    assert transforms.split_first("   ", None, None) is None
    assert transforms.split_first("", None, None) is None
    assert transforms.split_first(None, None, None) is None


def test_split_middle_and_last_of_blank_name_are_none():
    assert transforms.split_middle("   ", None, None) is None
    assert transforms.split_last("   ", None, None) is None


def test_trim():
    assert transforms.trim("  hello  ", None, None) == "hello"
    assert transforms.trim(12, None, None) == "12"


def test_text_is_nfc_normalised_and_control_characters_are_removed():
    assert transforms.trim("R" + E_COMBINING_ACUTE + "mi", None, None) == "R" + E_ACUTE + "mi"
    assert transforms.split_first("R" + E_COMBINING_ACUTE + "mi Test", None, None) == "R" + E_ACUTE + "mi"
    assert transforms.trim("a" + NUL + "b" + chr(7) + "c" + LONE_SURROGATE + "d", None, None) == "abcd"
    assert transforms.trim("line one\nline two\tend", None, None) == "line one\nline two\tend"
    assert transforms.note_entry("x" + NUL + "y", None, None)[0]["note_text"] == "xy"


class FakeCfg:
    lookups = {
        "sex": {
            "122": {"approved": True, "primero_id": "female"},
            "123": {"approved": False, "primero_id": "male"},
        }
    }


def test_lookup_and_multi_lookup():
    assert transforms.lookup(" 122 ", "sex", FakeCfg) == "female"
    assert transforms.multi_lookup(["122", "", "122"], "sex", FakeCfg) == ["female", "female"]
    assert transforms.multi_lookup("122", "sex", FakeCfg) == ["female"]


@pytest.mark.parametrize("raw", ["123", "999"])  # unapproved row, missing row
def test_lookup_without_an_approved_row_is_unmapped(raw):
    with pytest.raises(UnmappedValue):
        transforms.lookup(raw, "sex", FakeCfg)
    with pytest.raises(UnmappedValue):
        transforms.multi_lookup([raw], "sex", FakeCfg)


def test_note_entry_issues_a_fresh_unique_id_and_default_subject():
    first = transforms.note_entry("  text  ", None, None)
    second = transforms.note_entry("text", "Subject", None)
    assert first[0]["note_text"] == "text"
    assert first[0]["note_subject"] == "Helpline report"
    assert second[0]["note_subject"] == "Subject"
    assert first[0]["unique_id"] != second[0]["unique_id"]


@pytest.mark.parametrize(
    ("spec", "raw", "expected"),
    [
        ("trim", " x ", "x"),
        ("split_name.first", "A B", "A"),
        ("split_name.last", "A B", "B"),
        ("epoch_or_iso_to_date", "946720800", "2000-01-01"),
        ("epoch_or_iso_to_date:Africa/Maseru", "946720800", "2000-01-01"),
        ("age_from_value", "12", 12),
        ("digits_only", "+1 (2)", "12"),
        ("bool", "yes", True),
        ("constant:true", "ignored", True),
        ("constant:7", "ignored", 7),
        ("lookup:sex", "122", "female"),
        ("multi_lookup:sex", ["122"], ["female"]),
    ],
)
def test_apply_transform_dispatches(spec, raw, expected):
    assert apply_transform(spec, raw, FakeCfg) == expected


def test_apply_transform_unknown_name_raises_key_error():
    with pytest.raises(KeyError):
        apply_transform("no_such_transform:arg", "x", FakeCfg)


def test_every_registered_transform_is_callable():
    assert all(callable(fn) for fn in transforms.TRANSFORMS.values())


HOSTILE_INPUTS = [
    None,
    0,
    -1,
    10**30,
    1.5,
    float("nan"),
    True,
    [],
    ["a", None, 3],
    {},
    {"a": 1},
    "",
    "   ",
    "x" * 100_000,
    ARABIC_INDIC_THREE_FOUR,
    EMOJI + " " + EMOJI,
    "a" + NUL + "b",
    NUL,
    LONE_SURROGATE,
    "2000-01-01" + NUL,
    "99999999999999999999",
    "-946720800",
    b"bytes",
]

TRANSFORM_SPECS = [
    "trim",
    "split_name.first",
    "split_name.middle",
    "split_name.last",
    "epoch_or_iso_to_date",
    "epoch_or_iso_to_date:UTC",
    "epoch_or_iso_to_date:Mars/Olympus",
    "age_from_value",
    "digits_only",
    "bool",
    "constant",
    "constant:true",
    "constant:7",
    "lookup:sex",
    "multi_lookup:sex",
    "note_entry",
    "note_entry:Subject",
]


@pytest.mark.parametrize("spec", TRANSFORM_SPECS)
@pytest.mark.parametrize("raw", HOSTILE_INPUTS, ids=lambda v: type(v).__name__ + ":" + ascii(v)[:20])
def test_no_transform_raises_anything_but_the_documented_errors(spec, raw):
    """A transform returns a value, or raises InvalidValue / UnmappedValue. Never another exception."""
    with contextlib.suppress(InvalidValue, UnmappedValue):
        apply_transform(spec, raw, FakeCfg)


def test_every_registered_transform_is_in_the_fuzz_list():
    assert {s.partition(":")[0] for s in TRANSFORM_SPECS} == set(transforms.TRANSFORMS)


def test_non_ascii_digits_are_not_read_as_numbers():
    with pytest.raises(InvalidValue):
        transforms.age_from_value(chr(0x663), None, None)
    with pytest.raises(InvalidValue):
        transforms.digits_only(ARABIC_INDIC_THREE_FOUR, None, None)
