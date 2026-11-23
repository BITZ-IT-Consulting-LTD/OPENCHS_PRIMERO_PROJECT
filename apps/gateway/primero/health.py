from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.utils import timezone

from .crypto.payload import cipher
from .identifiers import uuid_namespace
from .mapping.config import mapping_ready
from .mapping.drift import last_result
from .models import GatewayState, WorkerHeartbeat


def health_status():
    """Readiness summary. Contains no case data and no configuration values."""
    checks = {}
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        checks["database"] = "ok"
    except Exception:  # health must report, never raise
        checks["database"] = "unavailable"
        return False, checks

    stale = timezone.now() - timedelta(seconds=settings.PRIMERO["HEARTBEAT_STALE_SECONDS"])
    checks["worker"] = "ok" if WorkerHeartbeat.objects.filter(last_seen_at__gte=stale).exists() else "stale"

    circuit = GatewayState.objects.filter(key="circuit").first()
    checks["circuit"] = (circuit.value.get("state") if circuit else None) or "closed"

    checks["primero_configured"] = bool(settings.PRIMERO["BASE_URL"] and settings.PRIMERO["USERNAME"])
    mapping_ok, _ = mapping_ready()
    checks["mapping"] = "ok" if mapping_ok else "invalid"
    drift = last_result()
    checks["drift"] = "not_checked" if drift is None else ("ok" if drift.get("ok") else "blocked")
    secrets_ok = _secrets_configured()
    checks["secrets"] = "ok" if secrets_ok else "invalid"
    ready = checks["database"] == "ok" and mapping_ok and secrets_ok
    return ready, checks


def _secrets_configured() -> bool:
    """Payload keys and the UUID namespace parse. Reports a yes/no only, never the values."""
    try:
        cipher()
        uuid_namespace()
    except ImproperlyConfigured:
        return False
    return True
