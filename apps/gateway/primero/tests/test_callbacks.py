"""The optional signed status callback (System Design Document, section 6.4).

A real HTTP receiver runs on 127.0.0.1 in a thread; the policy allow-list is opened for loopback
only in the tests that need it, so the SSRF refusals are exercised against the default policy.
"""

import base64
import hashlib
import hmac
import io
import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from primero.callbacks import sender, transport
from primero.callbacks.client_secrets import load_secret
from primero.callbacks.signing import InvalidSignature, headers_for, sign, verify
from primero.models import Alert, CallbackAttempt, CallbackOutbox, ClientCredential, Operation, StatusEvent

from .factories import create_client_key, referral_body
from .feed_helpers import FeedClient

pytestmark = pytest.mark.django_db(transaction=True)

BASE = "/api/primero/v1"
PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 443))]


# -- signature (Standard Webhooks) -----------------------------------------------------------


def test_signature_matches_the_standard_webhooks_test_vector():
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    signature = sign(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
    assert signature == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_signature_is_hmac_sha256_over_id_timestamp_body():
    key = b"k" * 32
    secret = "whsec_" + base64.b64encode(key).decode()
    expected = base64.b64encode(hmac.new(key, b"msg_1.100.{}", hashlib.sha256).digest()).decode()
    assert sign(secret, "msg_1", 100, b"{}") == "v1," + expected


def test_verify_accepts_valid_and_rejects_tampering_staleness_and_missing_headers():
    secret = "whsec_" + base64.b64encode(b"s" * 32).decode()
    body = b'{"a":1}'
    headers = headers_for(secret, "msg_1", body, timestamp=1000)
    verify(secret, headers, body, now=1100)
    with pytest.raises(InvalidSignature):
        verify(secret, headers, b'{"a":2}', now=1100)
    with pytest.raises(InvalidSignature):
        verify(secret, headers, body, now=1000 + 301)
    with pytest.raises(InvalidSignature):
        verify(secret, {k: v for k, v in headers.items() if k != "webhook-id"}, body, now=1100)
    other = "whsec_" + base64.b64encode(b"t" * 32).decode()
    with pytest.raises(InvalidSignature):
        verify(other, headers, body, now=1100)
    # Several space-separated signatures (key rotation): any one may match.
    rotated = {**headers, "webhook-signature": "v1,AAAA " + headers["webhook-signature"]}
    verify(secret, rotated, body, now=1100)


# -- SSRF policy -----------------------------------------------------------------------------


@pytest.fixture
def policy():
    return transport.Policy(allow_http=False, allowed_networks=())


@pytest.mark.parametrize(
    "url,code",
    [
        ("http://example.org/hook", "scheme_not_allowed"),
        ("file:///etc/passwd", "scheme_not_allowed"),
        ("ftp://example.org/x", "scheme_not_allowed"),
        ("https://user:pw@example.org/hook", "credentials_in_url"),
        ("https:///hook", "invalid_url"),
        ("https://example.org:notaport/hook", "invalid_url"),
    ],
)
def test_url_shape_is_refused(url, code, policy):
    with pytest.raises(transport.UnsafeTarget) as refused:
        transport.check_url(url, policy)
    assert refused.value.code == code


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.9",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "[::1]",
        "[fe80::1]",
        "[fc00::1]",
        "[::ffff:127.0.0.1]",
        "[::ffff:10.0.0.1]",
        "[64:ff9b::7f00:1]",
        "[2002:7f00:1::]",
    ],
)
def test_private_loopback_and_link_local_addresses_are_refused(host, policy):
    with pytest.raises(transport.UnsafeTarget) as refused:
        transport.validate_url(f"https://{host}/hook", policy)
    assert refused.value.code == "address_not_allowed"


def test_hostname_resolving_to_a_private_address_is_refused(policy):
    with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.7", 443))]):
        with pytest.raises(transport.UnsafeTarget) as refused:
            transport.validate_url("https://callback.example.org/hook", policy)
    assert refused.value.code == "address_not_allowed"


def test_one_private_answer_among_public_ones_refuses_the_host(policy):
    answers = PUBLIC + [(2, 1, 6, "", ("192.168.0.5", 443))]
    with mock.patch("socket.getaddrinfo", return_value=answers):
        with pytest.raises(transport.UnsafeTarget):
            transport.validate_url("https://callback.example.org/hook", policy)


def test_public_host_and_allow_listed_private_network_pass(policy):
    with mock.patch("socket.getaddrinfo", return_value=PUBLIC):
        transport.validate_url("https://callback.example.org/hook", policy)
    allowed = transport.Policy(allowed_networks=(transport.ipaddress.ip_network("10.0.0.0/8"),))
    transport.validate_url("https://10.1.2.3/hook", allowed)
    with pytest.raises(transport.UnsafeTarget):
        transport.validate_url("https://192.168.1.1/hook", allowed)  # only the listed network


