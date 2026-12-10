"""journal_coverage — how far back does this box's journal reach WITHOUT a hole?

A reader for "could the journal have held the evidence?" (honest_failure_
modes #2) over the box's WHOLE journal. The old question — "is there any
entry at or before now-W?" — answers yes ACROSS a hole: a box whose
RAM-journal era was lost still has disk-era files in /var/log/journal, so a
line from before the hole says "covered" while the window itself holds only
minutes of journal.

Live reproduction 2026-12-10 (after the dbus reboots): moc2 boot -1 ended
12-09 11:59:17, boot 0 began 12-10 08:10:09 — a 20 h hole — and
``channel_feed_dark`` fired on a 55-minute-old journal. moc5: 17.9 h.

The answer here is the start of the NEWEST CONTIGUOUS run of boots, read from
``journalctl --list-boots -o json`` (systemd 252 and 257 both emit it,
measured three fleet boxes 12-10; 34-85 ms warm, 1.9 s cold on a 1 GB
journal). Boots are contiguous when the newer boot's start follows the older
boot's last entry by at most ``MAX_BOOT_GAP_S`` — and by at most
``MAX_BOOT_OVERLAP_S`` BEFORE it: on these RTC-less Pis a healthy reboot's
first entry can predate the old boot's last (the manager box 12-10: −12 s
and −3 s). Anything else breaks the run.

⚠️ ONE ANCHOR RULE FOR EVERY BOOT (Fable r2 I1, 2026-12-10). Journal
timestamps are wall-clock, and wall-clock is forgeable here
(honest_failure_modes #6): an RTC-less box off for 20 h restores its SAVED
clock, so a boot's first entry lands seconds after the previous boot's last
(gap ~0) and NTP then steps forward INSIDE that boot — a hole no boot
boundary shows. A boot's start is therefore never its ``first_entry`` alone
but the later of that and its MONOTONIC anchor, which no clock step moves:

* the running boot: ``now - CLOCK_BOOTTIME``;
* an older boot: its last entry's ``__REALTIME_TIMESTAMP -
  __MONOTONIC_TIMESTAMP`` (``journalctl -b <id> -n 1``; measured 0.2-0.9 s
  cold per boot on moc3's 1 GB journal). Asked ONLY while the run does not
  yet cover the window — the common case (newest boot older than the
  window) asks none — under one shared ``ANCHOR_BUDGET_S``. An older boot
  that cannot be anchored is NEVER chained: the run stops before it.

Every failure here SHORTENS the run, so the consumer answers "cannot judge",
never a false dark — with ONE bounded exception (Fable r3 N1, fuzz): an
older boot that never reached NTP carries a forged-behind clock, so its
anchor is forged with it and the hole before it is under-measured by that
offset. The next link must still be ≤ ``MAX_BOOT_GAP_S``, so the error is
bounded (fuzz worst case ~30 min bridged instead of 15) — immaterial against
a 6 h window. The same boot can also read a HEALTHY box as "hole" (fuzz
1.2 %, the safe direction; unclean power-off + never-synced boot).

Residuals (named, not handled): a hole INSIDE one boot from journald itself
(restarted on a volatile store mid-boot) is invisible to --list-boots; a boot
that never reached NTP stamps every entry from one forged clock, which the
anchor cannot see. ``watchdog_probe_core._journal_head_ts`` is a SECOND
``--list-boots`` reader (USER journal head, frozen-vs-runtime files, its own
300 s ``JOURNAL_CONTINUOUS_GAP_S``) — a different question today; folding it
onto this one is recorded next-slice work (Fable r2 N4).
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from typing import Callable, Optional, Tuple

# Measured 12-10 fleet reboots: 49-263 s power-off-to-first-entry. 15 min
# bridges a slow boot with margin; a lost RAM era is hours (moc2 20 h).
MAX_BOOT_GAP_S = 900.0
# Measured healthy overlap on the manager box 12-10: 12 s. 2 min of margin.
MAX_BOOT_OVERLAP_S = 120.0
# Total wall budget for older-boot anchor queries in ONE coverage answer.
ANCHOR_BUDGET_S = 10.0

_US = 1_000_000.0
_BOOT_ID = re.compile(r"^[0-9a-f]{32}$")

AnchorFn = Callable[[dict], Tuple[str, Optional[float]]]


def read_boots_status(
    *, journalctl_path: str = "journalctl",
) -> Tuple[str, Optional[list]]:
    """(reason, boots). reason is "ok" or WHY the listing is unreadable —
    every swallow carries a witness (honest_failure_modes #9)."""
    try:
        proc = subprocess.run(
            [journalctl_path, "--list-boots", "-o", "json", "--no-pager"],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return "journalctl --list-boots timeout (10 s)", None
    except (FileNotFoundError, OSError) as exc:
        return f"journalctl --list-boots not runnable ({type(exc).__name__})", None
    if proc.returncode != 0:
        return f"journalctl --list-boots rc={proc.returncode}", None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return "journalctl --list-boots output unparseable", None
    if not isinstance(data, list):
        return "journalctl --list-boots output not a list", None
    return "ok", data


def read_boots(*, journalctl_path: str = "journalctl") -> Optional[list]:
    """``journalctl --list-boots -o json`` as a list, or None when unreadable."""
    return read_boots_status(journalctl_path=journalctl_path)[1]


def live_anchor_fn(
    *, journalctl_path: str = "journalctl", budget_s: float = ANCHOR_BUDGET_S,
) -> AnchorFn:
    """An anchor reader for older boots sharing ONE wall budget (monotonic)."""
    deadline = time.monotonic() + budget_s

    def anchor(boot: dict) -> Tuple[str, Optional[float]]:
        bid = boot.get("boot_id") if isinstance(boot, dict) else None
        if not isinstance(bid, str) or not _BOOT_ID.match(bid):
            return "boot id malformed", None
        left = deadline - time.monotonic()
        if left <= 0:
            return f"anchor budget ({budget_s:.0f} s) spent", None
        try:
            proc = subprocess.run(
                [journalctl_path, "-b", bid, "-n", "1", "-o", "json",
                 "--output-fields=__MONOTONIC_TIMESTAMP", "--no-pager", "-q"],
                capture_output=True, text=True, timeout=left,
            )
        except subprocess.TimeoutExpired:
            return "anchor query timeout", None
        except (FileNotFoundError, OSError) as exc:
            return f"anchor query not runnable ({type(exc).__name__})", None
        if proc.returncode != 0:
            return f"anchor query rc={proc.returncode}", None
        try:
            entry = json.loads(proc.stdout.strip().splitlines()[-1])
            rt = int(entry["__REALTIME_TIMESTAMP"])
            mono = int(entry["__MONOTONIC_TIMESTAMP"])
        except (ValueError, KeyError, TypeError, IndexError):
            return "anchor entry unparseable", None
        if mono < 0:
            return "anchor monotonic negative", None
        return "ok", (rt - mono) / _US
    return anchor


def _span(boot) -> Optional[tuple]:
    """(index, first_s, last_s) or None when the entry is not a sane boot."""
    if not isinstance(boot, dict):
        return None
    idx = boot.get("index")
    first = boot.get("first_entry")
    last = boot.get("last_entry")
    for v in (idx, first, last):
        if isinstance(v, bool) or not isinstance(v, int):
            return None
    if first > last:
        return None
    return idx, first / _US, last / _US


def _walk(
    boots,
    *,
    newest_boot_not_before: Optional[float] = None,
    anchor_fn: Optional[AnchorFn] = None,
    stop_at: Optional[float] = None,
) -> Tuple[Optional[float], str, Optional[tuple]]:
    """(run_start, why_the_walk_stopped, newest_span).

    why: ``listing`` (reached the oldest boot), ``covered`` (start reached
    ``stop_at``; no further anchors asked), ``hole``, ``malformed older
    boot``, ``anchor: <reason>``; or, with run_start None, why there is no
    answer at all.
    """
    if not isinstance(boots, list) or not boots:
        return None, "journal boot listing empty", None
    indexed = {}
    for b in boots:
        idx = b.get("index") if isinstance(b, dict) else None
        if isinstance(idx, bool) or not isinstance(idx, int):
            return None, "journal boot listing malformed", None
        if idx in indexed:
            return None, "journal boot listing malformed (duplicate)", None
        indexed[idx] = b
    order = sorted(indexed, reverse=True)
    raw = indexed[order[0]]
    newest = _span(raw)
    if newest is None:
        f, la = raw.get("first_entry"), raw.get("last_entry")
        if (isinstance(f, int) and isinstance(la, int)
                and not isinstance(f, bool) and not isinstance(la, bool)
                and f > la):
            return None, "clock stepped back inside the running boot", None
        return None, "journal boot listing malformed", None
    start = newest[1]
    if newest_boot_not_before is not None and start < newest_boot_not_before:
        start = newest_boot_not_before
    for idx in order[1:]:
        if stop_at is not None and start <= stop_at:
            return start, "covered", newest
        prev = _span(indexed[idx])
        if prev is None:
            return start, "malformed older boot", newest
        prev_start = prev[1]
        if anchor_fn is not None:
            why, anchored = anchor_fn(indexed[idx])
            if not _finite(anchored):
                if why == "ok":
                    why = "anchor not a finite time"
                return start, f"anchor: {why}", newest
            prev_start = max(prev_start, anchored)
        if prev_start > start or prev_start > prev[2] + MAX_BOOT_OVERLAP_S:
            return start, "malformed older boot", newest
        gap = start - prev[2]
        if not (-MAX_BOOT_OVERLAP_S <= gap <= MAX_BOOT_GAP_S):
            return start, "hole", newest
        start = prev_start
    return start, "listing", newest


def contiguous_run_start(
    boots, *, newest_boot_not_before: Optional[float] = None,
    anchor_fn: Optional[AnchorFn] = None,
) -> Optional[float]:
    """Epoch seconds where the newest contiguous journal run begins (None
    when unknown). The run start only ever moves EARLIER."""
    return _walk(boots, newest_boot_not_before=newest_boot_not_before,
                 anchor_fn=anchor_fn)[0]


def _boot_age_s() -> Optional[float]:
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None


def _finite(x) -> bool:
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def journal_coverage(
    window_s: float,
    *,
    now: Optional[float] = None,
    boots=None,
    boot_age_s: Optional[float] = None,
    anchor_fn: Optional[AnchorFn] = None,
    journalctl_path: str = "journalctl",
) -> Tuple[Optional[bool], str]:
    """(verdict, reason). True when the newest contiguous run starts at or
    before now-window_s; False when it demonstrably does not; None when
    unobservable.

    LIVE (``now`` None): the boot age and the older-boot anchors are read
    here, from the box itself. An injected ``now`` is a pure-timeline test:
    neither is read unless injected — a live clock beside a fake ``now``
    would pair two different clocks.
    """
    if not _finite(window_s) or window_s < 0:
        return None, "coverage window not a finite duration"
    live = now is None
    if boots is None:
        reason, boots = read_boots_status(journalctl_path=journalctl_path)
        if boots is None:
            return None, reason
    if boot_age_s is None and live:
        boot_age_s = _boot_age_s()
        if boot_age_s is None:
            return None, "box boot age (CLOCK_BOOTTIME) unreadable"
    if boot_age_s is not None and (not _finite(boot_age_s) or boot_age_s < 0):
        return None, "box boot age not a finite duration"
    if anchor_fn is None and live:
        anchor_fn = live_anchor_fn(journalctl_path=journalctl_path)
    ts_now = time.time() if live else now
    window_start = ts_now - window_s
    start, why, newest = _walk(
        boots,
        newest_boot_not_before=(
            ts_now - boot_age_s if boot_age_s is not None else None),
        anchor_fn=anchor_fn,
        stop_at=window_start,
    )
    if start is None:
        return None, why
    if start > ts_now + MAX_BOOT_OVERLAP_S:
        return None, "journal run starts in the future (clock stepped back)"
    stale = ts_now - newest[2]
    if stale > MAX_BOOT_GAP_S:
        return False, (f"newest journal entry is {stale / 3600.0:.1f}h old — "
                       "the journal is not current")
    span_h = max(0.0, ts_now - start) / 3600.0
    if start <= window_start:
        # The walk stops once covered, so this is a LOWER bound.
        return True, f"journal unbroken for ≥{span_h:.1f}h"
    if why == "hole":
        tail = "a hole before that: lost RAM journal or power-off"
    elif why == "listing":
        return False, f"journal holds only {span_h:.1f}h — all it has"
    elif why.startswith("anchor: "):
        tail = f"older boot not anchorable, so not counted: {why[8:]}"
    else:
        tail = why
    return False, f"journal unbroken for only {span_h:.1f}h — {tail}"


def journal_reaches_back(window_s: float, **kw) -> Optional[bool]:
    """The verdict alone — see ``journal_coverage``."""
    return journal_coverage(window_s, **kw)[0]
