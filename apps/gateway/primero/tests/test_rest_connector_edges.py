"""REST connector and configured Primero edges: refusals, error classes and the requests actually sent.

Every destination is a synthetic `*.test` host answered by an in-process scripted session.
"""

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from primero.callbacks.transport import UnsafeTarget
from primero.connectors import connector_for, errors
from primero.connectors.base import NeedsAction, Progress, ProgressTarget
from primero.connectors.primero.client import BasicAuth, BearerAuth, SessionAuth
from primero.connectors.primero.config import PrimeroConfig
from primero.connectors.rest import MAX_RESPONSE, RestConfig, RestConnector
from primero.connectors.rest_schema import RestSchema
from primero.enums import UNMAPPED_PROGRESS, LinkageState, NeedsActionCode, OperationType, Step

from .test_rest_connector import policy  # noqa: F401

pytestmark = pytest.mark.usefixtures("policy")

BASE = "https://destination.test"
TOKEN_URL = "https://issuer.test/token"
REMOTE = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
OP_ID = uuid.UUID("00000000-0000-4000-8000-0000000000c3")
USER_ENV, SECRET_ENV = "SYNTHETIC_EDGE_USER", "SYNTHETIC_EDGE_SECRET"
CERT_ENV, KEY_ENV = "SYNTHETIC_EDGE_CERT", "SYNTHETIC_EDGE_KEY"
CONTRACT = {
    "create": {"closed": False, "fields": {"subject": {"types": ["string"], "required": False, "read_only": False}}}
}


class ScriptedSession(requests.Session):
    """Answers each request from a queue of `(status, body[, headers])` or an exception, and records it."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)
        self.sent = []

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False and kwargs["stream"] is True
        self.sent.append(SimpleNamespace(method=method, url=url, path=urlsplit(url).path, **kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body, *headers = answer
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers[0] if headers else {})
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response._content_consumed = True
        return response

    def body(self, index=-1):
        return json.loads(self.sent[index].data)


class FakeState:
    """The worker's StepState for one synthetic operation: runs each call and records every decision."""

    def __init__(self, op_type=OperationType.CREATE_REFERRAL, *, protected=(), never_send=()):
        self.operation = SimpleNamespace(id=OP_ID, type=op_type, referral=SimpleNamespace(primero_case_uuid=REMOTE))
        self.mapping = SimpleNamespace(protected_targets=frozenset(protected), never_send=frozenset(never_send))
        self.sends = []
        self.advanced = []
        self.decisions = []
        self.cleared = False

    def call(self, fn, *, send=False):
        self.sends.append(send)
        return fn()

    def advance(self, step, linkage=None):
        self.advanced.append((step, linkage))

    def reconciled(self, reason, *, count=None):
        self.decisions.append(reason)

    def clear_uncertain(self):
        self.cleared = True


def rest(session, **options):
    return RestConnector(RestConfig(BASE, options.pop("create_path", "/records"), **options), "edge-route", session)


UPDATE = {"update_path": "/records/{remote_id}"}
READBACK = {"reconcile_path": "/records/{remote_id}"}


# --- Configuration ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"request_schema": {**CONTRACT, "update": CONTRACT["create"]}}, "update path before"),
        ({"create_path": ""}, "create path"),
        ({"create_method": "PUT"}, "PUT requires a remote ID path"),
        ({"update_path": "/records"}, "Update path must identify"),
        ({"reconcile_path": "/records"}, "Reconciliation path must identify"),
        ({"create_path": "/records/../admin"}, "Invalid destination path"),
        ({"status_map": ["accepted"]}, "JSON object"),
        ({"status_path": "/records/{remote_id}/status"}, "record status path"),
        ({"health_path": "/records/{remote_id}"}, "Health path must be independent"),
        ({"create_method": "PATCH"}, "write method"),
        ({"update_method": "DELETE"}, "write method"),
        ({"idempotency_header": "X-Gateway-Signature"}, "idempotency header"),
        ({"idempotency_header": "Content-Type"}, "idempotency header"),
        ({"client_cert_env": CERT_ENV}, "client TLS"),
        ({"id_field": "record-id"}, "remote ID field"),
        ({"response_id_path": "data..id"}, "remote ID field"),
        ({"connect_timeout": 0}, "timeouts"),
        ({"read_timeout": 121}, "timeouts"),
        ({"ca_bundle": "relative/ca.pem"}, "absolute path"),
        ({"success_codes": ()}, "HTTP 2xx"),
        ({"success_codes": (302,)}, "HTTP 2xx"),
        ({"conflict_codes": (429,)}, "Conflict codes"),
        ({"conflict_codes": (403,)}, "Conflict codes"),
        ({"conflict_codes": (500,)}, "Conflict codes"),
    ],
)
def test_rest_config_refuses_inconsistent_settings(options, message):
    """Each inconsistent or unsafe REST setting is refused with its own form message before any use."""
    with pytest.raises(ValueError, match=message):
        RestConfig(BASE, options.pop("create_path", "/records"), **options).validate()


