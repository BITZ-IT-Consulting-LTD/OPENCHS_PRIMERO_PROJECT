"""Re-encrypt held payloads and callback secrets with the current payload key (System Design Document, section 13.2).

Add the new key FIRST in PRIMERO_PAYLOAD_KEYS, restart, run this, and only then remove the old key.

    manage.py primero_rotate_keys [--by USER] [--dry-run]
"""

from django.core.management.base import BaseCommand, CommandError

from primero.management.actors import actor_name
from primero.services.retention import rotate_keys


class Command(BaseCommand):
    help = "Re-encrypt every held payload with the current key."

    def add_arguments(self, parser):
        parser.add_argument("--by")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, by=None, dry_run=False, **opts):
        result = rotate_keys(actor=actor_name(by), dry_run=dry_run)
        verb = "would re-encrypt" if dry_run else "re-encrypted"
        self.stdout.write(
            f"{verb} {result['rotated']} payload(s) and {result['callback_secrets']} callback secret(s); "
            f"{result['skipped']} could not be read (key removed)"
        )
        if result.get("samples"):
            self.stdout.write(f"{verb} {result['samples']} workbench sample(s)")
        if result["skipped"]:
            raise CommandError("some payloads use a key that is no longer configured; restore it and run again")
