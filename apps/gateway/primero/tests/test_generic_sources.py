"""Synthetic, source-scoped reference and safeguarding checks."""

import json
from unittest.mock import MagicMock

import pytest

from primero.enums import OperationType
from primero.mapping import activation
from primero.models import Destination, Operation, ReferenceConnection
from primero.services.openchs_reference import refresh
from primero.services.reference_json import fetch_json_tree
from primero.services.reference_sets import ReferenceError

from .factories import referral_body
from .test_rest_connector import proposal
from .test_source_routing import BASE, KEY, add_route, add_source, mapping_file


@pytest.mark.django_db
def test_reference_connection_reads_indexed_rows_and_versions_them(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"vocabulary.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("vocabulary.test", "SYNTHETIC_REFERENCE_TOKEN")})
    monkeypatch.setenv("SYNTHETIC_REFERENCE_TOKEN", "synthetic-local-value")
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.8"])
    source, _ = add_source("vocabulary")
    connection = ReferenceConnection.objects.create(
        source=source,
        name="taxonomy",
        enabled=True,
        base_url="https://vocabulary.test",
        secret_env="SYNTHETIC_REFERENCE_TOKEN",
        reference_format="json_tree",
        fetch_config={
            "path": "/taxonomy",
            "items": "data.rows",
            "code": "0",
            "label": "1",
            "parent": "2",
            "next_link": "next",
        },
    )
    session = MagicMock()
    session.__enter__.return_value = session
    docs = {
        "https://vocabulary.test/taxonomy": {"data": {"rows": [["A", "Parent", None]]}, "next": "?after=A"},
        "https://vocabulary.test/taxonomy?after=A": {"data": {"rows": [["B", "Child", "A"]]}},
    }

    def get(url, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(docs[url]).encode()]
        return response

    session.get.side_effect = get
    monkeypatch.setattr("primero.services.openchs_reference.requests.Session", lambda: session)
    assert refresh(connection) == "version 1, 2 codes, 0 mapped codes removed"
    assert refresh(connection) == "version 1, 2 codes, 0 mapped codes removed"
    connection.refresh_from_db()
    assert connection.latest.items.get(code="B").parent_code == "A"


def test_tree_pages_stay_on_endpoint_and_stop_at_cap():
    options = {"path": "/items", "items": "items", "next_link": "next"}
    with pytest.raises(ReferenceError, match="stay on the approved endpoint"):
        fetch_json_tree(
            "https://vocabulary.test", "", options, lambda url: {"items": [], "next": "https://other.test/items?page=2"}
        )

    def paged(url):
        rows = [{"code": "A", "label": "Parent"}] if url.endswith("page=1") else []
        return {"items": rows}

    options = {"path": "/items", "items": "items", "page_parameter": "page", "page_cap": 2}
    assert fetch_json_tree("https://vocabulary.test", "", options, paged)[0]["code"] == "A"
    with pytest.raises(ReferenceError, match="page cap"):
        fetch_json_tree("https://vocabulary.test", "", {**options, "page_cap": 1}, paged)

    documents = {
        "/root/A": [{"code": "A", "label": "Parent"}],
        "/children/A": [{"code": "B", "label": "Child"}],
        "/children/B": [],
    }
    rows = fetch_json_tree(
        "", "A", {"path": "/root/{root}", "children_path": "/children/{parent}", "parent": ""}, documents.__getitem__
    )
    assert rows[1]["parent_code"] == "A"


@pytest.mark.django_db
def test_generic_aliases_use_the_same_idempotency_and_duplicate_guards(settings, tmp_path):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    source, api = add_source("generic")
    route = add_route(source, "generic", Destination.objects.create(**proposal(settings)))
    route.envelope_profile = {"name": "generic"}
    route.save(update_fields=["envelope_profile"])
    activation.activate(mapping_file(settings, tmp_path, "generic-test"), by="synthetic", route_id=route.pk)
    body = referral_body({"service_code": "generic"})
    envelope, case = body["referral"], body["case"]
    envelope["source_record_id"] = envelope.pop("openchs_referral_id")
    envelope.pop("abr_id", None)
    envelope.pop("reporter_anonymous")
    case["source_case_id"] = case.pop("id")

    def post(key=KEY):
        return api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)

    response = post()
    assert response.status_code == 202, response.json()
    case["id"] = case["source_case_id"]
    envelope["openchs_referral_id"] = envelope["source_record_id"]
    assert post().json()["operation_id"] == response.json()["operation_id"]
    assert post("different-key").status_code == 409
    envelope["openchs_referral_id"] = "mismatch"
    assert b'"mismatch"' in post().content
    del envelope["openchs_referral_id"]
    case["id"] = "mismatch"
    assert b'"mismatch"' in post().content
    assert Operation.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["primero", "rest"])
