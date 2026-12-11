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
from primero.audit.writer import record
from primero.client import CreateResult, PrimeroClient
from primero.client import errors as e
from primero.crypto.binding import unbind
from primero.crypto.payload import cipher
from primero.enums import (
    ActorType,
    ErrorClass,
    LinkageState,
    NeedsActionCode,
    OperationStatus,
    OperationType,
    Step,
    UpdateType,
)
from primero.identifiers import gateway_notes_pattern
from primero.mapping import drift
from primero.mapping.config import MappingConfig
from primero.models import Attempt, Operation
from primero.services.submission import consent_blocks_updates

from . import circuit
from .backoff import cap_counter, capped_retry_after, full_jitter
from .queue import POISON_CODE, LeaseLost, after, guarded_update, poison_count, poison_limit, renew_lease

log = logging.getLogger("primero.worker")

PAYLOAD_UNREADABLE = NeedsActionCode.PAYLOAD_UNREADABLE
RECONCILE_AMBIGUOUS = NeedsActionCode.RECONCILE_AMBIGUOUS


class Cancelled(Exception):
    """The operation was cancelled before anything was sent (consent withdrawn)."""


class NeedsAction(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


class BaseExecutor:
    """Shared step loop, call evidence, retry, circuit, uncertain and needs_action handling."""

    def __init__(self, client: PrimeroClient, cfg: MappingConfig, worker_id: str, drift_errors=()):
        self.client = client
        self.cfg = cfg
        self.worker_id = worker_id
        self.drift_errors = list(drift_errors)  # blocking drift findings, from the latest check (8.4.5)

    # -- entry point -------------------------------------------------------------

    def run(self, op: Operation) -> None:
        try:
            self._run(op)
        except LeaseLost:  # also when recording the outcome of an error finds the lease gone
            log.warning("operation %s: lease lost; reconciliation takes over", op.id)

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
            if op.last_error_class == ErrorClass.UNCERTAIN:
                self._reconcile(op, payload)
            while op.step != Step.DONE:
                getattr(self, f"_step_{op.step}")(op, payload)
            self._deliver(op)
        except Cancelled:
            log.info("operation %s cancelled: consent no longer allows updates", op.id)
        except NeedsAction as exc:
            self._needs_action(op, exc.code, exc.detail)
        except e.PrimeroError as exc:
            self._handle_error(op, exc)
        except LeaseLost:
            raise  # logged by run(); never treated as a crash
        except Exception as exc:  # a crash: unknown whether anything was sent, so reconcile, and cap the loop
            log.error("operation %s: unexpected %s", op.id, type(exc).__name__)
            self._crashed(op)

    def _reconcile(self, op, payload):
        raise NotImplementedError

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
        renew_lease(
            op,
            self.worker_id,
            settings.PRIMERO["LEASE_SECONDS"],
            require_live=True,
            min_remaining=settings.PRIMERO["CONNECT_TIMEOUT"] + settings.PRIMERO["READ_TIMEOUT"],
        )
        attempt = Attempt.objects.create(
            operation=op, attempt_no=op.attempt_count, step=op.step, worker_id=self.worker_id
        )
        started = time.monotonic()
        outcome, http_status, code = "ok", None, None
        try:
            return fn()
        except e.PrimeroError as exc:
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
        circuit.record_success(self.worker_id)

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

    def _handle_error(self, op, exc: e.PrimeroError):
        circuit_open = self._feed_circuit(exc)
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
            delay = max(capped_retry_after(exc.retry_after), self._jittered(op.retries_used))
            self._retry_or_fail(op, exc, delay)
            return
        # Transient: an outage pauses everything without using this operation's budget.
        if circuit_open:
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, self._outage_delay())
        else:
            delay = max(capped_retry_after(exc.retry_after), self._jittered(op.retries_used))
            self._retry_or_fail(op, exc, delay)

    def _feed_circuit(self, exc) -> bool:
        """Tell the breaker what this failure says about Primero. Returns True if it is open."""
        if isinstance(exc, e.AuthError):
            circuit.open_for_auth(self.worker_id)
            return True
        if exc.circuit_signal:  # connection failure, timeout, 502-504
            return circuit.record_transient_failure(self.worker_id)
        if exc.http_status is not None:  # a definite answer, even a 4xx: Primero is reachable
            circuit.record_reachable(self.worker_id)
        return False

    def _retry_or_fail(self, op, exc, delay):
        if op.retries_used < len(self.cfg.retry_intervals_minutes):
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, delay, use_budget=True)
        else:
            self._fail(op, exc)

    def _still_unresolved(self, op, exc, circuit_open=False):
        """Outcome unknown (or the reconciliation read failed): stay unresolved, check again later."""
        delay = self._outage_delay() if circuit_open else self._jittered(op.retries_used)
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
                next_attempt_at=after(self._jittered(op.retries_used)),
                lease_owner=None,
                lease_until=None,
            )
        except LeaseLost:
            log.warning("operation %s: lease lost while parking a crash", op.id)

    def _jittered(self, index: int) -> float:
        return full_jitter(self._interval(index))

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
        if not consent_blocks_updates(op.referral):
            return
        if op.type == OperationType.CREATE_REFERRAL and (
            op.step != Step.CREATE_CASE or op.attempts.filter(step=Step.CREATE_CASE).exists()
        ):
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


