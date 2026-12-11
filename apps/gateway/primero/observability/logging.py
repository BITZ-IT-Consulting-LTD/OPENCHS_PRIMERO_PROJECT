"""Structured JSON logging (System Design Document, section 14.1).

One JSON object per line on stdout (twelve-factor: logs are an event stream the platform
collects). The message and any exception go through the same redaction as the text format:
`redact()` for the message, `safe_exception()` (class names and stack frames only) for
exceptions. Extra fields are an allow-list of identifiers and codes; a value that is not a
short scalar is dropped, so a payload-like dict can never reach the output through `extra=`.
"""

import contextvars
import json
import logging
from datetime import datetime, timezone

from primero.audit.redaction import RedactingFilter, redact, safe_exception

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")

# Fields a log call may attach with `extra={...}`; identifiers and codes only.
EXTRA_FIELDS = (
    "operation_id",
    "referral_ref",
    "worker_id",
    "step",
    "http_status",
    "error_class",
    "duration_ms",
)
_MAX_VALUE = 128


def _scalar(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return value
    if isinstance(value, str):
        return redact(value)[:_MAX_VALUE]
    if hasattr(value, "hex") and hasattr(value, "int"):  # uuid.UUID
        return str(value)
    return None  # dicts, lists, objects: never emitted


class JsonFormatter(logging.Formatter):
    """Keys: ts, level, logger, msg, request_id / operation_id / referral_ref / ... (only when present), exc."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        request_id = getattr(record, "request_id", "") or request_id_var.get()
        if request_id:
            entry["request_id"] = _scalar(str(request_id))
        for name in EXTRA_FIELDS:
            value = _scalar(getattr(record, name, None))
            if value not in (None, ""):
                entry[name] = value
        if record.exc_info and record.exc_info[1] is not None:
            entry["exc"] = safe_exception(record.exc_info)
        return json.dumps(entry, separators=(",", ":"), ensure_ascii=True)


def build_logging(level: str = "INFO", fmt: str = "text") -> dict:
    """The dictConfig used by Django (settings.LOGGING) and gunicorn (gunicorn.conf.py)."""
    if fmt == "json":
        formatter = {"()": "primero.observability.logging.JsonFormatter"}
    else:
        formatter = {
            "()": "primero.audit.redaction.RedactingFormatter",
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        }
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"main": formatter},
        "filters": {"redact": {"()": "primero.audit.redaction.RedactingFilter"}},
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "main",
                "filters": ["redact"],
                "stream": "ext://sys.stdout",
            }
        },
        "root": {"handlers": ["console"], "level": level},
        # Never log request bodies: they carry child data.
        "loggers": {
            "django.request": {"level": "WARNING"},
            "gunicorn.error": {"handlers": ["console"], "level": level, "propagate": False},
            "gunicorn.access": {"handlers": ["console"], "level": level, "propagate": False},
        },
    }


class RequestContextMiddleware:
    """Expose the request id (set by RequestIdMiddleware) to every log line of the request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = request_id_var.set(getattr(request, "request_id", "") or "")
        try:
            return self.get_response(request)
        finally:
            request_id_var.reset(token)


__all__ = ["JsonFormatter", "RedactingFilter", "RequestContextMiddleware", "build_logging", "request_id_var"]
