"""Server-side limits on every database session (System Design Document, 11 and 16)."""

import pytest
from django.conf import settings
from django.db import connection


def test_options_carry_the_three_timeouts():
    options = settings.DATABASES["default"]["OPTIONS"]["options"]
    for name in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout"):
        assert f"-c {name}=" in options


@pytest.mark.django_db
def test_the_session_really_has_them():
    with connection.cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        assert cursor.fetchone()[0] in ("5s", "5000ms")
