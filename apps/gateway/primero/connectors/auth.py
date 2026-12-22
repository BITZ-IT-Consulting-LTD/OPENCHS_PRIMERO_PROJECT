"""Shared, environment-backed HTTP authentication and TLS helpers."""

import base64
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import errors
from .endpoint_policy import ENV_NAME, validate_credential_bindings, validate_origin

DEFAULT_PAUSE_SECONDS = 1800
DEFAULT_TOKEN_LIFETIME = 300
HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
RESERVED_HEADERS = {
    "authorization",
    "connection",
    "content-length",
    "content-type",
    "cookie",
    "host",
    "proxy-authorization",
    "transfer-encoding",
}
REST_MODES = ("none", "bearer", "basic", "api_key", "oauth", "hmac")
REFERENCE_MODES = ("bearer", "basic", "api_key", "oauth")
MAX_TOKEN_BYTES = 262_144


def basic_header(username, password):
    """The `Authorization` value for HTTP Basic."""
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def bearer_headers(token):
    """Headers carrying a Bearer token."""
    return {"Authorization": "Bearer " + token}


def valid_token(token):
    """Whether `token` is a non-empty string of visible ASCII characters (no spaces), safe in a header."""
    return isinstance(token, str) and bool(token) and token.isascii() and all(33 <= ord(c) <= 126 for c in token)


def oauth_request(client_id, secret, style, *, scope="", audience=""):
    """Form data and requests `auth` for an OAuth client-credentials token request.

    `client_secret_basic` sends the client ID and secret as HTTP Basic; any other style puts them in the form.
    """
    data = {"grant_type": "client_credentials"}
    auth = (client_id, secret) if style == "client_secret_basic" else None
    if auth is None:
        data.update(client_id=client_id, client_secret=secret)
    if scope:
        data["scope"] = scope
    if audience:
        data["audience"] = audience
    return data, auth


def missing_env(names):
    """The names among `names` whose environment variable is unset or empty."""
    return [name for name in names if not os.environ.get(name)]


def header_allowed(name, reserved=()):
    """Whether `name` is a valid header name that the gateway does not set itself."""
    return isinstance(name, str) and HEADER.fullmatch(name) and name.lower() not in RESERVED_HEADERS.union(reserved)


def safe_text(value, limit):
    """Whether `value` is a string of at most `limit` printable ASCII characters (empty allowed)."""
    return isinstance(value, str) and len(value) <= limit and (not value or (value.isascii() and value.isprintable()))


def certificate_names(cert_env, key_env):
    """The client TLS certificate and key variable names, or () when neither is set.

    ValueError when only one is set or a name is not a valid environment variable name.
    """
    if not (cert_env or key_env):
        return ()
    if not all(isinstance(n, str) and ENV_NAME.fullmatch(n) for n in (cert_env, key_env)):
        raise ValueError("Set both client TLS environment variable names.")
    return cert_env, key_env


def certificate_pair(cert_env, key_env, *, allow_missing=False):
    """The (certificate, key) file paths from the environment, or None when client TLS is not configured.

    An unset variable raises AuthError (`destination_secret_missing`) unless `allow_missing`, which
    returns None instead. Each path that is set must be an existing absolute local file (no network
    share), or ValueError.
    """
    names = certificate_names(cert_env, key_env)
    if not names:
        return None
    paths = tuple(os.environ.get(name, "") for name in names)
    if not all(paths) and not allow_missing:
        raise errors.AuthError("destination_secret_missing")
    for value in filter(None, paths):
        if value.startswith(("//", "\\\\")) or not Path(value).is_absolute() or not Path(value).is_file():
            raise ValueError("Client TLS files must be existing absolute local paths.")
    return paths if all(paths) else None


def token_response(session, url, *, headers, auth, data, timeout, verify):
    """Read the limited OAuth response without logging or reporting its contents."""
    with session.post(
        url, headers=headers, auth=auth, data=data, timeout=timeout, verify=verify, allow_redirects=False, stream=True
    ) as response:
        if not 200 <= response.status_code < 300:
            raise errors.AuthError("destination_token_refused", http_status=response.status_code)
        return _token_json(response)


