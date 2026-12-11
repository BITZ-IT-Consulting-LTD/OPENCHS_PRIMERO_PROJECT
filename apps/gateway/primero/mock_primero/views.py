"""Fake Primero API v2 for development and contract tests.

Mirrors the behaviour of real Primero v2.16 as read from its source (System Design Document,
sections 7 and 17.2): HTTP Basic, a session cookie from `POST /tokens` (no token in the response),
Bearer tokens in identity-provider mode, `{status, resource, detail?, message}` errors, 204 on
create with a client id, 200 on referral create, silent dropping of unwritable fields, no
uniqueness check on referrals, and the 6-failure account lockout. Cookie sessions are
CSRF-protected exactly like upstream (`CsrfProtection`, `ApplicationApiController`):
a `CSRF-TOKEN` cookie on every request that passes authentication (and on the public `GET /primero`),
`X-CSRF-Token` required on POST/PATCH/PUT/DELETE including the login, the token dropped from the
session at login, Basic and Bearer exempt, and `csrf_off` standing for `PRIMERO_USE_CSRF_PROTECTION=false`.
Faults are injected with
`PUT .../_scenario {"scenario": "<name>[:<arg>]"}` or, per request, the `X-Mock-Scenario` header.
`PUT .../_progress {"case_id", "referral_status", "case_status"}` sets the status of the gateway's referral
transitions on a case and the case status (case progress, section 8.12).
"""

import base64
import secrets
import time
import uuid
from datetime import datetime, timezone

from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import config_data, store, validation

STALL_MS = 35_000  # default stall: longer than the gateway's read timeout
SESSION_COOKIE = "_app_session"
CSRF_COOKIE = "CSRF-TOKEN"
MAX_BODY_BYTES = 50 * 1024 * 1024  # Primero's bundled nginx: NGINX_CLIENT_MAX_BODY_SIZE=50M
WRITE_METHODS = ("POST", "PATCH", "PUT", "DELETE")
# What upstream's ReferralsController#refer permits; anything else is silently dropped.
REFERRAL_PARAMS = (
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
)


def _error(request, http_status, detail=None, message="mock error"):
    """Real shape: `status`, `resource`, `detail` (only when present), `message`. No `code`."""
    body = {"status": http_status, "resource": request.path.replace("/mock-primero", "", 1), "message": message}
    if detail:
        body["detail"] = detail
    return Response({"errors": [body]}, status=http_status)


def _unauthenticated():
    """Devise's failure app answers 401 with its own body, not the errors array."""
    return Response({"error": "You need to sign in or sign up before continuing."}, status=401)


def _basic(request):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return None
    try:
        user, _, password = base64.b64decode(header[6:]).decode().partition(":")
    except ValueError:
        return None
    return user, password


