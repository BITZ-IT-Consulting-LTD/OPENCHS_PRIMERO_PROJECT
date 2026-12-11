import base64
import uuid

BASE = "/mock-primero/api/v2"
BASIC = {"HTTP_AUTHORIZATION": "Basic " + base64.b64encode(b"gateway-test:synthetic").decode()}


def test_requires_credentials(client):
    assert client.get(f"{BASE}/forms").status_code == 401


LOGIN = {"user": {"user_name": "gateway-test", "password": "synthetic"}}


def csrf_header(client):
    return {"HTTP_X_CSRF_TOKEN": client.cookies["CSRF-TOKEN"].value}


def scenario(client, name):
    client.put(f"{BASE}/_scenario", {"scenario": name}, content_type="application/json")


def test_login_returns_cookie_and_no_token(client):
    client.get(f"{BASE}/primero")  # public: starts the session and sets the CSRF cookie
    response = client.post(f"{BASE}/tokens", LOGIN, content_type="application/json", **csrf_header(client))
    assert response.status_code == 200
    assert set(response.json()) == {"id", "user_name", "group_permission"}
    assert "Authorization" not in response and "_app_session" in response.cookies


def test_public_probe_sets_session_and_csrf_cookies(client):
    response = client.get(f"{BASE}/primero")
    assert "CSRF-TOKEN" in response.cookies and "_app_session" in response.cookies


def test_login_without_csrf_token_is_403_before_credentials_are_checked(client):
    from primero.mock_primero import store

    client.get(f"{BASE}/primero")
    wrong = {"user": {"user_name": "gateway-test", "password": "wrong-password"}}
    response = client.post(f"{BASE}/tokens", wrong, content_type="application/json")
    assert response.status_code == 403
    assert response.json()["errors"][0]["message"] == "Can't verify CSRF token authenticity."
    assert store.failed_logins("gateway-test") == 0  # CSRF is checked first: no failed login counted


def test_cookie_session_write_needs_a_current_csrf_token(client):
    client.get(f"{BASE}/primero")
    client.post(f"{BASE}/tokens", LOGIN, content_type="application/json", **csrf_header(client))
    body = {"data": {"id": str(uuid.uuid4()), "module_id": "primeromodule-cp", "name_first": "S"}}
    # The login discarded the session's token: the cookie held from before it is stale.
    stale = client.post(f"{BASE}/cases", body, content_type="application/json", **csrf_header(client))
    assert stale.status_code == 403
    client.get(f"{BASE}/forms")  # any authenticated request answers with a fresh CSRF cookie
    assert client.post(f"{BASE}/cases", body, content_type="application/json", **csrf_header(client)).status_code == 204
    assert client.get(f"{BASE}/forms").status_code == 200  # reads need no token


def test_csrf_off_scenario_needs_no_token_and_sets_no_cookie(client):
    scenario(client, "csrf_off")
    response = client.post(f"{BASE}/tokens", LOGIN, content_type="application/json")
    assert response.status_code == 200 and "CSRF-TOKEN" not in response.cookies


def test_basic_is_exempt_from_csrf(client):
    body = {"data": {"id": str(uuid.uuid4()), "module_id": "primeromodule-cp"}}
    assert client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC).status_code == 204


def test_case_outside_the_role_scope_is_403_and_a_missing_case_is_404(client):
    case_id = str(uuid.uuid4())
    body = {"data": {"id": case_id, "module_id": "primeromodule-cp"}}
    client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    scenario(client, "case_out_of_scope")
    assert client.get(f"{BASE}/cases/{case_id}", **BASIC).status_code == 403
    assert client.get(f"{BASE}/cases/{case_id}/referrals", **BASIC).status_code == 403
    patched = client.patch(f"{BASE}/cases/{case_id}", {"data": {}}, content_type="application/json", **BASIC)
    assert patched.status_code == 403
    assert client.get(f"{BASE}/cases/{uuid.uuid4()}", **BASIC).status_code == 404


def test_numeric_outside_32_bits_is_422(client):
    body = {"data": {"id": str(uuid.uuid4()), "module_id": "primeromodule-cp", "age": 2**31}}
    response = client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    assert response.status_code == 422 and response.json()["errors"][0]["detail"] == ["/age"]


def test_create_without_id_answers_200_with_the_record(client):
    body = {"data": {"module_id": "primeromodule-cp", "name_first": "S"}}
    response = client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    data = response.json()["data"]
    assert response.status_code == 200 and data["enabled"] is True and data["name_first"] == "S"
    assert "last_updated_at" in data


