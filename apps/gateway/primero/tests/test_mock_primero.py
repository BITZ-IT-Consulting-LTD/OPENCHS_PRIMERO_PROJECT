import uuid

import pytest

BASE = "/mock-primero/api/v2"


@pytest.fixture
def auth(client):
    response = client.post(
        f"{BASE}/tokens",
        {"user": {"user_name": "gateway-test", "password": "synthetic"}},
        content_type="application/json",
    )
    assert response.status_code == 200
    return {"HTTP_AUTHORIZATION": response["Authorization"]}


def test_requires_token(client):
    assert client.get(f"{BASE}/forms").status_code == 401


def test_create_is_idempotent_on_client_uuid(client, auth):
    case_id = str(uuid.uuid4())
    body = {"data": {"id": case_id, "name_first": "Synthetic", "name_last": "Child"}}
    first = client.post(f"{BASE}/cases", body, content_type="application/json", **auth)
    second = client.post(f"{BASE}/cases", body, content_type="application/json", **auth)
    assert first.status_code == 204
    assert second.status_code == 409
    assert client.get(f"{BASE}/cases/{case_id}", **auth).json()["data"]["id"] == case_id


def test_scenario_header_overrides_per_request(client, auth):
    assert client.get(f"{BASE}/forms", HTTP_X_MOCK_SCENARIO="forbidden", **auth).status_code == 403
    assert client.get(f"{BASE}/forms", **auth).status_code == 200


def test_scenario_endpoint_selects_and_resets(client, auth):
    client.put(f"{BASE}/_scenario", {"scenario": "rate_limited"}, content_type="application/json")
    limited = client.get(f"{BASE}/forms", **auth)
    assert limited.status_code == 429
    assert limited["Retry-After"] == "30"

    client.delete(f"{BASE}/_scenario")
    assert client.get(f"{BASE}/forms", **auth).status_code == 401  # reset also clears tokens
