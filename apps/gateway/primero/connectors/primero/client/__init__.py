"""Primero API v2 client (System Design Document, sections 7 and 8.8).

Takes and returns plain data; knows nothing about Django models.
"""

from .api import CreateResult, PrimeroClient
from .auth import Authenticator, BasicAuth, BearerAuth, SessionAuth, build_authenticator

__all__ = [
    "Authenticator",
    "BasicAuth",
    "BearerAuth",
    "CreateResult",
    "PrimeroClient",
    "SessionAuth",
    "build_authenticator",
]
