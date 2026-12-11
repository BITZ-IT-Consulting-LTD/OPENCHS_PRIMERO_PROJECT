"""Synthetic request bodies (System Design Document, Appendix A). No real data."""

import copy
import io
import re

from django.core.management import call_command
from django.utils.dateparse import parse_datetime

BASE_REFERRAL = {
    "referral": {
        "openchs_referral_id": "R-000123",
        "service_code": "health_medical_service",
        "initiated_by": "agent.test01",
        "confirmed_at": "2000-01-01T10:00:00Z",
        "emergency": False,
        "partial": False,
        "reporter_anonymous": True,
        "supervisor_consulted": False,
        "abr_id": "",
        "consent": {
            "status": "given",
            "lawful_basis": "consent",
            "obtained_from": "child",
            "supervisor_authorised_by": None,
        },
    },
    "case": {
        "id": "900001",
        "narrative": "Synthetic narrative for testing only.",
        "created_on": "946720800",
        "cat_id_1": "362263",
        "reporter_phone": "0000000000",
        "clients": [
            {
                "contact_fullname": "Test Child Example",
                "contact_sex_id": "122",
                "contact_age": "12",
                "contact_location_id_2": "LS-CC-07",
            }
        ],
    },
}


def referral_body(referral=None, case=None, client=None) -> dict:
    """A valid Create Referral body, with optional overrides merged into each part."""
    body = copy.deepcopy(BASE_REFERRAL)
    body["referral"].update(referral or {})
    if isinstance(body["referral"].get("confirmed_at"), str):  # the service takes the parsed datetime
        body["referral"]["confirmed_at"] = parse_datetime(body["referral"]["confirmed_at"])
    body["case"].update(case or {})
    if "openchs_referral_id" in (referral or {}) and "id" not in (case or {}):
        # A different referral id stands for a different helpline case (one live referral per case).
        body["case"]["id"] = "C-" + body["referral"]["openchs_referral_id"]
    if client is not None:
        body["case"]["clients"][0].update(client)
    return body


def create_client_key(name="openchs-test") -> str:
    out = io.StringIO()
    call_command("primero_client_key", "create", name, stdout=out)
    return re.search(r"(ochs_\S+)", out.getvalue()).group(1)
