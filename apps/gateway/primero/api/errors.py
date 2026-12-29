"""Error envelope for the inbound API (System Design Document, section 6.2).

Every error has the same shape: {"error": {"code", "message", "fields"?, "request_id"}}.
Messages are fixed strings; submitted values are never echoed back.
"""

from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.views import defaults
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

MESSAGES = {
    "malformed_request": "The request is not valid JSON or has the wrong types.",
    "invalid_json": "The JSON body is nested too deeply.",
    "length_required": "Send the body with a Content-Length header (chunked bodies are not accepted).",
    "unauthenticated": "Missing or invalid client key.",
    "forbidden": "This client is not allowed to call the gateway.",
    "not_found": "Not found.",
    "unsupported_media_type": "The request body must be JSON (Content-Type: application/json).",
    "not_acceptable": "The gateway only answers with JSON.",
    "consent_withdrawn": "Consent was withdrawn or declined.",
    "method_not_allowed": "Method not allowed.",
    "throttled": "Too many requests.",
    "referral_not_linked": "The referral does not have a confirmed Primero case yet.",
    "operation_in_progress": "A request with this idempotency key is still being processed.",
    "duplicate_referral": "This OPENCHS referral was already submitted.",
    "case_already_referred": "This OPENCHS case already has a referral; re-referral is not supported.",
    "payload_too_large": "The request body is too large.",
    "validation_failed": "The referral is missing required information.",
    "idempotency_key_reused": "This idempotency key was already used with a different request.",
    "service_inactive": "The service is unknown or inactive.",
    "not_ready": "The gateway is not ready.",
    "server_error": "Unexpected error.",
}


class ApiError(exceptions.APIException):
    """Raised by views and services for the documented error codes."""

    def __init__(self, http_status: int, code: str, fields: list[dict] | None = None):
        super().__init__(detail=MESSAGES.get(code, code), code=code)
        self.status_code = http_status
        self.error_code = code
        self.fields = fields or []


_DRF_CODES = {
    exceptions.ParseError: "malformed_request",
    exceptions.NotAuthenticated: "unauthenticated",
    exceptions.AuthenticationFailed: "unauthenticated",
    exceptions.PermissionDenied: "forbidden",
    exceptions.NotFound: "not_found",
    exceptions.MethodNotAllowed: "method_not_allowed",
    exceptions.UnsupportedMediaType: "unsupported_media_type",
    exceptions.NotAcceptable: "not_acceptable",
    exceptions.Throttled: "throttled",
}


def error_response(request, http_status: int, code: str, fields=None, headers=None) -> Response:
    """The error envelope for a documented code, with its fixed message and the request ID."""
    body = {"code": code, "message": MESSAGES.get(code, code), "request_id": getattr(request, "request_id", None)}
    if fields:
        body["fields"] = fields
    return Response({"error": body}, status=http_status, headers=headers)


def exception_handler(exc, context):
    """DRF exception handler: every API error leaves in the error envelope, never with submitted values.

    Validation errors become 422 `validation_failed` with field paths and codes only; any other DRF
    error keeps its status, is given its documented code (`server_error` when none fits) and keeps
    only the `WWW-Authenticate` and `Retry-After` headers.
    """
    request = context.get("request")
    if isinstance(exc, ApiError):
        return error_response(request, exc.status_code, exc.error_code, exc.fields)
    if isinstance(exc, exceptions.ValidationError):
        return error_response(
            request, status.HTTP_422_UNPROCESSABLE_ENTITY, "validation_failed", field_issues(exc.detail)
        )

    if isinstance(exc, RequestDataTooBig):
        return error_response(request, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "payload_too_large")

    response = drf_exception_handler(exc, context)
    if response is None:
        return None
    code = next((c for cls, c in _DRF_CODES.items() if isinstance(exc, cls)), "server_error")
    headers = {k: v for k, v in response.items() if k in ("WWW-Authenticate", "Retry-After")}
    return error_response(request, response.status_code, code, headers=headers)


def field_issues(detail, prefix="") -> list[dict]:
    """Flatten DRF validation errors into [{"path", "code"}] without values."""
    if isinstance(detail, dict):
        return [f for key, value in detail.items() for f in field_issues(value, f"{prefix}{key}." if key else prefix)]
    if isinstance(detail, list):
        if detail and all(isinstance(item, exceptions.ErrorDetail) for item in detail):
            return [{"path": prefix.rstrip("."), "code": item.code} for item in detail]
        return [f for i, value in enumerate(detail) for f in field_issues(value, f"{prefix.rstrip('.')}[{i}].")]
    return [{"path": prefix.rstrip("."), "code": getattr(detail, "code", "invalid")}]


def _plain_error(request, http_status: int, code: str) -> JsonResponse:
    body = {"code": code, "message": MESSAGES[code], "request_id": getattr(request, "request_id", None)}
    return JsonResponse({"error": body}, status=http_status)


def not_found(request, exception=None):
    """Django-level 404 (no URL matched): the error envelope under /api/, the default page elsewhere."""
    if request.path.startswith("/api/"):
        return _plain_error(request, 404, "not_found")
    return defaults.page_not_found(request, exception)


def server_error(request):
    """Unhandled exception outside DRF: the error envelope under /api/, the default page elsewhere."""
    if request.path.startswith("/api/"):
        return _plain_error(request, 500, "server_error")
    return defaults.server_error(request)
