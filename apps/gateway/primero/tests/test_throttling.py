from unittest import mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from .factories import create_client_key

pytestmark = pytest.mark.django_db

SERVICES = "/api/primero/v1/services"


@pytest.fixture(autouse=True)
def low_limit(settings):
    settings.PRIMERO = {**settings.PRIMERO, "API_THROTTLE": "2/min"}


def api(name):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key(name)}")
    return client


def test_limit_is_per_client_with_retry_after():
    first, second = api("openchs-a"), api("openchs-b")
    assert [first.get(SERVICES).status_code for _ in range(2)] == [200, 200]

    refused = first.get(SERVICES)
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "throttled"
    assert int(refused["Retry-After"]) > 0

    assert second.get(SERVICES).status_code == 200  # another client has its own budget


def test_health_is_never_throttled(client):
    assert all(client.get("/api/primero/v1/health").status_code != 429 for _ in range(5))


def test_unreachable_cache_lets_requests_through():
    caller = api("openchs-a")
    with mock.patch("django.core.cache.backends.locmem.LocMemCache.get", side_effect=RedisConnectionError):
        assert [caller.get(SERVICES).status_code for _ in range(4)] == [200] * 4
