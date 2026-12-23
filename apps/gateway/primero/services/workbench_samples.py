"""Short-lived synthetic samples. Only paths and types appear in the field picker."""

import json
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from primero.api.errors import field_issues
from primero.api.parsers import MAX_JSON_DEPTH, nesting_depth
from primero.api.serializers import CreateReferralSerializer, SendUpdateSerializer
from primero.crypto.payload import cipher
from primero.mapping.config import MappingConfigError
from primero.mapping.engine import PATH_SEGMENT
from primero.models import SamplePayload

OPERATIONS = {"create": CreateReferralSerializer, "update": SendUpdateSerializer}
SAMPLE_LIFETIME = timedelta(days=1)


class SampleEnvelopeError(MappingConfigError):
    """A sample that is valid JSON but fails the operation envelope; keeps the payload and the field issues."""

    def __init__(self, payload, issues):
        super().__init__(["The sample does not match the operation envelope."])
        self.payload = payload
        self.issues = issues


def parse_sample(raw, kind, *, source_routing=False, profile=None):
    """Parse a synthetic create or update sample and validate it against the operation envelope.

    Refuses a sample over the upload size or nesting depth limit, invalid UTF-8 JSON, or NaN and Infinity.
    Returns the payload and the validated data.
    """
    if kind not in OPERATIONS:
        raise MappingConfigError(["Choose create or update."])
    if (
        not isinstance(raw, bytes)
        or len(raw) > settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        or nesting_depth(raw) > MAX_JSON_DEPTH
    ):
        raise MappingConfigError(["Sample exceeds the size or depth limit."])
    try:
        payload = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise MappingConfigError(["Invalid synthetic JSON."]) from None
    serializer = OPERATIONS[kind](data=payload, context={"source_routing": source_routing, "profile": profile})
    if not serializer.is_valid():
        raise SampleEnvelopeError(payload, field_issues(serializer.errors))
    return payload, serializer.validated_data


def reject_constant(_):
    """Refuse NaN and Infinity while parsing JSON."""
    raise ValueError("Non-finite number")


def save_sample(draft, kind, raw):
    """Validate a sample and store it encrypted, replacing the draft's sample of the same kind; it expires in a day.

    The draft and kind are sealed inside the ciphertext, so a row moved to another draft cannot be read.
    """
    payload, _ = parse_sample(
        raw,
        kind,
        source_routing=draft.route_id is not None,
        profile=draft.route.envelope_profile if draft.route_id else None,
    )
    data, key = cipher().encrypt({"draft": draft.pk, "kind": kind, "payload": payload})
    SamplePayload.objects.update_or_create(
        draft=draft,
        kind=kind,
        defaults={"key_id": key, "ciphertext": data, "expires_at": timezone.now() + SAMPLE_LIFETIME},
    )


def read_sample(sample):
    """Decrypt a stored sample, refusing one whose sealed draft or kind does not match its row."""
    try:
        data = cipher().decrypt(sample.ciphertext, sample.key_id)
        if data["draft"] != sample.draft_id or data["kind"] != sample.kind:
            raise ValueError("Sample binding mismatch")
        return data["payload"]
    except (ImproperlyConfigured, KeyError, ValueError):
        raise MappingConfigError(["Stored sample could not be read. Replace it with a synthetic sample."]) from None


def flatten(payload):
    """Yield selectable paths using the mapping engine's field and list syntax."""
    paths = {}

    def walk(value, path):
        if path:
            kind = {
                type(None): "null",
                bool: "boolean",
                int: "number",
                float: "number",
                str: "string",
                list: "array",
                dict: "object",
            }.get(type(value))
            paths[path] = kind
        if isinstance(value, dict):
            for key, child in value.items():
                if PATH_SEGMENT.fullmatch(key) and "[" not in key:
                    walk(child, f"{path}.{key}" if path else key)
        elif isinstance(value, list) and path and not path.endswith("]"):
            for index, child in enumerate(value):
                walk(child, f"{path}[{index}]")

    for root in ("case", "referral"):
        if root in payload:
            walk(payload[root], root)
    return paths


def sample_paths(draft):
    """Map each path in the draft's unexpired samples to the set of JSON types seen at it."""
    paths = {}
    for sample in draft.samples.filter(expires_at__gt=timezone.now()).order_by("kind"):
        for path, kind in flatten(read_sample(sample)).items():
            paths.setdefault(path, set()).add(kind)
    return paths
