"""Single-step REST delivery with fixed request paths and deterministic reconciliation."""

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field

import requests

from primero.callbacks.transport import UnsafeTarget
from primero.enums import LinkageState, NeedsActionCode, OperationType, Step
from primero.identifiers import uuid_namespace
from primero.notify import sign

from . import errors
from .base import NeedsAction, Progress
from .endpoint_policy import (
    checked_path,
    configure_session,
    endpoint_policy,
    validate_credential_bindings,
    validate_origin,
)
from .rest_schema import RestSchema, validate_contract

MAX_RESPONSE = 262_144
STEP = Step.SEND
DOTTED_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
RESERVED_HEADERS = {
    "authorization",
    "connection",
    "content-length",
    "content-type",
    "cookie",
    "host",
    "proxy-authorization",
    "transfer-encoding",
    "x-gateway-signature",
}


@dataclass(frozen=True)
class RestConfig:
    base_url: str
    create_path: str
    update_path: str = ""
    reconcile_path: str = ""
    health_path: str = ""
    auth_mode: str = "none"
    secret_env: str = ""
    username_env: str = ""
    token_url: str = ""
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
        validate_origin(self.base_url, resolve=resolve)
        endpoint_policy()
        if self.request_schema != {}:
            validate_contract(self.request_schema)
            if "update" in self.request_schema and not self.update_path:
                raise ValueError("Configure the update path before attaching an update schema.")
        if self.token_url and self.auth_mode != "oauth":
            raise ValueError("Token URL is only used by OAuth.")
        for path in (self.create_path, self.update_path, self.reconcile_path, self.health_path):
            if path:
                checked_path(path)
        if not self.create_path or (self.create_method == "PUT" and "{remote_id}" not in self.create_path):
            raise ValueError("Configure a create path. PUT requires a remote ID path.")
        if self.update_path and "{remote_id}" not in self.update_path:
            raise ValueError("Update path must identify the remote record.")
        if self.reconcile_path and "{remote_id}" not in self.reconcile_path:
            raise ValueError("Reconciliation path must identify the remote record.")
        if "{remote_id}" in self.health_path:
            raise ValueError("Health path must be independent of a record.")
        if self.create_method not in ("POST", "PUT") or self.update_method not in ("POST", "PUT", "PATCH"):
            raise ValueError("Invalid REST write method.")
        if self.auth_mode not in ("none", "bearer", "basic", "oauth", "hmac"):
            raise ValueError("Invalid REST authentication mode.")
        if self.auth_mode == "oauth":
            validate_origin(self.token_url, resolve=resolve)
            validate_credential_bindings(self.token_url, self.username_env, self.secret_env)
        elif self.auth_mode == "basic":
            validate_credential_bindings(self.base_url, self.username_env, self.secret_env)
        elif self.auth_mode != "none":
            validate_credential_bindings(self.base_url, self.secret_env)
        if (self.auth_mode == "none" and self.secret_env) or (
            self.auth_mode not in ("basic", "oauth") and self.username_env
        ):
            raise ValueError("Remove credential fields unused by this authentication mode.")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", self.id_field) or not DOTTED_FIELD.fullmatch(
            self.response_id_path
        ):
            raise ValueError("Invalid remote ID field.")
        if not HEADER.fullmatch(self.idempotency_header) or self.idempotency_header.lower() in RESERVED_HEADERS:
            raise ValueError("Invalid idempotency header.")
        if not (0 < self.connect_timeout <= 30 and 0 < self.read_timeout <= 120):
            raise ValueError("Destination timeouts exceed the supported range.")
        if self.ca_bundle and (not isinstance(self.ca_bundle, str) or not os.path.isabs(self.ca_bundle)):
            raise ValueError("CA bundle must be an absolute path.")
        if not self.success_codes or not all(type(c) is int and 200 <= c < 300 for c in self.success_codes):
            raise ValueError("Success codes must be HTTP 2xx.")
        if not all(type(c) is int and 400 <= c < 500 and c not in {401, 403, 429} for c in self.conflict_codes):
            raise ValueError("Conflict codes must be distinct HTTP client errors.")

    def missing_secrets(self):
        names = []
        if self.auth_mode != "none" and not os.environ.get(self.secret_env):
            names.append(self.secret_env)
        if self.auth_mode in ("basic", "oauth") and not os.environ.get(self.username_env):
            names.append(self.username_env)
        return names


