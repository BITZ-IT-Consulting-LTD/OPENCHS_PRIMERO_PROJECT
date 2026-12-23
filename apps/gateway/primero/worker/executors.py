"""Executors and outcome handling (System Design Document, sections 8.5, 8.7, 10).

Steps: create_case -> refer -> fetch_display_id -> done. The step is committed after
each success, so a crash or retry resumes where it stopped and never repeats a
completed call. An uncertain outcome is reconciled with a read before anything is
sent again, so a lost response can never produce a second case or a second referral.

Primero has no uniqueness check on referrals, so `refer` is always "read, then write":
the case's referral list is read first (on every entry path: fresh create, 409 after a
restore, retry, operator resolve) and the POST is sent only when our own referral is
absent. Any 5xx or timeout on that POST is uncertain and is reconciled, never resent.
"""

import logging
import time

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Now

from primero.alerts import raise_alert
from primero.api.errors import ApiError
from primero.audit.writer import record
from primero.connectors import errors as e
from primero.connectors.base import Connector, NeedsAction
from primero.crypto.binding import unbind
from primero.crypto.payload import cipher
from primero.destinations import LEGACY_DESTINATION
from primero.enums import (
    ActorType,
    ErrorClass,
    NeedsActionCode,
    OperationStatus,
    OperationType,
    Step,
)
from primero.mapping import activation, drift
from primero.mapping.config import MappingConfig, MappingConfigError
from primero.models import Attempt, Operation, Route
from primero.services.routes import checked_profile
from primero.services.submission import consent_blocks_updates

from . import circuit
from .backoff import cap_counter, capped_retry_after, full_jitter
from .queue import POISON_CODE, LeaseLost, after, guarded_update, poison_count, poison_limit, renew_lease

log = logging.getLogger("primero.worker")

PAYLOAD_UNREADABLE = NeedsActionCode.PAYLOAD_UNREADABLE


class Cancelled(Exception):
    """The operation was cancelled before anything was sent (consent withdrawn)."""


