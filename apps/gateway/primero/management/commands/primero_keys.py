"""Fingerprints of the payload keys and the UUID namespace, for escrow checks (System Design Document, section 16.6).

    manage.py primero_keys fingerprint
    manage.py primero_keys verify FILE   # lines "payload_key:<id> <fingerprint>" and "uuid_namespace <fingerprint>"

Prints identifiers and 16-character one-way fingerprints only, never a key. `verify` compares the running
configuration with a fingerprint list recorded when the secrets were escrowed (exit status 1 on a
difference), so a rotation that was not re-escrowed is found before it is needed.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from primero.crypto.fingerprint import namespace_fingerprint, payload_key_fingerprints


def current() -> dict[str, str]:
    cfg = settings.PRIMERO
    result = {f"payload_key:{i}": fp for i, fp in payload_key_fingerprints(cfg["PAYLOAD_KEYS"]).items()}
    if cfg["UUID_NAMESPACE"]:
        result["uuid_namespace"] = namespace_fingerprint(cfg["UUID_NAMESPACE"])
    return result


class Command(BaseCommand):
    help = "Print or verify one-way fingerprints of PRIMERO_PAYLOAD_KEYS and PRIMERO_UUID_NAMESPACE."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        sub.add_parser("fingerprint", help="Print the fingerprints.")
        verify = sub.add_parser("verify", help="Compare with a recorded list; fails on any difference.")
        verify.add_argument("file")

    def handle(self, *args, action, **opts):
        try:
            found = current()
        except ValueError:
            raise CommandError("PRIMERO_PAYLOAD_KEYS or PRIMERO_UUID_NAMESPACE is malformed") from None
        if action == "fingerprint":
            for name, value in found.items():
                self.stdout.write(f"{name} {value}")
            return
        try:
            with open(opts["file"], encoding="utf-8") as handle:
                recorded = dict(line.split() for line in handle if line.strip() and not line.startswith("#"))
        except (OSError, ValueError):
            raise CommandError("the file must hold lines of '<name> <fingerprint>'") from None
        names = sorted(set(found) | set(recorded))
        bad = [n for n in names if found.get(n) != recorded.get(n)]
        for name in names:
            self.stdout.write(f"{'MISMATCH' if name in bad else 'ok      '} {name}")
        if bad:
            raise CommandError("the escrowed fingerprints do not match the running configuration")
