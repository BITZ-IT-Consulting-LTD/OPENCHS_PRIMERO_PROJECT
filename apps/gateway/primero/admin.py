"""Operator admin (System Design Document, section 8.10).

Read-only and metadata only: no view shows a payload, a narrative or any other case
content. Access needs staff status plus a group: `primero-viewers` may look only;
`primero-operators` may also run the audited actions. Opening an operation is recorded
in the audit trail.
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.core.validators import RegexValidator
from django.db import models
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from . import (
    connection_admin,  # noqa: F401 (registers connection approval admin)
    reference_admin,  # noqa: F401 (registers the reference-set admin)
)
from .audit.writer import record
from .destinations import LEGACY_DESTINATION
from .enums import ActorType, OperationStatus
from .models import (
    Alert,
    Attempt,
    AuditEvent,
    ClientCredential,
    GatewayState,
    Operation,
    Outage,
    Referral,
    WorkerHeartbeat,
)
from .services import operator_actions as ops

OPERATOR_GROUP = "primero-operators"  # view and act
VIEWER_GROUP = "primero-viewers"  # view only

admin.site.site_header = "OPENCHS Child Helpline gateway"
admin.site.site_title = "Gateway admin"
admin.site.index_title = "Operations"
admin.site.index_template = "admin/primero/index.html"

STATUS_COLOURS = {
    OperationStatus.QUEUED: "#6b7280",
    OperationStatus.SENDING: "#2563eb",
    OperationStatus.RETRY_WAIT: "#d97706",
    OperationStatus.DELIVERED: "#15803d",
    OperationStatus.NEEDS_ACTION: "#b91c1c",
    OperationStatus.UNRESOLVED: "#7c3aed",
    OperationStatus.FAILED: "#b91c1c",
    OperationStatus.CANCELLED: "#6b7280",
}


def is_operator(user) -> bool:
    """Active staff in the operators group, or a superuser: may view and run the audited actions."""
    if not (user.is_active and user.is_staff):
        return False
    return user.is_superuser or user.groups.filter(name=OPERATOR_GROUP).exists()


def can_view(user) -> bool:
    """Active staff in the operators or viewers group, or a superuser: may view the gateway admin."""
    if not (user.is_active and user.is_staff):
        return False
    return user.is_superuser or user.groups.filter(name__in=(OPERATOR_GROUP, VIEWER_GROUP)).exists()


def status_badge(status: str):
    """Coloured badge for an operation status, as safe HTML."""
    colour = STATUS_COLOURS.get(status, "#6b7280")
    return format_html(
        '<span style="background:{};color:#fff;padding:2px 8px;border-radius:10px;white-space:nowrap">{}</span>',
        colour,
        status.replace("_", " "),
    )


# Operator actions: key -> (label, allowed reason codes, evidence field offered)
OPERATOR_ACTIONS = {
    "retry": ("Retry now", ops.RETRY_REASONS, False),
    "cancel": ("Cancel", ops.CANCEL_REASONS, False),
    "revalidate": ("Re-validate with the current mapping", ops.REVALIDATE_REASONS, False),
    "resolve_exists": ("Resolve uncertain: exists in CPIMS+", ops.RESOLVE_REASONS, True),
    "resolve_absent": ("Resolve uncertain: does not exist in CPIMS+", ops.RESOLVE_REASONS, False),
    "clear_circuit": ("Clear circuit / auth pause", ops.CIRCUIT_REASONS, False),
}


class ReasonForm(forms.Form):
    """A fixed list of reason codes; nothing typed freely except a short validated reference."""

    reason_code = forms.ChoiceField(label="Reason")
    evidence_ref = forms.CharField(
        label="Primero display ID of the existing case",
        required=False,
        max_length=64,
        validators=[RegexValidator(ops.EVIDENCE_PATTERN, "Use letters, digits, . _ / - only.")],
    )

    def __init__(self, *args, action_key, **kwargs):
        super().__init__(*args, **kwargs)
        _, reasons, evidence = OPERATOR_ACTIONS[action_key]
        self.fields["reason_code"].choices = [(r.value, r.label) for r in reasons]
        if not evidence:
            del self.fields["evidence_ref"]


def run_operator_action(request, model_admin, key, items, back_url, apply_one):
    """Confirmation page, then apply `apply_one(item, form.cleaned_data)` to each item.

    `items` are (id, label) pairs with metadata only. Refusals are reported per item.
    """
    if not is_operator(request.user):
        raise PermissionDenied
    label = OPERATOR_ACTIONS[key][0]
    if "apply" in request.POST:
        form = ReasonForm(request.POST, action_key=key)
        if form.is_valid():
            done = 0
            for item_id, item_label in items:
                try:
                    apply_one(item_id, form.cleaned_data)
                    done += 1
                except ops.OperatorActionError as exc:
                    messages.error(request, f"{item_label}: {exc}")
            if done:
                messages.success(request, f"{label}: {done} done.")
            return HttpResponseRedirect(back_url)
    else:
        form = ReasonForm(action_key=key)
    context = {
        **model_admin.admin_site.each_context(request),
        "title": label,
        "action_key": key,
        "items": items,
        "form": form,
        "back_url": back_url,
        "opts": model_admin.model._meta,
    }
    return TemplateResponse(request, "admin/primero/operator_action.html", context)


class ReadOnlyOperatorAdmin(admin.ModelAdmin):
    """Operators may look; changes go through audited actions only."""

    def has_module_permission(self, request):
        return can_view(request.user)

    def has_view_permission(self, request, obj=None):
        return can_view(request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_operate_permission(self, request):
        return is_operator(request.user)


class ReadOnlyInline(admin.TabularInline):
    """Inline table that viewers may read; nobody may add, change or delete rows through it."""

    extra = 0
    can_delete = False
    show_change_link = False

    def has_view_permission(self, request, obj=None):
        return can_view(request.user)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class AttemptInline(ReadOnlyInline):
    """Attempt metadata of one operation: step, outcome, HTTP status and timing; no request or response body."""

    model = Attempt
    fields = ("attempt_no", "step", "outcome", "http_status", "error_code", "duration_ms", "started_at", "worker_id")
    readonly_fields = fields
    ordering = ("started_at",)
    verbose_name_plural = "Attempts (calls to Primero)"


class OperationInline(ReadOnlyInline):
    """The operations of one referral, each linked to its own page."""

    model = Operation
    fields = ("operation_link", "type", "update_type", "badge", "step", "created_at")
    readonly_fields = fields
    ordering = ("seq",)

    @admin.display(description="Operation")
    def operation_link(self, obj):
        url = reverse("admin:primero_operation_change", args=[obj.pk])
        return format_html('<a href="{}">{}</a>', url, str(obj.pk)[:8])

    @admin.display(description="Status")
    def badge(self, obj):
        return status_badge(obj.status)


@admin.register(Operation)
class OperationAdmin(ReadOnlyOperatorAdmin):
    """Operations list and detail, with the audited operator actions (section 8.10)."""

    list_display = (
        "seq",
        "short_id",
        "referral_link",
        "type",
        "badge",
        "step",
        "attempt_count",
        "retries_used",
        "last_error_class",
        "needs_action_code",
        "created_at",
        "updated_at",
    )
    list_display_links = ("seq", "short_id")
    list_filter = ("status", "type", "last_error_class", "step", "needs_action_code", "created_at")
    search_fields = ("id", "referral__referral_ref", "referral__openchs_referral_id")
    ordering = ("-seq",)
    list_select_related = ("referral", "client")
    fieldsets = (
        (None, {"fields": ("id", "referral_link", "client", "type", "update_type", "badge", "step")}),
        (
            "Delivery",
            {
                "fields": (
                    "attempt_count",
                    "retries_used",
                    "next_attempt_at",
                    "last_error_class",
                    "last_http_status",
                    "lease_owner",
                    "lease_until",
                    "completed_at",
                    "failed_at",
                )
            },
        ),
        ("Needs action", {"fields": ("needs_action_code", "needs_action_detail")}),
        (
            "Provenance",
            {"fields": ("initiated_by", "mapping_version", "mapping_hash", "payload_held", "created_at", "updated_at")},
        ),
        ("Audit trail", {"fields": ("audit_trail",)}),
    )
    readonly_fields = tuple(field for _, opts in fieldsets for field in opts["fields"])
    inlines = (AttemptInline,)
    actions = ("retry_now", "cancel_operations", "revalidate", "resolve_exists", "resolve_absent")
    change_form_template = "admin/primero/operation_change_form.html"

    # -- operator actions (section 8.10) ------------------------------------------

    def _apply(self, request, key, queryset, back_url=None):
        actor = request.user.get_username()
        items = [(str(op.pk), f"{op.referral.referral_ref} / {str(op.pk)[:8]}") for op in queryset.order_by("seq")]

        def apply_one(op_id, data):
            if key == "retry":
                ops.retry_now(op_id, actor, data["reason_code"])
            elif key == "cancel":
                ops.cancel(op_id, actor, data["reason_code"])
            elif key == "revalidate":
                ops.revalidate(op_id, actor, data["reason_code"])
            else:
                ops.resolve_uncertain(
                    op_id,
                    actor,
                    data["reason_code"],
                    exists=key == "resolve_exists",
                    evidence_ref=data.get("evidence_ref", ""),
                )

        listing = back_url or reverse("admin:primero_operation_changelist")
        return run_operator_action(request, self, key, items, listing, apply_one)

    def get_urls(self):
        custom = [
            path(
                "<uuid:object_id>/operate/<str:key>/",
                self.admin_site.admin_view(self.operate_single),
                name="primero_operation_operate",
            )
        ]
        return custom + super().get_urls()

    def operate_single(self, request, object_id, key):
        """Run one operator action on a single operation from its detail page; unknown actions are refused."""
        if key not in ("retry", "cancel", "revalidate", "resolve_exists", "resolve_absent"):
            raise PermissionDenied
        queryset = Operation.objects.filter(pk=object_id).select_related("referral")
        back = reverse("admin:primero_operation_change", args=[object_id])
        return self._apply(request, key, queryset, back)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """Show the action links to operators, and audit (`admin_viewed`) each opening of an operation."""
        extra_context = {
            **(extra_context or {}),
            "operator_links": (
                [
                    (label, reverse("admin:primero_operation_operate", args=[object_id, key]))
                    for key, label in (
                        ("retry", "Retry now"),
                        ("cancel", "Cancel"),
                        ("revalidate", "Re-validate"),
                        ("resolve_exists", "Resolve: exists"),
                        ("resolve_absent", "Resolve: does not exist"),
                    )
                ]
                if is_operator(request.user)
                else []
            ),
        }
        if can_view(request.user) and Operation.objects.filter(pk=object_id).exists():
            record("admin_viewed", ActorType.OPERATOR, request.user.get_username(), operation=object_id)
        return super().change_view(request, object_id, form_url, extra_context)

    @admin.action(description="Retry now (failed, retry wait or retryable Needs Action)", permissions=["operate"])
    def retry_now(self, request, queryset):
        return self._apply(request, "retry", queryset)

    @admin.action(description="Cancel (before the case is created)", permissions=["operate"])
    def cancel_operations(self, request, queryset):
        return self._apply(request, "cancel", queryset)

    @admin.action(description="Re-validate with the current mapping (Needs Action)", permissions=["operate"])
    def revalidate(self, request, queryset):
        return self._apply(request, "revalidate", queryset)

    @admin.action(description="Resolve uncertain: exists in CPIMS+", permissions=["operate"])
    def resolve_exists(self, request, queryset):
        return self._apply(request, "resolve_exists", queryset)

    @admin.action(description="Resolve uncertain: does not exist in CPIMS+", permissions=["operate"])
    def resolve_absent(self, request, queryset):
        return self._apply(request, "resolve_absent", queryset)

    @admin.display(description="Operation", ordering="id")
    def short_id(self, obj):
        return str(obj.pk)[:8]

    @admin.display(description="Referral", ordering="referral__referral_ref")
    def referral_link(self, obj):
        url = reverse("admin:primero_referral_change", args=[obj.referral_id])
        return format_html('<a href="{}">{}</a>', url, obj.referral.referral_ref)

    @admin.display(description="Status", ordering="status")
    def badge(self, obj):
        return status_badge(obj.status)

    @admin.display(description="Encrypted payload held", boolean=True)
    def payload_held(self, obj):
        return obj.payload_ciphertext is not None

    @admin.display(description="Events")
    def audit_trail(self, obj):
        events = AuditEvent.objects.filter(operation_id=obj.pk).order_by("id")
        if not events:
            return "No events."
        rows = format_html_join(
            "",
            "<tr><td>{}</td><td>{}</td><td>{}: {}</td><td><code>{}</code></td></tr>",
            (
                (e.occurred_at.strftime("%Y-%m-%d %H:%M:%S"), e.event_type, e.actor_type, e.actor_id, e.data or "")
                for e in events
            ),
        )
        return format_html(
            "<table><thead><tr><th>Time (UTC)</th><th>Event</th><th>Actor</th><th>Details</th></tr></thead>"
            "<tbody>{}</tbody></table>",
            rows,
        )


@admin.register(Referral)
class ReferralAdmin(ReadOnlyOperatorAdmin):
    """Referrals with their link to the destination record, progress and operations; metadata only."""

    list_display = (
        "referral_ref",
        "openchs_referral_id",
        "service_code",
        "linkage_state",
        "primero_case_display_id",
        "latest_status",
        "client",
        "created_by",
        "created_at",
    )
    list_filter = ("linkage_state", "service_code", "client", "created_at")
    search_fields = ("referral_ref", "openchs_referral_id", "openchs_case_id", "primero_case_display_id")
    ordering = ("-created_at",)
    list_select_related = ("client",)
    fields = (
        "referral_ref",
        "client",
        "openchs_case_id",
        "openchs_referral_id",
        "service_code",
        "linkage_state",
        "primero_case_uuid",
        "primero_case_display_id",
        "parent_referral",
        "progress_referral_status",
        "progress_case_status",
        "progress_changed_at",
        "progress_checked_at",
        "created_by",
        "created_at",
        "updated_at",
    )
    readonly_fields = fields
    inlines = (OperationInline,)

    @admin.display(description="Latest operation")
    def latest_status(self, obj):
        op = obj.operations.order_by("-seq").first()
        return status_badge(op.status) if op else "-"


@admin.register(Alert)
class AlertAdmin(ReadOnlyOperatorAdmin):
    """Open and resolved alerts."""

    list_display = ("kind", "dedup_key", "opened_at", "last_notified_at", "occurrences", "is_open")
    list_filter = ("kind", "resolved_at")
    ordering = ("-opened_at",)
    readonly_fields = ("kind", "dedup_key", "opened_at", "last_notified_at", "resolved_at", "occurrences")

    @admin.display(description="Open", boolean=True)
    def is_open(self, obj):
        return obj.resolved_at is None


@admin.register(Outage)
class OutageAdmin(ReadOnlyOperatorAdmin):
    """Destination outages: when the circuit opened and closed, and what was requeued."""

    list_display = ("opened_at", "closed_at", "failures_seen", "operations_requeued")
    ordering = ("-opened_at",)
    readonly_fields = list_display


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyOperatorAdmin):
    """The audit trail with its hash chain; metadata only."""

    list_display = ("id", "occurred_at", "event_type", "actor_type", "actor_id", "operation_id", "data")
    list_filter = ("event_type", "actor_type")
    search_fields = ("operation_id", "referral_id", "actor_id")
    ordering = ("-id",)
    readonly_fields = (
        "occurred_at",
        "event_type",
        "actor_type",
        "actor_id",
        "referral_id",
        "operation_id",
        "data",
        "prev_hash",
        "hash",
    )

    def changelist_view(self, request, extra_context=None):
        """Show the trail to permitted staff only, and audit (`audit_viewed`) each opening of the list."""
        if self.has_view_permission(request):
            record("audit_viewed", ActorType.OPERATOR, request.user.get_username(), data={"reason_code": "list"})
        return super().changelist_view(request, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """Audit (`audit_viewed`) each opening of one event; refused users get nothing and leave no event."""
        if (
            self.has_view_permission(request)
            and str(object_id).isdigit()
            and AuditEvent.objects.filter(pk=object_id).exists()
        ):
            data = {"reason_code": "detail", "event_id": int(object_id)}
            record("audit_viewed", ActorType.OPERATOR, request.user.get_username(), data=data)
        return super().change_view(request, object_id, form_url, extra_context)


@admin.register(ClientCredential)
class ClientCredentialAdmin(ReadOnlyOperatorAdmin):
    """Key hashes and callback secrets are never shown; keys and callbacks are managed by command."""

    list_display = ("name", "key_prefix", "is_active", "created_at", "last_used_at", "revoked_at")
    list_filter = ("is_active",)
    fields = (
        "name",
        "key_prefix",
        "allowed_ips",
        "is_active",
        "created_at",
        "last_used_at",
        "revoked_at",
        "callback_enabled",
        "callback_url",
    )
    readonly_fields = fields


@admin.register(WorkerHeartbeat)
class WorkerHeartbeatAdmin(ReadOnlyOperatorAdmin):
    """Worker processes and when each was last seen."""

    list_display = ("worker_id", "hostname", "version", "started_at", "last_seen_at")
    readonly_fields = list_display


@admin.register(GatewayState)
class GatewayStateAdmin(ReadOnlyOperatorAdmin):
    """Gateway runtime state rows; a circuit row can be cleared through the audited action."""

    list_display = ("key", "updated_at")
    readonly_fields = ("key", "value", "updated_at")
    actions = ("clear_circuit",)

    @admin.action(description="Clear circuit / auth pause (select the circuit row)", permissions=["operate"])
    def clear_circuit(self, request, queryset):
        """Clear the selected circuit rows (`circuit` or `circuit@<destination>`) after a reason is chosen."""
        rows = [
            (row.key, row.key)
            for row in queryset.filter(models.Q(key="circuit") | models.Q(key__startswith="circuit@"))
        ]
        if not rows:
            self.message_user(request, "Select the circuit row.", messages.ERROR)
            return None
        actor = request.user.get_username()
        return run_operator_action(
            request,
            self,
            "clear_circuit",
            rows,
            reverse("admin:primero_gatewaystate_changelist"),
            lambda key, data: ops.clear_circuit(
                actor, data["reason_code"], destination_id=key.partition("@")[2] or LEGACY_DESTINATION
            ),
        )
