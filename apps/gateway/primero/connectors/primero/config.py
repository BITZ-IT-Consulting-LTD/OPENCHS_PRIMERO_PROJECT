"""Environment-name-only configuration for a database-managed Primero instance."""

import os
from dataclasses import dataclass

from primero.connectors.endpoint_policy import ENV_NAME, configure_session, endpoint_policy, validate_origin

from .client import PrimeroClient, build_authenticator
from .client.http import HttpConfig, PrimeroHttp


@dataclass(frozen=True)
class PrimeroConfig:
    base_url: str
    auth_mode: str = "basic"
    username_env: str = ""
    secret_env: str = ""
    module_id: str = "primeromodule-cp"
    connect_timeout: float = 5
    read_timeout: float = 30
    ca_bundle: str = ""

    def validate(self, *, resolve=False):
        validate_origin(self.base_url, resolve=resolve)
        endpoint_policy()
        if self.auth_mode not in ("basic", "session", "bearer"):
            raise ValueError("Use Basic, session or bearer authentication.")
        if not ENV_NAME.fullmatch(self.secret_env) or (
            self.auth_mode != "bearer" and not ENV_NAME.fullmatch(self.username_env)
        ):
            raise ValueError("Use credential environment variable names.")
        if self.username_env and not ENV_NAME.fullmatch(self.username_env):
            raise ValueError("Use an account environment variable name.")
        if self.ca_bundle and not os.path.isabs(self.ca_bundle):
            raise ValueError("Use an absolute CA bundle path.")
        if not (0 < self.connect_timeout <= 30 and 0 < self.read_timeout <= 120):
            raise ValueError("Invalid connection timeouts.")
        if (
            not self.module_id
            or len(self.module_id) > 64
            or not self.module_id.isascii()
            or not self.module_id.isprintable()
        ):
            raise ValueError("Invalid module ID.")

    def missing_secrets(self):
        names = (self.secret_env,) if self.auth_mode == "bearer" else (self.username_env, self.secret_env)
        return [name for name in names if not os.environ.get(name)]

    def make_client(self):
        from primero.connectors.errors import AuthError

        if self.missing_secrets():
            raise AuthError("destination_secret_missing")
        base = validate_origin(self.base_url)
        http = PrimeroHttp(
            HttpConfig(
                base_url=base,
                verify=self.ca_bundle or True,
                connect_timeout=self.connect_timeout,
                read_timeout=self.read_timeout,
            )
        )
        configure_session(http.session)
        secret = os.environ[self.secret_env]
        auth = {
            "AUTH_MODE": "idp" if self.auth_mode == "bearer" else self.auth_mode,
            "BEARER_TOKEN": secret if self.auth_mode == "bearer" else "",
            "USERNAME": os.environ.get(self.username_env, ""),
            "PASSWORD": secret,
        }
        return PrimeroClient(http, build_authenticator(http, auth), module_id=self.module_id)
