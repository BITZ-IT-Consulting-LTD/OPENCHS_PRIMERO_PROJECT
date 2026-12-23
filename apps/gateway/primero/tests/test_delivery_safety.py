"""Duplicate safety, lease safety, retry and circuit behaviour against the mock Primero API.

The count of REFERRALS on the case is asserted everywhere, not only the count of cases: real
Primero has no uniqueness check on referrals, so a blind resend would create a second one.
"""

from datetime import timedelta

import pytest
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from primero.connectors import connector_for
from primero.connectors.primero.client.auth import Credentials
from primero.crypto.payload import cipher
from primero.mapping.config import get_mapping
from primero.mock_primero import store
from primero.models import AuditEvent, ClientCredential, GatewayState, Operation
from primero.services.submission import submit_create_referral, submit_update
from primero.worker import backoff, circuit
from primero.worker.executors import OperationExecutor
from primero.worker.loop import Worker
from primero.worker.queue import POISON_CODE, LeaseLost, after, claim, renew_lease, sweep_expired_leases

from .factories import create_client_key, referral_body

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def client_cred():
    create_client_key()
    return ClientCredential.objects.get()


@pytest.fixture
def submit(client_cred):
    def do(key="idem-key-0001", **overrides):
        body = referral_body(**overrides)
        submit_create_referral(client_cred, key, body)
        return Operation.objects.get(idempotency_key=key)

    return do


@pytest.fixture
def worker(make_client):
    return Worker(poll_seconds=0.1, client=make_client(read_timeout=1))


def reload(op):
    op.refresh_from_db()
    op.referral.refresh_from_db()
    return op


def make_due():
    Operation.objects.update(next_attempt_at=Now())


def payload_of(op):
    return cipher().decrypt(op.payload_ciphertext, op.payload_key_id)


def seed_case(op, *, referral=True, **changes):
    """What Primero already holds after a gateway restore: our case, and optionally our referral."""
    payload = payload_of(op)
    case_id = str(op.referral.primero_case_uuid)
    store.create_case(case_id, payload["case"]["data"])
    if referral:
        wanted = {**payload["referral"]["data"], **changes}
        store.add_referral(case_id, {"id": "seeded-1", "type": "Referral", "status": "in_progress", **wanted})
    return case_id


def refer_posts(case_id):
    return store.requests_made("POST", f"/cases/{case_id}/referrals")


def put_state(**value):
    GatewayState.objects.update_or_create(key="circuit", defaults={"value": value})


# -- referral duplicate safety ------------------------------------------------------------


def test_existing_referral_after_409_is_found_before_refer_is_sent(submit, worker):
    """Restore, then OPENCHS resubmits: create 409s and our referral is already on the case."""
    op = submit()
    case_id = seed_case(op)
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.case_count() == 1 and store.referral_count(case_id) == 1
    assert refer_posts(case_id) == []  # read first: nothing was sent
    assert AuditEvent.objects.filter(event_type="reconciled", data__reason_code="found").exists()


def test_resubmission_after_restore_finds_the_referral_made_under_the_old_ref(submit, worker):
    """After a gateway restore the resubmission gets a new referral_ref; the referral sent
    before the restore carries the old one in its notes and must still count as ours."""
    op = submit()
    old_notes = get_mapping().referral["notes_template"].format(referral_ref="LSR-01JB8Z3V5Q7W9X2Y4A6C8E0G1H")
    assert op.referral.referral_ref not in old_notes
    case_id = seed_case(op, notes=old_notes)
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1 and refer_posts(case_id) == []


@pytest.mark.parametrize(
    "notes",
    [
        "Referred by Child Helpline 116 (ref XYZ-01JB8Z3V5Q7W9X2Y4A6C8E0G1H)",  # not a gateway ref
        "Referred by Child Helpline 116 (ref LSR-01JB8Z3V5Q7W9X2Y4A6C8E0G1)",  # too short
        "Note: Referred by Child Helpline 116 (ref LSR-01JB8Z3V5Q7W9X2Y4A6C8E0G1H)",  # extra text
    ],
)
def test_notes_that_only_resemble_the_gateway_template_are_not_ours(submit, worker, notes):
    op = submit()
    case_id = seed_case(op, notes=notes)
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 2 and len(refer_posts(case_id)) == 1


def test_409_without_our_referral_sends_exactly_one(submit, worker):
    op = submit()
    case_id = seed_case(op, referral=False)
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1 and len(refer_posts(case_id)) == 1


