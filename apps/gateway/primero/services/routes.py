"""Resolve the existing Primero service without changing the inbound envelope."""

from django.conf import settings

from primero.alerts import raise_alert, resolve_alert
from primero.api.errors import ApiError
from primero.connectors import connector_for
from primero.destinations import LEGACY_DESTINATION
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.models import Destination, Route

from .envelope import wire_profile


def legacy_route(source, code: str) -> Route:
    """The legacy route for a source and service code, created on first use on the legacy Primero destination.

    Answers 503 `not_ready` when the route or destination is disabled, or the route is not legacy or not on it.
    """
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
    """Refuse a source (403) whose contract version or environment does not match this gateway.

    A refusal raises a `source_configuration` alert; a source that passes clears it.
    """
    alert = f"source_configuration:{source.pk}"
    if source.contract_version != 1 or (source.environment and source.environment != settings.PRIMERO["ENVIRONMENT"]):
        raise_alert("source_configuration", alert)
        raise ApiError(403, "forbidden")
    resolve_alert(alert)


def route_envelope(source, envelope):
    """The envelope profile an inbound request is validated against.

    With source routing on, the profile of the route named by the envelope; otherwise the OPENCHS profile.
    """
    if not source or not source.routing_enabled or not isinstance(envelope, dict):
        return wire_profile(None)
    code = envelope.get("route_code") or envelope.get("service_code")
    if not isinstance(code, str) or len(code) > 64:
        return wire_profile(None)
    route = Route.objects.filter(source=source, code=code.strip(), legacy=False).first()
    return checked_profile(route)


def checked_profile(route):
    """The route's envelope profile, or 503 `not_ready` with an alert when it is invalid.

    A Primero route whose profile does not require consent counts as invalid.
    """
    try:
        profile = wire_profile(route)
        if route and route.destination.connector_type == "primero" and not profile.consent_required:
            raise ValueError
        return profile
    except ValueError:
        raise_alert("route_configuration", f"route_configuration:{route.pk}")
        raise ApiError(503, "not_ready") from None


def choose_route(source, envelope):
    """The configured route named by the route code (else the service code), or None without source routing.

    An explicit route code without source routing, or no matching route, is refused as 422 `service_inactive`.
    """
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
    """Check that a route may carry this operation now, and return it.

    With `locked`, the destination and route rows are locked (as a connection approval does) and the request
    is refused with 503 `not_ready` if either changed since it was read. The route must be enabled, on an
    enabled destination in this environment, approved, have a data-sharing reference and allow the
    operation; otherwise 422 `service_inactive`.
    """
    if locked:
        # Take the same destination lock that a connection approval takes.
        destination = Destination.objects.select_for_update().get(pk=route.destination_id)
        if (
            destination.connection != route.destination.connection
            or destination.connector_type != route.destination.connector_type
        ):
            raise ApiError(503, "not_ready")
        stored_route = Route.objects.select_for_update().get(pk=route.pk)
        if stored_route.envelope_profile != route.envelope_profile:
            raise ApiError(503, "not_ready")
        route = stored_route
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
    checked_profile(route)
    resolve_alert(f"route_configuration:{route.pk}")
    return route


def route_mapping(route):
    """The route's active mapping, or 503 `not_ready` with an alert when it cannot be loaded."""
    alert = f"route_mapping:{route.pk}"
    try:
        mapping = activation.active_mapping(route.pk)
    except (MappingConfigError, OSError):
        raise_alert("route_mapping_configuration", alert)
        raise ApiError(503, "not_ready") from None
    resolve_alert(alert)
    return mapping


def route_connector(route):
    """The connector for a route: the default Primero connector without a route, else one for its destination.

    A destination without a ready connection answers 503 `not_ready`.
    """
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