def test_unresolvable_host_is_refused(policy):
    with mock.patch("socket.getaddrinfo", side_effect=transport.socket.gaierror):
        with pytest.raises(transport.UnsafeTarget) as refused:
            transport.validate_url("https://nowhere.example.org/hook", policy)
    assert refused.value.code == "resolve_failed"


def send(url, policy, body=b"{}"):
    return transport.post(
        url,
        body,
        {},
        policy=policy,
        connect_timeout=2,
        read_timeout=2,
        max_response_bytes=1024,
        deadline_seconds=5,
    )


def test_dns_rebinding_cannot_reach_a_private_address(policy):
    """The address is checked where the connection is made, so a changed DNS answer is still refused."""
    with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
        result = send("https://callback.example.org/hook", policy)
    assert (result.outcome, result.error_code) == ("refused", "address_not_allowed")


def test_plain_http_is_refused_by_default_policy(policy):
    result = send("http://callback.example.org/hook", policy)
    assert (result.outcome, result.error_code) == ("refused", "scheme_not_allowed")


# -- a real receiver -------------------------------------------------------------------------


class Receiver:
    def __init__(self):
        self.requests, self.statuses, self.extra = [], [], {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append({"headers": dict(self.headers), "body": body, "path": self.path})
                status = outer.statuses.pop(0) if outer.statuses else 200
                self.send_response(status)
                for key, value in outer.extra.items():
                    self.send_header(key, value)
                payload = b"x" * 200_000 if outer.extra.get("X-Big") else b"ok"
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


@pytest.fixture(autouse=True)
def loopback_allowed(settings):
    settings.PRIMERO = {
        **settings.PRIMERO,
        "CALLBACK_ALLOWED_NETWORKS": ["127.0.0.0/8"],
        "CALLBACK_ALLOW_HTTP": True,
        "CALLBACK_MAX_ATTEMPTS": 3,
    }


@pytest.fixture
def api():
    client = FeedClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('openchs-a')}")
    return client


def enable(url, name="openchs-a"):
    out = io.StringIO()
    call_command("primero_callback_config", "enable", name, url, stdout=out)
    return out.getvalue().strip().splitlines()[-1]  # the secret, printed once


def submit(api, ref="R-000123", key="idem-key-0001"):
    body = referral_body(referral={"openchs_referral_id": ref})
    response = api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert response.status_code == 202
    return response.json()["operation_id"]


def make_due():
    from django.db.models.functions import Now

    CallbackOutbox.objects.filter(status="pending").update(next_attempt_at=Now() - timedelta(seconds=1))


def test_callback_is_off_by_default(api):
    submit(api)
    assert StatusEvent.objects.count() == 1 and CallbackOutbox.objects.count() == 0


def test_delivery_is_signed_and_carries_metadata_only(api, receiver):
    secret = enable(receiver.url)
    op_id = submit(api)
    assert sender.run_once() == {"delivered": 1, "retry": 0, "expired": 0}

    request = receiver.requests[0]
    headers = {k.lower(): v for k, v in request["headers"].items()}
    verify(secret, headers, request["body"])
    payload = json.loads(request["body"])
    event = StatusEvent.objects.get()
    assert headers["webhook-id"] == str(event.event_uid) == payload["data"]["event_id"]
    assert payload["type"] == "operation.status_changed"
    assert payload["data"]["operation_id"] == op_id and payload["data"]["business_status"] == "not_confirmed"
    assert "Synthetic narrative" not in request["body"].decode() and "Test Child" not in request["body"].decode()
    row = CallbackOutbox.objects.get()
    assert row.status == "delivered" and row.last_http_status == 200
    attempt = CallbackAttempt.objects.get()
    assert (attempt.outcome, attempt.http_status, attempt.attempt_no) == ("delivered", 200, 1)


def test_secret_is_encrypted_at_rest_and_never_shown(api, receiver):
    secret = enable(receiver.url)
    client = ClientCredential.objects.get(name="openchs-a")
    assert secret.encode() not in bytes(client.callback_secret_ciphertext)
    assert load_secret(client) == secret
    out = io.StringIO()
    call_command("primero_callback_config", "show", "openchs-a", stdout=out)
    assert secret not in out.getvalue() and "secret=set" in out.getvalue()


