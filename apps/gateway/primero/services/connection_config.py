"""Validated proposals for database-configured destinations and routes."""

import hashlib
import json
from dataclasses import fields

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from gateway.secret_store import read_or_empty
from primero.alerts import raise_alert, resolve_alert
from primero.audit.writer import record
from primero.callbacks.transport import UnsafeTarget
from primero.connectors.auth import env_status, missing_env
from primero.connectors.primero.config import PrimeroConfig
from primero.connectors.rest import RestConfig
from primero.connectors.rest_schema import SchemaError
from primero.destinations import LEGACY_DESTINATION, destination_key
from primero.enums import OperationStatus, OperationType
from primero.models import ClientCredential, ConfigChange, Destination, Operation, ReferenceConnection, Referral, Route

from .envelope import envelope_profile
from .openchs_reference import reference_auth, validate_roots
from .reference_sets import ReferenceError

CONFIG_TYPES = {"primero": PrimeroConfig, "rest": RestConfig}
DEST_FIELDS = {"code", "name", "connector_type", "enabled", "environment", "connection"}
REFERENCE_FIELDS = {"source", "name", "base_url", "refresh_minutes", "enabled", "connection"}
ROUTE_FIELDS = {"source", "code", "destination", "enabled", "operation_types", "data_sharing_reference"}


def _plain(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and value == value.strip()


def _slug(value):
    return _plain(value, 48) and all(c in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in value)


def _active_environment():
    return settings.PRIMERO["ENVIRONMENT"]


def _connection(kind, data, *, resolve):
    config_type = CONFIG_TYPES.get(kind) if isinstance(kind, str) else None
    if config_type is None or not isinstance(data, dict) or data.keys() - {field.name for field in fields(config_type)}:
        raise ValidationError("Unsupported destination connection field.")
    try:
        config = config_type(**data)
        config.validate(resolve=resolve)
        if config.connect_timeout + config.read_timeout >= settings.PRIMERO["LEASE_SECONDS"]:
            raise ValueError("Destination timeouts must fit in one worker lease.")
    except SchemaError as exc:
        raise ValidationError(str(exc)) from None
    except (TypeError, ValueError, AttributeError, UnsafeTarget) as exc:
        if isinstance(exc, UnsafeTarget):
            raise ValidationError("The destination URL or its resolved address is outside the approved list.") from None
        raise ValidationError(
            "Invalid destination connection settings. Use environment variable names for credentials."
        ) from None
    return config


def destination_values(data, *, resolve=False):
    """Validate a proposed destination and return it unchanged.

    The code must be a slug other than the legacy destination's, the environment this gateway's, and the
    connection valid for the connector type, with timeouts that fit in one worker lease. An enabled
    destination needs its credential variables set.
    """
    if not isinstance(data, dict) or data.keys() != DEST_FIELDS:
        raise ValidationError("Supply code, name, connector type, environment, enabled and connection.")
    if not _slug(data["code"]) or data["code"] == LEGACY_DESTINATION or not _plain(data["name"], 100):
        raise ValidationError("Use a new destination code and a display name.")
    if (
        not isinstance(data["connector_type"], str)
        or data["connector_type"] not in CONFIG_TYPES
        or data["environment"] != _active_environment()
    ):
        raise ValidationError("Choose a supported connector and this gateway environment.")
    if type(data["enabled"]) is not bool:
        raise ValidationError("Enabled must be true or false.")
    config = _connection(data["connector_type"], data["connection"], resolve=resolve)
    if data["enabled"] and config.missing_secrets():
        raise ValidationError("Set the referenced environment variables before enabling the destination.")
    return data


def route_values(data, *, lock=False):
    """Validate a proposed route and return the values to store, with source and destination resolved.

    The source must be active and the destination configured, not legacy, and enabled if the route is. A
    proposal without an envelope profile keeps the route's current one. A Primero route must require consent,
    and a REST route can carry updates only when its destination has an update path. With `lock`, the
    destination row is locked.
    """
    if not isinstance(data, dict) or not ROUTE_FIELDS <= data.keys() <= ROUTE_FIELDS | {"envelope_profile"}:
        raise ValidationError("Supply source, code, destination, enabled, operation types and data-sharing reference.")
    if not _plain(data["code"], 64) or not _plain(data["source"], 100) or not _slug(data["destination"]):
        raise ValidationError("Invalid source, route code or destination.")
    if type(data["enabled"]) is not bool:
        raise ValidationError("Enabled must be true or false.")
    types = data["operation_types"]
    if (
        not isinstance(types, list)
        or not types
        or not all(isinstance(t, str) and t in OperationType.values for t in types)
    ):
        raise ValidationError("Choose create referral or send update.")
    if not _plain(data["data_sharing_reference"], 150):
        raise ValidationError("Enter the data-sharing approval reference.")
    source = ClientCredential.objects.filter(name=data["source"], is_active=True).first()
    destinations = Destination.objects.select_for_update() if lock else Destination.objects.all()
    destination = destinations.filter(pk=data["destination"]).first()
    if (
        not source
        or not destination
        or destination.pk == LEGACY_DESTINATION
        or (data["enabled"] and not destination.enabled)
    ):
        raise ValidationError("Choose an active source and a configured, enabled destination.")
    # A proposal that omits the profile keeps the route's approved one; it never silently resets it.
    if "envelope_profile" in data:
        profile_data = data["envelope_profile"]
    else:
        current = Route.objects.filter(source=source, code=data["code"]).values_list("envelope_profile", flat=True)
        profile_data = current.first() or {}
    try:
        profile = envelope_profile(profile_data)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    if destination.connector_type == "primero" and not profile.consent_required:
        raise ValidationError("Primero referral routes require consent.")
    config = _connection(destination.connector_type, destination.connection, resolve=False)
    if OperationType.SEND_UPDATE in types and isinstance(config, RestConfig) and not config.update_path:
        raise ValidationError("Configure the destination update path before enabling updates.")
    return {
        "source": source,
        "destination": destination,
        "code": data["code"],
        "enabled": data["enabled"],
        "operation_types": list(dict.fromkeys(types)),
        "data_sharing_reference": data["data_sharing_reference"],
        "envelope_profile": profile_data,
    }


def reference_values(data, *, resolve=False):
    """Validate a proposed reference connection and return the values to store.

    The source must be active and not revoked. Omitted format, fetch settings and roots keep the approved
    ones. An enabled connection needs its credential variables set.
    """
    optional = {"reference_format", "fetch_config", "root", "roots"}
    if not isinstance(data, dict) or not REFERENCE_FIELDS <= data.keys() <= REFERENCE_FIELDS | optional:
        raise ValidationError("Supply source, name, HTTPS URL, root, refresh interval, enabled and connection.")
    if (
        not _plain(data["source"], 100)
        or not _plain(data["name"], 80)
        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in data["name"])
        or type(data["enabled"]) is not bool
    ):
        raise ValidationError("Choose a source, reference set name and enabled state.")
    source = ClientCredential.objects.filter(name=data["source"], is_active=True, revoked_at__isnull=True).first()
    if source is None:
        raise ValidationError("Choose an active source.")
    # A proposal that omits the format or fetch settings keeps the approved ones; it never resets them.
    current = ReferenceConnection.objects.filter(source=source, name=data["name"]).values(
        "reference_format", "fetch_config", "root", "roots"
    ).first() or {"reference_format": "openchs", "fetch_config": {}, "root": None, "roots": []}
    reference_format = data.get("reference_format", current["reference_format"])
    fetch_config = data.get("fetch_config", current["fetch_config"])
    if "root" in data and "roots" in data:
        raise ValidationError("Provide root or roots.")
    roots = data.get("roots", [data["root"]] if "root" in data else current["roots"] or [current["root"]])
    try:
        validate_roots(roots, data["refresh_minutes"], reference_format, fetch_config)
        base, config = reference_auth(data["base_url"], data["connection"], resolve=resolve)
        if data["enabled"] and missing_env(config.auth_env_names()):
            raise ReferenceError("Set the referenced environment variables before enabling the connection.")
    except ReferenceError as exc:
        raise ValidationError(str(exc)) from None
    return {
        "source": source,
        "name": data["name"],
        "base_url": base,
        "root": roots[0],
        "roots": roots,
        "enabled": data["enabled"],
        "refresh_minutes": data["refresh_minutes"],
        "secret_env": config.secret_env,
        "auth_config": data["connection"],
        "reference_format": reference_format,
        "fetch_config": fetch_config,
    }


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest() if value else ""


