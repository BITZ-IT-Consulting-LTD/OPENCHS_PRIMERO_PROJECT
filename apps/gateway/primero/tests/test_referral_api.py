import json

import pytest
from rest_framework.test import APIClient

from primero.crypto.payload import cipher
from primero.models import AuditEvent, Operation, Referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

URL = "/api/primero/v1/referrals"


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


def post(api, body, key="idem-key-0001"):
    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
    return api.post(URL, body, format="json", **headers)


def test_create_referral_is_accepted_and_queued(api):
    response = post(api, referral_body())
    assert response.status_code == 202
    body = response.json()
    assert set(body) == {"operation_id", "referral_ref", "status", "business_status", "progress", "status_url"}
    assert body["status"] == "queued" and body["referral_ref"].startswith("LSR-")

    op = Operation.objects.get()
    assert op.step == "create_case" and op.mapping_version == "mock-1.0.0"
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    assert payload["case"]["data"]["name_first"] == "Test"
    referral = Referral.objects.get()
    assert referral.linkage_state == "pending" and referral.openchs_case_id == "900001"
    assert set(AuditEvent.objects.values_list("event_type", flat=True)) >= {"referral_submitted", "operation_queued"}


def test_payload_is_encrypted_at_rest(api):
    post(api, referral_body())
    stored = bytes(Operation.objects.get().payload_ciphertext)
    assert b"Synthetic narrative" not in stored and b"Test" not in stored


def test_replay_returns_same_body_without_new_work(api):
    first = post(api, referral_body())
    replay = post(api, referral_body())
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert Operation.objects.count() == 1


def test_same_key_different_body_is_refused(api):
    post(api, referral_body())
    response = post(api, referral_body(case={"narrative": "Different synthetic text."}))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "idempotency_key_reused"


def test_same_referral_with_new_key_is_a_duplicate(api):
    post(api, referral_body())
    response = post(api, referral_body(), key="idem-key-0002")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "duplicate_referral"


@pytest.mark.parametrize("key, code", [(None, "required"), ("short", "invalid"), ("bad key with spaces", "invalid")])
def test_idempotency_key_is_required_and_checked(api, key, code):
    response = post(api, referral_body(), key=key)
    assert response.status_code == 400
    assert response.json()["error"]["fields"] == [{"path": "Idempotency-Key", "code": code}]


def test_every_problem_is_reported_without_values(api):
    body = referral_body(client={"contact_fullname": "Mononym", "contact_sex_id": "999999"})
    response = post(api, body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_failed"
    assert {"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"} in error["fields"]
    assert {"path": "case.clients[0].contact_fullname", "code": "required"} in error["fields"]
    assert "999999" not in json.dumps(response.json()) and "Mononym" not in json.dumps(response.json())
    assert Operation.objects.count() == 0
    assert AuditEvent.objects.filter(event_type="validation_rejected").count() == 1


def test_envelope_types_are_validated(api):
    body = referral_body(referral={"abr_id": "999999999999", "reporter_anonymous": None})
    body["case"].pop("narrative")
    response = post(api, body)
    assert response.status_code == 422
    paths = {f["path"] for f in response.json()["error"]["fields"]}
    assert paths == {"referral.abr_id", "referral.reporter_anonymous", "case.narrative"}


@pytest.mark.parametrize("service", ["legal_assistance_service", "unknown"])
def test_inactive_or_unknown_service_is_refused(api, service):
    response = post(api, referral_body(referral={"service_code": service}))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "service_inactive"


def test_operation_and_referral_status(api):
    accepted = post(api, referral_body()).json()
    op = api.get(accepted["status_url"]).json()
    assert op["display_status"] == "Queued" and op["type"] == "create_referral" and op["needs_action"] is None
    referral = api.get(f"{URL}/{accepted['referral_ref']}").json()
    assert referral["linkage_state"] == "pending"
    assert referral["latest_operations"]["create_referral"]["operation_id"] == accepted["operation_id"]


def test_other_clients_cannot_see_operations(api):
    accepted = post(api, referral_body()).json()
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('openchs-other')}")
    assert other.get(accepted["status_url"]).status_code == 404
    assert other.get(f"{URL}/{accepted['referral_ref']}").status_code == 404


def test_services_list(api):
    body = api.get("/api/primero/v1/services").json()
    assert body["mapping_version"] == "mock-1.0.0"
    legal = {"code": "legal_assistance_service", "name": "Legal assistance", "label": "Legal assistance"}
    assert {**legal, "active": False} in body["services"]
    assert body["version"] == body["mapping_version"]


def test_invalid_mapping_makes_api_not_ready(api, settings, tmp_path):
    from primero.mapping import config

    broken = tmp_path / "broken.yaml"
    broken.write_text("version: 1\n")
    settings.PRIMERO = {**settings.PRIMERO, "MAPPING_FILE": str(broken)}
    config.clear_cache()
    try:
        response = post(api, referral_body())
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
    finally:
        config.clear_cache()
