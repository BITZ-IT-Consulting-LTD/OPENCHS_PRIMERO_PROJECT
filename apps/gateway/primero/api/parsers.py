"""JSON request parsing with hard limits (System Design Document, section 6).

- The body size is enforced on the bytes actually read, not only on the declared Content-Length.
- Nesting deeper than MAX_JSON_DEPTH is refused before parsing, so a body such as `[[[[...` cannot
  exhaust the interpreter stack (a 500 that a client would retry forever).
- A `RecursionError` from the decoder is answered like any other invalid JSON.
"""

import io

from django.conf import settings
from rest_framework.parsers import JSONParser

MAX_JSON_DEPTH = 32


def nesting_depth(raw: bytes, limit: int = MAX_JSON_DEPTH) -> int:
    """Deepest `[`/`{` nesting outside strings; stops counting once `limit` is passed."""
    depth = deepest = 0
    in_string = escaped = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # quote
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):  # [ {
            depth += 1
            deepest = max(deepest, depth)
            if deepest > limit:
                return deepest
        elif byte in (0x5D, 0x7D):  # ] }
            depth -= 1
    return deepest


class BoundedJSONParser(JSONParser):
    """JSON parser that reads at most the upload limit plus one byte and refuses deep nesting before decoding."""

    def parse(self, stream, media_type=None, parser_context=None):
        from .errors import ApiError  # imported here: errors.py imports DRF views, which load this parser

        limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ApiError(413, "payload_too_large")
        if nesting_depth(raw) > MAX_JSON_DEPTH:
            raise ApiError(400, "invalid_json", [{"path": "", "code": "too_deeply_nested"}])
        try:
            return super().parse(io.BytesIO(raw), media_type, parser_context)
        except RecursionError:
            raise ApiError(400, "invalid_json", [{"path": "", "code": "too_deeply_nested"}]) from None