def _token_json(response):
    raw = bytearray()
    for piece in response.iter_content(8192):
        raw.extend(piece)
        if len(raw) > MAX_TOKEN_BYTES:
            raise ValueError("Token response exceeds the limit.")
    return json.loads(raw)


@dataclass(frozen=True)
class Credentials:
    """A user name and password; the repr never shows them."""

    username: str
    password: str

    def __repr__(self):
        return "Credentials(username=***, password=***)"


class Authenticator:
    """Supplies request headers; owns the pause after a refusal."""

    #: True when a 401 may mean "session or token expired", so one fresh login is worth trying.
    relogin_on_401 = False

    def __init__(self, pause_seconds: float = DEFAULT_PAUSE_SECONDS):
        self._pause_seconds = pause_seconds
        self._paused_until = 0.0
        self._lock = threading.RLock()

    def headers(self) -> dict:
        """Headers that authenticate the next request. AuthError while sending is paused."""
        raise NotImplementedError

    def invalidate(self) -> None:
        """Forget any session or token so the next call authenticates again."""

    def logout(self) -> None:
        """Deliberately nothing: `DELETE /tokens` would expire every other session of the user."""

    def on_unauthorized(self, retried: bool) -> bool:
        """A request got 401. True: log in once more and repeat. False: paused, give up."""
        if self.relogin_on_401 and not retried:
            self.invalidate()
            return True
        self.pause()
        return False

    def pause(self) -> None:
        """Stop sending credentials for the pause period: Primero locks an account after 6 failed logins."""
        self._paused_until = time.monotonic() + self._pause_seconds

    def _check_paused(self) -> None:
        if time.monotonic() < self._paused_until:
            raise errors.AuthError("auth_paused")

    def _refused(self, reason: str, http_status=None) -> errors.AuthError:
        self.pause()
        return errors.AuthError(reason, http_status=http_status)


class BasicAuth(Authenticator):
    """Native Primero: `Authorization: Basic` on every request (no CSRF, no session)."""

    def __init__(self, credentials: Credentials, pause_seconds: float = DEFAULT_PAUSE_SECONDS):
        super().__init__(pause_seconds)
        self._header = basic_header(credentials.username, credentials.password)

    def headers(self) -> dict:
        self._check_paused()
        return {"Authorization": self._header}


class BearerAuth(Authenticator):
    """Identity-provider mode: a Bearer token, static or fetched with client credentials."""

    def __init__(
        self,
        *,
        static_token: str = "",
        token_url: str = "",
        client_id: str = "",
        client_secret: str = "",
        scope: str = "",
        verify=True,
        renew_margin: float = 60,
        post=None,
        exchange=None,
        clock=None,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    ):
        super().__init__(pause_seconds)
        self._static = static_token
        self._url, self._id, self._secret, self._scope = token_url, client_id, client_secret, scope
        self._verify = verify
        self._post = post
        self._exchange = exchange
        self._clock = clock or time.time
        self._margin = renew_margin
        self._current_margin = renew_margin
        self._token: str | None = static_token or None
        self._expires_at = float("inf") if static_token else 0.0
        self.relogin_on_401 = bool(token_url or exchange) and not static_token

    def headers(self) -> dict:
        """The Bearer header, fetching a token first when there is none or it is within the renewal margin."""
        with self._lock:
            self._check_paused()
            if self._token is None or self._clock() >= self._expires_at - self._current_margin:
                self._fetch()
            return bearer_headers(self._token)

    def invalidate(self) -> None:
        with self._lock:
            if not self._static:
                self._token, self._expires_at = None, 0.0

    def _fetch(self) -> None:
        if self._exchange:
            token, seconds = self._exchange()
            self._token, self._expires_at = token, self._clock() + seconds
            return
        if not self._url:
            raise self._refused("idp_not_configured")
        data, _ = oauth_request(self._id, self._secret, "client_secret_post", scope=self._scope)
        try:
            post = self._post or requests.post
            with post(
                self._url, data=data, timeout=(5, 30), verify=self._verify, allow_redirects=False, stream=True
            ) as response:
                payload = _token_json(response) if response.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            raise errors.ConnectFailed("idp_unreachable") from None
        if response.status_code == 429 or response.status_code >= 500:
            # The provider is overloaded or down, which says nothing about the credentials: retry
            # with back-off like a network failure instead of pausing sending for the full period.
            raise errors.ConnectFailed("idp_unreachable")
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not valid_token(token):
            raise self._refused("idp_token_refused", response.status_code)
        try:
            lifetime = float(payload.get("expires_in") or DEFAULT_TOKEN_LIFETIME)
        except (TypeError, ValueError, OverflowError):
            raise self._refused("idp_token_refused", response.status_code) from None
        if not 0 < lifetime < float("inf"):
            raise self._refused("idp_token_refused", response.status_code)
        self._token = token
        # A token shorter than twice the margin is renewed at half its life, not on every request.
        self._current_margin = min(self._margin, lifetime / 2)
        self._expires_at = self._clock() + lifetime


