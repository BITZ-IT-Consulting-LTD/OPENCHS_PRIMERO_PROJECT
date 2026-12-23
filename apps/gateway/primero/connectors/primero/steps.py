"""Primero create, referral and update steps, including read-before-resend reconciliation."""

from primero.connectors import errors as e
from primero.connectors.base import NeedsAction, StepState
from primero.connectors.primero.client import CreateResult
from primero.enums import LinkageState, NeedsActionCode, Step, UpdateType
from primero.identifiers import gateway_notes_pattern

RECONCILE_AMBIGUOUS = NeedsActionCode.RECONCILE_AMBIGUOUS


class Steps:
    """Base of the Primero step handlers: holds the API client."""

    def __init__(self, client):
        self.client = client


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


class CreateSteps(Steps):
    # -- steps -------------------------------------------------------------------

    """Create Referral: create_case -> refer -> fetch_display_id (section 8.5).

    Each write step checks consent first. `refer` reads the case's referral list before it posts, because
    Primero does not refuse a second identical referral.
    """

    def _step_create_case(self, state: StepState, payload):
        op = state.operation
        state.check_consent()
        result = state.call(
            lambda: self.client.create_case(op.referral.primero_case_uuid, payload["case"]["data"]), send=True
        )
        if result is CreateResult.EXISTS and not self._case_is_ours(state, payload):
            raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "create_case")
        if result is CreateResult.EXISTS and self._create_readback_failed_before(op):
            # An earlier try created the case but the read-back showed lost fields. The case exists, so
            # this create answered 409. Write the create body again as a PATCH (idempotent: scalars are
            # set, subform rows merge by `unique_id`; the case is not referred yet, so nobody else has
            # edited it) and read it back: only a case whose mapped fields are all saved may be referred.
            fields = {key: value for key, value in payload["case"]["data"].items() if key != "module_id"}
            state.call(lambda: self.client.patch_case(op.referral.primero_case_uuid, fields), send=True)
        # On EXISTS the case may already carry our referral (restore, replay): the refer step
        # reads the referral list before it sends anything.
        state.advance(Step.REFER, LinkageState.CASE_CREATED)

    @staticmethod
    def _create_readback_failed_before(op) -> bool:
        return op.attempts.filter(step=Step.CREATE_CASE, error_code=e.FieldsNotSaved.CODE).exists()

    def _step_refer(self, state: StepState, payload):
        """Read, then write: never POST a referral while ours is already on the case."""
        op = state.operation
        state.check_consent()
        if getattr(op, "_refer_checked", False) is False and self._referral_present(state, payload):
            state.reconciled("found")
            state.advance(Step.FETCH_DISPLAY_ID, LinkageState.REFERRED)
            return
        try:
            state.call(
                lambda: self.client.refer_case(op.referral.primero_case_uuid, payload["referral"]["data"]),
                send=True,
            )
        except (e.Unprocessable, e.BadRequest) as exc:
            raise NeedsAction(NeedsActionCode.REFERRAL_REFUSED, exc.field or "refer") from None
        state.advance(Step.FETCH_DISPLAY_ID, LinkageState.REFERRED)

    def _step_fetch_display_id(self, state: StepState, payload):
        """Not blocking: the referral is already delivered; the display ID can be filled in later."""
        op = state.operation
        try:
            case = state.call(lambda: self.client.get_case(op.referral.primero_case_uuid, payload["readback_fields"]))
        except e.ConnectorError:
            case = None
        display_id = (case or {}).get("case_id_display")
        if display_id:
            op.referral.primero_case_display_id = str(display_id)[:64]
            op.referral.save(update_fields=["primero_case_display_id", "updated_at"])
        state.advance(Step.DONE, None)

    # -- reconciliation (section 8.7) ---------------------------------------------

    def _referral_present(self, state: StepState, payload) -> bool:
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
        op = state.operation
        wanted = payload["referral"]["data"]
        rows = state.call(lambda: self.client.list_referrals(op.referral.primero_case_uuid))
        same = [
            r
            for r in rows
            if r.get("transitioned_to") == wanted.get("transitioned_to") and r.get("service") == wanted.get("service")
        ]
        text = (wanted.get("notes") or "").strip()
        if text and any((r.get("notes") or "").strip() == text for r in same):
            return True
        pattern = gateway_notes_pattern(state.mapping.referral.get("notes_template", ""))
        if pattern and any(pattern.fullmatch((r.get("notes") or "").strip()) for r in same):
            return True
        if any(_blank(r.get("notes")) for r in same):
            raise NeedsAction(RECONCILE_AMBIGUOUS, "refer")
        return False

    def _reconcile(self, state: StepState, payload):
        """Decide from a read whether the uncertain step took effect. Errors here keep it unresolved."""
        op = state.operation
        uuid = op.referral.primero_case_uuid
        if op.step == Step.CREATE_CASE:
            case = state.call(lambda: self.client.get_case(uuid, [self._reference_field(state.mapping)]))
            if case is None:
                decision = "resend"
            elif self._matches_reference(state.mapping, case, payload):
                decision = "found"
            else:
                raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "create_case")
        elif op.step == Step.REFER:
            decision = "found" if self._referral_present(state, payload) else "resend"
            op._refer_checked = True  # the list was just read: the step need not read again
        else:
            decision = "resend"  # reads are safe to repeat

        state.reconciled(decision)
        if decision == "found":
            next_step = Step.REFER if op.step == Step.CREATE_CASE else Step.FETCH_DISPLAY_ID
            linkage = LinkageState.CASE_CREATED if op.step == Step.CREATE_CASE else LinkageState.REFERRED
            state.advance(next_step, linkage)
        else:
            state.clear_uncertain()

    def _case_is_ours(self, state: StepState, payload) -> bool:
        case = state.call(
            lambda: self.client.get_case(
                state.operation.referral.primero_case_uuid, [self._reference_field(state.mapping)]
            )
        )
        return case is not None and self._matches_reference(state.mapping, case, payload)

    def _reference_field(self, mapping) -> str:
        return mapping.reference_target or "id"

    def _matches_reference(self, mapping, case: dict, payload: dict) -> bool:
        field = mapping.reference_target
        if not field:
            return True  # the UUID itself is ours by construction
        return str(case.get(field)) == str(payload["case"]["data"].get(field))


