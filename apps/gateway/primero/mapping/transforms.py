"""Pure value transforms used by mapping rules (System Design Document, section 8.4.1).

A transform never invents a value. A value it cannot convert raises
`UnmappedValue` (no row in a code table) or `InvalidValue` (wrong shape).
"""

import re
import uuid
from datetime import UTC, date, datetime


class UnmappedValue(Exception):
    """The value has no approved row in its code table."""


class InvalidValue(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def parse_transform(spec: str) -> tuple[str, str | None]:
    """`lookup:sex` -> ("lookup", "sex"); `split_name.first` -> ("split_name.first", None)."""
    name, sep, arg = spec.partition(":")
    return name, (arg if sep else None)


def _text(raw) -> str:
    return str(raw).strip()


def trim(raw, arg, cfg):
    return _text(raw)


def _name_parts(raw) -> list[str]:
    return _text(raw).split()


def split_first(raw, arg, cfg):
    return _name_parts(raw)[0]


def split_middle(raw, arg, cfg):
    parts = _name_parts(raw)
    return " ".join(parts[1:-1]) or None


def split_last(raw, arg, cfg):
    parts = _name_parts(raw)
    return parts[-1] if len(parts) > 1 else None


def epoch_or_iso_to_date(raw, arg, cfg):
    text = _text(raw)
    try:
        if re.fullmatch(r"\d{9,11}", text):
            return datetime.fromtimestamp(int(text), tz=UTC).date().isoformat()
        return date.fromisoformat(text[:10]).isoformat()
    except (ValueError, OverflowError):
        raise InvalidValue("invalid_date") from None


def age_from_value(raw, arg, cfg):
    text = _text(raw)
    if not re.fullmatch(r"\d{1,3}", text) or int(text) > 130:
        raise InvalidValue("invalid_age")
    return int(text)


def digits_only(raw, arg, cfg):
    digits = re.sub(r"\D", "", _text(raw))
    if not digits:
        raise InvalidValue("invalid_value")
    return digits


def to_bool(raw, arg, cfg):
    if isinstance(raw, bool):
        return raw
    text = _text(raw).lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    raise InvalidValue("invalid_boolean")


def constant(raw, arg, cfg):
    if arg in ("true", "false"):
        return arg == "true"
    return int(arg) if arg and arg.isdigit() else arg


def _lookup_one(value, table: str, cfg) -> str:
    row = cfg.lookups[table].get(_text(value))
    if row is None or not row["approved"]:
        raise UnmappedValue(table)
    return row["primero_id"]


def lookup(raw, arg, cfg):
    return _lookup_one(raw, arg, cfg)


def multi_lookup(raw, arg, cfg):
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
    name, arg = parse_transform(spec)
    return TRANSFORMS[name](raw, arg, cfg)
