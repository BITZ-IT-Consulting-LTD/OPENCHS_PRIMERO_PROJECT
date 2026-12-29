"""Contract tests: the real Primero client against the mock Primero API (evidence level 2)."""

import uuid

import pytest
import requests

from primero.connectors import errors
from primero.connectors.primero.client import BearerAuth, CreateResult, PrimeroClient, http
from primero.connectors.primero.client.auth import Credentials
from primero.connectors.primero.client.http import HttpConfig, PrimeroHttp

from .conftest import MOCK_PATH

pytestmark = pytest.mark.django_db(transaction=True)

CONSENT = {"consent_for_services": True, "disclosure_other_orgs": True}


def case(**extra):
    return {"module_id": "primeromodule-cp", **extra}


def row(**extra):
    return {"unique_id": str(uuid.uuid4()), "note_subject": "S", "note_text": "T", **extra}


# -- authentication ------------------------------------------------------------------


def test_basic_auth_is_sent_on_every_request(make_client, mock_primero_state):
    client = make_client()
    client.get_forms()
    client.get_forms()
    assert mock_primero_state.requests_made("POST", "/tokens") == []  # no login round trip at all


def test_logout_never_calls_delete_tokens(make_client, mock_primero_state):
    client = make_client(mode="session")
    client.get_forms()
    client.logout()
    assert mock_primero_state.requests_made("DELETE") == []
    assert mock_primero_state.session_count() == 1  # the session is left to expire by itself


def test_session_mode_logs_in_with_cookie_and_no_token(make_client, mock_primero_state):
    client = make_client(mode="session")
    client.get_forms()
    client.get_forms()
    assert len(mock_primero_state.requests_made("POST", "/tokens")) == 1


def test_session_mode_relogs_in_once_when_the_session_expires(make_client, mock_primero_state):
    mock_primero_state.set_scenario("token_expire_mid:1")
    client = make_client(mode="session")
    client.get_forms()
    client.get_forms()  # the session is rejected; one fresh login, then the call is repeated
    assert len(mock_primero_state.requests_made("POST", "/tokens")) == 2


def test_wrong_basic_password_pauses_instead_of_hammering(make_client, mock_primero_state):
    client = make_client(credentials=Credentials("gateway-test", "wrong-password"))
    with pytest.raises(errors.AuthError):
        client.get_forms()
    for _ in range(10):  # the lockout is 6 failures: further calls must not reach Primero
        with pytest.raises(errors.AuthError) as raised:
            client.get_forms()
    assert raised.value.reason == "auth_paused"
    assert mock_primero_state.failed_logins("gateway-test") == 1


def test_refused_session_login_pauses(make_client, mock_primero_state):
    client = make_client(mode="session", credentials=Credentials("gateway-test", "wrong-password"))
    for _ in range(8):
        with pytest.raises(errors.AuthError):
            client.get_forms()
    assert mock_primero_state.failed_logins("gateway-test") == 1


def test_account_lockout_is_modelled(make_client, mock_primero_state):
    for _ in range(6):
        mock_primero_state.attempt_login("gateway-test", False)
    with pytest.raises(errors.AuthError):
        make_client().get_forms()  # even the right password is refused once locked


