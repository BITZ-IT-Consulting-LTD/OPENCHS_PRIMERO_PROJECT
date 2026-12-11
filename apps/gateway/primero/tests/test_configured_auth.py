"""Configured authentication against synthetic endpoints and a loopback TLS server."""

import hashlib
import hmac
import json
import secrets
import ssl
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.core.checks import run_checks
from django.urls import reverse

from primero.connectors import errors
from primero.connectors.auth import certificate_pair
from primero.connectors.primero.config import PrimeroConfig
from primero.connectors.rest import RestConfig, RestConnector
from primero.models import AuditEvent, ClientCredential, ConfigChange, Destination, ReferenceConnection
from primero.notify import sign
from primero.services import openchs_reference
from primero.services.connection_config import approve, prepare

BASE = "https://destination.test"
TOKEN_URL = "https://issuer.test/token"
ENV_KEY, ENV_USER = "TEST_GATEWAY_KEY", "TEST_GATEWAY_USER"
CERT_ENV, PRIVATE_KEY_ENV = "TEST_GATEWAY_CLIENT_CERT", "TEST_GATEWAY_CLIENT_KEY"


@pytest.fixture
def policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test", "issuer.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        {(host, name) for host in ("destination.test", "issuer.test") for name in (ENV_KEY, ENV_USER)}
        | {("destination.test", name) for name in (CERT_ENV, PRIVATE_KEY_ENV)}
    )
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["127.0.0.1"])
    monkeypatch.setattr("primero.callbacks.transport.resolve_checked", lambda *_: ["127.0.0.1"])
    secret, user = secrets.token_urlsafe(20), secrets.token_urlsafe(20)
    monkeypatch.setenv(ENV_KEY, secret)
    monkeypatch.setenv(ENV_USER, user)
    return user, secret


class MockDestination(requests.Session):
    def __init__(self):
        super().__init__()
        self.exchanges = []
        self.requests = []
        self.statuses = []
        self.lifetime = 30
        self.tokens = []
        self.token_status = 200

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        if url == TOKEN_URL:
            self.exchanges.append(kwargs)
            token = secrets.token_urlsafe(20)
            self.tokens.append(token)
            response.status_code = self.token_status
            body = {"access_token": token, "expires_in": self.lifetime}
        else:
            self.requests.append((method, url, kwargs))
            response.status_code = self.statuses.pop(0) if self.statuses else 200
            if "/categories/" in url:
                body = {"categories": [["1", "", "", "", "", "Root", ""]], "subcategories": []}
            else:
                body = {"data": []}
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        return response


def rest(mock, **options):
    return RestConnector(RestConfig(BASE, "/records", **options), "synthetic", session=mock)


def test_api_key_and_legacy_rest_headers(policy):
    user, secret = policy
    mock = MockDestination()
    rest(mock, auth_mode="none").health()
    rest(mock, auth_mode="basic", username_env=ENV_USER, secret_env=ENV_KEY).health()
    rest(mock, auth_mode="bearer", secret_env=ENV_KEY).health()
    rest(mock, auth_mode="api_key", secret_env=ENV_KEY, api_key_header="X-Partner-Key", api_key_prefix="Key ")._request(
        "POST", "/records", body=b"{}", idem="synthetic"
    )
    opts = [item[2] for item in mock.requests]
    assert opts[0]["headers"] == {"Accept": "application/json"} and opts[0]["auth"] is None
    assert opts[1]["auth"] == (user, secret) and opts[1]["headers"] == {"Accept": "application/json"}
    assert opts[2]["headers"]["Authorization"] == f"Bearer {secret}"
    assert opts[3]["headers"] == {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Idempotency-Key": "synthetic",
        "X-Partner-Key": f"Key {secret}",
    }


@pytest.mark.parametrize("header", ["authorization", "Cookie", "Host", "Content-Type", "x-request-id", "X\nInvalid"])
def test_api_key_refuses_reserved_or_invalid_headers(policy, header):
    with pytest.raises(ValueError, match="API key header"):
        RestConfig(
            BASE,
            "/records",
            auth_mode="api_key",
            secret_env=ENV_KEY,
            idempotency_header="X-Request-Id",
            api_key_header=header,
        ).validate()


