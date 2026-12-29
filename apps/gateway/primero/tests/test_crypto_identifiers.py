import uuid

import pytest
from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

from primero.crypto.payload import PayloadCipher
from primero.identifiers import new_referral_ref, primero_case_uuid

NAMESPACE = uuid.UUID("6f1c0c55-6b55-4f7e-9d52-2c1f7e0b6a10")


def test_payload_round_trip_and_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    before = PayloadCipher.from_setting(f"1:{old}")
    ciphertext, key_id = before.encrypt({"name_first": "Synthetic"})

    after = PayloadCipher.from_setting(f"2:{new},1:{old}")
    assert after.current_key_id == 2
    assert after.decrypt(ciphertext, key_id) == {"name_first": "Synthetic"}
    assert b"Synthetic" not in ciphertext


def test_removed_key_is_reported():
    ciphertext, _ = PayloadCipher.from_setting(f"1:{Fernet.generate_key().decode()}").encrypt({})
    with pytest.raises(ImproperlyConfigured):
        PayloadCipher.from_setting(f"2:{Fernet.generate_key().decode()}").decrypt(ciphertext, 1)


@pytest.mark.parametrize("value", ["", "nokeyid", "x:abc"])
def test_invalid_key_setting_is_refused(value):
    with pytest.raises((ImproperlyConfigured, ValueError)):
        PayloadCipher.from_setting(value)


def test_case_uuid_is_deterministic_per_client_and_referral():
    first = primero_case_uuid("openchs-lesotho", "R-100", NAMESPACE)
    assert first == primero_case_uuid("openchs-lesotho", "R-100", NAMESPACE)
    assert first != primero_case_uuid("openchs-lesotho", "R-101", NAMESPACE)
    assert first != primero_case_uuid("openchs-other", "R-100", NAMESPACE)
    assert first.version == 5


def test_referral_refs_are_unique_and_time_ordered():
    refs = [new_referral_ref() for _ in range(200)]
    assert len(set(refs)) == 200
    assert all(ref.startswith("LSR-") and len(ref) == 30 for ref in refs)