def test_enable_refuses_unsafe_urls(api, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_ALLOWED_NETWORKS": [], "CALLBACK_ALLOW_HTTP": False}
    for url in ("http://callback.example.org/h", "https://169.254.169.254/latest", "https://[::1]/h"):
        with pytest.raises(CommandError):
            call_command("primero_callback_config", "enable", "openchs-a", url)
    assert not ClientCredential.objects.get(name="openchs-a").callback_enabled


def test_retry_keeps_the_event_id_and_body_and_signs_afresh(api, receiver):
    secret = enable(receiver.url)
    submit(api)
    receiver.statuses = [500, 503]
    assert sender.run_once()["retry"] == 1
    make_due()
    assert sender.run_once()["retry"] == 1
    make_due()
    assert sender.run_once()["delivered"] == 1

    assert len(receiver.requests) == 3
    ids = {r["headers"]["webhook-id"] for r in receiver.requests}
    bodies = {r["body"] for r in receiver.requests}
    assert len(ids) == 1 and len(bodies) == 1
    for r in receiver.requests:
        verify(secret, r["headers"], r["body"])
    assert [a.outcome for a in CallbackAttempt.objects.order_by("attempt_no")] == [
        "http_error",
        "http_error",
        "delivered",
    ]
    assert CallbackOutbox.objects.get().attempts == 3


def test_body_is_frozen_at_the_first_attempt(api, receiver):
    enable(receiver.url)
    op_id = submit(api)
    receiver.statuses = [500]
    sender.run_once()
    Operation.objects.filter(pk=op_id).update(status="delivered")  # state moves on between attempts
    make_due()
    sender.run_once()
    first, second = (json.loads(r["body"]) for r in receiver.requests[:2])
    assert first == second


def test_backoff_is_capped_exponential_with_full_jitter(settings):
    cfg = {**settings.PRIMERO, "CALLBACK_BACKOFF_BASE_SECONDS": 30, "CALLBACK_BACKOFF_CAP_SECONDS": 3600}
    ceiling = [sender.backoff_seconds(n, cfg, rng=lambda low, high: high) for n in (1, 2, 3, 4, 8, 20)]
    assert ceiling == [30, 60, 120, 240, 3600, 3600]
    assert sender.backoff_seconds(5, cfg, rng=lambda low, high: low) == 1.0  # jitter reaches the floor
    spread = {round(sender.backoff_seconds(6, cfg)) for _ in range(30)}
    assert len(spread) > 5 and all(1 <= s <= 960 for s in spread)


def test_failure_schedules_the_next_attempt_within_the_jitter_window(api, receiver, settings):
    enable(receiver.url)
    submit(api)
    receiver.statuses = [500]
    before = timezone.now()
    sender.run_once()
    row = CallbackOutbox.objects.get()
    assert row.status == "pending" and row.last_error == "http_500"
    assert before <= row.next_attempt_at <= timezone.now() + timedelta(seconds=30)


def test_a_failing_receiver_is_probed_by_one_row_not_the_whole_backlog(api, receiver):
    enable(receiver.url)
    op_id = submit(api)
    Operation.objects.filter(pk=op_id).update(status="sending")
    Operation.objects.filter(pk=op_id).update(status="delivered")
    receiver.statuses = [500]
    sender.run_once()
    assert len(receiver.requests) == 1
    attempts = list(CallbackOutbox.objects.order_by("id").values_list("attempts", flat=True))
    assert attempts == [1, 0, 0]  # the others wait, attempts untouched


def test_give_up_after_max_attempts_raises_an_alert_and_keeps_the_feed(api, receiver):
    enable(receiver.url)
    submit(api)
    receiver.statuses = [500, 500, 500]
    for _ in range(3):
        sender.run_once()
        make_due()
    row = CallbackOutbox.objects.get()
    assert row.status == "expired" and row.last_error == "max_attempts" and row.attempts == 3
    client = ClientCredential.objects.get(name="openchs-a")
    assert Alert.objects.filter(kind="callback_failed", dedup_key=f"callback_failed:{client.pk}").exists()
    assert len(api.get(f"{BASE}/operations").json()["data"]) == 1  # still available by polling
    assert sender.run_once() == {"delivered": 0, "retry": 0, "expired": 0}


def test_give_up_after_the_age_window(api, receiver):
    enable(receiver.url)
    submit(api)
    CallbackOutbox.objects.update(created_at=timezone.now() - timedelta(hours=73))
    assert sender.run_once()["expired"] == 1
    assert receiver.requests == []
    assert CallbackOutbox.objects.get().last_error == "window_elapsed"
    assert Alert.objects.filter(kind="callback_failed").exists()


def test_a_later_success_resolves_the_alert(api, receiver):
    enable(receiver.url)
    op_id = submit(api)
    receiver.statuses = [500, 500, 500]
    for _ in range(3):
        sender.run_once()
        make_due()
    assert Alert.objects.filter(kind="callback_failed", resolved_at__isnull=True).exists()
    Operation.objects.filter(pk=op_id).update(status="sending")
    sender.run_once()
    assert not Alert.objects.filter(kind="callback_failed", resolved_at__isnull=True).exists()


def test_disabling_drops_pending_notifications_without_an_alert(api, receiver):
    enable(receiver.url)
    submit(api)
    call_command("primero_callback_config", "disable", "openchs-a")
    assert sender.run_once()["expired"] == 1
    assert receiver.requests == [] and not Alert.objects.filter(kind="callback_failed").exists()


def test_redirects_are_not_followed(api, receiver):
    target = Receiver()
    try:
        enable(receiver.url)
        submit(api)
        receiver.statuses = [302]
        receiver.extra = {"Location": target.url}
        assert sender.run_once()["retry"] == 1
        assert target.requests == []
        assert CallbackOutbox.objects.get().last_error == "redirect_refused"
    finally:
        target.close()


def test_large_responses_are_capped_and_still_count_as_delivered(api, receiver):
    enable(receiver.url)
    submit(api)
    receiver.extra = {"X-Big": "1"}
    assert sender.run_once()["delivered"] == 1


def test_production_refuses_plain_http_at_send_time(api, receiver, settings):
    enable(receiver.url)
    submit(api)
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_ALLOW_HTTP": False}
    sender.run_once()
    assert receiver.requests == []
    attempt = CallbackAttempt.objects.get()
    assert (attempt.outcome, attempt.error_code) == ("refused", "scheme_not_allowed")


def test_private_target_is_refused_at_send_time(api, receiver, settings):
    enable(receiver.url)
    submit(api)
    settings.PRIMERO = {**settings.PRIMERO, "CALLBACK_ALLOWED_NETWORKS": []}
    sender.run_once()
    assert receiver.requests == []
    attempt = CallbackAttempt.objects.get()
    assert (attempt.outcome, attempt.error_code) == ("refused", "address_not_allowed")


# -- outbox atomicity ------------------------------------------------------------------------


def test_rollback_leaves_no_callback(api, receiver):
    enable(receiver.url)
    op_id = submit(api)
    sender.run_once()
    sent = len(receiver.requests)
    events, outbox = StatusEvent.objects.count(), CallbackOutbox.objects.count()

    with pytest.raises(RuntimeError), transaction.atomic():
        Operation.objects.filter(pk=op_id).update(status="sending")
        raise RuntimeError("boom")

    assert (StatusEvent.objects.count(), CallbackOutbox.objects.count()) == (events, outbox)
    assert sender.run_once() == {"delivered": 0, "retry": 0, "expired": 0}
    assert len(receiver.requests) == sent


def test_commit_writes_event_and_outbox_together(api, receiver):
    enable(receiver.url)
    op_id = submit(api)
    with transaction.atomic():
        Operation.objects.filter(pk=op_id).update(status="sending")
        assert CallbackOutbox.objects.count() == 2 and StatusEvent.objects.count() == 2
    assert all(row.event_id for row in CallbackOutbox.objects.all())


def test_only_the_owning_client_gets_the_callback(api, receiver):
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key('openchs-b')}")
    enable(receiver.url, "openchs-a")
    submit(other)  # client b has no callback
    assert CallbackOutbox.objects.count() == 0
    submit(api)
    assert CallbackOutbox.objects.get().client.name == "openchs-a"


