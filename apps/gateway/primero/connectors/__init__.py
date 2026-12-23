"""Connector selection for the worker, intake and admin tools."""

from importlib import import_module

from .base import Connector

FACTORIES = {
    "primero": "primero.connectors.primero.connector.PrimeroConnector",
    "rest": "primero.connectors.rest.RestConnector",
}


def connector_for(kind: str = "primero", **options) -> Connector:
    """Build the connector registered under `kind` with `options`; ValueError for an unknown kind."""
    try:
        dotted = FACTORIES[kind]
    except KeyError:
        raise ValueError(f"Unsupported connector type: {kind}") from None
    module, _, name = dotted.rpartition(".")
    return getattr(import_module(module), name)(**options)