def test_rest_config_accepts_full_settings_and_reports_credential_names(settings, monkeypatch, tmp_path):
    """A complete configuration validates; names list auth then TLS variables, and only unset ones are missing."""
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        ("destination.test", name) for name in (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    )
    config = RestConfig(
        BASE,
        "/records/{remote_id}",
        create_method="PUT",
        update_method="POST",
        reconcile_path="/records/{remote_id}",
        health_path="/health",
        status_path="/records/{remote_id}/status",
        status_json_path="state",
        status_map={"open": "accepted"},
        auth_mode="basic",
        username_env=USER_ENV,
        secret_env=SECRET_ENV,
        client_cert_env=CERT_ENV,
        client_key_env=KEY_ENV,
        ca_bundle=str(tmp_path / "ca.pem"),
        response_id_path="data.id",
    )
    for name in (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV):
        monkeypatch.delenv(name, raising=False)
    config.validate()
    assert config.credential_names() == (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    monkeypatch.setenv(USER_ENV, "synthetic-user")
    assert config.missing_secrets() == [SECRET_ENV, CERT_ENV, KEY_ENV]


def test_connector_for_builds_registered_kinds_and_refuses_unknown_ones():
    """`connector_for` builds the REST connector with its options and refuses an unregistered kind."""
    connector = connector_for("rest", config=RestConfig(BASE, "/records"), route_key="edge-route")
    assert isinstance(connector, RestConnector) and connector.route_key == "edge-route"
    with pytest.raises(ValueError, match="Unsupported connector type: soap"):
        connector_for("soap")


def test_steps_offer_send_only_for_supported_operations():
    """Create always has one send step; an update only when an update path is configured."""
    assert rest(ScriptedSession()).steps(OperationType.CREATE_REFERRAL) == (Step.SEND,)
    assert rest(ScriptedSession()).steps(OperationType.SEND_UPDATE) == ()
    assert rest(ScriptedSession(), **UPDATE).steps(OperationType.SEND_UPDATE) == (Step.SEND,)
    assert rest(ScriptedSession(), **UPDATE).steps("unknown_operation") == ()


# --- Sending ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "method", "path"),
    [({}, "POST", "/records"), ({"create_path": "/records/{remote_id}", "create_method": "PUT"}, "PUT", None)],
)
def test_create_sends_deterministic_id_and_idempotency_key(options, method, path):
    """A create carries the referral's record ID in `id_field` and the operation ID as idempotency key."""
    session = ScriptedSession((201, {"id": str(REMOTE)}))
    state = FakeState()
    rest(session, **options).run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, state)
    sent = session.sent[0]
    assert (sent.method, sent.path) == (method, path or f"/records/{REMOTE}")
    assert session.body() == {"subject": "Synthetic", "id": str(REMOTE)}
    assert sent.headers["Idempotency-Key"] == str(OP_ID)
    assert sent.headers["Content-Type"] == sent.headers["Accept"] == "application/json"
    assert state.sends == [True]
    assert state.advanced == [(Step.DONE, LinkageState.REFERRED)]


def test_update_sends_body_without_id_and_accepts_no_content():
    """An update writes the mapped body to the record path unchanged; a 204 answer completes it."""
    session = ScriptedSession((204, b""))
    state = FakeState(OperationType.SEND_UPDATE)
    rest(session, update_method="PUT", **UPDATE).run_step(Step.SEND, {"body": {"notes": "Synthetic"}}, state)
    assert (session.sent[0].method, session.sent[0].path) == ("PUT", f"/records/{REMOTE}")
    assert session.body() == {"notes": "Synthetic"}
    assert state.advanced == [(Step.DONE, None)]


def test_nested_response_id_path_confirms_the_record():
    """`response_id_path` follows a dotted path into the answer to confirm the written record."""
    session = ScriptedSession((200, {"data": {"id": str(REMOTE)}}))
    state = FakeState()
    rest(session, response_id_path="data.id").run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, state)
    assert state.advanced == [(Step.DONE, LinkageState.REFERRED)]


@pytest.mark.parametrize("answer", [{"id": str(OTHER)}, {"id": 7}])
def test_success_naming_another_record_is_uncertain(answer):
    """A 2xx that names another record ID is uncertain and does not advance the operation."""
    session = ScriptedSession((201, answer))
    state = FakeState()
    with pytest.raises(errors.UncertainError, match="unexpected_remote_id"):
        rest(session).run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, state)
    assert state.advanced == []


