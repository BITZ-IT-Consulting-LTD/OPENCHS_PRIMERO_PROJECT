"""Hash computation shared by the writer and the verifier."""

import hashlib
import json

GENESIS_HASH = "0" * 64
CHECKPOINT_EVENT = "purge_checkpoint"


def compute_hash(*, prev_hash, occurred_at, event_type, actor_type, actor_id, referral_id, operation_id, data) -> str:
    """SHA-256 of the previous hash followed by the canonical JSON of the event."""
    canonical = json.dumps(
        {
            "occurred_at": occurred_at.isoformat(),
            "event_type": event_type,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "referral_id": str(referral_id) if referral_id else None,
            "operation_id": str(operation_id) if operation_id else None,
            "data": data,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256((prev_hash + canonical).encode()).hexdigest()


def hash_of(event) -> str:
    """Recompute a stored event's hash from its fields, to compare with the `hash` it was saved with."""
    return compute_hash(
        prev_hash=event.prev_hash,
        occurred_at=event.occurred_at,
        event_type=event.event_type,
        actor_type=event.actor_type,
        actor_id=event.actor_id,
        referral_id=event.referral_id,
        operation_id=event.operation_id,
        data=event.data,
    )