class MockView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    requires_auth = True
    counts_calls = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        header = request.headers.get("X-Mock-Scenario")
        self.scenario = store.Scenario.parse(header) if header else store.scenario()
        if self.counts_calls and not header:
            store.count_call()
            store.log_request(request.method, request.path.replace("/mock-primero/api/v2", "", 1))

    def handle(self, request, handler, *args, **kwargs):
        """Apply the scenario's global faults, authenticate, then run the handler."""
        if int(request.META.get("CONTENT_LENGTH") or 0) > MAX_BODY_BYTES:
            return Response({"error": "Request Entity Too Large"}, status=413)  # nginx, before Primero
        fault = self.global_fault(request)
        if fault is not None:
            return fault
        if self.requires_auth:
            refusal = self.authenticate(request)
            if refusal is not None:
                return refusal
        if not self.csrf_applies(request):
            return handler(request, *args, **kwargs)
        # `set_csrf_cookie` runs before the action; `protect_from_forgery` right after it.
        session_id, real = store.csrf_session(request.COOKIES.get(SESSION_COOKIE, ""))
        if request.method in WRITE_METHODS and not self.csrf_valid(request, real):
            response = _error(request, 403, message="Can't verify CSRF token authenticity.")
        else:
            response = handler(request, *args, **kwargs)
        if session_id != request.COOKIES.get(SESSION_COOKIE, ""):
            response.set_cookie(SESSION_COOKIE, session_id)
        response.set_cookie(CSRF_COOKIE, f"m{secrets.token_hex(4)}.{real}", path="/", samesite="Strict")
        return response

    def csrf_applies(self, request) -> bool:
        """Upstream `use_csrf_protection?`: not for Basic, not in identity-provider mode."""
        return (
            self.scenario.name != "csrf_off"
            and _basic(request) is None
            and not request.headers.get("Authorization", "").startswith("Bearer ")
        )

    @staticmethod
    def csrf_valid(request, real: str) -> bool:
        header = request.headers.get("X-CSRF-Token", "")
        return bool(header) and header.endswith("." + real)

    def authenticate(self, request):
        name = self.scenario.name
        if name == "unauthorized_always":
            return _unauthenticated()
        basic = _basic(request)
        if basic is not None:  # stateless; skips CSRF; failed attempts count towards the lockout
            user, password = basic
            valid = bool(user and password) and password != "wrong-password" and name != "bad_credentials"
            return None if store.attempt_login(user, valid) else _unauthenticated()
        bearer = request.headers.get("Authorization", "")
        key = bearer[7:] if bearer.startswith("Bearer ") else request.COOKIES.get(SESSION_COOKIE, "")
        calls = store.use_session(key) if key else None
        if calls is None:
            return _unauthenticated()
        if name == "token_expire_mid" and calls > int(self.scenario.arg or 1):
            store.revoke_session(key)
            return _unauthenticated()
        return None

    def global_fault(self, request):
        name, arg = self.scenario.name, self.scenario.arg
        if name == "slow":
            time.sleep(int(arg or 0) / 1000)
        if name == "down_for" and time.monotonic() - self.scenario.started_at < float(arg or 0):
            return _error(request, 503)
        if name == "unavailable_n" and self.scenario.calls <= int(arg or 0):
            return _error(request, 503)
        if name == "locked_for_configuration":  # upstream: 503 with Retry-After while an admin edits config
            response = _error(request, 503, message="LockedForConfigurationUpdate")
            response["Retry-After"] = arg or "30"
            return response
        if name == "rate_limited":
            response = _error(request, 429)
            response["Retry-After"] = arg or "30"
            return response
        if name == "forbidden" and self.requires_auth:
            return _error(request, 403)
        return None


class ScenarioView(MockView):
    """Test control: select the active scenario and reset state."""

    requires_auth = False
    counts_calls = False

    def put(self, request):
        selected = store.set_scenario((request.data or {}).get("scenario", "ok_204"))
        return Response({"scenario": selected.name, "arg": selected.arg})

    def delete(self, request):
        store.reset()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProgressView(MockView):
    """Test control: set the status of the gateway's referral transitions on a case, and the case status."""

    requires_auth = False
    counts_calls = False

    def put(self, request):
        data = request.data or {}
        if not store.set_progress(str(data.get("case_id") or ""), data.get("referral_status"), data.get("case_status")):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class IdpTokenView(MockView):
    """Stands in for an external identity provider (client-credentials grant). Not part of Primero."""

    requires_auth = False
    counts_calls = False
    parser_classes = [FormParser, JSONParser]

    def post(self, request):
        data = request.data or {}
        if not data.get("client_id") or data.get("client_secret") in (None, "", "wrong-secret"):
            return Response({"error": "invalid_client"}, status=401)
        token = "idp-" + secrets.token_hex(8)
        store.add_session(token, data["client_id"])
        return Response({"access_token": token, "token_type": "Bearer", "expires_in": 3600})


class TokensView(MockView):
    requires_auth = False

    def post(self, request):
        return self.handle(request, self._login)

    def delete(self, request):
        """Upstream expires every session of the user, not just this one."""
        basic = _basic(request)
        key = request.COOKIES.get(SESSION_COOKIE, "")
        entry = store._sessions.get(key)
        user = basic[0] if basic else (entry[0] if entry else None)
        if user:
            store.revoke_sessions_of(user)
        return Response({}, status=status.HTTP_200_OK)

    def _login(self, request):
        user = (request.data or {}).get("user") or {}
        name, password = user.get("user_name"), user.get("password")
        valid = bool(name and password) and password != "wrong-password" and self.scenario.name != "bad_credentials"
        if self.scenario.name == "unauthorized_always" or not (name and store.attempt_login(name, valid)):
            return _unauthenticated()
        session_id = secrets.token_hex(16)
        store.add_session(session_id, name)
        store.drop_csrf(request.COOKIES.get(SESSION_COOKIE, ""))  # the old session is gone, its token with it
        # Native mode: the body has no token; the session is a cookie.
        response = Response({"id": 1, "user_name": name, "group_permission": "self"}, status=status.HTTP_200_OK)
        response.set_cookie(SESSION_COOKIE, session_id)
        return response


