"""Logging filter that keeps secrets and case content out of every log line.

Attached to every console handler (the root logger, Django and gunicorn), so it covers
the `primero`, `django`, `gunicorn`, `requests` and `urllib3` loggers and the worker
alike. The formatter renders exceptions as the class name plus the stack frames
(file, line, function): never the exception message, which can echo a payload value,
and never local variables.
"""

import logging
import re
import traceback

_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SECRET_PAIR = re.compile(
    r"""(["']?(?:password|passwd|token|secret|authorization|api[_-]?key)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)""",
    re.IGNORECASE,
)
_JSON_BLOB = re.compile(r"[\{\[][^{}\[\]]*[:,][^{}\[\]]*[\}\]]", re.DOTALL)
_MASK = "***"


def redact(text: str) -> str:
    """Mask Bearer tokens and secret-named values, then collapse JSON-like objects and lists to `{redacted}`."""
    text = _BEARER.sub(r"\1" + _MASK, text)
    text = _SECRET_PAIR.sub(r"\1" + _MASK, text)
    previous = None
    while previous != text:  # collapse nested structures from the inside out
        previous, text = text, _JSON_BLOB.sub("{redacted}", text)
    return text


class RedactingFilter(logging.Filter):
    """Redact each record's rendered message in place, so no handler sees the raw message arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        record.msg = redact(message)
        record.args = None
        return True


def safe_exception(exc_info) -> str:
    """Exception chain as class names and stack frames only (no messages, no locals)."""
    parts = []
    seen = set()
    exc = exc_info[1]
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        tb = "".join(traceback.format_tb(exc.__traceback__)) if exc.__traceback__ else ""
        cls = type(exc)
        parts.append(f"{tb}{cls.__module__}.{cls.__qualname__}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n".join(reversed(parts))


class RedactingFormatter(logging.Formatter):
    """Redacts the whole rendered line; replaces exception text with `safe_exception`."""

    def format(self, record: logging.LogRecord) -> str:
        exc_info, exc_text, stack_info = record.exc_info, record.exc_text, record.stack_info
        record.exc_info = record.exc_text = record.stack_info = None
        try:
            text = redact(super().format(record))
        finally:
            record.exc_info, record.exc_text, record.stack_info = exc_info, exc_text, stack_info
        if exc_info and exc_info[1] is not None:
            text += "\n" + safe_exception(exc_info)
        return text
