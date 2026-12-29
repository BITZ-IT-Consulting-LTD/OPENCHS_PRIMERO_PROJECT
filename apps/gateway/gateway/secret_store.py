"""Read secrets from the environment or from a file (`NAME` or `NAME_FILE`).

Docker and Kubernetes secrets, and files written by a vault agent, reach a container as files. Every
secret the gateway reads can therefore be supplied either directly as `NAME=value` or as `NAME_FILE=/path`.

Rules:

* Setting both `NAME` and `NAME_FILE` is a configuration error (`SecretError`), never a silent preference.
* One trailing newline (`\\n` or `\\r\\n`) is removed from a file's content, nothing else is trimmed.
* A missing, unreadable, oversized or non-UTF-8 file is a `SecretError`.
* A value is never put in an exception message, a log line or a repr. Messages name the variable only.

This module imports nothing from Django so that `gateway/settings.py` can use it.
"""

import logging
import os
from collections.abc import Mapping

logger = logging.getLogger("primero.secrets")

SUFFIX = "_FILE"
#: Largest secret file read. A PEM-encoded key is a few KiB; anything bigger is not a secret.
MAX_SECRET_BYTES = 64 * 1024


class SecretError(Exception):
    """A secret cannot be read. The message names the variable, never a value or file content."""

    def __init__(self, name: str, problem: str):
        super().__init__(f"{name}: {problem}")
        self.name = name
        self.problem = problem


def file_variable(name: str) -> str:
    """The name of the variable that points to a file holding `name`."""
    return name + SUFFIX


def source_of(name: str, environ: Mapping[str, str] | None = None) -> str:
    """Where `name` comes from: `env`, `file` or `none`. SecretError when both are set."""
    environ = os.environ if environ is None else environ
    direct, path = environ.get(name, ""), environ.get(file_variable(name), "")
    if direct and path:
        raise SecretError(name, f"both {name} and {file_variable(name)} are set; set only one")
    return "env" if direct else "file" if path else "none"


def read_optional(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """The secret's value, or None when neither `NAME` nor `NAME_FILE` is set (to a non-empty value).

    An empty file gives "" (a revoked secret), not None.
    """
    environ = os.environ if environ is None else environ
    kind = source_of(name, environ)
    if kind == "env":
        return environ[name]
    if kind == "file":
        return _read_file(name, environ[file_variable(name)])
    return None


def read_secret(name: str, default: str = "", environ: Mapping[str, str] | None = None) -> str:
    """The secret's value, or `default` when it is not set. SecretError on a conflict or an unreadable file."""
    value = read_optional(name, environ)
    return default if value is None else value


def read_or_empty(name: str) -> str:
    """Like `read_secret`, but a conflict or unreadable file counts as "not set" and is logged (name only)."""
    try:
        return read_secret(name)
    except SecretError as exc:
        logger.warning("secret unavailable: %s", exc)
        return ""


def problem_with(name: str, environ: Mapping[str, str] | None = None) -> str:
    """A message naming `name` when its source is invalid (both forms set, unreadable file), else ''."""
    try:
        read_optional(name, environ)
    except SecretError as exc:
        return str(exc)
    return ""


def _read_file(name: str, path: str) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_SECRET_BYTES + 1)
    except OSError as exc:
        raise SecretError(name, f"{file_variable(name)} cannot be read ({type(exc).__name__})") from None
    if len(raw) > MAX_SECRET_BYTES:
        raise SecretError(name, f"{file_variable(name)} is larger than {MAX_SECRET_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretError(name, f"{file_variable(name)} is not UTF-8 text") from None
    if text.endswith("\r\n"):
        return text[:-2]
    return text[:-1] if text.endswith("\n") else text