def test_safeguarding_is_identical_before_mock_delivery(settings, tmp_path, kind):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    source, _ = add_source(kind + "-source")
    values = proposal(settings)
    if kind == "primero":
        values.update(code="primero-safeguard-test", connector_type="primero", connection={})
    route = add_route(source, "health_medical_service", Destination.objects.create(**values))
    route.operation_types = [OperationType.CREATE_REFERRAL, OperationType.SEND_UPDATE]
    route.save(update_fields=["operation_types"])
    activation.activate(mapping_file(settings, tmp_path, "consent-test"), by="synthetic", route_id=route.pk)
    from primero.services.routes import route_mapping
    from primero.services.submission import prepare_create, prepare_update

    cfg = route_mapping(route)
    body = referral_body({"service_code": "health_medical_service"})
    consent = body["referral"]["consent"]
    consent.update(status="declined", lawful_basis="consent")
    assert "consent_not_given" in {i.code for i in prepare_create(body, cfg, "SYNTHETIC", route=route).issues}
    consent.update(lawful_basis="vital_interests")
    assert "required" in {i.code for i in prepare_create(body, cfg, "SYNTHETIC", route=route).issues}
    consent["supervisor_authorised_by"] = "Synthetic supervisor"
    assert not prepare_create(body, cfg, "SYNTHETIC", route=route).issues
    update = {
        "update": {"type": "supplementary_information"},
        "case": {"narrative": "Synthetic note"},
        "consent": {**consent, "status": "withdrawn", "lawful_basis": "consent"},
    }
    assert "consent_withdrawn" in {i.code for i in prepare_update(update, cfg, route=route).issues}
    route.envelope_profile = {"allow_vital_interests": False}
    assert "vital_interests_not_allowed" in {i.code for i in prepare_create(body, cfg, "SYNTHETIC", route=route).issues}


@pytest.mark.django_db
def test_legacy_route_keeps_case_uuid_and_replay_across_the_generic_alias():
    """An OPENCHS body and the same body sent with `source_record_id` are one request on the legacy route."""
    from rest_framework.test import APIClient

    from primero.identifiers import primero_case_uuid
    from primero.models import Referral

    from .factories import create_client_key

    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('openchs-legacy')}")
    body = referral_body({"openchs_referral_id": "R-ALIAS-1"})

    def post(payload, key="legacy-alias-0001"):
        return api.post(f"{BASE}/referrals", payload, format="json", HTTP_IDEMPOTENCY_KEY=key)

    first = post(body)
    assert first.status_code == 202, first.json()
    referral = Referral.objects.get()
    # The deterministic case UUID still comes from the client name and the source record id.
    assert referral.primero_case_uuid == primero_case_uuid("openchs-legacy", "R-ALIAS-1")

    aliased = json.loads(json.dumps(body, default=str))
    aliased["referral"]["source_record_id"] = aliased["referral"].pop("openchs_referral_id")
    replay = post(aliased)
    assert replay.status_code == 200  # a replay answers with the stored result
    assert replay.json()["operation_id"] == first.json()["operation_id"]

    both = json.loads(json.dumps(body, default=str))
    both["referral"]["source_record_id"] = "R-ALIAS-1"
    assert post(both).json()["operation_id"] == first.json()["operation_id"]

    # A new key with the same record id is still a duplicate, whichever name carries it.
    assert post(aliased, key="legacy-alias-0002").status_code == 409
    assert Operation.objects.count() == 1 and Referral.objects.count() == 1


@pytest.mark.django_db
def test_reapproving_a_route_without_a_profile_keeps_the_approved_profile(settings):
    from primero.services.connection_config import route_values

    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    source, _ = add_source("profile-keep")
    destination = Destination.objects.create(**proposal(settings))
    route = add_route(source, "keep", destination)
    route.envelope_profile = {"name": "generic"}
    route.save(update_fields=["envelope_profile"])
    data = {
        "source": source.name,
        "code": "keep",
        "destination": destination.pk,
        "enabled": True,
        "operation_types": [OperationType.CREATE_REFERRAL],
        "data_sharing_reference": "Synthetic",
    }
    assert route_values(data)["envelope_profile"] == {"name": "generic"}
    assert route_values({**data, "envelope_profile": {}})["envelope_profile"] == {}


def test_reference_crawl_stops_at_its_time_budget():
    import time

    from primero.services.openchs_reference import _read_category

    session = MagicMock()
    with pytest.raises(ReferenceError, match="time budget"):
        _read_category(session, "https://vocabulary.test/x", None, 0, deadline=time.monotonic() - 1)
    session.get.assert_not_called()


def test_schema_upload_with_an_oversized_integer_is_a_clean_refusal():
    from primero.connectors.rest_schema import SchemaError, _read_document

    with pytest.raises(SchemaError):
        _read_document(b'{"type": "object", "maxLength": ' + b"9" * 5000 + b"}")