@pytest.mark.parametrize(
    ("step", "op_type", "payload", "state_options", "detail"),
    [
        ("refer", OperationType.CREATE_REFERRAL, {"body": {}}, {}, "unsupported_rest_operation"),
        (Step.SEND, OperationType.SEND_UPDATE, {"body": {}}, {}, "unsupported_rest_operation"),
        (Step.SEND, OperationType.CREATE_REFERRAL, {}, {}, "missing_rest_body"),
        (Step.SEND, OperationType.CREATE_REFERRAL, {"body": ["subject"]}, {}, "missing_rest_body"),
        (
            Step.SEND,
            OperationType.CREATE_REFERRAL,
            {"body": {"subject": "x"}},
            {"protected": {"subject"}},
            "protected_rest_field",
        ),
        (
            Step.SEND,
            OperationType.CREATE_REFERRAL,
            {"body": {"subject": "x"}},
            {"never_send": {"id"}},
            "protected_rest_field",
        ),
    ],
    ids=["other-step", "update-without-path", "no-body", "list-body", "protected-target", "never-send-id"],
)
def test_send_refusals_hold_for_an_operator_without_sending(step, op_type, payload, state_options, detail):
    """An unsupported step, a missing body or a protected target is a validation needs_action; nothing is sent."""
    session = ScriptedSession()
    with pytest.raises(NeedsAction) as held:
        rest(session).run_step(step, payload, FakeState(op_type, **state_options))
    assert (held.value.code, held.value.detail) == (NeedsActionCode.VALIDATION, detail)
    assert session.sent == []


def test_protected_target_is_refused_on_update_too():
    """The never-send list applies to updates as well as creates."""
    session = ScriptedSession()
    state = FakeState(OperationType.SEND_UPDATE, never_send={"notes"})
    with pytest.raises(NeedsAction) as held:
        rest(session, **UPDATE).run_step(Step.SEND, {"body": {"notes": "x"}}, state)
    assert (held.value.code, held.value.detail) == (NeedsActionCode.VALIDATION, "protected_rest_field")
    assert session.sent == []


# --- Fill-only updates --------------------------------------------------------------------------


def test_fill_only_update_requires_a_readback_path():
    """A fill-only update without a read path cannot tell which targets are empty: config needs_action."""
    session = ScriptedSession()
    payload = {"body": {"notes": "x"}, "complete_partial_only": ["notes"]}
    with pytest.raises(NeedsAction) as held:
        rest(session, **UPDATE).run_step(Step.SEND, payload, FakeState(OperationType.SEND_UPDATE))
    assert (held.value.code, held.value.detail) == (
        NeedsActionCode.CONFIG_MISSING_TARGET,
        "rest_fill_requires_readback",
    )
    assert session.sent == []


def test_fill_only_update_writes_only_empty_guarded_targets():
    """A fill-only update reads first, then drops guarded targets that already hold a value."""
    current = {"id": str(REMOTE), "subject": "Existing", "notes": "", "tags": []}
    session = ScriptedSession((200, current), (200, {"id": str(REMOTE)}))
    state = FakeState(OperationType.SEND_UPDATE)
    payload = {
        "body": {"subject": "New", "notes": "Filled", "tags": ["a"], "phone": "000"},
        "complete_partial_only": ["subject", "notes", "tags"],
    }
    rest(session, **UPDATE, **READBACK).run_step(Step.SEND, payload, state)
    assert [(item.method, item.path) for item in session.sent] == [
        ("GET", f"/records/{REMOTE}"),
        ("PATCH", f"/records/{REMOTE}"),
    ]
    assert session.body() == {"notes": "Filled", "tags": ["a"], "phone": "000"}
    assert state.sends == [False, True]
    assert state.advanced == [(Step.DONE, None)]


def test_fill_only_update_with_nothing_left_completes_without_writing():
    """When every target is guarded and already filled, the update is done and no write is sent."""
    session = ScriptedSession((200, {"id": str(REMOTE), "notes": "Existing"}))
    state = FakeState(OperationType.SEND_UPDATE)
    payload = {"body": {"notes": "New"}, "complete_partial_only": ["notes"]}
    rest(session, **UPDATE, **READBACK).run_step(Step.SEND, payload, state)
    assert [item.method for item in session.sent] == ["GET"]
    assert state.advanced == [(Step.DONE, None)]


