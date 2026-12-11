"""Admin proposal and approval screens for destination and route configuration."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from .models import ConfigChange, Destination, Route
from .services import connection_config


class ConnectionProposalForm(forms.ModelForm):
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
            change = ConfigChange(kind=data["kind"], proposed=data["proposed"])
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