class PrimeroInfoView(MockView):
    """`GET /primero`: tiny and public upstream (the circuit probe)."""

    requires_auth = False

    def get(self, request):
        return self.handle(request, lambda r: Response({"data": {"agencies": [], "system_options": {}}}))


def _unwritable(scenario) -> set[str]:
    return set(scenario.arg.split("|")) if scenario.name == "unwritable" and scenario.arg else set()


def _out_of_scope(request, scenario, case):
    """Upstream finds the record first (404) and then authorises it: an existing record the role
    cannot read answers 403 (`CanCan::AccessDenied`)."""
    if case is not None and scenario.name == "case_out_of_scope":
        return _error(request, 403, message="Forbidden")
    return None


class CasesView(MockView):
    def post(self, request):
        return self.handle(request, self._create)

    def _create(self, request):
        data = (request.data or {}).get("data") or {}
        name, arg = self.scenario.name, self.scenario.arg
        if name == "unprocessable":
            return _error(request, 422, detail=[f"/{arg or 'name_first'}"])
        clean, bad = validation.validate(data, data.get("module_id"), created=True, dropped=_unwritable(self.scenario))
        if bad:
            return _error(request, 422, detail=bad)
        if name == "timeout_before_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
            return _error(request, 503)
        client_id = clean.get("id")
        case_id = client_id or str(uuid.uuid4())
        clean.pop("id", None)
        if not store.create_case(case_id, clean):
            return _error(request, 409, message="Conflict: A record with this id already exists")
        if name == "lost_after_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
        if client_id:  # upstream: 204 when the client supplied the id, else 200 with it (never 201)
            return Response(status=status.HTTP_204_NO_CONTENT)
        case = store.get_case(case_id)
        body = {"id": case_id, "enabled": True, "last_updated_at": case["last_updated_at"], **clean}
        return Response({"data": body}, status=status.HTTP_200_OK)


class CaseDetailView(MockView):
    def get(self, request, case_id):
        return self.handle(request, self._get, case_id)

    def patch(self, request, case_id):
        return self.handle(request, self._patch, case_id)

    def _get(self, request, case_id):
        case = store.get_case(str(case_id))
        if case is None:
            return _error(request, 404)
        refusal = _out_of_scope(request, self.scenario, case)
        if refusal is not None:
            return refusal
        everything = {
            "id": case["id"],
            "case_id_display": case["case_id_display"],
            "last_updated_at": case["last_updated_at"],
            "status": case["status"],
            **case["data"],
        }
        requested = request.query_params.get("fields")
        if not requested:
            return Response({"data": everything})
        # Upstream: the requested fields intersected with those the role may read; the rest vanish.
        readable = (
            set(validation.writable_fields(case["data"].get("module_id")))
            | set(validation.ALWAYS_PERMITTED)
            | {"status"}
        )
        wanted = {f for f in requested.split(",") if f in readable}
        return Response({"data": {k: v for k, v in everything.items() if k in wanted or k == "id"}})

    def _patch(self, request, case_id):
        name, arg = self.scenario.name, self.scenario.arg
        if name == "unprocessable":
            return _error(request, 422, detail=[f"/{arg or 'data'}"])
        existing = store.get_case(str(case_id))
        if existing is None:
            return _error(request, 404)
        refusal = _out_of_scope(request, self.scenario, existing)
        if refusal is not None:
            return refusal
        data = (request.data or {}).get("data") or {}
        clean, bad = validation.validate(
            data, existing["data"].get("module_id"), created=False, dropped=_unwritable(self.scenario)
        )
        if bad:
            return _error(request, 422, detail=bad)
        if name == "timeout_before_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
            return _error(request, 503)
        case, changed = store.update_case(str(case_id), clean)
        if name == "lost_after_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
        # Upstream returns only the changed fields plus id, enabled and last_updated_at.
        return Response(
            {"data": {"id": case["id"], "enabled": True, "last_updated_at": case["last_updated_at"], **changed}}
        )


def _transition(case_id: str, data: dict) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "type": "Referral",
        "record_id": case_id,
        "record_type": "case",
        "transitioned_by": "mock.integration",
        "status": "in_progress",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "remote": False,
        "consent_overridden": False,
        **data,
    }


