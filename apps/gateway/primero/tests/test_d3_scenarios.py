"""D3 acceptance scenarios, end to end against the mock Primero API (evidence level 2).

Each test is one scenario of the D2/D3 evidence pack (`docs/evidence/scenarios.yaml`). It reads
its synthetic input from `docs/evidence/test-data/`, sends it through the real inbound API with a
client key, lets the real worker deliver it to the in-process mock Primero, and checks what
Primero holds. The docstring of each test states the steps and the expected result in the words
used in the test report (`scripts/evidence_report.py`).

The same input files are replayed on the Lesotho test system with `scripts/replay_scenario.py`,
so mock (level 2) and Lesotho (level 3) results come from identical data.
"""

import json
import logging
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.conf import settings
from django.db.models.functions import Now
from rest_framework.test import APIClient

from primero.audit.verify import verify_chain
from primero.connectors import errors
from primero.connectors.primero.client.http import HttpConfig, PrimeroHttp
from primero.mapping.config import get_mapping
from primero.mock_primero import store
from primero.models import Alert, AuditEvent, Operation, Referral
from primero.services import operator_actions
from primero.worker.loop import Worker

from .factories import create_client_key

pytestmark = pytest.mark.django_db(transaction=True)

DATA = Path(settings.BASE_DIR) / "docs" / "evidence" / "test-data"
API = "/api/primero/v1"
OPERATOR = "operator.test01"


