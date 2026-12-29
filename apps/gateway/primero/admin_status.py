"""Read-only configuration status page, /admin/primero/status/ (System Design Document, section 12.4).

Shows whether the gateway is set up and healthy without exposing any secret: Tier 1
secrets appear only as "set" or "not set". The connection test logs in to Primero and
reads the form list; it reports success, error class and latency, never data. The
drift check compares the mapping with Primero's forms and lookups (section 8.4.5); a
passing run clears a drift block.
"""

import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Min, Q
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .admin import can_view, is_operator, status_badge
from .connectors.auth import env_status
from .connectors.errors import ConnectorError
from .connectors.primero.client.api import PrimeroClient
from .enums import PENDING_STATUSES, LinkageState, OperationStatus
from .health import health_status
from .mapping import activation, drift
from .mapping.config import get_mapping, mapping_ready
from .models import Alert, GatewayState, JobRun, Operation, Referral, WorkerHeartbeat

SECRET_SETTINGS = (
    "USERNAME",
    "PASSWORD",
    "BEARER_TOKEN",
    "IDP_CLIENT_ID",
    "IDP_CLIENT_SECRET",
    "PAYLOAD_KEYS",
    "UUID_NAMESPACE",
)
SHOWN_SETTINGS = (
    "BASE_URL",
    "CONNECT_TIMEOUT",
    "READ_TIMEOUT",
    "WORKER_BATCH",
    "WORKER_POLL_SECONDS",
    "LEASE_SECONDS",
    "CIRCUIT_THRESHOLD",
    "CIRCUIT_COOLDOWN_SECONDS",
    "API_THROTTLE",
    "DRIFT_CHECK_MINUTES",
    "RECONCILE_MODE",
    "MOCK_ENABLED",
)


@require_http_methods(["GET", "POST"])
def status_view(request):
    """Configuration status page (section 12.4); viewers may read it.

    Only operators may post the actions: the connection test and the drift check.
    """
    if not can_view(request.user):
        raise PermissionDenied
    if request.method == "POST" and not is_operator(request.user):
        raise PermissionDenied  # the connection test and drift run are actions, not views
    action = request.POST.get("action") if request.method == "POST" else None
    connection = _test_connection() if action == "test_connection" else None
    drift_error = _run_drift(request.user.get_username()) if action == "drift" else None
    ready, checks = health_status()
    context = {
        **admin.site.each_context(request),
        "title": "Gateway status",
        "ready": ready,
        "checks": checks,
        "mapping": _mapping_panel(),
        "settings_rows": _settings_rows(),
        "workers": _workers(),
        "queue": _queue(),
        "counts": dashboard_counts(),
        "circuit": (GatewayState.objects.filter(key="circuit").values_list("value", flat=True).first() or {}),
        "open_alerts": Alert.objects.filter(resolved_at__isnull=True).order_by("-opened_at"),
        "connection": connection,
        "drift": drift.last_result(),
        "drift_error": drift_error,
        "drift_job": JobRun.objects.filter(job_name=drift.JOB_NAME).first(),
        "drift_minutes": settings.PRIMERO["DRIFT_CHECK_MINUTES"],
    }
    return TemplateResponse(request, "admin/primero/status.html", context)


@require_http_methods(["GET"])
def mapping_view(request):
    """Read-only view of the active mapping, /admin/primero/mapping/ (sections 8.3, 12.4)."""
    if not can_view(request.user):
        raise PermissionDenied
    ok, error = mapping_ready()
    context = {
        **admin.site.each_context(request),
        "title": "Mapping",
        "ok": ok,
        "error": error,
        "file": Path(settings.PRIMERO["MAPPING_FILE"]).name,
        "drift": drift.last_result(),
        "activation": activation.active_pointer() if ok else None,
    }
    if ok:
        context.update(_mapping_detail(get_mapping(), context["drift"]))
    return TemplateResponse(request, "admin/primero/mapping.html", context)


