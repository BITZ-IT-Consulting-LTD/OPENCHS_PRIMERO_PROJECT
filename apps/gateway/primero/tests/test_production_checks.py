"""`production_configuration` system check: one test per unsafe setting (System Design Document, 13)."""

import copy

import pytest
from django.core.exceptions import ImproperlyConfigured

from primero.checks import production_configuration

SAFE_SECRET_KEY = "synthetic-secret-key-for-tests-0123456789"


@pytest.fixture
def safe(settings, monkeypatch):
    """A fully safe production configuration. Tests then break exactly one setting."""
    settings.PRIMERO = {
        **copy.deepcopy(settings.PRIMERO),
        "ENVIRONMENT": "production",
        "MOCK_ENABLED": False,
        "MAPPING_AUTO_ACTIVATE": False,
        "BASE_URL": "https://primero.example.invalid/api/v2",
        "PAYLOAD_KEYS": "1:synthetic",
        "UUID_NAMESPACE": "00000000-0000-4000-8000-000000000000",
        "USERNAME": "gateway-test",
        "PASSWORD": "synthetic",
        "ALERT_WEBHOOK_URL": "",
    }
    settings.DEBUG = False
    settings.ALLOWED_HOSTS = ["gateway.example.invalid"]
    settings.SECRET_KEY = SAFE_SECRET_KEY
    # Patch the existing dict in place (monkeypatch restores it); overriding DATABASES itself is unsupported.
    monkeypatch.setitem(settings.DATABASES, "default", {**settings.DATABASES["default"], "PASSWORD": "synthetic"})
    settings.SESSION_COOKIE_SECURE = True
    settings.CSRF_COOKIE_SECURE = True
    settings.SECURE_HSTS_SECONDS = 31536000
    return settings


def problems():
    found = production_configuration(None)
    assert all(e.id == "primero.E001" for e in found)
    return [e.msg for e in found]


def only(fragment):
    """Exactly one problem is reported and it names `fragment`."""
    messages = problems()
    assert len(messages) == 1, messages
    assert fragment in messages[0]


def set_primero(settings, **overrides):
    settings.PRIMERO = {**copy.deepcopy(settings.PRIMERO), **overrides}


def test_safe_production_configuration_has_no_errors(safe):
    assert production_configuration(None) == []


@pytest.mark.parametrize("environment", ["development", "staging", "", None])
def test_non_production_environments_are_not_checked(safe, environment):
    set_primero(safe, ENVIRONMENT=environment)
    safe.DEBUG = True
    safe.SECRET_KEY = "dev-only"
    safe.ALLOWED_HOSTS = ["*"]
    set_primero(safe, MOCK_ENABLED=True, BASE_URL="http://x")
    assert production_configuration(None) == []


def test_debug_on(safe):
    safe.DEBUG = True
    only("DEBUG is on")


def test_mock_enabled(safe):
    set_primero(safe, MOCK_ENABLED=True)
    only("PRIMERO_MOCK_ENABLED")


@pytest.mark.parametrize("url", ["http://primero.example.invalid", "", "ftp://x", "HTTP://X"])
def test_base_url_must_be_https(safe, url):
    set_primero(safe, BASE_URL=url)
    only("PRIMERO_BASE_URL")


def test_base_url_scheme_check_is_case_insensitive(safe):
    set_primero(safe, BASE_URL="HTTPS://primero.example.invalid")
    assert problems() == []


@pytest.mark.parametrize("hosts", [[], ["*"], [".*"], ["*.example.invalid"], ["ok.example.invalid", "*"], [" * "]])
def test_allowed_hosts_empty_or_wildcard(safe, hosts):
    safe.ALLOWED_HOSTS = hosts
    only("ALLOWED_HOSTS")


def test_allowed_hosts_with_a_leading_dot_subdomain_is_accepted(safe):
    safe.ALLOWED_HOSTS = [".example.invalid"]
    assert problems() == []


@pytest.mark.parametrize(
    "key",
    ["change-me-" + "x" * 40, "dev-only-" + "x" * 40, "dev-only-insecure-key", "short-key-31-chars-0123456789ab"],
)
def test_secret_key_placeholder_or_short(safe, key):
    safe.SECRET_KEY = key
    only("SECRET_KEY")


def test_an_empty_secret_key_is_refused_by_django_itself(safe):
    # Django raises on read, so the `not settings.SECRET_KEY` branch of the check cannot be reached in practice.
    safe.SECRET_KEY = ""
    with pytest.raises(ImproperlyConfigured):
        production_configuration(None)


