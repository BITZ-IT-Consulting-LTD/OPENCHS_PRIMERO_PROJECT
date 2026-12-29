"""Delivery of opened and resolved alerts, and the gateway-down watchdog (System Design Document, section 14.4)."""

import json
import logging
from pathlib import Path
from unittest import mock

import pytest
import requests
from django.core.management import CommandError, call_command

from primero import notify
from primero.alerts import raise_alert, resolve_alert
from primero.management.commands import primero_watchdog
from primero.models import Alert

pytestmark = pytest.mark.django_db(transaction=True)

CASE_MARKERS = ("Test Child Example", "Synthetic narrative", "900001", "contact_fullname")
HEALTH_URL = "https://gateway.example.org/api/primero/v1/health"


@pytest.fixture
def channels(settings):
    settings.PRIMERO = {
        **settings.PRIMERO,
        "ALERT_EMAILS": ["ops@example.org", "lead@example.org"],
        "ALERT_WEBHOOK_URL": "https://hooks.example.org/alerts",
        "ALERT_WEBHOOK_SECRET": "synthetic-secret",
        "ALERT_ENVIRONMENT": "test-env",
        "ALERT_ADMIN_URL": "https://gateway.example.org",
        "WATCHDOG_HEALTH_URL": HEALTH_URL,
    }
    with mock.patch.object(notify.requests, "post") as post:
        post.return_value.raise_for_status.return_value = None
        yield post


def posted(post) -> list[dict]:
    return [json.loads(call.kwargs["data"]) for call in post.call_args_list]


def test_opened_alert_goes_to_every_email_recipient_and_the_webhook(channels, mailoutbox):
    raise_alert("operation_failed", "failed:abc")
    assert [m.to for m in mailoutbox] == [["ops@example.org", "lead@example.org"]]
    assert "operation_failed" in mailoutbox[0].subject
    body = posted(channels)[0]
    assert body["event"] == "opened" and body["kind"] == "operation_failed" and body["dedup_key"] == "failed:abc"
    assert body["resolved_at"] is None and body["opened_at"]
    assert channels.call_args.kwargs["allow_redirects"] is False
    assert "X-Gateway-Signature" in channels.call_args.kwargs["headers"]


def test_resolved_alert_is_announced_once(channels, mailoutbox):
    raise_alert("operation_failed", "failed:abc")
    resolve_alert("failed:abc")
    resolve_alert("failed:abc")  # already resolved: nothing more
    assert len(mailoutbox) == 2
    assert mailoutbox[1].subject == "[test-env] Resolved: operation_failed"
    assert "Resolved:" in mailoutbox[1].body
    events = [m["event"] for m in posted(channels)]
    assert events == ["opened", "resolved"]
    assert posted(channels)[1]["resolved_at"]


def test_resolution_is_silent_when_the_alert_was_never_sent(channels, mailoutbox):
    raise_alert("circuit_open", "circuit_open")  # held back until it has been open a while
    resolve_alert("circuit_open")
    assert mailoutbox == [] and not channels.called


def test_resolved_messages_can_be_switched_off(channels, mailoutbox, settings):
    settings.PRIMERO = {**settings.PRIMERO, "ALERT_NOTIFY_RESOLVED": False}
    raise_alert("operation_failed", "failed:abc")
    resolve_alert("failed:abc")
    assert len(mailoutbox) == 1
    assert Alert.objects.get().resolved_at is not None


def test_messages_hold_no_case_data(channels, mailoutbox):
    raise_alert("needs_action", "needs_action:00000000-0000-4000-8000-000000000001")
    resolve_alert("needs_action:00000000-0000-4000-8000-000000000001")
    text = " ".join(m.subject + m.body for m in mailoutbox) + json.dumps(posted(channels))
    assert not any(marker in text for marker in CASE_MARKERS)
    assert set(posted(channels)[0]) == {
        "event",
        "kind",
        "dedup_key",
        "occurrences",
        "opened_at",
        "resolved_at",
        "environment",
        "admin_url",
    }


def test_delivery_failures_are_swallowed_and_logged_without_secrets(channels, mailoutbox, settings, caplog):
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    settings.EMAIL_HOST = "smtp.invalid"
    channels.side_effect = requests.ConnectionError("https://hooks.example.org/alerts?token=hunter2")
    with (
        mock.patch("primero.notify.send_mail", side_effect=OSError("smtp password hunter2")),
        caplog.at_level(logging.WARNING, logger="primero.notify"),
    ):
        raise_alert("operation_failed", "failed:abc")  # must not raise
        resolve_alert("failed:abc")
    assert Alert.objects.get().resolved_at is not None
    log = caplog.text
    assert "OSError" in log and "ConnectionError" in log
    assert "hunter2" not in log and "hooks.example.org" not in log


def test_failure_in_the_resolution_path_never_breaks_the_caller(channels, caplog):
    raise_alert("operation_failed", "failed:abc")
    with mock.patch("primero.notify.send_alert", side_effect=RuntimeError("boom")):
        resolve_alert("failed:abc")
    assert Alert.objects.get().resolved_at is not None


# -- watchdog -------------------------------------------------------------------------


