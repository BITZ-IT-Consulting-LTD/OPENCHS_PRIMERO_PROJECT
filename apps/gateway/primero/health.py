"""Liveness and readiness summaries for `/api/primero/v1/health` and `primero_check`.

Reports states only (ok, stale, unavailable): never case data or configuration values.
"""

import ipaddress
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


def health_status(live: bool = False):
    """Readiness summary. Contains no case data and no configuration values.

    Ready means: database reachable, mapping active and valid, secrets configured and at
    least one worker heartbeat fresh. `live=True` checks the database only (for the
    container healthcheck, so a stopped worker does not restart the web process).
    """
    checks = {}
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        checks["database"] = "ok"
    except Exception:  # health must report, never raise
        checks["database"] = "unavailable"
        return False, checks
    if live:
        return True, checks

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
    ready = checks["database"] == "ok" and mapping_ok and secrets_ok and checks["worker"] == "ok"
    return ready, checks


def detail_allowed(request) -> bool:
    """Detail goes to an authenticated client or to the internal network; everyone else gets {status}."""
    from rest_framework import exceptions

    from primero.api.authentication import ClientKeyAuthentication, client_ip

    try:
        address = ipaddress.ip_address(client_ip(request))
    except ValueError:
        address = None
    if address is not None:
        for net in settings.PRIMERO["HEALTH_DETAIL_NETWORKS"]:
            try:
                if address in ipaddress.ip_network(net, strict=False):
                    return True
            except ValueError:
                continue
    if request.headers.get("Authorization"):
        try:
            return ClientKeyAuthentication().authenticate(request) is not None
        except exceptions.APIException:
            return False
    return False


def _secrets_configured() -> bool:
    """Payload keys and the UUID namespace parse. Reports a yes/no only, never the values."""
    try:
        cipher()
        uuid_namespace()
    except ImproperlyConfigured:
        return False
    return True
