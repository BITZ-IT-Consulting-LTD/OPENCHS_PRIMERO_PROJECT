"""Resolve the existing Primero service without changing the inbound envelope."""

from django.conf import settings

from primero.api.errors import ApiError
from primero.destinations import LEGACY_DESTINATION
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
