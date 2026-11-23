"""Primero API v2 operations used by the gateway (System Design Document, section 7)."""

import enum
from uuid import UUID

from django.conf import settings

from . import errors
from .auth import Credentials, TokenProvider
from .http import HttpConfig, PrimeroHttp


class CreateResult(enum.Enum):
    CREATED = "created"
    EXISTS = "exists"


class PrimeroClient:
    def __init__(self, http: PrimeroHttp, tokens: TokenProvider, module_id: str = "primeromodule-cp"):
        self._http = http
        self._tokens = tokens
        self.module_id = module_id

    @classmethod
    def from_settings(cls) -> "PrimeroClient":
        conf = settings.PRIMERO
        http = PrimeroHttp(
            HttpConfig(
                base_url=conf["BASE_URL"],
                verify=conf["CA_BUNDLE"],
                connect_timeout=conf["CONNECT_TIMEOUT"],
                read_timeout=conf["READ_TIMEOUT"],
            )
        )
        tokens = TokenProvider(http, Credentials(conf["USERNAME"], conf["PASSWORD"]), conf["TOKEN_RENEW_MARGIN"])
        return cls(http, tokens)

    # -- cases -------------------------------------------------------------------

    def create_case(self, case_uuid: UUID, data: dict) -> CreateResult:
        """Create the case with the gateway's UUID. A 409 means it already exists."""
        body = {"data": {**data, "id": str(case_uuid), "module_id": data.get("module_id", self.module_id)}}
        try:
            self._request("POST", "cases", json=body)
        except errors.ConflictError:
            return CreateResult.EXISTS
        return CreateResult.CREATED

    def refer_case(self, case_uuid: UUID, data: dict) -> dict:
        response = self._request("POST", f"cases/{case_uuid}/referrals", json={"data": data})
        return _data(response)

    def patch_case(self, case_uuid: UUID, data: dict) -> None:
        self._request("PATCH", f"cases/{case_uuid}", json={"data": data})

    def get_case(self, case_uuid: UUID, fields: list[str] | None = None) -> dict | None:
        params = {"fields": ",".join(fields)} if fields else None
        try:
            response = self._request("GET", f"cases/{case_uuid}", params=params)
        except errors.NotFound:
            return None
        return _data(response)

    def list_referrals(self, case_uuid: UUID) -> list[dict]:
        return _data(self._request("GET", f"cases/{case_uuid}/referrals")) or []

    # -- configuration -----------------------------------------------------------

    def get_forms(self) -> list[dict]:
        return _data(self._request("GET", "forms")) or []

    def get_lookups(self) -> list[dict]:
        return self._paged("lookups")

    def get_locations(self) -> list[dict]:
        return self._paged("locations")

    def get_referral_recipients(self) -> list[dict]:
        """Users this account may refer cases to (Primero's own "refer to" list)."""
        return _data(self._request("GET", "users/refer-to", params={"record_type": "case"})) or []

    def _paged(self, path: str, per: int = 1000, max_pages: int = 50) -> list[dict]:
        rows = []
        for page in range(1, max_pages + 1):
            batch = _data(self._request("GET", path, params={"per": per, "page": page})) or []
            rows.extend(batch)
            if len(batch) < per:
                break
        return rows

    def probe(self) -> None:
        """Lightweight call used by the circuit breaker (section 10.4)."""
        self._request("GET", "forms", params={"per": 1})

    def logout(self) -> None:
        self._tokens.logout()

    # -- transport ---------------------------------------------------------------

    def _request(self, method, path, **kwargs):
        """Inject the token; on a 401 log in again and repeat once. A second 401 raises AuthError."""
        try:
            return self._http.request(method, path, token=self._tokens.get(), **kwargs)
        except errors.AuthError:
            self._tokens.invalidate()
        return self._http.request(method, path, token=self._tokens.get(), **kwargs)


def _data(response):
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json().get("data")
    except (ValueError, AttributeError):
        return None
