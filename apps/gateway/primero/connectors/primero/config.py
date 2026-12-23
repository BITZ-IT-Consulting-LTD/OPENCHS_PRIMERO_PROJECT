"""Environment-name-only configuration for a database-managed Primero instance."""

import os
from dataclasses import dataclass

import requests
from django.conf import settings

from gateway.secret_store import SecretError, read_secret
from primero.connectors.auth import certificate_names, certificate_pair, missing_env, safe_text
from primero.connectors.endpoint_policy import (
    configure_session,
    endpoint_policy,
    validate_credential_bindings,
    validate_origin,
)

from .client import PrimeroClient, build_authenticator
from .client.http import HttpConfig, PrimeroHttp


@dataclass(frozen=True)
class PrimeroConfig:
    """Approved settings of a database-managed Primero destination. Secrets are environment variable names."""

    base_url: str
    auth_mode: str = "basic"
    username_env: str = ""
    secret_env: str = ""
    token_url: str = ""
    token_ca_bundle: str = ""
    token_client_certificate: bool = False
    client_id_env: str = ""
    client_secret_env: str = ""
    scope: str = ""
    client_cert_env: str = ""
    client_key_env: str = ""
    module_id: str = "primeromodule-cp"
    connect_timeout: float = 5
    read_timeout: float = 30
    ca_bundle: str = ""

    def validate(self, *, resolve=False):
        """Refuse (ValueError or UnsafeTarget) an unsafe or inconsistent configuration.

        Every credential name must be bound to the host that receives it: IdP client credentials to the
        token host, all other names to the Primero host. With `resolve`, DNS is checked as well.
        """
        validate_origin(self.base_url, resolve=resolve)
        endpoint_policy()
        if self.auth_mode not in ("basic", "session", "bearer", "idp"):
            raise ValueError("Use Basic, session, bearer or IdP authentication.")
        if type(self.token_client_certificate) is not bool:
            raise ValueError("Choose whether the token host needs a client certificate.")
        if self.auth_mode == "idp":
            if self.username_env or self.secret_env or not safe_text(self.scope, 256):
                raise ValueError("Use the IdP credential names for IdP authentication.")
            validate_origin(self.token_url, resolve=resolve)
            validate_credential_bindings(self.token_url, self.client_id_env, self.client_secret_env)
            if self.token_ca_bundle and (
                not isinstance(self.token_ca_bundle, str) or not os.path.isabs(self.token_ca_bundle)
            ):
                raise ValueError("Use an absolute token CA bundle path.")
            if self.token_client_certificate:
                names = certificate_names(self.client_cert_env, self.client_key_env)
                if not names:
                    raise ValueError("Configure the client TLS pair before using it on the token host.")
                validate_credential_bindings(self.token_url, *names)
        else:
            if (
                self.token_url
                or self.client_id_env
                or self.client_secret_env
                or self.scope
                or self.token_ca_bundle
                or self.token_client_certificate
            ):
                raise ValueError("Set IdP options only for IdP authentication.")
            if self.auth_mode == "bearer" and self.username_env:
                raise ValueError("Bearer authentication uses a token only.")
            validate_credential_bindings(self.base_url, *self._auth_names())
        if names := certificate_names(self.client_cert_env, self.client_key_env):
            validate_credential_bindings(self.base_url, *names)
            certificate_pair(*names, allow_missing=True)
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

    def _auth_names(self):
        if self.auth_mode == "idp":
            return self.client_id_env, self.client_secret_env
        if self.auth_mode == "bearer":
            return (self.secret_env,)
        return self.username_env, self.secret_env

    def credential_names(self):
        """Every variable name this destination reads: authentication, then the client TLS pair."""
        return self._auth_names() + certificate_names(self.client_cert_env, self.client_key_env)

    def missing_secrets(self):
        """The variable names this destination needs that are unset."""
        return missing_env(self.credential_names())

    def credential_source(self):
        """A callable returning the current credential values of this destination, read from its variables.

        Each name is read as `NAME` or `NAME_FILE` every time it is called, so a rotated secret file is
        noticed; SecretError (a conflict or unreadable file) is raised for the authenticator to treat as revoked.
        """
        mode = self.auth_mode

        def source() -> dict:
            if mode == "idp":
                return {
                    "IDP_CLIENT_ID": read_secret(self.client_id_env),
                    "IDP_CLIENT_SECRET": read_secret(self.client_secret_env),
                }
            if mode == "bearer":
                return {"BEARER_TOKEN": read_secret(self.secret_env)}
            return {"USERNAME": read_secret(self.username_env), "PASSWORD": read_secret(self.secret_env)}

        return source

    def _current_values(self) -> dict:
        """The credential values now; AuthError (`destination_secret_missing`) when unreadable or in conflict."""
        from primero.connectors.errors import AuthError

        try:
            return self.credential_source()()
        except SecretError:
            raise AuthError("destination_secret_missing") from None

    def make_client(self):
        """Validate, read the secrets from the environment and build a PrimeroClient.

        AuthError when a secret is unset. `bearer` is IdP mode with a static token. Primero and token
        requests both go to checked addresses only, and the token host receives the client certificate only
        when `token_client_certificate` is set.
        """
        from primero.connectors.errors import AuthError

        self.validate()
        if self.missing_secrets():
            raise AuthError("destination_secret_missing")
        http = PrimeroHttp(
            HttpConfig(
                base_url=self.base_url,
                verify=self.ca_bundle or True,
                connect_timeout=self.connect_timeout,
                read_timeout=self.read_timeout,
            )
        )
        configure_session(http.session)
        if cert := certificate_pair(self.client_cert_env, self.client_key_env):
            http.session.cert = cert
        values = self._current_values()
        auth = {
            "AUTH_MODE": "idp" if self.auth_mode == "bearer" else self.auth_mode,
            "BEARER_TOKEN": values.get("BEARER_TOKEN", ""),
            "USERNAME": values.get("USERNAME", ""),
            "PASSWORD": values.get("PASSWORD", ""),
            "CREDENTIAL_SOURCE": self.credential_source(),
            "CREDENTIAL_REFRESH_SECONDS": settings.PRIMERO.get("CREDENTIAL_REFRESH_SECONDS", 300),
        }
        if self.auth_mode == "idp":
            token_session = configure_session(requests.Session())
            if self.token_client_certificate:
                token_session.cert = cert
            auth.update(
                IDP_TOKEN_URL=self.token_url,
                IDP_CLIENT_ID=values["IDP_CLIENT_ID"],
                IDP_CLIENT_SECRET=values["IDP_CLIENT_SECRET"],
                IDP_SCOPE=self.scope,
                IDP_POST=token_session.post,
                CA_BUNDLE=self.token_ca_bundle or True,
                AUTH_PAUSE_SECONDS=settings.PRIMERO["AUTH_PAUSE_SECONDS"],
            )
        return PrimeroClient(http, build_authenticator(http, auth), module_id=self.module_id)
