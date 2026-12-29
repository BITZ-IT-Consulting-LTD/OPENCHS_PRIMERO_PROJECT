"""Settings for the BITZ Integration Gateway (OPENCHS -> Lesotho Primero CPIMS+).

All values come from the environment (see .env.example). Secrets are never
committed: in production they come from the environment's secret store.
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from gateway.secret_store import SecretError, read_secret

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    return os.environ.get(name, default)


#: Secrets whose `NAME` / `NAME_FILE` source is invalid (both set, unreadable file): variable -> message
#: without any value. `primero.checks` turns each into a startup error.
SECRET_PROBLEMS: dict[str, str] = {}


def secret(name, default=""):
    """A secret from `NAME` or the file named by `NAME_FILE` (gateway/secret_store.py).

    A conflict or an unreadable file is recorded in SECRET_PROBLEMS (reported by `manage.py check`) and
    the default is used meanwhile; the value itself never appears in a message.
    """
    try:
        return read_secret(name, default)
    except SecretError as exc:
        SECRET_PROBLEMS[name] = str(exc)
        return default


def env_bool(name, default=False):
    return env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [v.strip() for v in env(name, default).split(",") if v.strip()]


DEBUG = env_bool("DEBUG", False)

# `production` switches on the production gates: the startup system checks
# (primero/checks.py) and the two-person mapping activation. Default: development when
# DEBUG is on, production otherwise, so a forgotten setting fails safe.
ENVIRONMENT = env("PRIMERO_ENVIRONMENT", "development" if DEBUG else "production").strip().lower()
if ENVIRONMENT not in ("development", "staging", "production"):
    raise ImproperlyConfigured("PRIMERO_ENVIRONMENT must be development, staging or production")

SECRET_KEY = secret("SECRET_KEY")
if "SECRET_KEY" in SECRET_PROBLEMS:
    raise ImproperlyConfigured(SECRET_PROBLEMS["SECRET_KEY"])
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("SECRET_KEY must be set when DEBUG is off")
    SECRET_KEY = "dev-only-insecure-key"

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1" if DEBUG else "")
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "rest_framework",
    "primero",
]

MIDDLEWARE = [
    "primero.api.middleware.RequestIdMiddleware",
    "primero.observability.logging.RequestContextMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "gateway.urls"
WSGI_APPLICATION = "gateway.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# PostgreSQL only: the queue relies on SELECT ... FOR UPDATE SKIP LOCKED, partial
# indexes, sequences and advisory locks.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME", "gateway"),
        "USER": env("DB_USER", "gateway"),
        "PASSWORD": secret("DB_PASSWORD"),
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,
        # Server-side limits (milliseconds, 0 = none) so one stuck transaction cannot hold the global audit
        # lock or a row lock forever. A statement that exceeds them fails; the callers retry (section 11).
        "OPTIONS": {
            "connect_timeout": 5,
            "options": (
                f"-c statement_timeout={int(env('DB_STATEMENT_TIMEOUT_MS', '30000'))} "
                f"-c lock_timeout={int(env('DB_LOCK_TIMEOUT_MS', '5000'))} "
                f"-c idle_in_transaction_session_timeout={int(env('DB_IDLE_IN_TX_TIMEOUT_MS', '60000'))}"
            ),
        },
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Cache: holds only short-lived counters (per-client rate limit), never case data.
# Redis shares the counters between API processes; without REDIS_URL each process
# keeps its own (acceptable for a single process). The queue does not use it (DD-03).
REDIS_URL = env("REDIS_URL", "")
CACHES = {
    "default": (
        {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL, "KEY_PREFIX": "gateway"}
        if REDIS_URL
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["primero.api.parsers.BoundedJSONParser"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["primero.api.authentication.ClientKeyAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "EXCEPTION_HANDLER": "primero.api.errors.exception_handler",
    "UNAUTHENTICATED_USER": None,
    "DEFAULT_THROTTLE_CLASSES": ["primero.api.throttling.ClientRateThrottle"],
}

AUTHENTICATION_BACKENDS = ["primero.admin_lockout.LockoutBackend"]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Admin sessions: idle timeout (every request renews it), cleared when the browser closes.
SESSION_COOKIE_AGE = int(env("ADMIN_SESSION_MINUTES", "30")) * 60
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_SAMESITE = "Strict"

# Inbound request bodies are small (section 6); nginx enforces the same limit.
DATA_UPLOAD_MAX_MEMORY_SIZE = 256 * 1024

# Security headers. TLS terminates at the reverse proxy.
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
    SECURE_REDIRECT_EXEMPT = [r"^api/primero/v1/health$"]
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = False  # opt in deliberately once every subdomain serves HTTPS
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# ---------------------------------------------------------------------------
# Primero module (names match the System Design Document, section 12)
# ---------------------------------------------------------------------------
PRIMERO = {
    "BASE_URL": env("PRIMERO_BASE_URL", ""),
    "USERNAME": secret("PRIMERO_USERNAME"),
    "PASSWORD": secret("PRIMERO_PASSWORD"),
    "CA_BUNDLE": env("PRIMERO_CA_BUNDLE") or True,
    "CONNECT_TIMEOUT": int(env("PRIMERO_CONNECT_TIMEOUT", "5")),
    "READ_TIMEOUT": int(env("PRIMERO_READ_TIMEOUT", "30")),
    # Authentication to Primero (section 7): basic | session | idp. See docs/SYSTEM_DESIGN.md.
    "AUTH_MODE": env("PRIMERO_AUTH_MODE", "basic").strip().lower(),
    "AUTH_PAUSE_SECONDS": int(env("PRIMERO_AUTH_PAUSE_SECONDS", "1800")),  # Primero locks an account for 30 min
    "BEARER_TOKEN": secret("PRIMERO_BEARER_TOKEN"),
    "IDP_TOKEN_URL": env("PRIMERO_IDP_TOKEN_URL", ""),
    "IDP_CLIENT_ID": env("PRIMERO_IDP_CLIENT_ID", ""),
    "IDP_CLIENT_SECRET": secret("PRIMERO_IDP_CLIENT_SECRET"),
    "IDP_SCOPE": env("PRIMERO_IDP_SCOPE", ""),
    "CLIENT_CERT_ENV": env("PRIMERO_CLIENT_CERT_ENV", ""),
    "CLIENT_KEY_ENV": env("PRIMERO_CLIENT_KEY_ENV", ""),
    # Seconds between re-reads of the Primero credentials from their source (env or *_FILE), so a rotated
    # or revoked secret file takes effect without a restart. 0 re-reads before every request.
    "CREDENTIAL_REFRESH_SECONDS": int(env("PRIMERO_CREDENTIAL_REFRESH_SECONDS", "300")),
    # Lease safety, retry and poison guard (sections 10 and 11).
    "LEASE_GRACE_SECONDS": int(env("PRIMERO_LEASE_GRACE_SECONDS", "60")),
    "POISON_MAX_EXPIRIES": int(env("PRIMERO_POISON_MAX_EXPIRIES", "3")),
    "RETRY_AFTER_CAP_SECONDS": int(env("PRIMERO_RETRY_AFTER_CAP_SECONDS", "900")),
    # Relative paths are resolved against the project directory.
    "MAPPING_FILE": str(BASE_DIR / env("PRIMERO_MAPPING_FILE", "primero/config/lesotho.mapping.yaml")),
    "PAYLOAD_KEYS": secret("PRIMERO_PAYLOAD_KEYS"),
    "UUID_NAMESPACE": secret("PRIMERO_UUID_NAMESPACE"),
    "WORKER_BATCH": int(env("PRIMERO_WORKER_BATCH", "5")),
    "WORKER_POLL_SECONDS": float(env("PRIMERO_WORKER_POLL_SECONDS", "2")),
    "LEASE_SECONDS": int(env("PRIMERO_LEASE_SECONDS", "300")),
    "CIRCUIT_THRESHOLD": int(env("PRIMERO_CIRCUIT_THRESHOLD", "5")),
    "CIRCUIT_COOLDOWN_SECONDS": int(env("PRIMERO_CIRCUIT_COOLDOWN_SECONDS", "60")),
    "CIRCUIT_PROBE_MAX_SECONDS": int(env("PRIMERO_CIRCUIT_PROBE_MAX_SECONDS", "900")),
    # Operations sent per minute while a backlog drains after an outage (section 10.6); 0 = no limit.
    "DRAIN_RATE_PER_MINUTE": int(env("PRIMERO_DRAIN_RATE_PER_MINUTE", "30")),
    "HEARTBEAT_STALE_SECONDS": int(env("PRIMERO_HEARTBEAT_STALE_SECONDS", "120")),
    # Compare the mapping with live Primero forms and lookups (section 8.4.5); 0 disables.
    "DRIFT_CHECK_MINUTES": int(env("PRIMERO_DRIFT_CHECK_MINUTES", "60")),
    # `automatic`: the worker reconciles itself. `assisted`: unresolved operations wait for an operator (8.7).
    "RECONCILE_MODE": env("PRIMERO_RECONCILE_MODE", "automatic").strip().lower(),
    "TRUSTED_PROXY_IPS": env_list("PRIMERO_TRUSTED_PROXY_IPS"),
    "ENVIRONMENT": ENVIRONMENT,
    # Development and tests: when no mapping is active, activate the configured file automatically.
    # Production never does this: a person runs `primero_mapping activate`.
    "MAPPING_AUTO_ACTIVATE": env_bool("PRIMERO_MAPPING_AUTO_ACTIVATE", ENVIRONMENT != "production"),
    "MOCK_ENABLED": env_bool("PRIMERO_MOCK_ENABLED", False),
    # Retention (section 5.3). Terminal operations and audit events older than this are purged
    # by `primero_purge`. UNDELIVERED_PAYLOAD_DAYS (0 = never) lets the purge drop the held payload
    # of work still undelivered after that many days: an explicit, audited opt-in.
    "RETENTION_DAYS": int(env("PRIMERO_RETENTION_DAYS", "730")),
    "UNDELIVERED_PAYLOAD_DAYS": int(env("PRIMERO_UNDELIVERED_PAYLOAD_DAYS", "0")),
    # Failed API authentication: alert at this many failures within the window (incident detection).
    "AUTH_FAIL_ALERT_THRESHOLD": int(env("PRIMERO_AUTH_FAIL_ALERT_THRESHOLD", "10")),
    "AUTH_FAIL_WINDOW_MINUTES": int(env("PRIMERO_AUTH_FAIL_WINDOW_MINUTES", "10")),
    # Health detail (checks) is shown to these networks without a client key; others get {status} only.
    "HEALTH_DETAIL_NETWORKS": env_list("PRIMERO_HEALTH_DETAIL_NETWORKS", "127.0.0.1/32,::1/128"),
    "API_THROTTLE": env("PRIMERO_API_THROTTLE", "60/min"),
    # Alert notifications (section 14.4). Empty recipients and URL: notifications are off.
    "ALERT_EMAILS": env_list("PRIMERO_ALERT_EMAILS"),
    "ALERT_WEBHOOK_URL": env("PRIMERO_ALERT_WEBHOOK_URL", ""),
    "ALERT_WEBHOOK_SECRET": secret("PRIMERO_ALERT_WEBHOOK_SECRET"),
    "ALERT_WEBHOOK_TIMEOUT": float(env("PRIMERO_ALERT_WEBHOOK_TIMEOUT", "5")),
    "ALERT_ENVIRONMENT": env("PRIMERO_ALERT_ENVIRONMENT", ""),
    "ALERT_ADMIN_URL": env("PRIMERO_ALERT_ADMIN_URL", "").rstrip("/"),
    "ALERT_RENOTIFY_MINUTES": int(env("PRIMERO_ALERT_RENOTIFY_MINUTES", "60")),
    # Alert delivery and gateway-down watchdog (primero_watchdog). Added settings, see .env.example.
    "ALERT_NOTIFY_RESOLVED": env_bool("PRIMERO_ALERT_NOTIFY_RESOLVED", True),
    "WATCHDOG_HEALTH_URL": env("PRIMERO_WATCHDOG_HEALTH_URL", ""),
    "WATCHDOG_TIMEOUT": float(env("PRIMERO_WATCHDOG_TIMEOUT", "10")),
    "WATCHDOG_KEY_ENV": env("PRIMERO_WATCHDOG_KEY_ENV", ""),
    # Seconds between alert evaluations in the worker; 0 disables the evaluator.
    "ALERT_EVAL_SECONDS": int(env("PRIMERO_ALERT_EVAL_SECONDS", "60")),
    "UNRESOLVED_STUCK_MINUTES": int(env("PRIMERO_UNRESOLVED_STUCK_MINUTES", "30")),
    "NEEDS_ACTION_BACKLOG_HOURS": int(env("PRIMERO_NEEDS_ACTION_BACKLOG_HOURS", "4")),
    "QUEUE_STALLED_MINUTES": int(env("PRIMERO_QUEUE_STALLED_MINUTES", "10")),
    "CIRCUIT_ALERT_MINUTES": int(env("PRIMERO_CIRCUIT_ALERT_MINUTES", "15")),
    "CIRCUIT_ESCALATE_HOURS": [int(v) for v in env_list("PRIMERO_CIRCUIT_ESCALATE_HOURS", "4,24")],
    "UNDELIVERED_ALERT_DAYS": [int(v) for v in env_list("PRIMERO_UNDELIVERED_ALERT_DAYS", "1,3,7")],
    "CALLBACK_BACKLOG_MINUTES": int(env("PRIMERO_CALLBACK_BACKLOG_MINUTES", "60")),
    # GET /metrics (Prometheus text format, section 14.2). Empty token: the endpoint is off (404).
    "METRICS_TOKEN": secret("PRIMERO_METRICS_TOKEN"),
    # Admin login lockout (primero/admin_lockout.py): failures per user name inside the window; 0 disables.
    "ADMIN_LOCKOUT_FAILURES": int(env("PRIMERO_ADMIN_LOCKOUT_FAILURES", "5")),
    "ADMIN_LOCKOUT_MINUTES": int(env("PRIMERO_ADMIN_LOCKOUT_MINUTES", "15")),
    # Display-ID backfill (section 10.6): minutes between runs and the most referrals read per run.
    "DISPLAY_ID_BACKFILL_MINUTES": int(env("PRIMERO_DISPLAY_ID_BACKFILL_MINUTES", "5")),
    "DISPLAY_ID_BACKFILL_BATCH": int(env("PRIMERO_DISPLAY_ID_BACKFILL_BATCH", "50")),
    # Case progress from Primero (section 8.12): off until UNICEF approves it (OD-01). Minutes between
    # runs by the scheduler (0 disables), most referrals read per run, and the age in days after
    # delivery beyond which a referral is no longer polled.
    "PROGRESS_ENABLED": env_bool("PRIMERO_PROGRESS_ENABLED", False),
    "PROGRESS_MINUTES": int(env("PRIMERO_PROGRESS_MINUTES", "60")),
    "PROGRESS_BATCH": int(env("PRIMERO_PROGRESS_BATCH", "50")),
    "PROGRESS_STOP_DAYS": int(env("PRIMERO_PROGRESS_STOP_DAYS", "365")),
    # Status reads (feed, operation and referral lookups) have their own per-client budget (section 6.4).
    "STATUS_THROTTLE": env("PRIMERO_STATUS_THROTTLE", "300/min"),
    # Status callback (section 6.4): the per-client URL and secret are set with `primero_callback_config`.
    # Plain http is refused in production; private, loopback and link-local targets are refused unless
    # their network is listed in CALLBACK_ALLOWED_NETWORKS.
    "CALLBACK_ALLOW_HTTP": env_bool("PRIMERO_CALLBACK_ALLOW_HTTP", ENVIRONMENT != "production"),
    "CALLBACK_ALLOWED_NETWORKS": env_list("PRIMERO_CALLBACK_ALLOWED_NETWORKS"),
    "CALLBACK_CONNECT_TIMEOUT": float(env("PRIMERO_CALLBACK_CONNECT_TIMEOUT", "3")),
    "CALLBACK_READ_TIMEOUT": float(env("PRIMERO_CALLBACK_READ_TIMEOUT", "5")),
    "CALLBACK_MAX_RESPONSE_BYTES": int(env("PRIMERO_CALLBACK_MAX_RESPONSE_BYTES", "65536")),
    "CALLBACK_BACKOFF_BASE_SECONDS": int(env("PRIMERO_CALLBACK_BACKOFF_BASE_SECONDS", "30")),
    "CALLBACK_BACKOFF_CAP_SECONDS": int(env("PRIMERO_CALLBACK_BACKOFF_CAP_SECONDS", "3600")),
    "CALLBACK_MAX_ATTEMPTS": int(env("PRIMERO_CALLBACK_MAX_ATTEMPTS", "30")),
    "CALLBACK_WINDOW_HOURS": int(env("PRIMERO_CALLBACK_WINDOW_HOURS", "72")),
    "CALLBACK_POLL_SECONDS": int(env("PRIMERO_CALLBACK_POLL_SECONDS", "5")),
    "CALLBACK_BATCH": int(env("PRIMERO_CALLBACK_BATCH", "20")),
}

# E-mail for alert notifications (Django defaults apply when unset).
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", "25"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", False)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = secret("EMAIL_HOST_PASSWORD")
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", "10"))
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "gateway@localhost")

if PRIMERO["RECONCILE_MODE"] not in ("automatic", "assisted"):
    raise ImproperlyConfigured("PRIMERO_RECONCILE_MODE must be 'automatic' or 'assisted'")

if PRIMERO["MOCK_ENABLED"] and not DEBUG:
    raise ImproperlyConfigured("PRIMERO_MOCK_ENABLED is for development and test only (DEBUG must be on)")

# Logs: one JSON object per line in production, readable text in development (LOG_FORMAT=json|text).
# Both formats redact messages and exceptions (primero/audit/redaction.py, section 14.1).
LOG_FORMAT = env("LOG_FORMAT", "text" if DEBUG else "json").strip().lower()
if LOG_FORMAT not in ("json", "text"):
    raise ImproperlyConfigured("LOG_FORMAT must be 'json' or 'text'")

from primero.observability.logging import build_logging  # noqa: E402

LOGGING = build_logging(env("LOG_LEVEL", "INFO"), LOG_FORMAT)

# Trusted source reference connection, read only.
OPENCHS_REFERENCE = {
    "base_url": env("OPENCHS_REFSET_BASE_URL", ""),
    "token": secret("OPENCHS_REFSET_TOKEN"),
    "source_id": env("OPENCHS_REFSET_SOURCE_ID", ""),
}

# Exact host names. Non-public destinations also need an explicit approved network.
GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset(v.lower() for v in env_list("GATEWAY_DESTINATION_ALLOWED_HOSTS"))
GATEWAY_DESTINATION_ALLOWED_NETWORKS = env_list("GATEWAY_DESTINATION_ALLOWED_NETWORKS")


def outbound_credential_bindings():
    bindings = set()
    for entry in env_list("GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS"):
        host, separator, name = entry.partition("=")
        if not (host and separator and name and "=" not in name):
            raise ImproperlyConfigured(
                "Use comma-separated host=ENV_NAME entries in GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS"
            )
        bindings.add((host.casefold(), name))
    return frozenset(bindings)


GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = outbound_credential_bindings()
