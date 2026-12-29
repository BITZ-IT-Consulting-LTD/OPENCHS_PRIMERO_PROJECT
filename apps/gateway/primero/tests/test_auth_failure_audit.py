"""Failed authentication cannot grow the audit chain without bound (System Design Document, 13.1)."""

from unittest import mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from primero import security
from primero.alerts import evaluate_backend
from primero.models import Alert, AuditEvent

from .factories import create_client_key

pytestmark = pytest.mark.django_db

SERVICES = "/api/primero/v1/services"


@pytest.fixture(autouse=True)
def fresh_local_counters(monkeypatch):
    security._local.clear()
    monkeypatch.setattr(security, "SOURCE_LIMIT_PER_MINUTE", 10_000)  # off unless a test turns it on
    yield
    security._local.clear()


def fail(client, prefix="abcd1234", n=1):
    codes = []
    for _ in range(n):
        response = client.get(SERVICES, HTTP_AUTHORIZATION=f"Bearer ochs_{prefix}_secretsecret")
        codes.append(response.status_code)
    return codes


def rows():
    return AuditEvent.objects.filter(event_type="auth_failed")


def test_a_flood_from_one_source_writes_a_handful_of_aggregated_rows(client):
    fail(client, n=250)
    counts = sorted(r.data["count"] for r in rows())
    assert counts == [1, 10, 100]
    assert all("window_start" in r.data for r in rows())


def test_rotating_prefixes_cannot_exceed_the_per_window_cap(client):
    for i in range(60):
        fail(client, prefix=f"{i:08x}")
    assert rows().count() <= security.AUDIT_ROWS_PER_WINDOW


def test_cache_outage_does_not_lift_the_cap(client):
    broken = RedisConnectionError("down")
    with (
        mock.patch("django.core.cache.backends.locmem.LocMemCache.add", side_effect=broken),
        mock.patch("django.core.cache.backends.locmem.LocMemCache.incr", side_effect=broken),
    ):
        codes = fail(client, n=120)
        for i in range(40):
            fail(client, prefix=f"{i:08x}")
    assert set(codes) == {401}  # authentication itself is unaffected
    assert 0 < rows().count() <= security.AUDIT_ROWS_PER_WINDOW


def test_cache_outage_still_trips_the_alert_from_in_process_counts(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "AUTH_FAIL_ALERT_THRESHOLD": 5}
    with mock.patch("django.core.cache.backends.locmem.LocMemCache.add", side_effect=OSError):
        fail(client, n=6)
    assert Alert.objects.filter(dedup_key="client_auth_failures", resolved_at__isnull=True).exists()


def test_a_source_over_the_limit_gets_429_and_writes_nothing_more(client, monkeypatch):
    monkeypatch.setattr(security, "SOURCE_LIMIT_PER_MINUTE", 5)
    codes = fail(client, n=8)
    assert codes[:5] == [401] * 5 and codes[5:] == [429] * 3
    response = client.get(SERVICES, HTTP_AUTHORIZATION="Bearer ochs_abcd1234_secretsecret")
    assert response["Retry-After"] and response.json()["error"]["code"] == "throttled"
    assert rows().count() == 1  # the 1st failure only


def test_a_valid_key_is_never_blocked_by_the_source_limit(client, monkeypatch):
    monkeypatch.setattr(security, "SOURCE_LIMIT_PER_MINUTE", 2)
    token = create_client_key()
    fail(client, n=6)
    assert client.get(SERVICES, HTTP_AUTHORIZATION=f"Bearer {token}").status_code == 200


def test_the_evaluator_counts_failures_from_aggregated_rows_not_row_count(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "AUTH_FAIL_ALERT_THRESHOLD": 10}
    fail(client, n=12)  # rows: counts 1 and 10 -> two rows, twelve failures
    assert rows().count() == 2
    evaluate_backend()
    assert Alert.objects.filter(dedup_key="client_auth_failures", resolved_at__isnull=True).exists()