@pytest.mark.parametrize("style", ["client_secret_basic", "client_secret_post"])
def test_rest_oauth_forms_cache_expiry_and_single_retry(policy, monkeypatch, style):
    user, secret = policy
    mock = MockDestination()
    gateway_time = [100.0]
    monkeypatch.setattr("primero.connectors.auth.time.monotonic", lambda: gateway_time[0])
    connector = rest(
        mock,
        auth_mode="oauth",
        token_url=TOKEN_URL,
        username_env=ENV_USER,
        secret_env=ENV_KEY,
        oauth_client_auth=style,
        oauth_scope="records.write",
        oauth_audience="records",
    )
    connector.health()
    connector.health()
    assert len(mock.exchanges) == 1
    assert [c[2]["headers"]["Authorization"] for c in mock.requests] == [f"Bearer {mock.tokens[0]}"] * 2
    form = {"grant_type": "client_credentials", "scope": "records.write", "audience": "records"}
    auth = (user, secret) if style == "client_secret_basic" else None
    if auth is None:
        form.update(client_id=user, client_secret=secret)
    assert mock.exchanges[0]["data"] == form and mock.exchanges[0]["auth"] == auth
    gateway_time[0] += 16
    connector.health()
    assert len(mock.exchanges) == 2
    mock.statuses = [401, 200]
    connector._request("POST", "/records", body=b"{}", idem="same-key", write=True)
    assert len(mock.exchanges) == 3
    calls = [item[2] for item in mock.requests[-2:]]
    assert [call["headers"]["Authorization"] for call in calls] == [f"Bearer {t}" for t in mock.tokens[-2:]]
    assert all(call["headers"]["Idempotency-Key"] == "same-key" and call["data"] == b"{}" for call in calls)
    mock.statuses = [401, 401, 200]
    with pytest.raises(errors.AuthError):
        connector.health()
    assert mock.statuses == [200] and len(mock.exchanges) == 4


def test_hmac_default_matches_existing_signature_and_variants(policy, monkeypatch):
    _, secret = policy
    monkeypatch.setattr("primero.connectors.auth.time.time", lambda: 123)
    mock = MockDestination()
    rest(mock, auth_mode="hmac", secret_env=ENV_KEY)._request("POST", "/records", body=b"{}")
    assert mock.requests[-1][2]["headers"]["X-Gateway-Signature"] == sign(secret, 123, b"{}")
    connector = rest(
        mock,
        auth_mode="hmac",
        secret_env=ENV_KEY,
        hmac_header="X-Partner-Signature",
        hmac_timestamp_header="X-Partner-Timestamp",
        hmac_algorithm="sha512",
        hmac_template="body",
    )
    connector._request("POST", "/records", body=b"{}")
    headers = mock.requests[-1][2]["headers"]
    assert headers["X-Partner-Signature"] == hmac.new(secret.encode(), b"{}", hashlib.sha512).hexdigest()
    assert headers["X-Partner-Timestamp"] == "123"
    for invalid in ({"hmac_algorithm": "md5"}, {"hmac_template": "user-input"}, {"hmac_timestamp_header": "Host"}):
        with pytest.raises(ValueError, match="HMAC"):
            RestConfig(BASE, "/records", auth_mode="hmac", secret_env=ENV_KEY, **invalid).validate()


def test_configured_primero_idp_reuses_session_auth_code(policy, monkeypatch):
    from primero.connectors.primero.client.auth import BearerAuth

    user, secret = policy
    mock = MockDestination()
    mock.lifetime = 30
    request = mock.request
    monkeypatch.setattr("requests.Session.request", lambda self, *args, **kwargs: request(*args, **kwargs))
    now = [200.0]
    monkeypatch.setattr("primero.connectors.auth.time.time", lambda: now[0])
    client = PrimeroConfig(
        BASE,
        auth_mode="idp",
        token_url=TOKEN_URL,
        client_id_env=ENV_USER,
        client_secret_env=ENV_KEY,
        scope="primero.read",
    ).make_client()
    assert isinstance(client._auth, BearerAuth)
    client.get_forms()
    client.get_forms()
    assert len(mock.exchanges) == 1
    assert mock.exchanges[0]["data"] == {
        "grant_type": "client_credentials",
        "client_id": user,
        "client_secret": secret,
        "scope": "primero.read",
    }
    now[0] += 16
    client.get_forms()
    mock.statuses = [401, 200]
    client.get_forms()
    assert len(mock.exchanges) == 3
    assert mock.requests[-1][2]["headers"]["Authorization"] == f"Bearer {mock.tokens[-1]}"
    mock.statuses = [401, 401, 200]
    with pytest.raises(errors.AuthError):
        client.get_forms()
    assert len(mock.exchanges) == 4 and mock.statuses == [200]


