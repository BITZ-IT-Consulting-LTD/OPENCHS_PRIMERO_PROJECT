"""Pre-go-live readiness check, read-only (System Design Document, sections 12 and 13).

    manage.py primero_readiness            # one line per check: OK or FAIL and the reason
    manage.py primero_readiness --json     # the same as JSON, for a script

Checks: database and migrations, required settings and the names of the secret variables they refer to,
payload keys, an active mapping and the drift check, Primero reachable and authenticated (one read-only
GET of the form list; the mock when mock mode is on), an active OPENCHS client credential and the operator
permission groups. It changes nothing: it records no drift result, opens no alert and writes no audit
event. Only names and states are printed, never a value. Exit status 1 when any check fails.
"""

import json as jsonlib
from collections.abc import Callable

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from primero.admin import OPERATOR_GROUP, VIEWER_GROUP
from primero.connectors.auth import env_status
from primero.connectors.errors import ConnectorError
from primero.connectors.primero.client.api import PrimeroClient
from primero.connectors.primero.connector import PrimeroConnector
from primero.crypto.payload import cipher
from primero.identifiers import uuid_namespace
from primero.mapping.config import get_mapping, mapping_ready
from primero.models import ClientCredential

Result = tuple[bool, str]


def check_database() -> Result:
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        executor = MigrationExecutor(connection)
        pending = executor.migration_plan(executor.loader.graph.leaf_nodes())
    except Exception as exc:
        return False, f"database not reachable ({type(exc).__name__})"
    if pending:
        return False, f"{len(pending)} migration(s) not applied; run manage.py migrate"
    return True, "reachable, migrations applied"


def check_settings() -> Result:
    """Required settings are present (by name); the environment variables they point to are set."""
    cfg = settings.PRIMERO
    missing = [
        f"PRIMERO_{name}"
        for name in ("BASE_URL", "UUID_NAMESPACE", "PAYLOAD_KEYS", "MAPPING_FILE")
        if not cfg.get(name)
    ]
    mode = (cfg.get("AUTH_MODE") or "basic").lower()
    if mode in ("basic", "session"):
        missing += [f"PRIMERO_{name}" for name in ("USERNAME", "PASSWORD") if not cfg.get(name)]
    elif mode == "idp":
        has_client = all(cfg.get(n) for n in ("IDP_TOKEN_URL", "IDP_CLIENT_ID", "IDP_CLIENT_SECRET"))
        if not (cfg.get("BEARER_TOKEN") or has_client):
            missing.append("PRIMERO_BEARER_TOKEN (or the PRIMERO_IDP_* client settings)")
    else:
        missing.append("PRIMERO_AUTH_MODE (basic, session or idp)")
    unset_env = [
        name for name, state in env_status(cfg.get(n) for n in ("CLIENT_CERT_ENV", "CLIENT_KEY_ENV")) if state != "set"
    ]
    if not settings.SECRET_KEY:
        missing.append("SECRET_KEY")
    problems = [f"{name} is not set" for name in missing]
    problems += [f"environment variable {name} is not set" for name in unset_env]
    return (False, "; ".join(problems)) if problems else (True, f"auth mode {mode}; required settings present")


def check_keys() -> Result:
    try:
        keys = cipher()
        uuid_namespace()
    except (ImproperlyConfigured, ValueError) as exc:
        return False, f"payload keys or UUID namespace invalid ({type(exc).__name__})"
    return True, f"payload encryption configured (current key id {keys.current_key_id})"


def check_mapping() -> Result:
    ok, error = mapping_ready()
    if not ok:
        return False, f"no valid active mapping: {error}"
    cfg = get_mapping()
    active = len(cfg.active_services())
    if not active:
        return False, f"mapping {cfg.version} is valid but has no active service"
    return True, f"mapping {cfg.version} active with {active} active service(s)"


def check_primero_and_drift() -> tuple[Result, Result]:
    """One read-only pass: authenticated GETs of forms and lookups, then the drift comparison (not recorded)."""
    mapping_ok, _ = mapping_ready()
    try:
        connector = PrimeroConnector(PrimeroClient.from_settings())
        report = connector.check_drift(get_mapping()) if mapping_ok else None
        if report is None:
            connector.client.get_forms()
    except ConnectorError as exc:
        reached = (False, f"Primero not reachable or not authenticated: {type(exc).__name__} ({exc.error_class})")
        return reached, (False, "not run: Primero could not be read")
    except Exception as exc:  # configuration problems: class only, never the message
        return (False, f"Primero client cannot be built or used ({type(exc).__name__})"), (False, "not run")
    where = " (the built-in mock)" if settings.PRIMERO["MOCK_ENABLED"] else ""
    reached = (True, f"reachable and authenticated{where} (read-only GET)")
    if report is None:
        return reached, (False, "not run: no valid mapping")
    if report.ok:
        return reached, (True, f"passed ({len(report.warnings)} warning(s))")
    return reached, (False, f"blocking findings: {len(report.errors)}; see the status page")


def check_client() -> Result:
    count = ClientCredential.objects.filter(is_active=True, revoked_at__isnull=True).count()
    if not count:
        return False, "no active OPENCHS client credential; run manage.py primero_client_key"
    return True, f"{count} active client credential(s)"


def check_groups() -> Result:
    from django.contrib.auth.models import Group

    present = set(Group.objects.filter(name__in=(OPERATOR_GROUP, VIEWER_GROUP)).values_list("name", flat=True))
    absent = [name for name in (OPERATOR_GROUP, VIEWER_GROUP) if name not in present]
    if absent:
        return False, f"permission group(s) missing: {', '.join(absent)}; run manage.py migrate"
    return True, "operator and viewer groups exist"


class Command(BaseCommand):
    help = "Read-only readiness check before go-live: one OK/FAIL line per check, exit status 1 on any FAIL."

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="Print the result as JSON.")

    def handle(self, *args, json=False, **opts):
        results: list[tuple[str, Result]] = []
        db = check_database()
        results.append(("database", db))
        if db[0]:
            results.append(("settings", check_settings()))
            results.append(("payload_keys", check_keys()))
            results.append(("mapping", check_mapping()))
            reached, drift = check_primero_and_drift()
            results.append(("primero", reached))
            results.append(("drift", drift))
            results.append(("client_credential", self._guard(check_client)))
            results.append(("permission_groups", self._guard(check_groups)))
        else:
            results.append(("settings", check_settings()))
            results.append(("payload_keys", check_keys()))
        failed = [name for name, (ok, _) in results if not ok]
        self._print(results, failed, as_json=json)
        if failed:
            raise CommandError(f"not ready: {', '.join(failed)}")

    @staticmethod
    def _guard(check: Callable[[], Result]) -> Result:
        try:
            return check()
        except Exception as exc:
            return False, f"check could not run ({type(exc).__name__})"

    def _print(self, results, failed, *, as_json: bool) -> None:
        if as_json:
            payload = {
                "ready": not failed,
                "checks": [{"name": name, "ok": ok, "detail": detail} for name, (ok, detail) in results],
            }
            self.stdout.write(jsonlib.dumps(payload, indent=2))
            return
        for name, (ok, detail) in results:
            self.stdout.write(f"{'OK  ' if ok else 'FAIL'} {name}: {detail}")
