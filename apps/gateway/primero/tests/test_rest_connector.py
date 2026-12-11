import json
import uuid
from urllib.parse import urlsplit

import pytest
import requests
from django.core.exceptions import ValidationError
from django.db.models.functions import Now
from django.urls import reverse

from primero.connectors import connector_for
from primero.connectors.primero.connector import PrimeroConnector
from primero.crypto.binding import bind
from primero.crypto.payload import cipher
from primero.enums import OperationType
from primero.models import AuditEvent, ClientCredential, ConfigChange, Destination, Operation, Referral, Route
from primero.services.connection_config import approve, prepare
from primero.worker import circuit
from primero.worker.loop import Worker

from .factories import create_client_key


class MockRest(requests.Session):
    def __init__(self):
        super().__init__()
        self.records = {}
        self.writes = []
        self.timeout_once = True

    def request(self, method, url, **kwargs):
        assert kwargs["verify"] is True and not kwargs["allow_redirects"]
        assert urlsplit(url).hostname == "destination.test"
        response = requests.Response()
        path = urlsplit(url).path
        if method == "POST":
            data = json.loads(kwargs["data"])
            self.writes.append(kwargs["headers"]["Idempotency-Key"])
            self.records[data["id"]] = data
            if self.timeout_once:
                self.timeout_once = False
                raise requests.ReadTimeout()
            response.status_code = 201
        elif method == "GET":
            data = self.records.get(path.rsplit("/", 1)[-1])
            response.status_code = 200 if data else 404
        else:
            raise AssertionError(method)
        response._content = json.dumps(data).encode()
        response._content_consumed = True
        return response


def proposal(settings, *, enabled=True):
    return {
        "code": "rest-test",
        "name": "Synthetic REST",
        "connector_type": "rest",
        "environment": settings.PRIMERO["ENVIRONMENT"],
        "enabled": enabled,
        "connection": {
            "base_url": "https://destination.test",
            "create_path": "/records",
            "reconcile_path": "/records/{remote_id}",
        },
    }


@pytest.fixture
def policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


@pytest.mark.django_db
def test_admin_proposes_and_second_person_approves(settings, policy, admin_client, admin_user, django_user_model):
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production"}
    response = admin_client.post(
        reverse("admin:primero_configchange_add"),
        {
            "kind": "destination",
            "proposed": json.dumps(proposal(settings)),
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    change = ConfigChange.objects.get()
    assert not Destination.objects.filter(pk="rest-test").exists()
    with pytest.raises(ValidationError, match="second person"):
        approve(change.pk, admin_user)
    reviewer = django_user_model.objects.create_superuser("second-reviewer")
    approve(change.pk, reviewer)
    assert Destination.objects.get(pk="rest-test").enabled
    assert AuditEvent.objects.filter(event_type="connection_config").count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "http://destination.test",
        "https://other.test",
        "https://u:p@destination.test",
        "https://destination.test?credential=example",
    ],
)
def test_unsafe_destination_proposal_refused(settings, policy, admin_user, url):
    data = proposal(settings)
    data["connection"]["base_url"] = url
    with pytest.raises(ValidationError):
        prepare(ConfigChange(kind="destination", proposed=data, created_by=admin_user))


@pytest.mark.django_db
def test_missing_env_secret_refused_even_with_valid_host(settings, policy, admin_user, monkeypatch):
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", "REST_TEST_TOKEN_MISSING")})
    monkeypatch.delenv("REST_TEST_TOKEN_MISSING", raising=False)
    data = proposal(settings)
    data["connection"].update(auth_mode="bearer", secret_env="REST_TEST_TOKEN_MISSING")
    with pytest.raises(ValidationError, match="environment variables"):
        prepare(ConfigChange(kind="destination", proposed=data, created_by=admin_user))


@pytest.mark.django_db(transaction=True)
def test_rest_reconciles_timeout_and_keeps_other_destination_available(settings, policy, admin_user, monkeypatch):
    from primero.connectors.rest import RestConfig

    transport = MockRest()
    data = proposal(settings)
    change = ConfigChange(kind="destination", proposed=data, created_by=admin_user)
    prepare(change)
    change.save()
    approve(change.pk, admin_user)
    dest = Destination.objects.get(pk="rest-test")
    create_client_key()
    source = ClientCredential.objects.get()
    route_change = ConfigChange(
        kind="route",
        created_by=admin_user,
        proposed={
            "source": source.name,
            "destination": dest.pk,
            "code": "synthetic",
            "enabled": True,
            "operation_types": [OperationType.CREATE_REFERRAL],
            "data_sharing_reference": "Synthetic",
        },
    )
    prepare(route_change)
    route_change.save()
    approve(route_change.pk, admin_user)
    route = Route.objects.get(source=source, code="synthetic")
    connector = connector_for("rest", config=RestConfig(**dest.connection), route_key=route.code, session=transport)
    remote_id = connector.remote_id(source.name, "synthetic-record")
    assert remote_id == connector.remote_id(source.name, "synthetic-record")
    referral = Referral.objects.create(
        referral_ref="LSR-SYNTHETIC",
        client=source,
        destination=dest,
        route=route,
        openchs_case_id="C-synthetic",
        openchs_referral_id="R-synthetic",
        service_code=route.code,
        primero_case_uuid=remote_id,
        created_by="synthetic",
        consent_status="given",
    )
    op_id = uuid.uuid4()
    encrypted, key = cipher().encrypt(bind({"body": {"subject": "Synthetic record"}}, op_id, remote_id))
    op = Operation.objects.create(
        id=op_id,
        client=source,
        referral=referral,
        type=OperationType.CREATE_REFERRAL,
        step=connector.steps(OperationType.CREATE_REFERRAL)[0],
        destination=dest,
        route=route,
        idempotency_key="synthetic-idempotency",
        request_fingerprint="synthetic",
        payload_ciphertext=encrypted,
        payload_key_id=key,
        initiated_by="synthetic",
        mapping_version="synthetic",
        mapping_hash="synthetic",
    )
    monkeypatch.setattr("primero.worker.loop.connector_for", lambda *_, **__: connector)
    worker = Worker(connector=PrimeroConnector())
    assert worker.tick() == 1
    op.refresh_from_db()
    assert op.status == "unresolved"
    assert circuit.current_state() == circuit.CLOSED
    Operation.objects.filter(pk=op.pk).update(next_attempt_at=Now())
    assert worker.tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered"
    assert transport.writes == [str(op_id)]
    assert transport.records[str(remote_id)] == {"id": str(remote_id), "subject": "Synthetic record"}

    from primero.services.operator_actions import resolve_uncertain

    # The operator has confirmed the existing remote write. Finalising it sends nothing.
    Operation.objects.filter(pk=op.pk).update(status="unresolved", step="send", payload_ciphertext=encrypted)
    resolve_uncertain(op.pk, "synthetic-operator", "other_documented", exists=True, evidence_ref="synthetic-ref")
    assert worker.tick() == 1
    op.refresh_from_db()
    assert op.status == "delivered" and transport.writes == [str(op_id)]


@pytest.mark.django_db
def test_circuit_open_is_scoped_to_its_destination():
    dest = Destination.objects.create(code="separate", name="Separate", connector_type="rest")
    circuit.open_for_auth("synthetic", dest.pk)
    assert circuit.current_state(dest.pk) == circuit.OPEN
    assert circuit.current_state() == circuit.CLOSED
    assert circuit.claim_limit(lambda: None, 5, "legacy-worker") == 5
    assert circuit.claim_limit(lambda: None, 5, "other-worker", destination_id=dest.pk) == 0
