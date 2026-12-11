"""Approved per-route envelope profiles with a bounded identifier grammar."""

import re
from dataclasses import dataclass

OPENCHS_ID_PATTERN = r"^[01]\d{5}[12]\d{5}$"
OPTIONAL = frozenset({"reporter_anonymous", "abr_id", "emergency", "partial", "supervisor_consulted"})
REQUIRED_CORE = frozenset(
    {"openchs_referral_id", "source_record_id", "route_code", "service_code", "initiated_by", "confirmed_at", "consent"}
)
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
ATOM = re.compile(r"(?:\[(?:[A-Za-z0-9_-]|\\[dw])+\]|\\[dw]|[A-Za-z0-9_.-])")
QUANTIFIER = re.compile(r"\{([0-9]{1,2})(?:,([0-9]{1,2}))?\}")


@dataclass(frozen=True)
class Profile:
    name: str
    required: frozenset[str]
    identifier_field: str
    identifier_pattern: str
    consent_required: bool
    allow_vital_interests: bool


def _check_pattern(pattern):
    if not isinstance(pattern, str) or len(pattern) > 128:
        raise ValueError("Choose a short identifier regex.")
    text = pattern.removeprefix("^").removesuffix("$")
    variable = 0
    index = 0
    while index < len(text):
        match = ATOM.match(text, index)
        if not match:
            raise ValueError("Use literal characters, classes and bounded repetitions in the identifier regex.")
        index = match.end()
        quantifier = QUANTIFIER.match(text, index)
        if quantifier:
            lo = int(quantifier[1])
            hi = int(quantifier[2]) if quantifier[2] else lo
            if lo > hi or hi > 64:
                raise ValueError("Use identifier repetition bounds from 0 to 64.")
            variable += lo != hi
            index = quantifier.end()
    if variable > 1:
        raise ValueError("Use at most one variable-width segment in the identifier regex.")
    try:
        re.compile(pattern)
    except re.error:
        raise ValueError("Invalid identifier regex.") from None


def envelope_profile(config=None):
    if config is None:
        config = {}
    if not isinstance(config, dict) or config.keys() - {
        "name",
        "required",
        "identifier_field",
        "identifier_pattern",
        "consent",
        "allow_vital_interests",
    }:
        raise ValueError("Use supported envelope profile fields.")
    name = config.get("name", "openchs")
    if name not in ("openchs", "generic"):
        raise ValueError("Choose the OPENCHS or generic envelope profile.")
    field = config.get("identifier_field", "abr_id" if name == "openchs" else "")
    pattern = config.get("identifier_pattern", OPENCHS_ID_PATTERN if name == "openchs" else "")
    required = config.get("required", ["reporter_anonymous"] if name == "openchs" else [])
    consent = config.get("consent", "required")
    override = config.get("allow_vital_interests", True)
    if (
        not isinstance(field, str)
        or field
        and (not NAME.fullmatch(field) or field in REQUIRED_CORE or field in OPTIONAL - {"abr_id"})
    ):
        raise ValueError("Choose a dedicated identifier field name.")
    if not isinstance(required, list) or not all(
        isinstance(k, str) and k in OPTIONAL | {field} and k for k in required
    ):
        raise ValueError("Choose supported required envelope fields.")
    if consent not in ("required", "not_applicable") or type(override) is not bool:
        raise ValueError("Choose a consent policy and emergency override setting.")
    if name == "openchs" and consent != "required":
        raise ValueError("The OPENCHS profile requires consent.")
    if not isinstance(pattern, str) or pattern and not field:
        raise ValueError("An identifier regex requires an identifier field.")
    if pattern:
        _check_pattern(pattern)
    return Profile(name, frozenset(required), field, pattern, consent == "required", override)


def wire_profile(route):
    return envelope_profile(route.envelope_profile if route is not None else {})
