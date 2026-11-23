"""HTTP transport for Primero: TLS policy, timeouts and error classification.

No automatic retries at this layer; retries are owned by the worker (section 10.4).
Request and response bodies are never logged.
"""

import logging
import ssl
import time
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import NameResolutionError, NewConnectionError

from . import errors

log = logging.getLogger("primero.client")

USER_AGENT = "openchs-primero-gateway/0.1"
IDEMPOTENT_METHODS = {"GET", "HEAD"}


@dataclass(frozen=True)
class HttpConfig:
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
    def __init__(self, config: HttpConfig, session: requests.Session | None = None):
        self.config = config
        self.base_url = config.base_url.rstrip("/") + "/"
        self.session = session or requests.Session()
        self.session.mount("https://", _Tls12Adapter(max_retries=0))
        self.session.mount("http://", HTTPAdapter(max_retries=0))
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

    def request(self, method, path, *, token=None, json=None, params=None) -> requests.Response:
        """Send one request. Returns the response for 2xx; raises a PrimeroError otherwise."""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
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
        raise classify_response(response, method)


def classify_exception(exc: requests.RequestException, method: str) -> errors.PrimeroError:
    """Decide whether the request could have reached Primero."""
    name = type(exc).__name__
    if isinstance(exc, (requests.ConnectTimeout, requests.exceptions.SSLError)):
        return errors.ConnectFailed(name)
    if isinstance(exc, requests.ConnectionError) and _never_connected(exc):
        return errors.ConnectFailed(name)
    if method in IDEMPOTENT_METHODS:
        return errors.ServerUnavailable(name)
    return errors.UncertainError(name)


def classify_response(response: requests.Response, method: str) -> errors.PrimeroError:
    status = response.status_code
    code, field = _error_details(response)
    kwargs = {"http_status": status, "code": code, "field": field}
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
        return errors.RateLimited("rate_limited", retry_after=_retry_after(response), **kwargs)
    if status in (502, 503, 504):
        return errors.ServerUnavailable("unavailable", **kwargs)
    if status >= 500:
        if method in IDEMPOTENT_METHODS:
            return errors.ServerUnavailable("server_error", **kwargs)
        return errors.UncertainError("server_error", **kwargs)
    return errors.BadRequest("bad_request", **kwargs)


def _never_connected(exc: BaseException) -> bool:
    """True if the failure happened while opening the connection (nothing was sent)."""
    pending, seen = [exc], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (NewConnectionError, NameResolutionError, ConnectionRefusedError)):
            return True
        pending += [current.__cause__, current.__context__, getattr(current, "reason", None)]
        pending += [arg for arg in getattr(current, "args", ()) if isinstance(arg, BaseException)]
    return False


def _error_details(response: requests.Response) -> tuple[str | None, str | None]:
    """Keep only Primero's error code and field name; drop the message."""
    try:
        first = (response.json().get("errors") or [{}])[0]
    except (ValueError, AttributeError, IndexError):
        return None, None
    code = first.get("code")
    detail = first.get("detail")
    return (str(code)[:64] if code is not None else None, str(detail)[:120] if detail else None)


def _retry_after(response: requests.Response) -> int | None:
    value = response.headers.get("Retry-After", "")
    return int(value) if value.isdigit() else None


def _path_template(path: str) -> str:
    """Log the shape of the path, not identifiers."""
    parts = path.strip("/").split("/")
    return "/".join("{id}" if len(p) >= 32 else p for p in parts)