class OperationExecutor:
    """Shared step loop, call evidence, retry, circuit, uncertain and needs_action handling."""

    def __init__(
        self, connector: Connector, cfg: MappingConfig | None, worker_id: str, drift_errors=(), *, connection=None
    ):
        self.connector = connector
        self.connection = connection
        self.cfg = cfg
        self.worker_id = worker_id
        self.drift_errors = list(drift_errors)  # blocking drift findings, from the latest check (8.4.5)

    # -- entry point -------------------------------------------------------------

    def run(self, op: Operation) -> None:
        """Take one claimed operation through its remaining steps, or park it with the outcome.

        An operation left uncertain by an earlier attempt is reconciled before any step runs. A lost
        lease ends the run quietly: the sweeper and reconciliation take over (section 9.2). A routed
        operation uses its own mapping snapshot; the default mapping is restored afterwards.
        """
        default_mapping = self.cfg
        try:
            self._run(op)
        except LeaseLost:  # also when recording the outcome of an error finds the lease gone
            log.warning("operation %s: lease lost; reconciliation takes over", op.id)
        finally:
            self.cfg = default_mapping

    def _run(self, op: Operation) -> None:
        try:
            try:
                payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
            except Exception:  # an unreadable payload is permanent for this operation, not a worker crash
                raise NeedsAction(PAYLOAD_UNREADABLE, "decrypt") from None
            try:
                payload = unbind(payload, op.id, op.referral.primero_case_uuid)
            except ValueError:
                raise NeedsAction(PAYLOAD_UNREADABLE, "binding") from None
            self._stop_if_drift_affects(op, payload)
            if op.routing_scope:
                try:
                    self.cfg = activation.load_snapshot(op.mapping_hash)
                except MappingConfigError:
                    raise NeedsAction(NeedsActionCode.CONFIG_MISSING_TARGET, "route_mapping_snapshot_missing") from None
            if self.cfg is None:
                raise NeedsAction(NeedsActionCode.CONFIG_MISSING_TARGET, "mapping_snapshot_missing")
            state = ExecutionState(self, op, self.cfg)
            if op.last_error_class == ErrorClass.UNCERTAIN:
                self.connector.reconcile(op.step, payload, state)
            while op.step != Step.DONE:
                step = op.step
                self.connector.run_step(step, payload, state)
                if op.step == step:
                    raise RuntimeError("Connector returned without advancing the delivery step")
            self._deliver(op)
        except Cancelled:
            log.info("operation %s cancelled: consent no longer allows updates", op.id)
        except NeedsAction as exc:
            self._needs_action(op, exc.code, exc.detail)
        except e.ConnectorError as exc:
            self._handle_error(op, exc)
        except LeaseLost:
            raise  # logged by run(); never treated as a crash
        except Exception as exc:  # a crash: unknown whether anything was sent, so reconcile, and cap the loop
            log.error("operation %s: unexpected %s", op.id, type(exc).__name__)
            self._crashed(op)

    def _stop_if_drift_affects(self, op, payload):
        """Hold this operation when a drift finding affects what it would send (section 8.4.5).

        Checked before anything is read or sent. The operation goes to needs_action
        (`mapping_drift`) and is queued again by the drift check once its findings are gone.
        """
        refs = drift.affecting(self.drift_errors, op, payload)
        if not refs:
            return
        if op.referral.emergency:
            log.error("operation %s (emergency referral) held by mapping drift: %s", op.id, ", ".join(refs))
        raise NeedsAction(NeedsActionCode.MAPPING_DRIFT, drift.drift_detail(refs))

    # -- state changes ------------------------------------------------------------

    def _call(self, op, fn, *, send=False):
        """Run one Primero call and keep evidence of it (no bodies).

        With `send` (a call that writes), consent is checked once more immediately before the
        lease renewal, so the gap between the last consent check and the request is as short as
        it can be (a request already on the wire cannot be recalled, section 11.1).

        The lease is renewed first (heartbeat) and must still be ours and live: a worker that
        stalled past its lease never sends. LeaseLost then ends the run before any request.
        """
        if send:
            self._stop_if_consent_withdrawn(op)
            if (
                op.destination_id
                and op.destination_id != LEGACY_DESTINATION
                and not Route.objects.filter(
                    pk=op.route_id,
                    enabled=True,
                    destination__enabled=True,
                    destination_id=op.destination_id,
                    source_id=op.client_id,
                    operation_types__contains=[op.type],
                )
                .exclude(approved_by="")
                .exclude(data_sharing_reference="")
                .exists()
            ):
                raise NeedsAction(NeedsActionCode.VALIDATION, "destination_route_inactive")
        timeout = (
            self.connection.connect_timeout + self.connection.read_timeout
            if self.connection
            else settings.PRIMERO["CONNECT_TIMEOUT"] + settings.PRIMERO["READ_TIMEOUT"]
        )
        renew_lease(
            op,
            self.worker_id,
            settings.PRIMERO["LEASE_SECONDS"],
            require_live=True,
            min_remaining=timeout,
        )
        attempt = Attempt.objects.create(
            operation=op, attempt_no=op.attempt_count, step=op.step, worker_id=self.worker_id
        )
        started = time.monotonic()
        outcome, http_status, code = "ok", None, None
        try:
            return fn()
        except e.ConnectorError as exc:
            outcome, http_status, code = exc.error_class, exc.http_status, (exc.code or exc.reason)[:64]
            raise
        finally:
            Attempt.objects.filter(pk=attempt.pk).update(
                finished_at=Now(),
                outcome=outcome,
                http_status=http_status,
                error_code=code,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

    def _advance(self, op, step, linkage):
        with transaction.atomic():
            guarded_update(op, self.worker_id, step=step, last_error_class=None)
            if linkage:
                op.referral.linkage_state = linkage
                op.referral.save(update_fields=["linkage_state", "updated_at"])
            record(
                "step_succeeded",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": step},
            )
        circuit.record_success(self.worker_id, op.destination_id or LEGACY_DESTINATION)

    def _deliver(self, op):
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=OperationStatus.DELIVERED,
                completed_at=Now(),
                payload_ciphertext=None,
                lease_owner=None,
                lease_until=None,
                needs_action_code=None,
                needs_action_detail=None,
            )
            record(
                "delivered",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"status": OperationStatus.DELIVERED, "attempt_no": op.attempt_count},
            )
        log.info("operation %s delivered", op.id)

    def _handle_error(self, op, exc: e.ConnectorError):
        circuit_open = self._feed_circuit(op, exc)
        if isinstance(exc, e.AuthError) and op.last_error_class != ErrorClass.UNCERTAIN:
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.AUTH, exc, 0)
            return
        if op.last_error_class == ErrorClass.UNCERTAIN and not isinstance(exc, e.PermanentError):
            # Still not known whether the earlier call took effect: never fall back to a blind resend.
            self._still_unresolved(op, exc, circuit_open)
            return
        if isinstance(exc, (e.UncertainError, e.ConflictError)):
            self._still_unresolved(op, exc, circuit_open)
            return
        if isinstance(exc, e.PermanentError):
            if isinstance(exc, e.FieldsNotSaved):
                code = NeedsActionCode.FIELDS_NOT_SAVED
            elif isinstance(exc, e.Forbidden):
                code = NeedsActionCode.FORBIDDEN
            elif isinstance(exc, e.NotFound):
                code = NeedsActionCode.NOT_FOUND
            else:
                code = NeedsActionCode.VALIDATION
            self._needs_action(op, code, exc.field or op.step, exc)
            return
        if isinstance(exc, e.RateLimited):
            # The server is up but asks us to slow down: honour Retry-After (capped) and spend budget.
            delay = max(capped_retry_after(exc.retry_after), self._retry_delay(op.retries_used))
            self._retry_or_fail(op, exc, delay)
            return
        # Transient: an outage pauses everything without using this operation's budget.
        if circuit_open:
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, self._outage_delay())
        else:
            delay = max(capped_retry_after(exc.retry_after), self._retry_delay(op.retries_used))
            self._retry_or_fail(op, exc, delay)

    def _feed_circuit(self, op, exc) -> bool:
        """Tell the breaker what this failure says about Primero. Returns True if it is open."""
        if isinstance(exc, e.AuthError):
            circuit.open_for_auth(self.worker_id, op.destination_id or LEGACY_DESTINATION)
            return True
        if exc.circuit_signal:  # connection failure, timeout, 502-504
            return circuit.record_transient_failure(self.worker_id, op.destination_id or LEGACY_DESTINATION)
        if exc.http_status is not None:  # a definite answer, even a 4xx: Primero is reachable
            circuit.record_reachable(self.worker_id, op.destination_id or LEGACY_DESTINATION)
        return False

    def _retry_or_fail(self, op, exc, delay):
        if op.retries_used < len(self.cfg.retry_intervals_minutes):
            with transaction.atomic():
                number = op.retries_used + 1
                self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, delay, use_budget=True)
                record(
                    "retry_scheduled",
                    ActorType.SYSTEM,
                    self.worker_id,
                    referral=op.referral,
                    operation=op,
                    data={"step": op.step, "attempt_no": number, "duration_seconds": int(delay)},
                )
        else:
            self._fail(op, exc)

    def _still_unresolved(self, op, exc, circuit_open=False):
        """Outcome unknown (or the reconciliation read failed): stay unresolved, check again later."""
        delay = self._outage_delay() if circuit_open else self._retry_delay(op.retries_used)
        self._park(op, OperationStatus.UNRESOLVED, ErrorClass.UNCERTAIN, exc, delay, use_budget=not circuit_open)

    def _crashed(self, op):
        """Unexpected exception: park as unresolved, or as needs_action once it keeps happening."""
        try:
            step = op.step
            record(
                "marked_unresolved",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": step, "reason_code": "unexpected_error"},
            )
            if poison_count(op.id) >= poison_limit():
                self._needs_action(op, POISON_CODE, f"{step}: crashed {poison_limit()} times")
                return
            guarded_update(
                op,
                self.worker_id,
                status=OperationStatus.UNRESOLVED,
                last_error_class=ErrorClass.UNCERTAIN,
                next_attempt_at=after(self._retry_delay(op.retries_used)),
                lease_owner=None,
                lease_until=None,
            )
        except LeaseLost:
            log.warning("operation %s: lease lost while parking a crash", op.id)

    def _retry_delay(self, index: int) -> float:
        """Seconds to wait before retry `index`: the exact configured interval, jittered only on opt-in."""
        interval = self._interval(index)
        return full_jitter(interval) if self.cfg.retry_jitter else interval

    def _outage_delay(self) -> float:
        return full_jitter(settings.PRIMERO["CIRCUIT_COOLDOWN_SECONDS"])

    def _park(self, op, status, error_class, exc, delay_seconds, use_budget=False):
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=status,
                last_error_class=error_class,
                last_http_status=exc.http_status,
                next_attempt_at=after(delay_seconds),
                retries_used=cap_counter(op.retries_used + (1 if use_budget else 0)),
                lease_owner=None,
                lease_until=None,
            )
            event = "marked_unresolved" if status == OperationStatus.UNRESOLVED else "attempt_failed"
            record(
                event,
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "error_class": error_class, "http_status": exc.http_status},
            )
        log.info("operation %s -> %s (%s at %s)", op.id, status, error_class, op.step)

    def _needs_action(self, op, code, detail, exc=None):
        # A drift hold says nothing about an earlier call: keep `last_error_class`, so an operation
        # that needs reconciliation still reconciles before anything is sent when it resumes.
        error_class = (
            {}
            if code == NeedsActionCode.MAPPING_DRIFT
            else {"last_error_class": ErrorClass.UNCERTAIN if code == POISON_CODE else ErrorClass.PERMANENT}
        )
        try:
            with transaction.atomic():
                guarded_update(
                    op,
                    self.worker_id,
                    status=OperationStatus.NEEDS_ACTION,
                    needs_action_code=code,
                    needs_action_detail=str(detail)[:300],
                    last_http_status=getattr(exc, "http_status", None),
                    lease_owner=None,
                    lease_until=None,
                    **error_class,
                )
                record(
                    "needs_action",
                    ActorType.SYSTEM,
                    self.worker_id,
                    referral=op.referral,
                    operation=op,
                    data={
                        "step": op.step,
                        "needs_action_code": code,
                        "emergency": bool(op.referral.emergency),
                        **({"fields": exc.fields} if isinstance(exc, e.FieldsNotSaved) else {}),
                    },
                )
        except LeaseLost:
            log.warning("operation %s: lease lost while recording needs_action", op.id)
            return
        raise_alert("needs_action", f"needs_action:{op.id}")
        log.warning("operation %s needs action (%s at %s)", op.id, code, op.step)

    def _fail(self, op, exc):
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=OperationStatus.FAILED,
                failed_at=Now(),
                last_error_class=ErrorClass.TRANSIENT,
                last_http_status=exc.http_status,
                lease_owner=None,
                lease_until=None,
            )
            record(
                "failed",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "error_class": exc.error_class, "attempt_no": op.attempt_count},
            )
        raise_alert("operation_failed", f"failed:{op.id}")
        log.warning("operation %s failed after %d retries", op.id, op.retries_used)

    def _stop_if_consent_withdrawn(self, op):
        """Consent is re-checked at send time (v2.9 7.3): withdrawn or declined consent stops sending.

        Nothing was sent yet for this operation: it is cancelled. A create whose case may already
        exist in Primero (an earlier create attempt, or the refer step) is held as needs_action for
        an operator instead; it is never referred. Delivered data is never recalled.
        """
        op.referral.refresh_from_db()
        if op.routing_scope:
            try:
                profile = checked_profile(op.referral.route)
            except ApiError:
                raise NeedsAction(NeedsActionCode.VALIDATION, "route_configuration") from None
            if op.referral.lawful_basis == "vital_interests" and not profile.allow_vital_interests:
                raise NeedsAction(NeedsActionCode.VALIDATION, "vital_interests_not_allowed")
        if not consent_blocks_updates(op.referral):
            return
        if op.type == OperationType.CREATE_REFERRAL:
            first_step = self.connector.steps(op.type)[0]
            if op.step != first_step or op.attempts.filter(step=first_step).exists():
                raise NeedsAction(NeedsActionCode.CONSENT_WITHDRAWN, op.step)
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=OperationStatus.CANCELLED,
                payload_ciphertext=None,
                lease_owner=None,
                lease_until=None,
            )
            record(
                "cancelled",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "reason_code": "consent_withdrawn"},
            )
        raise Cancelled

    def _interval(self, index: int) -> float:
        intervals = self.cfg.retry_intervals_minutes
        return intervals[min(index, len(intervals) - 1)] * 60