@dataclass(frozen=True, kw_only=True)
class OutboundAuthConfig:
    """Outbound authentication settings of a destination. Secrets are environment variable names only."""

    auth_mode: str = "none"
    secret_env: str = ""
    username_env: str = ""
    token_url: str = ""
    oauth_scope: str = ""
    oauth_audience: str = ""
    oauth_client_auth: str = "client_secret_basic"
    api_key_header: str = "X-API-Key"
    api_key_prefix: str = ""
    hmac_header: str = "X-Gateway-Signature"
    hmac_algorithm: str = "sha256"
    hmac_template: str = "timestamp.body"
    hmac_timestamp_header: str = ""

    def auth_env_names(self):
        """Variable names this mode reads: user name (or client ID) and secret for basic and oauth, else the secret."""
        if self.auth_mode == "none":
            return ()
        if self.auth_mode in ("basic", "oauth"):
            return self.username_env, self.secret_env
        return (self.secret_env,)

    def validate_auth(self, base, modes, *, resolve=False, idempotency_header=""):
        """Refuse (ValueError) settings that do not fit `auth_mode`.

        Options of other modes must keep their defaults. Credential names must be bound to the host that
        receives them (the token host for OAuth), and custom header names may not collide with headers the
        gateway sets.
        """
        mode = self.auth_mode
        if mode not in modes:
            raise ValueError("Choose a supported outbound authentication mode.")
        if mode == "oauth":
            validate_origin(self.token_url, resolve=resolve)
            if self.oauth_client_auth not in ("client_secret_basic", "client_secret_post") or not (
                safe_text(self.oauth_scope, 256) and safe_text(self.oauth_audience, 500)
            ):
                raise ValueError("Invalid OAuth client credentials options.")
        elif (
            self.token_url or self.oauth_scope or self.oauth_audience or self.oauth_client_auth != "client_secret_basic"
        ):
            raise ValueError("Set OAuth options only for client credentials.")
        if (mode == "none" and self.secret_env) or (mode not in ("basic", "oauth") and self.username_env):
            raise ValueError("Remove credential fields unused by this authentication mode.")
        if names := self.auth_env_names():
            validate_credential_bindings(self.token_url if mode == "oauth" else base, *names)
        reserved = {"accept", idempotency_header.lower()}
        if mode == "api_key" and not (
            header_allowed(self.api_key_header, reserved | {"x-gateway-signature"})
            and safe_text(self.api_key_prefix, 64)
            and (not self.api_key_prefix or not self.api_key_prefix[0].isspace())
        ):
            raise ValueError("Invalid API key header or prefix.")
        if mode != "api_key" and (self.api_key_header != "X-API-Key" or self.api_key_prefix):
            raise ValueError("Set API key options only for API key authentication.")
        if mode == "hmac" and not (
            header_allowed(self.hmac_header, reserved)
            and (
                not self.hmac_timestamp_header
                or header_allowed(self.hmac_timestamp_header, reserved | {self.hmac_header.lower()})
            )
            and self.hmac_algorithm in ("sha256", "sha512")
            and self.hmac_template in ("timestamp.body", "body")
        ):
            raise ValueError("Invalid HMAC header, algorithm or signing template.")
        if mode != "hmac" and (
            self.hmac_header,
            self.hmac_algorithm,
            self.hmac_template,
            self.hmac_timestamp_header,
        ) != ("X-Gateway-Signature", "sha256", "timestamp.body", ""):
            raise ValueError("Set HMAC options only for HMAC authentication.")


