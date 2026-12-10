"""Should this box keep its journal in RAM, and at what cap? (2026-12-09)

update.sh used to install ``96-meshforge-journal-volatile.conf``
(Storage=volatile) unconditionally. At journald's default RuntimeMaxUse —
10% of /run, max 4 GiB — the RAM journal holds an ESTIMATED ~2 h on the
smallest-/run box and ~4.7 h on the next, below the journal windows the
watchdog reads (channel_feed_dark 7 h, mqtt drift 6 h). Operator decision
2026-12-09: floor 7 h; raise the cap up to a ceiling if that reaches the
floor, else REFUSE and keep the SD journal.

The rate is the box's OWN: ``journalctl --header`` gives every journal
file's head/tail realtime timestamp and disk usage, so bytes/hour over the
last 24 h needs no log scan and no number borrowed from another box.
Unmeasurable → ``unknown``: update.sh then changes nothing (hfm #2 — hold
prior state; never install on a guess).

CLI (update.sh): ``python3 -m utils.journal_ram_sizing plan`` prints ONE
line ``<verb> <cap_bytes|-> <reason>``, verb in VERBS.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

#: Hours of journal the RAM journal must hold. Pinned >= every watchdog
#: journal window by tests/test_journal_ram_sizing.py (hfm #5).
MIN_LOOKBACK_H = 7.0
#: journald's own default RuntimeMaxUse: 10% of /run, capped at 4 GiB.
DEFAULT_FRAC = 0.10
DEFAULT_MAX_BYTES = 4 * 1024 ** 3
#: Largest RAM cap this gate will set, as a fraction of /run (journald also
#: keeps RuntimeKeepFree=15% of /run free on its own).
CEILING_FRAC = 0.25
#: Usable share of the cap: journald rotates whole files, and the online
#: file is preallocated, so the retained span is below cap/rate.
MARGIN = 0.8
#: Rate window, and the shortest span a rate may be computed from.
RATE_WINDOW_US = 24 * 3600 * 1_000_000
MIN_SPAN_US = 10 * 60 * 1_000_000

VERBS = ("install-default", "install-cap", "refuse", "unknown")

_MIB = 1024 * 1024
_UNITS = {"B": 1, "K": 1024, "M": _MIB, "G": 1024 ** 3, "T": 1024 ** 4}
_TS = re.compile(r"\(([0-9a-f]+)\)\s*$")
_SIZE = re.compile(r"^([0-9.]+)\s*([BKMGT])?", re.I)


def parse_header(text: str) -> List[Tuple[int, int, int]]:
    """``(head_us, tail_us, bytes)`` per journal file in ``journalctl
    --header`` output. A block missing any of the three is skipped, never
    filled in with a guess."""
    out: List[Tuple[int, int, int]] = []
    for block in re.split(r"\n(?=File path:)", text):
        head = tail = size = None
        for line in block.splitlines():
            key, _, val = line.partition(":")
            key, val = key.strip(), val.strip()
            if key == "Head realtime timestamp":
                m = _TS.search(val)
                head = int(m.group(1), 16) if m else None
            elif key == "Tail realtime timestamp":
                m = _TS.search(val)
                tail = int(m.group(1), 16) if m else None
            elif key == "Disk usage":
                m = _SIZE.match(val)
                if m:
                    size = int(float(m.group(1)) * _UNITS[(m.group(2) or "B").upper()])
        if head is not None and tail is not None and size is not None and tail >= head:
            out.append((head, tail, size))
    return out


def bytes_per_hour(files: List[Tuple[int, int, int]], now_us: int) -> Optional[float]:
    """Journal bytes written per hour over the last RATE_WINDOW_US.

    Each file contributes the share of its bytes whose time span lies inside
    the window (pro rata), so stale disk-era files add nothing and concurrent
    system/user files add up. None = unobservable (no file in the window, or
    under MIN_SPAN_US of history) — never 0, which would read as "quiet"."""
    start = now_us - RATE_WINDOW_US
    total = 0.0
    earliest = None
    for head, tail, size in files:
        lo, hi = max(head, start), min(tail, now_us)
        if hi <= lo:
            continue
        span = tail - head
        total += size * ((hi - lo) / span) if span > 0 else size
        earliest = lo if earliest is None else min(earliest, lo)
    if earliest is None or now_us - earliest < MIN_SPAN_US or total <= 0:
        return None
    return total / ((now_us - earliest) / 3_600_000_000)


def default_cap(run_bytes: int) -> int:
    return int(min(run_bytes * DEFAULT_FRAC, DEFAULT_MAX_BYTES))


@dataclass
class Decision:
    verb: str
    cap_bytes: Optional[int]
    lookback_h: Optional[float]
    reason: str

    def plan_line(self) -> str:
        cap = str(self.cap_bytes) if self.cap_bytes else "-"
        return f"{self.verb} {cap} {self.reason}".replace("\n", " ")


def _hours(cap: float, bph: float) -> float:
    return cap * MARGIN / bph


def decide(*, run_bytes: Optional[int], bph: Optional[float]) -> Decision:
    if not run_bytes or run_bytes <= 0:
        return Decision("unknown", None, None, "/run size unreadable")
    if bph is None or bph <= 0:
        return Decision("unknown", None, None,
                        "journal write rate unmeasurable (no header span in the last 24 h)")
    rate = f"{bph / _MIB:.1f} MiB/h"
    d_cap = default_cap(run_bytes)
    d_h = _hours(d_cap, bph)
    if d_h >= MIN_LOOKBACK_H:
        return Decision("install-default", None, d_h,
                        f"default cap {d_cap // _MIB} MiB holds ~{d_h:.1f} h at {rate} "
                        f"(floor {MIN_LOOKBACK_H:g} h)")
    need = math.ceil(MIN_LOOKBACK_H * bph / MARGIN / _MIB) * _MIB
    ceiling = int(run_bytes * CEILING_FRAC)
    if need <= ceiling:
        return Decision("install-cap", need, _hours(need, bph),
                        f"default {d_cap // _MIB} MiB holds only ~{d_h:.1f} h at {rate}; "
                        f"RuntimeMaxUse={need // _MIB}M reaches the {MIN_LOOKBACK_H:g} h floor")
    c_h = _hours(ceiling, bph)
    return Decision("refuse", None, c_h,
                    f"even {ceiling // _MIB} MiB ({CEILING_FRAC:.0%} of /run) holds only "
                    f"~{c_h:.1f} h at {rate} < the {MIN_LOOKBACK_H:g} h floor; keep the SD journal")


def _measure() -> Decision:
    try:
        st = os.statvfs("/run")
        run_bytes = st.f_blocks * st.f_frsize
    except OSError:
        run_bytes = None
    try:
        proc = subprocess.run(["journalctl", "--header", "--no-pager"],
                              capture_output=True, text=True, timeout=30)
        text = proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        text = ""
    bph = bytes_per_hour(parse_header(text), int(time.time() * 1_000_000))
    return decide(run_bytes=run_bytes, bph=bph)


def main(argv: List[str]) -> int:
    if argv[1:] != ["plan"]:
        print("usage: python3 -m utils.journal_ram_sizing plan", file=sys.stderr)
        return 2
    print(_measure().plan_line())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
