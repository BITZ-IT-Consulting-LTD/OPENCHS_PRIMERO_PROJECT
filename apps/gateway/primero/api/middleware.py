"""Request-level middleware for the inbound API: request IDs and body-size limits."""

import re
import uuid

from django.conf import settings
from django.http import JsonResponse

from .errors import MESSAGES

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


class RequestIdMiddleware:
    """Accept a well-formed `X-Request-ID` or generate one; echo it on the response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        supplied = request.headers.get("X-Request-ID", "")
        request.request_id = supplied if _VALID_REQUEST_ID.match(supplied) else uuid.uuid4().hex
        response = self._too_large(request) or self.get_response(request)
        response["X-Request-ID"] = request.request_id
        return response

    @staticmethod
    def _too_large(request):
        """Refuse an oversized body from its declared length (section 6), in the error envelope."""
        if not request.path.startswith("/api/primero/"):
            return None
        if "chunked" in request.META.get("HTTP_TRANSFER_ENCODING", "").lower():
            # No declared length to check and the body would be ignored: refuse instead of guessing.
            return RequestIdMiddleware._refuse(request, 411, "length_required")
        length = request.META.get("CONTENT_LENGTH") or "0"
        # ASCII digits only: str.isdigit() also accepts characters such as "²" that int() cannot read.
        if length.isascii() and length.isdecimal() and int(length) > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
            return RequestIdMiddleware._refuse(request, 413, "payload_too_large")
        return None  # the parser enforces the same limit on the bytes it reads

    @staticmethod
    def _refuse(request, status, code):
        error = {"code": code, "message": MESSAGES[code], "request_id": request.request_id}
        return JsonResponse({"error": error}, status=status)
