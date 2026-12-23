"""Admin login lockout (System Design Document, section 13.1).

Operators can cancel work, resolve uncertain operations and clear the circuit, so guessing their
passwords must be slow. After PRIMERO_ADMIN_LOCKOUT_FAILURES failed logins for one user name inside
PRIMERO_ADMIN_LOCKOUT_MINUTES, that user name is refused for the rest of the window, even with the right
password. Counters live in the shared cache (Redis in a deployment), so every web process agrees and
nothing is written to the database. A successful login clears the user's counter. A per-address counter
with a threshold three times higher stops one source from cycling through many user names without
locking a shared office address too eagerly.

Deliberately small instead of django-axes: no extra dependency or tables to patch, and the failed attempt is
already audited and alerted by `primero.security`. Eviction of the cache key by Redis only shortens a lock.
"""

import contextlib
import hashlib

from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache
from django.dispatch import receiver

IP_FACTOR = 3


def _key(kind: str, value: str) -> str:
    return f"adminlock:{kind}:{hashlib.sha256(value.strip().lower().encode()).hexdigest()[:24]}"


def _limits() -> tuple[int, int]:
    cfg = settings.PRIMERO
    return cfg["ADMIN_LOCKOUT_FAILURES"], cfg["ADMIN_LOCKOUT_MINUTES"] * 60


def request_ip(request) -> str:
    """Client address of the request (`client_ip`), or an empty string without a request."""
    from primero.api.authentication import client_ip

    return client_ip(request) if request is not None else ""


def is_locked(username: str, ip: str = "") -> bool:
    """True when the user name has reached the failed-login limit, or the address three times that limit.

    A cache outage answers False, so it never locks everyone out.
    """
    limit, _ = _limits()
    if limit <= 0:
        return False
    try:
        if username and (cache.get(_key("user", username)) or 0) >= limit:
            return True
        return bool(ip) and (cache.get(_key("ip", ip)) or 0) >= limit * IP_FACTOR
    except Exception:  # a cache outage must not lock everyone out
        return False


def note_failure(username: str, ip: str = "") -> None:
    """Count a failed login against the user name and the address for the lockout window; best effort."""
    limit, window = _limits()
    if limit <= 0:
        return
    for kind, value in (("user", username), ("ip", ip)):
        if not value:
            continue
        try:
            cache.add(_key(kind, value), 0, timeout=window)
            cache.incr(_key(kind, value))
        except Exception:
            pass


class LockoutBackend(ModelBackend):
    """ModelBackend that refuses a locked user name before any password work."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        name = username if username is not None else kwargs.get("email")
        if is_locked(str(name or ""), request_ip(request)):
            return None
        return super().authenticate(request, username=username, password=password, **kwargs)


@receiver(user_logged_in)
def clear_on_success(sender, user, request=None, **kwargs):
    """Reset the failed-login counter after a successful login.

    Best effort: a cache outage must never turn a successful login into an error.
    """
    with contextlib.suppress(Exception):
        cache.delete(_key("user", user.get_username()))
