"""Authentication to the gateway's Primero integration account (System Design Document, section 7).

Primero v2.16 has no token issuing of its own. What exists upstream:

- native mode, `basic` (default): HTTP Basic on every request. Stateless, skips CSRF
  and needs no token lifecycle. `session` is the alternative: a cookie from
  `POST /tokens` (the body carries no token). Upstream enforces CSRF on cookie sessions
  (double submit: the `CSRF-TOKEN` cookie echoed in `X-CSRF-Token`), so this mode does too.
- identity-provider mode, `idp`: Primero only validates a Bearer token issued by the
  identity provider. The gateway sends the token and obtains it from the provider itself.

Rules that hold in every mode:

- `DELETE /tokens` is never called: Primero then expires all other sessions of the same
  user, which would log out every other gateway process.
- Primero locks an account for 30 minutes after 6 failed logins, so a refusal pauses all
  sending from this process for `pause_seconds` (the circuit breaker holds the same pause
  across processes). A refused credential is never retried in a loop.
- Secrets are held in memory only and never logged.
"""

import base64
import threading
import time
from dataclasses import dataclass
from urllib.parse import unquote

import requests

from primero.connectors import errors

DEFAULT_PAUSE_SECONDS = 1800
DEFAULT_TOKEN_LIFETIME = 300
CSRF_COOKIE = "CSRF-TOKEN"
CSRF_HEADER = "X-CSRF-Token"


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str

    def __repr__(self):
        return f"Credentials(username={self.username!r}, password=***)"


class Authenticator:
    """Supplies request headers; owns the pause after a refusal."""

    #: True when a 401 may mean "session or token expired", so one fresh login is worth trying.
    relogin_on_401 = False

    def __init__(self, pause_seconds: float = DEFAULT_PAUSE_SECONDS):
        self._pause_seconds = pause_seconds
        self._paused_until = 0.0
        self._lock = threading.RLock()

    def headers(self) -> dict:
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
        raw = f"{credentials.username}:{credentials.password}".encode()
        self._header = "Basic " + base64.b64encode(raw).decode()

    def headers(self) -> dict:
        self._check_paused()
        return {"Authorization": self._header}


class SessionAuth(Authenticator):
    """Native Primero: a session cookie from `POST /tokens`, kept in the HTTP session's jar.

    CSRF (upstream `ApplicationApiController`, `CsrfProtection`): every API request that is not
    Basic or IdP answers with a `CSRF-TOKEN` cookie, and every non-GET request must echo it in
    `X-CSRF-Token`, login included. Devise discards the session's token on login, so the cookie
    held from before the login is stale: a public `GET /primero` before and after the login
    fetches a valid one. A server running with `PRIMERO_USE_CSRF_PROTECTION=false` sets no
    cookie; then no header is sent.
    """

    relogin_on_401 = True

    def __init__(self, http, credentials: Credentials, pause_seconds: float = DEFAULT_PAUSE_SECONDS):
        super().__init__(pause_seconds)
        self._http = http
        self._credentials = credentials
        self._logged_in = False

    def headers(self) -> dict:
        with self._lock:
            self._check_paused()
            if not self._logged_in:
                self._login()
            return self._csrf_headers()

    def invalidate(self) -> None:
        with self._lock:
            self._logged_in = False
            self._http.session.cookies.clear()

    def _csrf_headers(self) -> dict:
        token = None
        for cookie in self._http.session.cookies:
            if cookie.name == CSRF_COOKIE:
                token = unquote(cookie.value or "")
        return {CSRF_HEADER: token} if token else {}

    def _login(self) -> None:
        body = {"user": {"user_name": self._credentials.username, "password": self._credentials.password}}
        self._http.request("GET", "primero")  # public; starts the session and sets the CSRF cookie
        try:
            self._http.request("POST", "tokens", json=body, headers=self._csrf_headers())
        except (errors.AuthError, errors.Unprocessable, errors.Forbidden) as exc:
            raise self._refused("login_refused", exc.http_status) from None
        self._http.request("GET", "primero")  # the login discarded the session's CSRF token: get a new one
        self._logged_in = True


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
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    ):
        super().__init__(pause_seconds)
        self._static = static_token
        self._url, self._id, self._secret, self._scope = token_url, client_id, client_secret, scope
        self._verify = verify
        self._margin = renew_margin
        self._token: str | None = static_token or None
        self._expires_at = float("inf") if static_token else 0.0
        self.relogin_on_401 = bool(token_url) and not static_token

    def headers(self) -> dict:
        with self._lock:
            self._check_paused()
            if self._token is None or time.time() >= self._expires_at - self._margin:
                self._fetch()
            return {"Authorization": f"Bearer {self._token}"}

    def invalidate(self) -> None:
        with self._lock:
            if not self._static:
                self._token, self._expires_at = None, 0.0

    def _fetch(self) -> None:
        if not self._url:
            raise self._refused("idp_not_configured")
        data = {"grant_type": "client_credentials", "client_id": self._id, "client_secret": self._secret}
        if self._scope:
            data["scope"] = self._scope
        try:
            response = requests.post(self._url, data=data, timeout=(5, 30), verify=self._verify)
            payload = response.json() if response.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            raise errors.ConnectFailed("idp_unreachable") from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not token:
            raise self._refused("idp_token_refused", response.status_code)
        self._token = token
        self._expires_at = time.time() + float(payload.get("expires_in") or DEFAULT_TOKEN_LIFETIME)


def build_authenticator(http, conf: dict) -> Authenticator:
    """Choose the authenticator from `PRIMERO_AUTH_MODE` (settings.PRIMERO)."""
    mode = (conf.get("AUTH_MODE") or "basic").lower()
    pause = conf.get("AUTH_PAUSE_SECONDS", DEFAULT_PAUSE_SECONDS)
    credentials = Credentials(conf.get("USERNAME", ""), conf.get("PASSWORD", ""))
    if mode == "basic":
        return BasicAuth(credentials, pause)
    if mode == "session":
        return SessionAuth(http, credentials, pause)
    if mode == "idp":
        return BearerAuth(
            static_token=conf.get("BEARER_TOKEN", ""),
            token_url=conf.get("IDP_TOKEN_URL", ""),
            client_id=conf.get("IDP_CLIENT_ID", ""),
            client_secret=conf.get("IDP_CLIENT_SECRET", ""),
            scope=conf.get("IDP_SCOPE", ""),
            verify=conf.get("CA_BUNDLE", True),
            pause_seconds=pause,
        )
    raise ValueError(f"PRIMERO_AUTH_MODE must be basic, session or idp, not {mode!r}")