class OutboundAuth:
    """HTTP credentials for REST and the reference importer."""

    def __init__(self, config, token_send):
        self.config = config
        self._token_send = token_send
        self._bearer = BearerAuth(exchange=self._exchange, clock=time.monotonic, renew_margin=0)

    def request(self, body=None):
        """Credentials for one request, as (headers, requests `auth`).

        Secrets are read from the environment on every call. HMAC signs `timestamp.body` or the body
        alone. AuthError when a variable is unset or the secret is not valid in a header.
        """
        cfg = self.config
        if missing_env(cfg.auth_env_names()):
            raise errors.AuthError("destination_secret_missing")
        if cfg.auth_mode == "none":
            return {}, None
        if cfg.auth_mode == "oauth":
            return self._bearer.headers(), None
        secret = os.environ[cfg.secret_env]
        if cfg.auth_mode == "basic":
            return {}, (os.environ[cfg.username_env], secret)
        if cfg.auth_mode == "hmac":
            timestamp = str(int(time.time()))
            content = body or b""
            signed = timestamp.encode() + b"." + content if cfg.hmac_template == "timestamp.body" else content
            digest = hmac.new(secret.encode(), signed, cfg.hmac_algorithm).hexdigest()
            headers = {
                cfg.hmac_header: f"t={timestamp},v1={digest}" if cfg.hmac_template == "timestamp.body" else digest
            }
            if cfg.hmac_timestamp_header:
                headers[cfg.hmac_timestamp_header] = timestamp
            return headers, None
        if not valid_token(secret) and not (
            cfg.auth_mode == "api_key" and safe_text(secret, 4096) and secret == secret.strip()
        ):
            raise errors.AuthError("destination_credential_invalid")
        if cfg.auth_mode == "bearer":
            return bearer_headers(secret), None
        return {cfg.api_key_header: cfg.api_key_prefix + secret}, None

    def refresh_after_401(self, retried):
        """After a 401 with OAuth, drop the token; True when the request should be tried once more.

        Other modes return False: a refused static credential is not retried.
        """
        if self.config.auth_mode != "oauth":
            return False
        self._bearer.invalidate()
        return not retried

    def _exchange(self):
        cfg = self.config
        url = validate_origin(cfg.token_url)
        data, auth = oauth_request(
            os.environ[cfg.username_env],
            os.environ[cfg.secret_env],
            cfg.oauth_client_auth,
            scope=cfg.oauth_scope,
            audience=cfg.oauth_audience,
        )
        try:
            payload = self._token_send(url, headers={"Accept": "application/json"}, auth=auth, data=data)
        except errors.PermanentError:
            raise errors.AuthError("destination_token_refused") from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not valid_token(token):
            raise errors.AuthError("invalid_destination_token")
        lifetime = payload.get("expires_in", 60)
        if type(lifetime) is not int or lifetime <= 0:
            lifetime = 60
        return token, min(lifetime, 3600) - min(lifetime // 2, 30)


def env_status(names):
    """(name, `set` or `not set`) for each valid variable name; the value itself is never read out."""
    return [
        (name, "set" if os.environ.get(name) else "not set")
        for name in names
        if isinstance(name, str) and ENV_NAME.fullmatch(name)
    ]
