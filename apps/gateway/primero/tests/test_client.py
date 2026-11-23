"""Contract tests: the real Primero client against the mock Primero API (evidence level 2)."""

import uuid

import pytest

from primero.client import CreateResult, errors
from primero.client.auth import Credentials

pytestmark = pytest.mark.django_db(transaction=True)


def test_login_uses_token_from_authorization_header(make_client):
    assert make_client().get_forms()  # the token from the Authorization header was accepted


def test_create_then_repeat_returns_exists(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    assert client.create_case(case_uuid, {"name_first": "Synthetic"}) is CreateResult.CREATED
    assert client.create_case(case_uuid, {"name_first": "Synthetic"}) is CreateResult.EXISTS
    assert mock_primero_state.case_count() == 1


def test_create_accepts_201(make_client, mock_primero_state):
    mock_primero_state.set_scenario("ok_201")
    assert make_client().create_case(uuid.uuid4(), {}) is CreateResult.CREATED


def test_get_missing_case_returns_none(make_client):
    assert make_client().get_case(uuid.uuid4(), ["id"]) is None


def test_refer_patch_and_read_back(make_client):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, {"name_first": "Synthetic"})
    client.refer_case(case_uuid, {"transitioned_to": "synthetic.worker", "service": "medical"})
    client.patch_case(case_uuid, {"age": 12})

    case = client.get_case(case_uuid, ["id", "age"])
    assert case["id"] == str(case_uuid)
    assert case["age"] == 12
    assert [r["transitioned_to"] for r in client.list_referrals(case_uuid)] == ["synthetic.worker"]


def test_refused_referral_is_unprocessable_with_field(make_client, mock_primero_state):
    client, case_uuid = make_client(), uuid.uuid4()
    client.create_case(case_uuid, {})
    mock_primero_state.set_scenario("referral_refused")
    with pytest.raises(errors.Unprocessable) as raised:
        client.refer_case(case_uuid, {"transitioned_to": "synthetic.worker"})
    assert raised.value.field == "transitioned_to"
    assert raised.value.http_status == 422


def test_expired_token_is_renewed_once_transparently(make_client, mock_primero_state):
    mock_primero_state.set_scenario("token_expire_mid:1")
    client = make_client()
    client.get_forms()
    client.get_forms()  # first token is rejected; the client logs in again and repeats the call


def test_unauthorized_always_raises_auth_error(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unauthorized_always")
    with pytest.raises(errors.AuthError):
        make_client().get_forms()


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("forbidden", errors.Forbidden),
        ("unprocessable:sex", errors.Unprocessable),
        ("rate_limited", errors.RateLimited),
        ("down_for:60", errors.ServerUnavailable),
    ],
)
def test_error_classification(make_client, mock_primero_state, scenario, expected):
    client = make_client()
    client.get_forms()
    mock_primero_state.set_scenario(scenario)
    with pytest.raises(expected) as raised:
        client.create_case(uuid.uuid4(), {})
    assert raised.value.error_class == expected.error_class


def test_rate_limit_carries_retry_after(make_client, mock_primero_state):
    mock_primero_state.set_scenario("rate_limited")
    with pytest.raises(errors.RateLimited) as raised:
        make_client().get_forms()
    assert raised.value.retry_after == 30


def test_unavailable_then_recovers(make_client, mock_primero_state):
    mock_primero_state.set_scenario("unavailable_n:2")
    client = make_client()
    for _ in range(2):
        with pytest.raises(errors.ServerUnavailable):
            client.get_forms()
    assert client.get_forms()


def test_connection_refused_is_connect_failed(make_client):
    client = make_client(base_url="http://127.0.0.1:9/api/v2")
    with pytest.raises(errors.ConnectFailed):
        client.get_forms()


def test_lost_response_is_uncertain_and_case_exists(make_client, mock_primero_state):
    client, case_uuid = make_client(read_timeout=1), uuid.uuid4()
    client.get_forms()
    mock_primero_state.set_scenario("lost_after_commit:1500")
    with pytest.raises(errors.UncertainError):
        client.create_case(case_uuid, {})

    mock_primero_state.set_scenario("ok_204")
    assert client.get_case(case_uuid, ["id"]) is not None  # created despite the lost response
    assert client.create_case(case_uuid, {}) is CreateResult.EXISTS


def test_timeout_before_commit_is_uncertain_and_case_absent(make_client, mock_primero_state):
    client, case_uuid = make_client(read_timeout=1), uuid.uuid4()
    client.get_forms()
    mock_primero_state.set_scenario("timeout_before_commit:1500")
    with pytest.raises(errors.UncertainError):
        client.create_case(case_uuid, {})

    mock_primero_state.set_scenario("ok_204")
    assert client.get_case(case_uuid, ["id"]) is None  # reconciliation finds nothing: safe to create


def test_timeout_on_read_is_transient(make_client, mock_primero_state):
    client = make_client(read_timeout=1)
    client.get_forms()
    mock_primero_state.set_scenario("slow:1500")
    with pytest.raises(errors.ServerUnavailable):
        client.get_forms()


def test_token_renewed_when_inside_margin(make_client):
    client = make_client(renew_margin=7200)  # margin longer than the token lifetime: renew on every call
    client.get_forms()
    first = client._tokens._token
    client.get_forms()
    assert client._tokens._token != first


def test_credentials_never_show_password():
    assert "synthetic" not in repr(Credentials("gateway-test", "synthetic"))
