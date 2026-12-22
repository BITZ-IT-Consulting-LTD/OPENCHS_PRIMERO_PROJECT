"""Django application configuration; wires system checks and signal receivers at start-up."""

from django.apps import AppConfig


class PrimeroConfig(AppConfig):
    """The `primero` Django application."""

    name = "primero"
    verbose_name = "Primero CPIMS+ integration"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Imported for their side effects: system checks, the payload key format check and the
        # login signal receivers (lockout counting and clearing).
        from . import admin_lockout, checks, security  # noqa: F401
        from .crypto import checks as crypto_checks  # noqa: F401
