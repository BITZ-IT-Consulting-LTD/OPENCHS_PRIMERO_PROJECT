"""Inbound API views (System Design Document, section 6). Thin: validation and use cases live elsewhere."""

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from primero.health import health_status
from primero.mapping.drift import sending_blocked
from primero.services import queries
from primero.services.submission import active_mapping, check_create, submit_create_referral, submit_update

from .errors import ApiError, field_issues
from .serializers import IDEMPOTENCY_KEY, CreateReferralSerializer, SendUpdateSerializer


class HealthView(APIView):
    """Liveness/readiness for the load balancer and monitoring. No authentication, no sensitive data."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        ready, checks = health_status()
        return Response({"status": "ok" if ready else "not_ready", "checks": checks}, status=200 if ready else 503)


class ServicesView(APIView):
    """Services OPENCHS may offer on the Refer screen."""

    def get(self, request):
        cfg = active_mapping()
        services = [
            {"code": code, "name": s["label"], "label": s["label"], "active": s["active"]}
            for code, s in sorted(cfg.services.items())
        ]
        return Response({"mapping_version": cfg.version, "version": cfg.version, "services": services})


class ReferralsView(APIView):
    def post(self, request):
        key = idempotency_key(request)
        serializer = CreateReferralSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = submit_create_referral(request.user.credential, key, serializer.validated_data)
        return Response(result.body, status=result.http_status)


class ValidateReferralView(APIView):
    """Dry run of POST /referrals: every problem in one 200 answer, nothing stored, queued or sent."""

    def post(self, request):
        cfg = active_mapping()
        serializer = CreateReferralSerializer(data=request.data)
        if serializer.is_valid():
            cfg, issues = check_create(serializer.validated_data)
        else:
            issues = field_issues(serializer.errors)
        return Response(
            {
                "valid": not issues,
                "mapping_version": cfg.version,
                "sending_blocked": sending_blocked(),
                "issues": issues,
            }
        )


class UpdatesView(APIView):
    def post(self, request, referral_ref):
        key = idempotency_key(request)
        serializer = SendUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = submit_update(request.user.credential, referral_ref, key, serializer.validated_data)
        return Response(result.body, status=result.http_status)


class ReferralDetailView(APIView):
    def get(self, request, referral_ref):
        return Response(queries.referral_body(queries.get_referral(request.user.credential, referral_ref)))


class OperationDetailView(APIView):
    def get(self, request, operation_id):
        return Response(queries.operation_body(queries.get_operation(request.user.credential, operation_id)))


def idempotency_key(request) -> str:
    key = request.headers.get("Idempotency-Key", "")
    if not key:
        raise ApiError(400, "malformed_request", [{"path": "Idempotency-Key", "code": "required"}])
    if not IDEMPOTENCY_KEY.match(key):
        raise ApiError(400, "malformed_request", [{"path": "Idempotency-Key", "code": "invalid"}])
    return key
