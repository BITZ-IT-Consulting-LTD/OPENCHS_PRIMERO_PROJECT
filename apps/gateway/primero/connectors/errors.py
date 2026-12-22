"""Exception hierarchy for connector calls (System Design Document, section 10.1).

Errors carry only the HTTP status, the error status Primero reports and the field
name(s) (for a 422, the JSON pointers of `detail`). Primero's `message` text is never
kept because it may echo submitted values.

`circuit_signal` marks the failures that say "Primero is unreachable or overloaded"
(connection failures, timeouts, 502-504). Only those count toward the circuit breaker;
a 4xx or a plain 500 (usually one bad payload) never does.
"""


class ConnectorError(Exception):
    """Base of every connector failure. `error_class` selects the worker's handling (section 10.2).

    `transient` is retried on schedule, `permanent` goes to needs_action, `auth` pauses sending, and
    `uncertain` means the write may have been applied, so it is reconciled with a read before any resend.
    """

    error_class = "transient"
    circuit_signal = False

    def __init__(self, reason="", *, http_status=None, code=None, field=None, retry_after=None, circuit_signal=None):
        super().__init__(reason or self.__class__.__name__)
        self.reason = reason or self.__class__.__name__
        self.http_status = http_status
        self.code = code
        self.field = field
        self.retry_after = retry_after
        if circuit_signal is not None:
            self.circuit_signal = circuit_signal


class TransientError(ConnectorError):
    """Safe to retry on schedule."""


class ConnectFailed(TransientError):
    """DNS, refused connection or TLS failure before the request was sent."""

    circuit_signal = True


class ServerUnavailable(TransientError):
    """Any 5xx or a failed read on an idempotent call (only 502-504 and failed reads count towards the circuit)."""

    circuit_signal = True


class RateLimited(TransientError):
    """429: the server is up but wants us to slow down; never counts toward the circuit."""


class PermanentError(ConnectorError):
    """Never retried automatically."""

    error_class = "permanent"


class BadRequest(PermanentError):
    """Any other refusal below 500, or a request the client refuses to send (such as a subform row without an id)."""


class Forbidden(PermanentError):
    """403: the account may not do this, or (Primero session mode) the CSRF token was refused."""


class NotFound(PermanentError):
    """404: no such record, including a case that cannot be read back right after a write."""


class Unprocessable(PermanentError):
    """422 from Primero: the body parsed but a value was refused; `field` holds the JSON pointers."""


class FieldsNotSaved(PermanentError):
    """Primero accepted a write (2xx) but the read-back shows fields it did not keep.

    Primero silently drops fields the role cannot write. `field` holds the field IDs
    (comma-separated, never values); `fields` the same as a list.
    """

    CODE = "fields_not_saved"

    def __init__(self, fields, **kwargs):
        self.fields = sorted(fields)
        super().__init__(self.CODE, field=",".join(self.fields)[:250], **kwargs)


class AuthError(ConnectorError):
    """Credentials refused (401), or sending is paused after a refusal. Never retried in a loop:
    Primero locks the account after 6 failed logins."""

    error_class = "auth"


class ConflictError(ConnectorError):
    """409 on create: a case with this UUID already exists. Resolved by reconciliation."""

    error_class = "uncertain"


class UncertainError(ConnectorError):
    """The request may have been applied (timeout or reset after sending, or any 5xx on a write)."""

    error_class = "uncertain"