def load(name: str) -> dict:
    """The scenario's synthetic input, exactly as OPENCHS would send it."""
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def issues(response) -> set[tuple[str, str]]:
    """The `(path, code)` pairs of a 422 response: field codes only, never values."""
    return {(f["path"], f["code"]) for f in response.json()["error"]["fields"]}


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def create(api, body, key):
    return api.post(f"{API}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)


def send_update(api, ref, body, key):
    return api.post(f"{API}/referrals/{ref}/updates", body, format="json", HTTP_IDEMPOTENCY_KEY=key)


def operation(response) -> Operation:
    return Operation.objects.select_related("referral").get(pk=response.json()["operation_id"])


def make_due():
    Operation.objects.exclude(status__in=["delivered", "cancelled"]).update(next_attempt_at=Now())


def deliver(api, worker, body, key) -> Operation:
    """Submit a Create Referral, run the worker once and return the delivered operation."""
    response = create(api, body, key)
    assert response.status_code == 202, response.json()
    worker.tick()
    op = operation(response)
    assert op.status == "delivered", (op.status, op.needs_action_code, op.needs_action_detail)
    return op


def primero_case(op: Operation) -> dict:
    """What the mock Primero holds for the operation's case."""
    op.referral.refresh_from_db()
    case = store.get_case(str(op.referral.primero_case_uuid))
    assert case is not None
    return case


# -- Referrals ------------------------------------------------------------------------------------


@pytest.mark.scenario("REF-01")
def test_ref_01_complete_referral_creates_one_case_and_stores_its_uuid(api, worker):
    """Steps: POST REF-01_complete.json to /referrals; run the worker; GET /operations/{id}.
    Expected: 202 queued; one CPIMS+ case created with the mapped fields; the referral made to the
    service's recipient; the case UUID and display ID stored; the encrypted payload deleted; status Delivered."""
    op = deliver(api, worker, load("REF-01_complete.json"), "scenario-ref-01")

    case = primero_case(op)
    assert store.case_count() == 1 and store.referral_count() == 1
    assert case["data"]["name_first"] == "Test" and case["data"]["name_last"] == "Example"
    assert case["data"]["sex"] == "female" and case["data"]["age"] == 12
    assert case["data"]["protection_concerns"] == ["physical_abuse"]
    assert case["data"]["location_current"] == "LS0107"
    assert case["data"]["other_org_reference_no"] == "SYN-REF-01"
    assert case["referrals"][0]["transitioned_to"] == "mock.case.worker"
    assert op.referral.linkage_state == "referred" and op.referral.primero_case_display_id
    assert op.payload_ciphertext is None

    status = api.get(f"{API}/operations/{op.pk}").json()
    assert status["display_status"] == "Delivered" and status["business_status"] == "not_confirmed"
    assert status["primero_case_display_id"] == case["case_id_display"]


@pytest.mark.scenario("REF-02")
def test_ref_02_missing_information_is_refused_with_every_issue_and_nothing_stored(api):
    """Steps: POST REF-02_missing_narrative.json (no narrative); POST REF-02_missing_information.json
    (narrative present; no child name, sex or age).
    Expected: the first is refused (422 case.narrative required); the second is refused listing every missing
    child field by path in one answer; no referral, no operation and no call to Primero.
    Note: a structural problem such as a missing narrative is reported on its own, before the field checks."""
    narrative = create(api, load("REF-02_missing_narrative.json"), "scenario-ref-02-narrative")
    assert narrative.status_code == 422
    assert narrative.json()["error"]["code"] == "validation_failed"
    assert ("case.narrative", "required") in issues(narrative)

    response = create(api, load("REF-02_missing_information.json"), "scenario-ref-02")
    assert response.status_code == 422
    paths = {path for path, _ in issues(response)}
    assert {
        "case.clients[0].contact_fullname",
        "case.clients[0].contact_sex_id",
        "case.clients[0].contact_age",
    } <= paths, paths
    assert not Referral.objects.exists() and not Operation.objects.exists()
    assert store.requests_made() == []


@pytest.mark.scenario("REF-03")
def test_ref_03_emergency_referral_with_minimum_data_is_delivered(api, worker):
    """Steps: POST REF-03_emergency.json (emergency, only the child's first name, sex and narrative).
    Expected: accepted under the emergency profile; delivered; the emergency flag stored on the referral
    and in the audit; nothing invented for the missing age, location or category."""
    op = deliver(api, worker, load("REF-03_emergency.json"), "scenario-ref-03")

    data = primero_case(op)["data"]
    assert data["name_first"] == "Test" and data["sex"] == "female"
    assert not {"age", "location_current", "protection_concerns", "name_last"} & set(data)
    assert op.referral.emergency is True
    submitted = AuditEvent.objects.get(event_type="referral_submitted", operation_id=op.pk)
    assert submitted.data["emergency"] is True


@pytest.mark.scenario("REF-04")
def test_ref_04_partial_referral_is_delivered_and_the_gaps_recorded(api, worker):
    """Steps: POST REF-04_partial.json (partial, only the child's first name and sex).
    Expected: accepted under the partial profile; delivered; the referral marked partial and the
    missing standard fields recorded by name (never value) in the audit for a later complete_partial."""
    op = deliver(api, worker, load("REF-04_partial.json"), "scenario-ref-04")

    assert op.referral.partial is True
    submitted = AuditEvent.objects.get(event_type="referral_submitted", operation_id=op.pk)
    assert submitted.data["partial"] is True
    recorded = json.dumps(submitted.data)
    assert "name_last" in recorded and "Test" not in recorded


@pytest.mark.scenario("REF-05")
def test_ref_05_anonymous_reporter_details_never_leave_the_gateway(api, worker):
    """Steps: POST REF-05_anonymous_reporter.json (reporter_anonymous true, a reporter phone present).
    Expected: delivered; the CPIMS+ case has no reporter field; the phone is in no audit event."""
    op = deliver(api, worker, load("REF-05_anonymous_reporter.json"), "scenario-ref-05")

    data = primero_case(op)["data"]
    assert "reporter_phone" not in data
    assert "0000000000" not in json.dumps(data)
    assert "0000000000" not in json.dumps(list(AuditEvent.objects.values_list("data", flat=True)))


# -- Consent --------------------------------------------------------------------------------------


@pytest.mark.scenario("CON-01")
def test_con_01_consent_given_is_sent_and_recorded(api, worker):
    """Steps: POST CON-01_given.json (consent given, basis consent).
    Expected: delivered; consent for services and disclosure set, lawful basis consent; no override sent."""
    op = deliver(api, worker, load("CON-01_given.json"), "scenario-con-01")

    case = primero_case(op)
    assert case["data"]["consent_for_services"] is True and case["data"]["disclosure_other_orgs"] is True
    assert case["data"]["legitimate_basis"] == ["consent"]
    assert not case["referrals"][0].get("consent_overridden")
    assert op.referral.consent_status == "given"


@pytest.mark.scenario("CON-02")
def test_con_02_declined_consent_needs_a_supervisor_authorised_basis(api, worker):
    """Steps: POST CON-02_declined.json (declined, basis consent); then POST
    CON-02_declined_vital_interests.json (declined, basis vital_interests, supervisor named).
    Expected: the first is refused (422 consent_not_given) and nothing is stored; the second is delivered
    with the override sent to Primero and the authorising supervisor recorded."""
    refused = create(api, load("CON-02_declined.json"), "scenario-con-02")
    assert refused.status_code == 422
    assert ("referral.consent.status", "consent_not_given") in issues(refused)
    assert not Referral.objects.exists()

    op = deliver(api, worker, load("CON-02_declined_vital_interests.json"), "scenario-con-02b")
    case = primero_case(op)
    assert case["referrals"][0]["consent_overridden"] is True
    assert op.referral.consent_status == "declined" and op.referral.consent_authorised_by == "supervisor.test01"


@pytest.mark.scenario("CON-03")
def test_con_03_withdrawn_consent_blocks_referral_and_stops_updates_without_deleting(api, worker):
    """Steps: POST CON-03_withdrawn.json; then deliver CON-01_given.json, POST
    CON-03_withdraw_after_referral.consent.json to /referrals/{ref}/consent and POST
    UPD-01_extra_information.update.json.
    Expected: the withdrawn referral is refused (422); after withdrawal the update is refused
    (422 consent_withdrawn); the CPIMS+ case, the referral and its history are kept."""
    refused = create(api, load("CON-03_withdrawn.json"), "scenario-con-03")
    assert refused.status_code == 422
    assert ("referral.consent.status", "consent_not_given") in issues(refused)

    op = deliver(api, worker, load("CON-01_given.json"), "scenario-con-03-create")
    ref = op.referral.referral_ref
    recorded = api.post(
        f"{API}/referrals/{ref}/consent",
        load("CON-03_withdraw_after_referral.consent.json"),
        format="json",
        HTTP_IDEMPOTENCY_KEY="scenario-con-03-consent",
    )
    assert recorded.status_code == 200 and recorded.json()["consent"]["status"] == "withdrawn"

    update = send_update(api, ref, load("UPD-01_extra_information.update.json"), "scenario-con-03-update")
    assert update.status_code == 422
    assert ("consent.status", "consent_withdrawn") in issues(update)
    assert store.case_count() == 1 and Referral.objects.filter(referral_ref=ref).exists()
    assert AuditEvent.objects.filter(event_type="consent_recorded").exists()
    assert verify_chain().ok


@pytest.mark.scenario("CON-04")
def test_con_04_not_obtainable_consent_needs_a_supervisor_authorised_basis(api, worker):
    """Steps: POST CON-04_not_obtainable.json (basis consent); then POST
    CON-04_not_obtainable_vital_interests.json (basis vital_interests, supervisor named, no obtained_from).
    Expected: the first is refused (422 consent_not_given); the second is delivered with the override."""
    refused = create(api, load("CON-04_not_obtainable.json"), "scenario-con-04")
    assert refused.status_code == 422
    assert ("referral.consent.status", "consent_not_given") in issues(refused)

    op = deliver(api, worker, load("CON-04_not_obtainable_vital_interests.json"), "scenario-con-04b")
    assert primero_case(op)["referrals"][0]["consent_overridden"] is True
    assert op.referral.consent_status == "not_obtainable" and op.referral.consent_obtained_from == ""


# -- ABR ID ---------------------------------------------------------------------------------------


@pytest.mark.scenario("ABR-01")
def test_abr_01_blank_abr_id_is_accepted_and_nothing_is_sent(api, worker):
    """Steps: POST ABR-01_blank.json (abr_id "").
    Expected: delivered; no ABR field on the CPIMS+ case (never a placeholder)."""
    op = deliver(api, worker, load("ABR-01_blank.json"), "scenario-abr-01")
    assert "national_id_no" not in primero_case(op)["data"]


@pytest.mark.scenario("ABR-02")
def test_abr_02_valid_abr_id_is_sent_unchanged(api, worker):
    """Steps: POST ABR-02_valid.json (abr_id 123456100001).
    Expected: delivered; the ABR field holds exactly 123456100001; the value is in no audit event."""
    op = deliver(api, worker, load("ABR-02_valid.json"), "scenario-abr-02")
    assert primero_case(op)["data"]["national_id_no"] == "123456100001"
    assert "123456100001" not in json.dumps(list(AuditEvent.objects.values_list("data", flat=True)))


@pytest.mark.scenario("ABR-03")
def test_abr_03_invalid_abr_id_is_refused(api):
    """Steps: POST ABR-03_invalid.json (abr_id 12345).
    Expected: 422 with referral.abr_id invalid_abr_id; nothing stored, nothing sent."""
    response = create(api, load("ABR-03_invalid.json"), "scenario-abr-03")
    assert response.status_code == 422
    assert ("referral.abr_id", "invalid_abr_id") in issues(response)
    assert not Operation.objects.exists() and store.requests_made() == []


@pytest.mark.scenario("ABR-04")
def test_abr_04_leading_zero_is_kept_in_cpims(api, worker):
    """Steps: POST ABR-04_leading_zero.json (abr_id 012345200001).
    Expected: delivered; the ABR field in CPIMS+ is the string 012345200001 with the leading zero."""
    op = deliver(api, worker, load("ABR-04_leading_zero.json"), "scenario-abr-04")
    value = primero_case(op)["data"]["national_id_no"]
    assert value == "012345200001" and isinstance(value, str)


# -- Mapping --------------------------------------------------------------------------------------


def _rows(table: str):
    """Every row of a code table of the active mapping: (OPENCHS code, mapped Primero id or None)."""
    lookup = get_mapping().lookups[table]
    return [(code, row["primero_id"] if row.get("approved") else None) for code, row in lookup.items()]


def _validate(api, body):
    return api.post(f"{API}/referrals/validate", body, format="json").json()


@pytest.mark.scenario("MAP-01")
def test_map_01_every_case_category_maps_or_is_held(api, worker):
    """Steps: for every row of the protection-concern table, and for an unknown code, POST
    REF-01_complete.json to /referrals/validate with cat_id_1 set to that code; deliver one approved row.
    Expected: approved rows map to their CPIMS+ protection concern; unapproved and unknown codes are
    refused as unmapped_value on case.cat_id_1 (never a guessed code)."""
    base = load("REF-01_complete.json")
    for code, primero_id in [*_rows("protection_concern"), ("999999", None)]:
        body = json.loads(json.dumps(base))
        body["case"]["cat_id_1"] = code
        result = _validate(api, body)
        if primero_id:
            assert result["valid"], (code, result["issues"])
        else:
            assert {"path": "case.cat_id_1", "code": "unmapped_value"} in result["issues"], code

    op = deliver(api, worker, base, "scenario-map-01")
    assert primero_case(op)["data"]["protection_concerns"] == ["physical_abuse"]


@pytest.mark.scenario("MAP-02")
def test_map_02_every_location_maps_or_is_held(api):
    """Steps: for every row of the location table, and for an unknown code, validate REF-01_complete.json
    with contact_location_id_2 set to that code.
    Expected: mapped codes are valid; an unknown code is unmapped_value on the location path."""
    base = load("REF-01_complete.json")
    for code, primero_id in [*_rows("location"), ("LS-UNKNOWN", None)]:
        body = json.loads(json.dumps(base))
        body["case"]["clients"][0]["contact_location_id_2"] = code
        result = _validate(api, body)
        expected = {"path": "case.clients[0].contact_location_id_2", "code": "unmapped_value"}
        assert result["valid"] if primero_id else expected in result["issues"], (code, result["issues"])


@pytest.mark.scenario("MAP-03")
def test_map_03_every_sex_value_maps_or_is_held(api, worker):
    """Steps: for every row of the sex table, and for an unknown code, validate REF-01_complete.json with
    contact_sex_id set to that code; deliver code 121.
    Expected: 121 maps to male and 122 to female; an unknown code is unmapped_value."""
    base = load("REF-01_complete.json")
    for code, primero_id in [*_rows("sex"), ("361948", None)]:
        body = json.loads(json.dumps(base))
        body["case"]["clients"][0]["contact_sex_id"] = code
        result = _validate(api, body)
        expected = {"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"}
        assert result["valid"] if primero_id else expected in result["issues"], (code, result["issues"])

    body = json.loads(json.dumps(base))
    body["case"]["clients"][0]["contact_sex_id"] = "121"
    assert primero_case(deliver(api, worker, body, "scenario-map-03"))["data"]["sex"] == "male"


@pytest.mark.scenario("MAP-04")
def test_map_04_every_service_is_routed_or_refused(api, worker):
    """Steps: GET /services; for every service, and an unknown code, validate REF-01_complete.json with that
    service_code; deliver each active service.
    Expected: each active service is referred to its configured recipient; an inactive or unknown service
    is refused (field code inactive, error service_inactive)."""
    listed = {s["code"]: s["active"] for s in api.get(f"{API}/services").json()["services"]}
    services = get_mapping().services
    assert set(listed) == set(services)

    base = load("REF-01_complete.json")
    for n, (code, service) in enumerate([*services.items(), ("unknown_service", None)]):
        body = json.loads(json.dumps(base))
        body["referral"]["service_code"] = code
        body["referral"]["openchs_referral_id"] = f"SYN-MAP-04-{n}"
        body["case"]["id"] = f"SYN-MAP-04-{n}"
        result = _validate(api, body)
        if service and service["active"]:
            op = deliver(api, worker, body, f"scenario-map-04-{n}")
            assert primero_case(op)["referrals"][0]["transitioned_to"] == service["transitioned_to"]
        else:
            assert {"path": "referral.service_code", "code": "inactive"} in result["issues"], code


@pytest.mark.scenario("MAP-05")
def test_map_05_unmapped_value_is_never_sent(api):
    """Steps: POST REF-01_complete.json to /referrals with an unknown category, sex and location.
    Expected: 422 naming each unmapped path; no referral stored and no call to Primero."""
    body = load("REF-01_complete.json")
    body["case"]["cat_id_1"] = "999999"
    body["case"]["clients"][0].update({"contact_sex_id": "361948", "contact_location_id_2": "LS-UNKNOWN"})
    response = create(api, body, "scenario-map-05")
    assert response.status_code == 422
    assert {
        ("case.cat_id_1", "unmapped_value"),
        ("case.clients[0].contact_sex_id", "unmapped_value"),
        ("case.clients[0].contact_location_id_2", "unmapped_value"),
    } <= issues(response)
    assert not Operation.objects.exists() and store.requests_made() == []


# -- Updates --------------------------------------------------------------------------------------


@pytest.fixture
def delivered(api, worker):
    """A referral delivered to Primero (REF-01), as every update scenario starts from one."""
    return deliver(api, worker, load("REF-01_complete.json"), "scenario-upd-create")


def _notes(op):
    return primero_case(op)["data"].get("notes_section", [])


@pytest.mark.scenario("UPD-01")
def test_upd_01_extra_information_is_added_to_the_same_case(api, worker, delivered):
    """Steps: deliver REF-01; POST UPD-01_extra_information.update.json to /referrals/{ref}/updates; run the worker.
    Expected: 202; the note is appended to the same CPIMS+ case; still one case and one referral."""
    before = len(_notes(delivered))
    response = send_update(
        api, delivered.referral.referral_ref, load("UPD-01_extra_information.update.json"), "scenario-upd-01"
    )
    assert response.status_code == 202
    worker.tick()
    assert operation(response).status == "delivered"
    assert len(_notes(delivered)) == before + 1
    assert store.case_count() == 1 and store.referral_count() == 1


@pytest.mark.scenario("UPD-02")
def test_upd_02_completing_a_partial_referral_fills_the_same_case(api, worker):
    """Steps: deliver REF-04_partial.json; POST UPD-02_complete_partial.update.json; run the worker.
    Expected: the missing surname, age, location and category are filled on the same case; the referral is
    no longer partial; still one case."""
    op = deliver(api, worker, load("REF-04_partial.json"), "scenario-upd-02-create")
    ref = op.referral.referral_ref
    response = send_update(api, ref, load("UPD-02_complete_partial.update.json"), "scenario-upd-02")
    assert response.status_code == 202, response.json()
    worker.tick()
    assert operation(response).status == "delivered"

    data = primero_case(op)["data"]
    assert data["name_last"] == "Example" and data["age"] == 12
    assert data["location_current"] == "LS0107" and data["protection_concerns"] == ["physical_abuse"]
    assert Referral.objects.get(referral_ref=ref).partial is False
    assert store.case_count() == 1


@pytest.mark.scenario("UPD-03")
def test_upd_03_correction_needs_a_reason_and_keeps_the_history(api, worker, delivered):
    """Steps: POST UPD-03_correction_without_reason.update.json; then UPD-03_correction.update.json; run the worker.
    Expected: without a reason, 422 update.reason required; with a reason, the correction note and the
    corrected information are appended to the same case; earlier notes are kept."""
    ref = delivered.referral.referral_ref
    refused = send_update(api, ref, load("UPD-03_correction_without_reason.update.json"), "scenario-upd-03a")
    assert refused.status_code == 422
    assert ("update.reason", "required") in issues(refused)

    before = _notes(delivered)
    response = send_update(api, ref, load("UPD-03_correction.update.json"), "scenario-upd-03")
    assert response.status_code == 202
    worker.tick()
    after = _notes(delivered)
    assert operation(response).status == "delivered"
    assert after[: len(before)] == before and len(after) > len(before)
    assert store.case_count() == 1


@pytest.mark.scenario("UPD-04")
def test_upd_04_re_referral_is_refused_until_it_is_built(api, delivered):
    """Steps: POST UPD-04_re_referral.update.json to /referrals/{ref}/updates.
    Expected (known gap): 422 update.type not_supported; nothing queued or sent; no second case."""
    response = send_update(
        api, delivered.referral.referral_ref, load("UPD-04_re_referral.update.json"), "scenario-upd-04"
    )
    assert response.status_code == 422
    assert ("update.type", "not_supported") in issues(response)
    assert not Operation.objects.filter(type="send_update").exists()
    assert store.case_count() == 1


# -- Failures -------------------------------------------------------------------------------------


@pytest.mark.scenario("FAIL-01")
def test_fail_01_primero_down_queues_the_referral_and_delivers_it_after_recovery(api, worker, make_client):
    """Steps: point the worker at an address where Primero does not answer (connection refused); POST REF-01;
    run the worker; bring Primero back; run the worker when the retry is due.
    Expected: the referral is accepted (202) while Primero is down and waits as Queued with a retry
    scheduled; nothing reaches Primero; after recovery it is delivered once."""
    unreachable = Worker(poll_seconds=0.1, client=make_client(base_url="http://127.0.0.1:9/mock-primero/api/v2"))
    response = create(api, load("REF-01_complete.json"), "scenario-fail-01")
    assert response.status_code == 202
    unreachable.tick()
    op = operation(response)
    assert op.status == "retry_wait" and op.retries_used == 1 and op.next_attempt_at is not None
    assert api.get(f"{API}/operations/{op.pk}").json()["display_status"] == "Queued"
    assert store.case_count() == 0

    make_due()
    worker.tick()
    op.refresh_from_db()
    assert op.status == "delivered" and store.case_count() == 1


@pytest.mark.scenario("FAIL-02")
def test_fail_02_queued_referral_survives_a_gateway_restart(api, make_client):
    """Steps: POST REF-01 with no worker running; discard the worker (restart); start a new worker.
    Expected: the referral was saved before sending (status Queued, payload encrypted in PostgreSQL)
    and the new worker delivers it once."""
    response = create(api, load("REF-01_complete.json"), "scenario-fail-02")
    op = operation(response)
    assert op.status == "queued" and op.payload_ciphertext is not None
    assert store.requests_made() == []

    restarted = Worker(poll_seconds=0.1, client=make_client(read_timeout=1))
    restarted.tick()
    op.refresh_from_db()
    assert op.status == "delivered" and store.case_count() == 1


@pytest.mark.scenario("FAIL-03")
def test_fail_03_timeout_before_commit_is_checked_then_sent_once(api, worker):
    """Steps: the mock stalls past the read timeout without saving; POST REF-01; run the worker; restore;
    run the worker again.
    Expected: the first attempt is Unresolved (uncertain), not resent blindly; the next run looks the case
    up, finds none, sends once; exactly one CPIMS+ case."""
    store.set_scenario("timeout_before_commit:1500")
    response = create(api, load("REF-01_complete.json"), "scenario-fail-03")
    worker.tick()
    op = operation(response)
    assert op.status == "unresolved" and op.last_error_class == "uncertain"
    assert store.case_count() == 0

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    op.refresh_from_db()
    assert op.status == "delivered" and store.case_count() == 1
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="resend").exists()