def test_another_referral_to_the_same_user_and_service_is_not_ours(submit, worker):
    op = submit()
    case_id = seed_case(op, notes="Referred by someone else")
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 2  # theirs and ours; ours matched by its notes (referral_ref)


def test_matching_referral_without_readable_notes_is_not_guessed(submit, worker):
    op = submit()
    case_id = seed_case(op, notes="")
    worker.tick()
    op = reload(op)
    assert op.status == "needs_action" and op.needs_action_code == "reconcile_ambiguous"
    assert refer_posts(case_id) == [] and store.referral_count(case_id) == 1


def test_refer_response_lost_is_reconciled_not_resent(submit, worker):
    op = submit()
    store.set_scenario("refer_lost_response:1500")
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and op.last_error_class == "uncertain" and op.step == "refer"
    case_id = str(op.referral.primero_case_uuid)
    assert store.referral_count(case_id) == 1  # committed upstream

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1 and len(refer_posts(case_id)) == 1
    assert store.case_count() == 1


def test_refer_504_after_commit_is_uncertain_not_a_blind_retry(submit, worker):
    op = submit()
    store.set_scenario("refer_504_after_commit")
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved" and op.last_error_class == "uncertain"
    case_id = str(op.referral.primero_case_uuid)

    store.set_scenario("ok_204")
    state = GatewayState.objects.get(key="circuit")  # a 504 counts toward the circuit; let it close again
    assert state.value["failures"] == 1
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1 and len(refer_posts(case_id)) == 1


def test_refer_500_before_commit_is_reconciled_then_resent_once(submit, worker):
    op = submit()
    store.set_scenario("refer_500_before_commit")
    worker.tick()
    op = reload(op)
    assert op.status == "unresolved"
    case_id = str(op.referral.primero_case_uuid)
    assert store.referral_count(case_id) == 0
    assert circuit.current_state() == "closed" and not GatewayState.objects.get(key="circuit").value.get("failures")

    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    assert store.referral_count(case_id) == 1 and len(refer_posts(case_id)) == 2  # the failed POST, then one good


def test_lost_create_response_does_not_double_case_or_referral(submit, worker):
    op = submit()
    store.set_scenario("lost_after_commit:1500")
    worker.tick()
    assert reload(op).status == "unresolved"
    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    op = reload(op)
    assert op.status == "delivered"
    assert store.case_count() == 1 and store.referral_count() == 1


# -- two workers and lease safety --------------------------------------------------------------


def test_two_workers_with_lease_expiry_never_double_refer(submit, worker, make_client):
    op = submit()
    stalled = claim("worker-a", 1, 300)[0]  # worker A takes the operation, then freezes
    Operation.objects.filter(id=op.id).update(lease_until=after(-3600))  # long past expiry plus grace

    worker.tick()  # worker B: sweeps it, reconciles, delivers
    op = reload(op)
    assert op.status == "delivered"
    case_id = str(op.referral.primero_case_uuid)

    cfg = get_mapping()
    OperationExecutor(connector_for(client=make_client(read_timeout=1)), cfg, "worker-a").run(stalled)  # A wakes up
    assert store.case_count() == 1 and store.referral_count(case_id) == 1
    assert len([r for r in store.requests_made("POST") if r[1] == "/cases"]) == 1 and len(refer_posts(case_id)) == 1
    assert reload(op).status == "delivered"  # A could not overwrite B's result


def test_stalled_worker_past_its_lease_sends_nothing(submit, make_client):
    op = submit()
    stalled = claim("worker-a", 1, 300)[0]
    Operation.objects.filter(id=op.id).update(lease_until=after(-5))  # expired, sweeper has not acted yet
    OperationExecutor(connector_for(client=make_client(read_timeout=1)), get_mapping(), "worker-a").run(stalled)
    assert store.requests_made("POST") == [] and store.case_count() == 0


def test_lease_is_renewed_and_ownership_checked(submit):
    op = submit()
    claimed = claim("worker-a", 1, 300)[0]
    Operation.objects.filter(id=op.id).update(lease_until=after(5))
    renew_lease(claimed, "worker-a", 300, require_live=True)
    assert reload(op).lease_until > timezone.now() + timedelta(seconds=200)
    with pytest.raises(LeaseLost):
        renew_lease(claimed, "worker-b", 300)  # not the owner
    Operation.objects.filter(id=op.id).update(lease_until=after(-1))
    with pytest.raises(LeaseLost):
        renew_lease(claimed, "worker-a", 300, require_live=True)  # expired: must not send


