"""Per-client request rate limit (System Design Document, sections 8.1 and 13.1).

Protects the gateway from a runaway loop in a calling system. Counters live in the
shared cache (Redis in deployment). If the cache is unreachable the request is
allowed: losing the limit for a while is safer than refusing referrals.
"""

import logging

from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle

try:
    from redis.exceptions import RedisError
except ImportError:  # the redis package is only needed when REDIS_URL is set
    RedisError = OSError

log = logging.getLogger("primero.api")


class ClientRateThrottle(SimpleRateThrottle):
    """Submission budget per client credential (PRIMERO_API_THROTTLE); allows the request if the cache is down."""

    scope = "client"

    def get_rate(self):
        return settings.PRIMERO["API_THROTTLE"]

    def get_cache_key(self, request, view):
        credential = getattr(request.user, "credential", None)
        if credential is None:  # unauthenticated endpoints such as health
            return None
        return self.cache_format % {"scope": self.scope, "ident": credential.pk}

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except (RedisError, OSError):
            log.warning("rate-limit cache unavailable; request allowed")
            return True


class StatusRateThrottle(ClientRateThrottle):
    """Budget of the status reads (feed, operation and referral lookups), separate from submissions
    so polling can never starve POST /referrals (section 6.3)."""

    scope = "status"

    def get_rate(self):
        return settings.PRIMERO["STATUS_THROTTLE"]
