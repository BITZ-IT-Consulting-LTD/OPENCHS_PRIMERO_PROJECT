"""Send the status callbacks of the outbox (System Design Document, section 6.4).

    manage.py primero_callbacks            # send what is due, once
    manage.py primero_callbacks --loop     # every PRIMERO_CALLBACK_POLL_SECONDS until stopped

Runs as its own service, so a slow or unreachable OPENCHS receiver never delays delivery to Primero.
Counts and codes only in the output.
"""

import logging
import signal
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from primero.callbacks.sender import run_once

log = logging.getLogger("primero.callbacks")


class Command(BaseCommand):
    help = "Send due status callbacks to OPENCHS."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Keep running on the configured interval.")

    def handle(self, *args, loop=False, **opts):
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        interval = max(settings.PRIMERO["CALLBACK_POLL_SECONDS"], 1)
        while True:
            try:
                counts = run_once()
                self.stdout.write(", ".join(f"{k} {v}" for k, v in counts.items()))
            except Exception as exc:  # a database blip must not end the sender
                log.error("callback run failed (%s)", type(exc).__name__)
                if not loop:
                    raise
            if not loop or stop:
                return
            for _ in range(interval):
                if stop:
                    return
                time.sleep(1)
