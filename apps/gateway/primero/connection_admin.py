"""Admin proposal and approval screens for destination and route configuration."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from .connectors.rest_schema import MAX_DOCUMENT_BYTES, SchemaError, extract_document
from .models import ConfigChange, Destination, Route
from .services import connection_config


class ConnectionProposalForm(forms.ModelForm):
    schema_file = forms.FileField(
        required=False,
        label="REST schema file",
        help_text="Optional JSON or YAML contract for a REST destination. Use synthetic data for a sample body.",
    )
    schema_format = forms.ChoiceField(
        required=False,
        label="REST schema format",
        choices=(
            ("", "Choose a format"),
            ("jsonschema", "JSON Schema"),
            ("openapi", "OpenAPI 3"),
            ("sample", "Synthetic JSON sample body"),
        ),
    )

    class Meta:
        model = ConfigChange
        fields = ("kind", "proposed")
        help_texts = {
            "proposed": "Use environment variable names for credentials. Connection and route fields are "
            "validated before saving."
        }

    def clean(self):
        data = super().clean()
        if "kind" in data and "proposed" in data:
            proposal = data["proposed"]
            if upload := data.get("schema_file"):
                if (
                    data["kind"] != ConfigChange.Kind.DESTINATION
                    or not isinstance(proposal, dict)
                    or proposal.get("connector_type") != "rest"
                    or not isinstance(proposal.get("connection"), dict)
                ):
                    raise ValidationError("Attach a schema to a REST destination proposal.")
                connection = proposal["connection"]
                try:
                    connection["request_schema"] = extract_document(
                        upload.read(MAX_DOCUMENT_BYTES + 1), data.get("schema_format"), connection
                    )
                except SchemaError as exc:
                    self.add_error("schema_file", str(exc))
                    return data
            change = ConfigChange(kind=data["kind"], proposed=proposal)
            connection_config.prepare(change)
            self.base_hash = change.base_hash
        return data


@admin.register(ConfigChange)
class ConfigChangeAdmin(admin.ModelAdmin):
    form = ConnectionProposalForm
    list_display = ("id", "kind", "created_by", "created_at", "approved_by", "approved_at")
    actions = ("approve_proposals",)

    def has_approve_permission(self, request):
        return request.user.has_perm("primero.approve_configchange")

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.created_by = request.user
        obj.base_hash = form.base_hash
        super().save_model(request, obj, form, change)
        connection_config.record_change(obj, request.user, "proposed")

    @admin.action(permissions=["approve"], description="Approve selected connection proposals")
    def approve_proposals(self, request, queryset):
        for pk in queryset.values_list("pk", flat=True):
            try:
                connection_config.approve(pk, request.user)
            except ValidationError as exc:
                self.message_user(request, exc.messages[0], messages.ERROR)
            else:
                self.message_user(request, f"Approved connection proposal {pk}.")


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Destination)
class DestinationAdmin(ReadOnlyAdmin):
    list_display = ("name", "code", "connector_type", "environment", "enabled")


@admin.register(Route)
class RouteAdmin(ReadOnlyAdmin):
    list_display = ("code", "source", "destination", "enabled", "approved_by")
