"""Consent withdrawn before a referral reached Primero (v2.9 7.3): nothing more is sent.

A create that has not reached Primero is cancelled; one whose case may already exist is held as
needs_action for an operator and is never referred. Delivered data is never recalled.
"""

import pytest
from rest_framework.test import APIClient

from primero.mock_primero import store
from primero.models import ClientCredential, Operation, Referral
from primero.services.submission import submit_create_referral
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

WITHDRAWN = {"status": "withdrawn", "lawful_basis": "consent", "recorded_by": "agent.test01"}


@pytest.fixture
def key():
    return create_client_key()


@pytest.fixture
def submit(key):
    def do(idem="idem-key-0001"):
        submit_create_referral(ClientCredential.objects.get(), idem, referral_body())
        return Operation.objects.get(idempotency_key=idem)

    return do


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def withdraw(referral):
    Referral.objects.filter(pk=referral.pk).update(consent_status="withdrawn", lawful_basis="consent")


def test_withdrawal_api_cancels_a_create_that_was_never_sent(key, submit):
    op = submit()
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    url = f"/api/primero/v1/referrals/{op.referral.referral_ref}/consent"
    body = api.post(url, WITHDRAWN, format="json", HTTP_IDEMPOTENCY_KEY="cons-key-0001").json()
    assert body["cancelled_operations"] == 1
    op.refresh_from_db()
    assert op.status == "cancelled" and op.payload_ciphertext is None


def test_worker_cancels_create_when_consent_withdrawn_before_sending(submit, worker):
    op = submit()
    withdraw(op.referral)
    worker.tick()
    op.refresh_from_db()
    assert op.status == "cancelled"
    assert store.case_count() == 0


def test_worker_holds_and_never_refers_when_case_may_exist(submit, worker):
    op = submit()
    case_id = str(op.referral.primero_case_uuid)
    Operation.objects.filter(pk=op.pk).update(step="refer")
    Referral.objects.filter(pk=op.referral_id).update(linkage_state="case_created")
    withdraw(op.referral)
    worker.tick()
    op.refresh_from_db()
    assert op.status == "needs_action" and op.needs_action_code == "consent_withdrawn"
    assert store.requests_made("POST", f"/cases/{case_id}/referrals") == []