@pytest.mark.parametrize("mode", ["bearer", "basic", "api_key", "oauth"])
def test_reference_modes(policy, monkeypatch, mode):
    user, secret = policy
    mock = MockDestination()
    monkeypatch.setattr("primero.services.openchs_reference.requests.Session", lambda: mock)
    connection = ReferenceConnection(
        source_id="synthetic",
        name="vocabulary",
        base_url=BASE,
        root="1",
        secret_env=ENV_KEY,
        auth_config={"auth_mode": mode},
    )
    if mode in ("basic", "oauth"):
        connection.auth_config["username_env"] = ENV_USER
    if mode == "oauth":
        connection.auth_config.update(token_url=TOKEN_URL, oauth_scope="categories.read")
        mock.statuses = [401, 200]
    assert openchs_reference.fetch_tree("synthetic", "1", configured=connection)[0]["label"] == "Root"
    opts = mock.requests[-1][2]
    if mode == "basic":
        assert opts["auth"] == (user, secret)
    elif mode == "api_key":
        assert opts["headers"]["X-API-Key"] == secret
    else:
        expected = mock.tokens[-1] if mode == "oauth" else secret
        assert opts["headers"]["Authorization"] == f"Bearer {expected}"
    assert len(mock.exchanges) == (2 if mode == "oauth" else 0)


def test_reject_unapproved_token_url_bindings_and_relative_client_key(policy, settings, monkeypatch, tmp_path):
    from primero.callbacks.transport import UnsafeTarget

    with pytest.raises(UnsafeTarget):
        PrimeroConfig(
            BASE,
            auth_mode="idp",
            token_url="https://not-approved.test/token",
            client_id_env=ENV_USER,
            client_secret_env=ENV_KEY,
        ).validate()
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", ENV_KEY)})
    with pytest.raises(ValueError, match="assigned to this host"):
        RestConfig(
            BASE, "/records", auth_mode="oauth", token_url=TOKEN_URL, username_env=ENV_USER, secret_env=ENV_KEY
        ).validate()
    monkeypatch.setenv(CERT_ENV, str(tmp_path / "certificate.pem"))
    monkeypatch.setenv(PRIVATE_KEY_ENV, "./relative-key.pem")
    (tmp_path / "certificate.pem").touch()
    with pytest.raises(ValueError, match="absolute local paths"):
        certificate_pair(CERT_ENV, PRIVATE_KEY_ENV)
    with pytest.raises(ValueError, match="environment variable names"):
        certificate_pair(str(tmp_path / "certificate.pem"), PRIVATE_KEY_ENV)


def _certificate(tmp, name, issuer=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    signer, issuer_name = (issuer[0], issuer[1].subject) if issuer else (key, subject)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
    )
    if name == "destination.test":
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    elif issuer:
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
    cert = builder.sign(signer, hashes.SHA256())
    cert_path, key_path = tmp / f"{name}.pem", tmp / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
    )
    return key, cert, str(cert_path), str(key_path)


