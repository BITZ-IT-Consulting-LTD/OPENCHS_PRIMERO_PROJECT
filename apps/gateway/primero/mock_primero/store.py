"""In-memory state of the fake Primero API: cases, sessions and the active fault scenario.

Per process, thread-safe, reset between tests.
"""

import copy
import secrets
import threading
import time
from dataclasses import dataclass, field

LOCK_AFTER_FAILED_LOGINS = 6  # Devise :lockable (upstream: 6 attempts, then locked for 30 minutes)


@dataclass
class Scenario:
    name: str = "ok_204"
    arg: str = ""
    calls: int = 0
    started_at: float = field(default_factory=time.monotonic)

    @classmethod
    def parse(cls, value: str) -> "Scenario":
        name, _, arg = (value or "ok_204").partition(":")
        return cls(name=name.strip(), arg=arg.strip())


# The mapping's notes_template starts this way in the mock mapping; transitions of other users do not.
GATEWAY_NOTES_PREFIX = "Referred by Child Helpline 116"

_lock = threading.RLock()
_cases: dict[str, dict] = {}
_sessions: dict[str, list] = {}  # session cookie or bearer token -> [user_name, calls made]
_failed_logins: dict[str, int] = {}
_csrf: dict[str, str] = {}  # session id -> the real CSRF token kept in that session
_requests: list[tuple[str, str]] = []
_scenario = Scenario()
_clock = [0]
_display_counter = [0]


def reset():
    global _scenario
    with _lock:
        _cases.clear()
        _sessions.clear()
        _failed_logins.clear()
        _csrf.clear()
        _requests.clear()
        _clock[0] = 0
        _display_counter[0] = 0
        _scenario = Scenario()


def set_scenario(value: str) -> Scenario:
    global _scenario
    with _lock:
        _scenario = Scenario.parse(value)
        return _scenario


def scenario() -> Scenario:
    return _scenario


def count_call() -> int:
    with _lock:
        _scenario.calls += 1
        return _scenario.calls


def log_request(method: str, path: str) -> None:
    with _lock:
        _requests.append((method, path))


def requests_made(method: str | None = None, path_prefix: str = "") -> list[tuple[str, str]]:
    with _lock:
        return [r for r in _requests if (method is None or r[0] == method) and r[1].startswith(path_prefix)]


# -- sessions, tokens and logins -------------------------------------------------------


def add_session(key: str, user_name: str) -> None:
    with _lock:
        _sessions[key] = [user_name, 0]


def use_session(key: str) -> int | None:
    """Count a call made with the session or token; None if it is unknown or revoked."""
    with _lock:
        entry = _sessions.get(key)
        if entry is None:
            return None
        entry[1] += 1
        return entry[1]


def revoke_session(key: str) -> None:
    with _lock:
        _sessions.pop(key, None)


def revoke_sessions_of(user_name: str) -> int:
    """Real `DELETE /tokens` expires every session of the user (`expire_other_user_sessions`)."""
    with _lock:
        keys = [k for k, (user, _) in _sessions.items() if user == user_name]
        for key in keys:
            del _sessions[key]
        return len(keys)


def csrf_session(key: str) -> tuple[str, str]:
    """The session for a request's cookie (a new anonymous one if unknown) and its real CSRF token."""
    with _lock:
        if not key or (key not in _sessions and key not in _csrf):
            key = secrets.token_hex(16)
        return key, _csrf.setdefault(key, secrets.token_hex(16))


def csrf_token_of(key: str) -> str | None:
    return _csrf.get(key)


def drop_csrf(key: str) -> None:
    """Devise `clean_up_csrf_token_on_authentication`: the session loses its token at login."""
    with _lock:
        _csrf.pop(key, None)


def session_count() -> int:
    return len(_sessions)


def attempt_login(user_name: str, valid: bool) -> bool:
    """Devise lockable: failed attempts are counted; after 6 the account is locked (always refused)."""
    with _lock:
        if _failed_logins.get(user_name, 0) >= LOCK_AFTER_FAILED_LOGINS:
            return False
        if valid:
            _failed_logins[user_name] = 0
            return True
        _failed_logins[user_name] = _failed_logins.get(user_name, 0) + 1
        return False


def failed_logins(user_name: str | None = None) -> int:
    with _lock:
        return sum(_failed_logins.values()) if user_name is None else _failed_logins.get(user_name, 0)


# -- cases -----------------------------------------------------------------------------


def _tick() -> str:
    _clock[0] += 1
    return f"2000-01-01T00:00:{_clock[0]:02d}Z"


def create_case(case_id: str, data: dict) -> bool:
    """False if the case already exists (Primero answers 409)."""
    with _lock:
        if case_id in _cases:
            return False
        _display_counter[0] += 1
        _cases[case_id] = {
            "id": case_id,
            "case_id_display": f"MK-{_display_counter[0]:05d}",
            "data": copy.deepcopy(data),
            "referrals": [],
            "status": "open",
            "last_updated_at": _tick(),
        }
        return True


def get_case(case_id: str) -> dict | None:
    return _cases.get(case_id)


def _merge_rows(current, incoming) -> list:
    """Upstream `RecordMergeDataHashService`: same unique_id merges, a new one is appended, a row
    without a unique_id is appended every time, `_destroy: true` deletes."""
    rows = [dict(row) for row in (current or []) if isinstance(row, dict)]
    for row in incoming:
        uid = row.get("unique_id")
        match = next((r for r in rows if uid and r.get("unique_id") == uid), None)
        if match is not None and row.get("_destroy"):
            rows.remove(match)
        elif match is not None:
            match.update({k: v for k, v in row.items() if k != "_destroy"})
        elif not row.get("_destroy"):
            rows.append({k: v for k, v in row.items() if k != "_destroy"})
    return rows


def _is_subform(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(r, dict) for r in value)


def update_case(case_id: str, data: dict) -> tuple[dict, dict] | None:
    """Apply a PATCH. Returns (case, changed fields); `last_updated_at` moves on every replay."""
    with _lock:
        case = _cases.get(case_id)
        if case is None:
            return None
        changed = {}
        for key, value in data.items():
            current = case["data"].get(key)
            new = _merge_rows(current, value) if _is_subform(value) else value
            if new != current:
                changed[key] = new
            case["data"][key] = new
        case["last_updated_at"] = _tick()
        return case, changed


def add_referral(case_id: str, referral: dict) -> dict | None:
    with _lock:
        case = _cases.get(case_id)
        if case is None:
            return None
        case["referrals"].append(referral)
        return referral


def set_progress(case_id: str, referral_status: str | None, case_status: str | None) -> bool:
    """Development control: set the status of the gateway's transitions on the case and the case status."""
    with _lock:
        case = _cases.get(case_id)
        if case is None:
            return False
        if referral_status:
            for transition in case["referrals"]:
                if str(transition.get("notes") or "").startswith(GATEWAY_NOTES_PREFIX):
                    transition["status"] = referral_status
        if case_status:
            case["status"] = case_status
        return True


def referral_count(case_id: str | None = None) -> int:
    """Referrals on one case, or on all cases."""
    with _lock:
        if case_id is not None:
            case = _cases.get(case_id)
            return len(case["referrals"]) if case else 0
        return sum(len(c["referrals"]) for c in _cases.values())


def case_count() -> int:
    return len(_cases)
