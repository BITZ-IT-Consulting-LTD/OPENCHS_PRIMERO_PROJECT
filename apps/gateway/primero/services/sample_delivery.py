"""In-process sample transports. Neither transport can open a socket."""

import json
import secrets
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests
from django.test import RequestFactory
from django.urls import resolve

from primero.connectors.auth import BasicAuth, Credentials
from primero.connectors.primero.client import PrimeroClient
from primero.connectors.primero.client.http import HttpConfig, PrimeroHttp
from primero.connectors.primero.connector import PrimeroConnector
from primero.connectors.rest import RestConfig, RestConnector
from primero.enums import OperationType, Step

MOCK_PRIMERO_PREFIX = "/mock-primero/api/v2"


def _response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True
    return response


class LocalPrimeroTransport(requests.Session):
    def request(self, method, url, *, json=None, params=None, headers=None, **kwargs):
        parts = urlsplit(url)
        prefix = MOCK_PRIMERO_PREFIX + "/"
        if parts.hostname != "localhost" or not parts.path.startswith(prefix):
            raise requests.RequestException("preview_route_refused")
        full_path = parts.path
        request = RequestFactory().generic(
            method,
            full_path,
            data=b"" if json is None else encode_json(json),
            content_type="application/json",
            headers={**(headers or {}), "X-Mock-Scenario": "ok_204"},
            query_params=params,
        )
        match = resolve("/" + full_path[len(prefix) :], urlconf="primero.mock_primero.urls")
        response = match.func(request, **match.kwargs).render()
        return _response(response.status_code, response.content)


def encode_json(body):
    return json.dumps(body, ensure_ascii=False, allow_nan=False).encode()


class LocalRestTransport(requests.Session):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.records = {}

    def request(self, method, url, *, data=None, **kwargs):
        if method != self.config.create_method or not url.startswith(self.config.base_url.rstrip("/") + "/"):
            raise requests.RequestException("preview_route_refused")
        body = json.loads(data)
        remote = body[self.config.id_field]
        expected = self.config.base_url.rstrip("/") + self.config.create_path.replace("{remote_id}", remote)
        if url != expected:
            raise requests.RequestException("preview_route_refused")
        if remote in self.records:
            return _response(409, b"")
        self.records[remote] = body
        status = self.config.success_codes[0]
        return _response(status, b"")


@dataclass
class LocalReferral:
    primero_case_uuid: uuid.UUID
    referral_ref: str
    primero_case_display_id: str = ""

    def save(self, **kwargs):
        pass


class LocalState:
    def __init__(self, mapping, remote, referral_ref, step):
        self.mapping = mapping
        self.operation = SimpleNamespace(
            type=OperationType.CREATE_REFERRAL, id=uuid.uuid4(), step=step, referral=LocalReferral(remote, referral_ref)
        )

    def advance(self, step, linkage=None):
        self.operation.step = step

    def check_consent(self):
        # The command already applied the same intake policy before constructing this state.
        pass

    def call(self, fn, *, send=False):
        return fn()


def deliver_sample(kind, route_key, config, mapping, remote, ref, payload):
    if kind == "rest":
        # Reuse the approved wire shape without reading credentials for the real service.
        local = RestConfig(
            base_url=config.base_url,
            create_path=config.create_path,
            create_method=config.create_method,
            id_field=config.id_field,
            response_id_path=config.response_id_path,
            success_codes=config.success_codes,
            idempotency_header=config.idempotency_header,
        )
        connector = RestConnector(local, route_key, session=LocalRestTransport(local))
    else:
        http = PrimeroHttp(HttpConfig(f"http://localhost{MOCK_PRIMERO_PREFIX}"), session=LocalPrimeroTransport())
        auth = BasicAuth(Credentials("sample-preview", secrets.token_urlsafe(24)))
        connector = PrimeroConnector(PrimeroClient(http, auth), route_key=route_key)
    steps = connector.steps(OperationType.CREATE_REFERRAL)
    state = LocalState(mapping, remote, ref, steps[0])
    for step in steps:
        if state.operation.step != step:
            raise RuntimeError("mock_step_out_of_order")
        connector.run_step(step, payload, state)
    return state.operation.step == Step.DONE
