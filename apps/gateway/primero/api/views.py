"""Inbound API views (System Design Document, section 6). Thin: validation and use cases live elsewhere."""

from django.conf import settings
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from primero.enums import OperationType
from primero.health import detail_allowed, health_status
from primero.mapping import activation
from primero.mapping.drift import sending_blocked
from primero.models import Route
from primero.services import queries
from primero.services.routes import require_source_contract
from primero.services.submission import (
    active_mapping,
    check_create,
    record_consent,
    submit_create_referral,
    submit_update,
)

from .errors import ApiError, field_issues
from .serializers import IDEMPOTENCY_KEY, ConsentDecisionSerializer, CreateReferralSerializer, SendUpdateSerializer
from .throttling import StatusRateThrottle


class HealthView(APIView):
    """Readiness for the load balancer and monitoring. Anyone gets {status}; the per-check detail
    goes only to an authenticated client or the internal network. `?probe=live` checks the database only."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        ready, checks = health_status(live=request.query_params.get("probe") == "live")
        body = {"status": "ok" if ready else "not_ready"}
        if detail_allowed(request):
            body["checks"] = checks
        return Response(body, status=200 if ready else 503)


class ServicesView(APIView):
    """Services OPENCHS may offer on the Refer screen."""

    def get(self, request):
        source = request.user.credential
        if source.routing_enabled:
            require_source_contract(source)
            routes = (
                Route.objects.filter(
                    source=source,
                    enabled=True,
                    legacy=False,
                    destination__enabled=True,
                    destination__environment=settings.PRIMERO["ENVIRONMENT"],
                    operation_types__contains=[OperationType.CREATE_REFERRAL],
                )
                .select_related("destination")
                .exclude(approved_by="")
                .exclude(data_sharing_reference="")
                .order_by("code")
            )
            services = []
            for route in routes:
                pointer = activation.active_pointer(route.pk)
                if not pointer:
                    continue
                services.append(
                    {
                        "code": route.code,
                        "name": route.code,
                        "label": route.code,
                        "active": True,
                        "destination": route.destination_id,
                        "mapping_version": pointer["version"],
                    }
                )
            return Response({"mapping_version": None, "version": None, "services": services})
        cfg = active_mapping()
        services = [
            {"code": code, "name": s["label"], "label": s["label"], "active": s["active"]}
            for code, s in sorted(cfg.services.items())
        ]
        return Response({"mapping_version": cfg.version, "version": cfg.version, "services": services})


class ReferralsView(APIView):
    """POST /referrals: validate and queue a new referral under an `Idempotency-Key` (section 6.3)."""

    def post(self, request):
        key = idempotency_key(request)
        source = request.user.credential
        serializer = CreateReferralSerializer(
            data=request.data, context={"source_routing": source.routing_enabled, "source": source}
        )
        serializer.is_valid(raise_exception=True)
        result = submit_create_referral(source, key, serializer.validated_data, expected_profile=serializer.profile)
        return Response(result.body, status=result.http_status)


class ValidateReferralView(APIView):
    """Dry run of POST /referrals: every problem in one 200 answer, nothing stored, queued or sent."""

    def post(self, request):
        source = request.user.credential
        cfg = None if source.routing_enabled else active_mapping()
        serializer = CreateReferralSerializer(
            data=request.data, context={"source_routing": source.routing_enabled, "source": source}
        )
        if serializer.is_valid():
            try:
                cfg, issues = check_create(serializer.validated_data, source, expected_profile=serializer.profile)
            except ApiError as exc:
                if exc.error_code != "service_inactive":
                    raise
                issues = exc.fields
        else:
            issues = field_issues(serializer.errors)
        return Response(
            {
                "valid": not issues,
                "mapping_version": cfg.version if cfg else None,
                "sending_blocked": sending_blocked() if not source.routing_enabled else False,
                "issues": issues,
            }
        )


class UpdatesView(APIView):
    """POST /referrals/{ref}/updates: validate and queue an update to a referred case (section 6.3)."""

    def post(self, request, referral_ref):
        key = idempotency_key(request)
        serializer = SendUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = submit_update(request.user.credential, referral_ref, key, serializer.validated_data)
        return Response(result.body, status=result.http_status)


class ConsentView(APIView):
    """POST /referrals/{ref}/consent: record a consent decision made after the referral (section 6.3)."""

    def post(self, request, referral_ref):
        key = idempotency_key(request)
        serializer = ConsentDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = record_consent(request.user.credential, referral_ref, key, serializer.validated_data)
        return Response(result.body, status=result.http_status)


class ReferralDetailView(APIView):
    """GET /referrals/{ref}: one of this client's referrals with its latest operations, on the status budget."""

    throttle_classes = [StatusRateThrottle]

    def get(self, request, referral_ref):
        return Response(queries.referral_body(queries.get_referral(request.user.credential, referral_ref)))


class OperationDetailView(APIView):
    """GET /operations/{id}: one of this client's operations, on the status budget."""

    throttle_classes = [StatusRateThrottle]

    def get(self, request, operation_id):
        return Response(queries.operation_body(queries.get_operation(request.user.credential, operation_id)))


class OperationListView(APIView):
    """GET /operations?changed_since=<cursor>&limit=<n>: this client's status changes, oldest first (6.3)."""

    throttle_classes = [StatusRateThrottle]

    def get(self, request):
        limit = queries.parse_limit(request.query_params.get("limit"))
        feed = queries.status_feed(request.user.credential, request.query_params.get("changed_since") or None, limit)
        return Response(feed)


def idempotency_key(request) -> str:
    """The `Idempotency-Key` header; 400 `malformed_request` when it is missing or malformed."""
    key = request.headers.get("Idempotency-Key", "")
    if not key:
        raise ApiError(400, "malformed_request", [{"path": "Idempotency-Key", "code": "required"}])
    if not IDEMPOTENCY_KEY.match(key):
        raise ApiError(400, "malformed_request", [{"path": "Idempotency-Key", "code": "invalid"}])
    return key