def test_fill_only_update_refuses_a_readback_of_another_record():
    """A read-back naming another record is a UUID conflict; the update is not written."""
    session = ScriptedSession((200, {"id": str(OTHER)}))
    payload = {"body": {"notes": "x"}, "complete_partial_only": ["notes"]}
    with pytest.raises(NeedsAction) as held:
        rest(session, **UPDATE, **READBACK).run_step(Step.SEND, payload, FakeState(OperationType.SEND_UPDATE))
    assert held.value.code == NeedsActionCode.UUID_CONFLICT
    assert [item.method for item in session.sent] == ["GET"]


# --- Reconciliation -----------------------------------------------------------------------------


def test_reconcile_without_lookup_is_ambiguous():
    """Without a reconciliation path nothing can be decided, and nothing is sent."""
    session = ScriptedSession()
    with pytest.raises(NeedsAction) as held:
        rest(session).reconcile(Step.SEND, {"body": {}}, FakeState())
    assert (held.value.code, held.value.detail) == (NeedsActionCode.RECONCILE_AMBIGUOUS, "rest_lookup_unavailable")
    assert session.sent == []


def test_reconcile_missing_create_allows_a_resend():
    """A create whose record is absent is audited as absent and cleared for sending again."""
    session = ScriptedSession((404, {}))
    state = FakeState()
    rest(session, **READBACK).reconcile(Step.SEND, {"body": {"subject": "x"}}, state)
    assert (session.sent[0].method, session.sent[0].path) == ("GET", f"/records/{REMOTE}")
    assert state.decisions == ["absent"] and state.cleared and state.advanced == []


def test_reconcile_missing_update_holds_for_an_operator():
    """An update whose record is missing is not resent: it is held as not_found."""
    state = FakeState(OperationType.SEND_UPDATE)
    with pytest.raises(NeedsAction) as held:
        rest(ScriptedSession((404, {})), **UPDATE, **READBACK).reconcile(Step.SEND, {"body": {"notes": "x"}}, state)
    assert (held.value.code, held.value.detail) == (NeedsActionCode.NOT_FOUND, "rest_record_missing")
    assert not state.cleared


def test_reconcile_found_create_completes_the_referral():
    """A create whose record exists with the expected ID is found and completes as referred."""
    state = FakeState()
    rest(ScriptedSession((200, {"id": str(REMOTE)})), **READBACK).reconcile(Step.SEND, {"body": {}}, state)
    assert state.decisions == ["found"]
    assert state.advanced == [(Step.DONE, LinkageState.REFERRED)]


def test_reconcile_record_with_another_id_is_a_uuid_conflict():
    """A read-back that names another record ID is a UUID conflict, never a success."""
    state = FakeState()
    with pytest.raises(NeedsAction) as held:
        rest(ScriptedSession((200, {"id": str(OTHER)})), **READBACK).reconcile(Step.SEND, {"body": {}}, state)
    assert (held.value.code, held.value.detail) == (NeedsActionCode.UUID_CONFLICT, "rest_remote_id_mismatch")
    assert state.advanced == []


def test_reconcile_update_counts_only_when_the_record_shows_the_sent_values():
    """An update is applied when every sent value is present; guarded targets only need some value."""
    payload = {"body": {"notes": "Sent", "subject": "Fill"}, "complete_partial_only": ["subject"]}
    applied = {"id": str(REMOTE), "notes": "Sent", "subject": "Earlier value"}
    state = FakeState(OperationType.SEND_UPDATE)
    rest(ScriptedSession((200, applied)), **UPDATE, **READBACK).reconcile(Step.SEND, payload, state)
    assert state.decisions == ["found"] and state.advanced == [(Step.DONE, None)]


@pytest.mark.parametrize(
    ("record", "payload"),
    [
        ({"notes": "Older"}, {"body": {"notes": "Sent"}}),
        ({"subject": ""}, {"body": {"subject": "Fill"}, "complete_partial_only": ["subject"]}),
        ({}, {"body": {}}),
    ],
    ids=["stale-value", "guarded-still-empty", "empty-body"],
)
def test_reconcile_unconfirmed_update_is_ambiguous(record, payload):
    """An existing record that does not show the update is not evidence the write took effect."""
    state = FakeState(OperationType.SEND_UPDATE)
    session = ScriptedSession((200, {"id": str(REMOTE), **record}))
    with pytest.raises(NeedsAction) as held:
        rest(session, **UPDATE, **READBACK).reconcile(Step.SEND, payload, state)
    assert (held.value.code, held.value.detail) == (NeedsActionCode.RECONCILE_AMBIGUOUS, "rest_update_not_confirmed")
    assert state.decisions == [] and state.advanced == []


