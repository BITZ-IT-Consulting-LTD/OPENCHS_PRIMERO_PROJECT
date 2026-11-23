"""JWT token provider for the gateway's Primero integration account (#37).

The token is held in process memory only and is never persisted or logged.
"""

import base64
import json
import threading
import time
from dataclasses import dataclass

from . import errors
from .http import PrimeroHttp

DEFAULT_LIFETIME_SECONDS = 3600


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str

    def __repr__(self):
        return f"Credentials(username={self.username!r}, password=***)"


class TokenProvider:
    def __init__(self, http: PrimeroHttp, credentials: Credentials, renew_margin_seconds: int = 600):
        self._http = http
        self._credentials = credentials
        self._margin = renew_margin_seconds
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0

    def get(self) -> str:
        """Return a valid token, logging in again when less than the margin remains."""
        with self._lock:
            if self._token is None or time.time() >= self._expires_at - self._margin:
                self._login()
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = None
            self._expires_at = 0.0

    def logout(self) -> None:
        with self._lock:
            token, self._token, self._expires_at = self._token, None, 0.0
        if token:
            try:
                self._http.request("DELETE", "tokens", token=token)
            except errors.PrimeroError:
                pass  # best effort on shutdown; the token expires on its own

    def _login(self) -> None:
        body = {"user": {"user_name": self._credentials.username, "password": self._credentials.password}}
        try:
            response = self._http.request("POST", "tokens", json=body)
        except (errors.AuthError, errors.Unprocessable, errors.Forbidden) as exc:
            raise errors.AuthError("login_refused", http_status=exc.http_status) from None

        token = _token_from(response)
        if not token:
            raise errors.AuthError("login_response_without_token", http_status=response.status_code)
        self._token = token
        self._expires_at = _expiry_of(token) or time.time() + DEFAULT_LIFETIME_SECONDS


def _token_from(response) -> str | None:
    """Primero v2 returns the JWT in the Authorization header; some versions also put it in the body."""
    header = response.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[7:].strip() or None
    try:
        return response.json().get("token") or None
    except (ValueError, AttributeError):
        return None


def _expiry_of(token: str) -> float | None:
    """Read `exp` from the JWT payload without verifying it (Primero verifies its own tokens)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return None