def _approval(cfg) -> dict:
    """The approval block of the active mapping, without empty entries."""
    return {key: value for key, value in cfg.approval.items() if value}


def _mapping_detail(cfg, drift_result: dict | None) -> dict:
    # Findings are recorded as lookups/<table>/<code>; only trust them for this exact mapping.
    findings: dict[str, str] = {}
    current = bool(drift_result) and drift_result.get("mapping_hash") == cfg.hash
    if current:
        for item in [*drift_result.get("warnings", []), *drift_result.get("errors", [])]:
            findings[item["subject"]] = item["code"]
    sheets = getattr(cfg, "sheets", None) or {}
    tables, approved, unapproved = [], 0, 0
    for name, rows in cfg.lookups.items():
        listed = sheets.get(name) or [{"openchs_code": code, **row} for code, row in rows.items()]
        shown = []
        for row in listed:
            is_approved = bool(row.get("approved"))
            approved += is_approved
            unapproved += not is_approved
            code = str(row["openchs_code"])
            live = findings.get(f"lookups/{name}/{code}", "no finding") if current else "not checked"
            shown.append(
                {
                    "code": code,
                    "label": row.get("openchs_label", ""),
                    "primero_id": row.get("primero_id") or "",
                    "expected_label": row.get("expected_label") or "",
                    "approved": is_approved,
                    "live": live,
                    "live_bad": live not in ("no finding", "not checked"),
                }
            )
        tables.append({"name": name, "rows": shown})
    services = [
        {
            "code": code,
            "label": svc.get("label", ""),
            "service_type": svc.get("service_type", ""),
            "recipient": svc.get("transitioned_to") or "",
            "active": bool(svc.get("active")),
        }
        for code, svc in sorted(cfg.services.items())
    ]
    return {
        "version": cfg.version,
        "hash": cfg.hash[:12],
        "approval": _approval(cfg),
        "tables": tables,
        "approved_count": approved,
        "unapproved_count": unapproved,
        "services": services,
        "drift_current": current,
    }


def _mapping_panel() -> dict:
    ok, error = mapping_ready()
    pointer = activation.active_pointer() if ok else None
    panel = {"ok": ok, "error": error, "file": Path(settings.PRIMERO["MAPPING_FILE"]).name}
    if pointer:
        panel.update(
            activated_by=pointer.get("by"), approved_by=pointer.get("approved_by"), activated_at=pointer.get("at")
        )
    if ok:
        cfg = get_mapping()
        panel.update(
            version=cfg.version,
            hash=cfg.hash[:12],
            services=sorted(cfg.active_services()),
        )
    return panel


def _settings_rows() -> list[tuple[str, str]]:
    rows = [(name, str(settings.PRIMERO[name])) for name in SHOWN_SETTINGS]
    rows += [(name, "set" if settings.PRIMERO[name] else "not set") for name in SECRET_SETTINGS]
    rows += env_status(settings.PRIMERO[name] for name in ("CLIENT_CERT_ENV", "CLIENT_KEY_ENV"))
    return rows


def _workers() -> list[dict]:
    stale = timezone.now() - timedelta(seconds=settings.PRIMERO["HEARTBEAT_STALE_SECONDS"])
    return [
        {"worker": hb, "alive": hb.last_seen_at >= stale}
        for hb in WorkerHeartbeat.objects.order_by("-last_seen_at")[:10]
    ]


def _queue() -> dict:
    counts = dict(Operation.objects.values_list("status").annotate(n=Count("id")))
    oldest_due = Operation.objects.filter(status__in=PENDING_STATUSES).aggregate(at=Min("next_attempt_at"))["at"]
    return {
        "rows": [(status_badge(status), counts.get(status, 0)) for status in OperationStatus.values],
        "oldest_due": oldest_due,
    }


def _retry_budget() -> int | None:
    """Retries allowed per operation by the active mapping, or None when no valid mapping is active."""
    ok, _ = mapping_ready()
    return len(get_mapping().retry_intervals_minutes) if ok else None