class CreateReferralExecutor(BaseExecutor):
    # -- steps -------------------------------------------------------------------

    def _step_create_case(self, op, payload):
        self._stop_if_consent_withdrawn(op)
        result = self._call(
            op, lambda: self.client.create_case(op.referral.primero_case_uuid, payload["case"]["data"]), send=True
        )
        if result is CreateResult.EXISTS and not self._case_is_ours(op, payload):
            raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "create_case")
        if result is CreateResult.EXISTS and self._create_readback_failed_before(op):
            # An earlier try created the case but the read-back showed lost fields. The case exists, so
            # this create answered 409. Write the create body again as a PATCH (idempotent: scalars are
            # set, subform rows merge by `unique_id`; the case is not referred yet, so nobody else has
            # edited it) and read it back: only a case whose mapped fields are all saved may be referred.
            fields = {key: value for key, value in payload["case"]["data"].items() if key != "module_id"}
            self._call(op, lambda: self.client.patch_case(op.referral.primero_case_uuid, fields), send=True)
        # On EXISTS the case may already carry our referral (restore, replay): the refer step
        # reads the referral list before it sends anything.
        self._advance(op, Step.REFER, LinkageState.CASE_CREATED)

    @staticmethod
    def _create_readback_failed_before(op) -> bool:
        return op.attempts.filter(step=Step.CREATE_CASE, error_code=e.FieldsNotSaved.CODE).exists()

    def _step_refer(self, op, payload):
        """Read, then write: never POST a referral while ours is already on the case."""
        self._stop_if_consent_withdrawn(op)
        if getattr(op, "_refer_checked", False) is False and self._referral_present(op, payload):
            self._record_reconciled(op, "found")
            self._advance(op, Step.FETCH_DISPLAY_ID, LinkageState.REFERRED)
            return
        try:
            self._call(
                op,
                lambda: self.client.refer_case(op.referral.primero_case_uuid, payload["referral"]["data"]),
                send=True,
            )
        except (e.Unprocessable, e.BadRequest) as exc:
            raise NeedsAction(NeedsActionCode.REFERRAL_REFUSED, exc.field or "refer") from None
        self._advance(op, Step.FETCH_DISPLAY_ID, LinkageState.REFERRED)

    def _step_fetch_display_id(self, op, payload):
        """Not blocking: the referral is already delivered; the display ID can be filled in later."""
        try:
            case = self._call(
                op, lambda: self.client.get_case(op.referral.primero_case_uuid, payload["readback_fields"])
            )
        except e.PrimeroError:
            case = None
        display_id = (case or {}).get("case_id_display")
        if display_id:
            op.referral.primero_case_display_id = str(display_id)[:64]
            op.referral.save(update_fields=["primero_case_display_id", "updated_at"])
        self._advance(op, Step.DONE, None)

    # -- reconciliation (section 8.7) ---------------------------------------------

    def _referral_present(self, op, payload) -> bool:
        """Is our own referral already on the case?

        Matches recipient, service and notes written by the gateway (the transitions list
        exposes `notes`). The notes come from the mapping's `notes_template`, which carries a
        referral_ref. A resubmission after a gateway database restore (section 10.8) gets a
        new referral_ref for the same case, so notes matching the template with *any*
        gateway referral_ref also count as ours: the case UUID is per OPENCHS referral, and a
        case gets at most one gateway referral (a second referral for the same OPENCHS case is
        refused at intake, and re-referral is not supported). A referral to the same user and
        service with other notes is somebody else's and does not match. If matching referrals
        exist but none exposes notes, nothing can be decided: needs_action.
        """
        wanted = payload["referral"]["data"]
        rows = self._call(op, lambda: self.client.list_referrals(op.referral.primero_case_uuid))
        same = [
            r
            for r in rows
            if r.get("transitioned_to") == wanted.get("transitioned_to") and r.get("service") == wanted.get("service")
        ]
        text = (wanted.get("notes") or "").strip()
        if text and any((r.get("notes") or "").strip() == text for r in same):
            return True
        pattern = gateway_notes_pattern(self.cfg.referral.get("notes_template", ""))
        if pattern and any(pattern.fullmatch((r.get("notes") or "").strip()) for r in same):
            return True
        if any(_blank(r.get("notes")) for r in same):
            raise NeedsAction(RECONCILE_AMBIGUOUS, "refer")
        return False

    def _record_reconciled(self, op, decision):
        record(
            "reconciled",
            ActorType.SYSTEM,
            self.worker_id,
            referral=op.referral,
            operation=op,
            data={"step": op.step, "reason_code": decision},
        )

    def _reconcile(self, op, payload):
        """Decide from a read whether the uncertain step took effect. Errors here keep it unresolved."""
        uuid = op.referral.primero_case_uuid
        if op.step == Step.CREATE_CASE:
            case = self._call(op, lambda: self.client.get_case(uuid, [self._reference_field()]))
            if case is None:
                decision = "resend"
            elif self._matches_reference(case, payload):
                decision = "found"
            else:
                raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "create_case")
        elif op.step == Step.REFER:
            decision = "found" if self._referral_present(op, payload) else "resend"
            op._refer_checked = True  # the list was just read: the step need not read again
        else:
            decision = "resend"  # reads are safe to repeat

        self._record_reconciled(op, decision)
        if decision == "found":
            next_step = Step.REFER if op.step == Step.CREATE_CASE else Step.FETCH_DISPLAY_ID
            linkage = LinkageState.CASE_CREATED if op.step == Step.CREATE_CASE else LinkageState.REFERRED
            self._advance(op, next_step, linkage)
        else:
            guarded_update(op, self.worker_id, last_error_class=None)

    def _case_is_ours(self, op, payload) -> bool:
        case = self._call(op, lambda: self.client.get_case(op.referral.primero_case_uuid, [self._reference_field()]))
        return case is not None and self._matches_reference(case, payload)

    def _reference_field(self) -> str:
        return self.cfg.reference_target or "id"

    def _matches_reference(self, case: dict, payload: dict) -> bool:
        field = self.cfg.reference_target
        if not field:
            return True  # the UUID itself is ours by construction
        return str(case.get(field)) == str(payload["case"]["data"].get(field))


