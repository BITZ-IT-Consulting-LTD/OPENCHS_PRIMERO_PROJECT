import uuid

import pytest
from django.db import IntegrityError, transaction

from primero.enums import OperationType, Step
from primero.models import ClientCredential, Operation, Referral

pytestmark = pytest.mark.django_db


@pytest.fixture
def credential():
    return ClientCredential.objects.create(name="openchs-test", key_prefix="abcd1234", key_hash="0" * 64)


def make_referral(credential, ref="LSR-1", openchs_id="R-1", case_uuid=None, parent=None):
    return Referral.objects.create(
        referral_ref=ref,
        client=credential,
        openchs_case_id="C-1",
        openchs_referral_id=openchs_id,
        service_code="health_medical_service",
        primero_case_uuid=case_uuid or uuid.uuid4(),
        parent_referral=parent,
        created_by="agent-1",
    )


def make_operation(referral, key):
    return Operation.objects.create(
        referral=referral,
        client=referral.client,
        type=OperationType.CREATE_REFERRAL,
        idempotency_key=key,
        request_fingerprint="f" * 64,
        step=Step.CREATE_CASE,
        mapping_version="test",
        mapping_hash="h" * 64,
        initiated_by="agent-1",
    )


def test_operation_seq_is_assigned_in_order(credential):
    referral = make_referral(credential)
    first, second = make_operation(referral, "key-0001"), make_operation(referral, "key-0002")
    assert second.seq > first.seq
    assert first.next_attempt_at is not None


def test_idempotency_key_unique_per_client(credential):
    referral = make_referral(credential)
    make_operation(referral, "key-0001")
    with pytest.raises(IntegrityError), transaction.atomic():
        make_operation(referral, "key-0001")


def test_re_referral_may_share_the_case_uuid(credential):
    original = make_referral(credential)
    make_referral(credential, "LSR-2", "R-2", case_uuid=original.primero_case_uuid, parent=original)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_referral(credential, "LSR-3", "R-3", case_uuid=original.primero_case_uuid)
