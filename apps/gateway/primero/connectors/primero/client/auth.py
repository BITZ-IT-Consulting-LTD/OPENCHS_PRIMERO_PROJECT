"""Primero-specific session login and selection of shared authenticators."""

import time as time
from urllib.parse import unquote

import requests as requests

from primero.connectors import errors
from primero.connectors.auth import (
    DEFAULT_PAUSE_SECONDS,
    Authenticator,
    BasicAuth,
    BearerAuth,
    Credentials,
)
from primero.connectors.auth import (
    DEFAULT_TOKEN_LIFETIME as DEFAULT_TOKEN_LIFETIME,
)

CSRF_COOKIE = "CSRF-TOKEN"
CSRF_HEADER = "X-CSRF-Token"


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
            post=conf.get("IDP_POST"),
            verify=conf.get("CA_BUNDLE", True),
            pause_seconds=pause,
        )
    raise ValueError(f"PRIMERO_AUTH_MODE must be basic, session or idp, not {mode!r}")
