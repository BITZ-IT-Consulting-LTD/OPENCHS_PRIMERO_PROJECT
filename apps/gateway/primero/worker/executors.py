"""Executors and outcome handling (System Design Document, sections 8.5, 8.7, 10).

Steps: create_case -> refer -> fetch_display_id -> done. The step is committed after
each success, so a crash or retry resumes where it stopped and never repeats a
completed call. An uncertain outcome is reconciled with a read before anything is
sent again, so a lost response can never produce a second case.
"""

import logging
import time

from django.db import transaction
from django.db.models.functions import Now

from primero.alerts import raise_alert
from primero.audit.writer import record
from primero.client import CreateResult, PrimeroClient
from primero.client import errors as e
from primero.crypto.payload import cipher
from primero.enums import (
    ActorType,
    ErrorClass,
    LinkageState,
    NeedsActionCode,
    OperationStatus,
    Step,
)
from primero.mapping.config import MappingConfig
from primero.models import Attempt, Operation

from . import circuit
from .queue import LeaseLost, after, guarded_update

log = logging.getLogger("primero.worker")


class NeedsAction(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(code)
        self.code = code
        self.detail = detail


class BaseExecutor:
    """Shared step loop, call evidence, retry, circuit, uncertain and needs_action handling."""

    def __init__(self, client: PrimeroClient, cfg: MappingConfig, worker_id: str):
        self.client = client
        self.cfg = cfg
        self.worker_id = worker_id

    # -- entry point -------------------------------------------------------------

    def run(self, op: Operation) -> None:
        payload = cipher().decrypt(op.payload_ciphertext, op.payload_key_id)
        try:
            if op.last_error_class == ErrorClass.UNCERTAIN:
                self._reconcile(op, payload)
            while op.step != Step.DONE:
                getattr(self, f"_step_{op.step}")(op, payload)
            self._deliver(op)
        except NeedsAction as exc:
            self._needs_action(op, exc.code, exc.detail)
        except e.PrimeroError as exc:
            self._handle_error(op, exc)
        except LeaseLost:
            log.warning("operation %s: lease lost; reconciliation takes over", op.id)

    def _reconcile(self, op, payload):
        raise NotImplementedError

    # -- state changes ------------------------------------------------------------

    def _call(self, op, fn):
        """Run one Primero call and keep evidence of it (no bodies)."""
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
        if isinstance(exc, e.AuthError):
            circuit.open_for_auth(self.worker_id)
        if op.last_error_class == ErrorClass.UNCERTAIN and not isinstance(exc, e.PermanentError):
            # Still not known whether the earlier call took effect: never fall back to a blind resend.
            self._still_unresolved(op, exc)
            return
        if isinstance(exc, (e.UncertainError, e.ConflictError)):
            self._park(op, OperationStatus.UNRESOLVED, ErrorClass.UNCERTAIN, exc, self._interval(op.retries_used))
            return
        if isinstance(exc, e.AuthError):
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.AUTH, exc, 0)
            return
        if isinstance(exc, e.PermanentError):
            code = (
                NeedsActionCode.FORBIDDEN
                if isinstance(exc, e.Forbidden)
                else (NeedsActionCode.NOT_FOUND if isinstance(exc, e.NotFound) else NeedsActionCode.VALIDATION)
            )
            self._needs_action(op, code, exc.field or op.step, exc)
            return

        # Transient: an outage pauses everything without using this operation's budget.
        if circuit.record_transient_failure(self.worker_id):
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, 0)
        elif isinstance(exc, e.RateLimited) and exc.retry_after:
            self._park(op, OperationStatus.RETRY_WAIT, ErrorClass.TRANSIENT, exc, exc.retry_after)
        elif op.retries_used < len(self.cfg.retry_intervals_minutes):
            self._park(
                op,
                OperationStatus.RETRY_WAIT,
                ErrorClass.TRANSIENT,
                exc,
                self._interval(op.retries_used),
                use_budget=True,
            )
        else:
            self._fail(op, exc)

    def _still_unresolved(self, op, exc):
        """The reconciliation read itself failed: stay unresolved and check again later."""
        delay = self._interval(op.retries_used)
        self._park(op, OperationStatus.UNRESOLVED, ErrorClass.UNCERTAIN, exc, delay, use_budget=True)

    def _park(self, op, status, error_class, exc, delay_seconds, use_budget=False):
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=status,
                last_error_class=error_class,
                last_http_status=exc.http_status,
                next_attempt_at=after(delay_seconds),
                retries_used=op.retries_used + (1 if use_budget else 0),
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
        with transaction.atomic():
            guarded_update(
                op,
                self.worker_id,
                status=OperationStatus.NEEDS_ACTION,
                needs_action_code=code,
                needs_action_detail=str(detail)[:300],
                last_error_class=ErrorClass.PERMANENT,
                last_http_status=getattr(exc, "http_status", None),
                lease_owner=None,
                lease_until=None,
            )
            record(
                "needs_action",
                ActorType.SYSTEM,
                self.worker_id,
                referral=op.referral,
                operation=op,
                data={"step": op.step, "needs_action_code": code},
            )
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

    def _interval(self, index: int) -> float:
        intervals = self.cfg.retry_intervals_minutes
        return intervals[min(index, len(intervals) - 1)] * 60


