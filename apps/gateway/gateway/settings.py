"""Settings for the BITZ Integration Gateway (OPENCHS -> Lesotho Primero CPIMS+).

All values come from the environment (see .env.example). Secrets are never
committed: in production they come from the environment's secret store.
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    return os.environ.get(name, default)


def env_bool(name, default=False):
    return env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [v.strip() for v in env(name, default).split(",") if v.strip()]


DEBUG = env_bool("DEBUG", False)

SECRET_KEY = env("SECRET_KEY")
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
        "PASSWORD": env("DB_PASSWORD", ""),
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,
        "OPTIONS": {"connect_timeout": 5},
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
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["primero.api.authentication.ClientKeyAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "EXCEPTION_HANDLER": "primero.api.errors.exception_handler",
    "UNAUTHENTICATED_USER": None,
    "DEFAULT_THROTTLE_CLASSES": ["primero.api.throttling.ClientRateThrottle"],
}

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
    SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# ---------------------------------------------------------------------------
# Primero module (names match the System Design Document, section 12)
# ---------------------------------------------------------------------------
PRIMERO = {
    "BASE_URL": env("PRIMERO_BASE_URL", ""),
    "USERNAME": env("PRIMERO_USERNAME", ""),
    "PASSWORD": env("PRIMERO_PASSWORD", ""),
    "CA_BUNDLE": env("PRIMERO_CA_BUNDLE") or True,
    "CONNECT_TIMEOUT": int(env("PRIMERO_CONNECT_TIMEOUT", "5")),
    "READ_TIMEOUT": int(env("PRIMERO_READ_TIMEOUT", "30")),
    "TOKEN_RENEW_MARGIN": int(env("PRIMERO_TOKEN_RENEW_MARGIN", "600")),
    # Relative paths are resolved against the project directory.
    "MAPPING_FILE": str(BASE_DIR / env("PRIMERO_MAPPING_FILE", "primero/config/lesotho.mapping.yaml")),
    "PAYLOAD_KEYS": env("PRIMERO_PAYLOAD_KEYS", ""),
    "UUID_NAMESPACE": env("PRIMERO_UUID_NAMESPACE", ""),
    "WORKER_BATCH": int(env("PRIMERO_WORKER_BATCH", "5")),
    "WORKER_POLL_SECONDS": float(env("PRIMERO_WORKER_POLL_SECONDS", "2")),
    "LEASE_SECONDS": int(env("PRIMERO_LEASE_SECONDS", "300")),
    "CIRCUIT_THRESHOLD": int(env("PRIMERO_CIRCUIT_THRESHOLD", "5")),
    "CIRCUIT_COOLDOWN_SECONDS": int(env("PRIMERO_CIRCUIT_COOLDOWN_SECONDS", "60")),
    "CIRCUIT_PROBE_MAX_SECONDS": int(env("PRIMERO_CIRCUIT_PROBE_MAX_SECONDS", "900")),
    "DRAIN_RATE_PER_MINUTE": int(env("PRIMERO_DRAIN_RATE_PER_MINUTE", "30")),
    "HEARTBEAT_STALE_SECONDS": int(env("PRIMERO_HEARTBEAT_STALE_SECONDS", "120")),
    # Compare the mapping with live Primero forms and lookups (section 8.4.5); 0 disables.
    "DRIFT_CHECK_MINUTES": int(env("PRIMERO_DRIFT_CHECK_MINUTES", "60")),
    # `automatic`: the worker reconciles itself. `assisted`: unresolved operations wait for an operator (8.7).
    "RECONCILE_MODE": env("PRIMERO_RECONCILE_MODE", "automatic").strip().lower(),
    "TRUSTED_PROXY_IPS": env_list("PRIMERO_TRUSTED_PROXY_IPS"),
    "MOCK_ENABLED": env_bool("PRIMERO_MOCK_ENABLED", False),
    "API_THROTTLE": env("PRIMERO_API_THROTTLE", "60/min"),
    # Alert notifications (section 14.4). Empty recipients and URL: notifications are off.
    "ALERT_EMAILS": env_list("PRIMERO_ALERT_EMAILS"),
    "ALERT_WEBHOOK_URL": env("PRIMERO_ALERT_WEBHOOK_URL", ""),
    "ALERT_WEBHOOK_SECRET": env("PRIMERO_ALERT_WEBHOOK_SECRET", ""),
    "ALERT_WEBHOOK_TIMEOUT": float(env("PRIMERO_ALERT_WEBHOOK_TIMEOUT", "5")),
    "ALERT_ENVIRONMENT": env("PRIMERO_ALERT_ENVIRONMENT", ""),
    "ALERT_ADMIN_URL": env("PRIMERO_ALERT_ADMIN_URL", "").rstrip("/"),
    "ALERT_RENOTIFY_MINUTES": int(env("PRIMERO_ALERT_RENOTIFY_MINUTES", "60")),
    # Seconds between alert evaluations in the worker; 0 disables the evaluator.
    "ALERT_EVAL_SECONDS": int(env("PRIMERO_ALERT_EVAL_SECONDS", "60")),
    "UNRESOLVED_STUCK_MINUTES": int(env("PRIMERO_UNRESOLVED_STUCK_MINUTES", "30")),
    "NEEDS_ACTION_BACKLOG_HOURS": int(env("PRIMERO_NEEDS_ACTION_BACKLOG_HOURS", "4")),
    "QUEUE_STALLED_MINUTES": int(env("PRIMERO_QUEUE_STALLED_MINUTES", "10")),
    "CIRCUIT_ALERT_MINUTES": int(env("PRIMERO_CIRCUIT_ALERT_MINUTES", "15")),
    "CIRCUIT_ESCALATE_HOURS": [int(v) for v in env_list("PRIMERO_CIRCUIT_ESCALATE_HOURS", "4,24")],
    "UNDELIVERED_ALERT_DAYS": [int(v) for v in env_list("PRIMERO_UNDELIVERED_ALERT_DAYS", "1,3,7")],
    "CALLBACK_BACKLOG_MINUTES": int(env("PRIMERO_CALLBACK_BACKLOG_MINUTES", "60")),
}

# E-mail for alert notifications (Django defaults apply when unset).
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", "25"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", False)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", "10"))
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "gateway@localhost")

if PRIMERO["RECONCILE_MODE"] not in ("automatic", "assisted"):
    raise ImproperlyConfigured("PRIMERO_RECONCILE_MODE must be 'automatic' or 'assisted'")

if PRIMERO["MOCK_ENABLED"] and not DEBUG:
    raise ImproperlyConfigured("PRIMERO_MOCK_ENABLED is for development and test only (DEBUG must be on)")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "filters": {
        "redact": {"()": "primero.audit.redaction.RedactingFilter"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain", "filters": ["redact"]},
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    # Never log request bodies: they carry child data.
    "loggers": {"django.request": {"level": "WARNING"}},
}
