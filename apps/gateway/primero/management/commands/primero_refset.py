from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from primero.models import ClientCredential, ReferenceSet
from primero.services.openchs_reference import fetch_tree
from primero.services.reference_sets import LIMIT, ReferenceError, parse_rows, save_version


class Command(BaseCommand):
    help = "List, upload or fetch versioned source reference trees."

    def add_arguments(self, parser):
        commands = parser.add_subparsers(dest="action", required=True)
        commands.add_parser("list")
        for action in ("upload", "fetch"):
            sub = commands.add_parser(action)
            sub.add_argument("--source", required=True, help="Source credential name")
            sub.add_argument("--name", required=True)
            sub.add_argument("--file" if action == "upload" else "--root", required=True)

    def handle(self, action, **options):
        if action == "list":
            for ref in ReferenceSet.objects.select_related("source").order_by("source__name", "name", "version"):
                self.stdout.write(str(ref))
            return
        try:
            source = ClientCredential.objects.get(name=options["source"])
            if action == "fetch":
                rows = fetch_tree(source.pk, options["root"])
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