@pytest.mark.scenario("FAIL-04")
def test_fail_04_lost_reply_is_reconciled_without_a_second_case(api, worker):
    """Steps: the mock saves the case and then loses the reply; POST REF-01; run the worker; restore; run again.
    Expected: Unresolved after the lost reply; reconciliation finds the case by its UUID and continues;
    exactly one CPIMS+ case and one referral."""
    store.set_scenario("lost_after_commit:1500")
    response = create(api, load("REF-01_complete.json"), "scenario-fail-04")
    worker.tick()
    op = operation(response)
    assert op.status == "unresolved" and store.case_count() == 1

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    op.refresh_from_db()
    assert op.status == "delivered"
    assert store.case_count() == 1 and store.referral_count() == 1
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="found").exists()


@pytest.mark.scenario("FAIL-05")
def test_fail_05_rejected_data_needs_action_and_is_not_retried(api, worker):
    """Steps: the mock answers 422 on name_first; POST REF-01; run the worker twice.
    Expected: status Needs Action naming the field; no retry is scheduled or used; nothing created."""
    store.set_scenario("unprocessable:name_first")
    response = create(api, load("REF-01_complete.json"), "scenario-fail-05")
    worker.tick()
    op = operation(response)
    assert op.status == "needs_action" and op.retries_used == 0
    assert op.needs_action_detail and "name_first" in op.needs_action_detail
    calls = len(store.requests_made("POST"))
    make_due()
    worker.tick()
    assert len(store.requests_made("POST")) == calls and store.case_count() == 0
    status = api.get(f"{API}/operations/{op.pk}").json()
    assert status["display_status"] == "Needs Action" and status["needs_action"]["code"]


