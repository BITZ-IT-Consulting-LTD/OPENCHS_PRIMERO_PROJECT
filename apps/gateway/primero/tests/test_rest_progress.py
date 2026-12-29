"""REST progress uses approved status codes and the status feed without leaking partner values."""

import json
from datetime import timedelta

import pytest
import requests
from django.urls import reverse
from django.utils import timezone

from primero.connectors import connector_for
from primero.destinations import destination_key
from primero.enums import OperationStatus
from primero.management.commands.primero_scheduler import run_due_jobs
from primero.mapping import activation
from primero.models import Alert, AuditEvent, CallbackOutbox, Operation, StatusEvent
from primero.services.progress import poll_rest_progress

from .test_rest_connector import MockRest, policy, proposal  # noqa: F401
from .test_source_routing import BASE, add_route, add_source, mapping_file, submit

pytestmark = pytest.mark.usefixtures("policy")


class StatusMock(MockRest):
    value = "raw partner-only status"
    reads = 0

    def request(self, method, url, **kwargs):
        if method == "GET" and url.endswith("/status"):
            self.reads += 1
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps({"item": {"status": [self.value]}}).encode()
            response._content_consumed = True
            return response
        return super().request(method, url, **kwargs)


@pytest.mark.django_db(transaction=True)
def test_worker_and_scheduler_rest_readback(settings, admin_client, tmp_path, monkeypatch, caplog):
    from primero.models import ConfigChange, Destination
    from primero.worker.loop import Worker

    settings.PRIMERO = {
        **settings.PRIMERO,
        "PROGRESS_ENABLED": False,
        "PROGRESS_MINUTES": 1,
        "PROGRESS_STOP_DAYS": 2,
        "PROGRESS_BATCH": 1,
    }
    data = proposal(settings)
    data["connection"].update(
        status_path="/records/{remote_id}/status",
        status_json_path="item.status.0",
        status_map={"routed": "accepted", "closed": "completed"},
    )
    response = admin_client.post(
        reverse("admin:primero_configchange_add"),
        {
            "kind": "destination",
            "proposed": json.dumps(data),
            "_save": "Save",
        },
    )
    assert response.status_code == 302
    change = ConfigChange.objects.get(kind="destination")
    response = admin_client.post(
        reverse("admin:primero_configchange_changelist"),
        {
            "action": "approve_proposals",
            "_selected_action": change.pk,
            "index": 0,
        },
    )
    assert response.status_code == 302
    destination = Destination.objects.get(pk=data["code"])
    source, api = add_source("status-source")
    source.callback_enabled = True
    source.callback_url = "https://never-called.test"
    source.save(update_fields=["callback_enabled", "callback_url"])
    route = add_route(source, "status", destination)
    activation.activate(mapping_file(settings, tmp_path, "status-mock"), by="synthetic", route_id=route.pk)
    transport = StatusMock()
    transport.timeout_once = False

    def mock(kind="primero", **options):
        return connector_for(kind, **({"session": transport} if kind == "rest" else {}), **options)

    monkeypatch.setattr("primero.worker.loop.connector_for", mock)
    monkeypatch.setattr("primero.services.progress.connector_for", mock)
    assert submit(api, route.code).status_code == 202
    assert Worker().tick() == 1
    op = Operation.objects.get()
    assert op.status == OperationStatus.DELIVERED

    assert run_due_jobs()["progress_poll@rest-test"].startswith("checked 1, changed 1")
    alert = Alert.objects.get(kind="rest_progress_unmapped")
    # One alert per destination: a repeat poll that still reads an unmapped value adds an occurrence only.
    assert alert.dedup_key == destination_key("rest_progress_unmapped", destination.pk)
    assert poll_rest_progress(destination).checked == 1
    assert Alert.objects.filter(kind="rest_progress_unmapped").count() == 1
    alert.refresh_from_db()
    assert alert.occurrences == 2 and alert.resolved_at is None
    details = api.get(f"{BASE}/operations/{op.pk}").json()
    assert details["business_status"] == details["progress"]["business_status"] == "unmapped"
    assert StatusEvent.objects.filter(operation=op, kind="progress", destination=destination).count() == 1
    assert CallbackOutbox.objects.filter(operation=op, event__kind="progress").count() == 1
    assert transport.value not in str(details) + caplog.text + str(
        list(AuditEvent.objects.values_list("data", flat=True))
    )

    transport.value = "routed"
    assert poll_rest_progress(destination).changed == 1
    alert.refresh_from_db()
    assert alert.resolved_at
    assert api.get(f"{BASE}/operations/{op.pk}").json()["business_status"] == "accepted"
    Operation.objects.filter(pk=op.pk).update(completed_at=timezone.now() - timedelta(days=3))
    assert poll_rest_progress(destination).checked == 0
    Operation.objects.filter(pk=op.pk).update(completed_at=timezone.now())
    transport.value = "closed"
    assert poll_rest_progress(destination).changed == 1
    assert poll_rest_progress(destination).checked == 0
    assert transport.reads == 4


@pytest.mark.parametrize(
    "overrides",
    [
        {"status_path": "/records/{remote_id}/status"},
        {"status_path": "/records/status", "status_json_path": "value", "status_map": {"x": "accepted"}},
        {"status_path": "/records/{remote_id}/status", "status_json_path": "value", "status_map": {"x": "unmapped"}},
    ],
)
def test_partial_or_invalid_status_configuration_refused(overrides):
    from primero.connectors.rest import RestConfig

    with pytest.raises(ValueError, match="record status"):
        RestConfig(base_url="https://destination.test", create_path="/records", **overrides).validate()
