"""Test helpers for the status feed, which shows an event only after every lower transaction has ended."""

import time

from django.db import connection
from rest_framework.test import APIClient


def settle(timeout=180):
    """Wait until the database's lowest running transaction id is above every stored event.

    The feed hides newer events while any transaction on the same PostgreSQL server is open (the
    transaction snapshot is server wide), for example another test database being used in parallel.
    """
    deadline = time.monotonic() + timeout
    while True:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint > "
                "COALESCE((SELECT max(txid) FROM primero_status_event), 0)"
            )
            if cursor.fetchone()[0] or time.monotonic() > deadline:
                return
        time.sleep(0.2)


class FeedClient(APIClient):
    """An API client that lets the feed settle before each read; set `hold = True` to skip that."""

    hold = False

    def get(self, path, *args, **kwargs):
        if "/operations" in path and not self.hold:
            settle()
        return super().get(path, *args, **kwargs)
