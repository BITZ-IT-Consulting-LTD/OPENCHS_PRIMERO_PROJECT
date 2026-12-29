"""Encryption of mapped payloads while they wait in the queue (System Design Document, section 13.2).

`PRIMERO_PAYLOAD_KEYS` is a comma-separated list of `id:fernet_key`. The first key
encrypts; any listed key decrypts. Rotation adds a new first key, and
`primero_rotate_keys` re-encrypts pending payloads before an old key is removed.
"""

import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class PayloadCipher:
    """Fernet encryption over a key list: the first key encrypts, any listed key decrypts."""

    def __init__(self, keys: dict[int, Fernet], current_key_id: int):
        self._keys = keys
        self.current_key_id = current_key_id

    @classmethod
    def from_setting(cls, value: str) -> "PayloadCipher":
        """Parse PRIMERO_PAYLOAD_KEYS. ImproperlyConfigured (never echoing a key) if malformed, duplicated or empty."""
        keys, order = {}, []
        for entry in filter(None, (part.strip() for part in value.split(","))):
            key_id, sep, key = entry.partition(":")
            if not sep or not (key_id.isascii() and key_id.isdecimal()):
                raise ImproperlyConfigured("PRIMERO_PAYLOAD_KEYS entries must look like '<id>:<fernet key>'")
            if int(key_id) in keys:
                raise ImproperlyConfigured(f"PRIMERO_PAYLOAD_KEYS lists key id {int(key_id)} more than once")
            try:
                keys[int(key_id)] = Fernet(key.encode())
            except ValueError:  # not 32 url-safe base64 bytes; the message never echoes the key
                raise ImproperlyConfigured(
                    f"PRIMERO_PAYLOAD_KEYS key {int(key_id)} is not a valid Fernet key"
                ) from None
            order.append(int(key_id))
        if not order:
            raise ImproperlyConfigured("PRIMERO_PAYLOAD_KEYS is not set")
        return cls(keys, order[0])

    def encrypt(self, payload: dict) -> tuple[bytes, int]:
        """Encrypt a JSON payload with the current key; returns the ciphertext and the key id to store with it."""
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        return self._keys[self.current_key_id].encrypt(data), self.current_key_id

    def decrypt(self, ciphertext: bytes, key_id: int) -> dict:
        """Decrypt with the stored key id. ImproperlyConfigured when that key is gone or the token does not verify."""
        key = self._keys.get(key_id)
        if key is None:
            raise ImproperlyConfigured(f"payload key {key_id} is no longer configured")
        try:
            return json.loads(key.decrypt(bytes(ciphertext)))
        except InvalidToken:
            raise ImproperlyConfigured(f"payload could not be decrypted with key {key_id}") from None


@lru_cache(maxsize=1)
def _cipher_for(value: str) -> PayloadCipher:
    return PayloadCipher.from_setting(value)


def cipher() -> PayloadCipher:
    """The cipher for the current PRIMERO_PAYLOAD_KEYS value, built once per value and process."""
    return _cipher_for(settings.PRIMERO["PAYLOAD_KEYS"])
