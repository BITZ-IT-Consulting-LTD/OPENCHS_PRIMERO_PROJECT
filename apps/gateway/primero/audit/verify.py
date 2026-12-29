"""Audit chain verification (`primero_check --audit` and the daily scheduler job)."""

from dataclasses import dataclass

from primero.models import AuditEvent

from .chain import CHECKPOINT_EVENT, GENESIS_HASH, hash_of


@dataclass(frozen=True)
class ChainReport:
    """Outcome of a chain walk: events checked, and the first broken event's id and reason (None when whole)."""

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
            if event.prev_hash != GENESIS_HASH and event.event_type != CHECKPOINT_EVENT and not _checkpointed(event):
                return ChainReport(checked, event.id, "chain does not start at genesis or a checkpoint")
        elif event.prev_hash != previous_hash:
            return ChainReport(checked, event.id, "previous hash does not match")
        if hash_of(event) != event.hash:
            return ChainReport(checked, event.id, "event content does not match its hash")
        previous_hash = event.hash
        checked += 1
    return ChainReport(checked, None)


ALERT_KEY = "audit_chain_broken"


def verify_and_alert() -> ChainReport:
    """Verify the chain; open the `audit_chain_broken` alert when it is broken, resolve it when it is whole."""
    from primero.alerts import raise_alert, resolve_alert

    report = verify_chain()
    if report.ok:
        resolve_alert(ALERT_KEY)
    else:
        raise_alert(ALERT_KEY, ALERT_KEY)
    return report


def _checkpointed(first) -> bool:
    """The oldest remaining event follows rows removed by a purge that left a checkpoint naming them."""
    return AuditEvent.objects.filter(
        event_type=CHECKPOINT_EVENT, id__gt=first.id, data__last_purged_hash=first.prev_hash
    ).exists()