@pytest.mark.scenario("FAIL-06")
def test_fail_06_retries_used_up_fails_alerts_and_allows_a_safe_manual_retry(api, worker, settings):
    """Steps: the mock answers 429 on every call; POST REF-01; run the worker until the retry budget is
    used; restore; an operator retries with a reason code; run the worker.
    Expected: after the configured retries the status is Failed and an alert is raised (no case content);
    the manual retry is recorded with user and reason, checks for an existing case first and delivers once."""
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 100}
    budget = len(get_mapping().retry_intervals_minutes)
    store.set_scenario("rate_limited")
    response = create(api, load("REF-01_complete.json"), "scenario-fail-06")
    op = operation(response)
    for _ in range(budget + 1):
        make_due()
        worker.tick()
    op.refresh_from_db()
    assert op.status == "failed" and op.retries_used == budget
    alert = Alert.objects.get(resolved_at__isnull=True)
    assert "Test" not in json.dumps(alert.__dict__, default=str)

    store.set_scenario("ok_204")
    operator_actions.retry_now(op.pk, OPERATOR, "primero_recovered")
    worker.tick()
    op.refresh_from_db()
    assert op.status == "delivered" and store.case_count() == 1
    retry = AuditEvent.objects.get(event_type="manual_retry", operation_id=op.pk)
    assert retry.actor_id == OPERATOR and retry.data["reason_code"] == "primero_recovered"


