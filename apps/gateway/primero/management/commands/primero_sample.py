"""`manage.py primero_sample`: validate a local Create Referral sample; optionally deliver it to a mock.

Samples are read only from git-ignored files under `data/`, so case-like test data never
reaches the public repository.
"""

import json
import subprocess
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from primero.connectors import connector_for
from primero.connectors.base import NeedsAction
from primero.connectors.errors import ConnectorError
from primero.connectors.primero.client.api import case_create_body, referral_create_body
from primero.enums import OperationType, Step
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.mapping.engine import resolve_path
from primero.models import MappingDraft, Route
from primero.services.connection_config import configured_destination
from primero.services.envelope import wire_profile
from primero.services.sample_delivery import MOCK_PRIMERO_PREFIX, deliver_sample
from primero.services.submission import prepare_create
from primero.services.workbench import prepared, rest_schema
from primero.services.workbench_samples import SampleEnvelopeError, parse_sample

PREVIEW_REF = "LSR-SAMPLE-000001"


def values_allowed(path):
    base = Path(settings.BASE_DIR).resolve()
    try:
        relative = path.relative_to(base)
        if len(relative.parts) < 2 or relative.parts[0] != "data":
            return False
        result = subprocess.run(
            ["git", "check-ignore", "--quiet", "--", relative.as_posix()],
            cwd=base,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def is_mock(route):
    if not settings.PRIMERO["MOCK_ENABLED"]:
        return False
    kind = route.destination.connector_type
    origin = settings.PRIMERO["BASE_URL"] if route.legacy else route.destination.connection.get("base_url", "")
    try:
        url = urlsplit(origin)
    except ValueError:
        return False
    host = url.hostname or ""
    if kind == "primero":
        return url.path.rstrip("/") == MOCK_PRIMERO_PREFIX and host in {
            "localhost",
            "127.0.0.1",
            "::1",
            "backend",
            "mock-primero",
        }
    return kind == "rest" and (host in {"localhost", "127.0.0.1", "::1", "mock-rest"} or host.endswith(".test"))


def report_issues(issues, raw, reveal):
    if not reveal or not isinstance(raw, dict):
        return issues
    canonical = (
        {
            "referral": {**raw.get("referral", {})},
            "case": {**raw.get("case", {})},
        }
        if isinstance(raw.get("referral"), dict) and isinstance(raw.get("case"), dict)
        else raw
    )
    for section, alias, field in (
        ("referral", "source_record_id", "openchs_referral_id"),
        ("case", "source_case_id", "id"),
    ):
        if isinstance(values := canonical.get(section), dict) and alias in values:
            values.setdefault(field, values[alias])
    return [
        {
            **issue,
            "value": resolve_path(canonical, issue["path"])
            if issue["path"] not in {"referral.source_record_id", "case.source_case_id"}
            else raw[issue["path"].split(".")[0]].get(issue["path"].split(".")[1]),
        }
        for issue in issues
    ]


def describe_body(body, step):
    if not isinstance(body, dict):
        return
    if step in (Step.CREATE_CASE, Step.REFER):
        yield from ({"path": f"{step}.data.{name}", "code": "mapped"} for name in body["data"])
    else:
        yield from ({"path": f"{step}.{name}", "code": "mapped"} for name in body)


class Command(BaseCommand):
    help = "Validate a local JSON Create Referral sample and optionally deliver it to an in-process mock."

    def add_arguments(self, parser):
        parser.add_argument("--route", required=True)
        parser.add_argument("--file", type=Path, required=True)
        parser.add_argument("--source", help="Source name when a route code is shared.")
        parser.add_argument("--draft", type=int, help="Mapping workbench draft ID.")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--deliver-to-mock", action="store_true")
        mode.add_argument("--allow-real-dry-run", action="store_true")

    def handle(self, *args, **options):
        routes = Route.objects.select_related("source", "destination").filter(
            code=options["route"],
            enabled=True,
            destination__enabled=True,
            destination__environment=settings.PRIMERO["ENVIRONMENT"],
            source__is_active=True,
            source__revoked_at__isnull=True,
        )
        if options["source"]:
            routes = routes.filter(source__name=options["source"])
        matches = list(routes[:2])
        if len(matches) != 1:
            raise CommandError("Choose one enabled route. Supply --source if its code is shared.")
        route = matches[0]
        if not route.legacy and OperationType.CREATE_REFERRAL not in route.operation_types:
            raise CommandError("This route does not accept Create Referral.")
        if not (is_mock(route) or options["allow_real_dry_run"]):
            raise CommandError("This destination is not a local mock. Use --allow-real-dry-run for an offline preview.")
        try:
            path = options["file"].resolve(strict=True)
            with path.open("rb") as sample:
                raw = sample.read(settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1)
        except (OSError, RuntimeError, ValueError):
            raise CommandError("Could not read the sample file.") from None
        reveal = values_allowed(path)
        try:
            self.preview(route, options, raw, reveal)
        except SampleEnvelopeError as exc:
            self.output({}, report_issues(exc.issues, exc.payload, reveal), reveal)
            raise CommandError("Sample validation failed.") from None
        except (MappingConfigError, ValidationError, ValueError, OSError, MappingDraft.DoesNotExist):
            raise CommandError("Check the approved route, mapping and JSON sample.") from None

    def preview(self, route, options, raw, reveal):
        profile = wire_profile(route)
        kind = route.destination.connector_type
        if kind == "primero" and not profile.consent_required:
            raise CommandError("Primero routes require consent.")
        if options["draft"]:
            draft = MappingDraft.objects.get(pk=options["draft"], route=None if route.legacy else route)
            mapping = prepared(draft)[0]
        elif route.legacy:
            pointer = activation.active_pointer()
            if not pointer:
                raise CommandError("Activate the legacy mapping or choose a draft.")
            mapping = activation.load_snapshot(pointer["hash"])
        else:
            mapping = activation.active_mapping(route.pk)
        original, body = parse_sample(raw, "create", source_routing=not route.legacy, profile=route.envelope_profile)
        if body["referral"]["service_code"] != route.code:
            self.output({}, [{"path": "referral.service_code", "code": "route_mismatch"}], reveal)
            raise CommandError("Sample validation failed.")
        config = configured_destination(route.destination) if kind == "rest" else None
        route_key = None if route.legacy else str(route.pk)
        connector = connector_for(kind, route_key=route_key, **({"config": config} if config else {}))
        source_record = unicodedata.normalize("NFC", body["referral"]["openchs_referral_id"])
        remote = connector.remote_id(route.source.name, source_record)
        result = prepare_create(body, mapping, PREVIEW_REF, route=route)
        payload = result.payload_bundle
        issues = [issue.as_dict() for issue in result.issues]
        schema = rest_schema(route)
        if kind == "rest":
            data = payload["body"]
            if schema:
                issues.extend(
                    {"path": f"destination.{key}", "code": code} for key, code in schema.issues("create", data)
                )
            if config.id_field in (mapping.never_send | mapping.protected_targets):
                issues.append({"path": "destination.id_field", "code": "protected_rest_field"})
            bodies = {Step.SEND: connector.create_body(data, remote)}
        else:
            bodies = {
                Step.CREATE_CASE: case_create_body(remote, payload["case"]["data"]),
                Step.REFER: referral_create_body(payload["referral"]["data"]) if payload["referral"]["data"] else None,
                Step.FETCH_DISPLAY_ID: None,
            }
        outcome = None
        if not issues and options["deliver_to_mock"]:
            try:
                delivered = deliver_sample(kind, route_key, config, mapping, remote, PREVIEW_REF, payload)
            except (ConnectorError, NeedsAction):
                delivered = False
            outcome = "delivered" if delivered else "failed"
        self.output(bodies, report_issues(issues, original, reveal), reveal, outcome)
        if issues or outcome == "failed":
            raise CommandError("Sample validation or mock delivery failed.")

    def output(self, bodies, issues, reveal, outcome=None):
        if not reveal:
            bodies = [entry for step, body in bodies.items() for entry in describe_body(body, step)]
        report = {"bodies" if reveal else "paths": bodies, "issues": issues}
        if outcome is not None:
            report["mock_delivery"] = outcome
        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=True, default=str))
