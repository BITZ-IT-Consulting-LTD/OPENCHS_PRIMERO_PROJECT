"""Identifiers issued by the gateway.

- The Primero case UUID is derived, not random (DD-05): resubmitting a referral, even
  after a gateway database restore, yields the same UUID, so Primero answers 409
  instead of creating a second case.
- The referral reference returned to OPENCHS is `LSR-` followed by a ULID, which
  sorts by creation time.
"""

import os
import re
import time
import uuid

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
REFERRAL_REF_PREFIX = "LSR-"


def uuid_namespace() -> uuid.UUID:
    """The per-environment case UUID namespace (PRIMERO_UUID_NAMESPACE); ImproperlyConfigured if not a UUID."""
    value = settings.PRIMERO["UUID_NAMESPACE"]
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError):
        raise ImproperlyConfigured("PRIMERO_UUID_NAMESPACE must be a UUID, fixed per environment") from None


def primero_case_uuid(client_name: str, openchs_referral_id: str, namespace: uuid.UUID | None = None) -> uuid.UUID:
    """Deterministic Primero case UUID (UUIDv5) for a client's OPENCHS referral id (DD-05)."""
    return uuid.uuid5(namespace or uuid_namespace(), f"{client_name}:{openchs_referral_id}")


def new_referral_ref() -> str:
    """A new referral reference: `LSR-` followed by a ULID."""
    return REFERRAL_REF_PREFIX + _ulid()


def _ulid() -> str:
    """26-character ULID: 48-bit millisecond timestamp and 80 random bits, Crockford base32."""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(_CROCKFORD[(value >> shift) & 0x1F] for shift in range(125, -1, -5))


def gateway_notes_pattern(template: str) -> re.Pattern | None:
    """The notes template as a regex that accepts any gateway referral_ref (`LSR-` + ULID)."""
    if "{referral_ref}" not in template:
        return None
    before, _, after_ref = template.strip().partition("{referral_ref}")
    ref = re.escape(REFERRAL_REF_PREFIX) + r"[0-9A-HJKMNP-TV-Z]{26}"
    return re.compile(re.escape(before) + ref + re.escape(after_ref))
