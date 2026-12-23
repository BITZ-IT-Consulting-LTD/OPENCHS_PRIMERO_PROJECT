"""Consent and lawful basis, withdrawal, partial and emergency referrals, resubmission, business status."""

import pytest
from rest_framework.test import APIClient

from primero.crypto.payload import cipher
from primero.mapping.config import get_mapping
from primero.mapping.engine import build_create, build_update
from primero.models import AuditEvent, ConsentRecord, Operation, Referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

URL = "/api/primero/v1/referrals"
VITAL = {
    "status": "not_obtainable",
    "lawful_basis": "vital_interests",
    "obtained_from": "other",
    "supervisor_authorised_by": "supervisor.test01",
}


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


def create(api, key="create-key-01", **kw):
    return api.post(URL, referral_body(**kw), format="json", HTTP_IDEMPOTENCY_KEY=key)


@pytest.fixture
def ref(api):
    ref = create(api).json()["referral_ref"]
    Referral.objects.filter(referral_ref=ref).update(linkage_state="referred")
    return ref


def update(api, ref, key="upd-key-0001", **extra):
    body = {
        "update": {"type": "supplementary_information", "initiated_by": "agent.test01"},
        "case": {"narrative": "Synthetic follow-up."},
        **extra,
    }
    return api.post(f"{URL}/{ref}/updates", body, format="json", HTTP_IDEMPOTENCY_KEY=key)


def consent(api, ref, key="cons-key-0001", **body):
    body = {"status": "withdrawn", "lawful_basis": "consent", "recorded_by": "agent.test01", **body}
    return api.post(f"{URL}/{ref}/consent", body, format="json", HTTP_IDEMPOTENCY_KEY=key)


def codes(response):
    return {(f["path"], f["code"]) for f in response.json()["error"].get("fields", [])}


def issue_set(result):
    return {(i.path, i.code) for i in result.issues}


def test_create_records_decision_and_audit(api):
    response = create(api, referral={"emergency": True, "supervisor_consulted": True})
    assert response.status_code == 202 and response.json()["business_status"] == "not_confirmed"
    row = Referral.objects.get()
    assert (row.consent_status, row.lawful_basis, row.emergency, row.supervisor_consulted) == (
        "given",
        "consent",
        True,
        True,
    )
    assert row.confirmed_at is not None and row.consent_obtained_from == "child"
    event = AuditEvent.objects.get(event_type="referral_submitted")
    assert event.actor_id == "agent.test01" and event.data["openchs_client"] == "openchs-test"
    assert event.data["consent_status"] == "given" and event.data["emergency"] is True


GIVEN = {"status": "given", "lawful_basis": "consent"}


@pytest.mark.parametrize("consent_body", [{**GIVEN, "obtained_from": None}, GIVEN], ids=["null", "omitted"])
def test_consent_obtained_from_is_optional(api, consent_body):
    response = create(api, referral={"consent": consent_body})
    assert response.status_code == 202
    assert Referral.objects.get().consent_obtained_from == ""


def test_consent_obtained_from_must_be_known_when_sent(api):
    response = create(api, referral={"consent": {**GIVEN, "obtained_from": "neighbour"}})
    assert response.status_code == 422
    assert ("referral.consent.obtained_from", "invalid_choice") in codes(response)
    assert not Referral.objects.exists()


def test_vital_interests_records_authoriser_and_override(api):
    assert create(api, referral={"consent": VITAL, "emergency": True}).status_code == 202
    row = Referral.objects.get()
    assert row.consent_authorised_by == "supervisor.test01" and row.lawful_basis == "vital_interests"
    op = Operation.objects.get()
    bundle = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
    assert bundle["referral"]["data"]["consent_overridden"] is True
    assert AuditEvent.objects.get(event_type="referral_submitted").data["authorised_by"] == "supervisor.test01"


