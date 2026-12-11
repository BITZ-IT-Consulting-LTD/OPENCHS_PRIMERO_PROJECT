"""Retention purge (System Design Document, section 5.3).

    manage.py primero_purge [--retention-days N] [--undelivered-payload-days N] [--by USER] [--dry-run]

Run on a schedule as the maintenance database role (DB_USER=gateway_maint), because only
that role may delete audit rows. Prints counts only.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from primero.management.actors import actor_name
from primero.services.retention import purge


class Command(BaseCommand):
    help = "Purge metadata and audit events past retention; optionally the held payload of old undelivered work."

    def add_arguments(self, parser):
        parser.add_argument("--retention-days", type=int, help="Default: PRIMERO_RETENTION_DAYS.")
        parser.add_argument(
            "--undelivered-payload-days",
            type=int,
            help="Drop the held payload of work undelivered after N days (0 = never). Default: setting.",
        )
        parser.add_argument("--by")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        cfg = settings.PRIMERO
        days = opts["retention_days"] if opts["retention_days"] is not None else cfg["RETENTION_DAYS"]
        undelivered = (
            opts["undelivered_payload_days"]
            if opts["undelivered_payload_days"] is not None
            else cfg["UNDELIVERED_PAYLOAD_DAYS"]
        )
        if days < 1:
            raise CommandError("--retention-days must be at least 1")
        try:
            counts = purge(
                actor=actor_name(opts["by"]),
                retention_days=days,
                undelivered_payload_days=undelivered,
                dry_run=opts["dry_run"],
            )
        except DatabaseError as exc:
            raise CommandError(
                f"purge refused by the database ({type(exc).__name__}); run it as the gateway_maint role"
            ) from None
        prefix = "would purge" if opts["dry_run"] else "purged"
        self.stdout.write(prefix + ": " + ", ".join(f"{k} {v}" for k, v in counts.items()))