class CaseReferralsView(MockView):
    def get(self, request, case_id):
        return self.handle(request, self._list, case_id)

    def post(self, request, case_id):
        return self.handle(request, self._refer, case_id)

    def _list(self, request, case_id):
        case = store.get_case(str(case_id))
        if case is None:
            return _error(request, 404)
        refusal = _out_of_scope(request, self.scenario, case)
        if refusal is not None:
            return refusal
        return Response({"data": [{**t, "record_access_denied": False} for t in case["referrals"]]})

    def _refer(self, request, case_id):
        name, arg = self.scenario.name, self.scenario.arg
        body = (request.data or {}).get("data") or {}
        data = {k: v for k, v in body.items() if k in REFERRAL_PARAMS}  # type_of_referral, agency: dropped
        case = store.get_case(str(case_id))
        if case is None:
            return _error(request, 404)
        refusal = _out_of_scope(request, self.scenario, case)
        if refusal is not None:
            return refusal
        recipient = data.get("transitioned_to")
        known = {r["user_name"] for r in config_data.RECIPIENTS if not r["disabled"]}
        if name == "referral_refused" or (not data.get("remote") and not recipient):
            return _error(request, 422, detail="transitioned_to")
        if recipient and not data.get("remote") and recipient not in known:
            return _error(request, 422, detail="transitioned_to")  # recipient lacks receive_referral
        consented = case["data"].get("consent_for_services") and case["data"].get("disclosure_other_orgs")
        if not consented and not data.get("consent_overridden"):
            return _error(request, 422, detail="consent")
        if name == "refer_500_before_commit":
            return _error(request, 500)
        if name == "refer_stall":  # a slow Primero: lets a test hold a worker mid-request
            time.sleep(int(arg or STALL_MS) / 1000)
        # No uniqueness check upstream: a repeated POST creates a second referral.
        transition = store.add_referral(str(case_id), _transition(str(case_id), data))
        if name in ("refer_lost_response", "lost_after_commit"):
            time.sleep(int(arg or STALL_MS) / 1000)
        if name == "refer_504_after_commit":
            return _error(request, 504, message="Gateway Timeout")
        return Response(
            {
                "data": {
                    **transition,
                    "record_access_denied": False,
                    "user_can_accept_or_reject": False,
                    "record": {"id": str(case_id), "enabled": True, "last_updated_at": case["last_updated_at"]},
                }
            },
            status=status.HTTP_200_OK,
        )


def _page(request, rows, *, default_per=20, max_per=1000, scenario=None):
    """Primero-style pagination: `per` and `page` plus metadata.

    Upstream adds no ORDER BY unless `order_by` is given (`OrderByPropertyService`), so without it
    the page order is whatever the database returns; the `unstable_order` scenario rotates the rows
    on every request to model that. `order_by` and `order` sort on that attribute.
    """
    per = int(request.query_params.get("per") or default_per)
    per = min(per, max_per) if max_per else per
    page = int(request.query_params.get("page") or 1)
    order_by = request.query_params.get("order_by")
    rows = list(rows)
    if order_by:
        rows.sort(key=lambda row: row.get(order_by) if row.get(order_by) is not None else "")
        if request.query_params.get("order") == "desc":
            rows.reverse()
    elif scenario is not None and scenario.name == "unstable_order" and rows:
        turn = scenario.calls % len(rows)
        rows = rows[turn:] + rows[:turn]
    chunk = rows[(page - 1) * per : page * per]
    return Response({"data": chunk, "metadata": {"total": len(rows), "per": per, "page": page}})


class FormsView(MockView):
    def get(self, request):
        return self.handle(request, self._forms)

    def _forms(self, request):
        # Upstream ignores `per` (no pagination) and returns every matching form with all its fields.
        module = request.query_params.get("module_id")
        forms = [f for f in config_data.FORMS if not module or module in f["module_ids"]]
        return Response({"data": forms})


class LookupsView(MockView):
    def get(self, request):
        changed = self.scenario.name == "lookup_label_changed"
        rows = config_data.lookups(label_changed=changed)
        # Lookups: `per` defaults to 20 and is capped at 1000 (`Pagination` concern).
        return self.handle(request, lambda r: _page(r, rows, scenario=self.scenario))


class LocationsView(MockView):
    def get(self, request):
        # Locations override `per`: default 100 and no cap (`LocationsController#per`).
        return self.handle(
            request, lambda r: _page(r, config_data.LOCATIONS, default_per=100, max_per=0, scenario=self.scenario)
        )


class ReferToView(MockView):
    def get(self, request):
        return self.handle(request, self._users)

    def _users(self, request):
        # Without `record_module_id` upstream only lists users whose role has
        # receive_referral_different_module, which is nobody here.
        if request.query_params.get("record_type") != "case" or not request.query_params.get("record_module_id"):
            return Response({"data": []})
        return Response({"data": config_data.RECIPIENTS})