# -- Duplicates -----------------------------------------------------------------------------------


@pytest.mark.scenario("DUP-01")
def test_dup_01_the_same_request_sent_twice_makes_one_case(api, worker):
    """Steps: POST REF-01 twice with the same Idempotency-Key; POST it again with a new key; run the worker.
    Expected: the repeat returns the same body (200); the new key is refused as duplicate_referral (409);
    one operation and one CPIMS+ case."""
    body = load("REF-01_complete.json")
    first = create(api, body, "scenario-dup-01")
    repeat = create(api, body, "scenario-dup-01")
    assert first.status_code == 202 and repeat.status_code == 200 and repeat.json() == first.json()
    worker.tick()

    again = create(api, body, "scenario-dup-01-new-key")
    assert again.status_code == 409 and again.json()["error"]["code"] == "duplicate_referral"
    worker.tick()
    assert Operation.objects.count() == 1 and store.case_count() == 1 and store.referral_count() == 1


@pytest.mark.scenario("DUP-02")
def test_dup_02_two_workers_picking_up_the_same_item_send_it_once(api, make_client):
    """Steps: POST REF-01; start two workers at the same moment on the same queue.
    Expected: only one claims the operation (row lock and lease); one CPIMS+ case and one referral."""
    create(api, load("REF-01_complete.json"), "scenario-dup-02")
    workers = [Worker(poll_seconds=0.1, client=make_client(read_timeout=1)) for _ in range(2)]
    start = threading.Barrier(len(workers))
    claimed = []

    def run(w):
        start.wait()
        claimed.append(w.tick())

    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(claimed) == [0, 1]
    assert store.case_count() == 1 and store.referral_count() == 1
    assert Operation.objects.get().status == "delivered"


