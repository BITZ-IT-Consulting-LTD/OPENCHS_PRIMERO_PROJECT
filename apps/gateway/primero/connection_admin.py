"""Admin proposal and approval screens for destination and route configuration."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from .connectors import connector_for
from .connectors.auth import env_status
from .connectors.primero.client import PrimeroClient
from .connectors.rest_schema import MAX_DOCUMENT_BYTES, SchemaError, extract_document
from .destinations import LEGACY_DESTINATION
from .models import ConfigChange, Destination, ReferenceConnection, Route
from .services import connection_config
from .services.openchs_reference import test_reference_connection


class ConnectionProposalForm(forms.ModelForm):
    """Proposal of a destination, route or reference-connection change, validated before it is saved.

    A REST destination proposal may attach a request schema file. A rejected submission clears the
    proposal text, so a pasted secret is never shown back.
    """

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
            "validated before saving. REST destinations accept a request schema and status settings. "
            "Routes accept envelope_profile. Reference connections accept reference_format and fetch_config."
        }

    def clean(self):
        data = super().clean()
        # A rejected submission must never reflect an accidentally pasted secret in the textarea.
        try:
            return self._clean_proposal(data)
        except ValidationError:
            self._clear_proposal_input()
            raise

    def _clear_proposal_input(self):
        self.data = self.data.copy()
        self.data[self.add_prefix("proposed")] = ""

    def _clean_proposal(self, data):
        if "proposed" not in data and self.is_bound:
            self._clear_proposal_input()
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
                    self._clear_proposal_input()
                    return data
            change = ConfigChange(kind=data["kind"], proposed=proposal)
            connection_config.prepare(change)
            self.base_hash = change.base_hash
        return data


@admin.register(ConfigChange)
class ConfigChangeAdmin(admin.ModelAdmin):
    """Connection proposals: staff with the add permission propose, a holder of `approve_configchange` approves.

    A saved proposal cannot be changed or deleted. In production the proposer cannot approve their own
    change (`connection_config.approve`).
    """

    form = ConnectionProposalForm
    readonly_fields = ("credential_state",)
    list_display = ("id", "kind", "created_by", "created_at", "approved_by", "approved_at")
    actions = ("approve_proposals",)

    @admin.display(description="Credential environment")
    def credential_state(self, obj):
        """Whether each credential environment variable named in the proposal is set; never the values."""
        proposal = obj.proposed.get("connection", {}) if obj else {}
        if not isinstance(proposal, dict):
            return "None"
        states = env_status(value for key, value in proposal.items() if key.endswith("_env"))
        return ", ".join(f"{name}: {status}" for name, status in states) or "None"

    def has_approve_permission(self, request):
        return request.user.has_perm("primero.approve_configchange")

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        """Record the proposer and the base fingerprint, then audit the proposal."""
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
    """Admin that allows viewing only: no add, change or delete."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ConnectionStatusAdmin(ReadOnlyAdmin):
    """Read-only connection list with credential status and a connection test action."""

    readonly_fields = ("credential_state",)
    actions = ("test_connections",)

    def has_connection_test_permission(self, request):
        """Testing a connection needs view access and either the operators group or the approve permission."""
        from .admin import is_operator

        return self.has_view_permission(request) and (
            is_operator(request.user) or request.user.has_perm("primero.approve_configchange")
        )

    @admin.display(description="Credential environment")
    def credential_state(self, obj):
        return ", ".join(f"{name}: {status}" for name, status in self.credential_status(obj)) or "None"

    @admin.action(permissions=["connection_test"], description="Test connection")
    def test_connections(self, request, queryset):
        """Test each selected connection; a failure is reported without the error or the server's response."""
        for connection in queryset:
            try:
                self.check_connection(connection)
            except Exception:
                # Do not render exceptions or server responses in admin messages.
                self.message_user(request, "Connection test failed. Check its approved configuration.", messages.ERROR)
            else:
                self.message_user(request, "Connection test passed.", messages.SUCCESS)


@admin.register(Destination)
class DestinationAdmin(ConnectionStatusAdmin):
    """Destinations, with credential status and a connection test."""

    list_display = ("name", "code", "connector_type", "environment", "enabled", "credential_state")

    @staticmethod
    def credential_status(destination):
        return connection_config.destination_credential_status(destination)

    @staticmethod
    def check_connection(destination):
        if destination.pk == LEGACY_DESTINATION:
            PrimeroClient.from_settings().get_forms()
        else:
            config = connection_config.configured_destination(destination)
            if destination.connector_type == "primero":
                config.make_client().get_forms()
            else:
                connector_for("rest", config=config, route_key=destination.pk).health()


@admin.register(ReferenceConnection)
class ReferenceConnectionAdmin(ConnectionStatusAdmin):
    """Scheduled reference-vocabulary imports, with credential status and a connection test."""

    list_display = ("name", "source", "reference_format", "enabled", "credential_state")

    @staticmethod
    def credential_status(connection):
        return env_status(
            value
            for key, value in {"secret_env": connection.secret_env, **connection.auth_config}.items()
            if key.endswith("_env")
        )

    check_connection = staticmethod(test_reference_connection)


@admin.register(Route)
class RouteAdmin(ReadOnlyAdmin):
    """Approved routes from a source to a destination; read-only."""

    list_display = ("code", "source", "destination", "envelope", "enabled", "approved_by")

    @admin.display(description="Envelope profile")
    def envelope(self, obj):
        return obj.envelope_profile.get("name", "openchs")