class CreateReferralExecutor(BaseExecutor):
    # -- steps -------------------------------------------------------------------

    def _step_create_case(self, op, payload):
        result = self._call(op, lambda: self.client.create_case(op.referral.primero_case_uuid, payload["case"]["data"]))
        if result is CreateResult.EXISTS and not self._case_is_ours(op, payload):
            raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "create_case")
        self._advance(op, Step.REFER, LinkageState.CASE_CREATED)

    def _step_refer(self, op, payload):
        try:
            self._call(op, lambda: self.client.refer_case(op.referral.primero_case_uuid, payload["referral"]["data"]))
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
            wanted = payload["referral"]["data"]
            referrals = self._call(op, lambda: self.client.list_referrals(uuid))
            found = any(
                r.get("transitioned_to") == wanted["transitioned_to"] and r.get("service") == wanted["service"]
                for r in referrals
            )
            decision = "found" if found else "resend"
        else:
            decision = "resend"  # reads are safe to repeat

        record(
            "reconciled",
            ActorType.SYSTEM,
            self.worker_id,
            referral=op.referral,
            operation=op,
            data={"step": op.step, "reason_code": decision},
        )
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


class SendUpdateExecutor(BaseExecutor):
    """Send Update: patch -> done (section 8.6). Re-referral is refused at intake."""

    def _step_patch(self, op, payload):
        # A permanent refusal is classified by _handle_error (needs_action).
        self._call(op, lambda: self.client.patch_case(op.referral.primero_case_uuid, payload["patch"]["data"]))
        self._advance(op, Step.DONE, None)

    def _reconcile(self, op, payload):
        """Read the case and look for our subform `unique_id`s (or values); never resend blindly."""
        data = payload["patch"]["data"]
        uuid = op.referral.primero_case_uuid
        case = self._call(op, lambda: self.client.get_case(uuid, sorted(data)))
        if case is None:
            raise NeedsAction(NeedsActionCode.NOT_FOUND, "patch")
        decision = "found" if self._applied(case, data) else "resend"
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
    def _applied(case: dict, data: dict) -> bool:
        for key, wanted in data.items():
            have = case.get(key)
            if isinstance(wanted, list) and wanted and isinstance(wanted[0], dict) and "unique_id" in wanted[0]:
                present = {r.get("unique_id") for r in have or [] if isinstance(r, dict)}
                if not {r["unique_id"] for r in wanted} <= present:
                    return False
            elif have != wanted:
                return False
        return True