class RestConnector:
    capabilities = frozenset({"create_referral", "send_update", "reconcile", "verify"})

    def __init__(self, config, route_key, session=None):
        config.validate()
        self.config = config
        self.route_key = route_key
        self.session = configure_session(session if session is not None else requests.Session())
        self._token = None

    def steps(self, operation_type):
        if operation_type == OperationType.CREATE_REFERRAL:
            return (STEP,)
        return (STEP,) if operation_type == OperationType.SEND_UPDATE and self.config.update_path else ()

    def remote_id(self, source_name, source_record_id):
        name = json.dumps([self.route_key, source_name, source_record_id], separators=(",", ":"))
        return uuid.uuid5(uuid_namespace(), name)

    def run_step(self, step, payload, state):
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
            data = {**data, cfg.id_field: remote}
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
        return RestSchema(self.config.request_schema, self.config.id_field), None

    def check_drift(self, mapping):
        from primero.mapping.drift import DriftReport

        return DriftReport()

    def verify(self, payload, state):
        if self.config.reconcile_path:
            response = state.call(lambda: self._readback(state.operation.referral.primero_case_uuid))
            if not self._matches_fields(response, payload):
                raise errors.FieldsNotSaved(sorted(payload))

    def read_progress(self, target, mapping):
        return Progress(case_found=False)

    def health(self):
        self._request("GET", self.config.health_path or "/")

    def _auth(self, body):
        cfg = self.config
        secret = os.environ.get(cfg.secret_env, "")
        if cfg.missing_secrets():
            raise errors.AuthError("destination_secret_missing")
        if cfg.auth_mode == "bearer":
            return {"Authorization": "Bearer " + secret}, None
        if cfg.auth_mode == "basic":
            return {}, (os.environ[cfg.username_env], secret)
        if cfg.auth_mode == "hmac":
            return {"X-Gateway-Signature": sign(secret, int(time.time()), body or b"")}, None
        if cfg.auth_mode == "oauth":
            if self._token is None or self._token[1] <= time.monotonic():
                token = self._exchange_token()
                self._token = token
            return {"Authorization": "Bearer " + self._token[0]}, None
        return {}, None

    def _exchange_token(self):
        cfg = self.config
        url = validate_origin(cfg.token_url)
        headers = {"Accept": "application/json"}
        auth = (os.environ[cfg.username_env], os.environ[cfg.secret_env])
        try:
            response = self._send("POST", url, headers=headers, auth=auth, data={"grant_type": "client_credentials"})
        except errors.PermanentError:
            raise errors.AuthError("destination_token_refused") from None
        token = response.get("access_token") if isinstance(response, dict) else None
        if not isinstance(token, str) or not token or not token.isprintable():
            raise errors.AuthError("invalid_destination_token")
        lifetime = response.get("expires_in", 60)
        if type(lifetime) is not int or lifetime <= 0:
            lifetime = 60
        return token, time.monotonic() + min(lifetime, 3600) - min(lifetime // 2, 30)

    def _request(self, method, path, *, body=None, idem=None, write=False):
        cfg = self.config
        try:
            base = validate_origin(cfg.base_url)
            checked_path(path, allow_remote_id=False)
        except (UnsafeTarget, ValueError):
            raise errors.PermanentError("destination_url_refused") from None
        headers, auth = self._auth(body)
        if idem:
            headers[cfg.idempotency_header] = idem
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        return self._send(method, base + path, headers=headers, auth=auth, data=body, write=write)

    def _send(self, method, url, *, headers, auth, data, write=False):
        cfg = self.config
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
        if status in (self.config.success_codes if write else range(200, 300)):
            return
        error = errors.PermanentError
        if status == 401:
            self._token = None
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
