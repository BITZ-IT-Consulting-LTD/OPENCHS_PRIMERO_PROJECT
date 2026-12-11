"""Read case progress from Primero (System Design Document, section 8.12).

    manage.py primero_progress [--batch N] [--dry-run]

Normally run by the `scheduler` service every PRIMERO_PROGRESS_MINUTES when PRIMERO_PROGRESS_ENABLED is
set; this command is the manual form and also works while the setting is off. Reads statuses only;
prints counts only.
"""

from django.core.management.base import BaseCommand

from primero.connectors.primero.client import PrimeroClient
from primero.services.progress import poll_progress


class Command(BaseCommand):
    help = "Read the referral and case status of delivered referrals from Primero."

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, help="Most referrals to read (default: the batch setting).")
        parser.add_argument("--dry-run", action="store_true", help="Count the referrals due for a read; read nothing.")

    def handle(self, *args, batch=None, dry_run=False, **opts):
        report = poll_progress(PrimeroClient.from_settings(), batch, dry_run=dry_run)
        verb = "would check" if dry_run else "checked"
        self.stdout.write(
            f"{verb} {report.checked}, changed {report.changed}, referral not found {report.referral_not_found}, "
            f"case missing {report.case_missing}" + (f", stopped: {report.stopped}" if report.stopped else "")
        )