def test_sweeper_waits_for_the_grace_period(submit):
    op = submit()
    claim("worker-a", 1, 300)
    Operation.objects.filter(id=op.id).update(lease_until=after(-10))  # expired 10 s ago, grace is 60 s
    assert sweep_expired_leases() == 0 and reload(op).status == "sending"
    Operation.objects.filter(id=op.id).update(lease_until=after(-120))
    assert sweep_expired_leases() == 1 and reload(op).status == "unresolved"


def test_worker_claims_one_operation_at_a_time(submit, client_cred):
    submit("idem-key-0001")
    submit("idem-key-0002", referral={"openchs_referral_id": "R-2"}, case={"id": "900002"})
    assert len(claim("worker-a", 1, 300)) == 1
    assert Operation.objects.filter(status="sending").count() == 1


def test_repeated_lease_expiry_parks_the_operation(submit):
    op = submit()
    for expected in ("unresolved", "unresolved", "needs_action"):
        Operation.objects.filter(id=op.id).update(status="sending", lease_owner="dead", lease_until=after(-3600))
        sweep_expired_leases()
        assert reload(op).status == expected
    assert op.needs_action_code == POISON_CODE and op.last_error_class == "uncertain"
    assert AuditEvent.objects.filter(event_type="needs_action", data__needs_action_code=POISON_CODE).exists()


