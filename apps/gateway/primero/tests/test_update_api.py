import pytest
from rest_framework.test import APIClient

from primero.crypto.payload import cipher
from primero.models import AuditEvent, Operation, Referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

CREATE_URL = "/api/primero/v1/referrals"


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


@pytest.fixture
def ref(api):
    """A referral whose case is already referred in Primero."""
    ref = api.post(CREATE_URL, referral_body(), format="json", HTTP_IDEMPOTENCY_KEY="create-key-01").json()[
        "referral_ref"
    ]
    Referral.objects.filter(referral_ref=ref).update(linkage_state="referred")
    return ref


def update_body(type="supplementary_information", reason=None, **case):
    return {
        "update": {"type": type, "reason": reason, "initiated_by": "agent.test01"},
        "case": case or {"narrative": "Synthetic follow-up."},
    }


def send(api, ref, body, key="upd-key-0001"):
    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
    return api.post(f"{CREATE_URL}/{ref}/updates", body, format="json", **headers)


def test_update_is_accepted_and_queued(api, ref):
    response = send(api, ref, update_body())
    assert response.status_code == 202
    assert set(response.json()) == {
        "operation_id",
        "referral_ref",
        "status",
        "business_status",
        "progress",
        "status_url",
    }
    op = Operation.objects.get(type="send_update")
    assert op.step == "patch" and op.update_type == "supplementary_information"
    payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    rows = payload["patch"]["data"]["notes_section"]
    assert op.subform_ids == {"notes_section": [rows[0]["unique_id"]]}
    assert b"Synthetic" not in bytes(op.payload_ciphertext)
    events = set(AuditEvent.objects.values_list("event_type", flat=True))
    assert {"update_submitted", "operation_queued"} <= events


def test_replay_and_key_reuse(api, ref):
    first = send(api, ref, update_body())
    replay = send(api, ref, update_body())
    assert replay.status_code == 200 and replay.json() == first.json()
    assert Operation.objects.filter(type="send_update").count() == 1

    other = send(api, ref, update_body(narrative="Different synthetic text."))
    assert other.status_code == 422 and other.json()["error"]["code"] == "idempotency_key_reused"


def test_idempotency_key_is_required(api, ref):
    response = send(api, ref, update_body(), key=None)
    assert response.status_code == 400


def test_protected_and_unknown_targets_are_refused(api, ref):
    response = send(api, ref, update_body(status="closed", owned_by="someone", plan="x", surprise="y"))
    assert response.status_code == 422
    fields = {(f["path"], f["code"]) for f in response.json()["error"]["fields"]}
    assert fields == {
        ("case.status", "protected_field"),
        ("case.owned_by", "protected_field"),
        ("case.plan", "protected_field"),
        ("case.surprise", "not_updatable"),
    }
    assert not Operation.objects.filter(type="send_update").exists()


def test_update_before_the_case_exists_is_refused(api):
    ref = api.post(CREATE_URL, referral_body(), format="json", HTTP_IDEMPOTENCY_KEY="create-key-01").json()[
        "referral_ref"
    ]
    response = send(api, ref, update_body())
    assert response.status_code == 409 and response.json()["error"]["code"] == "referral_not_linked"


def test_unknown_referral_is_not_found(api):
    assert send(api, "LSR-UNKNOWN", update_body()).status_code == 404


def test_other_clients_referral_is_not_found(api, ref):
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('other')}")
    assert send(other, ref, update_body()).status_code == 404


def test_correction_needs_a_reason(api, ref):
    response = send(api, ref, update_body("correction", narrative="Fix."))
    assert response.status_code == 422
    assert {"path": "update.reason", "code": "required"} in response.json()["error"]["fields"]


def test_correction_with_reason_is_queued(api, ref):
    body = update_body("correction", reason="Synthetic correction reason", narrative="Fixed text.")
    assert send(api, ref, body).status_code == 202
    op = Operation.objects.get(type="send_update")
    rows = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)["patch"]["data"]["notes_section"]
    assert [r["note_subject"] for r in rows] == ["Helpline report", "Correction"]
    assert len(op.subform_ids["notes_section"]) == 2


def test_unsupported_unknown_and_empty_updates(api, ref):
    r = send(api, ref, update_body("re_referral", reason="x"))
    assert r.status_code == 422 and r.json()["error"]["fields"] == [{"path": "update.type", "code": "not_supported"}]
    r = send(api, ref, update_body("nonsense"), key="upd-key-0002")
    assert r.status_code == 422
    r = send(api, ref, update_body(narrative="  "), key="upd-key-0003")
    assert r.status_code == 422 and r.json()["error"]["fields"] == [{"path": "case", "code": "required"}]


def consent(status, basis="consent", supervisor=None):
    return {
        "status": status,
        "lawful_basis": basis,
        "obtained_from": "child",
        "supervisor_authorised_by": supervisor,
    }


@pytest.mark.parametrize("status", ["withdrawn", "declined"])
def test_update_refused_when_consent_withdrawn(api, ref, status):
    response = send(api, ref, {**update_body(), "consent": consent(status)})
    assert response.status_code == 422
    assert {"path": "consent.status", "code": "consent_withdrawn"} in response.json()["error"]["fields"]
    assert Operation.objects.filter(type="send_update").count() == 0


def test_withdrawn_consent_with_vital_interests_and_supervisor_is_allowed(api, ref):
    body = {**update_body(), "consent": consent("withdrawn", "vital_interests", "supervisor.test01")}
    assert send(api, ref, body).status_code == 202


def test_vital_interests_without_supervisor_is_refused(api, ref):
    response = send(api, ref, {**update_body(), "consent": consent("declined", "vital_interests")})
    assert response.status_code == 422


def test_given_consent_on_update_is_accepted(api, ref):
    assert send(api, ref, {**update_body(), "consent": consent("given")}).status_code == 202
