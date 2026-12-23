"""Startup system checks: refuse to start a production gateway with an unsafe configuration.

Run by `manage.py check` (the entrypoint runs it before every service starts). Each
problem is an Error, so Django stops. Values are never printed, only the setting name.
"""

from django.conf import settings
from django.core.checks import Error, Tags, Warning, register


@register(deploy=False)
def secret_sources(app_configs, **kwargs):
    """Every secret has at most one source, and a `NAME_FILE` can be read (primero.E015), in every environment.

    Setting both `NAME` and `NAME_FILE`, or pointing `NAME_FILE` at a missing or unreadable file, stops
    `manage.py check`. Messages name the variable only, never a value.
    """
    return [
        Error(f"Invalid secret configuration: {text}.", id="primero.E015") for text in settings.SECRET_PROBLEMS.values()
    ]


@register(deploy=False)
def lease_safety_margin(app_configs, **kwargs):
    """Lease and sweeper timing must leave room for a stalled worker (section 11.2), in every environment.

    A worker renews its lease and then sends. Primero has no uniqueness check on referrals, so
    a worker that stalls between the two for longer than the lease must never be able to send
    after the sweeper and another worker have acted. The lease must outlast several calls, and
    the sweeper grace must outlast the longest single call.
    """
    cfg = settings.PRIMERO
    call = cfg["CONNECT_TIMEOUT"] + cfg["READ_TIMEOUT"]
    errors = []
    if cfg["LEASE_SECONDS"] < 4 * call:
        errors.append(
            Error(
                f"PRIMERO_LEASE_SECONDS ({cfg['LEASE_SECONDS']}) must be at least 4 times the connect plus read "
                f"timeout ({call} s), that is {4 * call} s.",
                id="primero.E010",
            )
        )
    if cfg["LEASE_GRACE_SECONDS"] < call:
        errors.append(
            Error(
                f"PRIMERO_LEASE_GRACE_SECONDS ({cfg['LEASE_GRACE_SECONDS']}) must be at least the connect plus "
                f"read timeout ({call} s).",
                id="primero.E011",
            )
        )
    return errors


@register(deploy=False)
def production_configuration(app_configs, **kwargs):
    """Refuse a production start with an unsafe setting (primero.E001).

    Covers debug, the mock, plain HTTP, an empty or wildcard host list, a weak secret key, missing keys or
    credentials, insecure cookies, no HSTS and mapping auto-activation.
    """
    cfg = settings.PRIMERO
    if cfg.get("ENVIRONMENT") != "production":
        return []
    problems: list[str] = []

    if settings.DEBUG:
        problems.append("DEBUG is on")
    if cfg["MOCK_ENABLED"]:
        problems.append("PRIMERO_MOCK_ENABLED is on")
    if not str(cfg["BASE_URL"]).lower().startswith("https://"):
        problems.append("PRIMERO_BASE_URL must be an https:// URL")
    if not settings.ALLOWED_HOSTS or any(h.strip() in ("*", ".*") or h.startswith("*") for h in settings.ALLOWED_HOSTS):
        problems.append("ALLOWED_HOSTS is empty or contains a wildcard")
    if (
        not settings.SECRET_KEY
        or settings.SECRET_KEY.startswith(("change-me", "dev-only"))
        or len(settings.SECRET_KEY) < 32
    ):
        problems.append("SECRET_KEY is missing, a placeholder or shorter than 32 characters")
    for name in ("PAYLOAD_KEYS", "UUID_NAMESPACE"):
        if not cfg[name]:
            problems.append(f"PRIMERO_{name} is not set")
    mode = cfg["AUTH_MODE"]
    if mode in ("basic", "session"):
        for name in ("USERNAME", "PASSWORD"):
            if not cfg[name]:
                problems.append(f"PRIMERO_{name} is not set (PRIMERO_AUTH_MODE={mode})")
    elif mode == "idp":
        has_client = all(cfg[n] for n in ("IDP_TOKEN_URL", "IDP_CLIENT_ID", "IDP_CLIENT_SECRET"))
        if not cfg["BEARER_TOKEN"] and not has_client:
            problems.append("PRIMERO_AUTH_MODE=idp needs PRIMERO_BEARER_TOKEN or the PRIMERO_IDP_* client settings")
    else:
        problems.append("PRIMERO_AUTH_MODE must be basic, session or idp")
    if not settings.DATABASES["default"].get("PASSWORD"):
        problems.append("DB_PASSWORD is not set")
    if not settings.SESSION_COOKIE_SECURE or not settings.CSRF_COOKIE_SECURE:
        problems.append("session and CSRF cookies are not marked Secure")
    if not getattr(settings, "SECURE_HSTS_SECONDS", 0):
        problems.append("HSTS is not enabled")
    if cfg["ALERT_WEBHOOK_URL"] and not cfg["ALERT_WEBHOOK_URL"].lower().startswith("https://"):
        problems.append("PRIMERO_ALERT_WEBHOOK_URL must be an https:// URL")
    if cfg["MAPPING_AUTO_ACTIVATE"]:
        problems.append("PRIMERO_MAPPING_AUTO_ACTIVATE is on (production mappings are activated by a person)")

    return [Error(f"Unsafe production configuration: {text}.", id="primero.E001") for text in problems]


