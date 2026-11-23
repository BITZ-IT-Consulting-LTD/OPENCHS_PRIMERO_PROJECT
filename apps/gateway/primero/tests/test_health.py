import pytest
from django.core.management import call_command

from primero.models import WorkerHeartbeat
from primero.worker.loop import Worker

pytestmark = pytest.mark.django_db

HEALTH = "/api/primero/v1/health"


def test_health_ok_without_worker(client):
    response = client.get(HEALTH)
    checks = response.json()["checks"]
    assert response.status_code == 200
    assert (checks["database"], checks["worker"], checks["circuit"]) == ("ok", "stale", "closed")


def test_worker_heartbeat_marks_worker_ok(client):
    worker = Worker(poll_seconds=0.01)
    worker.tick()
    assert WorkerHeartbeat.objects.filter(worker_id=worker.worker_id).exists()
    assert client.get(HEALTH).json()["checks"]["worker"] == "ok"


@pytest.mark.django_db(transaction=True)
def test_worker_once_cleans_up_heartbeat():
    call_command("primero_worker", "--once")
    assert not WorkerHeartbeat.objects.exists()
