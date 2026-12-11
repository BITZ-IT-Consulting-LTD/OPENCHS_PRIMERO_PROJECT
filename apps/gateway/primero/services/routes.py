"""Resolve the existing Primero service without changing the inbound envelope."""

from django.conf import settings

from primero.api.errors import ApiError
from primero.connectors import connector_for
from primero.destinations import LEGACY_DESTINATION
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.models import Destination, Route


def legacy_route(source, code: str) -> Route:
    destination, _ = Destination.objects.get_or_create(
        code=LEGACY_DESTINATION,
        defaults={
            "name": "Primero Lesotho",
            "connector_type": "primero",
            "enabled": True,
            "environment": settings.PRIMERO["ENVIRONMENT"],
        },
    )
    route, _ = Route.objects.get_or_create(
        source=source,
        code=code,
        defaults={"destination": destination, "legacy": True, "enabled": True},
    )
    if not (route.legacy and route.enabled and destination.enabled and route.destination_id == destination.pk):
        raise ApiError(503, "not_ready")
    return route


def require_source_contract(source):
    if source.contract_version != 1 or (source.environment and source.environment != settings.PRIMERO["ENVIRONMENT"]):
        raise ApiError(403, "forbidden")


def choose_route(source, envelope):
    explicit = envelope.get("route_code")
    code = explicit or envelope["service_code"]
    if not source.routing_enabled:
        if explicit:
            raise ApiError(422, "service_inactive", [{"path": "referral.route_code", "code": "inactive"}])
        return None
    require_source_contract(source)
    route = Route.objects.filter(source=source, code=code, legacy=False).select_related("destination").first()
    if not route:
        raise ApiError(422, "service_inactive", [{"path": "referral.route_code", "code": "inactive"}])
    return route


def require_route(route, operation, *, locked=False):
    if locked:
        # Take the same destination lock that a connection approval takes.
        destination = Destination.objects.select_for_update().get(pk=route.destination_id)
        if (
            destination.connection != route.destination.connection
            or destination.connector_type != route.destination.connector_type
        ):
            raise ApiError(503, "not_ready")
        route = Route.objects.select_for_update().get(pk=route.pk)
        route.destination = destination
    if (
        not route.enabled
        or not route.destination.enabled
        or route.destination.environment != settings.PRIMERO["ENVIRONMENT"]
        or not route.approved_by
        or not route.data_sharing_reference
        or operation not in route.operation_types
    ):
        raise ApiError(422, "service_inactive", [{"path": "referral.route_code", "code": "inactive"}])
    return route


def route_mapping(route):
    try:
        return activation.active_mapping(route.pk)
    except (MappingConfigError, OSError):
        raise ApiError(503, "not_ready") from None


def route_connector(route):
    if route is None:
        return connector_for()
    from .connection_config import ready_connection

    config = ready_connection(route.destination)
    if config is None:
        raise ApiError(503, "not_ready")
    if route.destination.connector_type == "rest":
        return connector_for("rest", config=config, route_key=str(route.pk))
    # Configured Primero routes use the same API protocol and their own deterministic ID scope.
    return connector_for("primero", route_key=str(route.pk))
