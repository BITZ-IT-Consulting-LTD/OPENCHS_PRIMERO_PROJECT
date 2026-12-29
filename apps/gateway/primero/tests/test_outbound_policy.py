"""Defensive configuration and admin permission checks with synthetic values."""

import json

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from primero.connectors.primero.config import PrimeroConfig
from primero.connectors.rest import RestConfig
from primero.models import AuditEvent, ClientCredential, ConfigChange, Destination, ReferenceConnection, Referral
from primero.services import openchs_reference
from primero.services.connection_config import approve, prepare
from primero.services.reference_sets import ReferenceError

from .test_rest_connector import proposal


@pytest.fixture
def allowed(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test", "identity.test", "reference.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        {
            ("destination.test", "SYNTHETIC_REST_TOKEN"),
            ("identity.test", "SYNTHETIC_ACCOUNT"),
            ("identity.test", "SYNTHETIC_OAUTH_SECRET"),
        }
    )
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


def test_credentials_are_bound_to_the_host_receiving_them(allowed):
    RestConfig("https://destination.test", "/records", auth_mode="bearer", secret_env="SYNTHETIC_REST_TOKEN").validate()
    oauth = {
        "base_url": "https://destination.test",
        "create_path": "/records",
        "auth_mode": "oauth",
        "username_env": "SYNTHETIC_ACCOUNT",
        "secret_env": "SYNTHETIC_OAUTH_SECRET",
    }
    RestConfig(**oauth, token_url="https://identity.test/token").validate()
    with pytest.raises(ValueError, match="assigned to this host"):
        RestConfig(**oauth, token_url="https://destination.test/token").validate()
    with pytest.raises(ValueError, match="assigned to this host"):
        PrimeroConfig("https://identity.test", auth_mode="bearer", secret_env="SYNTHETIC_REST_TOKEN").validate()


def test_scheduled_reference_uses_only_its_host_binding(allowed, monkeypatch):
    connection = ReferenceConnection(
        base_url="https://reference.test", secret_env="SYNTHETIC_REST_TOKEN", root="1", source_id="synthetic"
    )
    monkeypatch.setenv("SYNTHETIC_REST_TOKEN", "synthetic-token-value")
    with pytest.raises(ReferenceError, match="bind its read-only credential"):
        openchs_reference.reference_settings(connection.base_url, connection.root, connection.secret_env, 120)
    with pytest.raises(ReferenceError, match="bind its read-only credential"):
        openchs_reference.fetch_tree("synthetic", connection.root, configured=connection)


@pytest.mark.django_db
def test_connection_proposal_rejects_unassigned_credential_without_saving(settings, allowed, admin_client):
    data = proposal(settings)
    data["connection"].update(auth_mode="bearer", secret_env="SYNTHETIC_UNASSIGNED")
    response = admin_client.post(
        reverse("admin:primero_configchange_add"),
        {"kind": "destination", "proposed": json.dumps(data), "_save": "Save"},
    )
    assert response.status_code == 200
    assert b"Invalid destination connection settings" in response.content
    assert not ConfigChange.objects.exists()


@pytest.mark.django_db
def test_proposal_permissions_and_csrf(settings, allowed, admin_client, admin_user, django_user_model):
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production"}
    change = ConfigChange(kind="destination", proposed=proposal(settings), created_by=admin_user)
    prepare(change)
    change.save()
    approver = django_user_model.objects.create_user("reviewer", is_staff=True)
    proposer = django_user_model.objects.create_user("proposer", is_staff=True)
    for user, perms in (
        (approver, ("view_configchange", "approve_configchange")),
        (proposer, ("view_configchange", "add_configchange")),
    ):
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label="primero", codename__in=perms))
    list_url = reverse("admin:primero_configchange_changelist")
    add_url = reverse("admin:primero_configchange_add")
    form = {"action": "approve_proposals", "_selected_action": str(change.pk), "index": "0"}
    admin_client.force_login(proposer)
    assert b"approve_proposals" not in admin_client.get(list_url).content
    admin_client.post(list_url, form)
    change.refresh_from_db()
    assert change.approved_at is None

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(approver)
    assert csrf_client.get(add_url).status_code == 403
    assert csrf_client.post(list_url, form).status_code == 403
    assert not AuditEvent.objects.filter(event_type="connection_config").exists()
    page = csrf_client.get(list_url, secure=True)
    assert b"approve_proposals" in page.content
    token = csrf_client.cookies["csrftoken"].value
    assert (
        csrf_client.post(
            list_url, form, secure=True, HTTP_X_CSRFTOKEN=token, HTTP_ORIGIN="https://testserver"
        ).status_code
        == 302
    )
    change.refresh_from_db()
    assert change.approved_by == approver
    assert Destination.objects.get(pk="rest-test").enabled


@pytest.mark.django_db
def test_destination_change_preserves_the_endpoint_for_existing_referrals(settings, allowed, admin_user):
    import uuid

    from django.core.exceptions import ValidationError

    data = proposal(settings)
    destination = Destination.objects.create(**data)
    source = ClientCredential.objects.create(name="synthetic", key_prefix="p5-test", key_hash="synthetic")
    Referral.objects.create(
        client=source,
        destination=destination,
        referral_ref="LSR-SYNTHETIC",
        openchs_case_id="case",
        openchs_referral_id="referral",
        service_code="synthetic",
        primero_case_uuid=uuid.uuid4(),
        created_by="synthetic",
        linkage_state="referred",
    )
    data["connection"] = {**data["connection"], "base_url": "https://identity.test"}
    change = ConfigChange(kind="destination", proposed=data, created_by=admin_user)
    prepare(change)
    change.save()
    with pytest.raises(ValidationError, match="new destination code"):
        approve(change.pk, admin_user)
    destination.refresh_from_db()
    assert destination.connection["base_url"] == "https://destination.test"
