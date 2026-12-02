"""Exponential backoff with jitter for a failed platform target.

``attempts`` is the number already spent (1 after the first try), so the first
retry waits ``base`` and the next ``2*base``, capped at ``max_seconds``. Jitter
is symmetric (``±jitter`` of the delay): enough to separate targets that failed
in the same pass, without ever producing a zero or negative wait.
"""
from __future__ import annotations

import random


def retry_delay(attempts: int, *, base: float, max_seconds: float,
                jitter: float = 0.2, rng=None) -> float:
    try:
        spent = max(0, int(attempts))
    except (TypeError, ValueError):
        spent = 0
    delay = float(base) * (2 ** max(0, spent - 1))
    delay = min(float(max_seconds), max(float(base), delay))
    if jitter:
        random_source = rng or random
        spread = delay * float(jitter)
        delay += random_source.uniform(-spread, spread)
    return max(1.0, round(delay, 3))
