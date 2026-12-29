"""Bind a held payload to the operation and case it was made for.

The encrypted bundle carries the operation id and the case UUID. The worker checks both after
decrypting and before any send, so a ciphertext copied or swapped between rows (a database
mix-up, a bad restore or a script) can never be sent for another referral. A bundle without
the binding is refused too: intake binds every payload it stores.
"""

import uuid

BIND_KEY = "_bind"


def bind(bundle: dict, operation_id: uuid.UUID, case_uuid: uuid.UUID) -> dict:
    """Add the binding (operation id and case UUID) to a bundle before it is encrypted."""
    return {**bundle, BIND_KEY: {"operation_id": str(operation_id), "case_uuid": str(case_uuid)}}


def unbind(payload: dict, operation_id: uuid.UUID, case_uuid: uuid.UUID) -> dict:
    """Return the payload without the binding. ValueError when it is missing or names another operation or case."""
    payload = dict(payload)
    tag = payload.pop(BIND_KEY, None)
    if not isinstance(tag, dict):
        raise ValueError("payload carries no binding")
    if tag.get("operation_id") != str(operation_id) or tag.get("case_uuid") != str(case_uuid):
        raise ValueError("payload is bound to another operation")
    return payload
