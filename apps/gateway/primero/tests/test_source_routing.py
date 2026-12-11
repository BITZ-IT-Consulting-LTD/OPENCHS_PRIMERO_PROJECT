"""Source-scoped intake through a mock destination and the mapping workbench."""

import io
import json
from pathlib import Path

import pytest
import yaml
from django.core.management import call_command
from django.urls import reverse

from primero.callbacks.sender import _ensure_body
from primero.connectors import connector_for
from primero.enums import OperationType
from primero.mapping import activation
from primero.models import CallbackOutbox, ClientCredential, Destination, MappingDraft, Operation, Route, StatusEvent
from primero.worker.loop import Worker

from .factories import referral_body
from .feed_helpers import FeedClient
from .test_rest_connector import MockRest, proposal

BASE = "/api/primero/v1"
KEY = "same-synthetic-key"


def add_source(name):
    stdout = io.StringIO()
    call_command("primero_client_key", "create", name, "--source-routing", stdout=stdout)
    api = FeedClient()
    api.credentials(HTTP_AUTHORIZATION="Bearer " + stdout.getvalue().splitlines()[-1])
    return ClientCredential.objects.get(name=name), api


def add_route(source, code, destination):
    return Route.objects.create(
        source=source,
        code=code,
        destination=destination,
        enabled=True,
        approved_by="synthetic",
        data_sharing_reference="Synthetic",
        operation_types=[OperationType.CREATE_REFERRAL],
    )


def mapping_file(settings, tmp_path, version, label="Helpline report"):
    raw = Path(settings.PRIMERO["MAPPING_FILE"]).read_text(encoding="utf-8")
    path = tmp_path / f"{version}.yaml"
    path.write_text(raw.replace("mock-1.0.0", version).replace("Helpline report", label), encoding="utf-8")
    return path


def submit(api, route, **referral):
    return api.post(
        f"{BASE}/referrals", referral_body({"service_code": route, **referral}), format="json", HTTP_IDEMPOTENCY_KEY=KEY
    )