def test_configuration_changes_are_audited_without_the_secret(api):
    from primero.models import AuditEvent

    secret = enable("https://127.0.0.1:9/hook/token-path?x=1")
    out = io.StringIO()
    call_command("primero_callback_config", "rotate", "openchs-a", "--by", "ops-1", stdout=out)
    rotated = out.getvalue().strip().splitlines()[-1]
    call_command("primero_callback_config", "reencrypt", "--by", "ops-1", stdout=io.StringIO())
    call_command("primero_callback_config", "disable", "openchs-a", "--by", "ops-1", stdout=io.StringIO())

    def event(kind):
        return AuditEvent.objects.filter(event_type=kind).get()

    enabled = event("callback_enabled")
    assert enabled.actor_id.startswith("os:") and enabled.actor_type == "operator"
    assert enabled.data["client_name"] == "openchs-a" and enabled.data["url_host"] == "127.0.0.1"
    for kind in ("callback_secret_rotated", "callback_disabled"):
        assert event(kind).actor_id == "ops-1" and event(kind).data["client_name"] == "openchs-a"
    assert event("callback_secrets_reencrypted").data["count"] == 1

    dump = " ".join(f"{e.data} {e.actor_id}" for e in AuditEvent.objects.all())
    assert secret not in dump and rotated not in dump
    assert "token-path" not in dump and "x=1" not in dump
