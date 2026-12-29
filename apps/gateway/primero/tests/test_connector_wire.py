"""Raw HTTP methods, paths and bodies checked against the pre-connector implementation."""

import hashlib
import json
import uuid
from itertools import count
from urllib.parse import urlsplit

import pytest
from django.db.models.functions import Now

from primero.mock_primero import store
from primero.models import ClientCredential, Operation
from primero.services.submission import submit_create_referral, submit_update
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

CHECKPOINT = {
    "standard": "e53843027aac8c91d4367126d62a1ee8b687fbb76da217a33ce16b779dd40037",
    "emergency": "e53843027aac8c91d4367126d62a1ee8b687fbb76da217a33ce16b779dd40037",
    "referral_lost": "c90c4281e96771400b8c1e04c8b9df51b9760d0c53852c89a34b1a64c7b89de5",
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scenario", CHECKPOINT)
def test_primero_preserves_the_checkpoint_wire_contract(scenario, make_client, monkeypatch):
    serial = count(1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(serial), version=4))
    monkeypatch.setattr("primero.services.submission.new_referral_ref", lambda: "LSR-00000000000000000000000001")
    create_client_key("wire-contract")
    credential = ClientCredential.objects.get(name="wire-contract")
    client = make_client()
    send = client._http.session.send
    wire = []

    def collect(prepared, **kwargs):
        url = urlsplit(prepared.url)
        body = prepared.body or b""
        if isinstance(body, str):
            body = body.encode("utf-8")
        wire.append((prepared.method, url.path, url.query, body.hex()))
        return send(prepared, **kwargs)

    monkeypatch.setattr(client._http.session, "send", collect)
    worker = Worker(client=client)
    if scenario == "referral_lost":
        store.set_scenario("refer_504_after_commit")
    request = referral_body(referral={"emergency": scenario == "emergency"})
    submit_create_referral(credential, "synthetic-create", request)
    worker.tick()
    if scenario == "referral_lost":
        assert Operation.objects.get().status == "unresolved"
        store.set_scenario("ok_204")
        Operation.objects.update(next_attempt_at=Now())
        worker.tick()
    create = Operation.objects.get()
    assert create.status == "delivered"
    for index, kind in enumerate(("supplementary_information", "correction")):
        body = {
            "update": {"type": kind, "reason": "Synthetic correction", "initiated_by": "synthetic"},
            "case": {"narrative": f"Synthetic follow-up {index}"},
        }
        submit_update(credential, create.referral.referral_ref, f"synthetic-update-{index}", body)
        worker.tick()
    assert Operation.objects.filter(status="delivered").count() == 3
    digest = hashlib.sha256(json.dumps(wire, separators=(",", ":")).encode()).hexdigest()
    assert digest == CHECKPOINT[scenario]