@pytest.mark.django_db(transaction=True)
def test_two_sources_route_and_deliver_using_the_accepted_snapshots(settings, monkeypatch, tmp_path):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    a, api_a = add_source("source-a")
    b, api_b = add_source("source-b")
    ClientCredential.objects.filter(pk=a.pk).update(callback_enabled=True, callback_url="https://never-called.test")
    config = proposal(settings)
    config["connection"]["update_path"] = "/records/{remote_id}"
    destination = Destination.objects.create(**config)
    secondary = Destination.objects.create(**{**config, "code": "rest-secondary", "name": "Synthetic secondary"})
    alpha = add_route(a, "alpha", secondary)
    shared_a = add_route(a, "shared", destination)
    shared_b = add_route(b, "shared", destination)
    Route.objects.filter(pk__in=[alpha.pk, shared_a.pk]).update(
        operation_types=[OperationType.CREATE_REFERRAL, OperationType.SEND_UPDATE]
    )
    disabled = add_route(a, "disabled", destination)
    Route.objects.filter(pk=disabled.pk).update(enabled=False)
    old = mapping_file(settings, tmp_path, "mock-route-old", "Old route notes")
    new = mapping_file(settings, tmp_path, "mock-route-new", "New route notes")
    for route, path in ((alpha, old), (shared_a, new), (shared_b, new)):
        activation.activate(path, by="synthetic", route_id=route.pk)

    assert [s["code"] for s in api_a.get(f"{BASE}/services").json()["services"]] == ["alpha", "shared"]
    assert [s["code"] for s in api_b.get(f"{BASE}/services").json()["services"]] == ["shared"]
    assert submit(api_b, "alpha").status_code == 422
    assert submit(api_a, "disabled").status_code == 422
    check = api_a.post(f"{BASE}/referrals/validate", referral_body({"service_code": "alpha"}), format="json")
    assert check.json()["valid"] and check.json()["mapping_version"] == "mock-route-old"
    assert Operation.objects.count() == 0

    results = [submit(api_a, "alpha"), submit(api_a, "shared"), submit(api_b, "shared")]
    assert [r.status_code for r in results] == [202, 202, 202], [r.json() for r in results]
    by_ref = [Operation.objects.select_related("referral").get(pk=r.json()["operation_id"]) for r in results]
    assert [op.routing_scope for op in by_ref] == [alpha.pk, shared_a.pk, shared_b.pk]
    assert len({op.referral.primero_case_uuid for op in by_ref}) == 3
    assert api_b.get(f"{BASE}/referrals/{by_ref[0].referral.referral_ref}").status_code == 404
    assert submit(api_a, "alpha").json()["operation_id"] == str(by_ref[0].pk)
    conflict = submit(api_a, "alpha", openchs_referral_id="different")
    assert conflict.status_code == 422 and "idempotency_key_reused" in conflict.content.decode()

    activation.activate(new, by="synthetic", route_id=alpha.pk)
    assert activation.active_pointer() is None
    monkeypatch.setitem(settings.PRIMERO, "MAPPING_FILE", str(tmp_path / "missing-default.yaml"))
    transports = {target.pk: MockRest() for target in (destination, secondary)}
    for transport in transports.values():
        transport.timeout_once = False

    def mock_connector(kind="primero", **options):
        if kind == "rest":
            return connector_for(kind, session=transports[options["route_key"]], **options)
        return connector_for(kind, **options)

    monkeypatch.setattr("primero.worker.loop.connector_for", mock_connector)
    assert Worker().tick() == 3
    assert list(Operation.objects.exclude(status="delivered")) == []
    assert by_ref[0].mapping_version == "mock-route-old"
    assert by_ref[1].mapping_version == "mock-route-new"
    for op, text in zip(by_ref, ("Old route notes", "New route notes", "New route notes"), strict=False):
        record = transports[op.destination_id].records[str(op.referral.primero_case_uuid)]
        assert text in json.dumps(record["notes_section"])
    assert [len(transports[target.pk].writes) for target in (destination, secondary)] == [2, 1]

    assert api_b.get(f"{BASE}/operations/{by_ref[0].pk}").status_code == 404
    page_a = api_a.get(f"{BASE}/operations").json()["data"]
    assert {event["operation_id"] for event in page_a} == {str(op.pk) for op in by_ref[:2]}
    expected_destinations = {str(op.pk): op.destination_id for op in by_ref[:2]}
    assert all(event["destination"] == expected_destinations[event["operation_id"]] for event in page_a)
    assert {(event.operation_id, event.destination_id) for event in StatusEvent.objects.all()} == {
        (op.pk, op.destination_id) for op in by_ref
    }
    outbox = CallbackOutbox.objects.order_by("pk").first()
    assert outbox.destination_id == secondary.pk
    assert json.loads(_ensure_body(outbox))["data"]["destination"] == secondary.pk

    update = {
        "update": {"type": "supplementary_information", "initiated_by": "synthetic"},
        "case": {"narrative": "Synthetic follow-up."},
    }
    for op, route in zip(by_ref[:2], (alpha, shared_a), strict=True):
        response = api_a.post(
            f"{BASE}/referrals/{op.referral.referral_ref}/updates",
            {**update, "update": {**update["update"], "route_code": route.code}},
            format="json",
            HTTP_IDEMPOTENCY_KEY="same-update-key",
        )
        assert response.status_code == 202, response.json()
        queued = Operation.objects.get(pk=response.json()["operation_id"])
        assert queued.routing_scope == route.pk and queued.mapping_version == "mock-route-new"
    alpha_ref = by_ref[0].referral.referral_ref
    shared_ref = by_ref[1].referral.referral_ref
    mismatch = api_a.post(
        f"{BASE}/referrals/{alpha_ref}/updates",
        {**update, "update": {**update["update"], "route_code": shared_a.code}},
        format="json",
        HTTP_IDEMPOTENCY_KEY="new-update-key",
    )
    assert mismatch.status_code == 422
    for ref in (alpha_ref, shared_ref):
        withdrawal = api_a.post(
            f"{BASE}/referrals/{ref}/consent",
            {"status": "withdrawn", "lawful_basis": "consent", "recorded_by": "synthetic"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="same-consent-key",
        )
        assert withdrawal.status_code == 200, withdrawal.json()
    assert Operation.objects.filter(type=OperationType.SEND_UPDATE, status="cancelled").count() == 2


@pytest.mark.django_db
def test_route_workbench_approves_and_rolls_back_only_its_route(settings, tmp_path, admin_client):
    base = activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic")
    source, _ = add_source("source-a")
    destination = Destination.objects.create(**proposal(settings))
    route = add_route(source, "alpha", destination)
    other = add_route(source, "other", destination)
    old = activation.activate(mapping_file(settings, tmp_path, "route-old"), by="synthetic", route_id=route.pk)
    response = admin_client.post(reverse("gateway-workbench"), {"route": route.pk})
    draft = MappingDraft.objects.get(route=route)
    assert response.status_code == 302
    url = response.url
    assert b"source-a / alpha" in admin_client.get(url).content

    def post(action, **extra):
        draft.refresh_from_db()
        return admin_client.post(url, {"action": action, "revision": str(draft.revision), **extra})

    post("dry_run", kind="create")
    assert post("submit").status_code == 302
    assert post("approve").status_code == 302
    draft.refresh_from_db()
    assert activation.active_pointer(route.pk)["hash"] == draft.activated_hash
    raw = yaml.safe_load(admin_client.get(reverse("gateway-mapping-export"), {"route": route.pk}).content)
    assert raw["version"] == "route-old.1"
    activation.activate(mapping_file(settings, tmp_path, "route-new"), by="synthetic", route_id=route.pk)
    assert (
        admin_client.post(reverse("gateway-mapping-rollback"), {"route": route.pk, "hash": old["hash"]}).status_code
        == 302
    )
    assert activation.active_pointer(route.pk)["hash"] == old["hash"]
    assert activation.active_pointer(other.pk) is None
    assert activation.active_pointer()["hash"] == base["hash"]


@pytest.mark.django_db(transaction=True)
def test_two_sources_share_a_configured_primero_and_keep_separate_mappings(
    settings, monkeypatch, tmp_path, make_client
):
    from primero.connectors.primero.config import PrimeroConfig
    from primero.mock_primero import store

    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", "SYNTHETIC_PRIMERO_TOKEN")})
    monkeypatch.setenv("SYNTHETIC_PRIMERO_TOKEN", "synthetic-token")
    destination = Destination.objects.create(
        code="synthetic-primero",
        name="Synthetic Primero",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection={
            "base_url": "https://destination.test",
            "auth_mode": "bearer",
            "secret_env": "SYNTHETIC_PRIMERO_TOKEN",
        },
    )
    service = "health_medical_service"
    expected = {}
    for name in ("source-a", "source-b"):
        source, api = add_source(name)
        route = add_route(source, service, destination)
        activation.activate(
            mapping_file(settings, tmp_path, name, f"Report for {name}"), by="synthetic", route_id=route.pk
        )
        response = submit(api, service)
        assert response.status_code == 202, response.json()
        expected[response.json()["operation_id"]] = name

    # Both destination routes use the same loopback Primero mock.
    monkeypatch.setattr(PrimeroConfig, "make_client", lambda _: make_client())
    assert Worker().tick() == 2
    remote_ids = set()
    for op in Operation.objects.select_related("referral"):
        assert op.status == "delivered"
        assert op.destination_id == destination.pk
        name = expected[str(op.pk)]
        assert op.mapping_version == name
        remote = str(op.referral.primero_case_uuid)
        remote_ids.add(remote)
        case = store.get_case(remote)
        assert f"Report for {name}" in json.dumps(case["data"]["notes_section"])
        assert len(case["referrals"]) == 1
    assert len(remote_ids) == 2
