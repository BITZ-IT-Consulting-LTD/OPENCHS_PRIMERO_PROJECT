"""Alert people when the gateway itself is down (System Design Document, section 14.4).

    manage.py primero_watchdog                     # once; run it every minute from cron
    manage.py primero_watchdog --url https://gateway.example.org/api/primero/v1/health

A dead gateway cannot raise its own alert, so run this on ANOTHER machine (or from the scheduler host
when the gateway runs elsewhere). It calls the health endpoint (PRIMERO_WATCHDOG_HEALTH_URL) and treats
an unreachable host, a non-200 answer or a stale worker heartbeat as "down". After `--failures` checks in
a row it sends one "gateway_down" alert to the configured recipients (PRIMERO_ALERT_EMAILS and
PRIMERO_ALERT_WEBHOOK_URL), repeats it every PRIMERO_ALERT_RENOTIFY_MINUTES, and sends "resolved" when the
gateway answers healthy again. Quiet while healthy. The state lives in a small JSON file (`--state-file`),
not in the gateway database, so the watchdog works while the database is down. Messages hold the alert
kind, a reason code, times and the environment name only; never case data.

Exit status: 0 healthy, 1 down. Detail (the worker state) is only returned to the internal network or to a
client key: set PRIMERO_WATCHDOG_KEY_ENV to the name of the environment variable that holds one.
"""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from primero import notify

log = logging.getLogger("primero.watchdog")

KIND = "gateway_down"
KEY = "gateway_down"


def check_health(url: str, timeout: float, key: str = "") -> str | None:
    """Call the health endpoint. Returns None when healthy, else a short reason code (never a message)."""
    headers = {"User-Agent": notify.USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
    except requests.Timeout:
        return "timeout"
    except requests.RequestException as exc:
        return f"unreachable_{type(exc).__name__}"
    try:
        body = response.json()
    except ValueError:
        body = {}
    checks = body.get("checks") if isinstance(body, dict) else None
    checks = checks if isinstance(checks, dict) else {}
    if checks.get("database") == "unavailable":
        return "database_unavailable"
    if checks.get("worker") == "stale":
        return "worker_stale"
    if response.status_code != 200:
        return f"http_{response.status_code}"
    if isinstance(body, dict) and body.get("status") not in (None, "ok"):
        return "not_ready"
    return None


def _load(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def _message(event: str, state: dict, reason: str, now: datetime) -> dict:
    return {
        "event": event,
        "kind": KIND,
        "dedup_key": KEY,
        "reason": reason,
        "occurrences": int(state.get("failures", 1)),
        "opened_at": state["since"],
        "resolved_at": now.isoformat() if event == "resolved" else None,
        "environment": notify.environment_name(),
        "admin_url": notify.admin_link(),
    }


class Command(BaseCommand):
    help = "Alert the approved recipients when the gateway health check fails; run from cron on another machine."

    def add_arguments(self, parser):
        parser.add_argument("--url", default="", help="Health endpoint (default PRIMERO_WATCHDOG_HEALTH_URL).")
        parser.add_argument("--failures", type=int, default=2, help="Failed checks in a row before alerting (2).")
        parser.add_argument(
            "--state-file",
            default=str(Path(tempfile.gettempdir()) / "primero_watchdog_state.json"),
            help="Where the watchdog remembers an open alert between runs.",
        )

    def handle(self, *args, url="", failures=2, state_file="", **opts):
        cfg = settings.PRIMERO
        url = url or cfg["WATCHDOG_HEALTH_URL"]
        if not url:
            raise CommandError("Set PRIMERO_WATCHDOG_HEALTH_URL or pass --url.")
        key = os.environ.get(cfg["WATCHDOG_KEY_ENV"], "") if cfg["WATCHDOG_KEY_ENV"] else ""
        path = Path(state_file)
        state = _load(path)
        now = timezone.now()
        reason = check_health(url, cfg["WATCHDOG_TIMEOUT"], key)
        if reason is None:
            self._healthy(path, state, now)
            self.stdout.write("gateway healthy")
            return
        self._down(path, state, reason, now, max(failures, 1), cfg["ALERT_RENOTIFY_MINUTES"])
        raise CommandError(f"gateway down: {reason}")

    def _healthy(self, path: Path, state: dict, now: datetime) -> None:
        if not state:
            return
        if state.get("notified_at") and cfg_resolved():
            notify.deliver(_message("resolved", state, state.get("reason", ""), now), KIND)
            log.info("gateway recovered")
        _save(path, {})

    def _down(self, path: Path, state: dict, reason: str, now: datetime, needed: int, renotify: int) -> None:
        state.setdefault("since", now.isoformat())
        state["failures"] = int(state.get("failures", 0)) + 1
        state["reason"] = reason
        last = state.get("notified_at")
        due = state["failures"] >= needed and (
            not last or now - datetime.fromisoformat(last) >= timedelta(minutes=renotify)
        )
        if due and notify.channels_configured():
            if notify.deliver(_message("opened", state, reason, now), KIND):
                state["notified_at"] = now.isoformat()
        elif due:
            log.warning("gateway down (%s) but no alert recipients are configured", reason)
        _save(path, state)


def cfg_resolved() -> bool:
    """Whether recovery is announced (PRIMERO_ALERT_NOTIFY_RESOLVED)."""
    return bool(settings.PRIMERO["ALERT_NOTIFY_RESOLVED"])