# --- Verify, discovery, drift, progress and health ----------------------------------------------


def test_verify_reports_unsaved_fields_by_name_only():
    """Verify raises FieldsNotSaved naming (sorted) the fields the record did not keep, never their values."""
    session = ScriptedSession((200, {"id": str(REMOTE), "subject": "Kept", "notes": "Changed"}))
    with pytest.raises(errors.FieldsNotSaved) as unsaved:
        rest(session, **READBACK).verify({"subject": "Kept", "notes": "Sent", "age": 9}, FakeState())
    assert unsaved.value.fields == ["age", "notes"]  # only what was not kept, sorted; "subject" was kept
    assert "Sent" not in str(unsaved.value) + unsaved.value.field


def test_verify_accepts_saved_values_and_skips_without_a_read_path():
    """Verify passes when every value was kept, and reads nothing without a read path or a payload."""
    session = ScriptedSession((200, {"id": str(REMOTE), "subject": "Kept"}))
    rest(session, **READBACK).verify({"subject": "Kept"}, FakeState())
    assert len(session.sent) == 1
    unread = ScriptedSession()
    rest(unread).verify({"subject": "Kept"}, FakeState())
    assert unread.sent == []
    nothing = ScriptedSession()
    rest(nothing, **READBACK).verify({}, FakeState())  # nothing was written, so there is nothing to read back
    assert nothing.sent == []


def test_discovery_and_drift_come_from_approved_configuration_only():
    """Discovery builds the schema from the approved contract and drift is always empty; neither sends a request."""
    session = ScriptedSession()
    connector = rest(session, request_schema=CONTRACT)
    schema, recipients = connector.discover("ignored-module")
    assert isinstance(schema, RestSchema) and set(schema.fields) == {"subject"} and recipients is None
    report = connector.check_drift(mapping=None)
    assert report.ok and report.warnings == []
    assert session.sent == []


STATUS = {
    "status_path": "/records/{remote_id}/status",
    "status_json_path": "item.state",
    "status_map": {"open": "accepted"},
}
TARGET = ProgressTarget(remote_id=REMOTE, referral_reference="LSR-SYNTHETIC")


@pytest.mark.parametrize(
    ("document", "status"),
    [
        ({"item": {"state": "open"}}, "accepted"),
        ({"item": {"state": "partner-only"}}, UNMAPPED_PROGRESS),
        ({"item": {"state": 3}}, UNMAPPED_PROGRESS),
        ({"item": {}}, UNMAPPED_PROGRESS),
    ],
    ids=["mapped", "unknown-value", "not-a-string", "absent"],
)
def test_read_progress_maps_the_selected_value(document, status):
    """The value at `status_json_path` maps through `status_map`; anything else is the unmapped status."""
    session = ScriptedSession((200, document))
    assert rest(session, **STATUS).read_progress(TARGET, None) == Progress(business_status=status)
    assert (session.sent[0].method, session.sent[0].path) == ("GET", f"/records/{REMOTE}/status")


def test_read_progress_without_path_or_record_reports_not_found():
    """No status path, or a missing record, gives case_found False; only the latter sends a request."""
    session = ScriptedSession()
    assert rest(session).read_progress(TARGET, None) == Progress(case_found=False)
    assert session.sent == []
    missing = ScriptedSession((404, {}))
    assert rest(missing, **STATUS).read_progress(TARGET, None) == Progress(case_found=False)
    assert len(missing.sent) == 1


def test_health_reads_its_path_or_the_root():
    """Health GETs `health_path`, or `/` when none is set, without credentials or a body."""
    session = ScriptedSession((200, {}), (204, b""))
    rest(session, health_path="/status/live").health()
    rest(session).health()
    assert [(item.method, item.path, item.data) for item in session.sent] == [
        ("GET", "/status/live", None),
        ("GET", "/", None),
    ]
    assert session.sent[0].headers == {"Accept": "application/json"}


# --- Status and transport classification --------------------------------------------------------


def write(connector):
    connector.run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, FakeState())


def read(connector):
    connector.health()


@pytest.mark.parametrize(
    ("status", "action", "error"),
    [
        (401, write, errors.AuthError),
        (401, read, errors.AuthError),
        (403, write, errors.Forbidden),
        (409, write, errors.ConflictError),
        (409, read, errors.PermanentError),
        (404, write, errors.NotFound),
        (404, read, errors.NotFound),
        (429, write, errors.RateLimited),
        (500, write, errors.UncertainError),
        (503, read, errors.ServerUnavailable),
        (400, write, errors.PermanentError),
        (302, read, errors.PermanentError),
        (200, write, errors.PermanentError),
    ],
)
def test_http_status_selects_the_error_class(status, action, error):
    """Each refused status maps to its documented error class; conflicts and 5xx uncertainty apply to writes."""
    session = ScriptedSession((status, {}))
    with pytest.raises(errors.ConnectorError) as failure:
        action(rest(session, success_codes=(201,)))
    assert type(failure.value) is error
    assert failure.value.http_status == status
    assert len(session.sent) == 1


