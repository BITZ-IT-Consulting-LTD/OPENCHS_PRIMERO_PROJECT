"""Delivery contract. The worker owns persistence, leases, consent and the audit trail."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeVar
from uuid import UUID

if TYPE_CHECKING:
    from primero.mapping.config import MappingConfig
    from primero.mapping.drift import DriftReport
    from primero.models import Operation

T = TypeVar("T")


class DestinationSchema(Protocol):
    """What discovery returns: the destination's mapping target fields and their allowed options."""

    fields: dict[str, dict]

    def options(self, name: str) -> dict[str, str] | None:
        """Option ID -> label for a field, or None when the options cannot be verified."""
        ...


@dataclass(frozen=True)
class ProgressTarget:
    """The remote record to read progress from, and the gateway referral reference it carries."""

    remote_id: UUID
    referral_reference: str


@dataclass(frozen=True)
class Progress:
    """What a connector could read about a delivered referral (section 8.12).

    Primero fills the referral and case statuses, a REST destination `business_status`. None means not
    known. `case_found` is False when the record is missing or the connector cannot read progress.
    """

    referral_status: str | None = None
    case_status: str | None = None
    case_found: bool = True
    business_status: str | None = None


class StepState(Protocol):
    """The worker's handle on one claimed operation while a connector runs or reconciles a step.

    Every destination call goes through `call`, so the worker keeps the lease, the consent checks and the
    attempt evidence.
    """

    operation: "Operation"
    mapping: "MappingConfig"

    def call(self, fn: Callable[[], T], *, send: bool = False) -> T:
        """Run one destination call after renewing the lease, and record the attempt (no bodies).

        `send=True` marks a write: consent and the route are checked again immediately before it.
        """
        ...

    def advance(self, step: str, linkage: str | None = None) -> None:
        """Commit the next step, and the referral's linkage state when given, with an audit event."""
        ...

    def check_consent(self) -> None:
        """Stop the run when consent no longer allows sending (cancelled, or needs_action)."""
        ...

    def clear_uncertain(self) -> None:
        """Clear the uncertain mark once reconciliation has decided the step must be sent again."""
        ...

    def reconciled(self, reason: str, *, count: int | None = None) -> None:
        """Audit a reconciliation decision for the current step, with an optional count."""
        ...


class NeedsAction(Exception):
    """Hold the operation for an operator.

    `code` is a NeedsActionCode; `detail` is a short step, field or reason name, never a submitted value.
    """

    def __init__(self, code: str, detail: str):
        super().__init__(code)
        self.code = code
        self.detail = detail


class Connector(Protocol):
    """A destination: its ordered steps, transport, discovery and read-back (section 8, Destination connectors).

    Failures are raised as NeedsAction or a ConnectorError; the worker decides what happens next.
    """

    capabilities: frozenset[str]

    def steps(self, operation_type: str) -> tuple[str, ...]:
        """Ordered steps for the operation. An empty tuple means unsupported."""
        ...

    def run_step(self, step: str, payload: dict, state: StepState) -> None:
        """Perform one step and advance `state`; returning without advancing is treated as a crash."""
        ...

    def reconcile(self, step: str, payload: dict, state: StepState) -> None:
        """Decide from a read, never a resend, whether an uncertain step took effect (section 8.7).

        Advance when it did, `clear_uncertain()` when it must be sent again, and raise NeedsAction when
        the read cannot tell.
        """
        ...

    def remote_id(self, source_name: str, source_record_id: str) -> UUID:
        """The deterministic destination record ID for a source record, so a replay finds the same record."""
        ...

    def discover(self, module_id: str) -> tuple[DestinationSchema, list[dict] | None]:
        """The destination schema, and its referral recipients or None when there is no such list."""
        ...

    def check_drift(self, mapping: "MappingConfig") -> "DriftReport":
        """Compare the mapping with the destination's current schema (section 8.4.5)."""
        ...

    def verify(self, payload: dict, state: StepState) -> None:
        """Read the record back and raise FieldsNotSaved for sent fields the destination did not keep."""
        ...

    def read_progress(self, target: ProgressTarget, mapping: "MappingConfig") -> Progress:
        """Read the referral's progress at the destination (section 8.12)."""
        ...

    def health(self) -> None:
        """Raise a ConnectorError when the destination cannot be reached."""
        ...