@pytest.mark.parametrize(
    ("consent_body", "expected"),
    [
        (
            {"status": "given", "lawful_basis": "vital_interests", "supervisor_authorised_by": "s.test"},
            ("referral.consent.lawful_basis", "vital_interests_requires_no_consent"),
        ),
        ({"status": "declined", "lawful_basis": "consent"}, ("referral.consent.status", "consent_not_given")),
        (
            {"status": "not_obtainable", "lawful_basis": "vital_interests"},
            ("referral.consent.supervisor_authorised_by", "required"),
        ),
    ],
)
def test_inconsistent_consent_is_422(api, consent_body, expected):
    response = create(api, referral={"consent": {"obtained_from": "child", **consent_body}})
    assert response.status_code == 422 and expected in codes(response)
    assert not Referral.objects.exists()


def test_consent_overridden_false_when_consent_given():
    result = build_create(referral_body(), get_mapping(), "LSR-T")
    assert result.payload_bundle["referral"]["data"]["consent_overridden"] is False


def test_withdrawal_refuses_updates_and_audits(api, ref):
    response = consent(api, ref)
    assert response.status_code == 200
    assert response.json()["consent"]["status"] == "withdrawn" and response.json()["cancelled_operations"] == 0
    refused = update(api, ref)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "consent_withdrawn"
    assert ("consent.status", "consent_withdrawn") in codes(refused)
    assert not Operation.objects.filter(type="send_update").exists()
    assert Referral.objects.get().consent_status == "withdrawn"
    event = AuditEvent.objects.get(event_type="consent_recorded")
    assert event.data["consent_status"] == "withdrawn" and event.data["previous_consent_status"] == "given"
    assert event.actor_id == "agent.test01"
    # The stored state wins over a consent object on the update.
    given = {"status": "given", "lawful_basis": "consent", "obtained_from": "child"}
    again = update(api, ref, key="upd-key-0002", consent=given)
    assert again.status_code == 422 and again.json()["error"]["code"] == "consent_withdrawn"


def test_withdrawal_cancels_queued_updates_but_not_sent_ones(api, ref):
    r1 = update(api, ref, key="upd-key-0001")
    queued = r1.json()["operation_id"]
    sent = update(api, ref, key="upd-key-0002").json()["operation_id"]
    Operation.objects.filter(pk=sent).update(status="delivered")
    Operation.objects.filter(pk=queued).update(status="retry_wait")
    body = consent(api, ref).json()
    assert body["cancelled_operations"] == 1
    op = Operation.objects.get(pk=queued)
    assert op.status == "cancelled" and op.payload_ciphertext is None
    assert Operation.objects.get(pk=sent).status == "delivered"
    event = AuditEvent.objects.get(event_type="cancelled")
    assert event.data["reason_code"] == "consent_withdrawn" and str(event.operation_id) == queued


def test_consent_endpoint_is_idempotent(api, ref):
    first = consent(api, ref)
    replay = consent(api, ref)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert ConsentRecord.objects.count() == 1
    assert AuditEvent.objects.filter(event_type="consent_recorded").count() == 1
    other = consent(api, ref, status="declined")
    assert other.status_code == 422 and other.json()["error"]["code"] == "idempotency_key_reused"


def test_consent_endpoint_validation(api, ref):
    vital_given = consent(api, ref, status="given", lawful_basis="vital_interests", supervisor_authorised_by="s")
    assert vital_given.status_code == 422
    bad = consent(api, ref, status="withdrawn", lawful_basis="vital_interests")
    assert bad.status_code == 422 and ("consent.supervisor_authorised_by", "required") in codes(bad)
    assert consent(api, ref, status="not_obtainable").status_code == 422
    assert (
        api.post(
            f"{URL}/{ref}/consent", {"status": "given"}, format="json", HTTP_IDEMPOTENCY_KEY="cons-key-0009"
        ).status_code
        == 422
    )
    assert consent(api, "LSR-NOPE").status_code == 404


def test_vital_interests_with_supervisor_keeps_updates_open(api, ref):
    ok = consent(api, ref, status="withdrawn", lawful_basis="vital_interests", supervisor_authorised_by="sup.test01")
    assert ok.status_code == 200
    assert update(api, ref).status_code == 202
    regranted = consent(api, ref, key="cons-key-0002", status="given")
    assert regranted.status_code == 200 and Referral.objects.get().consent_status == "given"


