"""Rotation and revocation of Primero and outbound credentials without a restart (synthetic values only)."""

import json
import logging

import pytest

from primero.connectors import auth as auth_module
from primero.connectors import errors
from primero.connectors.auth import (
    BasicAuth,
    BearerAuth,
    Credentials,
    OutboundAuth,
    OutboundAuthConfig,
)
from primero.connectors.primero.client import PrimeroClient
from primero.connectors.primero.client.auth import SessionAuth, settings_credential_source
from primero.connectors.primero.client.http import HttpConfig, PrimeroHttp

from .conftest import MOCK_PATH

OLD, NEW = "old-password-111", "new-password-222"


class Clock:
    """Replaces time.monotonic inside the auth module."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(auth_module.time, "monotonic", lambda: self.now)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


class Source:
    """A credential source whose values a test changes, like a rotated secret file."""

    def __init__(self, **values):
        self.values = values
        self.calls = 0
        self.broken = False

    def __call__(self):
        self.calls += 1
        if self.broken:
            raise auth_module.SecretError("PRIMERO_PASSWORD", "PRIMERO_PASSWORD_FILE cannot be read (OSError)")
        return dict(self.values)


# -- periodic refresh -----------------------------------------------------------------


def test_basic_auth_picks_up_a_changed_credential_after_the_interval(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=300)
    before = auth.headers()
    source.values["PASSWORD"] = NEW
    clock.now += 299
    assert auth.headers() == before and source.calls == 0  # not due yet: no read
    clock.now += 2
    after = auth.headers()
    assert after != before and source.calls == 1
    assert auth_module.basic_header("svc", NEW) == after["Authorization"]


def test_unchanged_credential_is_read_at_most_once_per_interval(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=60)
    for _ in range(5):
        auth.headers()
    clock.now += 61
    for _ in range(5):
        auth.headers()
    assert source.calls == 1


def test_zero_interval_reads_before_every_request(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=0)
    auth.headers()
    source.values["PASSWORD"] = NEW
    assert auth.headers()["Authorization"] == auth_module.basic_header("svc", NEW)


# -- revocation ------------------------------------------------------------------------


@pytest.mark.parametrize("revoke", ["empty", "unreadable", "username_gone"])
def test_revoked_credential_is_never_used_again(clock, revoke):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=10)
    auth.headers()
    if revoke == "empty":
        source.values["PASSWORD"] = ""
    elif revoke == "username_gone":
        source.values["USERNAME"] = ""
    else:
        source.broken = True
    clock.now += 11
    with pytest.raises(errors.AuthError) as caught:
        auth.headers()
    assert caught.value.reason == "secret_unavailable"
    # ... and a later restore is picked up again
    source.broken = False
    source.values.update(USERNAME="svc", PASSWORD=NEW)
    clock.now += 11
    assert auth.headers()["Authorization"] == auth_module.basic_header("svc", NEW)


def test_changed_credential_lifts_the_pause_that_protected_the_old_one(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), 1800, source=source, refresh_seconds=10)
    auth.pause()
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()
    source.values["PASSWORD"] = NEW
    clock.now += 11
    assert auth.headers()  # new credential: sending resumes at once


def test_unchanged_credential_keeps_the_pause(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), 1800, source=source, refresh_seconds=10)
    auth.pause()
    clock.now += 11
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()


def test_on_unauthorized_retries_once_only_when_the_secret_changed(clock):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=3600)
    assert auth.on_unauthorized(False) is False  # unchanged: refused, paused
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()
    source.values["PASSWORD"] = NEW
    assert auth.on_unauthorized(False) is True  # rotated meanwhile: one more try, pause lifted
    assert auth.headers()["Authorization"] == auth_module.basic_header("svc", NEW)
    assert auth.on_unauthorized(True) is False  # never a second retry
    with pytest.raises(errors.AuthError, match="auth_paused"):
        auth.headers()


# -- end to end against the mock Primero -----------------------------------------------


@pytest.fixture
def primero_files(live_server, settings, monkeypatch, tmp_path):
    """settings.PRIMERO pointing at the mock; the password comes from a file (the mock refuses 'wrong-password')."""
    for name in ("PRIMERO_USERNAME", "PRIMERO_PASSWORD", "PRIMERO_BEARER_TOKEN", "PRIMERO_IDP_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    password = tmp_path / "primero_password"
    username = tmp_path / "primero_username"
    username.write_text("gateway-test\n")
    monkeypatch.setenv("PRIMERO_USERNAME_FILE", str(username))
    monkeypatch.setenv("PRIMERO_PASSWORD_FILE", str(password))
    local = live_server.url.replace("://localhost:", "://127.0.0.1:")
    settings.PRIMERO = {
        **settings.PRIMERO,
        "BASE_URL": local + MOCK_PATH,
        "CA_BUNDLE": True,
        "AUTH_MODE": "basic",
        "CREDENTIAL_REFRESH_SECONDS": 3600,  # so only the 401 path can notice the rotation
        "USERNAME": "gateway-test",
        "PASSWORD": "wrong-password",  # what the process loaded at start-up, since refused by Primero
    }
    password.write_text("wrong-password\n")
    return password


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["basic", "session"])
def test_a_401_rereads_the_rotated_file_and_succeeds_without_restart(primero_files, settings, mock_primero_state, mode):
    settings.PRIMERO = {**settings.PRIMERO, "AUTH_MODE": mode}
    client = PrimeroClient.from_settings()
    primero_files.write_text("good-password-333\n")  # the operator rotates the secret file
    assert client.get_forms() is not None  # 401 -> re-read -> one retry with the new password
    # and the client keeps working on the new credential
    assert client.get_forms() is not None


@pytest.mark.django_db(transaction=True)
def test_an_unchanged_refused_password_pauses_and_is_not_retried(primero_files, mock_primero_state):
    client = PrimeroClient.from_settings()
    with pytest.raises(errors.AuthError):
        client.get_forms()
    before = len(mock_primero_state.requests_made("GET"))
    with pytest.raises(errors.AuthError, match="auth_paused"):
        client.get_forms()
    assert len(mock_primero_state.requests_made("GET")) == before  # nothing sent while paused


@pytest.mark.django_db(transaction=True)
def test_a_revoked_file_stops_requests_with_the_old_password(primero_files, settings, mock_primero_state):
    primero_files.write_text("good-password-333\n")
    settings.PRIMERO = {**settings.PRIMERO, "PASSWORD": "good-password-333", "CREDENTIAL_REFRESH_SECONDS": 0}
    client = PrimeroClient.from_settings()
    assert client.get_forms() is not None
    seen = len(mock_primero_state.requests_made("GET"))
    primero_files.write_text("")  # revoked
    with pytest.raises(errors.AuthError) as caught:
        client.get_forms()
    assert caught.value.reason == "secret_unavailable"
    primero_files.unlink()  # removed
    with pytest.raises(errors.AuthError):
        client.get_forms()
    assert len(mock_primero_state.requests_made("GET")) == seen  # the old password was never sent again


@pytest.mark.django_db(transaction=True)
def test_destination_client_uses_the_rotated_file(live_server, settings, monkeypatch, tmp_path, mock_primero_state):
    """A database-managed Primero destination whose credentials are referenced by env name."""
    from primero.connectors.primero.config import PrimeroConfig

    monkeypatch.delenv("DEST_USER", raising=False)
    monkeypatch.delenv("DEST_PASS", raising=False)
    user, password = tmp_path / "u", tmp_path / "p"
    user.write_text("gateway-test\n")
    password.write_text("good-password-333\n")
    monkeypatch.setenv("DEST_USER_FILE", str(user))
    monkeypatch.setenv("DEST_PASS_FILE", str(password))
    settings.PRIMERO = {**settings.PRIMERO, "CREDENTIAL_REFRESH_SECONDS": 0}
    config = PrimeroConfig(base_url="https://primero.example.test", username_env="DEST_USER", secret_env="DEST_PASS")
    monkeypatch.setattr(PrimeroConfig, "validate", lambda self, **kw: None)
    local = live_server.url.replace("://localhost:", "://127.0.0.1:")
    monkeypatch.setattr(
        "primero.connectors.primero.config.PrimeroHttp",
        lambda cfg: PrimeroHttp(HttpConfig(base_url=local + MOCK_PATH)),
    )
    monkeypatch.setattr("primero.connectors.primero.config.configure_session", lambda session: session)
    client = config.make_client()
    assert client.get_forms() is not None
    password.write_text("wrong-password\n")  # rotated to a value the mock refuses: the old one is not used
    with pytest.raises(errors.AuthError):
        client.get_forms()


# -- session and token credentials -------------------------------------------------------


def test_session_auth_drops_the_session_when_the_credential_changes(clock):
    class Http:
        def __init__(self):
            self.session = type(
                "S", (), {"cookies": type("C", (), {"clear": lambda s: None, "__iter__": lambda s: iter(())})()}
            )()
            self.logins = []

        def request(self, method, path, **kwargs):
            if path == "tokens":
                self.logins.append(kwargs["json"]["user"]["password"])

    http = Http()
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = SessionAuth(http, Credentials("svc", OLD), source=source, refresh_seconds=10)
    auth.headers()
    auth.headers()
    assert http.logins == [OLD]
    source.values["PASSWORD"] = NEW
    clock.now += 11
    auth.headers()
    assert http.logins == [OLD, NEW]


class TokenPost:
    """requests.post stand-in for the IdP: records the client secret of each token request."""

    def __init__(self):
        self.secrets = []

    def __call__(self, url, data=None, **kwargs):
        self.secrets.append(data["client_secret"])
        outer = self

        class Response:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                yield json.dumps({"access_token": f"token-{len(outer.secrets)}", "expires_in": 3600}).encode()

        return Response()


def test_cached_idp_token_is_discarded_when_the_client_secret_changes(clock):
    post = TokenPost()
    source = Source(IDP_CLIENT_ID="client", IDP_CLIENT_SECRET=OLD, BEARER_TOKEN="")
    auth = BearerAuth(
        token_url="https://idp.example.test/token",
        client_id="client",
        client_secret=OLD,
        post=post,
        clock=lambda: clock.now,
        source=source,
        refresh_seconds=10,
    )
    assert auth.headers() == {"Authorization": "Bearer token-1"}
    assert auth.headers() == {"Authorization": "Bearer token-1"}  # cached
    source.values["IDP_CLIENT_SECRET"] = NEW
    clock.now += 11
    assert auth.headers() == {"Authorization": "Bearer token-2"}
    assert post.secrets == [OLD, NEW]


def test_unchanged_client_secret_keeps_the_cached_token(clock):
    post = TokenPost()
    source = Source(IDP_CLIENT_ID="client", IDP_CLIENT_SECRET=OLD, BEARER_TOKEN="")
    auth = BearerAuth(
        token_url="https://idp.example.test/token",
        client_id="client",
        client_secret=OLD,
        post=post,
        clock=lambda: clock.now,
        source=source,
        refresh_seconds=10,
    )
    auth.headers()
    clock.now += 11
    auth.headers()
    assert post.secrets == [OLD] and source.calls == 1


def test_revoked_idp_secret_discards_the_token(clock):
    post = TokenPost()
    source = Source(IDP_CLIENT_ID="client", IDP_CLIENT_SECRET=OLD, BEARER_TOKEN="")
    auth = BearerAuth(
        token_url="https://idp.example.test/token",
        client_id="client",
        client_secret=OLD,
        post=post,
        clock=lambda: clock.now,
        source=source,
        refresh_seconds=10,
    )
    auth.headers()
    source.values["IDP_CLIENT_SECRET"] = ""
    clock.now += 11
    with pytest.raises(errors.AuthError) as caught:
        auth.headers()
    assert caught.value.reason == "secret_unavailable" and post.secrets == [OLD]


def test_static_bearer_token_rotation(clock):
    source = Source(BEARER_TOKEN="tok-old")
    auth = BearerAuth(static_token="tok-old", source=source, refresh_seconds=10)
    assert auth.headers() == {"Authorization": "Bearer tok-old"}
    source.values["BEARER_TOKEN"] = "tok-new"
    assert auth.on_unauthorized(False) is True  # a 401 re-reads and retries once
    assert auth.headers() == {"Authorization": "Bearer tok-new"}
    assert auth.on_unauthorized(True) is False


# -- outbound credentials (read on every request) ------------------------------------------


@pytest.fixture
def outbound(monkeypatch, tmp_path):
    secret = tmp_path / "out_secret"
    secret.write_text(OLD + "\n")
    monkeypatch.delenv("OUT_SECRET", raising=False)
    monkeypatch.setenv("OUT_SECRET_FILE", str(secret))
    auth = OutboundAuth(OutboundAuthConfig(auth_mode="bearer", secret_env="OUT_SECRET"), None)
    return auth, secret


def test_outbound_secret_rotation_takes_effect_on_the_next_request(outbound):
    auth, secret = outbound
    assert auth.request()[0] == {"Authorization": f"Bearer {OLD}"}
    secret.write_text(NEW)
    assert auth.request()[0] == {"Authorization": f"Bearer {NEW}"}


def test_outbound_401_retries_once_only_after_a_rotation(outbound):
    auth, secret = outbound
    auth.request()
    assert auth.refresh_after_401(False) is False  # same secret: refused, not retried
    secret.write_text(NEW)
    assert auth.refresh_after_401(False) is True
    auth.request()
    assert auth.refresh_after_401(True) is False  # never twice


def test_outbound_revoked_secret_is_not_used(outbound):
    auth, secret = outbound
    auth.request()
    secret.write_text("")
    with pytest.raises(errors.AuthError) as caught:
        auth.request()
    assert caught.value.reason == "destination_secret_missing"
    secret.unlink()
    with pytest.raises(errors.AuthError):
        auth.request()
    assert auth.refresh_after_401(False) is False


def test_outbound_oauth_token_is_discarded_when_the_client_secret_changes(monkeypatch, tmp_path):
    secret, user = tmp_path / "s", tmp_path / "u"
    secret.write_text(OLD)
    user.write_text("client")
    monkeypatch.delenv("OUT_SECRET", raising=False)
    monkeypatch.delenv("OUT_USER", raising=False)
    monkeypatch.setenv("OUT_SECRET_FILE", str(secret))
    monkeypatch.setenv("OUT_USER_FILE", str(user))
    issued = []

    def token_send(url, headers, auth, data):
        issued.append(auth[1] if auth else data["client_secret"])
        return {"access_token": f"tok{len(issued)}", "expires_in": 600}

    monkeypatch.setattr("primero.connectors.auth.validate_origin", lambda url, **kw: url)
    config = OutboundAuthConfig(
        auth_mode="oauth", secret_env="OUT_SECRET", username_env="OUT_USER", token_url="https://issuer.example.test/t"
    )
    auth = OutboundAuth(config, token_send)
    assert auth.request()[0] == {"Authorization": "Bearer tok1"}
    assert auth.request()[0] == {"Authorization": "Bearer tok1"}  # cached
    secret.write_text(NEW)
    assert auth.request()[0] == {"Authorization": "Bearer tok2"}
    assert issued == [OLD, NEW]


# -- nothing secret in logs or errors --------------------------------------------------------


def test_no_secret_value_in_logs_or_exceptions(clock, caplog, outbound):
    source = Source(USERNAME="svc", PASSWORD=OLD)
    auth = BasicAuth(Credentials("svc", OLD), source=source, refresh_seconds=1)
    texts = [repr(auth), repr(Credentials("svc", OLD))]
    with caplog.at_level(logging.DEBUG):
        auth.headers()
        source.values["PASSWORD"] = NEW
        clock.now += 2
        auth.headers()
        source.broken = True
        clock.now += 2
        try:
            auth.headers()
        except errors.AuthError as exc:
            texts.append(str(exc))
        out, secret = outbound
        out.request()
        secret.write_text("")
        try:
            out.request()
        except errors.AuthError as exc:
            texts.append(str(exc))
    everything = caplog.text + " ".join(texts)
    for value in (OLD, NEW, "svc:" + OLD):
        assert value not in everything


def test_settings_source_keeps_configured_values_when_no_file_is_used(monkeypatch):
    for name in ("PRIMERO_USERNAME", "PRIMERO_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + "_FILE", raising=False)
    values = settings_credential_source({"USERNAME": "u", "PASSWORD": "p"})()
    assert (values["USERNAME"], values["PASSWORD"]) == ("u", "p")