@pytest.fixture
def state_file(tmp_path):
    return str(tmp_path / "watchdog.json")


def health(status=200, body=None):
    response = mock.Mock(status_code=status)
    response.json.return_value = body if body is not None else {"status": "ok"}
    return response


def run(state_file, *extra):
    call_command("primero_watchdog", "--state-file", state_file, *extra)


def test_watchdog_is_quiet_when_healthy(channels, mailoutbox, state_file):
    with mock.patch.object(primero_watchdog.requests, "get", return_value=health()):
        run(state_file)
    assert mailoutbox == [] and not channels.called


def test_watchdog_alerts_after_consecutive_failures_and_then_resolves(channels, mailoutbox, state_file):
    down = requests.ConnectionError("connection refused for https://gateway.example.org")
    with mock.patch.object(primero_watchdog.requests, "get", side_effect=down):
        with pytest.raises(CommandError, match="gateway down"):
            run(state_file)
        assert mailoutbox == []  # one blip is not an outage
        with pytest.raises(CommandError):
            run(state_file)
        assert len(mailoutbox) == 1  # second failure in a row
        with pytest.raises(CommandError):
            run(state_file)
        assert len(mailoutbox) == 1  # not repeated before the re-notify interval
    assert "gateway_down" in mailoutbox[0].subject
    assert "unreachable_ConnectionError" in mailoutbox[0].body
    assert "gateway.example.org/api" not in mailoutbox[0].body
    opened = posted(channels)[0]
    assert opened["kind"] == "gateway_down" and opened["event"] == "opened"

    with mock.patch.object(primero_watchdog.requests, "get", return_value=health()):
        run(state_file)
    assert len(mailoutbox) == 2 and "Resolved" in mailoutbox[1].subject
    assert [m["event"] for m in posted(channels)] == ["opened", "resolved"]
    with mock.patch.object(primero_watchdog.requests, "get", return_value=health()):
        run(state_file)
    assert len(mailoutbox) == 2  # quiet again


def test_watchdog_alerts_on_a_stale_worker_heartbeat(channels, mailoutbox, state_file):
    stale = health(503, {"status": "not_ready", "checks": {"database": "ok", "worker": "stale"}})
    with (
        mock.patch.object(primero_watchdog.requests, "get", return_value=stale),
        pytest.raises(CommandError, match="worker_stale"),
    ):
        run(state_file, "--failures", "1")
    assert "worker_stale" in mailoutbox[0].body


def test_watchdog_reports_unavailable_database_and_http_errors(channels, mailoutbox, state_file):
    reasons = {
        "database_unavailable": health(503, {"status": "not_ready", "checks": {"database": "unavailable"}}),
        "http_502": health(502, {}),
        "not_ready": health(200, {"status": "not_ready"}),
    }
    for reason, response in reasons.items():
        with mock.patch.object(primero_watchdog.requests, "get", return_value=response):
            assert primero_watchdog.check_health(HEALTH_URL, 1) == reason


def test_watchdog_timeout_and_key(channels, state_file, monkeypatch):
    with mock.patch.object(primero_watchdog.requests, "get", side_effect=requests.Timeout()):
        assert primero_watchdog.check_health(HEALTH_URL, 1) == "timeout"
    with mock.patch.object(primero_watchdog.requests, "get", return_value=health()) as get:
        primero_watchdog.check_health(HEALTH_URL, 1, "synthetic-key")
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer synthetic-key"
    assert get.call_args.kwargs["allow_redirects"] is False


def test_watchdog_needs_a_url(settings, state_file):
    settings.PRIMERO = {**settings.PRIMERO, "WATCHDOG_HEALTH_URL": ""}
    with pytest.raises(CommandError, match="PRIMERO_WATCHDOG_HEALTH_URL"):
        run(state_file)


def test_watchdog_repeats_after_the_renotify_interval(channels, mailoutbox, state_file, settings):
    settings.PRIMERO = {**settings.PRIMERO, "ALERT_RENOTIFY_MINUTES": 0}
    with mock.patch.object(primero_watchdog.requests, "get", return_value=health(503, {})):
        for _ in range(3):
            with pytest.raises(CommandError):
                run(state_file, "--failures", "1")
    assert len(mailoutbox) == 3


def test_watchdog_without_recipients_still_fails_the_run(settings, mailoutbox, state_file):
    settings.PRIMERO = {**settings.PRIMERO, "WATCHDOG_HEALTH_URL": HEALTH_URL, "ALERT_EMAILS": []}
    with (
        mock.patch.object(primero_watchdog.requests, "get", return_value=health(503, {})),
        pytest.raises(CommandError),
    ):
        run(state_file, "--failures", "1")
    assert mailoutbox == []


def test_watchdog_delivery_failure_does_not_lose_the_alert(channels, mailoutbox, state_file):
    channels.side_effect = requests.ConnectionError("x")
    with (
        mock.patch("primero.notify.send_mail", side_effect=OSError("smtp down")),
        mock.patch.object(primero_watchdog.requests, "get", return_value=health(503, {})),
        pytest.raises(CommandError),
    ):
        run(state_file, "--failures", "1")
    assert "notified_at" not in json.loads(Path(state_file).read_text())  # retried on the next run
