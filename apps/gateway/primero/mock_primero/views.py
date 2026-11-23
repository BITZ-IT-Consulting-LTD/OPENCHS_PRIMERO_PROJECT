"""Fake Primero API v2 for development and contract tests (#45).

Follows the documented Primero v2 behaviour (System Design Document, section 7) and
injects the faults listed in section 17.2. The active scenario is set with
`PUT .../_scenario {"scenario": "<name>[:<arg>]"}` or, per request, with the
`X-Mock-Scenario` header.
"""

import base64
import json
import secrets
import time
import uuid

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import config_data, store

TOKEN_LIFETIME_SECONDS = 3600
STALL_MS = 35_000  # default stall: longer than the gateway's read timeout


def _error(http_status, code, detail=None):
    body = {"status": http_status, "code": code, "message": "mock error"}
    if detail:
        body["detail"] = detail
    return Response({"errors": [body]}, status=http_status)


def _bearer(request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:] if header.startswith("Bearer ") else ""


def _make_token() -> str:
    def encode(part):
        return base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()

    claims = {"sub": "mock", "exp": int(time.time()) + TOKEN_LIFETIME_SECONDS, "jti": secrets.token_hex(8)}
    return f"{encode({'alg': 'none'})}.{encode(claims)}.mock"


class MockView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    requires_token = True
    counts_calls = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        header = request.headers.get("X-Mock-Scenario")
        self.scenario = store.Scenario.parse(header) if header else store.scenario()
        if self.counts_calls and not header:
            store.count_call()

    def handle(self, request, handler, *args, **kwargs):
        """Apply the scenario's global faults, check the token, then run the handler."""
        fault = self.global_fault()
        if fault is not None:
            return fault
        if self.requires_token:
            token = _bearer(request)
            if self.scenario.name == "unauthorized_always":
                return _error(401, "unauthorized")
            calls = store.use_token(token)
            if calls is None:
                return _error(401, "unauthorized")
            if self.scenario.name == "token_expire_mid" and calls > int(self.scenario.arg or 1):
                store.revoke_token(token)
                return _error(401, "unauthorized")
        return handler(request, *args, **kwargs)

    def global_fault(self):
        name, arg = self.scenario.name, self.scenario.arg
        if name == "slow":
            time.sleep(int(arg or 0) / 1000)
        if name == "down_for" and time.monotonic() - self.scenario.started_at < float(arg or 0):
            return _error(503, "unavailable")
        if name == "unavailable_n" and self.scenario.calls <= int(arg or 0):
            return _error(503, "unavailable")
        if name == "rate_limited":
            response = _error(429, "rate_limited")
            response["Retry-After"] = "30"
            return response
        if name == "forbidden" and self.requires_token:
            return _error(403, "forbidden")
        return None


class ScenarioView(MockView):
    """Test control: select the active scenario and reset state."""

    requires_token = False
    counts_calls = False

    def put(self, request):
        selected = store.set_scenario((request.data or {}).get("scenario", "ok_204"))
        return Response({"scenario": selected.name, "arg": selected.arg})

    def delete(self, request):
        store.reset()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TokensView(MockView):
    requires_token = False

    def post(self, request):
        return self.handle(request, self._login)

    def delete(self, request):
        store.revoke_token(_bearer(request))
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _login(self, request):
        user = (request.data or {}).get("user") or {}
        if self.scenario.name == "unauthorized_always" or not user.get("user_name") or not user.get("password"):
            return _error(401, "unauthorized")
        token = _make_token()
        store.add_token(token)
        response = Response({"id": 1, "user_name": user["user_name"]}, status=status.HTTP_200_OK)
        response["Authorization"] = f"Bearer {token}"
        return response


class CasesView(MockView):
    def post(self, request):
        return self.handle(request, self._create)

    def _create(self, request):
        data = (request.data or {}).get("data") or {}
        case_id = str(data.get("id") or uuid.uuid4())
        name, arg = self.scenario.name, self.scenario.arg
        if name == "unprocessable":
            return _error(422, "invalid", detail=arg or "name_first")
        if name == "timeout_before_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
            return _error(503, "unavailable")
        if not store.create_case(case_id, data):
            return _error(409, "conflict", detail="id")
        if name == "lost_after_commit":
            time.sleep(int(arg or STALL_MS) / 1000)
        if name == "ok_201":
            return Response({"data": {"id": case_id}}, status=status.HTTP_201_CREATED)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CaseDetailView(MockView):
    def get(self, request, case_id):
        return self.handle(request, self._get, case_id)

    def patch(self, request, case_id):
        return self.handle(request, self._patch, case_id)

    def _get(self, request, case_id):
        case = store.get_case(str(case_id))
        if case is None:
            return _error(404, "not_found")
        return Response({"data": {"id": case["id"], "case_id_display": case["case_id_display"], **case["data"]}})

    def _patch(self, request, case_id):
        if self.scenario.name == "unprocessable":
            return _error(422, "invalid", detail=self.scenario.arg or "data")
        if self.scenario.name == "timeout_before_commit":
            time.sleep(int(self.scenario.arg or STALL_MS) / 1000)
            return _error(503, "unavailable")
        case = store.update_case(str(case_id), (request.data or {}).get("data") or {})
        if case is None:
            return _error(404, "not_found")
        if self.scenario.name == "lost_after_commit":
            time.sleep(int(self.scenario.arg or STALL_MS) / 1000)
        return Response({"data": {"id": case["id"], **case["data"]}})


class CaseReferralsView(MockView):
    def get(self, request, case_id):
        return self.handle(request, self._list, case_id)

    def post(self, request, case_id):
        return self.handle(request, self._refer, case_id)

    def _list(self, request, case_id):
        case = store.get_case(str(case_id))
        if case is None:
            return _error(404, "not_found")
        return Response({"data": case["referrals"]})

    def _refer(self, request, case_id):
        data = (request.data or {}).get("data") or {}
        if self.scenario.name == "referral_refused" or not data.get("transitioned_to"):
            return _error(422, "invalid", detail="transitioned_to")
        referral = store.add_referral(str(case_id), {"id": str(uuid.uuid4()), **data})
        if referral is None:
            return _error(404, "not_found")
        return Response({"data": referral}, status=status.HTTP_200_OK)


def _page(request, rows):
    """Primero-style pagination: `per` and `page` query parameters plus metadata."""
    per = int(request.query_params.get("per") or 20)
    page = int(request.query_params.get("page") or 1)
    chunk = rows[(page - 1) * per : page * per]
    return Response({"data": chunk, "metadata": {"total": len(rows), "per": per, "page": page}})


class FormsView(MockView):
    def get(self, request):
        return self.handle(request, self._forms)

    def _forms(self, request):
        # Primero returns every form unless `per` is given (the circuit probe asks for one).
        if request.query_params.get("per"):
            return _page(request, config_data.FORMS)
        return Response({"data": config_data.FORMS})


class LookupsView(MockView):
    def get(self, request):
        changed = self.scenario.name == "lookup_label_changed"
        return self.handle(request, lambda r: _page(r, config_data.lookups(label_changed=changed)))


class LocationsView(MockView):
    def get(self, request):
        return self.handle(request, lambda r: _page(r, config_data.LOCATIONS))


class ReferToView(MockView):
    def get(self, request):
        return self.handle(request, lambda r: Response({"data": config_data.RECIPIENTS}))
