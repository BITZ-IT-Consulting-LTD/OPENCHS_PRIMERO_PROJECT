"""Settings for the test suite: debug on, mock Primero and the synthetic mapping."""

import os

from cryptography.fernet import Fernet

# Forced, not defaulted: a developer's .env may point at a real Primero, and no test may reach it.
os.environ["DEBUG"] = "True"
os.environ["PRIMERO_MOCK_ENABLED"] = "True"

from .settings import *  # noqa: E402,F401,F403
from .settings import BASE_DIR, DATABASES, PRIMERO  # noqa: E402

# Parallel runs against one database server each need their own test database.
DATABASES["default"]["TEST"] = {"NAME": os.environ.get("TEST_DB_NAME") or None}

# Tests never need Redis; each test starts with an empty in-process cache.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

PRIMERO = {
    **PRIMERO,
    # No real Primero, whatever the local .env says: tests that need one point at the mock themselves.
    "BASE_URL": "",
    "USERNAME": "",
    "PASSWORD": "",
    "AUTH_MODE": "basic",
    "BEARER_TOKEN": "",
    "IDP_TOKEN_URL": "",
    "IDP_CLIENT_SECRET": "",
    "PROGRESS_ENABLED": False,
    "MAPPING_FILE": str(BASE_DIR / "primero" / "config" / "mock.mapping.yaml"),
    # Generated per test run: nothing secret is stored in the repository.
    "PAYLOAD_KEYS": "1:" + Fernet.generate_key().decode(),
    "UUID_NAMESPACE": "00000000-0000-4000-8000-000000000000",
    "CIRCUIT_COOLDOWN_SECONDS": 1,
    # Off in the worker so fault scenarios count only delivery calls; drift has its own tests.
    "DRIFT_CHECK_MINUTES": 0,
    # Same for the alert evaluator; test_alerts.py turns it on.
    "ALERT_EVAL_SECONDS": 0,
}
