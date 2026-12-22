"""The changed_since status feed (System Design Document, section 6.4).

These tests commit for real (transaction=True): the feed shows an event only once its transaction
has finished, which cannot be seen from inside a test transaction.
"""

import threading

import pytest
from django.db import connections, transaction
from rest_framework.test import APIClient

from primero.models import CallbackOutbox, ClientCredential, Operation, StatusEvent

from .factories import create_client_key, referral_body
from .feed_helpers import FeedClient

pytestmark = pytest.mark.django_db(transaction=True)

BASE = "/api/primero/v1"
FEED = f"{BASE}/operations"
WAIT = 30


def make_api(name):
    client = FeedClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {create_client_key(name)}")
    return client


def submit(api, ref="R-000123", key="idem-key-0001"):
    body = referral_body(referral={"openchs_referral_id": ref})
    response = api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert response.status_code == 202
    return response.json()["operation_id"]


@pytest.fixture
def api():
    return make_api("openchs-a")


def drain(api, limit=2):
    """Follow the cursor to the end the way a consumer does; returns every item seen."""
    seen, cursor = [], None
    for _ in range(50):
        url = f"{FEED}?limit={limit}" + (f"&changed_since={cursor}" if cursor else "")
        page = api.get(url).json()
        seen += page["data"]
        cursor = page["next_cursor"]
        if not page["has_more"]:
            return seen, cursor
    raise AssertionError("feed did not end")


def test_feed_lists_status_changes_in_order_with_the_operation_body(api):
    op_id = submit(api)
    Operation.objects.filter(pk=op_id).update(status="sending")
    Operation.objects.filter(pk=op_id).update(status="delivered")

    page = api.get(FEED).json()
    assert [item["status"] for item in page["data"]] == ["queued", "sending", "delivered"]
    assert page["has_more"] is False and page["next_cursor"]

    # Same status body as GET /operations/{id}, plus the event envelope.
    detail = api.get(f"{BASE}/operations/{op_id}").json()
    item = page["data"][-1]
    assert {k: item[k] for k in detail} == detail
    assert item["business_status"] == "not_confirmed"
    assert set(item) - set(detail) == {"event_id", "change", "occurred_at", "openchs_referral_id"}
    assert item["openchs_referral_id"] == "R-000123"
    # Metadata only: nothing from the case.
    text = str(page)
    assert "Synthetic narrative" not in text and "Test Child" not in text


def test_cursor_pages_without_gaps_or_duplicates(api):
    op_id = submit(api)
    for status in ("sending", "retry_wait", "sending", "delivered"):
        Operation.objects.filter(pk=op_id).update(status=status)

    items, cursor = drain(api, limit=2)
    ids = [i["event_id"] for i in items]
    assert len(ids) == 5 and len(set(ids)) == 5
    assert [i["status"] for i in items] == ["queued", "sending", "retry_wait", "sending", "delivered"]

    # Resuming from the final cursor yields nothing until something changes, then only the new event.
    assert api.get(f"{FEED}?changed_since={cursor}").json()["data"] == []
    empty = api.get(f"{FEED}?changed_since={cursor}").json()
    assert empty["next_cursor"] == cursor
    Operation.objects.filter(pk=op_id).update(status="failed")
    fresh = api.get(f"{FEED}?changed_since={cursor}").json()
    assert [i["status"] for i in fresh["data"]] == ["failed"]


