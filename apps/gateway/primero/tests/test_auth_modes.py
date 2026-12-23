"""Authenticator selection and the identity-provider token lifecycle (System Design Document, section 7)."""

import base64
import json

import pytest
import requests

from primero.connectors import auth as auth_module
from primero.connectors import errors
from primero.connectors.auth import DEFAULT_TOKEN_LIFETIME
from primero.connectors.primero.client.auth import (
    DEFAULT_PAUSE_SECONDS,
    BasicAuth,
    BearerAuth,
    Credentials,
    SessionAuth,
    build_authenticator,
)

TOKEN_URL = "https://idp.example.invalid/token"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield b"invalid json" if self._json_error else json.dumps(self._payload).encode()


class FakePost:
    """Stands in for `requests.post`; records each call and replays queued outcomes (the last one repeats)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def post(monkeypatch):
    def install(*outcomes):
        fake = FakePost(*outcomes)
        monkeypatch.setattr(auth_module.requests, "post", fake)
        return fake

    return install


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(auth_module.time, "time", lambda: now[0])
    return now


def token_ok(token="tok-1", **extra):
    return FakeResponse(200, {"access_token": token, **extra})


def bearer(**kw):
    return BearerAuth(token_url=TOKEN_URL, client_id="cid", client_secret="csecret", **kw)


# -- build_authenticator ---------------------------------------------------------------


class FakeHttp:
    pass


def test_build_basic_is_the_default_when_no_mode_is_set():
    conf = {"USERNAME": "u", "PASSWORD": "p"}
    for built in (build_authenticator(FakeHttp(), conf), build_authenticator(FakeHttp(), {**conf, "AUTH_MODE": ""})):
        assert isinstance(built, BasicAuth)
        expected = "Basic " + base64.b64encode(b"u:p").decode()
        assert built.headers() == {"Authorization": expected}


def test_build_basic_uses_the_configured_pause():
    built = build_authenticator(FakeHttp(), {"AUTH_MODE": "basic", "AUTH_PAUSE_SECONDS": 7})
    assert built._pause_seconds == 7
    assert build_authenticator(FakeHttp(), {})._pause_seconds == DEFAULT_PAUSE_SECONDS


def test_build_session():
    http = FakeHttp()
    built = build_authenticator(http, {"AUTH_MODE": "session", "USERNAME": "u", "PASSWORD": "p"})
    assert isinstance(built, SessionAuth)
    assert built._http is http
    assert built.relogin_on_401 is True


def test_build_mode_is_case_insensitive():
    assert isinstance(build_authenticator(FakeHttp(), {"AUTH_MODE": "BASIC"}), BasicAuth)
    assert isinstance(build_authenticator(FakeHttp(), {"AUTH_MODE": "bAsIc"}), BasicAuth)
    assert isinstance(build_authenticator(FakeHttp(), {"AUTH_MODE": "Session"}), SessionAuth)
    assert isinstance(build_authenticator(FakeHttp(), {"AUTH_MODE": "IdP"}), BearerAuth)


def test_build_idp_passes_every_setting():
    built = build_authenticator(
        FakeHttp(),
        {
            "AUTH_MODE": "idp",
            "IDP_TOKEN_URL": TOKEN_URL,
            "IDP_CLIENT_ID": "cid",
            "IDP_CLIENT_SECRET": "csecret",
            "IDP_SCOPE": "primero",
            "CA_BUNDLE": "/synthetic/ca.pem",
            "AUTH_PAUSE_SECONDS": 11,
        },
    )
    assert isinstance(built, BearerAuth)
    assert (built._url, built._id, built._secret, built._scope) == (TOKEN_URL, "cid", "csecret", "primero")
    assert built._verify == "/synthetic/ca.pem"
    assert built._pause_seconds == 11
    assert built.relogin_on_401 is True


def test_build_idp_with_static_token_does_not_relogin():
    built = build_authenticator(FakeHttp(), {"AUTH_MODE": "idp", "BEARER_TOKEN": "static-synthetic"})
    assert built.headers() == {"Authorization": "Bearer static-synthetic"}
    assert built.relogin_on_401 is False


def test_build_idp_verifies_tls_by_default():
    assert build_authenticator(FakeHttp(), {"AUTH_MODE": "idp"})._verify is True


@pytest.mark.parametrize("mode", ["oauth", "none", "digest"])
def test_build_invalid_mode_raises_value_error(mode):
    with pytest.raises(ValueError, match="PRIMERO_AUTH_MODE"):
        build_authenticator(FakeHttp(), {"AUTH_MODE": mode})


# -- BearerAuth: static token ----------------------------------------------------------


def test_static_token_is_sent_without_any_request(post):
    fake = post(token_ok())
    auth = BearerAuth(static_token="static-synthetic")
    assert auth.headers() == {"Authorization": "Bearer static-synthetic"}
    assert fake.calls == []


def test_static_token_survives_invalidate(post):
    fake = post(token_ok())
    auth = BearerAuth(static_token="static-synthetic", token_url=TOKEN_URL)
    auth.invalidate()
    assert auth.headers() == {"Authorization": "Bearer static-synthetic"}
    assert fake.calls == []
    assert auth.relogin_on_401 is False


def test_static_token_never_expires(clock):
    auth = BearerAuth(static_token="static-synthetic")
    clock[0] += 10**9
    assert auth.headers() == {"Authorization": "Bearer static-synthetic"}


# -- BearerAuth._fetch -----------------------------------------------------------------


def test_fetch_success_uses_expires_in(post, clock):
    fake = post(token_ok("tok-1", expires_in=120))
    auth = bearer()
    assert auth.headers() == {"Authorization": "Bearer tok-1"}
    assert auth._expires_at == clock[0] + 120
    url, kwargs = fake.calls[0]
    assert url == TOKEN_URL
    assert kwargs["data"] == {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "csecret"}
    assert kwargs["timeout"] == (5, 30)
    assert kwargs["verify"] is True
    assert kwargs["allow_redirects"] is False and kwargs["stream"] is True


def test_fetch_success_without_expires_in_uses_the_default_lifetime(post, clock):
    post(token_ok("tok-1"))
    auth = bearer()
    auth.headers()
    assert auth._expires_at == clock[0] + DEFAULT_TOKEN_LIFETIME


def test_fetch_with_zero_expires_in_uses_the_default_lifetime(post, clock):
    post(token_ok("tok-1", expires_in=0))
    auth = bearer()
    auth.headers()
    assert auth._expires_at == clock[0] + DEFAULT_TOKEN_LIFETIME


def test_fetch_passes_the_ca_bundle_to_requests(post):
    fake = post(token_ok())
    bearer(verify="/synthetic/ca.pem").headers()
    assert fake.calls[0][1]["verify"] == "/synthetic/ca.pem"


def test_scope_is_sent_only_when_set(post):
    fake = post(token_ok())
    bearer().headers()
    assert "scope" not in fake.calls[0][1]["data"]
    fake = post(token_ok())
    bearer(scope="primero.write").headers()
    assert fake.calls[0][1]["data"]["scope"] == "primero.write"


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(401, {"error": "invalid_client"}),
        FakeResponse(403, {"access_token": "ignored"}),  # only a 200 body is read
        FakeResponse(200, {"error": "no token"}),
        FakeResponse(200, {"access_token": ""}),
        FakeResponse(200, ["not", "a", "dict"]),
    ],
)
def test_refused_token_request_is_an_auth_error_and_pauses(post, response):
    fake = post(response)
    auth = bearer()
    with pytest.raises(errors.AuthError) as exc:
        auth.headers()
    assert exc.value.reason == "idp_token_refused"
    assert exc.value.http_status == response.status_code
    assert auth._token is None
    with pytest.raises(errors.AuthError) as paused:  # the pause blocks the next attempt
        auth.headers()
    assert paused.value.reason == "auth_paused"
    assert len(fake.calls) == 1


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_provider_outage_is_transient_and_does_not_pause(post, status):
    """A 429 or 5xx from the identity provider is an outage, not refused credentials: no pause, tried again."""
    fake = post(FakeResponse(status, {"error": "unavailable"}), token_ok("tok-2"))
    auth = bearer()
    with pytest.raises(errors.ConnectFailed) as exc:
        auth.headers()
    assert exc.value.reason == "idp_unreachable"
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert len(fake.calls) == 2


def test_non_json_body_is_idp_unreachable(post):
    post(FakeResponse(200, json_error=True))
    with pytest.raises(errors.ConnectFailed) as exc:
        bearer().headers()
    assert exc.value.reason == "idp_unreachable"
    assert exc.value.circuit_signal is True


@pytest.mark.parametrize("exc_type", [requests.ConnectionError, requests.Timeout, requests.exceptions.SSLError])
def test_connection_errors_are_connect_failed_and_do_not_pause(post, exc_type):
    fake = post(exc_type("boom"))
    auth = bearer()
    with pytest.raises(errors.ConnectFailed) as exc:
        auth.headers()
    assert exc.value.reason == "idp_unreachable"
    with pytest.raises(errors.ConnectFailed):  # transient: not paused, tried again
        auth.headers()
    assert len(fake.calls) == 2


def test_connection_error_does_not_leak_the_original_message(post):
    post(requests.ConnectionError("https://secret-host.invalid?client_secret=hunter2"))
    with pytest.raises(errors.ConnectFailed) as exc:
        bearer().headers()
    assert "hunter2" not in str(exc.value)
    assert exc.value.__cause__ is None


def test_missing_token_url_is_refused_as_not_configured(post):
    fake = post(token_ok())
    auth = BearerAuth(client_id="cid", client_secret="csecret")
    assert auth.relogin_on_401 is False
    with pytest.raises(errors.AuthError) as exc:
        auth.headers()
    assert exc.value.reason == "idp_not_configured"
    assert fake.calls == []
    with pytest.raises(errors.AuthError) as paused:
        auth.headers()
    assert paused.value.reason == "auth_paused"


# -- token reuse and renewal -----------------------------------------------------------


def test_token_is_reused_before_expiry(post, clock):
    fake = post(token_ok("tok-1", expires_in=300))
    auth = bearer()
    auth.headers()
    clock[0] += 200  # still outside the 60 s renew margin
    assert auth.headers() == {"Authorization": "Bearer tok-1"}
    assert len(fake.calls) == 1


def test_token_is_refetched_inside_the_renew_margin(post, clock):
    fake = post(token_ok("tok-1", expires_in=300), token_ok("tok-2", expires_in=300))
    auth = bearer()
    auth.headers()
    clock[0] += 241  # 59 s left, inside the margin
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert len(fake.calls) == 2


def test_custom_renew_margin(post, clock):
    fake = post(token_ok("tok-1", expires_in=100), token_ok("tok-2", expires_in=100))
    auth = bearer(renew_margin=0)
    auth.headers()
    clock[0] += 99
    assert auth.headers() == {"Authorization": "Bearer tok-1"}
    clock[0] += 1
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert len(fake.calls) == 2


def test_a_short_lived_token_is_renewed_at_half_its_life_not_on_every_request(post, clock):
    """A 60 s token with the default 60 s margin is reused for 30 s, then renewed once."""
    fake = post(token_ok("tok-1", expires_in=60), token_ok("tok-2", expires_in=60))
    auth = bearer()
    auth.headers()
    clock[0] += 29
    assert auth.headers() == {"Authorization": "Bearer tok-1"}
    assert len(fake.calls) == 1
    clock[0] += 1
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert len(fake.calls) == 2


def test_invalidate_forces_a_refetch(post, clock):
    fake = post(token_ok("tok-1", expires_in=300), token_ok("tok-2", expires_in=300))
    auth = bearer()
    assert auth.headers() == {"Authorization": "Bearer tok-1"}
    auth.invalidate()
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert len(fake.calls) == 2


def test_on_unauthorized_relogs_once_then_pauses(post, clock):
    post(token_ok("tok-1"), token_ok("tok-2"))
    auth = bearer()
    auth.headers()
    assert auth.on_unauthorized(retried=False) is True
    assert auth._token is None
    assert auth.headers() == {"Authorization": "Bearer tok-2"}
    assert auth.on_unauthorized(retried=True) is False
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()


def test_static_token_401_pauses_without_relogin():
    auth = BearerAuth(static_token="static-synthetic")
    assert auth.on_unauthorized(retried=False) is False
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()


def test_pause_expires(monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    auth = BasicAuth(Credentials("u", "p"), pause_seconds=30)
    auth.pause()
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()
    now[0] += 31
    assert "Authorization" in auth.headers()


def test_logout_is_a_no_op():
    auth = BasicAuth(Credentials("u", "p"))
    assert auth.logout() is None
    assert "Authorization" in auth.headers()


def test_base_authenticator_headers_is_abstract():
    with pytest.raises(NotImplementedError):
        auth_module.Authenticator().headers()
