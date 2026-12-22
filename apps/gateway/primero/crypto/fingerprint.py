"""Non-reversible fingerprints of the secrets that must be escrowed (System Design Document, section 16.6).

A fingerprint is the first 16 hex characters of SHA-256 over a fixed label and the secret. The keys are
random 256-bit values, so the fingerprint reveals nothing usable, yet two people can confirm that
their copies are the same without ever transmitting the secret. `scripts/key_fingerprint.py` repeats
this algorithm with the standard library only, so a custodian can check an escrowed copy on a machine
that has no gateway code.
"""

import hashlib
import uuid

LABEL = b"openchs-gateway-fingerprint-v1:"


def fingerprint(secret: str) -> str:
    """First 16 hex characters of SHA-256 over the label and the trimmed secret."""
    return hashlib.sha256(LABEL + secret.strip().encode()).hexdigest()[:16]


def namespace_fingerprint(value: str) -> str:
    """Normalised first, so upper case and braces do not change it."""
    return fingerprint(str(uuid.UUID(value.strip())))


def payload_key_fingerprints(setting: str) -> dict[int, str]:
    """`id:fernet_key,id:fernet_key` (PRIMERO_PAYLOAD_KEYS) -> {id: fingerprint}, in configured order."""
    result: dict[int, str] = {}
    for entry in filter(None, (part.strip() for part in setting.split(","))):
        key_id, _, key = entry.partition(":")
        result[int(key_id)] = fingerprint(key)
    return result