def test_secret_key_of_exactly_32_characters_is_accepted(safe):
    safe.SECRET_KEY = "k" * 32
    assert problems() == []


@pytest.mark.parametrize("name", ["PAYLOAD_KEYS", "UUID_NAMESPACE", "USERNAME", "PASSWORD"])
@pytest.mark.parametrize("empty", ["", None])
def test_each_required_primero_setting(safe, name, empty):
    set_primero(safe, **{name: empty})
    only(f"PRIMERO_{name} is not set")


def test_several_missing_settings_are_each_reported(safe):
    set_primero(safe, PAYLOAD_KEYS="", UUID_NAMESPACE="", USERNAME="", PASSWORD="")
    assert len(problems()) == 4


IDP_NONE = {"BEARER_TOKEN": "", "IDP_TOKEN_URL": "", "IDP_CLIENT_ID": "", "IDP_CLIENT_SECRET": ""}


@pytest.mark.parametrize(
    "idp",
    [
        {"BEARER_TOKEN": "synthetic-token"},
        {"IDP_TOKEN_URL": "https://idp.example.invalid/token", "IDP_CLIENT_ID": "gw", "IDP_CLIENT_SECRET": "s"},
    ],
)
def test_idp_mode_needs_no_primero_password(safe, idp):
    set_primero(safe, AUTH_MODE="idp", USERNAME="", PASSWORD="", **{**IDP_NONE, **idp})
    assert production_configuration(None) == []


@pytest.mark.parametrize("partial", [{}, {"IDP_TOKEN_URL": "https://idp.example.invalid/token", "IDP_CLIENT_ID": "gw"}])
def test_idp_mode_without_a_token_source(safe, partial):
    set_primero(safe, AUTH_MODE="idp", **{**IDP_NONE, **partial})
    only("PRIMERO_AUTH_MODE=idp needs")


def test_unknown_auth_mode(safe):
    set_primero(safe, AUTH_MODE="jwt")
    only("PRIMERO_AUTH_MODE must be basic, session or idp")


def test_missing_database_password(safe):
    safe.DATABASES["default"]["PASSWORD"] = ""
    only("DB_PASSWORD")


def test_database_without_a_password_key(safe):
    safe.DATABASES["default"].pop("PASSWORD")
    only("DB_PASSWORD")


@pytest.mark.parametrize("name", ["SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE"])
def test_insecure_cookies(safe, name):
    setattr(safe, name, False)
    only("cookies are not marked Secure")


@pytest.mark.parametrize("seconds", [0, None])
def test_hsts_not_enabled(safe, seconds):
    safe.SECURE_HSTS_SECONDS = seconds
    only("HSTS")


def test_hsts_setting_absent(safe):
    del safe.SECURE_HSTS_SECONDS
    only("HSTS")


def test_http_alert_webhook(safe):
    set_primero(safe, ALERT_WEBHOOK_URL="http://hooks.example.invalid/x")
    only("PRIMERO_ALERT_WEBHOOK_URL")


def test_https_alert_webhook_is_accepted(safe):
    set_primero(safe, ALERT_WEBHOOK_URL="https://hooks.example.invalid/x")
    assert problems() == []


def test_empty_alert_webhook_is_accepted(safe):
    set_primero(safe, ALERT_WEBHOOK_URL="")
    assert problems() == []


def test_mapping_auto_activate(safe):
    set_primero(safe, MAPPING_AUTO_ACTIVATE=True)
    only("PRIMERO_MAPPING_AUTO_ACTIVATE")


def test_messages_never_contain_setting_values(safe):
    set_primero(safe, BASE_URL="http://leaky-host.invalid", ALERT_WEBHOOK_URL="http://leaky-hook.invalid")
    text = " ".join(problems())
    assert "leaky" not in text
    safe.SECRET_KEY = "dev-only-leaky-secret"
    assert "leaky-secret" not in " ".join(problems())


def test_every_problem_is_reported_together(safe):
    safe.DEBUG = True
    safe.ALLOWED_HOSTS = []
    safe.SECRET_KEY = "dev-only-short"
    safe.SESSION_COOKIE_SECURE = False
    safe.SECURE_HSTS_SECONDS = 0
    set_primero(safe, MOCK_ENABLED=True, BASE_URL="http://x", MAPPING_AUTO_ACTIVATE=True, PAYLOAD_KEYS="")
    assert len(problems()) == 9
