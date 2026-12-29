"""`manage.py primero_worker`: run the delivery worker loop."""

from django.core.management.base import BaseCommand

from primero.worker.loop import Worker


class Command(BaseCommand):
    help = "Run the Primero delivery worker."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run one iteration and exit (tests).")

    def handle(self, *args, **opts):
        Worker().run(once=opts["once"])
