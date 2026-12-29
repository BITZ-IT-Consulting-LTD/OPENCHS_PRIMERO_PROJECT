"""Reconciliation mode (System Design Document, sections 8.7 and 12.2).

`PRIMERO_RECONCILE_MODE=automatic` (default): the worker reads Primero itself to decide
whether an uncertain step took effect (the decision logic lives in the executors).

`assisted`: for a Primero integration role that is not allowed those reads. The worker
never claims an `unresolved` operation; it waits in the admin queue until an operator
confirms the outcome with a reason code (and evidence for "exists"). Nothing is resent
until then, so no duplicate case can result.
"""

from django.conf import settings

AUTOMATIC = "automatic"
ASSISTED = "assisted"
MODES = (AUTOMATIC, ASSISTED)


def reconcile_mode() -> str:
    """The configured reconciliation mode, `automatic` or `assisted`."""
    return settings.PRIMERO["RECONCILE_MODE"]


def is_assisted() -> bool:
    """True when operators, not the worker, settle `unresolved` operations."""
    return reconcile_mode() == ASSISTED


def claimable_statuses() -> tuple[str, ...]:
    """Statuses the worker may claim. `unresolved` is left to operators in assisted mode."""
    base = ("queued", "retry_wait")
    return base if is_assisted() else (*base, "unresolved")
