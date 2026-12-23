"""Hard limits on inbound JSON and the timestamp rule (System Design Document, section 6)."""

import json

import pytest
from rest_framework.test import APIClient

from primero.api.parsers import MAX_JSON_DEPTH, nesting_depth

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

URL = "/api/primero/v1/referrals"


@pytest.fixture
def api():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key()}")
    return client


def post_raw(api, raw: bytes, **extra):
    return api.generic("POST", URL, raw, content_type="application/json", HTTP_IDEMPOTENCY_KEY="idem-key-0001", **extra)


def error_code(response):
    return response.json()["error"]["code"]


def test_deeply_nested_body_is_a_400_not_a_500(api):
    response = post_raw(api, b"[" * 100_000)
    assert response.status_code == 400 and error_code(response) == "invalid_json"


def test_nesting_just_over_the_limit_is_refused_and_at_the_limit_is_parsed(api):
    over = b'{"a":' * (MAX_JSON_DEPTH + 1) + b"1" + b"}" * (MAX_JSON_DEPTH + 1)
    assert post_raw(api, over).status_code == 400
    assert nesting_depth(b'{"a":' * MAX_JSON_DEPTH + b"1" + b"}" * MAX_JSON_DEPTH) == MAX_JSON_DEPTH


def test_brackets_inside_strings_do_not_count_as_nesting():
    assert nesting_depth(b'{"a":"' + b"[" * 500 + b'\\"[["}') == 1


def test_a_nested_case_value_within_the_limit_still_works(api):
    body = referral_body(case={"extra": {"a": {"b": {"c": [1, 2]}}}})
    assert api.post(URL, body, format="json", HTTP_IDEMPOTENCY_KEY="idem-key-0001").status_code == 202


def test_a_huge_integer_is_a_400(api):
    response = post_raw(api, b'{"referral": {"x": ' + b"9" * 6000 + b"}}")
    assert response.status_code == 400 and error_code(response) == "malformed_request"


def test_oversized_body_is_refused_from_the_declared_length(api):
    response = post_raw(api, b'{"a":"' + b"x" * (300 * 1024) + b'"}')
    assert response.status_code == 413 and error_code(response) == "payload_too_large"


def test_oversized_body_is_refused_on_the_bytes_read_when_the_header_lies(api, monkeypatch):
    from primero.api import middleware

    monkeypatch.setattr(middleware.RequestIdMiddleware, "_too_large", staticmethod(lambda request: None))
    response = post_raw(api, b'{"a":"' + b"x" * (300 * 1024) + b'"}')
    assert response.status_code == 413 and error_code(response) == "payload_too_large"


def test_a_non_ascii_declared_length_is_not_a_server_error(api):
    """A Content-Length of Unicode digits is not a number to compare; the request fails as a client error.

    Django then reads no body, so the referral is refused as incomplete, in the usual envelope.
    """
    response = post_raw(api, b"{}", CONTENT_LENGTH="\u00b2")
    assert response.status_code == 422 and error_code(response) == "validation_failed"


def test_chunked_body_is_refused(api):
    response = post_raw(api, b'{"a":"' + b"x" * (300 * 1024) + b'"}', HTTP_TRANSFER_ENCODING="chunked")
    assert response.status_code == 411 and error_code(response) == "length_required"
    small = post_raw(api, b"{}", HTTP_TRANSFER_ENCODING="chunked")
    assert small.status_code == 411


# -- confirmed_at must state its offset -------------------------------------------------------


def post_with_confirmed_at(api, value):
    body = referral_body()
    body["referral"]["confirmed_at"] = value
    return api.post(URL, body, format="json", HTTP_IDEMPOTENCY_KEY="idem-key-0001")


@pytest.mark.parametrize("value", ["2000-01-01T10:00:00", "2000-01-01 10:00:00", "2000-01-01", "2000-01-01T10:00"])
def test_naive_confirmed_at_is_refused_with_a_field_error(api, value):
    response = post_with_confirmed_at(api, value)
    assert response.status_code == 422
    assert {"path": "referral.confirmed_at", "code": "timezone_required"} in response.json()["error"]["fields"]


@pytest.mark.parametrize("value", ["2000-01-01T10:00:00Z", "2000-01-01T12:00:00+02:00", "2000-01-01T10:00:00.5+00:00"])
def test_confirmed_at_with_an_offset_is_accepted(api, value):
    assert post_with_confirmed_at(api, value).status_code == 202


def test_malformed_confirmed_at_is_still_invalid(api):
    response = post_with_confirmed_at(api, "yesterday")
    assert response.status_code == 422
    assert {"path": "referral.confirmed_at", "code": "invalid"} in response.json()["error"]["fields"]


def test_validate_endpoint_reports_a_naive_timestamp(api):
    body = referral_body()
    body["referral"]["confirmed_at"] = "2000-01-01T10:00:00"
    response = api.post(f"{URL}/validate", json.loads(json.dumps(body, default=str)), format="json")
    assert response.status_code == 200 and response.json()["valid"] is False
