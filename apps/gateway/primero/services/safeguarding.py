"""Connector-independent consent rules applied to the approved route."""

from primero.enums import CONSENT_STOPS_UPDATES


def has_supervisor(consent):
    """Whether the consent names the supervisor who authorised it (a non-blank `supervisor_authorised_by`)."""
    supervisor = consent.get("supervisor_authorised_by")
    return isinstance(supervisor, str) and bool(supervisor.strip())


def consent_issues(consent: dict, prefix: str, *, on_update: bool = False) -> list[tuple[str, str]]:
    """Consent and lawful-basis combinations (v2.9 7.3). Field codes, never values."""
    status, basis = consent["status"], consent["lawful_basis"]
    issues = []
    if basis == "consent" and status != "given" and not on_update:
        issues.append((f"{prefix}.status", "consent_not_given"))
    if basis == "vital_interests":
        if status == "given":
            # Vital interests is for when consent is not given; a given consent has basis consent.
            issues.append((f"{prefix}.lawful_basis", "vital_interests_requires_no_consent"))
        if not has_supervisor(consent):
            issues.append((f"{prefix}.supervisor_authorised_by", "required"))
    if status == "given" and basis != "consent":
        issues.append((f"{prefix}.lawful_basis", "consent_requires_basis_consent"))
    return list(dict.fromkeys(issues))


def _route_issues(consent, prefix, allow_vital_interests, *, on_update=False):
    issues = consent_issues(consent, prefix, on_update=on_update)
    if consent["lawful_basis"] == "vital_interests" and not allow_vital_interests:
        issues.append((f"{prefix}.lawful_basis", "vital_interests_not_allowed"))
    return issues


def create_issues(consent, *, required=True, allow_vital_interests=True):
    """Consent issues for a new referral. A missing consent is an issue only when the route requires consent."""
    if not consent:
        return [("referral.consent", "required")] if required else []
    return _route_issues(consent, "referral.consent", allow_vital_interests)


def update_issues(consent, *, allow_vital_interests=True):
    """Consent issues for a Send Update. No consent block raises no issue.

    A withdrawn or declined consent stops updates, unless the lawful basis is vital interests and a
    supervisor authorised it.
    """
    if not consent:
        return []
    issues = _route_issues(consent, "consent", allow_vital_interests, on_update=True)
    if consent["status"] in CONSENT_STOPS_UPDATES:
        if consent["lawful_basis"] != "vital_interests" or not has_supervisor(consent):
            issues.append(("consent.status", "consent_withdrawn"))
    return issues


def decision_issues(consent, *, allow_vital_interests=True):
    """Consent issues for a consent decision recorded against an existing referral."""
    return _route_issues(consent, "consent", allow_vital_interests, on_update=True)
