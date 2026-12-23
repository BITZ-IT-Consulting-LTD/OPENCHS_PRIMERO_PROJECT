"""Admin login lockout (System Design Document, 13.1)."""

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache

from primero.models import AuditEvent

pytestmark = pytest.mark.django_db

LOGIN = "/admin/login/"
GOOD = "synthetic-Pass-12345"


@pytest.fixture(autouse=True)
def clean_state():
    """No lockout, counter or in-process fallback state leaks between tests."""
    from primero import security

    cache.clear()
    security._local.clear()
    yield
    cache.clear()
    security._local.clear()


@pytest.fixture
def operator():
    cache.clear()
    return get_user_model().objects.create_user("operator.lock", password=GOOD, is_staff=True, is_superuser=True)


def attempt(client, password, username="operator.lock"):
    return client.post(LOGIN, {"username": username, "password": password, "next": "/admin/"})


def test_locks_after_the_configured_failures_even_with_the_right_password(client, operator):
    for _ in range(5):
        attempt(client, "wrong")
    response = attempt(client, GOOD)
    assert response.status_code == 200  # the login form again, not a redirect into the admin
    assert "_auth_user_id" not in client.session


def test_right_password_before_the_limit_still_works_and_clears_the_counter(client, operator):
    for _ in range(4):
        attempt(client, "wrong")
    assert attempt(client, GOOD).status_code == 302
    client.logout()
    for _ in range(4):
        attempt(client, "wrong")
    assert attempt(client, GOOD).status_code == 302


def test_lockout_is_per_user_name(client, operator):
    get_user_model().objects.create_user("operator.other", password=GOOD, is_staff=True, is_superuser=True)
    for _ in range(5):
        attempt(client, "wrong")
    assert attempt(client, GOOD, username="operator.other").status_code == 302


def test_failures_are_audited_and_locked_attempts_say_so(client, operator):
    # Audit rows are bounded (1st, 10th ... failure): the 1st is a bad password, the 10th is refused as locked.
    for _ in range(10):
        attempt(client, "wrong")
    events = AuditEvent.objects.filter(event_type="admin_login_failed").order_by("id")
    assert [e.data["reason_code"] for e in events] == ["bad_credentials", "locked_out"]


def test_disabled_with_zero(client, operator, settings):
    settings.PRIMERO = {**settings.PRIMERO, "ADMIN_LOCKOUT_FAILURES": 0}
    for _ in range(8):
        attempt(client, "wrong")
    assert attempt(client, GOOD).status_code == 302


def test_a_cache_outage_does_not_lock_anyone_out(client, operator, monkeypatch):
    from primero import admin_lockout

    class DownCache:
        def __getattr__(self, name):
            raise RuntimeError("cache down")

    # Patch the module-level name only: the shared cache object itself is never touched.
    monkeypatch.setattr(admin_lockout, "cache", DownCache())
    assert attempt(client, GOOD).status_code == 302
