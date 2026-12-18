"""One reader rule for a wall-clock stamp: ok / future / malformed (hfm #6).

RTC-less Pis forge wall-clock: after a power cut the clock can come back
BEHIND a record's stamp until NTP steps. ``now - ts`` is then negative and
every ``age > window`` staleness test passes the old record as current. A
NaN stamp fails every comparison (reads fresh) and ``10**400`` raises
``OverflowError`` on ``float()``.

Six readers carried their own copy of this comparison and the hole lived in
the copies (reviews of 17d6f49b and b034e928). New readers call
``stamp_age`` and apply only their own staleness window to the age.

    status   age
    ok       now - ts (may be slightly negative, within FUTURE_SLOP_S)
    future   now - ts < -FUTURE_SLOP_S — a clock artifact, never "fresh"
    malformed  None — not a finite real number (bool, str, None, NaN, inf,
             an int too large for a float)
"""
from __future__ import annotations

import math
from typing import Optional, Tuple

#: Forward-skew tolerance. The watchdog's delivery-snapshot reader set it
#: first (``_DELIVERY_SNAPSHOT_FUTURE_SLOP_S``); the copies that predate this
#: module are test-pinned to it (tests/test_clock_rollback_readers.py).
FUTURE_SLOP_S = 900.0

OK = "ok"
FUTURE = "future"
MALFORMED = "malformed"


def stamp_age(ts, now: float, *, future_slop_s: float = FUTURE_SLOP_S
              ) -> Tuple[str, Optional[float]]:
    """Classify a wall-clock stamp against ``now``. Never raises."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return MALFORMED, None
    try:
        t = float(ts)
        n = float(now)
    except (OverflowError, TypeError, ValueError):
        return MALFORMED, None
    if not (math.isfinite(t) and math.isfinite(n)):
        return MALFORMED, None
    age = n - t
    if not math.isfinite(age):      # 1e308 - -1e308 overflows to inf
        return MALFORMED, None
    if age < -future_slop_s:
        return FUTURE, age
    return OK, age


#: Beyond this the seconds are noise (and 1e308 prints 309 digits).
_DESCRIBE_CAP_S = 1e9


def describe(status: str, age: Optional[float]) -> str:
    """Operator-facing reason for a non-ok status ('' for ok). Never raises."""
    if status == FUTURE and isinstance(age, float) and math.isfinite(age):
        ahead = (f"{int(-age)}s" if -age < _DESCRIBE_CAP_S
                 else f">{int(_DESCRIBE_CAP_S)}s")
        return (f"stamped {ahead} in the future — box clock went "
                f"backward? (clock artifact, not live)")
    if status in (FUTURE, MALFORMED):
        return "timestamp missing or not a finite number"
    return ""
