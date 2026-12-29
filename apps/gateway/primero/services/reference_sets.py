"""Bounded import of source vocabularies. No partial versions or case payloads."""

import csv
import hashlib
import io
import json
import re

from django.db import transaction

from primero.models import ClientCredential, ReferenceItem, ReferenceSet

LIMIT = 2_000_000
MAX_ROWS = 20000
FIELDS = {"code", "label", "parent_code"}


class ReferenceError(ValueError):
    """A reference file or reference set name was refused."""


def parse_rows(blob: bytes, fmt: str) -> list[dict]:
    """Decode a CSV or JSON reference file and validate its rows; files over the size limit are refused."""
    if len(blob) > LIMIT:
        raise ReferenceError("Reference file is too large.")
    try:
        text = blob.decode("utf-8-sig")
        if fmt == "json":
            rows = json.loads(text)
        elif fmt == "csv":
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            if sorted(reader.fieldnames or []) != sorted(FIELDS):
                raise ReferenceError("Expected CSV columns: code, label, parent_code.")
            rows = list(reader)
        else:
            raise ReferenceError("Choose CSV or JSON.")
    except (csv.Error, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ReferenceError("Invalid reference file.") from None
    return validate_rows(rows)


def validate_rows(rows):
    """Check reference rows and return them sorted by code, each with its tree level (top level is 0).

    Every row has exactly code, label and parent_code. Codes are unique, bounded and never `*`; labels are
    bounded and printable. Every parent must exist and the tree must have no cycle.
    """
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_ROWS:
        raise ReferenceError("Expected a non-empty list within the row limit.")
    index = {}
    for i, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or set(row) != FIELDS:
            raise ReferenceError(f"Invalid columns in row {i}.")
        code, label, parent = (row[k] for k in ("code", "label", "parent_code"))
        parent = "" if parent is None else parent
        if (
            not all(isinstance(v, str) and v == v.strip() and v.isprintable() for v in (code, label))
            or not 0 < len(code) <= 128
            or code == "*"
            or not 0 < len(label) <= 255
            or not isinstance(parent, str)
            or len(parent) > 128
            or code in index
        ):
            raise ReferenceError(f"Invalid or duplicate reference in row {i}.")
        index[code] = {"code": code, "label": label, "parent_code": parent}
    levels = {"": -1}
    for code in index:
        chain = []
        seen = set()
        while code not in levels:
            if code not in index or code in seen:
                raise ReferenceError("Unknown parent or cycle in reference tree.")
            seen.add(code)
            chain.append(code)
            code = index[code]["parent_code"]
        for child in reversed(chain):
            levels[child] = levels[code] + 1
            code = child
    return [dict(**index[k], level=levels[k]) for k in sorted(index)]


@transaction.atomic
def save_version(source_id, name, rows, origin):
    """Store rows as the next version of a source's reference set, or return the version with identical content.

    The source row is locked, so concurrent imports for one source are numbered one at a time.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", name):
        raise ReferenceError("Invalid reference set name.")
    source = ClientCredential.objects.select_for_update().get(pk=source_id)
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    versions = ReferenceSet.objects.filter(source=source, name=name)
    existing = versions.filter(digest=digest).first()
    if existing:
        return existing
    latest = versions.order_by("-version").first()
    refset = versions.create(
        source=source, name=name, version=latest.version + 1 if latest else 1, origin=origin, digest=digest
    )
    ReferenceItem.objects.bulk_create([ReferenceItem(reference_set=refset, **row) for row in rows], batch_size=500)
    return refset
