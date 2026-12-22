"""`manage.py primero_refset`: list, upload or fetch source reference trees and schedule their refresh."""

from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_slug
from django.db import transaction

from primero.alerts import resolve_alert
from primero.audit.writer import record
from primero.management.actors import actor_name
from primero.models import ClientCredential, ReferenceConnection, ReferenceSet
from primero.services.openchs_reference import fetch_tree, reference_settings
from primero.services.reference_sets import LIMIT, ReferenceError, parse_rows, save_version


class Command(BaseCommand):
    help = "List, upload or fetch source reference trees and manage scheduled refreshes."

    def add_arguments(self, parser):
        commands = parser.add_subparsers(dest="action", required=True)
        commands.add_parser("list")
        for action in ("upload", "fetch", "configure", "disable"):
            sub = commands.add_parser(action)
            sub.add_argument("--source", required=True, help="Source credential name")
            sub.add_argument("--name", required=True)
            if action == "upload":
                sub.add_argument("--file", required=True)
            if action in ("fetch", "configure"):
                sub.add_argument("--root", required=True)
            if action == "configure":
                sub.add_argument("--base-url", required=True)
                sub.add_argument("--secret-env", required=True)
                sub.add_argument("--refresh-minutes", type=int, default=1440)
            if action in ("configure", "disable"):
                sub.add_argument("--by")

    def handle(self, action, **options):
        if action == "list":
            for ref in ReferenceSet.objects.select_related("source").order_by("source__name", "name", "version"):
                self.stdout.write(str(ref))
            return
        try:
            source = ClientCredential.objects.get(name=options["source"])
            if action in ("configure", "disable"):
                self.update_connection(action, source, options)
                return
            if action == "fetch":
                configured = ReferenceConnection.objects.filter(
                    source=source, name=options["name"], enabled=True
                ).first()
                rows = fetch_tree(source.pk, options["root"], configured=configured)
            else:
                path = Path(options["file"])
                with path.open("rb") as stream:
                    rows = parse_rows(stream.read(LIMIT + 1), path.suffix.lower()[1:])
            ref = save_version(source.pk, options["name"], rows, "fetched" if action == "fetch" else "uploaded")
        except ClientCredential.DoesNotExist:
            raise CommandError("Unknown source.") from None
        except OSError:
            raise CommandError("Could not read the reference file.") from None
        except ReferenceError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(f"{ref}: {len(rows)} codes, {ref.digest}")

    def update_connection(self, action, source, options):
        name = options["name"]
        try:
            validate_slug(name)
            if len(name) > 80:
                raise ValidationError("Invalid name.")
        except ValidationError:
            raise CommandError("Invalid reference set name.") from None
        connections = ReferenceConnection.objects.filter(source=source, name=name)
        if action == "configure":
            base = reference_settings(
                options["base_url"], options["root"], options["secret_env"], options["refresh_minutes"]
            )
        with transaction.atomic():
            if action == "configure":
                current = connections.select_for_update().first()
                if current and current.auth_config:
                    raise CommandError("Use a connection proposal to change an approved reference connection.")
                connection, _ = connections.update_or_create(
                    defaults={
                        "base_url": base,
                        "root": options["root"],
                        "roots": [options["root"]],
                        "secret_env": options["secret_env"],
                        "refresh_minutes": options["refresh_minutes"],
                        "enabled": True,
                    },
                    source=source,
                    name=name,
                )
            else:
                connection = connections.select_for_update().first()
                if connection is None:
                    raise CommandError("Unknown reference connection.")
                connection.enabled = False
                connection.save(update_fields=["enabled"])
                resolve_alert(f"reference_drift:{connection.pk}")
                resolve_alert(f"reference_configuration:{connection.pk}")
            record(
                "reference_connection",
                "operator",
                actor_name(options.get("by")),
                data={"client_name": source.name, "reason_code": action},
            )
        self.stdout.write(f"{source.name}/{name}: {action}d")