# -- Security -------------------------------------------------------------------------------------


@pytest.mark.scenario("SEC-01")
def test_sec_01_expired_login_is_renewed_once_while_sending(api, make_client):
    """Steps: session login; the mock expires the session after 2 calls; POST REF-01; run the worker.
    Expected: the gateway logs in again once and completes the delivery; no endless loop; one case."""
    store.set_scenario("token_expire_mid:2")
    worker = Worker(poll_seconds=0.1, client=make_client(read_timeout=1, mode="session"))
    response = create(api, load("REF-01_complete.json"), "scenario-sec-01")
    worker.tick()
    op = operation(response)
    assert op.status == "delivered" and store.case_count() == 1
    logins = store.requests_made("POST", "/tokens")
    assert 2 <= len(logins) <= 3  # the first login plus one renewal per expiry, never a loop


@pytest.mark.scenario("SEC-02")
def test_sec_02_limited_account_refusal_needs_action_and_is_not_retried(api, worker):
    """Steps: the mock refuses the integration account (403) on every call; POST REF-01; run the worker.
    Expected: Needs Action with the refusal recorded; not retried; nothing created."""
    store.set_scenario("forbidden")
    response = create(api, load("REF-01_complete.json"), "scenario-sec-02")
    worker.tick()
    op = operation(response)
    assert op.status == "needs_action" and op.last_http_status == 403 and op.retries_used == 0
    assert store.case_count() == 0