def test_partial_referral_uses_relaxed_profile_and_records_missing(api):
    cfg = get_mapping()
    assert not build_create(referral_body(client={"contact_age": ""}), cfg, "LSR-T").ok
    partial = referral_body(referral={"partial": True, "emergency": True}, client={"contact_age": ""})
    result = build_create(partial, cfg, "LSR-T")
    assert result.ok and "age" in result.partial_missing
    response = api.post(URL, partial, format="json", HTTP_IDEMPOTENCY_KEY="create-partial-1")
    assert response.status_code == 202
    event = AuditEvent.objects.get(event_type="referral_submitted")
    assert event.data["partial"] is True and event.data["partial_missing_count"] == len(result.partial_missing)
    assert "Test Child" not in str(event.data)
    assert Referral.objects.get().partial is True


def test_resubmission_after_cancel_reuses_the_case_uuid(api):
    first = create(api, key="create-key-01")
    original = Referral.objects.get()
    Operation.objects.filter(pk=first.json()["operation_id"]).update(status="cancelled")
    again = create(api, key="create-key-02", case={"narrative": "Corrected synthetic narrative."})
    assert again.status_code == 202 and again.json()["referral_ref"] == first.json()["referral_ref"]
    assert Referral.objects.count() == 1 and Referral.objects.get().primero_case_uuid == original.primero_case_uuid
    assert Operation.objects.filter(type="create_referral").count() == 2
    assert AuditEvent.objects.filter(data__reason_code="resubmitted_after_cancel").exists()
    op = Operation.objects.get(pk=again.json()["operation_id"])
    notes = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)["referral"]["data"]["notes"]
    assert notes == get_mapping().referral["notes_template"].format(referral_ref=original.referral_ref)


def test_resubmission_while_open_is_a_duplicate(api):
    create(api, key="create-key-01")
    again = create(api, key="create-key-02")
    assert again.status_code == 409 and again.json()["error"]["code"] == "duplicate_referral"


def test_validation_error_creates_nothing_so_a_corrected_resend_works(api):
    bad = create(api, key="create-key-01", client={"contact_sex_id": ""})
    assert bad.status_code == 422 and not Referral.objects.exists()
    assert create(api, key="create-key-01").status_code == 202


def test_status_bodies_carry_business_status(api, ref):
    op_id = Operation.objects.get().id
    assert api.get(f"/api/primero/v1/operations/{op_id}").json()["business_status"] == "not_confirmed"
    detail = api.get(f"{URL}/{ref}").json()
    assert detail["business_status"] == "not_confirmed" and detail["consent"]["status"] == "given"


def test_identity_fields_are_complete_partial_only():
    cfg = get_mapping()
    case = {"clients": [{"contact_fullname": "Other Name"}]}
    plain = {"update": {"type": "supplementary_information", "initiated_by": "a.test"}, "case": case}
    assert ("case.clients[0].contact_fullname", "complete_partial_only") in issue_set(build_update(plain, cfg))
    fill = {"update": {"type": "complete_partial", "initiated_by": "a.test"}, "case": case}
    result = build_update(fill, cfg)
    assert result.ok and set(result.payload_bundle["complete_partial_only"]) >= {"name_first", "name_last"}


@pytest.mark.parametrize(
    "key", ["plan", "case_plan", "recordings", "attachments", "photos", "documents", "file_links", "token"]
)
def test_never_send_content_can_not_be_sent(api, key):
    cfg = get_mapping()
    update_body = {
        "update": {"type": "supplementary_information", "initiated_by": "a.test"},
        "case": {key: "SYNTH-MARKER"},
    }
    assert (f"case.{key}", "protected_field") in issue_set(build_update(update_body, cfg))
    create(api, key="create-key-99", case={key: "SYNTH-MARKER"}, referral={"openchs_referral_id": "R-NEVER"})
    op = Operation.objects.filter(referral__openchs_referral_id="R-NEVER").first()
    if op:  # unknown top-level keys are never mapped, so they can never reach the payload
        bundle = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
        assert key not in bundle["case"]["data"] and "SYNTH-MARKER" not in str(bundle)
