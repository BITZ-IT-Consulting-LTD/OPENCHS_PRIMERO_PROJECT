"""Primero API v2 operations used by the gateway (System Design Document, section 7)."""

import enum
import re
from datetime import UTC, date, datetime
from uuid import UUID

from django.conf import settings

from primero.connectors import errors
from primero.connectors.auth import DEFAULT_REFRESH_SECONDS

from .auth import Authenticator, build_authenticator, settings_credential_source
from .http import HttpConfig, PrimeroHttp

# Primero accepts only lowercase-hex UUIDs for a client `id` and for subform `unique_id`.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Exactly the parameters upstream's ReferralsController#refer permits; anything else is dropped there.
REFERRAL_PARAMS = frozenset(
    {
        "transitioned_to",
        "transitioned_to_remote",
        "transitioned_to_agency",
        "service",
        "service_record_id",
        "remote",
        "type_of_export",
        "notes",
        "consent_overridden",
        "authorized_role_unique_id",
        "allow_case_creation",
        "service_external_referral_registry",
        "service_implementing_agency_registry_id",
    }
)


# Never compared by the read-back: the id itself, and keys that are not mapped targets.
_NOT_COMPARED = frozenset({"id", "module_id", "unique_id", "_destroy"})


def case_create_body(case_uuid, data):
    """The create body, with the gateway's case UUID as a lowercase `id` (Primero refuses upper case)."""
    return {"data": {**data, "id": str(case_uuid).lower()}}


def referral_create_body(data):
    """The referral body with only the parameters Primero permits; it would drop others silently."""
    return {"data": {key: value for key, value in data.items() if key in REFERRAL_PARAMS}}


class CreateResult(enum.Enum):
    """Outcome of `create_case`: CREATED, or EXISTS when Primero answered 409."""

    CREATED = "created"
    EXISTS = "exists"


def is_primero_uuid(value) -> bool:
    """Whether `value` is a lowercase-hex UUID string, the only form Primero accepts for ids."""
    return isinstance(value, str) and bool(_UUID_RE.match(value))


def require_subform_ids(data: dict) -> None:
    """Every subform row needs a client lowercase-hex `unique_id`.

    Primero merges rows by `unique_id`; a row without one is appended again on every replay.
    """
    for rows in data.values():
        if not isinstance(rows, list) or not any(isinstance(r, dict) for r in rows):
            continue
        for row in rows:
            if isinstance(row, dict) and not is_primero_uuid(row.get("unique_id")):
                raise errors.BadRequest("subform_row_without_unique_id")


def _empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


