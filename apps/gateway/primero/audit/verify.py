"""Audit chain verification (`primero_check --audit`)."""

from dataclasses import dataclass

from primero.models import AuditEvent

from .chain import CHECKPOINT_EVENT, GENESIS_HASH, hash_of


@dataclass(frozen=True)
class ChainReport:
    events_checked: int
    first_broken_id: int | None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.first_broken_id is None


def verify_chain(batch_size: int = 1000) -> ChainReport:
    """Walk the chain in order and report the first broken link."""
    previous_hash = None
    checked = 0
    for event in AuditEvent.objects.order_by("id").iterator(chunk_size=batch_size):
        if previous_hash is None:
            if event.prev_hash != GENESIS_HASH and event.event_type != CHECKPOINT_EVENT:
                return ChainReport(checked, event.id, "chain does not start at genesis or a checkpoint")
        elif event.prev_hash != previous_hash:
            return ChainReport(checked, event.id, "previous hash does not match")
        if hash_of(event) != event.hash:
            return ChainReport(checked, event.id, "event content does not match its hash")
        previous_hash = event.hash
        checked += 1
    return ChainReport(checked, None)
