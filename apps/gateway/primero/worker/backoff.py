"""Backoff helpers: full jitter and capped counters (System Design Document, section 10.4).

Full jitter ("Exponential Backoff and Jitter", AWS Architecture Blog) spreads retries and
probes so a recovered Primero is not hit by every waiting operation at the same second.
"""

import random

from django.conf import settings

MIN_DELAY_SECONDS = 1.0
SMALLINT_CAP = 30_000  # retries_used is a smallint column; attempt_count is held to the same sanity cap


def full_jitter(delay_seconds: float) -> float:
    """A random delay in [MIN, delay]; zero stays zero (immediate)."""
    if delay_seconds <= 0:
        return 0.0
    return max(MIN_DELAY_SECONDS, random.uniform(0, delay_seconds))  # jitter only: not security relevant


def capped_retry_after(seconds: float | None) -> float:
    """A server-supplied Retry-After, never longer than PRIMERO_RETRY_AFTER_CAP_SECONDS."""
    cap = settings.PRIMERO.get("RETRY_AFTER_CAP_SECONDS", 900)
    return min(max(float(seconds or 0), 0.0), cap)


def cap_counter(value: int) -> int:
    """A counter held at SMALLINT_CAP so it always fits its smallint column."""
    return min(value, SMALLINT_CAP)