def _instant(value):
    """Parse an ISO date or datetime. Returns (value, has_time) or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text), False
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC), True


def _day(value):
    return value.date() if isinstance(value, datetime) else value


def same_value(sent, saved) -> bool:
    """Whether Primero kept `sent`, tolerating its normalisation of dates, booleans and numbers.

    Lookup and free-text values must be equal; a date-only value matches the same day written as a
    date-time; a datetime matches the same instant (milliseconds, `Z` or `+00:00`); tick boxes match
    `"true"`/`"false"`; multi-select lists match in any order.
    """
    if isinstance(sent, bool) or isinstance(saved, bool):
        return str(sent).lower() == str(saved).lower()
    if isinstance(sent, (int, float)) and isinstance(saved, (int, float)):
        return sent == saved
    if isinstance(sent, list) and isinstance(saved, list):
        if all(not isinstance(v, (dict, list)) for v in sent + saved):
            return sorted(map(str, sent)) == sorted(map(str, saved))
        return len(sent) == len(saved) and all(same_value(a, b) for a, b in zip(sent, saved, strict=True))
    if sent == saved:
        return True
    left, right = _instant(sent), _instant(saved)
    if left and right:
        if left[1] and right[1]:
            return left[0] == right[0]
        return _day(left[0]) == _day(right[0])
    return False


def unsaved_fields(sent: dict, saved: dict | None) -> list[str]:
    """IDs of the fields in `sent` (present, non-empty) that `saved` does not hold. Never values.

    A subform row is found by its `unique_id`; a missing row is reported as the subform's ID and a
    differing or missing row field as `subform.field`. Empty values are skipped: clearing a field
    may legitimately leave it absent.
    """
    saved = saved or {}
    missing = []
    for key, wanted in sent.items():
        if key in _NOT_COMPARED or _empty(wanted):
            continue
        have = saved.get(key)
        if isinstance(wanted, list) and any(isinstance(row, dict) for row in wanted):
            rows = {r.get("unique_id"): r for r in have or [] if isinstance(r, dict)}
            for row in wanted:
                if not isinstance(row, dict) or row.get("_destroy"):
                    continue
                kept = rows.get(row.get("unique_id"))
                if kept is None:
                    missing.append(key)
                    continue
                missing += [f"{key}.{sub}" for sub in unsaved_fields(row, kept)]
        elif _empty(have) or not same_value(wanted, have):
            missing.append(key)
    return sorted(set(missing))


class PrimeroClient:
    """Primero API v2 calls used by the gateway (sections 7.2 and 8.8).

    Plain data in and out. The authenticator adds credentials to each request; a 401 leads to at most one
    fresh login, and only in modes where it can mean an expired session or token.
    """

    def __init__(
        self,
        http: PrimeroHttp,
        auth: Authenticator,
        module_id: str = "primeromodule-cp",
        verify_saved: bool = True,
    ):
        self._http = http
        self._auth = auth
        self.module_id = module_id
        self.verify_saved = verify_saved

    @classmethod
    def from_settings(cls) -> "PrimeroClient":
        """Build the client for the instance configured in settings.PRIMERO."""
        conf = settings.PRIMERO
        http = PrimeroHttp(
            HttpConfig(
                base_url=conf["BASE_URL"],
                verify=conf["CA_BUNDLE"],
                connect_timeout=conf["CONNECT_TIMEOUT"],
                read_timeout=conf["READ_TIMEOUT"],
            )
        )
        from primero.connectors.auth import certificate_pair

        if cert := certificate_pair(conf.get("CLIENT_CERT_ENV", ""), conf.get("CLIENT_KEY_ENV", "")):
            http.session.cert = cert
        rotation = {
            "CREDENTIAL_SOURCE": settings_credential_source(conf),
            "CREDENTIAL_REFRESH_SECONDS": conf.get("CREDENTIAL_REFRESH_SECONDS", DEFAULT_REFRESH_SECONDS),
        }
        return cls(http, build_authenticator(http, {**conf, **rotation}))

    # -- cases -------------------------------------------------------------------

    def create_case(self, case_uuid: UUID, data: dict) -> CreateResult:
        """Create the case with the gateway's UUID. A 409 means it already exists.

        Primero answers 204 when the client sent an id (200 without one), never 201. Without
        `module_id` it saves an empty case, so it is mandatory here.

        Primero drops fields the role cannot write without an error, so after a create the
        sent fields are read back and `FieldsNotSaved` names the ones that were lost. (After a 409
        nothing is compared: the case is older than this request.)
        """
        if not data.get("module_id"):
            raise errors.BadRequest("module_id_missing")
        if "incident_details" in data:
            # A create stores it as inert embedded data; only a PATCH creates Incident records.
            raise errors.BadRequest("incident_details_on_create")
        require_subform_ids(data)
        body = case_create_body(case_uuid, data)
        try:
            self._request("POST", "cases", json=body)
        except errors.ConflictError:
            return CreateResult.EXISTS
        self.verify_fields_saved(case_uuid, data)
        return CreateResult.CREATED

    def refer_case(self, case_uuid: UUID, data: dict) -> dict:
        """POST the referral (200 with the transition).

        Not idempotent upstream: callers read the referral list first and reconcile any
        uncertain outcome; never resend blindly.
        """
        if not (data.get("transitioned_to") or data.get("remote")):
            raise errors.BadRequest("referral_without_recipient")
        response = self._request("POST", f"cases/{case_uuid}/referrals", json=referral_create_body(data))
        return _data(response) or {}

    def patch_case(self, case_uuid: UUID, data: dict) -> None:
        """PATCH, then read the sent fields back (`FieldsNotSaved` names any that were dropped).

        Every subform row, `incident_details` rows included, needs a UUID `unique_id`: without one
        each replay appends a row (for `incident_details`, another Incident record).
        """
        require_subform_ids(data)
        self._request("PATCH", f"cases/{case_uuid}", json={"data": data})
        self.verify_fields_saved(case_uuid, data)

    def verify_fields_saved(self, case_uuid: UUID, sent: dict) -> None:
        """One `GET ?fields=` of the fields just sent; FieldsNotSaved with their IDs if any is missing.

        Compared: every sent field that is not empty (lookup values equal; dates, booleans and
        numbers allowing for Primero's normalisation). A read that fails is not a verdict and
        propagates as its own error.
        """
        names = sorted(k for k, v in sent.items() if k not in _NOT_COMPARED and not _empty(v))
        if not self.verify_saved or not names:
            return
        saved = self.get_case(case_uuid, names)
        if saved is None:
            raise errors.NotFound("not_found_after_write")
        missing = unsaved_fields(sent, saved)
        if missing:
            raise errors.FieldsNotSaved(missing)

    def get_case(self, case_uuid: UUID, fields: list[str] | None = None) -> dict | None:
        """Fields the role cannot read are silently omitted by Primero, not an error."""
        params = {"fields": ",".join(fields)} if fields else None
        try:
            response = self._request("GET", f"cases/{case_uuid}", params=params)
        except errors.NotFound:
            return None
        return _data(response)

    def list_referrals(self, case_uuid: UUID) -> list[dict]:
        """The case's referral transitions: id, transitioned_to, service, notes, status, ..."""
        return _data(self._request("GET", f"cases/{case_uuid}/referrals")) or []

    # -- configuration -----------------------------------------------------------

    def get_forms(self) -> list[dict]:
        """The module's case forms with every field; not paginated upstream, so one call returns them all."""
        params = {"record_type": "case", "module_id": self.module_id}
        return _data(self._request("GET", "forms", params=params)) or []

    def get_lookups(self) -> list[dict]:
        """Every lookup with its values, read page by page."""
        return self._paged("lookups")

    def get_locations(self) -> list[dict]:
        """Every location, disabled ones included, read page by page."""
        return self._paged("locations")

    def get_referral_recipients(self) -> list[dict]:
        """Users this account may refer cases to.

        `record_module_id` is required: without it Primero only lists users whose role holds
        receive_referral_different_module.
        """
        params = {"record_type": "case", "record_module_id": self.module_id}
        return _data(self._request("GET", "users/refer-to", params=params)) or []

    def _paged(self, path: str, per: int = 1000, max_pages: int = 50) -> list[dict]:
        """Walk the pages in a fixed order.

        Upstream adds no ORDER BY unless `order_by` is given (`OrderByPropertyService.apply_order`),
        so rows can repeat or vanish between pages; `id` is the primary key.
        """
        rows = []
        for page in range(1, max_pages + 1):
            params = {"per": per, "page": page, "order_by": "id", "order": "asc"}
            batch = _data(self._request("GET", path, params=params)) or []
            rows.extend(batch)
            if len(batch) < per:
                break
        return rows

    def probe(self) -> None:
        """Cheap reachability call for the circuit breaker (section 10.4).

        `GET /api/v2/primero` is tiny and public upstream, so it needs no credentials and a
        probe can never count as a failed login. (`per` is ignored by `/forms`, which would
        download every form.)
        """
        self._request("GET", "primero", authenticated=False)

    def logout(self) -> None:
        """No-op by design: DELETE /tokens expires every other session of this user."""
        self._auth.logout()

    # -- transport ---------------------------------------------------------------

    def _request(self, method, path, *, authenticated=True, **kwargs):
        """Add credentials. On a 401, log in once more where that makes sense (session, idp
        client credentials); otherwise pause and raise AuthError (never hammer Primero)."""
        if not authenticated:
            return self._http.request(method, path, **kwargs)
        retried = False
        while True:
            try:
                return self._http.request(method, path, headers=self._auth.headers(), **kwargs)
            except errors.AuthError as exc:
                if exc.reason != "unauthorized" or not self._auth.on_unauthorized(retried):
                    raise
                retried = True


def _data(response):
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json().get("data")
    except (ValueError, AttributeError):
        return None