def test_rest_and_primero_deliver_client_certificate_over_verified_tls(policy, monkeypatch, tmp_path):
    ca = _certificate(tmp_path, "ca")
    server_cert = _certificate(tmp_path, "destination.test", ca)
    client_cert = _certificate(tmp_path, "gateway", ca)
    monkeypatch.setenv(CERT_ENV, client_cert[2])
    monkeypatch.setenv(PRIVATE_KEY_ENV, client_cert[3])
    peer_files = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            peer_files.append(self.connection.getpeercert(binary_form=True))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[]}')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(*server_cert[2:])
        tls.load_verify_locations(cafile=ca[2])
        tls.verify_mode = ssl.CERT_REQUIRED
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"{BASE}:{server.server_port}"
            opts = {"ca_bundle": ca[2], "client_cert_env": CERT_ENV, "client_key_env": PRIVATE_KEY_ENV}
            RestConnector(RestConfig(url, "/records", **opts), "synthetic").health()
            assert PrimeroConfig(url, auth_mode="bearer", secret_env=ENV_KEY, **opts).make_client().get_forms() == []
            with pytest.raises(errors.ConnectorError):
                RestConnector(RestConfig(url, "/records", ca_bundle=ca[2]), "synthetic").health()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert peer_files == [client_cert[1].public_bytes(serialization.Encoding.DER)] * 2


@pytest.mark.django_db
def test_admin_approval_connection_tests_and_startup_use_names_only(
    policy, admin_client, admin_user, settings, monkeypatch, caplog
):
    _, secret = policy
    source = ClientCredential.objects.create(name="reference-source", key_prefix="synth-pf", key_hash="synthetic")
    proposal = {
        "code": "auth-test",
        "name": "Auth test",
        "connector_type": "rest",
        "enabled": True,
        "environment": settings.PRIMERO["ENVIRONMENT"],
        "connection": {
            "base_url": BASE,
            "create_path": "/records",
            "auth_mode": "api_key",
            "api_key_header": "X-API-Key",
            "secret_env": ENV_KEY,
        },
    }
    reference = {
        "source": source.name,
        "name": "categories",
        "base_url": BASE,
        "root": "1",
        "refresh_minutes": 120,
        "enabled": True,
        "connection": {
            "auth_mode": "oauth",
            "username_env": ENV_USER,
            "secret_env": ENV_KEY,
            "token_url": TOKEN_URL,
        },
    }
    primero = {
        **proposal,
        "code": "idp-test",
        "connector_type": "primero",
        "connection": {
            "base_url": BASE,
            "auth_mode": "idp",
            "token_url": TOKEN_URL,
            "client_id_env": ENV_USER,
            "client_secret_env": ENV_KEY,
        },
    }
    for kind, data in (("destination", proposal), ("destination", primero), ("reference", reference)):
        change = ConfigChange(kind=kind, proposed=data, created_by=admin_user)
        prepare(change)
        change.save()
        approve(change.pk, admin_user)

    bad = {**proposal, "connection": {**proposal["connection"], "api_key_prefix": secret}}
    rejected = admin_client.post(
        reverse("admin:primero_configchange_add"),
        {"kind": "destination", "proposed": json.dumps(bad), "_save": "Save"},
    )
    assert rejected.status_code == 200 and secret.encode() not in rejected.content
    assert ConfigChange.objects.count() == 3
    mock = MockDestination()
    request = mock.request
    monkeypatch.setattr("requests.Session.request", lambda self, *args, **kwargs: request(*args, **kwargs))
    html = []
    for model, pk in (
        ("destination", "auth-test"),
        ("destination", "idp-test"),
        ("referenceconnection", ReferenceConnection.objects.get().pk),
    ):
        url = reverse(f"admin:primero_{model}_changelist")
        html.append(admin_client.get(url).content.decode())
        response = admin_client.post(
            url, {"action": "test_connections", "_selected_action": str(pk), "index": "0"}, follow=True
        )
        assert b"Connection test passed" in response.content
        html.append(response.content.decode())
        assert ENV_KEY in html[-1] and "set" in html[-1]
    assert not [item for item in run_checks(databases=["default"]) if item.id == "primero.E013"]
    monkeypatch.delenv(ENV_KEY)
    assert len([item for item in run_checks(databases=["default"]) if item.id == "primero.E013"]) == 3
    cap = [
        *html,
        admin_client.get("/api/primero/v1/health").content.decode(),
        caplog.text,
        str(list(AuditEvent.objects.values("data"))),
        str(list(Destination.objects.values("connection"))),
        str(list(ConfigChange.objects.values("proposed"))),
        str(list(ReferenceConnection.objects.values("auth_config", "secret_env"))),
    ]
    for sensitive in (secret, *mock.tokens):
        assert all(sensitive not in entry for entry in cap)


