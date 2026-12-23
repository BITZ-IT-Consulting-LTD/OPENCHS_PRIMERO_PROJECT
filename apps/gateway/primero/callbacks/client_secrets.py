"""Per-client callback signing secret, encrypted with the payload key (sections 13.2 and 6.4).

Unlike a client key, the secret must be readable to sign, so it is encrypted (Fernet via the payload
key list) and never returned by an endpoint, log line or the admin. It is shown once when generated.
"""

from primero.crypto.payload import cipher
from primero.models import ClientCredential

from .signing import new_secret


def store_secret(client: ClientCredential, secret: str) -> None:
    """Encrypt `secret` with the current payload key onto the client row; the caller saves the row."""
    ciphertext, key_id = cipher().encrypt({"secret": secret})
    client.callback_secret_ciphertext, client.callback_secret_key_id = ciphertext, key_id


def load_secret(client: ClientCredential) -> str | None:
    """The decrypted signing secret, or None when the client has none."""
    if not client.callback_secret_ciphertext or client.callback_secret_key_id is None:
        return None
    return cipher().decrypt(client.callback_secret_ciphertext, client.callback_secret_key_id)["secret"]


def generate_secret(client: ClientCredential) -> str:
    """Create and store a new secret on the (unsaved) client row; returns it for one-time display."""
    secret = new_secret()
    store_secret(client, secret)
    return secret


def reencrypt_secrets() -> int:
    """Re-encrypt every stored secret with the newest payload key (run after `primero_rotate_keys`)."""
    count = 0
    for client in ClientCredential.objects.exclude(callback_secret_ciphertext=None):
        store_secret(client, load_secret(client))
        client.save(update_fields=["callback_secret_ciphertext", "callback_secret_key_id"])
        count += 1
    return count