def dashboard_counts() -> dict:
    """Headline counts for the status page (System Design Document, section 12.4). Metadata only.

    `queue_size` is every operation still to be delivered (queued, waiting to retry or being sent).
    `retries_exhausted` is the failed operations that used the whole retry budget of the mapping.
    `needs_attention` adds needs_action and unresolved; `reconciliation_backlog` is the unresolved ones,
    which wait for a read of Primero (or an operator in assisted mode) before anything is sent again.
    `links_missing` is referrals whose Primero case link is not confirmed: the linkage is unresolved,
    or the case exists but its display ID has not been read back yet. Two aggregate queries in all.
    """
    status = OperationStatus
    budget = _retry_budget()
    exhausted = Q(status=status.FAILED)
    if budget is not None:
        exhausted &= Q(retries_used__gte=budget)
    stuck_before = timezone.now() - timedelta(minutes=settings.PRIMERO["UNRESOLVED_STUCK_MINUTES"])
    ops = Operation.objects.aggregate(
        queued=Count("id", filter=Q(status__in=PENDING_STATUSES)),
        sending=Count("id", filter=Q(status=status.SENDING)),
        failed=Count("id", filter=Q(status=status.FAILED)),
        retries_exhausted=Count("id", filter=exhausted),
        needs_action=Count("id", filter=Q(status=status.NEEDS_ACTION)),
        unresolved=Count("id", filter=Q(status=status.UNRESOLVED)),
        unresolved_stuck=Count("id", filter=Q(status=status.UNRESOLVED, updated_at__lt=stuck_before)),
        oldest_unresolved=Min("updated_at", filter=Q(status=status.UNRESOLVED)),
    )
    refs = Referral.objects.aggregate(
        linkage_unresolved=Count("id", filter=Q(linkage_state=LinkageState.UNRESOLVED)),
        display_id_missing=Count(
            "id",
            filter=Q(linkage_state__in=(LinkageState.CASE_CREATED, LinkageState.REFERRED))
            & (Q(primero_case_display_id__isnull=True) | Q(primero_case_display_id="")),
        ),
    )
    return {
        "queue_size": ops["queued"] + ops["sending"],
        "queued": ops["queued"],
        "sending": ops["sending"],
        "failed": ops["failed"],
        "retries_exhausted": ops["retries_exhausted"],
        "needs_action": ops["needs_action"],
        "unresolved": ops["unresolved"],
        "needs_attention": ops["needs_action"] + ops["unresolved"],
        "reconciliation_backlog": ops["unresolved"],
        "reconciliation_stuck": ops["unresolved_stuck"],
        "oldest_unresolved": ops["oldest_unresolved"],
        "linkage_unresolved": refs["linkage_unresolved"],
        "display_id_missing": refs["display_id_missing"],
        "links_missing": refs["linkage_unresolved"] + refs["display_id_missing"],
    }


def _test_connection() -> dict:
    started = time.monotonic()
    try:
        forms = PrimeroClient.from_settings().get_forms()
        outcome = {"ok": True, "detail": f"Logged in and read {len(forms)} form definitions."}
    except ConnectorError as exc:
        outcome = {"ok": False, "detail": f"{type(exc).__name__} ({exc.error_class})"}
    except Exception as exc:  # configuration problems: report the class only, never the message
        outcome = {"ok": False, "detail": type(exc).__name__}
    outcome["latency_ms"] = round((time.monotonic() - started) * 1000)
    return outcome


def _run_drift(username: str) -> str | None:
    """Run the drift check now. Returns an error description if Primero could not be read."""
    try:
        drift.run_check(PrimeroClient.from_settings(), get_mapping(), actor=username)
    except ConnectorError as exc:
        return f"{type(exc).__name__} ({exc.error_class})"
    except Exception as exc:  # configuration problems: report the class only
        return type(exc).__name__
    return None
