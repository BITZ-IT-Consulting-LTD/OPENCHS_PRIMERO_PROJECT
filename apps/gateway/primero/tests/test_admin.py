import pytest
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.urls import reverse

from primero import admin_status
from primero.admin import OPERATOR_GROUP
from primero.connectors.errors import AuthError
from primero.models import AuditEvent, ClientCredential, Operation
from primero.services.submission import submit_create_referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

STATUS_URL = "/admin/primero/status/"


def make_user(username, *, operator):
    user = User.objects.create_user(username, password="synthetic-pass", is_staff=True)
    if operator:
        user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
    return user


@pytest.fixture
def operator(client):
    client.force_login(make_user("operator.test", operator=True))
    return client


@pytest.fixture
def operation():
    create_client_key("openchs-admin-test")
    credential = ClientCredential.objects.get(name="openchs-admin-test")
    result = submit_create_referral(credential, "admin-test-key-1", referral_body())
    return Operation.objects.get(pk=result.body["operation_id"])


def test_operator_sees_operations_without_payload(operator, operation):
    listing = operator.get(reverse("admin:primero_operation_changelist"))
    assert listing.status_code == 200
    assert operation.referral.referral_ref in listing.content.decode()

    detail = operator.get(reverse("admin:primero_operation_change", args=[operation.pk]))
    page = detail.content.decode()
    assert detail.status_code == 200
    assert "referral_submitted" in page and "operation_queued" in page
    assert "Synthetic narrative" not in page and "payload_ciphertext" not in page
    assert AuditEvent.objects.filter(event_type="admin_viewed", operation_id=operation.pk).exists()


def test_operator_cannot_change_anything(operator, operation):
    change = reverse("admin:primero_operation_change", args=[operation.pk])
    operator.post(change, {"status": "delivered"})
    operation.refresh_from_db()
    assert operation.status == "queued"
    assert operator.get(reverse("admin:primero_operation_delete", args=[operation.pk])).status_code == 403


def test_staff_outside_operator_group_is_refused(client, operation):
    client.force_login(make_user("staff.only", operator=False))
    assert client.get(reverse("admin:primero_operation_changelist")).status_code == 403
    assert client.get(STATUS_URL).status_code == 403
    assert not AuditEvent.objects.filter(event_type="admin_viewed").exists()


def test_status_page_never_shows_secret_values(operator):
    from django.utils import timezone

    from primero.models import WorkerHeartbeat

    now = timezone.now()
    WorkerHeartbeat.objects.create(worker_id="w", hostname="h", started_at=now, last_seen_at=now)
    page = operator.get(STATUS_URL).content.decode()
    assert "Ready to accept referrals" in page
    assert "mock-1.0.0" in page
    assert settings.PRIMERO["PAYLOAD_KEYS"] not in page
    assert settings.PRIMERO["UUID_NAMESPACE"] not in page


class FakeClient:
    def __init__(self, error=None):
        self.error = error

    def get_forms(self):
        if self.error:
            raise self.error
        return [{"id": 1}, {"id": 2}]

    def logout(self):
        pass


def test_connection_test_reports_outcome_only(operator, monkeypatch):
    monkeypatch.setattr(admin_status.PrimeroClient, "from_settings", classmethod(lambda cls: FakeClient()))
    assert "read 2 form definitions" in operator.post(STATUS_URL, {"action": "test_connection"}).content.decode()

    monkeypatch.setattr(
        admin_status.PrimeroClient, "from_settings", classmethod(lambda cls: FakeClient(AuthError(http_status=401)))
    )
    page = operator.post(STATUS_URL, {"action": "test_connection"}).content.decode()
    assert "AuthError (auth)" in page
