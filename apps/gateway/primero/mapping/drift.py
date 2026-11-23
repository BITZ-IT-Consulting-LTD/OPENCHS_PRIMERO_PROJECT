"""Drift check (System Design Document, section 8.4.5).

Compares the approved mapping with the live Primero configuration: forms, lookups,
locations and the users this account may refer to. It never reads case data.

Errors block sending until a later check passes:
- a mapped target field does not exist in the module's case forms;
- an approved lookup row points at an ID Primero does not have, or its label changed
  (Lesotho relabelled stock IDs, so a changed label can mean a different meaning);
- an active service's recipient or service type is not known to Primero.

Warnings never block: unapproved rows with the same problems, options that cannot be
verified, and fields Primero marks required that the mapping does not fill.
"""

import logging
from dataclasses import asdict, dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from primero.alerts import raise_alert, resolve_alert
from primero.audit.writer import record
from primero.client.errors import PermanentError, PrimeroError
from primero.enums import ActorType
from primero.models import GatewayState, JobRun

from .config import MappingConfig
from .transforms import parse_transform

log = logging.getLogger("primero.drift")

STATE_KEY = "drift"
JOB_NAME = "drift_check"
ALERT_KEY = "config_drift"
LOOKUP_TRANSFORMS = ("lookup", "multi_lookup")
REQUIRED_BASIS_OPTIONS = ("consent", "vital_interests")
MAX_STORED_FINDINGS = 50
MAPPING_CHANGED_RECHECK_SECONDS = 60


@dataclass(frozen=True)
class Finding:
    code: str
    subject: str
    detail: str = ""


@dataclass
class DriftReport:
    errors: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)
    counts: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, blocking: bool, code: str, subject: str, detail: str = "") -> None:
        (self.errors if blocking else self.warnings).append(Finding(code, subject, detail))


def text(value) -> str:
    """Primero sends labels either as a string or as {locale: text}."""
    if isinstance(value, dict):
        return value.get("en") or next((v for v in value.values() if v), "")
    return value or ""