@register(Tags.database)
def outbound_connection_configuration(app_configs, databases=None, **kwargs):
    """Check approved enabled connections without DNS, external requests or credential values."""
    from django.core.exceptions import ValidationError
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder

    from primero.connectors.auth import missing_env
    from primero.destinations import LEGACY_DESTINATION
    from primero.models import Destination, ReferenceConnection
    from primero.services.connection_config import configured_destination
    from primero.services.openchs_reference import configured_reference
    from primero.services.reference_sets import ReferenceError

    problems = []
    for alias in databases or ():
        # Startup can run on a blank database or while a rolling migration is underway.
        migrated = MigrationRecorder(connections[alias]).applied_migrations()
        if ("primero", "0014_destination_connection_approval") in migrated:
            destinations = (
                Destination.objects.using(alias)
                .filter(enabled=True, environment=settings.PRIMERO["ENVIRONMENT"])
                .exclude(pk=LEGACY_DESTINATION)
            )
            for destination in destinations:
                try:
                    config = configured_destination(destination)
                    missing = config.missing_secrets()
                except ValidationError:
                    problems.append(
                        Warning(f"Destination {destination.pk} has invalid outbound settings.", id="primero.E013")
                    )
                else:
                    problems.extend(_secret_problems(config.credential_names()))
                    if missing:
                        problems.append(
                            Warning(
                                f"Destination {destination.pk}: credential variable is not set: {', '.join(missing)}.",
                                id="primero.E013",
                            )
                        )
        if ("primero", "0019_reference_auth_modes") in migrated:
            references = ReferenceConnection.objects.using(alias).filter(
                enabled=True, source__is_active=True, source__revoked_at__isnull=True
            )
            for reference in references.only("base_url", "secret_env", "auth_config"):
                try:
                    _, config = configured_reference(reference)
                    missing = missing_env(config.auth_env_names())
                    problems.extend(_secret_problems(config.auth_env_names()))
                except ReferenceError:
                    problems.append(
                        Warning(
                            f"Reference connection {reference.pk} has invalid outbound settings.", id="primero.E013"
                        )
                    )
                else:
                    if missing:
                        problems.append(
                            Warning(
                                f"Reference connection {reference.pk}: "
                                f"credential variable is not set: {', '.join(missing)}.",
                                id="primero.E013",
                            )
                        )
    return problems


def _secret_problems(names):
    """An Error (primero.E015) for each variable among `names` whose `NAME` / `NAME_FILE` source is invalid."""
    from gateway.secret_store import problem_with

    return [
        Error(f"Invalid secret configuration: {text}.", id="primero.E015")
        for name in names
        if (text := problem_with(name))
    ]


@register(deploy=False)
def legacy_client_tls(app_configs, **kwargs):
    """When client TLS variable names are configured, both must be set to existing absolute local files."""
    from primero.connectors.auth import certificate_pair
    from primero.connectors.errors import AuthError

    cfg = settings.PRIMERO
    try:
        certificate_pair(cfg.get("CLIENT_CERT_ENV", ""), cfg.get("CLIENT_KEY_ENV", ""))
    except (AuthError, ValueError, OSError):
        return [
            Error(
                "Primero client TLS environment variables must point to two existing absolute local files.",
                id="primero.E014",
            )
        ]
    return []