def test_a_late_commit_is_never_skipped(api):
    """The classic trap: an earlier transaction commits after a later one. Its event must still appear."""
    first = submit(api, ref="R-1", key="idem-key-0001")
    second = submit(api, ref="R-2", key="idem-key-0002")
    cursor = api.get(FEED).json()["next_cursor"]

    opened, release, errors = threading.Event(), threading.Event(), []

    def slow_transaction():
        try:
            with transaction.atomic():
                Operation.objects.filter(pk=first).update(status="sending")  # takes its transaction id now
                opened.set()
                assert release.wait(WAIT)
        except BaseException as exc:  # surfaced below
            errors.append(exc)
        finally:
            connections.close_all()

    thread = threading.Thread(target=slow_transaction, daemon=True)
    thread.start()
    assert opened.wait(WAIT)
    Operation.objects.filter(pk=second).update(status="sending")  # starts later, commits first

    # The later event is held back: showing it would move the cursor past the one still in flight.
    api.hold = True  # do not wait for settling: the point is what is shown while the other transaction is open
    held = api.get(f"{FEED}?changed_since={cursor}").json()
    api.hold = False
    assert held["data"] == []

    release.set()
    thread.join(WAIT)
    assert not errors

    page = api.get(f"{FEED}?changed_since={cursor}").json()
    assert [(i["operation_id"], i["status"]) for i in page["data"]] == [(first, "sending"), (second, "sending")]


def test_rolled_back_change_leaves_no_event_and_no_callback(api):
    op_id = submit(api)
    before = (StatusEvent.objects.count(), CallbackOutbox.objects.count())

    with pytest.raises(RuntimeError), transaction.atomic():
        Operation.objects.filter(pk=op_id).update(status="sending")
        raise RuntimeError("boom")

    assert (StatusEvent.objects.count(), CallbackOutbox.objects.count()) == before
    assert [i["status"] for i in api.get(FEED).json()["data"]] == ["queued"]


def test_a_client_sees_only_its_own_changes(api):
    other = make_api("openchs-b")
    mine = submit(api, key="idem-key-0001")
    theirs = submit(other, key="idem-key-0001")

    mine_seen = {i["operation_id"] for i in api.get(FEED).json()["data"]}
    theirs_seen = {i["operation_id"] for i in other.get(FEED).json()["data"]}
    assert mine_seen == {mine} and theirs_seen == {theirs}

    # Neither a lookup by id nor a forged cursor reaches across clients.
    assert api.get(f"{BASE}/operations/{theirs}").status_code == 404
    assert other.get(f"{BASE}/operations/{mine}").status_code == 404
    theirs_ref = ClientCredential.objects.get(name="openchs-b").referrals.get().referral_ref
    assert api.get(f"{BASE}/referrals/{theirs_ref}").status_code == 404
    cursor = other.get(FEED).json()["next_cursor"]
    forged = api.get(f"{FEED}?changed_since={cursor}").json()
    assert forged["data"] == []


@pytest.mark.parametrize("value", ["not-a-cursor", "e30", "WzEsLTEsMV0", "WzIsMSwxXQ", "WzEsMSwxLjVd", "!!!"])
def test_invalid_cursor_is_a_400(api, value):
    response = api.get(f"{FEED}?changed_since={value}")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


# "%C2%B2" is a superscript two: a Unicode digit that int() cannot read.
@pytest.mark.parametrize("value", ["0", "-1", "abc", "501", "%C2%B2", "%D9%A3"])
def test_invalid_limit_is_a_400(api, value):
    """A limit that is not a plain ASCII number in range is refused as malformed, never a server error."""
    response = api.get(f"{FEED}?limit={value}")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


def test_feed_requires_authentication():
    assert APIClient().get(FEED).status_code == 401


def test_status_reads_have_their_own_rate_limit(api, settings):
    settings.PRIMERO = {**settings.PRIMERO, "STATUS_THROTTLE": "2/min", "API_THROTTLE": "100/min"}
    op_id = submit(api)
    assert [api.get(FEED).status_code for _ in range(2)] == [200, 200]
    assert api.get(FEED).status_code == 429
    assert api.get(f"{BASE}/operations/{op_id}").status_code == 429  # lookups share the status budget
    # Submissions keep their own budget.
    assert api.get(f"{BASE}/services").status_code == 200
    body = referral_body(referral={"openchs_referral_id": "R-2"})
    assert api.post(f"{BASE}/referrals", body, format="json", HTTP_IDEMPOTENCY_KEY="idem-key-0002").status_code == 202
