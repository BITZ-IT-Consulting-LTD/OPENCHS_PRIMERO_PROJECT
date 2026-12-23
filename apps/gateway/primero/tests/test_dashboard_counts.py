"""Headline counts on the gateway status page (System Design Document, section 12.4)."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone

from primero.admin import OPERATOR_GROUP
from primero.admin_status import dashboard_counts
from primero.enums import LinkageState, OperationStatus
from primero.mapping.config import get_mapping
from primero.models import ClientCredential, Operation, Referral
from primero.services.submission import submit_create_referral

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db

STATUS_URL = "/admin/primero/status/"


def make_operation(key: str, **fields) -> Operation:
    """Submit a synthetic referral and force its operation (and optionally referral) into a state."""
    if not ClientCredential.objects.exists():
        create_client_key("openchs-dashboard")
    submit_create_referral(ClientCredential.objects.get(), key, referral_body({"openchs_referral_id": "R-" + key}))
    op = Operation.objects.get(idempotency_key=key)
    referral_fields = {k[4:]: fields.pop(k) for k in list(fields) if k.startswith("ref_")}
    Operation.objects.filter(pk=op.pk).update(**fields)
    if referral_fields:
        Referral.objects.filter(pk=op.referral_id).update(**referral_fields)
    op.refresh_from_db()
    return op


def test_empty_gateway_counts_are_zero():
    counts = dashboard_counts()
    assert all(not value for value in counts.values())


def test_queue_size_counts_queued_retrying_and_sending():
    make_operation("dash-key-0001")  # queued by submission
    make_operation("dash-key-0002", status=OperationStatus.RETRY_WAIT)
    make_operation("dash-key-0003", status=OperationStatus.SENDING)
    make_operation("dash-key-0004", status=OperationStatus.DELIVERED)
    counts = dashboard_counts()
    assert (counts["queue_size"], counts["queued"], counts["sending"]) == (3, 2, 1)


def test_failed_and_retries_exhausted_are_separate_counts():
    budget = len(get_mapping().retry_intervals_minutes)
    make_operation("dash-key-0001", status=OperationStatus.FAILED, retries_used=budget)
    make_operation("dash-key-0002", status=OperationStatus.FAILED, retries_used=0)  # failed without using retries
    counts = dashboard_counts()
    assert (counts["failed"], counts["retries_exhausted"]) == (2, 1)


def test_needs_action_and_unresolved_add_up_to_needs_attention():
    make_operation("dash-key-0001", status=OperationStatus.NEEDS_ACTION)
    make_operation("dash-key-0002", status=OperationStatus.NEEDS_ACTION)
    make_operation("dash-key-0003", status=OperationStatus.UNRESOLVED)
    counts = dashboard_counts()
    assert (counts["needs_action"], counts["unresolved"], counts["needs_attention"]) == (2, 1, 3)


def test_reconciliation_backlog_is_the_unresolved_and_flags_stuck_ones():
    old = timezone.now() - timedelta(hours=3)
    op = make_operation("dash-key-0001", status=OperationStatus.UNRESOLVED)
    Operation.objects.filter(pk=op.pk).update(updated_at=old)
    make_operation("dash-key-0002", status=OperationStatus.UNRESOLVED)
    counts = dashboard_counts()
    assert counts["reconciliation_backlog"] == 2
    assert counts["reconciliation_stuck"] == 1
    assert counts["oldest_unresolved"] == old


def test_referrals_missing_their_case_link_are_counted():
    make_operation("dash-key-0001", ref_linkage_state=LinkageState.UNRESOLVED)
    make_operation("dash-key-0002", ref_linkage_state=LinkageState.CASE_CREATED, ref_primero_case_display_id=None)
    make_operation("dash-key-0003", ref_linkage_state=LinkageState.REFERRED, ref_primero_case_display_id="")
    make_operation("dash-key-0004", ref_linkage_state=LinkageState.REFERRED, ref_primero_case_display_id="1234567")
    make_operation("dash-key-0005")  # pending: not created yet, so not a missing link
    counts = dashboard_counts()
    assert counts["linkage_unresolved"] == 1
    assert counts["display_id_missing"] == 2
    assert counts["links_missing"] == 3


def test_counts_use_a_fixed_number_of_queries(django_assert_max_num_queries):
    for n in range(5):
        make_operation(f"dash-key-010{n}")
    with django_assert_max_num_queries(4):  # two aggregates, plus the mapping-ready check
        dashboard_counts()


def test_status_page_shows_the_counts(client):
    user = User.objects.create_user("dash.operator", password="synthetic-pass", is_staff=True)
    user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
    client.force_login(user)
    make_operation("dash-key-0001", status=OperationStatus.FAILED, retries_used=99)
    make_operation("dash-key-0002", status=OperationStatus.UNRESOLVED)
    page = client.get(STATUS_URL).content.decode()
    for label in ("Queue size", "Failed", "Retries exhausted", "Needs attention", "Reconciliation backlog"):
        assert label in page
    assert "Case link missing" in page
    assert 'id="gw-counts"' in page
