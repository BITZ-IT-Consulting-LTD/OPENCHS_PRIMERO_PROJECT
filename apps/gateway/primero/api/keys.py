"""Client keys for systems that call the inbound API (System Design Document, sections 6.1 and 13.2).

Format: `ochs_<prefix>_<secret>`. The prefix (8 chars) selects the row; only a
SHA-256 of the 256-bit secret is stored. The full key is shown once, at creation.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass

KEY_SCHEME = "ochs"


@dataclass(frozen=True)
class IssuedKey:
    """A newly issued client key; the secret exists only here and is never stored."""

    prefix: str
    secret: str

    @property
    def token(self) -> str:
        return f"{KEY_SCHEME}_{self.prefix}_{self.secret}"


def issue_key() -> IssuedKey:
    """A fresh key: a random 8-hex-character prefix and a 256-bit URL-safe secret."""
    return IssuedKey(prefix=secrets.token_hex(4), secret=secrets.token_urlsafe(32))


def hash_secret(secret: str) -> str:
    """The SHA-256 hex digest stored in place of the secret."""
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_token(token: str) -> tuple[str, str] | None:
    """Split `ochs_<prefix>_<secret>` into (prefix, secret); None when the shape is wrong."""
    scheme, sep, rest = token.partition("_")
    prefix, sep2, secret = rest.partition("_")
    if scheme != KEY_SCHEME or not sep or not sep2 or len(prefix) != 8 or not secret:
        return None
    return prefix, secret


def secret_matches(secret: str, stored_hash: str) -> bool:
    """Compare a presented secret with the stored hash in constant time."""
    return hmac.compare_digest(hash_secret(secret), stored_hash)
