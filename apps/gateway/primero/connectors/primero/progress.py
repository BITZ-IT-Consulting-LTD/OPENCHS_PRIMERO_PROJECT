"""Read only the gateway transition and case statuses from Primero."""

from primero.connectors.base import Progress
from primero.connectors.errors import NotFound
from primero.enums import CaseProgress, ReferralProgress
from primero.identifiers import gateway_notes_pattern
from primero.mapping.config import MappingConfig


def own_transition_status(transitions: list[dict], cfg: MappingConfig, referral_ref: str) -> str | None:
    """Status of the gateway's own transition on the case, or None when it is not there (or unknown).

    The notes carry the gateway's reference. An exact match wins; otherwise the template with any
    gateway reference matches (a resubmission after a database restore, section 10.8). Several
    matches: the latest.
    """
    template = cfg.referral["notes_template"]
    exact = template.format(referral_ref=referral_ref).strip()
    pattern = gateway_notes_pattern(template)
    chosen = None
    for tier in ("exact", "pattern"):
        found = []
        for t in transitions:
            notes = str(t.get("notes") or "").strip()
            if (notes == exact) if tier == "exact" else bool(pattern and pattern.fullmatch(notes)):
                found.append(t)
        if found:
            chosen = max(found, key=lambda t: str(t.get("created_at") or ""))
            break
    if chosen is None:
        return None
    value = chosen.get("status")
    return value if value in ReferralProgress.values else ""


def read_progress(client, target, mapping):
    """Read the gateway referral's transition status and the case status (section 8.12).

    A missing case gives `case_found=False`. The referral status is None when the gateway's referral is
    not on the case and an empty string when its status is unknown; an unknown case status is None.
    """
    try:
        transitions = client.list_referrals(target.remote_id)
    except NotFound:
        return Progress(case_found=False)
    case = client.get_case(target.remote_id, ["status"])
    status = own_transition_status(transitions, mapping, target.referral_reference)
    case_status = (case or {}).get("status")
    return Progress(status, case_status if case_status in CaseProgress.values else None, case_found=case is not None)
