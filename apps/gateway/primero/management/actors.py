"""Who ran an operator command: an explicit --by, else the operating-system user."""

import getpass
import os


def os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no passwd entry for the uid inside a container
        return f"uid-{os.getuid()}" if hasattr(os, "getuid") else "unknown"


def actor_name(by: str | None) -> str:
    """Never the literal 'cli': the audit trail must say who ran the command."""
    name = (by or "").strip()
    return f"os:{os_user()}" if not name else name