@pytest.mark.parametrize(
    ("header", "seconds"),
    [("30", 30.0), ("Wed, 21 Oct 2026 07:28:00 GMT", None), ("1e3", None), ("\u0663", None), ("9" * 12, None)],
    ids=["seconds", "http-date", "exponent", "non-ascii-digit", "too-long"],
)
def test_retry_after_is_kept_only_as_plain_seconds(header, seconds):
    """Retry-After is honoured only as a short ASCII number of seconds; any other form is ignored."""
    session = ScriptedSession((429, {}, {"Retry-After": header}))
    with pytest.raises(errors.RateLimited) as limited:
        read(rest(session))
    assert limited.value.retry_after == seconds


@pytest.mark.parametrize(
    ("answer", "action", "error", "reason"),
    [
        (requests.ConnectTimeout(), write, errors.ConnectFailed, "destination_connect_timeout"),
        (requests.ReadTimeout(), write, errors.UncertainError, "destination_response_unreadable"),
        (requests.ConnectionError(), read, errors.ServerUnavailable, "destination_response_unreadable"),
        ((201, b"not json"), write, errors.UncertainError, "destination_response_unreadable"),
        ((200, b"{"), read, errors.ServerUnavailable, "destination_response_unreadable"),
        ((201, b" " * (MAX_RESPONSE + 1)), write, errors.UncertainError, "destination_response_unreadable"),
        ((200, b" " * (MAX_RESPONSE + 1)), read, errors.ServerUnavailable, "destination_response_unreadable"),
    ],
    ids=[
        "connect-timeout",
        "read-timeout",
        "reset-on-read",
        "bad-json-write",
        "bad-json-read",
        "big-write",
        "big-read",
    ],
)
def test_transport_failures_are_uncertain_on_writes_and_retryable_on_reads(answer, action, error, reason):
    """Only a connect timeout proves nothing was sent; other failures and unreadable bodies are uncertain on writes."""
    with pytest.raises(errors.ConnectorError) as failure:
        action(rest(ScriptedSession(answer)))
    assert type(failure.value) is error and failure.value.reason == reason


def test_empty_success_body_is_accepted():
    """A 2xx with an empty body carries no record ID, so the create completes."""
    state = FakeState()
    rest(ScriptedSession((201, b""))).run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, state)
    assert state.advanced == [(Step.DONE, LinkageState.REFERRED)]


def test_host_removed_from_allow_list_is_refused_without_sending(settings):
    """A host taken off the allow-list after start-up is a permanent refusal, checked before every request."""
    session = ScriptedSession()
    connector = rest(session)
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"other.test"})
    with pytest.raises(errors.PermanentError, match="destination_url_refused"):
        read(connector)
    assert session.sent == []


# --- Credentials --------------------------------------------------------------------------------


@pytest.fixture
def oauth(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test", "issuer.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("issuer.test", USER_ENV), ("issuer.test", SECRET_ENV)})
    monkeypatch.setenv(USER_ENV, "synthetic-client")
    monkeypatch.setenv(SECRET_ENV, "synthetic-client-secret")
    return {"auth_mode": "oauth", "token_url": TOKEN_URL, "username_env": USER_ENV, "secret_env": SECRET_ENV}


def token(value):
    return (200, {"access_token": value, "expires_in": 300})


def test_oauth_401_fetches_one_fresh_token_and_repeats_the_same_write(oauth):
    """A resource 401 under OAuth gets one new token and a retry with the same body and idempotency key."""
    session = ScriptedSession(token("synthetic-token-1"), (401, {}), token("synthetic-token-2"), (201, {}))
    state = FakeState()
    rest(session, **oauth).run_step(Step.SEND, {"body": {"subject": "Synthetic"}}, state)
    first, second = session.sent[1], session.sent[3]
    assert [item.url for item in session.sent] == [TOKEN_URL, f"{BASE}/records", TOKEN_URL, f"{BASE}/records"]
    assert first.headers["Authorization"] == "Bearer synthetic-token-1"
    assert second.headers["Authorization"] == "Bearer synthetic-token-2"
    assert first.data == second.data
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"] == str(OP_ID)
    assert state.advanced == [(Step.DONE, LinkageState.REFERRED)]


