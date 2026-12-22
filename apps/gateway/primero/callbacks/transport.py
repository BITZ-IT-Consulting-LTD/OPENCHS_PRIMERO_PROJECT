"""SSRF-safe HTTP sender for the status callback (System Design Document, sections 6.4 and 13.1).

The callback URL is configured by an operator, but it is still treated as untrusted:

- https only, except where PRIMERO_CALLBACK_ALLOW_HTTP is on (development);
- no credentials in the URL;
- the host is resolved here and the connection is made to the checked address itself, so a DNS
  answer that changes between the check and the connect (rebinding) cannot reach another host;
- loopback, private, link-local, carrier-grade NAT, reserved and multicast addresses are refused,
  also when written as IPv4-mapped IPv6, 6to4 or NAT64, unless a network in
  PRIMERO_CALLBACK_ALLOWED_NETWORKS contains them;
- redirects are never followed; short connect and read timeouts, an overall deadline and a cap on
  the response bytes read. The response body is discarded.
"""

import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.poolmanager import PoolManager
from urllib3.util import connection as urllib3_connection
from urllib3.util.ssl_ import create_urllib3_context

USER_AGENT = "openchs-primero-gateway/0.1"
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class UnsafeTarget(Exception):
    """The callback URL or the address it resolves to is refused. `code` is a fixed, loggable string."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Policy:
    """Which outbound targets are allowed: plain HTTP or not, and the private networks that are allowed."""

    allow_http: bool = False
    allowed_networks: tuple = ()  # networks that may be private (the explicit allow-list)

    @classmethod
    def from_settings(cls, cfg: dict) -> "Policy":
        """Read PRIMERO_CALLBACK_ALLOW_HTTP and PRIMERO_CALLBACK_ALLOWED_NETWORKS."""
        networks = tuple(ipaddress.ip_network(n.strip(), strict=False) for n in cfg["CALLBACK_ALLOWED_NETWORKS"])
        return cls(allow_http=cfg["CALLBACK_ALLOW_HTTP"], allowed_networks=networks)


def _embedded_ipv4(ip):
    if ip.version != 6:
        return None
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def address_allowed(ip, policy: Policy) -> bool:
    """Whether `ip` may be connected to.

    Only global, non-multicast addresses, unless an allow-listed network contains the address. An IPv4
    address embedded in IPv6 (mapped, 6to4 or NAT64) is checked as well.
    """
    for candidate in filter(None, (ip, _embedded_ipv4(ip))):
        if any(candidate in network for network in policy.allowed_networks if network.version == candidate.version):
            continue
        if candidate.is_multicast or not candidate.is_global:
            return False
    return True


def check_url(url: str, policy: Policy) -> tuple[str, int]:
    """Syntax and scheme checks (no DNS). Returns (host, port)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeTarget("invalid_url") from None
    if parts.scheme not in ("https", "http") or (parts.scheme == "http" and not policy.allow_http):
        raise UnsafeTarget("scheme_not_allowed")
    if not parts.hostname:
        raise UnsafeTarget("invalid_url")
    if parts.username or parts.password:
        raise UnsafeTarget("credentials_in_url")
    return parts.hostname, port or (443 if parts.scheme == "https" else 80)


def resolve_checked(host: str, port: int, policy: Policy) -> list[str]:
    """Resolve `host` and return its addresses only if every one is allowed."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeTarget("resolve_failed") from None
    addresses = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not address_allowed(ip, policy):
            raise UnsafeTarget("address_not_allowed")
        addresses.append(str(ip))
    if not addresses:
        raise UnsafeTarget("resolve_failed")
    return addresses


def validate_url(url: str, policy: Policy) -> None:
    """Full check used when a URL is configured: scheme, credentials and every resolved address."""
    host, port = check_url(url, policy)
    resolve_checked(host, port, policy)


def _pinned(base, policy: Policy):
    class Pinned(base):
        def _new_conn(self):
            try:
                addresses = resolve_checked(self._dns_host, self.port, policy)
            except UnsafeTarget as exc:
                raise NewConnectionError(self, f"refused:{exc.code}") from exc
            last = None
            for address in addresses:
                try:
                    return urllib3_connection.create_connection(
                        (address, self.port),
                        self.timeout,
                        source_address=self.source_address,
                        socket_options=self.socket_options,
                    )
                except OSError as exc:
                    last = exc
            raise NewConnectionError(self, "connection failed") from last

    return Pinned


class _PinnedAdapter(HTTPAdapter):
    """Adapter that connects only to addresses `resolve_checked` approves, with TLS 1.2 or newer.

    The address is resolved and checked at connect time; the certificate is still verified against the
    host name in the URL.
    """

    def __init__(self, policy: Policy):
        self._policy = policy
        super().__init__(max_retries=0)

    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        http_pool = type("HTTPPool", (HTTPConnectionPool,), {"ConnectionCls": _pinned(HTTPConnection, self._policy)})
        https_pool = type(
            "HTTPSPool", (HTTPSConnectionPool,), {"ConnectionCls": _pinned(HTTPSConnection, self._policy)}
        )
        # urllib3's own context loads no default CAs: requests passes either certifi or the configured
        # bundle, so a private CA bundle replaces public trust rather than adding to it.
        context = create_urllib3_context(ssl_minimum_version=ssl.TLSVersion.TLSv1_2)
        self.poolmanager = PoolManager(
            num_pools=connections, maxsize=maxsize, block=block, ssl_context=context, **kwargs
        )
        self.poolmanager.pool_classes_by_scheme = {"http": http_pool, "https": https_pool}


@dataclass
class SendResult:
    """Outcome of one callback POST, with the HTTP status and a fixed error code when it failed."""

    outcome: str  # delivered, http_error, network_error, refused
    http_status: int | None = None
    error_code: str = ""


def post(
    url: str,
    body: bytes,
    headers: dict,
    *,
    policy: Policy,
    connect_timeout: float,
    read_timeout: float,
    max_response_bytes: int,
    deadline_seconds: float,
) -> SendResult:
    """POST `body`; never raises for network problems. A 2xx answer is `delivered`."""
    try:
        check_url(url, policy)
    except UnsafeTarget as exc:
        return SendResult("refused", error_code=exc.code)
    session = requests.Session()
    session.trust_env = False  # no proxy variables: the connection must go to the address we checked
    adapter = _PinnedAdapter(policy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    started = time.monotonic()
    try:
        response = session.post(
            url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers},
            timeout=(connect_timeout, read_timeout),
            allow_redirects=False,
            stream=True,
            verify=True,
        )
        try:
            read = 0
            for chunk in response.iter_content(8192):
                read += len(chunk)
                if read >= max_response_bytes or time.monotonic() - started > deadline_seconds:
                    break
        finally:
            response.close()
    except requests.exceptions.ConnectionError as exc:
        if "refused:" in str(exc):
            return SendResult("refused", error_code=_refusal_code(str(exc)))
        return SendResult("network_error", error_code="connection_error")
    except requests.exceptions.Timeout:
        return SendResult("network_error", error_code="timeout")
    except requests.exceptions.RequestException as exc:
        return SendResult("network_error", error_code=type(exc).__name__[:40])
    finally:
        session.close()
    status = response.status_code
    if 200 <= status < 300:
        return SendResult("delivered", status)
    if 300 <= status < 400:
        return SendResult("http_error", status, "redirect_refused")
    return SendResult("http_error", status, f"http_{status}")


def _refusal_code(text: str) -> str:
    for code in ("address_not_allowed", "resolve_failed"):
        if code in text:
            return code
    return "refused"
