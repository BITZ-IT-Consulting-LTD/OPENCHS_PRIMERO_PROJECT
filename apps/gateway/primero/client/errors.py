"""Exception hierarchy for Primero calls (System Design Document, section 10.1).

Errors carry only the HTTP status, Primero's error code and the field name.
Primero's `message` text is never kept because it may echo submitted values.
"""


class PrimeroError(Exception):
    error_class = "transient"

    def __init__(self, reason="", *, http_status=None, code=None, field=None):
        super().__init__(reason or self.__class__.__name__)
        self.reason = reason or self.__class__.__name__
        self.http_status = http_status
        self.code = code
        self.field = field


class TransientError(PrimeroError):
    """Safe to retry on schedule."""


class ConnectFailed(TransientError):
    """DNS, refused connection or TLS failure before the request was sent."""


class ServerUnavailable(TransientError):
    """502, 503, 504, or a failed read on an idempotent call."""


class RateLimited(TransientError):
    def __init__(self, reason="", *, retry_after=None, **kwargs):
        super().__init__(reason, **kwargs)
        self.retry_after = retry_after


class PermanentError(PrimeroError):
    """Never retried automatically."""

    error_class = "permanent"


class BadRequest(PermanentError):
    pass


class Forbidden(PermanentError):
    pass


class NotFound(PermanentError):
    pass


class Unprocessable(PermanentError):
    pass


class AuthError(PrimeroError):
    """Login refused, or 401 after one re-login."""

    error_class = "auth"


class ConflictError(PrimeroError):
    """409 on create: a case with this UUID already exists. Resolved by reconciliation."""

    error_class = "uncertain"


class UncertainError(PrimeroError):
    """The request may have been applied (timeout or reset after sending, or 500 on a write)."""

    error_class = "uncertain"
