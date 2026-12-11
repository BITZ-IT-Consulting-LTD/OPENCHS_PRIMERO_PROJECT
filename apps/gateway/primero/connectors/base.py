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
    fields: dict[str, dict]

    def options(self, name: str) -> dict[str, str] | None: ...


@dataclass(frozen=True)
class ProgressTarget:
    remote_id: UUID
    referral_reference: str


@dataclass(frozen=True)
class Progress:
    referral_status: str | None = None
    case_status: str | None = None
    case_found: bool = True
    business_status: str | None = None


class StepState(Protocol):
    operation: "Operation"
    mapping: "MappingConfig"

    def call(self, fn: Callable[[], T], *, send: bool = False) -> T: ...

    def advance(self, step: str, linkage: str | None = None) -> None: ...

    def check_consent(self) -> None: ...

    def clear_uncertain(self) -> None: ...

    def reconciled(self, reason: str, *, count: int | None = None) -> None: ...


class NeedsAction(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(code)
        self.code = code
        self.detail = detail


class Connector(Protocol):
    capabilities: frozenset[str]

    def steps(self, operation_type: str) -> tuple[str, ...]:
        """Ordered steps for the operation. An empty tuple means unsupported."""
        ...

    def run_step(self, step: str, payload: dict, state: StepState) -> None: ...

    def reconcile(self, step: str, payload: dict, state: StepState) -> None: ...

    def remote_id(self, source_name: str, source_record_id: str) -> UUID: ...

    def discover(self, module_id: str) -> tuple[DestinationSchema, list[dict] | None]: ...

    def check_drift(self, mapping: "MappingConfig") -> "DriftReport": ...

    def verify(self, payload: dict, state: StepState) -> None: ...

    def read_progress(self, target: ProgressTarget, mapping: "MappingConfig") -> Progress: ...

    def health(self) -> None: ...
