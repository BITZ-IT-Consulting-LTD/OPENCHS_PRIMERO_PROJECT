"""Startup check: a configured PRIMERO_PAYLOAD_KEYS must parse (System Design Document, section 13.2).

An empty value is left to the production configuration check; a malformed or duplicated one stops
`manage.py check` (run by `entrypoint.sh`) with a clear message instead of failing at the first request.
"""

from django.conf import settings
from django.core.checks import Error, register
from django.core.exceptions import ImproperlyConfigured

from .payload import PayloadCipher


@register(deploy=False)
def payload_keys_are_valid(app_configs, **kwargs):
    """System check: error `primero.E012` when PRIMERO_PAYLOAD_KEYS is set but does not parse."""
    value = settings.PRIMERO.get("PAYLOAD_KEYS", "")
    if not value.strip():
        return []
    try:
        PayloadCipher.from_setting(value)
    except ImproperlyConfigured as exc:
        return [Error(str(exc), id="primero.E012")]
    return []
