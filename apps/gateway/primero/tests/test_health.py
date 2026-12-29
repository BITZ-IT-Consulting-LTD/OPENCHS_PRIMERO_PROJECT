import pytest
from django.core.management import call_command

from primero.models import WorkerHeartbeat
from primero.worker.loop import Worker

from .factories import create_client_key

pytestmark = pytest.mark.django_db

HEALTH = "/api/primero/v1/health"


def test_not_ready_without_a_fresh_worker_heartbeat(client):
    response = client.get(HEALTH)
    checks = response.json()["checks"]
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert (checks["database"], checks["worker"], checks["circuit"]) == ("ok", "stale", "closed")


def test_live_probe_checks_the_database_only(client):
    assert client.get(HEALTH + "?probe=live").status_code == 200


def test_worker_heartbeat_marks_worker_ok(client):
    worker = Worker(poll_seconds=0.01)
    worker.tick()
    assert WorkerHeartbeat.objects.filter(worker_id=worker.worker_id).exists()
    response = client.get(HEALTH)
    assert response.status_code == 200
    assert response.json()["checks"]["worker"] == "ok"


def test_unauthenticated_outside_the_internal_network_gets_only_status(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "HEALTH_DETAIL_NETWORKS": []}
    Worker(poll_seconds=0.01).tick()
    assert client.get(HEALTH).json() == {"status": "ok"}
    assert client.get(HEALTH, HTTP_AUTHORIZATION="Bearer ochs_nope_nope").json() == {"status": "ok"}


def test_authenticated_client_gets_detail_from_outside(client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "HEALTH_DETAIL_NETWORKS": []}
    key = create_client_key()
    body = client.get(HEALTH, HTTP_AUTHORIZATION=f"Bearer {key}").json()
    assert "checks" in body and "secrets" in body["checks"]


@pytest.mark.django_db(transaction=True)
def test_worker_once_cleans_up_heartbeat():
    call_command("primero_worker", "--once")
    assert not WorkerHeartbeat.objects.exists()