class ExecutionState:
    """Bind connector calls to one claimed row so all writes use the same guards."""

    def __init__(self, executor: OperationExecutor, operation: Operation, mapping: MappingConfig):
        self.executor = executor
        self.operation = operation
        self.mapping = mapping

    def call(self, fn, *, send=False):
        """Make one Primero call under a live lease, with attempt evidence; `send` marks a write."""
        return self.executor._call(self.operation, fn, send=send)

    def advance(self, step, linkage=None):
        """Commit the next step (and any new linkage state) while the lease is still held."""
        self.executor._advance(self.operation, step, linkage)

    def check_consent(self):
        """Stop here if consent no longer allows sending (raises Cancelled or NeedsAction)."""
        self.executor._stop_if_consent_withdrawn(self.operation)

    def clear_uncertain(self):
        """Clear the uncertain mark once a read showed the earlier call did not take effect, so the step runs again."""
        guarded_update(self.operation, self.executor.worker_id, last_error_class=None)

    def reconciled(self, reason, *, count=None):
        """Audit a reconciliation decision with its reason code and an optional count."""
        op = self.operation
        data = {"step": op.step, "reason_code": reason}
        if count is not None:
            data["count"] = count
        record("reconciled", ActorType.SYSTEM, self.executor.worker_id, referral=op.referral, operation=op, data=data)
