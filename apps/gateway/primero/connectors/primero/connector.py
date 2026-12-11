"""Primero adapter. The existing HTTP client still owns API v2 transport and read-back."""

from functools import cached_property

from primero.connectors.primero.client import PrimeroClient
from primero.enums import OperationType, Step
from primero.identifiers import primero_case_uuid

from .steps import CreateSteps, UpdateSteps

_STEPS = {
    OperationType.CREATE_REFERRAL: (Step.CREATE_CASE, Step.REFER, Step.FETCH_DISPLAY_ID),
    OperationType.SEND_UPDATE: (Step.PATCH,),
}


class PrimeroConnector:
    capabilities = frozenset({"create_referral", "send_update", "progress", "reconcile", "discover", "verify"})

    def __init__(self, client=None, route_key=None):
        self._client = client
        self._route_key = route_key

    @cached_property
    def client(self):
        return self._client if self._client is not None else PrimeroClient.from_settings()

    @cached_property
    def handlers(self):
        create = CreateSteps(self.client)
        update = UpdateSteps(self.client)
        return {
            OperationType.CREATE_REFERRAL: (
                create._reconcile,
                {
                    Step.CREATE_CASE: create._step_create_case,
                    Step.REFER: create._step_refer,
                    Step.FETCH_DISPLAY_ID: create._step_fetch_display_id,
                },
            ),
            OperationType.SEND_UPDATE: (update._reconcile, {Step.PATCH: update._step_patch}),
        }

    def steps(self, operation_type):
        return _STEPS.get(operation_type, ())

    def run_step(self, step, payload, state):
        self.handlers[state.operation.type][1][step](state, payload)

    def reconcile(self, step, payload, state):
        self.handlers[state.operation.type][0](state, payload)

    def remote_id(self, source_name, source_record_id):
        if self._route_key:
            import json
            import uuid

            from primero.identifiers import uuid_namespace

            name = json.dumps([self._route_key, source_name, source_record_id], separators=(",", ":"))
            return uuid.uuid5(uuid_namespace(), name)
        return primero_case_uuid(source_name, source_record_id)

    def discover(self, module_id):
        from .schema import discover_schema

        return discover_schema(self.client, module_id)

    def check_drift(self, mapping):
        from primero.mapping.drift import check

        return check(mapping, *self.discover(mapping.module_id))

    def verify(self, payload, state):
        state.call(lambda: self.client.verify_fields_saved(state.operation.referral.primero_case_uuid, payload))

    def read_progress(self, target, mapping):
        from .progress import read_progress

        return read_progress(self.client, target, mapping)

    def health(self):
        self.client.probe()