def _is_subform(value) -> bool:
    return isinstance(value, list) and bool(value) and isinstance(value[0], dict)


class SendUpdateExecutor(BaseExecutor):
    """Send Update: patch -> done (section 8.6). Re-referral is refused at intake.

    A PATCH merges subform rows by `unique_id`, so a repeated PATCH is harmless when every
    row carries one (the client refuses rows without). `complete_partial` must never
    overwrite what a Ministry user already entered: the current values are read first and
    non-empty targets are dropped. `correction` may overwrite (it has a required reason).
    """

    def _step_patch(self, op, payload):
        self._stop_if_consent_withdrawn(op)
        data = payload["patch"]["data"]
        guarded = self._guarded_targets(op, payload, data)
        if guarded:
            data, dropped = self._without_existing_values(op, data, guarded)
            if dropped:
                record(
                    "reconciled",
                    ActorType.SYSTEM,
                    self.worker_id,
                    referral=op.referral,
                    operation=op,
                    data={"step": op.step, "reason_code": "kept_existing_values", "count": dropped},
                )
            if not data:
                self._advance(op, Step.DONE, None)
                return
        # A permanent refusal is classified by _handle_error (needs_action).
        self._call(op, lambda: self.client.patch_case(op.referral.primero_case_uuid, data), send=True)
        self._advance(op, Step.DONE, None)

    @staticmethod
    def _guarded_targets(op, payload, data: dict) -> set[str]:
        """Targets that must never overwrite a value already in Primero.

        complete_partial: every scalar. Any update type: the targets the mapping marks
        `complete_partial_only` (identity fields). `correction` (with its reason) may overwrite.
        """
        scalars = {key for key, value in data.items() if not _is_subform(value)}
        if op.update_type == UpdateType.COMPLETE_PARTIAL:
            return scalars
        return scalars & set(payload.get("complete_partial_only") or [])

    def _without_existing_values(self, op, data: dict, keys: set[str]) -> tuple[dict, int]:
        """Drop the guarded targets that already hold a value in Primero."""
        current = self._call(op, lambda: self.client.get_case(op.referral.primero_case_uuid, sorted(keys)))
        if current is None:
            raise NeedsAction(NeedsActionCode.NOT_FOUND, "patch")
        kept = {k: v for k, v in data.items() if k not in keys or _blank(current.get(k))}
        return kept, len(data) - len(kept)

    def _reconcile(self, op, payload):
        """Read the case and look for our subform `unique_id`s (or values).

        A PATCH is idempotent by `unique_id` (confirmed upstream), so when the read cannot
        show that it was applied it is safe to resend.
        """
        data = payload["patch"]["data"]
        uuid = op.referral.primero_case_uuid
        case = self._call(op, lambda: self.client.get_case(uuid, sorted(data)))
        if case is None:
            raise NeedsAction(NeedsActionCode.NOT_FOUND, "patch")
        guarded = self._guarded_targets(op, payload, data)
        decision = "found" if self._applied(case, data, guarded) else "resend"
        record(
            "reconciled",
            ActorType.SYSTEM,
            self.worker_id,
            referral=op.referral,
            operation=op,
            data={"step": op.step, "reason_code": decision},
        )
        if decision == "found":
            self._advance(op, Step.DONE, None)
        else:
            guarded_update(op, self.worker_id, last_error_class=None)

    @staticmethod
    def _applied(case: dict, data: dict, guarded: frozenset | set = frozenset()) -> bool:
        for key, wanted in data.items():
            have = case.get(key)
            if _is_subform(wanted):
                present = {r.get("unique_id") for r in have or [] if isinstance(r, dict)}
                if not {r["unique_id"] for r in wanted if isinstance(r, dict)} <= present:
                    return False
            elif key in guarded:
                if _blank(have):  # still empty: the fill-only update has not filled it
                    return False
            elif have != wanted:
                return False
        return True
