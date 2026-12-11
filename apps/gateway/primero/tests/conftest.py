import pytest
from django.core.cache import cache

from primero.connectors.primero.client import BasicAuth, PrimeroClient, SessionAuth
from primero.connectors.primero.client.auth import Credentials
from primero.connectors.primero.client.http import HttpConfig, PrimeroHttp
from primero.mock_primero import store

MOCK_PATH = "/mock-primero/api/v2"


@pytest.fixture(autouse=True)
def mock_primero_state():
    store.reset()
    yield store
    store.reset()


@pytest.fixture(autouse=True)
def progress_off(settings):
    """Case progress (section 8.12) is off unless a test turns it on, whatever the local .env says."""
    settings.PRIMERO = {**settings.PRIMERO, "PROGRESS_ENABLED": False, "PROGRESS_MINUTES": 60}


@pytest.fixture(autouse=True)
def empty_cache():
    from primero import security

    cache.clear()
    security._local.clear()  # in-process failure counters used while the cache is down
    yield
    cache.clear()
    security._local.clear()


@pytest.fixture
def make_client(live_server):
    """Build a real PrimeroClient pointed at the mock served by a live test server.

    `mode` is "basic" (default) or "session"; `credentials` overrides the synthetic account.
    """

    def build(read_timeout=5, base_url=None, mode="basic", credentials=None, pause_seconds=1800):
        # Django's test server binds IPv4. Avoid the IPv6 fallback delay on Windows.
        local_url = live_server.url.replace("://localhost:", "://127.0.0.1:")
        http = PrimeroHttp(HttpConfig(base_url=base_url or local_url + MOCK_PATH, read_timeout=read_timeout))
        creds = credentials or Credentials("gateway-test", "synthetic")
        auth = BasicAuth(creds, pause_seconds) if mode == "basic" else SessionAuth(http, creds, pause_seconds)
        return PrimeroClient(http, auth)

    return build
