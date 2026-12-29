"""Alert notifications and the alert evaluator (System Design Document, sections 8.11 and 14.4)."""

import hashlib
import hmac
import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
from django.utils import timezone

from primero import notify
from primero.alerts import raise_alert, resolve_alert
from primero.models import (
    Alert,
    CallbackOutbox,
    ClientCredential,
    GatewayState,
    JobRun,
    Operation,
    Outage,
    WorkerHeartbeat,
)
from primero.services.submission import submit_create_referral
from primero.worker import alert_eval, circuit
from primero.worker.loop import Worker

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)

SECRET = "synthetic-webhook-secret"


@pytest.fixture
def cfg(settings):
    def apply(**values):
        settings.PRIMERO = {**settings.PRIMERO, **values}

    return apply


@pytest.fixture
def email_on(cfg):
    cfg(ALERT_EMAILS=["ops@example.org"], ALERT_ENVIRONMENT="test-env", ALERT_ADMIN_URL="https://gateway.example.org")


class Receiver:
    def __init__(self):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append((dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def receiver():
    rec = Receiver()
    yield rec
    rec.server.shutdown()
    rec.server.server_close()


def submit(key="alert-key-0001"):
    create_client_key()
    submit_create_referral(ClientCredential.objects.get(), key, referral_body())
    return Operation.objects.get(idempotency_key=key)


def open_keys():
    return set(Alert.objects.filter(resolved_at__isnull=True).values_list("dedup_key", flat=True))


def age(op, **fields):
    Operation.objects.filter(pk=op.pk).update(**fields)


# -- notifications -----------------------------------------------------------------


def test_nothing_is_sent_when_unconfigured(mailoutbox):
    raise_alert("circuit_open", "k1")
    assert mailoutbox == []
    assert Alert.objects.get().last_notified_at is None


def test_email_on_open_has_alert_fields(email_on, mailoutbox):
    raise_alert("operation_failed", "failed:abc")
    assert len(mailoutbox) == 1
    mail = mailoutbox[0]
    assert mail.to == ["ops@example.org"]
    assert "[test-env]" in mail.subject and "operation_failed" in mail.subject
    for text in ("operation_failed", "failed:abc", "Occurrences: 1", "Opened:", "test-env"):
        assert text in mail.body
    assert "https://gateway.example.org/admin/primero/alert/" in mail.body
    assert Alert.objects.get().last_notified_at is not None


def test_dedup_and_renotify_timing(email_on, mailoutbox):
    raise_alert("operation_failed", "failed:abc")
    raise_alert("operation_failed", "failed:abc")  # same key: one row, counted, not re-sent
    alert = Alert.objects.get()
    assert alert.occurrences == 2 and len(mailoutbox) == 1

    now = timezone.now()
    assert not notify.notify_if_due(alert, now + timedelta(minutes=59))
    assert notify.notify_if_due(alert, now + timedelta(minutes=61))
    assert len(mailoutbox) == 2
    assert "Occurrences: 2" in mailoutbox[1].body

    resolve_alert("failed:abc")
    assert not notify.notify_if_due(Alert.objects.get(), now + timedelta(hours=5))
    assert len(mailoutbox) == 3  # no more reminders; the third message announces the resolution
    assert "Resolved: operation_failed" in mailoutbox[2].subject


def test_circuit_open_waits_for_the_configured_age(email_on, mailoutbox):
    raise_alert("circuit_open", "circuit_open")
    assert mailoutbox == []
    alert = Alert.objects.get()
    assert not notify.notify_if_due(alert, alert.opened_at + timedelta(minutes=14))
    assert notify.notify_if_due(alert, alert.opened_at + timedelta(minutes=16))
    assert len(mailoutbox) == 1


def test_webhook_is_signed(cfg, receiver):
    cfg(ALERT_WEBHOOK_URL=receiver.url, ALERT_WEBHOOK_SECRET=SECRET, ALERT_ENVIRONMENT="test-env")
    raise_alert("queue_stalled", "queue_stalled")
    ((headers, body),) = receiver.requests
    data = json.loads(body)
    assert data["kind"] == "queue_stalled" and data["dedup_key"] == "queue_stalled"
    assert data["environment"] == "test-env" and data["occurrences"] == 1 and data["opened_at"]
    signature = headers[notify.SIGNATURE_HEADER]
    parts = dict(p.split("=", 1) for p in signature.split(","))
    expected = hmac.new(SECRET.encode(), parts["t"].encode() + b"." + body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(parts["v1"], expected)
    assert abs(int(parts["t"]) - timezone.now().timestamp()) < 60
    assert notify.sign("other-secret", int(parts["t"]), body) != signature


def test_webhook_uses_short_timeout_and_tls_verification(cfg, monkeypatch):
    cfg(ALERT_WEBHOOK_URL="https://hooks.example.org/x", ALERT_WEBHOOK_SECRET=SECRET)
    seen = {}

    def fake_post(url, **kwargs):
        seen.update(kwargs)
        return type("R", (), {"raise_for_status": lambda self: None})()

    monkeypatch.setattr(requests, "post", fake_post)
    raise_alert("queue_stalled", "queue_stalled")
    assert seen["verify"] is True and seen["timeout"] <= 10


def test_failing_channels_do_not_raise_and_retry_later(cfg, email_on, receiver, monkeypatch, caplog, mailoutbox):
    cfg(ALERT_WEBHOOK_URL="https://hooks.example.org/secret-path", ALERT_WEBHOOK_SECRET=SECRET)

    def boom(*args, **kwargs):
        raise requests.ConnectionError("https://hooks.example.org/secret-path refused")

    with monkeypatch.context() as m:
        m.setattr(requests, "post", boom)
        m.setattr(notify, "send_mail", boom)
        raise_alert("operation_failed", "failed:abc")  # must not raise
    assert Alert.objects.get().last_notified_at is None
    assert "ConnectionError" in caplog.text
    assert "secret-path" not in caplog.text and SECRET not in caplog.text

    cfg(ALERT_WEBHOOK_URL=receiver.url)
    assert notify.notify_if_due(Alert.objects.get())  # the next evaluation delivers it
    assert len(mailoutbox) == 1 and len(receiver.requests) == 1


def test_one_channel_failing_still_counts_as_sent(cfg, email_on, monkeypatch, mailoutbox):
    cfg(ALERT_WEBHOOK_URL="https://hooks.example.org/x")

    def refuse(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(requests, "post", refuse)
    raise_alert("operation_failed", "failed:abc")
    assert len(mailoutbox) == 1 and Alert.objects.get().last_notified_at is not None


def test_no_case_content_in_messages(email_on, receiver, cfg, mailoutbox):
    cfg(ALERT_WEBHOOK_URL=receiver.url, ALERT_WEBHOOK_SECRET=SECRET)
    op = submit()
    age(op, status="needs_action", needs_action_detail="Test Child Example")
    raise_alert("needs_action", f"needs_action:{op.id}")
    text = mailoutbox[0].subject + mailoutbox[0].body + receiver.requests[0][1].decode()
    for content in ("Test Child Example", "Synthetic narrative", "0000000000", "900001", "R-000123"):
        assert content not in text


# -- evaluator ---------------------------------------------------------------------


def test_unresolved_stuck_opens_and_resolves():
    op = submit()
    age(op, status="unresolved", updated_at=timezone.now() - timedelta(minutes=31))
    alert_eval.evaluate()
    assert "unresolved_stuck" in open_keys()
    age(op, status="delivered")
    alert_eval.evaluate()
    assert "unresolved_stuck" not in open_keys()


def test_recently_unresolved_is_not_stuck():
    op = submit()
    age(op, status="unresolved", updated_at=timezone.now() - timedelta(minutes=5))
    alert_eval.evaluate()
    assert open_keys() == set()


def test_needs_action_backlog():
    op = submit()
    age(op, status="needs_action", updated_at=timezone.now() - timedelta(hours=5))
    alert_eval.evaluate()
    assert "needs_action_backlog" in open_keys()
    age(op, status="cancelled")
    alert_eval.evaluate()
    assert "needs_action_backlog" not in open_keys()


def test_queue_stalled_only_while_circuit_closed():
    op = submit()
    age(op, next_attempt_at=timezone.now() - timedelta(minutes=11))
    alert_eval.evaluate()
    assert "queue_stalled" in open_keys()
    GatewayState.objects.update_or_create(key=circuit.KEY, defaults={"value": {"state": "open"}})
    alert_eval.evaluate()
    assert "queue_stalled" not in open_keys()
    GatewayState.objects.filter(key=circuit.KEY).update(value={"state": "closed"})
    alert_eval.evaluate()
    assert "queue_stalled" in open_keys()
    age(op, status="delivered")
    alert_eval.evaluate()
    assert "queue_stalled" not in open_keys()


def test_worker_down_and_cleared():
    now = timezone.now()
    WorkerHeartbeat.objects.create(
        worker_id="w-old", hostname="h", started_at=now, last_seen_at=now - timedelta(minutes=3)
    )
    alert_eval.evaluate()
    assert "worker_down:w-old" in open_keys()
    WorkerHeartbeat.objects.filter(worker_id="w-old").update(last_seen_at=timezone.now())
    alert_eval.evaluate()
    assert "worker_down:w-old" not in open_keys()


def test_circuit_escalation_and_auth_failure():
    GatewayState.objects.update_or_create(key=circuit.KEY, defaults={"value": {"state": "open", "reason": "auth"}})
    outage = Outage.objects.create()
    Outage.objects.filter(pk=outage.pk).update(opened_at=timezone.now() - timedelta(hours=5))
    alert_eval.evaluate()
    assert {"auth_failure", "circuit_open:4h"} <= open_keys()
    assert "circuit_open:24h" not in open_keys()
    GatewayState.objects.filter(key=circuit.KEY).update(value={"state": "closed"})
    Outage.objects.update(closed_at=timezone.now())
    alert_eval.evaluate()
    assert open_keys() == set()


def test_undelivered_aging_thresholds():
    op = submit()
    age(op, created_at=timezone.now() - timedelta(days=3, hours=1), status="retry_wait")
    alert_eval.evaluate()
    assert {"undelivered_aging:1d", "undelivered_aging:3d"} <= open_keys()
    assert "undelivered_aging:7d" not in open_keys()
    age(op, status="delivered")
    alert_eval.evaluate()
    assert not any(k.startswith("undelivered_aging") for k in open_keys())


def test_callback_backlog():
    op = submit()
    row = CallbackOutbox.objects.create(operation=op, body={"status": "queued"})
    CallbackOutbox.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(minutes=61))
    alert_eval.evaluate()
    assert "callback_backlog" in open_keys()
    CallbackOutbox.objects.update(status="delivered")
    alert_eval.evaluate()
    assert "callback_backlog" not in open_keys()


def test_per_operation_alerts_resolve_when_operation_moves_on():
    op = submit()
    age(op, status="failed")
    raise_alert("operation_failed", f"failed:{op.id}")
    alert_eval.evaluate()
    assert f"failed:{op.id}" in open_keys()
    age(op, status="cancelled")
    alert_eval.evaluate()
    assert f"failed:{op.id}" not in open_keys()


def test_evaluation_renotifies_open_alerts(email_on, mailoutbox):
    raise_alert("config_drift", "config_drift")
    assert len(mailoutbox) == 1
    alert_eval.evaluate(timezone.now() + timedelta(minutes=30))
    assert len(mailoutbox) == 1
    alert_eval.evaluate(timezone.now() + timedelta(minutes=61))
    assert len(mailoutbox) == 2


def test_run_if_due_is_single_runner_and_gated(cfg):
    assert alert_eval.run_if_due() is None  # test settings: disabled
    cfg(ALERT_EVAL_SECONDS=60)
    assert alert_eval.run_if_due() == {"opened": 0, "resolved": 0, "notified": 0}
    assert alert_eval.run_if_due() is None
    assert JobRun.objects.get(job_name=alert_eval.JOB_NAME).last_finished_at is not None


def test_worker_tick_runs_the_evaluator(cfg, make_client):
    cfg(ALERT_EVAL_SECONDS=60)
    Worker(poll_seconds=0.1, client=make_client(read_timeout=1)).tick()
    assert JobRun.objects.filter(job_name=alert_eval.JOB_NAME).exists()


def test_evaluator_failure_does_not_stop_the_worker(cfg, monkeypatch):
    cfg(ALERT_EVAL_SECONDS=60)

    def broken(now=None):
        raise ZeroDivisionError

    monkeypatch.setattr(alert_eval, "evaluate", broken)
    assert alert_eval.run_if_due() is None
    assert "ZeroDivisionError" in JobRun.objects.get(job_name=alert_eval.JOB_NAME).last_result
