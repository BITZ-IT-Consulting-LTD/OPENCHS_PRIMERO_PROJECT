import io
import re

import pytest
from django.core.management import call_command
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from primero.api.errors import ApiError
from primero.models import AuditEvent, ClientCredential

pytestmark = pytest.mark.django_db

factory = APIRequestFactory()


class EchoView(APIView):
    def get(self, request):
        return Response({"client": request.user.name})


class FailingView(APIView):
    def post(self, request):
        raise ApiError(422, "idempotency_key_reused")


def create_key(name="openchs-test", *ips):
    out = io.StringIO()
    args = ["create", name] + [arg for ip in ips for arg in ("--allowed-ip", ip)]
    call_command("primero_client_key", *args, stdout=out)
    return re.search(r"(ochs_\S+)", out.getvalue()).group(1)


def call(view, token=None, ip="10.0.0.5", method="get"):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
    request = getattr(factory, method)("/api/primero/v1/x", REMOTE_ADDR=ip, **headers)
    return view.as_view()(request)


def test_valid_key_authenticates_and_is_audited():
    token = create_key()
    response = call(EchoView, token)
    assert response.status_code == 200
    assert response.data == {"client": "openchs-test"}
    assert ClientCredential.objects.get().last_used_at is not None
    assert AuditEvent.objects.filter(event_type="client_key_created").count() == 1


def test_key_is_stored_hashed_only():
    token = create_key()
    stored = ClientCredential.objects.get()
    assert token.split("_", 2)[2] not in (stored.key_hash, stored.key_prefix)


@pytest.mark.parametrize("token", [None, "garbage", "ochs_abcdefgh_wrong-secret"])
def test_missing_or_wrong_key_is_unauthenticated(token):
    create_key()
    response = call(EchoView, token)
    assert response.status_code == 401
    assert response.data["error"]["code"] == "unauthenticated"


def test_revoked_and_rotated_keys_stop_working():
    old = create_key()
    call_command("primero_client_key", "rotate", "openchs-test", stdout=io.StringIO())
    assert call(EchoView, old).status_code == 401

    call_command("primero_client_key", "revoke", "openchs-test", stdout=io.StringIO())
    assert ClientCredential.objects.get().revoked_at is not None


def test_ip_allow_list_is_enforced():
    token = create_key("openchs-test", "10.0.0.5")
    assert call(EchoView, token, ip="10.0.0.5").status_code == 200
    denied = call(EchoView, token, ip="10.0.0.9")
    assert denied.status_code == 403
    assert denied.data["error"]["code"] == "forbidden"


def test_error_envelope_shape():
    token = create_key()
    response = call(FailingView, token, method="post")
    assert response.status_code == 422
    assert set(response.data["error"]) == {"code", "message", "request_id"}
    assert response.data["error"]["code"] == "idempotency_key_reused"


def test_request_id_is_echoed(client):
    response = client.get("/api/primero/v1/health", HTTP_X_REQUEST_ID="req-12345678")
    assert response["X-Request-ID"] == "req-12345678"
    assert len(client.get("/api/primero/v1/health")["X-Request-ID"]) == 32


def test_unknown_api_path_uses_error_envelope(client):
    response = client.get("/api/primero/v1/no-such-endpoint")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_unknown_path_outside_api_keeps_default_page(client):
    response = client.get("/no-such-page")
    assert response.status_code == 404
    assert response["Content-Type"].startswith("text/html")
