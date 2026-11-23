import pytest
from django.core.cache import cache

from primero.client import PrimeroClient, TokenProvider
from primero.client.auth import Credentials
from primero.client.http import HttpConfig, PrimeroHttp
from primero.mock_primero import store

MOCK_PATH = "/mock-primero/api/v2"


@pytest.fixture(autouse=True)
def mock_primero_state():
    store.reset()
    yield store
    store.reset()


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def make_client(live_server):
    """Build a real PrimeroClient pointed at the mock served by a live test server."""

    def build(read_timeout=5, base_url=None, renew_margin=600):
        http = PrimeroHttp(HttpConfig(base_url=base_url or live_server.url + MOCK_PATH, read_timeout=read_timeout))
        tokens = TokenProvider(http, Credentials("gateway-test", "synthetic"), renew_margin)
        return PrimeroClient(http, tokens)

    return build
