"""Bounded paths that traverse plain JSON values only."""

import re

SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
MISSING = object()


def valid_path(path, *, allow_empty=False):
    """Whether `path` is a dotted path of 1 to 12 segments of letters, digits, `_` or `-` (empty if `allow_empty`)."""
    if not isinstance(path, str):
        return False
    if path == "":
        return allow_empty
    parts = path.split(".")
    return len(parts) <= 12 and all(SEGMENT.fullmatch(part) for part in parts)


def lookup(document, path, default=MISSING):
    """Follow a dotted path through dicts and lists (decimal indexes); `default` when a segment is missing."""
    if not path:
        return document
    for part in path.split("."):
        if isinstance(document, dict) and part in document:
            document = document[part]
        elif isinstance(document, list) and part.isascii() and part.isdecimal() and len(part) <= 6:
            index = int(part)
            if index >= len(document):
                return default
            document = document[index]
        else:
            return default
    return document
