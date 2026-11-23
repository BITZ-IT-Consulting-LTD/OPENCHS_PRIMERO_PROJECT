"""In-memory state of the fake Primero API: cases, tokens and the active fault scenario.

Per process, thread-safe, reset between tests.
"""

import threading
import time
from dataclasses import dataclass, field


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


_lock = threading.RLock()
_cases: dict[str, dict] = {}
_tokens: dict[str, int] = {}  # token -> calls made with it
_scenario = Scenario()


def reset():
    global _scenario
    with _lock:
        _cases.clear()
        _tokens.clear()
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


def add_token(token: str) -> None:
    with _lock:
        _tokens[token] = 0


def use_token(token: str) -> int | None:
    """Count a call made with the token; None if the token is unknown or revoked."""
    with _lock:
        if token not in _tokens:
            return None
        _tokens[token] += 1
        return _tokens[token]


def revoke_token(token: str) -> None:
    with _lock:
        _tokens.pop(token, None)


def create_case(case_id: str, data: dict) -> bool:
    """False if the case already exists (Primero answers 409)."""
    with _lock:
        if case_id in _cases:
            return False
        _cases[case_id] = {"id": case_id, "case_id_display": case_id[:7], "data": dict(data), "referrals": []}
        return True


def get_case(case_id: str) -> dict | None:
    return _cases.get(case_id)


def update_case(case_id: str, data: dict) -> dict | None:
    with _lock:
        case = _cases.get(case_id)
        if case is None:
            return None
        for key, value in data.items():
            current = case["data"].get(key)
            if _is_subform(value) and _is_subform(current):
                # Like Primero: subform rows merge by unique_id, new ids are appended.
                rows = {row["unique_id"]: row for row in current}
                rows.update({row["unique_id"]: row for row in value})
                value = list(rows.values())
            case["data"][key] = value
        return case


def add_referral(case_id: str, referral: dict) -> dict | None:
    with _lock:
        case = _cases.get(case_id)
        if case is None:
            return None
        case["referrals"].append(referral)
        return referral


def case_count() -> int:
    return len(_cases)


def _is_subform(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(r, dict) and "unique_id" in r for r in value)
