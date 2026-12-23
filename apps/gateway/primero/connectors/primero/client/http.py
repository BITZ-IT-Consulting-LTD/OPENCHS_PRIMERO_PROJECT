"""HTTP transport for Primero: TLS policy, timeouts and error classification.

No automatic retries at this layer; retries are owned by the worker (section 10.4).
Request and response bodies are never logged.
"""

import base64
import binascii
import contextlib
import logging
import ssl
import time
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError, NameResolutionError, NewConnectionError

from primero.connectors import errors

log = logging.getLogger("primero.client")

USER_AGENT = "openchs-primero-gateway/0.1"
IDEMPOTENT_METHODS = {"GET", "HEAD"}


@dataclass(frozen=True)
class HttpConfig:
    """Base URL, TLS verification (True or a CA bundle path) and timeouts of one Primero instance."""

    base_url: str
    verify: bool | str = True
    connect_timeout: float = 5
    read_timeout: float = 30


class _Tls12Adapter(HTTPAdapter):
    """HTTPS adapter that refuses anything older than TLS 1.2."""

    def init_poolmanager(self, *args, **kwargs):
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)


class PrimeroHttp:
    """Requests session for one Primero instance: TLS 1.2 or newer, no HTTP-level retries, no redirects."""

    def __init__(self, config: HttpConfig, session: requests.Session | None = None):
        self.config = config
        self.base_url = config.base_url.rstrip("/") + "/"
        self.session = session or requests.Session()
        self.session.mount("https://", _Tls12Adapter(max_retries=0))
        self.session.mount("http://", HTTPAdapter(max_retries=0))
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

    def request(self, method, path, *, headers=None, json=None, params=None) -> requests.Response:
        """Send one request. Returns the response for 2xx; raises a ConnectorError otherwise.

        `headers` carries the credentials (built by the authenticator); they are never logged.
        """
        headers = dict(headers or {})
        started = time.monotonic()
        try:
            response = self.session.request(
                method,
                self.base_url + path.lstrip("/"),
                json=json,
                params=params,
                headers=headers,
                timeout=(self.config.connect_timeout, self.config.read_timeout),
                verify=self.config.verify,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise classify_exception(exc, method) from None

        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("primero %s %s -> %s in %sms", method, _path_template(path), response.status_code, elapsed_ms)
        if 200 <= response.status_code < 300:
            return response
        sensitive = _request_credentials(headers, self.session.cookies, json if path == "tokens" else None)
        raise classify_response(response, method, sensitive=sensitive)


def _request_credentials(headers, cookies, login):
    values = [cookie.value for cookie in cookies]
    values.append(headers.get("X-CSRF-Token"))
    auth = headers.get("Authorization", "")
    scheme, _, credential = auth.partition(" ")
    values.extend((auth, credential))
    if scheme == "Basic":
        with contextlib.suppress(UnicodeError, binascii.Error):
            values.extend(base64.b64decode(credential, validate=True).decode().split(":", 1))
    if isinstance(login, dict):
        user = login.get("user", {})
        values.extend((user.get("user_name"), user.get("password")))
    return [value for value in values if value]


def classify_exception(exc: requests.RequestException, method: str) -> errors.ConnectorError:
    """Decide whether the request could have reached Primero.

    Only a failure while opening the connection proves nothing was sent. A timeout or a
    reset after that point on a write is uncertain. Both count toward the circuit breaker.
    """
    name = type(exc).__name__
    if isinstance(exc, requests.ConnectTimeout) or _connect_stage(exc):
        return errors.ConnectFailed(name)
    if method in IDEMPOTENT_METHODS:
        return errors.ServerUnavailable(name)
    return errors.UncertainError(name, circuit_signal=True)


def classify_response(response: requests.Response, method: str, *, sensitive=()) -> errors.ConnectorError:
    """Turn a non-2xx answer into a ConnectorError (section 7.3).

    A 5xx on a write is uncertain, because it may have been applied; on a read it is retryable. Only
    502-504 count toward the circuit breaker. Error details that contain a credential from the request
    are dropped rather than kept as `code` or `field`.
    """
    status = response.status_code
    code, field = _error_details(response, sensitive=sensitive)
    kwargs = {"http_status": status, "code": code, "field": field, "retry_after": _retry_after(response)}
    if status == 401:
        return errors.AuthError("unauthorized", **kwargs)
    if status == 403:
        return errors.Forbidden("forbidden", **kwargs)
    if status == 404:
        return errors.NotFound("not_found", **kwargs)
    if status == 409:
        return errors.ConflictError("conflict", **kwargs)
    if status == 422:
        return errors.Unprocessable("unprocessable", **kwargs)
    if status == 429:
        return errors.RateLimited("rate_limited", **kwargs)
    if status >= 500:
        signal = status in (502, 503, 504)  # a plain 500 is usually one bad payload, not an outage
        if method in IDEMPOTENT_METHODS:
            return errors.ServerUnavailable(
                "unavailable" if signal else "server_error", circuit_signal=signal, **kwargs
            )
        # A write may have been applied before the proxy or Primero failed: never resend blindly.
        return errors.UncertainError("server_error", circuit_signal=signal, **kwargs)
    return errors.BadRequest("bad_request", **kwargs)


def _connect_stage(exc: BaseException) -> bool:
    """True if the failure happened while opening the connection (nothing was sent).

    With retries off, urllib3 raises MaxRetryError only for connect-stage failures
    (including a TLS handshake that fails); read errors are raised as they are.
    """
    pending, seen = [exc], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (NewConnectionError, NameResolutionError, ConnectionRefusedError, MaxRetryError)):
            return True
        pending += [current.__cause__, current.__context__, getattr(current, "reason", None)]
        pending += [arg for arg in getattr(current, "args", ()) if isinstance(arg, BaseException)]
    return False


def _error_details(response: requests.Response, *, sensitive=()) -> tuple[str | None, str | None]:
    """Read Primero's error body `{errors: [{status, resource, detail?, message}]}`.

    Returns the status Primero reports and the field(s): for a 422 `detail` is a list of
    JSON pointers (`/sex`), for other validation errors a field name. `message` is dropped
    because it may echo submitted values. Primero never sends a `code` key.
    """
    try:
        first = (response.json().get("errors") or [{}])[0]
        status, detail = first.get("status"), first.get("detail")
    except (ValueError, AttributeError, IndexError, TypeError):
        return None, None

    def safe(value, limit):
        if value is None:
            return None
        text = str(value)
        if any(secret == text or (len(secret) >= 4 and secret in text) for secret in sensitive):
            return None
        return text[:limit] or None

    if isinstance(detail, (list, tuple)):
        detail = ",".join(value for item in detail[:10] if (value := safe(item, 60)))
    return safe(status, 64), safe(detail, 120)


def _retry_after(response: requests.Response) -> int | None:
    value = response.headers.get("Retry-After", "").strip()
    return int(value) if value.isascii() and value.isdecimal() else None


def _path_template(path: str) -> str:
    """Log the shape of the path, not identifiers."""
    parts = path.strip("/").split("/")
    return "/".join("{id}" if len(p) >= 32 else p for p in parts)
