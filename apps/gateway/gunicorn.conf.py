"""Gunicorn logging: same redaction and format as Django (System Design Document, sections 13.5 and 14.1).

gunicorn loads this file from the working directory. LOG_FORMAT=json (the default unless DEBUG is on)
writes one JSON object per line; LOG_FORMAT=text keeps readable lines. The access log keeps request
lines only, never bodies; OPENCHS sends no case content in URLs.
"""

import os

from primero.observability.logging import build_logging

_debug = os.environ.get("DEBUG", "False").strip().lower() in {"1", "true", "yes", "on"}
_format = os.environ.get("LOG_FORMAT", "text" if _debug else "json").strip().lower()

accesslog = "-"
errorlog = "-"
logconfig_dict = build_logging(os.environ.get("LOG_LEVEL", "INFO"), "json" if _format == "json" else "text")