def test_oauth_second_401_is_an_auth_error(oauth):
    """A second 401 after the fresh token is not retried again: it is an auth error."""
    session = ScriptedSession(token("synthetic-token-1"), (401, {}), token("synthetic-token-2"), (401, {}))
    with pytest.raises(errors.AuthError):
        read(rest(session, **oauth))
    assert len(session.sent) == 4


def test_static_bearer_401_is_not_retried(settings, monkeypatch):
    """A refused static credential is not retried: one request, then an auth error."""
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", SECRET_ENV)})
    monkeypatch.setenv(SECRET_ENV, "synthetic-static-token")
    session = ScriptedSession((401, {}))
    with pytest.raises(errors.AuthError):
        read(rest(session, auth_mode="bearer", secret_env=SECRET_ENV))
    assert len(session.sent) == 1


@pytest.fixture
def client_tls(settings, monkeypatch, tmp_path):
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        ("destination.test", name) for name in (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    )
    paths = (str(tmp_path / "client.pem"), str(tmp_path / "client.key"))
    for path in paths:
        Path(path).touch()  # An empty placeholder is enough: no TLS handshake happens in the scripted session.
    monkeypatch.setenv(CERT_ENV, paths[0])
    monkeypatch.setenv(KEY_ENV, paths[1])
    return paths


def test_client_certificate_goes_to_the_destination(client_tls, monkeypatch):
    """Configured client TLS files are presented on destination requests; an unset name stops the request."""
    session = ScriptedSession((200, {}))
    connector = rest(session, client_cert_env=CERT_ENV, client_key_env=KEY_ENV)
    read(connector)
    assert session.sent[0].cert == client_tls
    monkeypatch.delenv(KEY_ENV)
    with pytest.raises(errors.AuthError, match="destination_secret_missing"):
        read(connector)
    assert len(session.sent) == 1


# --- Configured Primero -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"auth_mode": "digest"}, ValueError, "Basic, session, bearer or IdP"),
        ({"token_client_certificate": "yes"}, ValueError, "client certificate"),
        ({"auth_mode": "idp", "username_env": USER_ENV}, ValueError, "IdP credential names"),
        ({"auth_mode": "idp", "scope": "read\nwrite"}, ValueError, "IdP credential names"),
        ({"auth_mode": "idp", "token_url": "https://unlisted.test/token"}, UnsafeTarget, "not_allowed"),
        (
            {"auth_mode": "idp", "token_url": TOKEN_URL, "token_client_certificate": True},
            ValueError,
            "client TLS pair",
        ),
        ({"token_url": TOKEN_URL}, ValueError, "IdP options only"),
        ({"scope": "read"}, ValueError, "IdP options only"),
        ({"token_client_certificate": True}, ValueError, "IdP options only"),
        ({"auth_mode": "bearer", "username_env": USER_ENV, "secret_env": SECRET_ENV}, ValueError, "token only"),
        ({"username_env": "UNBOUND_NAME", "secret_env": SECRET_ENV}, ValueError, "assigned to this host"),
        ({"auth_mode": "idp", "token_ca_bundle": "token-ca.pem"}, ValueError, "absolute token CA bundle"),
        ({"ca_bundle": "relative.pem"}, ValueError, "absolute CA bundle"),
        ({"read_timeout": 0}, ValueError, "connection timeouts"),
        ({"module_id": ""}, ValueError, "module ID"),
        ({"module_id": "m" * 65}, ValueError, "module ID"),
        ({"module_id": "primeromodule-\u00e9"}, ValueError, "module ID"),
        ({"module_id": "primero\tmodule"}, ValueError, "module ID"),
    ],
)
def test_primero_config_refuses_inconsistent_settings(settings, options, error, message):
    """Each inconsistent configured-Primero setting is refused before any client is built."""
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test", "issuer.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        {("destination.test", USER_ENV), ("destination.test", SECRET_ENV)}
        | {("issuer.test", USER_ENV), ("issuer.test", SECRET_ENV)}
    )
    defaults = {"username_env": USER_ENV, "secret_env": SECRET_ENV}
    if options.get("auth_mode") == "idp":
        defaults = {"token_url": TOKEN_URL, "client_id_env": USER_ENV, "client_secret_env": SECRET_ENV}
    with pytest.raises(error, match=message):
        PrimeroConfig(BASE, **{**defaults, **options}).validate()


