"""The path out, as mini sees it: the ladder's verdict WITH its localization.

Born 2026-09-06. The WAN ladder had been logging FAIL every ten minutes for
seven hours and mini's brief never mentioned it once — the ladder is a
self-verdicting cron, so ``probe_cron_verdict_stale`` (which judges only crons
wired via a ``cron_verdict.sh <name>`` token in the crontab) treated it as an
orphan and skipped it. The instrument was working perfectly and speaking to
nobody. The operator's rule: *a tool that's silent has no diagnostic meaning
to a user.*

This source reads two files and emits ONE condition, because two lines saying
"the internet is lossy" and "here is where" are one finding, and a brief that
splits them makes the reader do the join at 3am:

  * ``wan_path.json``   — the ladder: which RUNG is losing (utils.wan_path)
  * ``wan_trace.json``  — the trace: WHERE on the path (utils.wan_autotrace)

Observation-only, as mini must be (MF021): both are plain file reads. The
tracing itself is a cron-side job precisely because it shells out to ``ping``
dozens of times, which mini may never do.

Honesty rules this source keeps:
  * A missing ladder file is INERT, not healthy — a box that runs no ladder
    has nothing to say, and says nothing.
  * A ladder file older than its staleness window is its own condition. A
    frozen green verdict must never read as a live one.
  * A trace older than the ladder reading it accompanies is reported as
    HISTORICAL, never presented as the current localization.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, Optional

from utils.stamp_age import (
    FUTURE, FUTURE_SLOP_S, OK, describe, stamp_age, stamp_label,
)

from .._util import read_json
from .base import Condition, Source

#: 2.5 cadences of the 10-minute ladder cron — same threshold the fleet page uses.
DEFAULT_STALE_S = 25 * 60

#: Consecutive unclean ladder ticks before a ``concern`` (loss below the fail
#: bar — at a 20-packet sample, ONE dropped packet) is worth escalating.
#:
#: 2026-09-15: the ladder called one lost packet a FAIL, so ~8 escalations a
#: day rode on ~0.1% far-path loss — a clean link. The ladder now separates
#: fail from concern; this is the judging half. A ``fail`` or an ``unknown``
#: still escalates on the FIRST tick: persistence is only asked of the
#: weakest evidence, never of a measurement that already cleared the bar.
#:
#: The single suppressed tick is NOT swallowed — it stays in wan_path.json,
#: in wan_path_history.jsonl, and in the ladder's own CONCERN cron_verdict
#: line. What is withheld is the escalation, never the record.
CONCERN_CONFIRM_TICKS = 2


def _clock_note(clock: str, gen, age) -> str:
    """Why a stamp cannot be judged — naming the STAMP, never an age.

    Every detail here is re-rendered each 30 s tick and the mini brief prints
    it; an embedded age changed every tick and defeated the brief's
    unchanged-skip (SD wear; 12-18 cap-seam r2 IMPORTANT). A stamp is stable.
    """
    if clock == FUTURE:
        return ("stamped %s, in the future (more than %ds ahead of this box's "
                "clock) — box clock went backward? (clock artifact, not live)"
                % (stamp_label(gen), int(FUTURE_SLOP_S)))
    return describe(clock, age)     # MALFORMED: constant text


class WanPathSource(Source):
    """Emit the ladder's verdict, carrying the trace's localization when it has one."""

    def __init__(self, ladder_path: str, trace_path: Optional[str] = None,
                 stale_after_s: float = DEFAULT_STALE_S,
                 name: str = "wan_path") -> None:
        self.ladder_path = ladder_path
        self.trace_path = trace_path
        self.stale_after_s = stale_after_s
        self.name = name

    def _trace_note(self, ladder_at: Optional[float], now: float) -> str:
        """The localization line, or an honest account of why there isn't one."""
        if not self.trace_path:
            return ""
        data, err = read_json(self.trace_path)
        if err or not isinstance(data, dict):
            return (" · no path trace yet (wire `wan_path_probe.py --verdict "
                    "--auto-trace` on the ladder cron to get one automatically)")
        summary = data.get("summary")
        if not summary:
            return " · a trace ran but produced no finding: %s" % (data.get("reason") or "?")
        gen = data.get("generated_at")
        if gen is not None:
            clock, age = stamp_age(gen, now)
            if clock != OK:      # any non-OK: age is None for MALFORMED
                return " · trace (%s): %s" % (_clock_note(clock, gen, age),
                                              summary)
            # A trace older than the ladder sample it is shown beside describes a
            # DIFFERENT moment. Say so rather than let it read as current.
            # Named by its stamp, not "N min ago" (tick-stable, see _clock_note).
            stale = isinstance(ladder_at, (int, float)) and gen < float(ladder_at) - self.stale_after_s
            return " · %s trace (from %s): %s" % (
                "HISTORICAL" if stale else "latest", stamp_label(gen), summary)
        return " · trace (age unknown): %s" % summary

    def collect(self) -> Iterable[Condition]:
        now = time.time()
        data, err = read_json(self.ladder_path)
        if err or not isinstance(data, dict):
            # No ladder on this box = nothing to report. Absent by design is
            # INERT, never a condition and never a clean claim.
            return
        status = data.get("status")
        gen = data.get("generated_at")

        # One reader rule (utils.stamp_age, hfm #6/#2): a stamp AHEAD of the
        # clock, non-finite, missing or not a number cannot say WHEN the
        # verdict was taken, so the verdict is never current (12-18; before,
        # a future stamp gave age < 0 and a missing one skipped the check —
        # both read a frozen verdict as live). The writer always stamps a
        # float, so only a broken or forged file lands here.
        last_status = status if isinstance(status, str) or status is None \
            else repr(status)          # extras stay strict JSON (NaN status)
        clock, age = stamp_age(gen, now)
        if clock != OK:
            yield Condition(
                kind="wan_path_stale",
                subject="wan_path",
                detail=("the path ladder's stamp cannot be judged — %s — "
                        "its last verdict was %r and is NOT current; check "
                        "the box clock (NTP) and the wan_path cron"
                        % (_clock_note(clock, gen, age), last_status)),
                source=self.name,
                extras={"age_s": None, "clock": clock,
                        "last_status": last_status},
            )
            return
        if age > self.stale_after_s:
            yield Condition(
                kind="wan_path_stale",
                subject="wan_path",
                detail=("the path ladder last ran %s (more than %.0f min ago) — "
                        "its last verdict was %r and is NOT current; check the "
                        "wan_path cron"
                        % (stamp_label(gen), self.stale_after_s / 60.0,
                           last_status)),
                source=self.name,
                extras={"age_s": age, "last_status": last_status},
            )
            return

        if status not in ("fail", "concern", "unknown"):
            return

        streak = data.get("unclean_streak")
        held = ""
        if status == "concern":
            if not isinstance(streak, int):
                # An older ladder writes no streak. Absence is NOT permission
                # to suppress — escalate and say the confirm could not run.
                held = " · persistence UNKNOWN (ladder writes no unclean_streak)"
            elif streak < CONCERN_CONFIRM_TICKS:
                # One unclean tick of light loss is a dropped packet, not a
                # degraded path. The row is on disk; only the page is held.
                return

        if isinstance(streak, int) and streak >= CONCERN_CONFIRM_TICKS:
            held = " · unclean for %d consecutive ticks" % streak

        yield Condition(
            kind="wan_path_degraded",
            subject=str(data.get("cause") or "unknown"),
            detail="%s%s%s" % (data.get("message") or "no message",
                               held, self._trace_note(gen, now)),
            source=self.name,
            extras={
                "status": status,
                "cause": data.get("cause"),
                "worst_far_loss_pct": data.get("worst_far_loss_pct"),
                "unclean_streak": streak,
            },
        )
