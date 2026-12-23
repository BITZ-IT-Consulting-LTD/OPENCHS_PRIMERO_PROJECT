"""Pure value transforms used by mapping rules (System Design Document, section 8.4.1).

A transform never invents a value. A value it cannot convert raises
`UnmappedValue` (no row in a code table) or `InvalidValue` (wrong shape).
"""

import re
import unicodedata
import uuid
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_DATE_ZONE = "Africa/Maseru"  # the Lesotho mapping; a rule may name another with `epoch_or_iso_to_date:<zone>`
EARLIEST_DATE = date(1900, 1, 1)
KEEP_WHITESPACE = (chr(9), chr(10), chr(13))  # tab, line feed, carriage return


class UnmappedValue(Exception):
    """The value has no approved row in its code table."""


class InvalidValue(Exception):
    """The value has the wrong shape; `code` is the field issue code, for example `invalid_date`."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def parse_transform(spec: str) -> tuple[str, str | None]:
    """`lookup:sex` -> ("lookup", "sex"); `split_name.first` -> ("split_name.first", None)."""
    name, sep, arg = spec.partition(":")
    return name, (arg if sep else None)


def clean_text(value: str) -> str:
    """NFC-normalised, with control characters (NUL, escapes, lone surrogates) removed; ordinary whitespace stays."""
    value = unicodedata.normalize("NFC", value)
    return "".join(ch for ch in value if ch in KEEP_WHITESPACE or unicodedata.category(ch) not in ("Cc", "Cs"))


def _text(raw) -> str:
    return "" if raw is None else clean_text(str(raw)).strip()


def trim(raw, arg, cfg):
    """The value as clean text without surrounding whitespace; None gives an empty string."""
    return _text(raw)


def _name_parts(raw) -> list[str]:
    return _text(raw).split()


def split_first(raw, arg, cfg):
    """The first word of a name, or None when the name is blank."""
    parts = _name_parts(raw)
    return parts[0] if parts else None


def split_middle(raw, arg, cfg):
    """The words between the first and the last, or None when there are none."""
    parts = _name_parts(raw)
    return " ".join(parts[1:-1]) or None


def split_last(raw, arg, cfg):
    """The last word of a name of two or more words, or None for a one-word or blank name."""
    parts = _name_parts(raw)
    return parts[-1] if len(parts) > 1 else None


def date_zone(arg: str | None) -> ZoneInfo:
    """The time zone a rule names, or the default (Africa/Maseru) when it names none."""
    return ZoneInfo(arg or DEFAULT_DATE_ZONE)


def epoch_or_iso_to_date(raw, arg, cfg):
    """A calendar date. An epoch is the instant of local midnight in the rule's time zone (default
    Africa/Maseru), so it is read as that zone's date, not UTC's; an ISO string keeps its literal date.
    A date in the future or before 1900 is refused."""
    text = _text(raw)
    try:
        zone = date_zone(arg)
        if re.fullmatch(r"[0-9]{9,11}", text):
            result = datetime.fromtimestamp(int(text), tz=UTC).astimezone(zone).date()
        else:
            result = date.fromisoformat(text[:10])
        today = datetime.now(zone).date()
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        raise InvalidValue("invalid_date") from None
    if result < EARLIEST_DATE or result > today:
        raise InvalidValue("invalid_date")
    return result.isoformat()


def age_from_value(raw, arg, cfg):
    """A whole age from one to three ASCII digits, at most 130; anything else is `invalid_age`."""
    text = _text(raw)
    if not re.fullmatch(r"[0-9]{1,3}", text) or int(text) > 130:
        raise InvalidValue("invalid_age")
    return int(text)


def digits_only(raw, arg, cfg):
    """The ASCII digits of the value with everything else removed, as text so a leading zero is kept.

    A value with no digits at all is `invalid_value`.
    """
    digits = re.sub(r"[^0-9]", "", _text(raw))
    if not digits:
        raise InvalidValue("invalid_value")
    return digits


def to_bool(raw, arg, cfg):
    """A boolean, or true/false, 1/0 or yes/no (ignoring case); anything else is `invalid_boolean`."""
    if isinstance(raw, bool):
        return raw
    text = _text(raw).lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    raise InvalidValue("invalid_boolean")


def constant(raw, arg, cfg):
    """The rule's own argument, not the source value: `true` and `false` become booleans, digits an integer."""
    if arg in ("true", "false"):
        return arg == "true"
    return int(arg) if arg and arg.isascii() and arg.isdecimal() else arg


def _lookup_one(value, table: str, cfg) -> str:
    from .hierarchy import inherits, resolve

    if inherits(cfg, table):
        # The "*" row is applied by the engine only after every source level failed.
        resolved = resolve(cfg, table, _text(value), fallback=False)
        if resolved.target is None:
            raise UnmappedValue(table)
        return resolved.target
    row = cfg.lookups[table].get(_text(value))
    if row is None or not row["approved"]:
        raise UnmappedValue(table)
    return row["primero_id"]


def lookup(raw, arg, cfg):
    """The Primero ID of the value's approved row in table `arg`; without one, UnmappedValue.

    In an `inherit` table a code without a row of its own takes its nearest ancestor's row; the `*`
    fallback row is applied by the engine, not here.
    """
    return _lookup_one(raw, arg, cfg)


def multi_lookup(raw, arg, cfg):
    """`lookup` for each non-blank item (a single value counts as a list of one); any unmapped item raises."""
    values = raw if isinstance(raw, list) else [raw]
    return [_lookup_one(v, arg, cfg) for v in values if _text(v)]


def note_entry(raw, arg, cfg):
    """One note subform row with a gateway-issued `unique_id`, so a retried write cannot duplicate it."""
    return [{"unique_id": str(uuid.uuid4()), "note_subject": arg or "Helpline report", "note_text": _text(raw)}]


TRANSFORMS = {
    "trim": trim,
    "split_name.first": split_first,
    "split_name.middle": split_middle,
    "split_name.last": split_last,
    "epoch_or_iso_to_date": epoch_or_iso_to_date,
    "age_from_value": age_from_value,
    "digits_only": digits_only,
    "bool": to_bool,
    "constant": constant,
    "lookup": lookup,
    "multi_lookup": multi_lookup,
    "note_entry": note_entry,
}


def apply_transform(spec: str, raw, cfg):
    """Run the transform a rule names (`name` or `name:arg`) on one raw value."""
    name, arg = parse_transform(spec)
    return TRANSFORMS[name](raw, arg, cfg)
