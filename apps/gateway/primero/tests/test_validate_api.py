import json

import pytest
from rest_framework.test import APIClient

from primero.mapping.config import MappingConfigError
from primero.models import AuditEvent, Operation, Referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

VALIDATE = "/api/primero/v1/referrals/validate"
BASE = "/api/primero/v1"


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


def test_valid_request_needs_no_idempotency_key_and_stores_nothing(api):
    response = api.post(VALIDATE, referral_body(), format="json")
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True and body["issues"] == []
    assert body["mapping_version"] == "mock-1.0.0"
    assert isinstance(body["sending_blocked"], bool)
    assert Referral.objects.count() == 0 and Operation.objects.count() == 0
    assert not AuditEvent.objects.filter(event_type__in=["referral_submitted", "operation_queued"]).exists()


def test_mapping_problems_are_listed_without_values(api):
    body = referral_body(client={"contact_fullname": "Mononym", "contact_sex_id": "999999"})
    response = api.post(VALIDATE, body, format="json")
    assert response.status_code == 200
    data = response.json()
    assert data["valid"] is False
    assert {"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"} in data["issues"]
    assert "999999" not in json.dumps(data) and "Mononym" not in json.dumps(data)


def test_serializer_errors_come_in_the_200_body(api):
    body = referral_body(referral={"abr_id": "999999999999"})
    body["case"].pop("narrative")
    response = api.post(VALIDATE, body, format="json")
    assert response.status_code == 200
    assert {i["path"] for i in response.json()["issues"]} == {"referral.abr_id", "case.narrative"}


def test_inactive_service_is_an_issue(api):
    response = api.post(VALIDATE, referral_body(referral={"service_code": "unknown"}), format="json")
    assert {"path": "referral.service_code", "code": "inactive"} in response.json()["issues"]


def test_consent_rules_apply(api):
    body = referral_body(
        referral={"consent": {"status": "withdrawn", "lawful_basis": "consent", "obtained_from": "child"}}
    )
    issues = api.post(VALIDATE, body, format="json").json()["issues"]
    assert {"path": "referral.consent.status", "code": "consent_not_given"} in issues


def test_sending_blocked_is_reported(api, monkeypatch):
    monkeypatch.setattr("primero.api.views.sending_blocked", lambda: True)
    assert api.post(VALIDATE, referral_body(), format="json").json()["sending_blocked"] is True


def test_requires_authentication():
    response = APIClient().post(VALIDATE, referral_body(), format="json")
    assert response.status_code == 401


def test_invalid_mapping_is_503(api, monkeypatch):
    def broken():
        raise MappingConfigError(["broken"])

    monkeypatch.setattr("primero.services.submission.get_mapping", broken)
    response = api.post(VALIDATE, referral_body(), format="json")
    assert response.status_code == 503 and response.json()["error"]["code"] == "not_ready"


def assert_envelope(response, status, code):
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code and error["message"] and error["request_id"]


def test_errors_outside_serializers_use_the_envelope(api):
    assert_envelope(APIClient().get(f"{BASE}/services"), 401, "unauthenticated")
    assert_envelope(api.get(f"{BASE}/referrals/LSR-NOPE"), 404, "not_found")
    assert_envelope(api.post(VALIDATE, "{bad", content_type="application/json"), 400, "malformed_request")
    assert_envelope(api.post(VALIDATE, "x=1", content_type="text/plain"), 415, "unsupported_media_type")
    assert_envelope(api.delete(f"{BASE}/services"), 405, "method_not_allowed")
    assert_envelope(api.get(f"{BASE}/services", HTTP_ACCEPT="text/html"), 406, "not_acceptable")
    assert_envelope(api.post(f"{BASE}/referrals", referral_body(), format="json"), 400, "malformed_request")


def test_oversized_body_uses_the_envelope(api):
    big = json.dumps({"case": {"narrative": "x" * (300 * 1024)}})
    assert_envelope(api.post(VALIDATE, big, content_type="application/json"), 413, "payload_too_large")
