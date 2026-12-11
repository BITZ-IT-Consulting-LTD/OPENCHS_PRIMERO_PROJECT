"""Validated proposals for database-configured destinations and routes."""

import hashlib
import json
from dataclasses import fields

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from primero.alerts import raise_alert, resolve_alert
from primero.audit.writer import record
from primero.callbacks.transport import UnsafeTarget
from primero.connectors.primero.config import PrimeroConfig
from primero.connectors.rest import RestConfig
from primero.connectors.rest_schema import SchemaError
from primero.destinations import LEGACY_DESTINATION, destination_key
from primero.enums import OperationStatus, OperationType
from primero.models import ClientCredential, ConfigChange, Destination, Operation, Referral, Route

CONFIG_TYPES = {"primero": PrimeroConfig, "rest": RestConfig}
DEST_FIELDS = {"code", "name", "connector_type", "enabled", "environment", "connection"}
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
    if not isinstance(data, dict) or data.keys() != ROUTE_FIELDS:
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
    }


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest() if value else ""


def _base(kind, data):
    if kind == ConfigChange.Kind.DESTINATION:
        return _fingerprint(Destination.objects.filter(pk=data["code"]).values(*DEST_FIELDS).first())
    return _fingerprint(
        Route.objects.filter(source__name=data["source"], code=data["code"])
        .values(
            "destination_id",
            "enabled",
            "operation_types",
            "data_sharing_reference",
            "approved_by",
            "legacy",
        )
        .first()
    )


def prepare(change):
    if change.kind == ConfigChange.Kind.DESTINATION:
        destination_values(change.proposed, resolve=True)
    elif change.kind == ConfigChange.Kind.ROUTE:
        route_values(change.proposed)
    else:
        raise ValidationError("Unknown connection change type.")
    change.base_hash = _base(change.kind, change.proposed)


@transaction.atomic
def approve(change_id, user):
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
    record(
        "connection_config",
        "operator",
        user.get_username(),
        data={"reason_code": f"{change.kind}_{action}", "count": change.pk},
    )


def ready_connection(destination):
    alert = destination_key("destination_configuration", destination.pk)
    try:
        config = _connection(destination.connector_type, destination.connection, resolve=False)
        if config.missing_secrets():
            raise ValidationError("Referenced environment variable is missing.")
    except ValidationError:
        raise_alert("destination_configuration", alert)
        return None
    resolve_alert(alert)
    return config
