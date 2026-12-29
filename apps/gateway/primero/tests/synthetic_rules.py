"""The rules of the approved synthetic dataset (`docs/evidence/SYNTHETIC_DATASET.md`), as code.

`violations(data)` returns one line per broken rule, `path: rule`, never the offending value, so a
failing run cannot copy a real-looking record into a CI log. The rule numbers match the document.
"""

import re
from datetime import datetime

# R2: the only words a person's name may be made of.
RESERVED_NAME_WORDS = frozenset({"test", "child", "example", "sample", "demo", "synthetic", "training"})

# R1: the closed list of fields. A field that is not listed is refused until its rule is written down.
STRUCTURAL = {"referral", "case", "clients", "update", "consent"}
NAME_FIELDS = {"contact_fullname"}
STAFF_FIELDS = {"initiated_by", "recorded_by", "supervisor_authorised_by"}
TEXT_FIELDS = {"narrative", "reason", "subject"}
CODE_FIELDS = {"cat_id_1", "contact_sex_id", "category", "route_code", "service_code", "type", "status", "lawful_basis"}
ENUM_FIELDS = {"obtained_from"}
BOOLEAN_FIELDS = {"emergency", "partial", "reporter_anonymous", "supervisor_consulted"}
ID_FIELDS = {"id", "source_case_id", "openchs_referral_id", "source_record_id"}
ALLOWED_FIELDS = (
    STRUCTURAL
    | NAME_FIELDS
    | STAFF_FIELDS
    | TEXT_FIELDS
    | CODE_FIELDS
    | ENUM_FIELDS
    | BOOLEAN_FIELDS
    | ID_FIELDS
    | {"abr_id", "reporter_phone", "contact_age", "contact_location_id_2", "created_on", "confirmed_at"}
)

PHONE = re.compile(r"^0{6}\d{4}$")  # R3
STAFF = re.compile(r"^((agent|supervisor|operator)\.test\d{2}|training-agent)$")  # R4
SYNTHETIC_ID = re.compile(r"^(SYN-[A-Z0-9]+(-[A-Z0-9]+)*|TRAINING-[A-Z0-9]+(-[A-Z0-9]+)*)$")  # R5
RESERVED_CASE_NUMBER = re.compile(r"^9000\d{2}$")  # R5, the case ID of docs/examples
RESERVED_REFERRAL_NUMBER = re.compile(r"^R-000\d{3}$")  # R5, the referral ID of docs/examples
RESERVED_ABR = re.compile(r"^(123456|012345)[12]0000\d$")  # R6
TOO_SHORT_ABR = re.compile(r"^\d{1,5}$")  # R6: an invalid ABR ID used on purpose
COUNCIL_CODE = re.compile(r"^LS-[A-Z]{2}-\d{2}$")  # R8
CODE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # R10
CONTACT = re.compile(
    r"(@|https?:|www\.|://|\b\d{1,3}(\.\d{1,3}){3}\b|\b[a-z0-9-]+\.(com|org|net|gov|ls|int|co)\b)", re.I
)
MAX_TEXT = 200
EARLIEST_TIMESTAMP = 946684800  # 2000-01-01T00:00:00Z


def _scalar_violations(key: str, value, path: str) -> list[str]:
    bad = []
    text = value if isinstance(value, str) else None

    if key in STRUCTURAL:
        bad.append(f"{path}: R1 this block must be an object")
    elif key in NAME_FIELDS:
        words = re.findall(r"[^\s]+", text or "")
        if not words or any(w.lower() not in RESERVED_NAME_WORDS for w in words):
            bad.append(f"{path}: R2 a name must be made only of reserved words")
    elif key == "reporter_phone":
        if text is None or not PHONE.match(text):
            bad.append(f"{path}: R3 a phone number must be ten digits starting with six zeros")
    elif key in STAFF_FIELDS:
        if value is not None and (text is None or not STAFF.match(text)):
            bad.append(f"{path}: R4 a staff identifier must be agent|supervisor|operator.testNN or training-agent")
    elif key in ID_FIELDS:
        ok = text is not None and (
            SYNTHETIC_ID.match(text)
            or (key == "id" and RESERVED_CASE_NUMBER.match(text))
            or (key == "openchs_referral_id" and RESERVED_REFERRAL_NUMBER.match(text))
        )
        if not ok:
            bad.append(f"{path}: R5 an identifier must start with SYN- or TRAINING- or be in the reserved range")
    elif key == "abr_id":
        if value is not None and (
            text is None or not (text == "" or RESERVED_ABR.match(text) or TOO_SHORT_ABR.match(text))
        ):
            bad.append(f"{path}: R6 an ABR ID must be blank, in the reserved range, or too short to be valid")
    elif key in TEXT_FIELDS:
        if value is None:
            return bad
        if text is None or "synthetic" not in text.lower() or re.search(r"\d", text) or len(text) > MAX_TEXT:
            bad.append(f"{path}: R7 free text must say it is synthetic, hold no digits and stay short")
    elif key == "contact_location_id_2":
        if text is None or not COUNCIL_CODE.match(text):
            bad.append(f"{path}: R8 a place must be a district or council code")
    elif key == "contact_age":
        if text is None or not text.isascii() or not text.isdecimal() or not 0 <= int(text) <= 17:
            bad.append(f"{path}: R9 only an age from 0 to 17 is allowed, never a date of birth")
    elif key == "created_on":
        if text is None or not text.isascii() or not text.isdecimal() or int(text) < EARLIEST_TIMESTAMP:
            bad.append(f"{path}: R9 a timestamp must be epoch seconds from 2000-01-01")
    elif key == "confirmed_at":
        try:
            if text is None or datetime.fromisoformat(text.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            bad.append(f"{path}: R9 a timestamp must be ISO 8601 with its offset")
    elif key in BOOLEAN_FIELDS:
        if not isinstance(value, bool):
            bad.append(f"{path}: R10 must be true or false")
    elif key in CODE_FIELDS | ENUM_FIELDS and value is not None:
        if text is None or not CODE.match(text):
            bad.append(f"{path}: R10 a code is letters, digits, underscore or hyphen only")

    if text is not None and CONTACT.search(text):
        bad.append(f"{path}: R11 no e-mail address, web address, host name or IP address")
    return bad


def violations(data, path: str = "$", key: str = "") -> list[str]:
    """Every rule the data breaks, as `path: rule` lines without the values."""
    bad: list[str] = []
    if isinstance(data, dict):
        for name, value in data.items():
            here = f"{path}.{name}"
            if name not in ALLOWED_FIELDS:
                bad.append(f"{here}: R1 field is not on the approved list")
            else:
                bad += violations(value, here, name)
    elif isinstance(data, list):
        for i, item in enumerate(data):
            bad += violations(item, f"{path}[{i}]", key)
    else:
        bad += _scalar_violations(key, data, path)
    return bad