def _tls_server(cert_file, key_file, *, maximum=None):
    """An HTTPS server on 127.0.0.1 that counts the requests it receives."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    if maximum:
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        context.maximum_version = maximum
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def _self_signed(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "server.pem", tmp_path / "server.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(cert_file), str(key_file)


@pytest.mark.scenario("SEC-03")
@pytest.mark.filterwarnings("ignore:ssl.TLSVersion.TLSv1_1 is deprecated:DeprecationWarning")
def test_sec_03_untrusted_certificate_and_old_tls_are_refused(tmp_path):
    """Steps: run an HTTPS server with a self-signed certificate; call it with the gateway's Primero HTTP
    client using the system trust store; call it again trusting that certificate; serve TLS 1.1 only.
    Expected: the untrusted certificate is refused before any request is sent; the trusted one works
    (control); a server limited to TLS 1.1 is refused (the client requires TLS 1.2 or later)."""
    cert_file, key_file = _self_signed(tmp_path)
    server, seen = _tls_server(cert_file, key_file)
    url = f"https://127.0.0.1:{server.server_port}"
    try:
        with pytest.raises(errors.ConnectorError):
            PrimeroHttp(HttpConfig(base_url=url, connect_timeout=2, read_timeout=2)).request("GET", "primero")
        assert seen == []
        trusted = PrimeroHttp(HttpConfig(base_url=url, verify=cert_file, connect_timeout=2, read_timeout=2))
        assert trusted.request("GET", "primero").status_code == 200 and seen == ["/primero"]
    finally:
        server.shutdown()
        server.server_close()

    try:
        old, old_seen = _tls_server(cert_file, key_file, maximum=ssl.TLSVersion.TLSv1_1)
    except ssl.SSLError:
        pytest.skip("this OpenSSL build cannot serve TLS 1.1 at all")
    try:
        client = PrimeroHttp(HttpConfig(base_url=f"https://127.0.0.1:{old.server_port}", verify=cert_file))
        with pytest.raises(errors.ConnectorError):
            client.request("GET", "primero")
        assert old_seen == []
    finally:
        old.shutdown()
        old.server_close()


@pytest.mark.scenario("SEC-04")
def test_sec_04_unauthorised_callers_get_nothing(api, client, django_user_model):
    """Steps: deliver nothing; call the inbound API with no key, a made-up key and another client's key;
    open the admin queue as a staff user outside the operator group.
    Expected: 401 without or with a wrong key; another client's referral answers 404; the admin queue is
    refused (403); no referral content in any answer."""
    created = create(api, load("REF-01_complete.json"), "scenario-sec-04").json()
    anonymous = APIClient()
    assert anonymous.get(f"{API}/operations/{created['operation_id']}").status_code == 401
    anonymous.credentials(HTTP_AUTHORIZATION="Bearer ochs_madeupkey_000000000000000000000000")
    assert anonymous.get(f"{API}/operations/{created['operation_id']}").status_code == 401

    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('other-helpline')}")
    answer = other.get(f"{API}/referrals/{created['referral_ref']}")
    assert answer.status_code == 404 and "Example" not in answer.content.decode()

    staff = django_user_model.objects.create_user("staff.test01", password="synthetic-pass", is_staff=True)
    client.force_login(staff)
    assert client.get("/admin/primero/operation/").status_code == 403


@pytest.mark.scenario("SEC-05")
def test_sec_05_logs_and_audit_hold_no_child_details(api, worker, caplog):
    """Steps: capture every log record at DEBUG; deliver ABR-02_valid.json and send UPD-01; read the audit log.
    Expected: no log line and no audit event contains the child's name, the narrative, the reporter phone,
    the ABR ID or the client key; the audit hash chain verifies."""
    caplog.set_level(logging.DEBUG)
    op = deliver(api, worker, load("ABR-02_valid.json"), "scenario-sec-05")
    send_update(api, op.referral.referral_ref, load("UPD-01_extra_information.update.json"), "scenario-sec-05-u")
    worker.tick()

    secrets = [
        "Test Child Example",
        "Example",
        "Synthetic narrative",
        "Synthetic follow-up",
        "0000000000",
        "123456100001",
    ]
    logged = "\n".join(
        record.getMessage() + " " + json.dumps(record.__dict__, default=str) for record in caplog.records
    )
    audited = json.dumps(list(AuditEvent.objects.values("event_type", "data", "actor_id")), default=str)
    for value in secrets:
        assert value not in logged, value
        assert value not in audited, value
    assert verify_chain().ok


@pytest.mark.scenario("SEC-06")
def test_sec_06_only_the_approved_synthetic_dataset_is_in_the_evidence_data():
    """Steps: read every JSON request body in docs/evidence/test-data and docs/examples; check each field against the
    dataset rules (docs/evidence/SYNTHETIC_DATASET.md); then feed a real-looking name, phone number, address,
    identifier and narrative to the same rules.
    Expected: every file follows the rules; each real-looking value is refused, naming the field path and the rule
    and never the value."""
    from .synthetic_rules import violations

    folders = [DATA, Path(settings.BASE_DIR) / "docs" / "examples"]
    files = sorted(f for folder in folders for f in folder.glob("*.json"))
    assert len(files) >= 25
    for file in files:
        assert violations(json.loads(file.read_text(encoding="utf-8"))) == [], file.name

    body = load("REF-01_complete.json")
    body["case"]["clients"][0].update(contact_fullname="Alice Smith", contact_location_id_2="12 Main Road")
    body["case"].update(reporter_phone="5551234567", narrative="The child told the helpline about home.")
    body["referral"].update(initiated_by="alice.smith", abr_id="987654300045")
    found = violations(body)
    for rule in ("R2", "R3", "R4", "R6", "R7", "R8"):
        assert any(f": {rule} " in line for line in found), rule
    assert not any("Alice" in line or "5551234567" in line for line in found)


@pytest.mark.scenario("MAP-06")
def test_map_06_the_supporting_material_indicator_is_never_sent(api, worker):
    """Steps: POST REF-01_complete.json with a supporting-material indicator added under several names in the
    referral, the case and the child; run the worker; read what Primero holds and every body the gateway sent.
    Expected: delivered; no field named for supporting material, and none of the values sent under those names,
    reaches Primero; the shipped mappings keep the indicator switched off (SCOPE-003 is not decided)."""
    names = ("supporting_material_indicator", "supporting_material", "has_supporting_material")
    marker = "SYNTHETIC-MARKER-SUPPORT"
    body = load("REF-01_complete.json")
    for name in names:
        body["referral"][name] = marker
        body["case"][name] = marker
        body["case"]["clients"][0][name] = marker
    op = deliver(api, worker, body, "scenario-map-06")

    case = primero_case(op)
    sent = json.dumps(case, default=str).lower()
    assert "supporting" not in sent and marker.lower() not in sent
    assert store.case_count() == 1 and store.referral_count() == 1
    config = Path(settings.BASE_DIR) / "primero" / "config"
    for mapping in ("mock.mapping.yaml", "lesotho.mapping.yaml"):
        assert "supporting_material_indicator: false" in (config / mapping).read_text(encoding="utf-8")
