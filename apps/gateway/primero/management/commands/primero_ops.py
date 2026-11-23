"""Bulk operator actions (System Design Document, sections 8.10, 10.7, 16.5).

    primero_ops retry --status failed --reason primero_recovered [--since ISO] [--dry-run]
    primero_ops retry --status needs_action --code forbidden --reason credentials_fixed
    primero_ops revalidate --reason config_fixed [--dry-run]
    primero_ops verify-since 2026-01-01T00:00:00Z [--dry-run]

Every change goes through the same service functions as the admin (reason code from the
fixed list, audit event as the operator, safety checks), one operation at a time in
`seq` order. Output lists operation IDs and referral references only, never content.
"""

from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from primero.client import PrimeroClient
from primero.client.errors import PrimeroError
from primero.enums import OperationStatus
from primero.mapping.config import MappingConfigError, get_mapping
from primero.models import Operation
from primero.services import operator_actions as ops
from primero.services import verification


def _when(text: str) -> datetime:
    value = parse_datetime(text)
    if value is None:
        raise CommandError(f"Not an ISO 8601 date and time: {text!r}")
    return timezone.make_aware(value) if timezone.is_naive(value) else value


class Command(BaseCommand):
    help = "Bulk retry, re-validate and post-incident verification for operations."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        def common(p, reasons, with_reason=True):
            if with_reason:
                p.add_argument("--reason", required=True, choices=[str(r) for r in reasons])
            p.add_argument("--actor", default="cli", help="Name recorded in the audit trail (default: cli).")
            p.add_argument("--dry-run", action="store_true", help="Check and report; change nothing.")

        retry = sub.add_parser("retry", help="Re-queue failed or needs_action operations.")
        retry.add_argument("--status", required=True, choices=["failed", "needs_action"])
        retry.add_argument("--code", choices=[str(c) for c in ops.RETRYABLE_CODES], help="needs_action code.")
        retry.add_argument("--since", type=_when, help="Only operations last updated at or after this time.")
        common(retry, ops.RETRY_REASONS)

        reval = sub.add_parser("revalidate", help="Re-check Needs Action operations after a mapping fix.")
        reval.add_argument("--code", choices=[str(c) for c in ops.REVALIDATE_CODES])
        common(reval, ops.REVALIDATE_REASONS)

        verify = sub.add_parser("verify-since", help="Check delivered cases still exist in Primero (read-only).")
        verify.add_argument("since", type=_when, help="ISO 8601 date and time.")
        common(verify, (), with_reason=False)

    def handle(self, *args, **opts):
        action = opts["action"]
        if action == "retry":
            self._retry(opts)
        elif action == "revalidate":
            self._revalidate(opts)
        else:
            self._verify(opts)

    # -- helpers ---------------------------------------------------------------------

    def _apply(self, queryset, fn, opts) -> None:
        done, refused = 0, 0
        mode = "would re-queue" if opts["dry_run"] else "re-queued"
        for op in queryset.select_related("referral").order_by("seq"):
            label = f"{op.referral.referral_ref} {op.pk}"
            try:
                fn(op.pk)
            except ops.OperatorActionError as exc:
                refused += 1
                self.stdout.write(f"refused  {label}: {exc}")
            else:
                done += 1
                self.stdout.write(f"{mode}  {label}")
        self.stdout.write(f"{done} {mode}, {refused} refused")

    def _retry(self, opts):
        if opts["status"] == OperationStatus.NEEDS_ACTION and not opts["code"]:
            raise CommandError("--code is required with --status needs_action")
        if opts["status"] == OperationStatus.FAILED and opts["code"]:
            raise CommandError("--code applies to needs_action only")
        qs = Operation.objects.filter(status=opts["status"])
        if opts["code"]:
            qs = qs.filter(needs_action_code=opts["code"])
        if opts["since"]:
            qs = qs.filter(updated_at__gte=opts["since"])
        self._apply(qs, lambda pk: ops.retry_now(pk, opts["actor"], opts["reason"], dry_run=opts["dry_run"]), opts)

    def _revalidate(self, opts):
        qs = Operation.objects.filter(
            status=OperationStatus.NEEDS_ACTION,
            needs_action_code__in=[opts["code"]] if opts["code"] else list(ops.REVALIDATE_CODES),
        )
        self._apply(qs, lambda pk: ops.revalidate(pk, opts["actor"], opts["reason"], dry_run=opts["dry_run"]), opts)

    def _verify(self, opts):
        try:
            cfg = get_mapping()
        except (MappingConfigError, OSError):
            raise CommandError("The mapping file is not valid.") from None
        client = PrimeroClient.from_settings()
        try:
            report = verification.verify_since(client, cfg, opts["since"], opts["actor"], dry_run=opts["dry_run"])
        except PrimeroError as exc:
            raise CommandError(f"Primero could not be read: {type(exc).__name__} ({exc.error_class})") from None
        finally:
            try:
                client.logout()
            except Exception:  # best effort; the token expires anyway
                pass
        for op_id, ref, outcome in report.mismatches:
            self.stdout.write(f"{outcome}  {ref} {op_id}")
        self.stdout.write(
            f"{report.checked} checked, {len(report.mismatches) - report.failures} mismatched, "
            f"{report.failures} could not be checked"
        )
        if not report.clean:
            raise CommandError("verification found problems")
