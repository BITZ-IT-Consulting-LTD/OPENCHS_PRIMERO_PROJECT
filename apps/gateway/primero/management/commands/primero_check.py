"""`manage.py primero_check`: readiness check, optionally with audit-chain and drift checks."""

import json

from django.core.management.base import BaseCommand, CommandError

from primero.audit.verify import verify_and_alert
from primero.connectors import connector_for
from primero.connectors.errors import ConnectorError
from primero.health import health_status
from primero.management.actors import actor_name
from primero.mapping import drift
from primero.mapping.config import get_mapping, mapping_ready


class Command(BaseCommand):
    help = (
        "Readiness check: database, worker, circuit, Primero settings, mapping file; "
        "optionally the audit chain and the mapping against live Primero (drift)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--audit", action="store_true", help="Also verify the audit hash chain.")
        parser.add_argument(
            "--drift", action="store_true", help="Also log in to Primero and compare the mapping with its forms."
        )
        parser.add_argument("--all", action="store_true", help="Same as --audit --drift.")

    def handle(self, *args, **opts):
        ready, checks = health_status()
        mapping_ok, mapping_error = mapping_ready()
        if mapping_ok:
            checks["mapping_version"] = get_mapping().version
        else:
            checks["mapping_error"] = mapping_error
        if opts["audit"] or opts["all"]:
            report = verify_and_alert()
            checks["audit_chain"] = "ok" if report.ok else f"broken at event {report.first_broken_id}: {report.reason}"
            checks["audit_events_checked"] = report.events_checked
            ready = ready and report.ok
        if (opts["drift"] or opts["all"]) and mapping_ok:
            ready = self._drift(checks) and ready
        self.stdout.write(json.dumps(checks, indent=2))
        if not ready:
            raise CommandError("not ready")

    def _drift(self, checks: dict) -> bool:
        try:
            report = drift.run_check(connector_for(), get_mapping(), actor=actor_name(None))
        except ConnectorError as exc:
            checks["drift"] = f"not run: {type(exc).__name__} ({exc.error_class})"
            return False
        checks["drift"] = "ok" if report.ok else "blocked"
        checks["drift_counts"] = report.counts
        checks["drift_errors"] = [f"{f.code}: {f.subject} ({f.detail})" for f in report.errors]
        checks["drift_warnings"] = [f"{f.code}: {f.subject} ({f.detail})" for f in report.warnings]
        return report.ok
