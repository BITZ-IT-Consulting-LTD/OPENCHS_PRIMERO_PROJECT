"""Primero-specific session login and selection of shared authenticators."""

from urllib.parse import unquote

from gateway.secret_store import read_optional
from primero.connectors import errors
from primero.connectors.auth import (
    DEFAULT_PAUSE_SECONDS,
    DEFAULT_REFRESH_SECONDS,
    Authenticator,
    BasicAuth,
    BearerAuth,
    Credentials,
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

    def __init__(self, http, credentials: Credentials, pause_seconds: float = DEFAULT_PAUSE_SECONDS, **source):
        super().__init__(pause_seconds, **source)
        self._http = http
        self._credentials: Credentials | None = credentials
        self._logged_in = False

    def headers(self) -> dict:
        """The CSRF header for the current session, logging in first if needed. AuthError while paused."""
        with self._lock:
            self.reload_credentials()
            self._check_paused()
            if self._credentials is None:
                raise errors.AuthError("secret_unavailable")
            if not self._logged_in:
                self._login()
            return self._csrf_headers()

    def invalidate(self) -> None:
        with self._lock:
            self._logged_in = False
            self._http.session.cookies.clear()

    def _apply(self, values):
        values = values or {}
        user, password = values.get("USERNAME", ""), values.get("PASSWORD", "")
        credentials = Credentials(user, password) if user and password else None
        if credentials == self._credentials:
            return False
        self._credentials = credentials
        self.invalidate()  # a session belongs to the old credentials
        return True

    def _csrf_headers(self) -> dict:
        token = None
        for cookie in self._http.session.cookies:
            if cookie.name == CSRF_COOKIE:
                token = unquote(cookie.value or "")
        return {CSRF_HEADER: token} if token else {}

    def _login(self, retried: bool = False) -> None:
        """Log in. A refused login re-reads the credentials once: a changed password is tried at once."""
        if self._credentials is None:
            raise errors.AuthError("secret_unavailable")
        body = {"user": {"user_name": self._credentials.username, "password": self._credentials.password}}
        self._http.request("GET", "primero")  # public; starts the session and sets the CSRF cookie
        try:
            self._http.request("POST", "tokens", json=body, headers=self._csrf_headers())
        except (errors.AuthError, errors.Unprocessable, errors.Forbidden) as exc:
            if not retried and self.reload_credentials(force=True):
                self._login(retried=True)
                return
            raise self._refused("login_refused", exc.http_status) from None
        self._http.request("GET", "primero")  # the login discarded the session's CSRF token: get a new one
        self._logged_in = True


#: settings.PRIMERO key -> environment variable that can hold it as `NAME` or `NAME_FILE`.
SETTINGS_CREDENTIAL_VARIABLES = {
    "USERNAME": "PRIMERO_USERNAME",
    "PASSWORD": "PRIMERO_PASSWORD",
    "BEARER_TOKEN": "PRIMERO_BEARER_TOKEN",
    "IDP_CLIENT_ID": "PRIMERO_IDP_CLIENT_ID",
    "IDP_CLIENT_SECRET": "PRIMERO_IDP_CLIENT_SECRET",
}


def settings_credential_source(conf: dict):
    """A callable returning the current Primero credentials of the environment-configured instance.

    Each value is re-read from its `NAME` or `NAME_FILE` variable; a variable that has neither keeps the
    value from `conf` (so settings overridden in code still work). A file that is emptied gives "" (revoked).
    SecretError when a variable's source is in conflict or unreadable.
    """

    def source() -> dict:
        values = {}
        for key, name in SETTINGS_CREDENTIAL_VARIABLES.items():
            current = read_optional(name)
            values[key] = conf.get(key, "") if current is None else current
        return values

    return source


def build_authenticator(http, conf: dict) -> Authenticator:
    """Choose the authenticator from `PRIMERO_AUTH_MODE` (settings.PRIMERO).

    `CREDENTIAL_SOURCE` (a callable, see `Authenticator`) makes the credentials rotatable; they are
    re-read every `CREDENTIAL_REFRESH_SECONDS` and after a 401.
    """
    mode = (conf.get("AUTH_MODE") or "basic").lower()
    pause = conf.get("AUTH_PAUSE_SECONDS", DEFAULT_PAUSE_SECONDS)
    credentials = Credentials(conf.get("USERNAME", ""), conf.get("PASSWORD", ""))
    rotation = {
        "source": conf.get("CREDENTIAL_SOURCE"),
        "refresh_seconds": conf.get("CREDENTIAL_REFRESH_SECONDS", DEFAULT_REFRESH_SECONDS),
    }
    if mode == "basic":
        return BasicAuth(credentials, pause, **rotation)
    if mode == "session":
        return SessionAuth(http, credentials, pause, **rotation)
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
            **rotation,
        )
    raise ValueError(f"PRIMERO_AUTH_MODE must be basic, session or idp, not {mode!r}")
