"""Authentication of calling systems (OPENCHS) by client key and source IP."""

import ipaddress

from django.conf import settings
from django.utils import timezone
from rest_framework import authentication, exceptions

from primero.models import ClientCredential
from primero.security import record_client_auth_failure

from .keys import parse_token, secret_matches


class ApiClient:
    """The authenticated caller, as seen by DRF permissions and views."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, credential: ClientCredential):
        self.credential = credential
        self.name = credential.name

    def __str__(self):
        return self.name


class ClientKeyAuthentication(authentication.BaseAuthentication):
    """`Authorization: Bearer <client key>`, checked against the stored hash, then status and source IP (section 6.1).

    A malformed, unknown or revoked key is 401. A valid key that is inactive, or used from an
    address outside its allow list (when one is set), is 403. Every failure is audited and counted
    by source.
    """

    keyword = "Bearer"

    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        if not header:
            return None
        scheme, _, token = header.partition(" ")
        parsed = parse_token(token.strip()) if scheme == self.keyword else None
        if parsed is None:
            self._failed(request, None, "malformed")
            raise exceptions.AuthenticationFailed()

        prefix, secret = parsed
        credential = ClientCredential.objects.filter(key_prefix=prefix).first()
        if credential is None or not secret_matches(secret, credential.key_hash) or credential.revoked_at:
            self._failed(request, prefix, "bad_key")
            raise exceptions.AuthenticationFailed()
        if not credential.is_active:
            self._failed(request, prefix, "inactive")
            raise exceptions.PermissionDenied()
        if credential.allowed_ips and not _ip_allowed(client_ip(request), credential.allowed_ips):
            self._failed(request, prefix, "ip_not_allowed")
            raise exceptions.PermissionDenied()

        ClientCredential.objects.filter(pk=credential.pk).update(last_used_at=timezone.now())
        return ApiClient(credential), credential

    @staticmethod
    def _failed(request, prefix, reason):
        """Audit and count the failure; a source that keeps failing gets 429 (a valid key is never blocked)."""
        if record_client_auth_failure(prefix, reason, client_ip(request)):
            raise exceptions.Throttled(wait=60)

    def authenticate_header(self, request):
        return self.keyword


def client_ip(request) -> str:
    """Source IP. `X-Real-IP` is trusted only when the direct peer is a configured proxy."""
    remote = request.META.get("REMOTE_ADDR", "")
    if remote in settings.PRIMERO["TRUSTED_PROXY_IPS"]:
        return request.headers.get("X-Real-IP", remote)
    return remote


def _ip_allowed(ip: str, allowed: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address == ipaddress.ip_address(entry) for entry in allowed)
