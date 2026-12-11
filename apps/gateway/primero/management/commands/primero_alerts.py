"""Evaluate the alert rules from outside the worker (System Design Document, section 14.4).

    manage.py primero_alerts            # once, e.g. from cron (the `scheduler` service runs the same rules)
    manage.py primero_alerts --loop     # every PRIMERO_ALERT_EVAL_SECONDS (default 60) until stopped

A dead worker cannot raise its own alert; this command can. Counts and codes only.
"""

import logging
import signal
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from primero.alerts import evaluate_backend

log = logging.getLogger("primero.alerts")


class Command(BaseCommand):
    help = "Evaluate alert rules, including worker absence and authentication-failure bursts."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Keep running, evaluating on the configured interval.")

    def handle(self, *args, loop=False, **opts):
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        interval = max(settings.PRIMERO["ALERT_EVAL_SECONDS"], 10)
        while True:
            # A loop outside the request cycle must drop a dead connection itself (a database restart).
            close_old_connections()
            try:
                result = evaluate_backend()
                self.stdout.write(", ".join(f"{k} {v}" for k, v in result.items()))
            except Exception as exc:  # a database blip must not end the scheduler
                log.error("alert evaluation failed (%s)", type(exc).__name__)
                if not loop:
                    raise
            if not loop or stop:
                return
            for _ in range(interval):
                if stop:
                    return
                time.sleep(1)
