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

import datetime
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


#: Past this many seconds an age is noise to a human — and a finite but
#: absurd stamp (±1e300) would print ~300 digits into an operator line.
#: 1e10 s (~317 y), deliberately ABOVE today's epoch (~1.8e9): the classic
#: RTC-less case — a box or stamp at 1970 — must still print its exact age
#: (~1.8e9 s reads as "≈ now, so epoch 0"), never the bound (r1 NIT-1).
#: THE one print cap: every reader that prints an age stamp_age judged goes
#: through ``fmt_secs`` and never re-types this number (guard test:
#: test_no_reader_of_stamp_age_retypes_the_cap). scripts/router_scout_pull.sh
#: cannot import the repo; its inline twin is pinned to this by test.
AGE_PRINT_CAP_S = 1e10


def fmt_secs(seconds) -> str:
    """A signed span in whole seconds, bounded: ``"123s"``, ``"-5s"``,
    ``">10000000000s"`` / ``"<-10000000000s"`` at or past the cap (a bound,
    never a false exact number), ``"?s"`` for anything not a finite real
    number. The caller picks the sign (``-age`` for "ahead"). Never raises."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "?s"
    cap = int(AGE_PRINT_CAP_S)
    if isinstance(seconds, int):            # 10**400 overflows float()
        if seconds >= cap:
            return f">{cap}s"
        if seconds <= -cap:
            return f"<-{cap}s"
        return f"{seconds}s"
    if not math.isfinite(seconds):
        return "?s"
    if seconds >= AGE_PRINT_CAP_S:
        return f">{cap}s"
    if seconds <= -AGE_PRINT_CAP_S:
        return f"<-{cap}s"
    return f"{int(seconds)}s"


def describe(status: str, age: Optional[float]) -> str:
    """Operator-facing reason for a non-ok status ('' for ok). Never raises."""
    if status == FUTURE and isinstance(age, float) and math.isfinite(age):
        return (f"stamped {fmt_secs(-age)} in the future — box clock went "
                f"backward? (clock artifact, not live)")
    if status in (FUTURE, MALFORMED):
        return "timestamp missing or not a finite number"
    return ""


def stamp_label(ts) -> str:
    """The record's OWN stamp as local ``YYYY-MM-DD HH:MM`` — for text that is
    re-rendered every tick. An age changes every tick; a stamp does not.
    A condition detail that embeds an age makes the mini brief (which prints
    every active rule's detail) differ every tick, which defeats its
    unchanged-skip — the SD-wear guard (0e5d1dd0 for the END line; the
    12-18 cap-seam r2 IMPORTANT for wan_path). "an unrepresentable time"
    for anything that cannot be rendered. Never raises."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return "an unrepresentable time"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "an unrepresentable time"