def _same_label(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _options(values) -> dict[str, str]:
    if isinstance(values, dict):  # {locale: [options]}
        values = values.get("en") or next(iter(values.values()), [])
    return {str(v["id"]): text(v.get("display_text")) for v in values or [] if isinstance(v, dict) and "id" in v}


class PrimeroSchema:
    """The case fields of one module and the options each select field offers."""

    def __init__(self, forms: list[dict], lookups: list[dict], locations: list[dict] | None, module_id: str):
        self.fields: dict[str, dict] = {}
        for form in forms:
            if form.get("parent_form", "case") != "case" or module_id not in (form.get("module_ids") or []):
                continue
            for item in form.get("fields") or []:
                self.fields.setdefault(
                    item["name"], {**item, "form": form.get("unique_id"), "nested": bool(form.get("is_nested"))}
                )
        self.lookups = {
            lookup["unique_id"]: _options(lookup.get("values") or lookup.get("lookup_values"))
            for lookup in lookups
            if lookup.get("unique_id")
        }
        self.locations = (
            None
            if locations is None
            else {
                str(loc["code"]): text(loc.get("name") or loc.get("placename")) for loc in locations if loc.get("code")
            }
        )

    def option_source(self, name: str) -> str:
        item = self.fields.get(name) or {}
        return "inline" if item.get("option_strings_text") else (item.get("option_strings_source") or "")

    def options(self, name: str) -> dict[str, str] | None:
        """Option ID -> label, or None when the options cannot be verified."""
        item = self.fields.get(name)
        if item is None:
            return None
        if item.get("option_strings_text"):
            return _options(item["option_strings_text"])
        source = item.get("option_strings_source") or ""
        if source.startswith("lookup "):
            return self.lookups.get(source.split(" ", 1)[1])
        if source == "Location":
            return self.locations
        return None

    def required_fields(self) -> set[str]:
        return {name for name, item in self.fields.items() if item.get("required") and not item["nested"]}


def check(cfg: MappingConfig, schema: PrimeroSchema, recipients: list[dict] | None) -> DriftReport:
    report = DriftReport()
    _check_targets(cfg, schema, report)
    _check_lookup_rows(cfg, schema, report)
    _check_consent_basis(cfg, schema, report)
    _check_services(cfg, schema, recipients, report)
    return report


def _mapped_targets(cfg: MappingConfig) -> set[str]:
    targets = {rule.target.split(".")[0] for rule in cfg.case_rules if rule.target}
    targets |= set(cfg.consent.values())
    if cfg.reference_target:
        targets.add(cfg.reference_target)
    return targets


def _check_targets(cfg, schema, report):
    targets = _mapped_targets(cfg)
    for target in sorted(targets):
        if target not in schema.fields:
            report.add(True, "field_missing", f"target {target}", f"not in the case forms of {cfg.module_id}")
    for name in sorted(schema.required_fields() - targets):
        report.add(
            False, "primero_required_unmapped", f"field {name}", "required in Primero; the mapping never fills it"
        )
    report.counts["fields_checked"] = len(targets)


def _check_lookup_rows(cfg, schema, report):
    rows_checked = 0
    for rule in cfg.case_rules:
        name, table = parse_transform(rule.transform)
        if name not in LOOKUP_TRANSFORMS or not rule.target or rule.target not in schema.fields:
            continue
        options = schema.options(rule.target)
        if options is None:
            source = schema.option_source(rule.target) or "none"
            report.add(False, "options_unverifiable", f"target {rule.target}", f"option source {source!r}")
            continue
        for source_value, row in cfg.lookups[table].items():
            rows_checked += 1
            subject = f"lookups/{table}/{source_value}"
            blocking = bool(row.get("approved"))
            primero_id = str(row.get("primero_id"))
            if primero_id not in options:
                report.add(blocking, "option_missing", subject, f"{primero_id!r} is not an option of {rule.target}")
            elif row.get("expected_label") and not _same_label(row["expected_label"], options[primero_id]):
                report.add(
                    blocking,
                    "label_changed",
                    subject,
                    f"{primero_id!r}: expected {row['expected_label']!r}, Primero shows {options[primero_id]!r}",
                )
    report.counts["lookup_rows_checked"] = rows_checked


def _check_consent_basis(cfg, schema, report):
    target = cfg.consent.get("basis_target")
    options = schema.options(target) if target in schema.fields else None
    if options is None:
        return
    for basis in REQUIRED_BASIS_OPTIONS:
        if basis not in options:
            report.add(True, "option_missing", f"consent/{target}", f"{basis!r} is not an option")


def _check_services(cfg, schema, recipients, report):
    service_types = schema.options("service_type")
    known_users = None if recipients is None else {r.get("user_name") for r in recipients}
    if known_users is None:
        report.add(False, "recipients_unverified", "services", "the refer-to user list could not be read")
    for code, service in cfg.services.items():
        blocking = bool(service["active"])
        subject = f"services/{code}"
        if service_types is not None and service.get("service_type") not in service_types:
            report.add(blocking, "option_missing", subject, f"service type {service.get('service_type')!r}")
        recipient = service.get("transitioned_to")
        if known_users is not None and recipient and recipient not in known_users:
            report.add(blocking, "recipient_missing", subject, f"{recipient!r} cannot receive referrals")
    report.counts["services_checked"] = len(cfg.services)


# -- running the check -------------------------------------------------------------


def fetch_schema(client, module_id: str) -> tuple[PrimeroSchema, list[dict] | None]:
    """Read the configuration endpoints. Optional reads that are refused become 'unverified'."""
    forms = client.get_forms()
    lookups = client.get_lookups()
    locations = _optional(client.get_locations)
    recipients = _optional(client.get_referral_recipients)
    return PrimeroSchema(forms, lookups, locations, module_id), recipients


def _optional(read):
    try:
        return read()
    except PermanentError:  # 403/404: this account or version does not offer it
        return None


def run_check(client, cfg: MappingConfig, actor: str) -> DriftReport:
    """Fetch, compare and record the result. Raises PrimeroError if Primero cannot be read."""
    schema, recipients = fetch_schema(client, cfg.module_id)
    report = check(cfg, schema, recipients)
    save_result(report, cfg, actor)
    return report


def save_result(report: DriftReport, cfg: MappingConfig, actor: str) -> None:
    previous = last_result()
    GatewayState.objects.update_or_create(
        key=STATE_KEY,
        defaults={
            "value": {
                "ok": report.ok,
                "checked_at": timezone.now().isoformat(),
                "mapping_version": cfg.version,
                "mapping_hash": cfg.hash,
                "counts": report.counts,
                "errors": [asdict(f) for f in report.errors[:MAX_STORED_FINDINGS]],
                "warnings": [asdict(f) for f in report.warnings[:MAX_STORED_FINDINGS]],
            }
        },
    )
    audit = {"count": len(report.errors), "mapping_version": cfg.version, "mapping_hash": cfg.hash}
    if not report.ok:
        raise_alert("config_drift", ALERT_KEY)
        record("config_drift", ActorType.SYSTEM, actor, data=audit)
        log.warning("drift check: %d blocking finding(s); sending paused", len(report.errors))
        return
    resolve_alert(ALERT_KEY)
    if previous and not previous.get("ok"):
        record("config_loaded", ActorType.SYSTEM, actor, data={**audit, "reason_code": "drift_cleared"})
    log.info("drift check passed (%d warning(s))", len(report.warnings))


def last_result() -> dict | None:
    return GatewayState.objects.filter(key=STATE_KEY).values_list("value", flat=True).first()


def sending_blocked() -> bool:
    """True while the latest completed check found blocking drift."""
    result = last_result()
    return bool(result) and not result.get("ok")


def run_if_due(client, cfg: MappingConfig, actor: str) -> DriftReport | None:
    """Worker job: run every PRIMERO_DRIFT_CHECK_MINUTES, and soon after the mapping changes.

    Only one worker runs it: the job row is claimed with a conditional update.
    """
    minutes = settings.PRIMERO["DRIFT_CHECK_MINUTES"]
    if minutes <= 0:
        return None
    now = timezone.now()
    previous = last_result()
    mapping_changed = previous is not None and previous.get("mapping_hash") != cfg.hash
    wait = timedelta(seconds=MAPPING_CHANGED_RECHECK_SECONDS) if mapping_changed else timedelta(minutes=minutes)
    JobRun.objects.get_or_create(job_name=JOB_NAME)
    claimed = (
        JobRun.objects.filter(job_name=JOB_NAME)
        .filter(Q(last_started_at__isnull=True) | Q(last_started_at__lte=now - wait))
        .update(last_started_at=now)
    )
    if not claimed:
        return None
    try:
        report = run_check(client, cfg, actor)
        outcome = "passed" if report.ok else f"{len(report.errors)} blocking finding(s)"
    except PrimeroError as exc:  # unreachable or refused: keep the previous result, try again next time
        report, outcome = None, f"not run: {exc.error_class}"
        log.warning("drift check could not run (%s)", exc.error_class)
    JobRun.objects.filter(job_name=JOB_NAME).update(last_finished_at=timezone.now(), last_result=outcome)
    return report
