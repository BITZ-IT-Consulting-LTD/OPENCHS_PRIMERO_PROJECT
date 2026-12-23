"""Create, rotate, revoke and list client keys for systems that call the gateway."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from primero.api.keys import hash_secret, issue_key
from primero.audit.writer import record
from primero.management.actors import actor_name
from primero.models import ClientCredential


class Command(BaseCommand):
    help = "Manage client keys for the inbound API. The full key is printed once and never stored."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        create = sub.add_parser("create", help="Create a client and print its key.")
        create.add_argument("name")
        create.add_argument("--allowed-ip", action="append", default=[], dest="allowed_ips")
        create.add_argument("--display-name", default="")
        create.add_argument(
            "--source-routing", action="store_true", help="Use approved source routes instead of default services."
        )
        rotate = sub.add_parser("rotate", help="Replace a client's key; the old key stops working immediately.")
        rotate.add_argument("name")
        revoke = sub.add_parser("revoke", help="Revoke a client's key.")
        revoke.add_argument("name")
        for parser_ in (create, rotate, revoke):
            parser_.add_argument("--by", help="Who runs this (default: the operating-system user).")
        sub.add_parser("list", help="List clients (no secrets).")

    def handle(self, *args, action, **opts):
        getattr(self, f"_{action}")(**opts)

    @transaction.atomic
    def _create(self, name, allowed_ips, by=None, display_name="", source_routing=False, **_):
        if ClientCredential.objects.filter(name=name).exists():
            raise CommandError(f"client {name!r} already exists; use rotate")
        if len(display_name) > 100 or (display_name and not display_name.isprintable()):
            raise CommandError("Use a display name of up to 100 printable characters.")
        key = issue_key()
        credential = ClientCredential.objects.create(
            name=name,
            display_name=display_name,
            environment=settings.PRIMERO["ENVIRONMENT"] if source_routing else "",
            routing_enabled=source_routing,
            key_prefix=key.prefix,
            key_hash=hash_secret(key.secret),
            allowed_ips=allowed_ips,
        )
        record("client_key_created", "operator", actor_name(by), data={"reason_code": "create"})
        self._print_key(credential, key.token)

    @transaction.atomic
    def _rotate(self, name, by=None, **_):
        credential = self._get(name)
        key = issue_key()
        credential.key_prefix, credential.key_hash, credential.revoked_at = key.prefix, hash_secret(key.secret), None
        credential.save(update_fields=["key_prefix", "key_hash", "revoked_at"])
        record("client_key_created", "operator", actor_name(by), data={"reason_code": "rotate"})
        self._print_key(credential, key.token)

    @transaction.atomic
    def _revoke(self, name, by=None, **_):
        credential = self._get(name)
        credential.revoked_at = timezone.now()
        credential.save(update_fields=["revoked_at"])
        record("client_key_revoked", "operator", actor_name(by), data={"reason_code": "revoke"})
        self.stdout.write(f"Revoked {name}.")

    def _list(self, **_):
        for c in ClientCredential.objects.order_by("name"):
            state = "revoked" if c.revoked_at else ("active" if c.is_active else "inactive")
            ips = ",".join(c.allowed_ips) or "any (nginx allow-list)"
            self.stdout.write(
                f"{c.name}\tprefix={c.key_prefix}\t{state}\tallowed_ips={ips}\tlast_used={c.last_used_at}"
            )

    @staticmethod
    def _get(name):
        try:
            return ClientCredential.objects.get(name=name)
        except ClientCredential.DoesNotExist:
            raise CommandError(f"no client named {name!r}") from None

    def _print_key(self, credential, token):
        self.stdout.write(f"Client: {credential.name}")
        self.stdout.write(f"Key (shown once, store it in the calling system's secret store):\n{token}")