def test_body_over_the_proxy_limit_is_413(client, monkeypatch):
    from primero.mock_primero import views

    monkeypatch.setattr(views, "MAX_BODY_BYTES", 10)
    body = {"data": {"module_id": "primeromodule-cp"}}
    assert client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC).status_code == 413


def test_pages_are_unordered_unless_order_by_is_given(client):
    scenario(client, "unstable_order")
    seen = []
    for page in (1, 2, 3, 4):  # per=1: with no order_by a rotating order repeats and loses rows
        seen += [r["id"] for r in client.get(f"{BASE}/locations?per=1&page={page}", **BASIC).json()["data"]]
    assert sorted(seen) != [1, 2, 3, 4]
    ordered = []
    for page in (1, 2, 3, 4):
        url = f"{BASE}/locations?per=1&page={page}&order_by=id&order=asc"
        ordered += [r["id"] for r in client.get(url, **BASIC).json()["data"]]
    assert ordered == [1, 2, 3, 4]


def test_locations_default_per_is_100_and_uncapped_lookups_cap_at_1000(client):
    assert client.get(f"{BASE}/locations", **BASIC).json()["metadata"]["per"] == 100
    assert client.get(f"{BASE}/locations?per=5000", **BASIC).json()["metadata"]["per"] == 5000
    assert client.get(f"{BASE}/lookups?per=5000", **BASIC).json()["metadata"]["per"] == 1000


def test_create_is_idempotent_on_client_uuid(client):
    case_id = str(uuid.uuid4())
    body = {"data": {"id": case_id, "module_id": "primeromodule-cp", "name_first": "Synthetic"}}
    first = client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    second = client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    assert first.status_code == 204
    assert second.status_code == 409
    error = second.json()["errors"][0]
    assert set(error) == {"status", "resource", "message"}  # real shape: no `code`
    assert client.get(f"{BASE}/cases/{case_id}", **BASIC).json()["data"]["id"] == case_id


def test_create_without_client_id_is_200_with_the_id(client):
    response = client.post(
        f"{BASE}/cases", {"data": {"module_id": "primeromodule-cp"}}, content_type="application/json", **BASIC
    )
    assert response.status_code == 200 and response.json()["data"]["id"]


def test_uppercase_id_is_422(client):
    body = {"data": {"id": str(uuid.uuid4()).upper(), "module_id": "primeromodule-cp"}}
    response = client.post(f"{BASE}/cases", body, content_type="application/json", **BASIC)
    assert response.status_code == 422 and response.json()["errors"][0]["detail"] == ["/id"]


def test_scenario_header_overrides_per_request(client):
    assert client.get(f"{BASE}/forms", HTTP_X_MOCK_SCENARIO="forbidden", **BASIC).status_code == 403
    assert client.get(f"{BASE}/forms", **BASIC).status_code == 200


def test_scenario_endpoint_selects_and_resets(client):
    client.put(f"{BASE}/_scenario", {"scenario": "rate_limited"}, content_type="application/json")
    limited = client.get(f"{BASE}/forms", **BASIC)
    assert limited.status_code == 429
    assert limited["Retry-After"] == "30"

    client.delete(f"{BASE}/_scenario")
    assert client.get(f"{BASE}/forms", **BASIC).status_code == 200


def test_six_failed_logins_lock_the_account(client):
    bad = {"HTTP_AUTHORIZATION": "Basic " + base64.b64encode(b"gateway-test:wrong-password").decode()}
    for _ in range(6):
        assert client.get(f"{BASE}/forms", **bad).status_code == 401
    assert client.get(f"{BASE}/forms", **BASIC).status_code == 401  # locked, even with the right password


def test_delete_tokens_expires_every_session_of_the_user(client):
    login = {"user": {"user_name": "gateway-test", "password": "synthetic"}}
    for _ in range(2):
        client.post(f"{BASE}/tokens", login, content_type="application/json")
        cookie = client.cookies["_app_session"].value
        client.cookies.clear()
        client.cookies["_app_session"] = cookie
    first_cookie = cookie
    client.post(f"{BASE}/tokens", login, content_type="application/json")
    client.delete(f"{BASE}/tokens")
    client.cookies.clear()
    client.cookies["_app_session"] = first_cookie
    assert client.get(f"{BASE}/forms").status_code == 401