def _is_subform(value) -> bool:
    return isinstance(value, list) and bool(value) and isinstance(value[0], dict)


class UpdateSteps(Steps):
    """Send Update: patch -> done (section 8.6). Re-referral is refused at intake.

    A PATCH merges subform rows by `unique_id`, so a repeated PATCH is harmless when every
    row carries one (the client refuses rows without). `complete_partial` must never
    overwrite what a Ministry user already entered: the current values are read first and
    non-empty targets are dropped. `correction` may overwrite (it has a required reason).
    """

    def _step_patch(self, state: StepState, payload):
        op = state.operation
        state.check_consent()
        data = payload["patch"]["data"]
        guarded = self._guarded_targets(op, payload, data)
        if guarded:
            data, dropped = self._without_existing_values(state, data, guarded)
            if dropped:
                state.reconciled("kept_existing_values", count=dropped)
            if not data:
                state.advance(Step.DONE, None)
                return
        # A permanent refusal is classified by _handle_error (needs_action).
        state.call(lambda: self.client.patch_case(op.referral.primero_case_uuid, data), send=True)
        state.advance(Step.DONE, None)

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

    def _without_existing_values(self, state: StepState, data: dict, keys: set[str]) -> tuple[dict, int]:
        """Drop the guarded targets that already hold a value in Primero."""
        current = state.call(lambda: self.client.get_case(state.operation.referral.primero_case_uuid, sorted(keys)))
        if current is None:
            raise NeedsAction(NeedsActionCode.NOT_FOUND, "patch")
        kept = {k: v for k, v in data.items() if k not in keys or _blank(current.get(k))}
        return kept, len(data) - len(kept)

    def _reconcile(self, state: StepState, payload):
        """Read the case and look for our subform `unique_id`s (or values).

        A PATCH is idempotent by `unique_id` (confirmed upstream), so when the read cannot
        show that it was applied it is safe to resend.
        """
        op = state.operation
        data = payload["patch"]["data"]
        uuid = op.referral.primero_case_uuid
        case = state.call(lambda: self.client.get_case(uuid, sorted(data)))
        if case is None:
            raise NeedsAction(NeedsActionCode.NOT_FOUND, "patch")
        guarded = self._guarded_targets(op, payload, data)
        decision = "found" if self._applied(case, data, guarded) else "resend"
        state.reconciled(decision)
        if decision == "found":
            state.advance(Step.DONE, None)
        else:
            state.clear_uncertain()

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
