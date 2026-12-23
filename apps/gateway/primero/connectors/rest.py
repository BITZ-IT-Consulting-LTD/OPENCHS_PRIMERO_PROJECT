"""Single-step REST delivery with fixed request paths and deterministic reconciliation."""

import json
import os
import re
import uuid
from dataclasses import dataclass, field

import requests

from primero.callbacks.transport import UnsafeTarget
from primero.enums import UNMAPPED_PROGRESS, BusinessStatus, LinkageState, NeedsActionCode, OperationType, Step
from primero.identifiers import uuid_namespace

from . import errors
from .auth import (
    REST_MODES,
    OutboundAuth,
    OutboundAuthConfig,
    certificate_names,
    certificate_pair,
    header_allowed,
    missing_env,
)
from .base import NeedsAction, Progress
from .endpoint_policy import (
    checked_path,
    configure_session,
    endpoint_policy,
    validate_credential_bindings,
    validate_origin,
)
from .json_paths import lookup, valid_path
from .rest_schema import RestSchema, validate_contract

MAX_RESPONSE = 262_144
STEP = Step.SEND
DOTTED_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")


@dataclass(frozen=True)
class RestConfig(OutboundAuthConfig):
    """Approved settings of one REST destination (section 8, Destination connectors).

    Request paths may use `{remote_id}`; credentials and client TLS files are environment variable names.
    """

    base_url: str
    create_path: str
    update_path: str = ""
    reconcile_path: str = ""
    health_path: str = ""
    status_path: str = ""
    status_json_path: str = ""
    status_map: dict = field(default_factory=dict)
    client_cert_env: str = ""
    client_key_env: str = ""
    create_method: str = "POST"
    update_method: str = "PATCH"
    id_field: str = "id"
    response_id_path: str = "id"
    idempotency_header: str = "Idempotency-Key"
    connect_timeout: float = 5
    read_timeout: float = 15
    ca_bundle: str = ""
    success_codes: tuple = (200, 201, 204)
    conflict_codes: tuple = (409,)
    request_schema: dict = field(default_factory=dict)

    def validate(self, *, resolve=False):
        """Refuse (ValueError or UnsafeTarget) an unsafe or inconsistent configuration; `resolve` checks DNS too."""
        validate_origin(self.base_url, resolve=resolve)
        endpoint_policy()
        if self.request_schema != {}:
            validate_contract(self.request_schema)
            if "update" in self.request_schema and not self.update_path:
                raise ValueError("Configure the update path before attaching an update schema.")
        for path in (self.create_path, self.update_path, self.reconcile_path, self.health_path, self.status_path):
            if path:
                checked_path(path)
        if not self.create_path or (self.create_method == "PUT" and "{remote_id}" not in self.create_path):
            raise ValueError("Configure a create path. PUT requires a remote ID path.")
        if self.update_path and "{remote_id}" not in self.update_path:
            raise ValueError("Update path must identify the remote record.")
        if self.reconcile_path and "{remote_id}" not in self.reconcile_path:
            raise ValueError("Reconciliation path must identify the remote record.")
        if not isinstance(self.status_map, dict):
            raise ValueError("Use a JSON object to map REST progress values.")
        # Status polling is optional; once any part of it is set, all of it must be valid.
        if self.status_path or self.status_json_path or self.status_map:
            if (
                "{remote_id}" not in self.status_path
                or not valid_path(self.status_json_path)
                or not 1 <= len(self.status_map) <= 100
                or not all(
                    isinstance(key, str)
                    and 0 < len(key) <= 128
                    and isinstance(value, str)
                    and value in BusinessStatus.values
                    for key, value in self.status_map.items()
                )
            ):
                raise ValueError("Configure a record status path, JSON selector and map to gateway business statuses.")
        if "{remote_id}" in self.health_path:
            raise ValueError("Health path must be independent of a record.")
        if self.create_method not in ("POST", "PUT") or self.update_method not in ("POST", "PUT", "PATCH"):
            raise ValueError("Invalid REST write method.")
        if not header_allowed(self.idempotency_header, {"x-gateway-signature"}):
            raise ValueError("Invalid idempotency header.")
        self.validate_auth(self.base_url, REST_MODES, resolve=resolve, idempotency_header=self.idempotency_header)
        if names := certificate_names(self.client_cert_env, self.client_key_env):
            validate_credential_bindings(self.base_url, *names)
            certificate_pair(*names, allow_missing=True)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", self.id_field) or not DOTTED_FIELD.fullmatch(
            self.response_id_path
        ):
            raise ValueError("Invalid remote ID field.")
        if not (0 < self.connect_timeout <= 30 and 0 < self.read_timeout <= 120):
            raise ValueError("Destination timeouts exceed the supported range.")
        if self.ca_bundle and (not isinstance(self.ca_bundle, str) or not os.path.isabs(self.ca_bundle)):
            raise ValueError("CA bundle must be an absolute path.")
        if not self.success_codes or not all(type(c) is int and 200 <= c < 300 for c in self.success_codes):
            raise ValueError("Success codes must be HTTP 2xx.")
        if not all(type(c) is int and 400 <= c < 500 and c not in {401, 403, 429} for c in self.conflict_codes):
            raise ValueError("Conflict codes must be distinct HTTP client errors.")

    def credential_names(self):
        """Every variable name this destination reads: authentication, then the client TLS pair."""
        return self.auth_env_names() + certificate_names(self.client_cert_env, self.client_key_env)

    def missing_secrets(self):
        """The variable names this destination needs that are unset."""
        return missing_env(self.credential_names())