def test_primero_does_not_return_reflected_bearer_values(policy, monkeypatch):
    secret = policy[1]

    def request(*args, **kwargs):
        response = requests.Response()
        response.status_code = 422
        response._content = json.dumps({"errors": [{"status": secret, "detail": ["/" + secret, "/sex"]}]}).encode()
        return response

    monkeypatch.setattr("requests.Session.request", request)
    client = PrimeroConfig(BASE, auth_mode="bearer", secret_env=ENV_KEY).make_client()
    with pytest.raises(errors.Unprocessable) as exc:
        client.get_forms()
    assert exc.value.code is None
    assert exc.value.field == "/sex"


@pytest.mark.django_db(transaction=True)
def test_missing_destination_secret_does_not_stop_legacy_delivery(policy, settings, monkeypatch, make_client):
    from django.core.checks import ERROR
    from rest_framework.test import APIClient

    from primero.models import Alert, Operation
    from primero.worker.loop import Worker

    from .factories import create_client_key, referral_body

    destination = Destination.objects.create(
        code="missing-secret",
        name="Synthetic unavailable",
        connector_type="rest",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
        connection={"base_url": BASE, "create_path": "/records", "auth_mode": "bearer", "secret_env": ENV_KEY},
    )
    monkeypatch.delenv(ENV_KEY)
    issues = [item for item in run_checks(databases=["default"]) if item.id == "primero.E013"]
    assert issues and all(item.level < ERROR for item in issues)
    key = create_client_key("legacy-auth-check")
    response = APIClient().post(
        "/api/primero/v1/referrals",
        referral_body(),
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {key}",
        HTTP_IDEMPOTENCY_KEY="missing-config-test",
    )
    assert response.status_code == 202, response.json()
    assert Worker(client=make_client()).tick() == 1
    assert Operation.objects.get(pk=response.json()["operation_id"]).status == "delivered"
    assert Alert.objects.filter(dedup_key=f"destination_configuration@{destination.pk}", resolved_at=None).exists()


def test_primero_idp_uses_independent_trust_and_opt_in_certificate(policy, settings, monkeypatch, tmp_path):
    mock = MockDestination()
    calls = []

    def request(session, method, url, **kwargs):
        calls.append((url, session.cert, kwargs["verify"]))
        return mock.request(method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    ca = tmp_path / "separate-token-ca.pem"
    cert = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    for item in (ca, cert, key):
        item.touch()
    monkeypatch.setenv(CERT_ENV, str(cert))
    monkeypatch.setenv(PRIVATE_KEY_ENV, str(key))
    arguments = {
        "auth_mode": "idp",
        "token_url": TOKEN_URL,
        "client_id_env": ENV_USER,
        "client_secret_env": ENV_KEY,
        "ca_bundle": str(tmp_path / "resource-ca.pem"),
        "client_cert_env": CERT_ENV,
        "client_key_env": PRIVATE_KEY_ENV,
    }
    PrimeroConfig(BASE, **arguments).make_client().get_forms()
    assert calls[0] == (TOKEN_URL, None, True)
    assert calls[1][1:] == ((str(cert), str(key)), arguments["ca_bundle"])
    with pytest.raises(ValueError, match="absolute token CA"):
        PrimeroConfig(BASE, token_ca_bundle="ca.pem", **arguments).validate()
    with pytest.raises(ValueError, match="assigned to this host"):
        PrimeroConfig(BASE, token_client_certificate=True, **arguments).validate()
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS |= frozenset(
        {("issuer.test", CERT_ENV), ("issuer.test", PRIVATE_KEY_ENV)}
    )
    PrimeroConfig(BASE, token_ca_bundle=str(ca), token_client_certificate=True, **arguments).make_client().get_forms()
    assert calls[2] == (TOKEN_URL, (str(cert), str(key)), str(ca))


def test_env_idp_does_not_follow_token_redirect():
    from primero.connectors.auth import BearerAuth

    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(307)
            self.send_header("Location", "/other")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(errors.AuthError) as exc:
                BearerAuth(
                    token_url=f"http://127.0.0.1:{server.server_port}/token",
                    client_id="synthetic",
                    client_secret=secrets.token_urlsafe(24),
                ).headers()
            assert exc.value.http_status == 307
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert paths == ["/token"]