def test_repeated_crashes_park_the_operation(submit, worker, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("synthetic crash")

    monkeypatch.setattr(worker.connector.client, "create_case", boom)
    op = submit()
    statuses = []
    for _ in range(3):
        make_due()
        worker.tick()
        statuses.append(reload(op).status)
    assert statuses == ["unresolved", "unresolved", "needs_action"]
    assert op.needs_action_code == POISON_CODE
    assert store.case_count() == 0


def test_unreadable_payload_is_needs_action_not_a_crash_loop(submit, worker):
    op = submit()
    Operation.objects.filter(id=op.id).update(payload_ciphertext=b"garbage")
    worker.tick()
    assert reload(op).status == "needs_action" and op.needs_action_code == "payload_unreadable"


def test_attempt_count_is_capped_below_the_smallint_limit(submit):
    op = submit()
    Operation.objects.filter(id=op.id).update(attempt_count=30000)
    claim("worker-a", 1, 300)
    assert reload(op).attempt_count == 30000


# -- retry, jitter and the circuit ------------------------------------------------------------


def test_full_jitter_spreads_delays_within_bounds(monkeypatch):
    assert backoff.full_jitter(0) == 0
    delays = {backoff.full_jitter(60) for _ in range(50)}
    assert len(delays) > 10 and all(1 <= d <= 60 for d in delays)
    monkeypatch.setattr(backoff.random, "uniform", lambda low, high: high / 2)
    assert backoff.full_jitter(120) == 60


def test_retry_delay_is_the_exact_interval_by_default(submit, worker, monkeypatch):
    monkeypatch.setattr(backoff.random, "uniform", lambda low, high: 0.0)  # would be the minimum if jittered
    store.set_scenario("rate_limited:0")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "retry_wait"
    assert op.next_attempt_at > timezone.now() + timedelta(seconds=10)  # the full 15 s interval


def test_retry_after_is_capped_and_counts_toward_the_budget(submit, worker, settings):
    settings.PRIMERO = {**settings.PRIMERO, "RETRY_AFTER_CAP_SECONDS": 120}
    store.set_scenario("rate_limited:99999")
    op = submit()
    worker.tick()
    op = reload(op)
    assert op.status == "retry_wait" and op.retries_used == 1
    wait = (op.next_attempt_at - timezone.now()).total_seconds()
    assert 100 < wait <= 121  # the server asked for 99999 s; capped at 120
    assert circuit.current_state() == "closed"  # 429 is not an outage


def test_timeout_counts_toward_the_circuit(submit, worker, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 1}
    store.set_scenario("timeout_before_commit:1500")
    op = submit()
    worker.tick()
    assert reload(op).status == "unresolved" and circuit.current_state() == "open"


def test_4xx_and_plain_500_never_open_the_circuit(submit, worker, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_THRESHOLD": 1}
    store.set_scenario("unprocessable:name_first")
    submit()
    worker.tick()
    assert circuit.current_state() == "closed"


def test_half_open_is_single_flight(make_client):
    put_state(state="half_open")
    client = make_client()
    assert circuit.claim_limit(client.probe, 5, "worker-a") == 1
    assert circuit.claim_limit(client.probe, 5, "worker-b") == 0  # a test is already in flight
    state = GatewayState.objects.get(key="circuit")
    state.value["half_open_until"] = "2000-01-01T00:00:00+00:00"  # the tester crashed: token expired
    state.save()
    assert circuit.claim_limit(client.probe, 5, "worker-b") == 1


def test_half_open_closes_on_a_definite_4xx_answer(submit, worker):
    put_state(state="half_open", failures=3)
    store.set_scenario("unprocessable:name_first")
    op = submit()
    worker.tick()
    assert reload(op).status == "needs_action"
    assert circuit.current_state() == "closed"  # Primero answered: it is reachable


def test_probe_delay_is_jittered(make_client, settings):
    settings.PRIMERO = {**settings.PRIMERO, "CIRCUIT_COOLDOWN_SECONDS": 600}
    put_state(state="open", failures=5, probe_delay=600, next_probe_at="2000-01-01T00:00:00+00:00")
    store.set_scenario("down_for:3600")
    circuit.claim_limit(make_client().probe, 5, "worker-a")  # the probe fails
    waits = GatewayState.objects.get(key="circuit").value
    assert waits["probe_delay"] == 900  # doubled, capped
    assert parse_datetime(waits["next_probe_at"]) <= timezone.now() + timedelta(seconds=901)


# -- authentication ----------------------------------------------------------------------------


def test_refused_credentials_pause_everything_and_never_hammer(submit, make_client):
    bad = Worker(poll_seconds=0.1, client=make_client(credentials=Credentials("gateway-test", "wrong-password")))
    op = submit()
    for _ in range(4):
        bad.tick()
        make_due()
    assert store.failed_logins("gateway-test") == 1  # one refusal, then silence (lockout is at 6)
    assert circuit.current_state() == "open"
    assert GatewayState.objects.get(key="circuit").value["reason"] == "auth"
    assert reload(op).status == "retry_wait" and op.last_error_class == "auth"
    assert AuditEvent.objects.filter(event_type="auth_paused").exists()
    # the pause is the lockout window, not the short outage cooldown
    wait = parse_datetime(GatewayState.objects.get(key="circuit").value["next_probe_at"]) - timezone.now()
    assert wait > timedelta(minutes=25)


# -- complete_partial and updates ----------------------------------------------------------------


@pytest.fixture
def referred(submit, worker):
    op = submit()
    worker.tick()
    return reload(op).referral


def send(client_cred, referral, key, type, reason=None, **case):
    body = {
        "update": {"type": type, "reason": reason, "initiated_by": "agent.test01"},
        "case": case or {"narrative": "Synthetic follow-up."},
    }
    submit_update(client_cred, referral.referral_ref, key, body)
    return Operation.objects.get(idempotency_key=key)


def case_data(referral):
    return store.get_case(str(referral.primero_case_uuid))["data"]


def test_complete_partial_keeps_what_a_ministry_user_entered(referred, client_cred, worker):
    store.update_case(str(referred.primero_case_uuid), {"age": 13})  # entered by a Ministry user
    op = send(client_cred, referred, "upd-key-0001", "complete_partial", clients=[{"contact_age": "12"}])
    worker.tick()
    assert reload(op).status == "delivered"
    assert case_data(referred)["age"] == 13  # not overwritten
    assert AuditEvent.objects.filter(
        event_type="reconciled", data__reason_code="kept_existing_values", data__count=1
    ).exists()


def test_complete_partial_fills_empty_targets_and_notes(referred, client_cred, worker):
    store.update_case(str(referred.primero_case_uuid), {"telephone_current": ""})
    op = send(client_cred, referred, "upd-key-0002", "complete_partial", clients=[{"contact_phone": "5550100"}])
    worker.tick()
    assert reload(op).status == "delivered"
    assert case_data(referred)["telephone_current"] == "5550100"


def test_correction_may_overwrite_with_its_reason(referred, client_cred, worker):
    op = send(client_cred, referred, "upd-key-0003", "correction", reason="Synthetic.", cat_id_1="362271")
    worker.tick()
    assert reload(op).status == "delivered"
    assert case_data(referred)["protection_concerns"] == ["sexual_abuse"]  # was physical_abuse


def test_patch_replay_keeps_one_row_per_unique_id(referred, client_cred, worker):
    op = send(client_cred, referred, "upd-key-0004", "supplementary_information")
    store.set_scenario("lost_after_commit:1500")
    worker.tick()
    store.set_scenario("ok_204")
    make_due()
    worker.tick()
    assert reload(op).status == "delivered"
    ids = [row["unique_id"] for row in case_data(referred)["notes_section"]]
    assert len(ids) == len(set(ids)) == 2
    assert store.referral_count() == 1 and store.case_count() == 1
