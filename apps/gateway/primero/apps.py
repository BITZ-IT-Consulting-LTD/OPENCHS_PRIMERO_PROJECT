from django.apps import AppConfig


class PrimeroConfig(AppConfig):
    name = "primero"
    verbose_name = "Primero CPIMS+ integration"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import (  # noqa: F401  (registers the system check and the login-failure receiver)
            admin_lockout,  # noqa: F401  (clears the lockout counter on a successful login)
            checks,
            security,
        )
        from .crypto import checks as crypto_checks  # noqa: F401  (payload key format check)
