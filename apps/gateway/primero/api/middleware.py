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
        length = request.META.get("CONTENT_LENGTH") or "0"
        if request.path.startswith("/api/primero/") and length.isdigit():
            if int(length) > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
                error = {"code": "payload_too_large", "message": MESSAGES["payload_too_large"]}
                return JsonResponse({"error": {**error, "request_id": request.request_id}}, status=413)
        return None