def test_unauthorized_always_raises_auth_error(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unauthorized_always")
    with pytest.raises(errors.AuthError):
        make_client().get_forms()


def test_idp_mode_fetches_a_bearer_token_and_refetches_once_on_401(live_server, mock_primero_state):
    http = PrimeroHttp(HttpConfig(base_url=live_server.url + MOCK_PATH))
    auth = BearerAuth(token_url=live_server.url + MOCK_PATH + "/_idp/token", client_id="c", client_secret="s")
    client = PrimeroClient(http, auth)
    client.get_forms()
    first = auth._token
    mock_primero_state.revoke_session(first)
    client.get_forms()
    assert auth._token != first


def test_idp_token_refusal_is_an_auth_error(live_server):
    http = PrimeroHttp(HttpConfig(base_url=live_server.url + MOCK_PATH))
    auth = BearerAuth(
        token_url=live_server.url + MOCK_PATH + "/_idp/token", client_id="c", client_secret="wrong-secret"
    )
    with pytest.raises(errors.AuthError):
        PrimeroClient(http, auth).get_forms()


def test_credentials_never_show_password():
    assert "synthetic" not in repr(Credentials("gateway-test", "synthetic"))


# -- create case ---------------------------------------------------------------------


def test_create_then_repeat_returns_exists(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    assert client.create_case(case_uuid, case(name_first="Synthetic")) is CreateResult.CREATED
    assert client.create_case(case_uuid, case(name_first="Synthetic")) is CreateResult.EXISTS
    assert mock_primero_state.case_count() == 1


def test_module_id_is_mandatory(make_client, mock_primero_state):
    with pytest.raises(errors.BadRequest):
        make_client().create_case(uuid.uuid4(), {"name_first": "Synthetic"})
    assert mock_primero_state.requests_made("POST", "/cases") == []


def test_mock_saves_an_empty_case_without_module_id(client, mock_primero_state):
    """What real Primero does, which is why the gateway refuses to send without module_id."""
    case_id = str(uuid.uuid4())
    response = client.post(
        MOCK_PATH + "/cases",
        {"data": {"id": case_id, "name_first": "Synthetic"}},
        content_type="application/json",
        HTTP_AUTHORIZATION="Basic Z2F0ZXdheS10ZXN0OnN5bnRoZXRpYw==",
    )
    assert response.status_code == 204
    assert "name_first" not in mock_primero_state.get_case(case_id)["data"]


def test_create_id_is_sent_lowercase(make_client, mock_primero_state):
    make_client().create_case(uuid.UUID(str(uuid.uuid4()).upper()), case())
    (case_id,) = mock_primero_state._cases
    assert case_id == case_id.lower()


def test_create_rejects_subform_row_without_unique_id(make_client):
    with pytest.raises(errors.BadRequest):
        make_client().create_case(uuid.uuid4(), case(notes_section=[{"note_text": "x"}]))


def test_unknown_select_value_is_422_with_json_pointer(make_client):
    with pytest.raises(errors.Unprocessable) as raised:
        make_client().create_case(uuid.uuid4(), case(sex="martian"))
    assert raised.value.field == "/sex"
    assert raised.value.http_status == 422
    assert raised.value.code == "422"  # the `status` key; Primero sends no `code`


def test_unwritable_field_is_silently_dropped(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unwritable:national_id_no")
    client, case_uuid = make_client(), uuid.uuid4()
    with pytest.raises(errors.FieldsNotSaved) as raised:
        client.create_case(case_uuid, case(national_id_no="123", name_first="A"))
    assert raised.value.fields == ["national_id_no"]
    assert raised.value.field == "national_id_no"  # the ID, never the value
    assert isinstance(raised.value, errors.PermanentError)
    stored = client.get_case(case_uuid, ["name_first", "national_id_no"])
    assert stored["name_first"] == "A" and "national_id_no" not in stored


def test_patch_names_the_dropped_fields_only(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case(name_first="A"))
    mock_primero_state.set_scenario("unwritable:national_id_no|name_last")
    with pytest.raises(errors.FieldsNotSaved) as raised:
        client.patch_case(case_uuid, {"national_id_no": "9", "name_last": "B", "name_first": "A2"})
    assert raised.value.fields == ["name_last", "national_id_no"]


def test_read_back_skips_empty_values(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case(name_first="A", name_last=""))
    client.patch_case(case_uuid, {"name_last": ""})


def test_read_back_can_be_switched_off(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unwritable:national_id_no")
    client = make_client()
    client.verify_saved = False
    client.create_case(uuid.uuid4(), case(national_id_no="123"))
    assert not mock_primero_state.requests_made("GET", "/cases/")


def test_no_read_back_after_a_409(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case(name_first="A"))
    mock_primero_state.set_scenario("unwritable:name_first")
    assert client.create_case(case_uuid, case(name_first="B")) is CreateResult.EXISTS


def test_incident_details_are_refused_on_create(make_client):
    with pytest.raises(errors.BadRequest):
        make_client().create_case(uuid.uuid4(), case(incident_details=[{"unique_id": str(uuid.uuid4())}]))


def test_paged_reads_ask_for_a_fixed_order(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unstable_order")
    assert [loc["id"] for loc in make_client()._paged("locations", per=1)] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "sent, saved, same",
    [
        ("2020-05-01", "2020-05-01T00:00:00.000Z", True),
        ("2020-05-01", "2020-05-02", False),
        ("2020-05-01T10:00:00Z", "2020-05-01T10:00:00.000+00:00", True),
        ("2020-05-01T10:00:00+02:00", "2020-05-01T08:00:00.000Z", True),
        (True, "true", True),
        (False, True, False),
        (7, 7.0, True),
        (["a", "b"], ["b", "a"], True),
        (["a"], ["a", "b"], False),
        ("male", "female", False),
    ],
)
def test_same_value_allows_for_primero_normalisation(sent, saved, same):
    from primero.connectors.primero.client.api import same_value

    assert same_value(sent, saved) is same


def test_unsaved_fields_checks_subform_rows_by_unique_id():
    from primero.connectors.primero.client.api import unsaved_fields

    row = str(uuid.uuid4())
    sent = {"notes": [{"unique_id": row, "text": "x", "kind": "y"}], "gone": [{"unique_id": row, "text": "x"}]}
    saved = {"notes": [{"unique_id": row, "text": "x"}]}
    assert unsaved_fields(sent, saved) == ["gone", "notes.kind"]


def test_get_case_returns_only_requested_readable_fields(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case(name_first="A", name_last="B"))
    assert set(client.get_case(case_uuid, ["name_first", "nonexistent"])) == {"id", "name_first"}


def test_get_missing_case_returns_none(make_client):
    assert make_client().get_case(uuid.uuid4(), ["id"]) is None


# -- referral ------------------------------------------------------------------------


def make_case(client, **extra):
    case_uuid = uuid.uuid4()
    client.create_case(case_uuid, case(**CONSENT, **extra))
    return case_uuid


def test_refer_returns_the_transition_and_drops_unknown_params(make_client, mock_primero_state):
    client = make_client()
    case_uuid = make_case(client)
    transition = client.refer_case(
        case_uuid,
        {"transitioned_to": "mock.case.worker", "service": "psychosocial_service", "notes": "n", "agency": "x"},
    )
    assert transition["type"] == "Referral" and transition["status"] == "in_progress"
    (listed,) = client.list_referrals(case_uuid)
    assert listed["notes"] == "n" and "agency" not in listed and "type_of_referral" not in listed


def test_refer_without_consent_is_422_unless_overridden(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case())
    body = {"transitioned_to": "mock.case.worker", "service": "psychosocial_service"}
    with pytest.raises(errors.Unprocessable) as raised:
        client.refer_case(case_uuid, body)
    assert raised.value.field == "consent"
    assert client.refer_case(case_uuid, {**body, "consent_overridden": True})


def test_refer_to_an_unknown_recipient_is_422(make_client):
    client = make_client()
    case_uuid = make_case(client)
    with pytest.raises(errors.Unprocessable) as raised:
        client.refer_case(case_uuid, {"transitioned_to": "nobody", "service": "s"})
    assert raised.value.field == "transitioned_to"


def test_remote_referral_needs_no_transitioned_to(make_client):
    client = make_client()
    case_uuid = make_case(client)
    assert client.refer_case(case_uuid, {"remote": True, "transitioned_to_agency": "agency-synthetic"})


def test_a_repeated_refer_creates_a_second_referral_upstream(make_client, mock_primero_state):
    """Primero has no uniqueness check on referrals: only the gateway's read-first protects."""
    client = make_client()
    case_uuid = make_case(client)
    body = {"transitioned_to": "mock.case.worker", "service": "psychosocial_service"}
    client.refer_case(case_uuid, body)
    client.refer_case(case_uuid, body)
    assert mock_primero_state.referral_count(str(case_uuid)) == 2


def test_refused_referral_is_unprocessable_with_field(make_client, mock_primero_state):
    client = make_client()
    case_uuid = make_case(client)
    mock_primero_state.set_scenario("referral_refused")
    with pytest.raises(errors.Unprocessable) as raised:
        client.refer_case(case_uuid, {"transitioned_to": "mock.case.worker"})
    assert raised.value.field == "transitioned_to"


def test_referral_5xx_on_post_is_uncertain_even_for_504(make_client, mock_primero_state):
    client = make_client()
    case_uuid = make_case(client)
    mock_primero_state.set_scenario("refer_504_after_commit")
    with pytest.raises(errors.UncertainError) as raised:
        client.refer_case(case_uuid, {"transitioned_to": "mock.case.worker", "service": "s"})
    assert raised.value.circuit_signal is True
    assert mock_primero_state.referral_count(str(case_uuid)) == 1  # committed, response lost


def test_plain_500_on_write_is_uncertain_but_not_a_circuit_signal(make_client, mock_primero_state):
    client = make_client()
    case_uuid = make_case(client)
    mock_primero_state.set_scenario("refer_500_before_commit")
    with pytest.raises(errors.UncertainError) as raised:
        client.refer_case(case_uuid, {"transitioned_to": "mock.case.worker", "service": "s"})
    assert raised.value.circuit_signal is False


# -- patch ---------------------------------------------------------------------------


def test_patch_merges_rows_by_unique_id_and_replay_is_harmless(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case())
    note = row()
    client.patch_case(case_uuid, {"notes_section": [note]})
    client.patch_case(case_uuid, {"notes_section": [note]})  # replay after a lost response
    assert len(client.get_case(case_uuid, ["notes_section"])["notes_section"]) == 1


def test_patch_refuses_rows_without_unique_id(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case())
    with pytest.raises(errors.BadRequest):
        client.patch_case(case_uuid, {"notes_section": [{"note_text": "no id"}]})
    with pytest.raises(errors.BadRequest):
        client.patch_case(case_uuid, {"notes_section": [{**row(), "unique_id": "C9D1"}]})


def test_mock_appends_rows_without_unique_id_like_upstream(mock_primero_state):
    mock_primero_state.create_case("c1", {"module_id": "primeromodule-cp"})
    for _ in range(2):
        mock_primero_state.update_case("c1", {"notes_section": [{"note_text": "x"}]})
    assert len(mock_primero_state.get_case("c1")["data"]["notes_section"]) == 2


def test_patch_scalar_and_read_back(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, case())
    client.patch_case(case_uuid, {"age": 12})
    assert client.get_case(case_uuid, ["age"])["age"] == 12
    with pytest.raises(errors.Unprocessable):
        client.patch_case(case_uuid, {"age": 12.5})


# -- error classification ------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("forbidden", errors.Forbidden),
        ("unprocessable:sex", errors.Unprocessable),
        ("rate_limited", errors.RateLimited),
        ("down_for:60", errors.UncertainError),  # 503 on a POST: it may have been applied
    ],
)
def test_error_classification(make_client, mock_primero_state, scenario, expected):
    client = make_client()
    client.get_forms()
    mock_primero_state.set_scenario(scenario)
    with pytest.raises(expected) as raised:
        client.create_case(uuid.uuid4(), case())
    assert raised.value.error_class == expected.error_class


def test_four_xx_never_signal_the_circuit(make_client, mock_primero_state):
    client = make_client()
    for scenario, expected in (("forbidden", errors.Forbidden), ("rate_limited", errors.RateLimited)):
        mock_primero_state.set_scenario(scenario)
        with pytest.raises(expected) as raised:
            client.get_forms()
        assert raised.value.circuit_signal is False


def test_503_on_a_read_signals_the_circuit_and_carries_retry_after(make_client, mock_primero_state):
    mock_primero_state.set_scenario("locked_for_configuration:45")
    with pytest.raises(errors.ServerUnavailable) as raised:
        make_client().get_forms()
    assert raised.value.circuit_signal is True and raised.value.retry_after == 45


def test_rate_limit_carries_retry_after(make_client, mock_primero_state):
    mock_primero_state.set_scenario("rate_limited")
    with pytest.raises(errors.RateLimited) as raised:
        make_client().get_forms()
    assert raised.value.retry_after == 30


@pytest.mark.parametrize(
    "header, expected", [("30", 30), (" 7 ", 7), ("\u00b2", None), ("Wed, 21 Oct 2026 07:28:00 GMT", None)]
)
def test_retry_after_reads_only_plain_seconds(header, expected):
    """Retry-After is used only when it is a plain number of seconds; anything else is ignored, never raised."""
    response = requests.Response()
    response.headers["Retry-After"] = header
    assert http._retry_after(response) == expected


def test_unavailable_then_recovers(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unavailable_n:2")
    client = make_client()
    for _ in range(2):
        with pytest.raises(errors.ServerUnavailable):
            client.get_forms()
    assert client.get_forms()


def test_connection_refused_is_connect_failed_and_signals_the_circuit(make_client):
    client = make_client(base_url="http://127.0.0.1:9/api/v2")
    with pytest.raises(errors.ConnectFailed) as raised:
        client.get_forms()
    assert raised.value.circuit_signal is True


def test_lost_response_is_uncertain_and_case_exists(make_client, mock_primero_state):
    client, case_uuid = make_client(read_timeout=1), uuid.uuid4()
    mock_primero_state.set_scenario("lost_after_commit:1500")
    with pytest.raises(errors.UncertainError) as raised:
        client.create_case(case_uuid, case())
    assert raised.value.circuit_signal is True  # a timeout counts toward the circuit

    mock_primero_state.set_scenario("ok_204")
    assert client.get_case(case_uuid, ["id"]) is not None  # created despite the lost response
    assert client.create_case(case_uuid, case()) is CreateResult.EXISTS


def test_timeout_before_commit_is_uncertain_and_case_absent(make_client, mock_primero_state):
    client, case_uuid = make_client(read_timeout=1), uuid.uuid4()
    mock_primero_state.set_scenario("timeout_before_commit:1500")
    with pytest.raises(errors.UncertainError):
        client.create_case(case_uuid, case())

    mock_primero_state.set_scenario("ok_204")
    assert client.get_case(case_uuid, ["id"]) is None  # reconciliation finds nothing: safe to create


def test_timeout_on_read_is_transient(make_client, mock_primero_state):
    client = make_client(read_timeout=1)
    mock_primero_state.set_scenario("slow:1500")
    with pytest.raises(errors.ServerUnavailable):
        client.get_forms()


# -- probe, refer-to and configuration -----------------------------------------------


def test_probe_is_cheap_unauthenticated_and_never_downloads_forms(make_client, mock_primero_state):
    client = make_client(credentials=Credentials("gateway-test", "wrong-password"))
    client.probe()  # no credentials sent: cannot count as a failed login
    assert mock_primero_state.requests_made("GET", "/forms") == []
    assert mock_primero_state.failed_logins() == 0


def test_probe_sees_an_outage(make_client, mock_primero_state):
    mock_primero_state.set_scenario("down_for:60")
    with pytest.raises(errors.ServerUnavailable):
        make_client().probe()


def test_refer_to_sends_record_module_id_and_reads_the_real_shape(make_client):
    users = make_client().get_referral_recipients()
    assert [u["user_name"] for u in users] == ["mock.case.worker"]
    assert isinstance(users[0]["agency"], str) and "full_name" not in users[0]


def test_mock_refer_to_without_module_lists_nobody(client):
    response = client.get(MOCK_PATH + "/users/refer-to?record_type=case", HTTP_AUTHORIZATION="Basic Zzpw")
    assert response.json()["data"] == []


def test_forms_ignore_per_like_upstream(make_client):
    client = make_client()
    assert len(client.get_forms()) > 1
    assert len(client._request("GET", "forms", params={"per": 1}).json()["data"]) > 1


# -- session mode and CSRF -----------------------------------------------------------------


def test_session_mode_writes_with_the_csrf_token(make_client, mock_primero_state):
    client, case_uuid = make_client(mode="session"), uuid.uuid4()
    assert client.create_case(case_uuid, case(name_first="A")) is CreateResult.CREATED
    client.patch_case(case_uuid, {"name_last": "B"})
    assert len(mock_primero_state.requests_made("POST", "/tokens")) == 1


def test_session_mode_works_with_csrf_protection_off(make_client, mock_primero_state):
    mock_primero_state.set_scenario("csrf_off")
    client = make_client(mode="session")
    client.create_case(uuid.uuid4(), case(name_first="A"))


def test_session_mode_without_the_token_is_refused_by_the_server(make_client, live_server):
    import requests

    base = live_server.url + MOCK_PATH
    http = requests.Session()
    http.get(f"{base}/primero")
    login = {"user": {"user_name": "gateway-test", "password": "synthetic"}}
    assert http.post(f"{base}/tokens", json=login).status_code == 403  # login needs the token too


def test_session_mode_logs_in_again_with_a_fresh_csrf_token_after_expiry(make_client, mock_primero_state):
    mock_primero_state.set_scenario("token_expire_mid:2")
    client = make_client(mode="session")
    client.get_forms()
    client.create_case(uuid.uuid4(), case(name_first="A"))  # session dies mid-way: one re-login, still CSRF-valid
    assert len(mock_primero_state.requests_made("POST", "/tokens")) == 2
