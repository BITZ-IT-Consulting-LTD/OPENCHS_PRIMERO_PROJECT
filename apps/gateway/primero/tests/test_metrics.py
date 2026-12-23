"""Prometheus endpoint (System Design Document, 14.2)."""

import itertools
import uuid

import pytest
from django.core.cache import cache
from django.utils import timezone

from primero.enums import OperationStatus, OperationType, Step
from primero.models import ClientCredential, GatewayState, Operation, Referral, WorkerHeartbeat
from primero.observability import metrics
from primero.security import record_client_auth_failure

pytestmark = pytest.mark.django_db

URL = "/metrics"
TOKEN = "synthetic-metrics-token"
_n = itertools.count(1)


@pytest.fixture
def enabled(settings):
    settings.PRIMERO = {**settings.PRIMERO, "METRICS_TOKEN": TOKEN}


@pytest.fixture
def make_operation():
    credential = ClientCredential.objects.create(name="openchs-test", key_prefix="abcd1234", key_hash="0" * 64)

    def build(status, needs_action_code=None):
        n = next(_n)
        referral = Referral.objects.create(
            referral_ref=f"LSR-METRICS{n}",
            client=credential,
            openchs_case_id="C-1",
            openchs_referral_id=f"R-{n}",
            service_code="health_medical_service",
            primero_case_uuid=uuid.uuid4(),
            created_by="agent-1",
        )
        return Operation.objects.create(
            referral=referral,
            client=credential,
            type=OperationType.CREATE_REFERRAL,
            idempotency_key=f"key-{n}",
            request_fingerprint="f" * 64,
            status=status,
            step=Step.CREATE_CASE,
            needs_action_code=needs_action_code,
            mapping_version="test",
            mapping_hash="h" * 64,
            initiated_by="agent-1",
        )

    return build


def scrape(client):
    return client.get(URL, HTTP_AUTHORIZATION=f"Bearer {TOKEN}")


def test_off_by_default(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "METRICS_TOKEN": ""}
    assert client.get(URL).status_code == 404
    assert client.get(URL, HTTP_AUTHORIZATION="Bearer ").status_code == 404


def test_requires_the_bearer_token(client, enabled):
    assert client.get(URL).status_code == 401
    assert client.get(URL, HTTP_AUTHORIZATION="Bearer wrong").status_code == 401
    assert scrape(client).status_code == 200


def test_only_get_is_allowed(client, enabled):
    assert client.post(URL, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code == 405


def test_text_format_and_content_type(client, enabled):
    response = scrape(client)
    assert response.headers["Content-Type"].startswith("text/plain; version=0.0.4")
    body = response.content.decode()
    assert body.endswith("\n")
    for name in (
        "primero_queue_depth",
        "primero_oldest_due_seconds",
        "primero_operations_total",
        "primero_circuit_state",
        "primero_worker_last_heartbeat_seconds",
        "primero_auth_failures_total",
    ):
        assert f"# TYPE {name} " in body
    assert 'primero_queue_depth{status="queued"} 0' in body


def test_queue_depth_needs_action_and_delivered(client, enabled, make_operation):
    make_operation(OperationStatus.QUEUED)
    make_operation(OperationStatus.NEEDS_ACTION, needs_action_code="unmapped_value")
    make_operation(OperationStatus.DELIVERED)
    body = scrape(client).content.decode()
    assert 'primero_queue_depth{status="queued"} 1' in body
    assert 'primero_needs_action{code="unmapped_value"} 1' in body
    assert 'primero_operations_total{type="create_referral",status="delivered"} 1' in body
    age = next(line for line in body.splitlines() if line.startswith("primero_oldest_due_seconds "))
    assert float(age.split()[1]) >= 0


def test_circuit_and_heartbeat(client, enabled):
    GatewayState.objects.create(key="circuit", value={"state": "open"})
    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w1", hostname="h", started_at=now, last_seen_at=now)
    body = scrape(client).content.decode()
    assert "primero_circuit_state 2" in body
    assert "primero_workers_alive 1" in body
    line = next(x for x in body.splitlines() if x.startswith("primero_worker_last_heartbeat_seconds "))
    assert 0 <= float(line.split()[1]) < 30


def test_no_heartbeat_is_minus_one(client, enabled):
    assert "primero_worker_last_heartbeat_seconds -1" in scrape(client).content.decode()


def test_auth_failures_are_counted(client, enabled):
    cache.clear()
    record_client_auth_failure("ochs_abc", "bad_key")
    record_client_auth_failure(None, "malformed")
    body = scrape(client).content.decode()
    assert 'primero_auth_failures_total{kind="client"} 2' in body
    assert 'primero_auth_failures_total{kind="admin"} 0' in body


def test_no_referral_reference_or_case_identifier_is_exposed(client, enabled, make_operation):
    op = make_operation(OperationStatus.NEEDS_ACTION, needs_action_code="unmapped_value")
    body = scrape(client).content.decode()
    assert op.referral.referral_ref not in body
    assert str(op.pk) not in body and str(op.referral.primero_case_uuid) not in body


def test_label_values_are_escaped():
    assert metrics._escape('a"b\\c\nd') == 'a\\"b\\\\c\\nd'