def _base(kind, data):
    if kind == ConfigChange.Kind.DESTINATION:
        return _fingerprint(Destination.objects.filter(pk=data["code"]).values(*DEST_FIELDS).first())
    if kind == ConfigChange.Kind.REFERENCE:
        return _fingerprint(
            ReferenceConnection.objects.filter(source__name=data["source"], name=data["name"])
            .values(
                "base_url",
                "root",
                "roots",
                "refresh_minutes",
                "enabled",
                "secret_env",
                "auth_config",
                "reference_format",
                "fetch_config",
            )
            .first()
        )
    return _fingerprint(
        Route.objects.filter(source__name=data["source"], code=data["code"])
        .values(
            "destination_id",
            "enabled",
            "operation_types",
            "data_sharing_reference",
            "approved_by",
            "legacy",
            "envelope_profile",
        )
        .first()
    )


def reject_inline_credentials(data):
    """Refuse a proposal that contains the value of a bound outbound credential, in any key or value.

    A secret of eight or more characters is also refused when it appears inside a longer string.
    """
    values = {read_or_empty(name) for _, name in settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS} - {""}
    if not values:
        return
    pending = [data]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str) and any(
            secret == item or (len(secret) >= 8 and secret in item) for secret in values
        ):
            raise ValidationError("Use environment variable names instead of credential values.")


