"""Failed-authentication auditing and incident detection (System Design Document, section 13.1; DSR-10).

`record_client_auth_failure` is called by the API authentication. Admin login failures
arrive through Django's `user_login_failed` signal. Both write an audit event with a client
id prefix or a user name only (never a key, a password or an address) and count failures in the
shared cache (in-process when the cache is down); at the threshold an alert opens. Audit rows are
aggregated and capped per window, and a source with too many failures gets 429, so an
unauthenticated caller cannot grow the audit table or the chain lock queue without bound.
"""

import hashlib
import logging
import threading
import time
from datetime import UTC, datetime

from django.conf import settings
from django.contrib.auth.signals import user_login_failed
from django.core.cache import cache
from django.dispatch import receiver
from django.utils import timezone

from primero.alerts import raise_alert
from primero.audit.writer import record
from primero.observability.metrics import count_auth_failure

log = logging.getLogger("primero.security")

AUDIT_ROWS_PER_WINDOW = 6  # audit rows per event type and window, whoever the sources are
SOURCE_LIMIT_PER_MINUTE = 30  # failed authentications per source address and minute before 429
ALERT_KEY = "client_auth_failures"
ADMIN_ALERT_KEY = "admin_login_failures"

_local: dict[str, tuple[int, float]] = {}
_local_lock = threading.Lock()
_last_cache_warning = [0.0]


def _local_incr(key: str, seconds: int) -> int:
    """In-process counter used while the shared cache is unavailable (fail closed, not open)."""
    now = time.monotonic()
    with _local_lock:
        if len(_local) > 10_000:
            _local.clear()
        count, expires = _local.get(key, (0, 0.0))
        if expires <= now:
            count, expires = 0, now + seconds
        _local[key] = (count + 1, expires)
        return count + 1


def _count(name: str, seconds: int) -> int:
    key = f"authfail:{name}"
    try:
        cache.add(key, 0, timeout=seconds)
        return cache.incr(key)
    except Exception:  # the cache must never break authentication, nor lift the audit cap
        if time.monotonic() - _last_cache_warning[0] > 60:
            _last_cache_warning[0] = time.monotonic()
            log.warning("authentication-failure counters are using the in-process fallback (cache unavailable)")
        return _local_incr(key, seconds)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _is_milestone(n: int) -> bool:
    """1, 10, 100, 1000 ...: a source writes a few audit rows per window, each with its running count."""
    while n % 10 == 0 and n > 1:
        n //= 10
    return n == 1


def _note_failure(event_type: str, actor_type: str, actor_id: str, data: dict, alert_key: str, kind: str) -> None:
    """Count the failure; write a bounded number of audit rows: per source and window only at 1, 10, 100 ...
    failures (each row carries the running count), and at most AUDIT_ROWS_PER_WINDOW rows per event type."""
    cfg = settings.PRIMERO
    count_auth_failure("admin" if actor_type == "operator" else "client")
    window = cfg["AUTH_FAIL_WINDOW_MINUTES"] * 60
    # Fixed windows aligned to the epoch: simple, shared between processes, good enough to detect bursts.
    now = timezone.now().timestamp()
    bucket = int(now // window)
    try:
        n = _count(f"src:{event_type}:{_digest(actor_id)}:{bucket}", window * 2)
        if _is_milestone(n) and _count(f"rows:{event_type}:{bucket}", window * 2) <= AUDIT_ROWS_PER_WINDOW:
            start = datetime.fromtimestamp(bucket * window, tz=UTC).isoformat()
            record(event_type, actor_type, actor_id, data={**data, "count": n, "window_start": start})
        if _count(f"{alert_key}:{bucket}", window * 2) >= cfg["AUTH_FAIL_ALERT_THRESHOLD"]:
            raise_alert(kind, alert_key)
    except Exception as exc:  # never let incident detection turn a 401 into a 500
        log.error("could not record authentication failure (%s)", type(exc).__name__)


def source_limited(source: str | None) -> bool:
    """Count a failed authentication from `source` (an address, hashed in the counter key, never stored).
    True once the source exceeds SOURCE_LIMIT_PER_MINUTE failures in the minute: the caller answers 429."""
    if not source:
        return False
    minute = int(timezone.now().timestamp() // 60)
    return _count(f"ip:{_digest(source)}:{minute}", 120) > SOURCE_LIMIT_PER_MINUTE


def record_client_auth_failure(prefix: str | None, reason: str, source: str | None = None) -> bool:
    """`prefix`: the first characters of the presented client key id, if it had the right shape.
    Returns True when the source is over its failure limit (nothing is audited then; the caller sends 429)."""
    limited = source_limited(source)
    if limited:
        count_auth_failure("client")
        return True
    _note_failure(
        "auth_failed",
        "client",
        (prefix or "unknown")[:8],
        {"client_prefix": (prefix or "")[:8], "reason_code": reason},
        ALERT_KEY,
        "auth_failures",
    )
    return False


@receiver(user_login_failed)
def admin_login_failed(sender, credentials=None, request=None, **kwargs):
    """Audit and count a failed admin login, and add it to the lockout counters (`admin_lockout`)."""
    from primero import admin_lockout

    username = str((credentials or {}).get("username", ""))[:150] or "unknown"
    ip = admin_lockout.request_ip(request)
    reason = "locked_out" if admin_lockout.is_locked(username, ip) else "bad_credentials"
    admin_lockout.note_failure(username, ip)
    _note_failure("admin_login_failed", "operator", username, {"reason_code": reason}, ADMIN_ALERT_KEY, "admin_login")