class RestConnector:
    """Single-step REST delivery: one `send` per Create Referral or Send Update.

    A create carries a deterministic record ID in `id_field`, and every write carries the operation ID
    in the idempotency header. An uncertain write is reconciled with a GET on `reconcile_path` before
    anything is sent again.
    """

    capabilities = frozenset({"create_referral", "send_update", "reconcile", "verify"})

    def __init__(self, config, route_key, session=None):
        config.validate()
        self.config = config
        self.route_key = route_key
        self.session = configure_session(session if session is not None else requests.Session())
        self._credentials = OutboundAuth(config, self._token_request)

    def steps(self, operation_type):
        """`send` for Create Referral, and for Send Update only when an update path is configured."""
        if operation_type == OperationType.CREATE_REFERRAL:
            return (STEP,)
        return (STEP,) if operation_type == OperationType.SEND_UPDATE and self.config.update_path else ()

    def remote_id(self, source_name, source_record_id):
        """A UUID derived from the route and the source record, stable across replays."""
        name = json.dumps([self.route_key, source_name, source_record_id], separators=(",", ":"))
        return uuid.uuid5(uuid_namespace(), name)

    def create_body(self, data, remote):
        """The create body with the remote record ID in `id_field`."""
        return {**data, self.config.id_field: str(remote)}

    def run_step(self, step, payload, state):
        """Send the create or update, then advance to done.

        A body that writes a protected or never-send target goes to needs_action. A fill-only update
        (`complete_partial_only`) reads the record first and drops targets that already hold a value. A 2xx
        answer naming another record ID is uncertain.
        """
        op = state.operation
        if step != STEP or not self.steps(op.type):
            raise NeedsAction(NeedsActionCode.VALIDATION, "unsupported_rest_operation")
        cfg = self.config
        creating = op.type == OperationType.CREATE_REFERRAL
        remote = str(op.referral.primero_case_uuid)
        method, path = (cfg.create_method, cfg.create_path) if creating else (cfg.update_method, cfg.update_path)
        data = payload.get("body")
        if not isinstance(data, dict):
            raise NeedsAction(NeedsActionCode.VALIDATION, "missing_rest_body")
        protected = state.mapping.never_send | state.mapping.protected_targets
        if data.keys() & protected or (creating and cfg.id_field in protected):
            raise NeedsAction(NeedsActionCode.VALIDATION, "protected_rest_field")
        if creating:
            data = self.create_body(data, remote)
        elif guarded := payload.get("complete_partial_only"):
            if not cfg.reconcile_path:
                raise NeedsAction(NeedsActionCode.CONFIG_MISSING_TARGET, "rest_fill_requires_readback")
            current = state.call(lambda: self._readback(remote))
            if self._response_id(current) != remote:
                raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "rest_remote_id_mismatch")
            data = {k: v for k, v in data.items() if k not in guarded or current.get(k) in (None, "", [], {})}
            if not data:
                state.advance(Step.DONE)
                return
        body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        response = state.call(
            lambda: self._request(method, path.replace("{remote_id}", remote), body=body, idem=str(op.id), write=True),
            send=True,
        )
        if response is not None and self._response_id(response) not in (None, remote):
            raise errors.UncertainError("unexpected_remote_id")
        state.advance(Step.DONE, LinkageState.REFERRED if creating else None)

    def reconcile(self, step, payload, state):
        """Decide from a read whether the uncertain write took effect (section 8.7).

        Without a reconciliation path nothing can be decided: needs_action. A missing record lets a create be
        sent again but holds an update for an operator, and a record with another ID is a UUID conflict. An
        update counts as applied only when the record shows the sent values.
        """
        if not self.config.reconcile_path:
            raise NeedsAction(NeedsActionCode.RECONCILE_AMBIGUOUS, "rest_lookup_unavailable")
        op = state.operation
        try:
            response = state.call(lambda: self._readback(op.referral.primero_case_uuid))
        except errors.NotFound:
            if op.type == OperationType.SEND_UPDATE:
                raise NeedsAction(NeedsActionCode.NOT_FOUND, "rest_record_missing") from None
            state.reconciled("absent")
            state.clear_uncertain()
            return
        if self._response_id(response) != str(op.referral.primero_case_uuid):
            raise NeedsAction(NeedsActionCode.UUID_CONFLICT, "rest_remote_id_mismatch")
        if op.type == OperationType.SEND_UPDATE and not self._update_applied(response, payload):
            # An existing record is insufficient evidence that a write took effect.
            raise NeedsAction(NeedsActionCode.RECONCILE_AMBIGUOUS, "rest_update_not_confirmed")
        state.reconciled("found")
        state.advance(Step.DONE, LinkageState.REFERRED if op.type == OperationType.CREATE_REFERRAL else None)

    def _response_id(self, response):
        for segment in self.config.response_id_path.split("."):
            response = response.get(segment) if isinstance(response, dict) else None
        return str(response) if response is not None else None

    @staticmethod
    def _matches_fields(response, payload):
        return isinstance(response, dict) and bool(payload) and all(response.get(k) == v for k, v in payload.items())

    @staticmethod
    def _update_applied(response, payload):
        data = payload.get("body") or {}
        guarded = set(payload.get("complete_partial_only") or ())
        return (
            isinstance(response, dict)
            and bool(data)
            and all(
                response.get(k) not in (None, "", [], {}) if k in guarded else response.get(k) == v
                for k, v in data.items()
            )
        )

    def _readback(self, remote):
        return self._request("GET", self.config.reconcile_path.replace("{remote_id}", str(remote)))

    def discover(self, module_id):
        """The schema from the approved request contract, built offline; REST has no recipient list."""
        return RestSchema(self.config.request_schema, self.config.id_field), None

    def check_drift(self, mapping):
        """An empty report: the schema comes from the approved configuration, not from the destination."""
        from primero.mapping.drift import DriftReport

        return DriftReport()

    def verify(self, payload, state):
        """Read the record back; FieldsNotSaved naming the fields it did not keep. Needs a read path."""
        if self.config.reconcile_path and payload:
            response = state.call(lambda: self._readback(state.operation.referral.primero_case_uuid))
            record = response if isinstance(response, dict) else {}
            unsaved = sorted(key for key, value in payload.items() if record.get(key) != value)
            if unsaved:
                raise errors.FieldsNotSaved(unsaved)

    def read_progress(self, target, mapping):
        """Map the value at `status_json_path` through `status_map` (section 8.12).

        An unknown value becomes the unmapped status. Without a status path, or when the record is missing,
        `case_found` is False.
        """
        if not self.config.status_path:
            return Progress(case_found=False)
        path = self.config.status_path.replace("{remote_id}", str(target.remote_id))
        try:
            document = self._request("GET", path)
        except errors.NotFound:
            return Progress(case_found=False)
        value = lookup(document, self.config.status_json_path)
        status = self.config.status_map.get(value, UNMAPPED_PROGRESS) if isinstance(value, str) else UNMAPPED_PROGRESS
        return Progress(business_status=status)

    def health(self):
        """GET the health path (or `/`); any answer other than 2xx raises."""
        self._request("GET", self.config.health_path or "/")

    def _token_request(self, url, **kwargs):
        return self._send("POST", url, **kwargs)

    def _request(self, method, path, *, body=None, idem=None, write=False):
        cfg = self.config
        try:
            base = validate_origin(cfg.base_url)
            checked_path(path, allow_remote_id=False)
        except (UnsafeTarget, ValueError):
            raise errors.PermanentError("destination_url_refused") from None
        retried = False
        while True:
            headers, auth = self._credentials.request(body)
            if idem:
                headers[cfg.idempotency_header] = idem
            if body is not None:
                headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json"
            try:
                return self._send(
                    method, base + path, headers=headers, auth=auth, data=body, write=write, destination=True
                )
            except errors.AuthError:
                if not self._credentials.refresh_after_401(retried):
                    raise
                retried = True

    def _send(self, method, url, *, headers, auth, data, write=False, destination=False):
        """Send one request: redirects refused, response capped at MAX_RESPONSE bytes, parsed as JSON.

        A connect timeout means nothing was sent. Any other failure, or an unreadable response, is uncertain
        on a write and retryable on a read.
        """
        cfg = self.config
        cert = certificate_pair(cfg.client_cert_env, cfg.client_key_env) if destination else None
        try:
            with self.session.request(
                method,
                url,
                headers=headers,
                auth=auth,
                data=data,
                timeout=(cfg.connect_timeout, cfg.read_timeout),
                verify=cfg.ca_bundle or True,
                allow_redirects=False,
                stream=True,
                **({"cert": cert} if cert else {}),
            ) as response:
                self._check_status(response.status_code, response.headers.get("Retry-After"), write=write)
                if response.status_code == 204:
                    return None
                content = bytearray()
                for chunk in response.iter_content(8192):
                    if len(content) + len(chunk) > MAX_RESPONSE:
                        raise ValueError("response too large")
                    content.extend(chunk)
                return json.loads(content) if content else None
        except requests.ConnectTimeout:
            raise errors.ConnectFailed("destination_connect_timeout") from None
        except (requests.RequestException, OSError, ValueError, RecursionError):
            error = errors.UncertainError if write else errors.ServerUnavailable
            raise error("destination_response_unreadable") from None

    def _check_status(self, status, retry_after, *, write):
        """Raise the ConnectorError for a status outside the accepted codes.

        401 is an auth error and 429 rate limiting. A 5xx is uncertain on a write and retryable on a read,
        and the configured conflict codes apply to writes only. Anything else is permanent.
        """
        if status in (self.config.success_codes if write else range(200, 300)):
            return
        error = errors.PermanentError
        if status == 401:
            error = errors.AuthError
        elif status == 403:
            error = errors.Forbidden
        elif write and status in self.config.conflict_codes:
            error = errors.ConflictError
        elif status == 404:
            error = errors.NotFound
        elif status == 429:
            error = errors.RateLimited
        elif status >= 500:
            error = errors.UncertainError if write else errors.ServerUnavailable
        seconds = (
            float(retry_after)
            if retry_after and retry_after.isascii() and retry_after.isdecimal() and len(retry_after) < 12
            else None
        )
        raise error("destination_http_error", http_status=status, retry_after=seconds)
