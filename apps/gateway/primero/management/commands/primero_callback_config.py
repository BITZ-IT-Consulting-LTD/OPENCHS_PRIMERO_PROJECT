"""Configure the status callback of a client (System Design Document, section 6.4).

    manage.py primero_callback_config enable NAME URL   # sets the URL, prints a new signing secret once
    manage.py primero_callback_config rotate NAME       # new secret, printed once
    manage.py primero_callback_config disable NAME
    manage.py primero_callback_config show NAME         # never prints the secret
    manage.py primero_callback_config reencrypt         # after primero_rotate_keys: secrets use the newest key

The callback is off for every client until it is enabled here. The URL is checked against the
transport policy (https in production, no private addresses unless allow-listed).
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from primero.audit.writer import record
from primero.callbacks import transport
from primero.callbacks.client_secrets import generate_secret, reencrypt_secrets
from primero.management.actors import actor_name
from primero.models import ClientCredential


class Command(BaseCommand):
    help = "Enable, rotate, disable or show the status callback of a client."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        enable = sub.add_parser("enable", help="Set the callback URL and generate a signing secret.")
        enable.add_argument("name")
        enable.add_argument("url")
        enable.add_argument("--keep-secret", action="store_true", help="Keep the existing secret.")
        rotate, disable, show = (sub.add_parser(action) for action in ("rotate", "disable", "show"))
        for parser_ in (enable, rotate, disable, show):
            if parser_ is not enable:
                parser_.add_argument("name")
        reencrypt = sub.add_parser("reencrypt")
        for parser_ in (enable, rotate, disable, reencrypt):
            parser_.add_argument("--by", help="Who runs this (default: the operating-system user).")

    def handle(self, *args, action, **opts):
        getattr(self, f"_{action}")(**opts)

    @transaction.atomic
    def _enable(self, name, url, keep_secret=False, by=None, **_):
        client = self._get(name)
        try:
            transport.validate_url(url, transport.Policy.from_settings(settings.PRIMERO))
        except transport.UnsafeTarget as exc:
            raise CommandError(f"callback URL refused: {exc.code}") from None
        client.callback_url, client.callback_enabled = url, True
        secret = None
        if not (keep_secret and client.callback_secret_ciphertext):
            secret = generate_secret(client)
        client.save()
        record(
            "callback_enabled",
            "operator",
            actor_name(by),
            data={
                "client_name": client.name,
                "url_host": urlsplit(url).hostname or "",
                "reason_code": ("kept_secret" if secret is None else "new_secret"),
            },
        )
        self.stdout.write(f"Callback enabled for {client.name}.")
        self._print_secret(secret)

    @transaction.atomic
    def _rotate(self, name, by=None, **_):
        client = self._get(name)
        secret = generate_secret(client)
        client.save(update_fields=["callback_secret_ciphertext", "callback_secret_key_id"])
        record("callback_secret_rotated", "operator", actor_name(by), data={"client_name": client.name})
        self._print_secret(secret)

    @transaction.atomic
    def _disable(self, name, by=None, **_):
        client = self._get(name)
        client.callback_enabled = False
        client.save(update_fields=["callback_enabled"])
        record("callback_disabled", "operator", actor_name(by), data={"client_name": client.name})
        self.stdout.write(f"Callback disabled for {client.name}; pending notifications are dropped.")

    def _show(self, name, **_):
        client = self._get(name)
        state = "enabled" if client.callback_enabled else "off"
        secret = "set" if client.callback_secret_ciphertext else "not set"
        self.stdout.write(f"{client.name}\tcallback={state}\turl={client.callback_url or '-'}\tsecret={secret}")

    @transaction.atomic
    def _reencrypt(self, by=None, **_):
        count = reencrypt_secrets()
        record("callback_secrets_reencrypted", "operator", actor_name(by), data={"count": count})
        self.stdout.write(f"re-encrypted {count} callback secret(s)")

    @staticmethod
    def _get(name):
        try:
            return ClientCredential.objects.get(name=name)
        except ClientCredential.DoesNotExist:
            raise CommandError(f"no client named {name!r}") from None

    def _print_secret(self, secret):
        if secret:
            self.stdout.write(f"Signing secret (shown once, give it to the receiver):\n{secret}")