def test_primero_config_reports_names_and_refuses_a_client_without_secrets(client_tls, monkeypatch):
    """Credential names list auth then TLS names; make_client refuses while a secret is unset, sending nothing."""
    monkeypatch.setattr("requests.Session.request", lambda *a, **k: pytest.fail("no request expected"))
    config = PrimeroConfig(
        BASE, username_env=USER_ENV, secret_env=SECRET_ENV, client_cert_env=CERT_ENV, client_key_env=KEY_ENV
    )
    assert config.credential_names() == (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    assert PrimeroConfig(BASE, auth_mode="bearer", secret_env=SECRET_ENV).credential_names() == (SECRET_ENV,)
    monkeypatch.delenv(USER_ENV, raising=False)
    monkeypatch.delenv(SECRET_ENV, raising=False)
    assert config.missing_secrets() == [USER_ENV, SECRET_ENV]
    with pytest.raises(errors.AuthError, match="destination_secret_missing"):
        config.make_client()


@pytest.mark.parametrize(
    ("mode", "auth_class"), [("basic", BasicAuth), ("session", SessionAuth), ("bearer", BearerAuth)]
)
def test_primero_make_client_builds_the_configured_authenticator(client_tls, monkeypatch, mode, auth_class):
    """make_client picks the authenticator for the mode, keeps the module ID and attaches the client TLS pair."""
    monkeypatch.setenv(USER_ENV, "synthetic-user")
    monkeypatch.setenv(SECRET_ENV, "synthetic-secret")
    names = {"secret_env": SECRET_ENV} if mode == "bearer" else {"username_env": USER_ENV, "secret_env": SECRET_ENV}
    client = PrimeroConfig(
        BASE,
        auth_mode=mode,
        module_id="primeromodule-synthetic",
        client_cert_env=CERT_ENV,
        client_key_env=KEY_ENV,
        **names,
    ).make_client()
    assert type(client._auth) is auth_class
    assert client.module_id == "primeromodule-synthetic"
    assert client._http.session.cert == client_tls
    assert client._http.session.trust_env is False


def test_primero_bearer_client_sends_the_static_token(monkeypatch, settings):
    """Bearer mode sends the configured token as `Authorization: Bearer` to the Primero host only."""
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", SECRET_ENV)})
    monkeypatch.setenv(SECRET_ENV, "synthetic-static-token")
    sent = []

    def answer(session, method, url, **kwargs):
        sent.append((method, url, kwargs["headers"].get("Authorization"), kwargs["params"]))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"data": []}'
        return response

    monkeypatch.setattr(requests.Session, "request", answer)
    assert PrimeroConfig(BASE, auth_mode="bearer", secret_env=SECRET_ENV).make_client().get_forms() == []
    assert sent == [
        (
            "GET",
            f"{BASE}/forms",
            "Bearer synthetic-static-token",
            {"record_type": "case", "module_id": "primeromodule-cp"},
        )
    ]


def test_primero_idp_client_fetches_a_token_with_its_own_trust_and_opt_in_certificate(
    client_tls, settings, monkeypatch, tmp_path
):
    """IdP mode posts client credentials to the token host (token CA, opt-in client TLS) and then sends the Bearer."""
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test", "issuer.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset(
        ("issuer.test", name) for name in (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    ) | frozenset(("destination.test", name) for name in (CERT_ENV, KEY_ENV))
    monkeypatch.setenv(USER_ENV, "synthetic-client")
    monkeypatch.setenv(SECRET_ENV, "synthetic-client-secret")
    token_ca = str(tmp_path / "token-ca.pem")
    sent = []

    def answer(session, method, url, **kwargs):
        sent.append(SimpleNamespace(method=method, url=url, cert=session.cert, **kwargs))
        response = requests.Response()
        response.status_code = 200
        body = {"access_token": "synthetic-idp-token", "expires_in": 300} if url == TOKEN_URL else {"data": []}
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "request", answer)
    config = PrimeroConfig(
        BASE,
        auth_mode="idp",
        token_url=TOKEN_URL,
        client_id_env=USER_ENV,
        client_secret_env=SECRET_ENV,
        scope="forms.read",
        token_ca_bundle=token_ca,
        token_client_certificate=True,
        client_cert_env=CERT_ENV,
        client_key_env=KEY_ENV,
    )
    assert config.credential_names() == (USER_ENV, SECRET_ENV, CERT_ENV, KEY_ENV)
    assert config.make_client().get_forms() == []
    token_request, forms_request = sent
    assert (token_request.method, token_request.url) == ("POST", TOKEN_URL)
    assert token_request.data["client_id"] == "synthetic-client" and token_request.data["scope"] == "forms.read"
    assert token_request.verify == token_ca and token_request.cert == client_tls
    assert forms_request.url == f"{BASE}/forms"
    assert forms_request.headers["Authorization"] == "Bearer synthetic-idp-token"
    assert forms_request.verify is True and forms_request.cert == client_tls
