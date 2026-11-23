"""Logging filter that keeps secrets and case content out of every log line.

Attached to the console handler, so it covers the `primero`, `django`, `requests`
and `urllib3` loggers alike.
"""

import logging
import re

_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SECRET_PAIR = re.compile(
    r"""(["']?(?:password|passwd|token|secret|authorization|api[_-]?key)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)""",
    re.IGNORECASE,
)
_JSON_BLOB = re.compile(r"[\{\[][^{}\[\]]*[:,][^{}\[\]]*[\}\]]", re.DOTALL)
_MASK = "***"


def redact(text: str) -> str:
    text = _BEARER.sub(r"\1" + _MASK, text)
    text = _SECRET_PAIR.sub(r"\1" + _MASK, text)
    previous = None
    while previous != text:  # collapse nested structures from the inside out
        previous, text = text, _JSON_BLOB.sub("{redacted}", text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        record.msg = redact(message)
        record.args = None
        return True
