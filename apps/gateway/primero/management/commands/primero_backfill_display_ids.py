"""Fill missing Primero display IDs (System Design Document, section 10.6).

    manage.py primero_backfill_display_ids [--batch N] [--dry-run]

Normally run by the `scheduler` service every PRIMERO_DISPLAY_ID_BACKFILL_MINUTES; this command is the
manual form. Reads `case_id_display` only; prints counts only.
"""

from django.core.management.base import BaseCommand

from primero.connectors.primero.client import PrimeroClient
from primero.services.display_ids import backfill_display_ids


class Command(BaseCommand):
    help = "Read the display ID of delivered cases that still have none."

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, help="Most referrals to read (default: the batch setting).")
        parser.add_argument("--dry-run", action="store_true", help="Count the referrals that lack an ID; read nothing.")

    def handle(self, *args, batch=None, dry_run=False, **opts):
        report = backfill_display_ids(PrimeroClient.from_settings(), batch, dry_run=dry_run)
        verb = "would check" if dry_run else "checked"
        self.stdout.write(
            f"{verb} {report.checked}, filled {report.filled}, not yet assigned {report.not_yet_assigned}, "
            f"case missing {report.case_missing}" + (f", stopped: {report.stopped}" if report.stopped else "")
        )