def prepare(change):
    """Validate a proposed change and record a hash of the live configuration it was based on."""
    reject_inline_credentials(change.proposed)
    if change.kind == ConfigChange.Kind.DESTINATION:
        destination_values(change.proposed, resolve=True)
    elif change.kind == ConfigChange.Kind.ROUTE:
        route_values(change.proposed)
    elif change.kind == ConfigChange.Kind.REFERENCE:
        reference_values(change.proposed, resolve=True)
    else:
        raise ValidationError("Unknown connection change type.")
    change.base_hash = _base(change.kind, change.proposed)


@transaction.atomic
def approve(change_id, user):
    """Apply a proposed configuration change as the approving user, once.

    Approvals are serialised by a lock; approving again returns the change as it is. In production the
    proposer cannot approve their own change. The change is refused if the live configuration moved since it
    was proposed, if it would point an existing destination with referrals at another endpoint or connector,
    if it changes a connection while that destination has operations not yet delivered or cancelled, or if
    it moves an existing route to another destination. Every approval is audited.
    """
    if not user.has_perm("primero.approve_configchange"):
        raise PermissionDenied
    # Serialize approvals, including concurrent creates where no destination row exists yet.
    change = ConfigChange.objects.select_for_update().get(pk=change_id)
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [7310234])
    if change.approved_at:
        return change
    if _active_environment() == "production" and change.created_by_id == user.pk:
        raise ValidationError("A second person must approve the connection change.")
    data = change.proposed
    reject_inline_credentials(data)
    if change.kind == ConfigChange.Kind.REFERENCE:
        # The legacy reference CLI uses the same row lock on edits.
        list(
            ReferenceConnection.objects.select_for_update()
            .filter(source__name=data["source"], name=data["name"])
            .values_list("pk", flat=True)
        )
    if change.base_hash != _base(change.kind, data):
        raise ValidationError("The live configuration changed. Submit a fresh proposal.")
    if change.kind == ConfigChange.Kind.DESTINATION:
        clean = destination_values(data, resolve=True)
        # Lock the destination before checking the queue. Claims take the same lock.
        existing = Destination.objects.select_for_update().filter(pk=clean["code"]).first()
        if (
            existing
            and (
                existing.connector_type != clean["connector_type"]
                or existing.connection.get("base_url", "").rstrip("/") != clean["connection"]["base_url"].rstrip("/")
            )
            and Referral.objects.filter(destination=existing).exists()
        ):
            raise ValidationError("Use a new destination code when changing the endpoint of an existing referral.")
        if (
            existing
            and existing.connection != clean["connection"]
            and Operation.objects.filter(
                destination=existing,
            )
            .exclude(status__in=(OperationStatus.DELIVERED, OperationStatus.CANCELLED))
            .exists()
        ):
            raise ValidationError(
                "Finish or cancel this destination's queued operations before changing its connection."
            )
        Destination.objects.update_or_create(pk=clean["code"], defaults=clean)
    elif change.kind == ConfigChange.Kind.REFERENCE:
        clean = reference_values(data, resolve=True)
        reference, _ = ReferenceConnection.objects.update_or_create(
            source=clean["source"], name=clean["name"], defaults=clean
        )
        if not reference.enabled:
            resolve_alert(f"reference_drift:{reference.pk}")
            resolve_alert(f"reference_configuration:{reference.pk}")
    else:
        clean = route_values(data, lock=True)
        route = Route.objects.select_for_update().filter(source=clean["source"], code=clean["code"]).first()
        if route and (route.legacy or route.destination_id != clean["destination"].pk):
            raise ValidationError("Use a new route code when changing the destination.")
        Route.objects.update_or_create(
            source=clean["source"], code=clean["code"], defaults={**clean, "approved_by": user.get_username()}
        )
    change.approved_by = user
    change.approved_at = timezone.now()
    change.save(update_fields=["approved_by", "approved_at"])
    record_change(change, user, "approved")
    return change


def record_change(change, user, action):
    """Audit an operator's action on a configuration change: kind, action and change ID, never the values."""
    record(
        "connection_config",
        "operator",
        user.get_username(),
        data={"reason_code": f"{change.kind}_{action}", "count": change.pk},
    )


def configured_destination(destination):
    """The validated connection configuration of a stored destination, without resolving its host."""
    return _connection(destination.connector_type, destination.connection, resolve=False)


def destination_credential_status(destination):
    """Whether each of a destination's credential variables is set, by name; values are never returned."""
    try:
        return env_status(configured_destination(destination).credential_names())
    except ValidationError:
        # Even if a binding or file is invalid, expose only syntactically valid variable names.
        return env_status(value for key, value in destination.connection.items() if key.endswith("_env"))


def ready_connection(destination):
    """The destination's validated connection, or None when it is invalid or a secret is missing.

    A failure raises a `destination_configuration` alert for the destination; success clears it.
    """
    alert = destination_key("destination_configuration", destination.pk)
    try:
        config = configured_destination(destination)
        if config.missing_secrets():
            raise ValidationError("Referenced environment variable is missing.")
    except ValidationError:
        raise_alert("destination_configuration", alert)
        return None
    resolve_alert(alert)
    return config
