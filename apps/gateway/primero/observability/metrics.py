"""Prometheus metrics (System Design Document, section 14.2), rendered by hand in the text exposition format.

No client library: the gateway runs several processes (web, worker, scheduler), so per-process
registries would be wrong. Every value is read from PostgreSQL (the single source of truth) or
from the shared cache when a request scrapes `/metrics`. Labels are fixed enumerations (status,
type, step, outcome, needs-action code, alert kind); a referral reference, operation id or any case
content is never a label or a value.

Counters derived from tables can drop when `primero_purge` removes rows or an operator re-queues a
failed operation; Prometheus treats a drop as a counter reset, which `rate()` and `increase()` handle.
"""

import hmac
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Max, Min
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from primero.enums import OperationStatus
from primero.models import Alert, Attempt, GatewayState, Operation, WorkerHeartbeat

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
CIRCUIT_VALUES = {"closed": 0, "half_open": 1, "open": 2}
AUTH_COUNTER = "metrics:auth_failures:{kind}"
AUTH_KINDS = ("client", "admin")


def count_auth_failure(kind: str) -> None:
    """Called by `primero.security` on every failed authentication; never raises."""
    key = AUTH_COUNTER.format(kind=kind)
    try:
        cache.add(key, 0, timeout=None)
        cache.incr(key)
    except Exception:  # metrics must never break authentication
        pass


def _escape(value) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class _Writer:
    def __init__(self):
        self.lines: list[str] = []

    def metric(self, name: str, kind: str, help_text: str, samples: list[tuple[dict, float]]) -> None:
        self.lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
        for labels, value in samples:
            tag = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            self.lines.append(f"{name}{{{tag}}} {value}" if tag else f"{name} {value}")


def render(now=None) -> str:
    """The whole `/metrics` page in the Prometheus text format, read from the database and the shared cache."""
    now = now or timezone.now()
    w = _Writer()

    by_status = dict(Operation.objects.values_list("status").annotate(n=Count("pk")))
    w.metric(
        "primero_queue_depth",
        "gauge",
        "Operations by status.",
        [({"status": s.value}, by_status.get(s.value, 0)) for s in OperationStatus],
    )
    w.metric(
        "primero_unresolved",
        "gauge",
        "Operations whose outcome at Primero is uncertain.",
        [({}, by_status.get(OperationStatus.UNRESOLVED, 0))],
    )

    oldest = Operation.objects.filter(
        status__in=(OperationStatus.QUEUED, OperationStatus.RETRY_WAIT), next_attempt_at__lte=now
    ).aggregate(t=Min("next_attempt_at"))["t"]
    w.metric(
        "primero_oldest_due_seconds",
        "gauge",
        "Age of the oldest queued operation that is due (0 when none).",
        [({}, round((now - oldest).total_seconds(), 1) if oldest else 0)],
    )

    terminal = {OperationStatus.DELIVERED.value, OperationStatus.FAILED.value, OperationStatus.CANCELLED.value}
    w.metric(
        "primero_operations_total",
        "counter",
        "Operations that reached delivered, failed or cancelled.",
        [
            ({"type": t, "status": s}, n)
            for t, s, n in Operation.objects.filter(status__in=terminal)
            .values_list("type", "status")
            .annotate(n=Count("pk"))
            .order_by("type", "status")
        ],
    )

    w.metric(
        "primero_attempts_total",
        "counter",
        "Delivery attempts by step and outcome.",
        [
            ({"step": s, "outcome": o}, n)
            for s, o, n in Attempt.objects.exclude(outcome__isnull=True)
            .values_list("step", "outcome")
            .annotate(n=Count("pk"))
            .order_by("step", "outcome")
        ],
    )

    w.metric(
        "primero_needs_action",
        "gauge",
        "Operations needing a person, by needs-action code.",
        [
            ({"code": c}, n)
            for c, n in Operation.objects.filter(status=OperationStatus.NEEDS_ACTION)
            .values_list("needs_action_code")
            .annotate(n=Count("pk"))
            .order_by("needs_action_code")
        ],
    )

    row = GatewayState.objects.filter(key="circuit").first()
    state = (row.value.get("state") if row else None) or "closed"
    w.metric(
        "primero_circuit_state",
        "gauge",
        "Circuit breaker: 0 closed, 1 half_open, 2 open.",
        [({}, CIRCUIT_VALUES.get(state, 2))],
    )

    last_seen = WorkerHeartbeat.objects.aggregate(t=Max("last_seen_at"))["t"]
    stale = now - timedelta(seconds=settings.PRIMERO["HEARTBEAT_STALE_SECONDS"])
    w.metric(
        "primero_worker_last_heartbeat_seconds",
        "gauge",
        "Seconds since the freshest worker heartbeat (-1 when no worker ever reported).",
        [({}, round((now - last_seen).total_seconds(), 1) if last_seen else -1)],
    )
    w.metric(
        "primero_workers_alive",
        "gauge",
        "Workers with a fresh heartbeat.",
        [({}, WorkerHeartbeat.objects.filter(last_seen_at__gte=stale).count())],
    )

    w.metric(
        "primero_auth_failures_total",
        "counter",
        "Failed authentications since the counter was created, by kind.",
        [({"kind": k}, cache.get(AUTH_COUNTER.format(kind=k)) or 0) for k in AUTH_KINDS],
    )

    w.metric(
        "primero_open_alerts",
        "gauge",
        "Open alerts by kind.",
        [
            ({"kind": k}, n)
            for k, n in Alert.objects.filter(resolved_at__isnull=True)
            .values_list("kind")
            .annotate(n=Count("pk"))
            .order_by("kind")
        ],
    )
    return "\n".join(w.lines) + "\n"


@require_GET
def metrics_view(request):
    """Off (404) unless PRIMERO_METRICS_TOKEN is set; then it needs `Authorization: Bearer <token>`.

    nginx additionally restricts the path to the monitoring network (deploy/nginx/gateway.conf).
    """
    token = settings.PRIMERO.get("METRICS_TOKEN") or ""
    if not token:
        return HttpResponse(status=404)
    presented = request.headers.get("Authorization", "")
    expected = f"Bearer {token}"
    if not hmac.compare_digest(presented.encode(), expected.encode()):
        return HttpResponse(status=401, headers={"WWW-Authenticate": "Bearer"})
    response = HttpResponse(render(), content_type=CONTENT_TYPE)
    response["Cache-Control"] = "no-store"
    return response
