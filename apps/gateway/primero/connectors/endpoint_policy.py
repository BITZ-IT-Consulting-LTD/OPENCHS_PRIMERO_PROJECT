"""Bound outbound destinations to an approved HTTPS base URL (no user information, query or fragment)."""

import re
from urllib.parse import urlsplit

from django.conf import settings

from primero.callbacks.transport import Policy, UnsafeTarget, _PinnedAdapter, resolve_checked

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,127}\Z", re.ASCII)


def endpoint_policy():
    """Address policy for destinations: global addresses only, plus GATEWAY_DESTINATION_ALLOWED_NETWORKS."""
    import ipaddress

    return Policy(
        allowed_networks=tuple(
            ipaddress.ip_network(item, strict=False) for item in settings.GATEWAY_DESTINATION_ALLOWED_NETWORKS
        )
    )


def validate_origin(url, *, resolve=False):
    """Return the destination URL without a trailing slash, or raise UnsafeTarget.

    The URL must be HTTPS, at most 500 printable characters with no whitespace or backslash, on a host
    listed in GATEWAY_DESTINATION_ALLOWED_HOSTS, with no user information, query or fragment. With
    `resolve`, every address the host resolves to must also pass `endpoint_policy()`.
    """
    if not isinstance(url, str) or len(url) > 500 or any(c.isspace() or c in "\\" or not c.isprintable() for c in url):
        raise UnsafeTarget("invalid_destination_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeTarget("invalid_destination_url") from None
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise UnsafeTarget("invalid_destination_url")
    if parts.hostname.lower() not in settings.GATEWAY_DESTINATION_ALLOWED_HOSTS:
        raise UnsafeTarget("destination_host_not_allowed")
    if resolve:
        resolve_checked(parts.hostname, port or 443, endpoint_policy())
    return url.rstrip("/")


def validate_credential_bindings(url, *names):
    """Refuse (ValueError) a credential variable name not bound to this URL's host.

    GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS pairs each host with the environment variable names it may
    receive, so a secret issued for one host is never sent to another.
    """
    host = urlsplit(url).hostname
    bindings = settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS
    if any(not ENV_NAME.fullmatch(name) or (host, name) not in bindings for name in names):
        raise ValueError("Use credential environment names assigned to this host.")


def configure_session(session):
    """Harden a session for a destination: proxy variables ignored, TLS 1.2 or newer, checked addresses only.

    HTTPS connections are made to an address `endpoint_policy()` approved, so a DNS answer that
    changes between the check and the connect cannot redirect the request.
    """
    session.trust_env = False
    session.mount("https://", _PinnedAdapter(endpoint_policy()))
    return session


def checked_path(path, *, allow_remote_id=True):
    """Return `path` if it is a safe absolute request path, else raise ValueError.

    Allowed: a leading `/`, then letters, digits and `/_~.-`; no `.` or `..` segment, no leading `//`,
    at most 260 characters. `{remote_id}` is accepted as a placeholder unless `allow_remote_id` is False.
    """
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or len(path) > 260:
        raise ValueError("Invalid destination path.")
    check = path.replace("{remote_id}", "id") if allow_remote_id else path
    if not re.fullmatch(r"/[A-Za-z0-9/_~.-]*", check) or any(p in (".", "..") for p in check.split("/")):
        raise ValueError("Invalid destination path.")
    return path
