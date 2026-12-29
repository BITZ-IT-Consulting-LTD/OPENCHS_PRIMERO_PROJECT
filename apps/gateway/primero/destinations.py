"""Identity and namespacing for destinations. The first destination keeps existing state keys."""

LEGACY_DESTINATION = "primero-lesotho"


def destination_key(key: str, destination_id: str) -> str:
    """Namespace a state or alert key by destination; the legacy destination keeps the bare key."""
    return key if destination_id == LEGACY_DESTINATION else f"{key}@{destination_id}"


def destination_filter(destination_id: str):
    """Query filter for rows of one destination; for the legacy destination it also matches rows with no destination."""
    from django.db.models import Q

    bound = Q(destination_id=destination_id)
    if destination_id == LEGACY_DESTINATION:
        # Also accept older rows created while the additive migration was rolling out.
        return bound | Q(destination_id__isnull=True)
    return bound
