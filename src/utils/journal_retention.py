"""journal_retention — how many hours does this box's RAM journal hold?

Journald slice B-2 (2026-12-10). The 96/97 drop-ins move the journal into
RAM (/run/log/journal) with a size cap; the question an operator needs
answered before rolling that cap is "how far back does it actually reach?"
— MEASURED, not forecast from a rate (the 12:33 forecast for moc was wrong).

Read in MONOTONIC time only, so no clock step on an RTC-less Pi can forge it
(honest_failure_modes #6): the oldest retained entry of the running boot
carries ``__MONOTONIC_TIMESTAMP`` = seconds since boot.

* oldest within ``ROTATED_AFTER_S`` of boot → journald has dropped nothing
  yet: the journal holds the whole boot, a LOWER bound ("≥ X h since boot").
  Measured 2026-12-10: 3.4-8.1 s on moc / moc2 / moc4 (systemd 257 + 252).
* oldest later, but the store still holds the "Journal started" record that
  opened it (within ``ROTATED_AFTER_S`` after the oldest entry) → journald
  STARTED on this store mid-boot (the 96 drop-in + a journald restart — the
  planned roll itself; review r1 #1) and has dropped nothing since: a lower
  bound "since journald started". Measured 12-10: that record lands 0.05 s
  after the oldest entry (moc 8.058 / 8.111 s, moc4 3.41 / 3.46 s).
* oldest later and no such record → journald has dropped entries: it holds
  ``now - oldest`` — a MEASURED capacity under the current log rate (a burst
  shrinks it, so it is a reading of now, not a promise).
* no files under /run/log/journal → the journal is on the SD card.
* anything unreadable → UNKNOWN, never a reading (#2).

Every misread left goes the SAFE way: a rotation that happens to cut just
before a later "Journal started" reads as a lower bound of the same hours.
BELIEVED, not observed: a mid-boot switch writes its "Journal started" into
the new runtime store (no box was restarted to see it; the boot case is
measured).

Observe only: no watchdog signal, no alarm (feedback 09-30: observe before
alarm). Consumers: the CLI (``python3 -m utils.journal_retention``) and the
TUI Platform Posture ▸ Update Readiness line.
"""

from __future__ import annotations

import json
import math
import os
import re
import selectors
import subprocess
import time
from typing import NamedTuple, Optional, Tuple

# Kernel messages reach the journal from monotonic ~0; measured oldest
# entries 3.4-8.1 s on three un-rotated boxes. journald drops whole archived
# files (8 MiB each on the fleet), so a rotated journal's oldest entry jumps
# by hours. 5 min separates the two with a wide margin either side.
ROTATED_AFTER_S = 300.0

# SD_MESSAGE_JOURNAL_START — journald's "Journal started" record.
JOURNAL_START_ID = "f77379a8490b408bbe5f6940505a777b"

RUN_DIR = "/run/log/journal"
READ_TIMEOUT_S = 10.0
# One JSON entry with one output field is ~200 bytes; 1 MiB without a
# newline is not journalctl output (Fable r3 #8).
MAX_LINE_BYTES = 1 << 20
_NOT_READABLE = ("not readable as this user (needs root or the adm / "
                 "systemd-journal group)")
_NO_ENTRIES = "no entries for the running boot"


class Retention(NamedTuple):
    state: str              # "not_rotated" | "rotating" | "sd" | "unknown"
    hours: Optional[float]  # None unless a reading exists
    text: str


def _num(x) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x) and x >= 0
    except OverflowError:           # an int past float range (Fable r2 #6)
        return False


def judge_retention(*, runtime_files: Optional[bool],
                    oldest_mono_s, now_mono_s, why: str = "",
                    era_start_mono_s=None, era_why: str = "") -> Retention:
    """Pure classification. ``runtime_files`` is None when /run/log/journal
    could not be listed; times are monotonic seconds since boot; ``why``
    names the read failure behind a missing value (#9 witness).

    ``era_start_mono_s`` is the earliest retained "Journal started" record
    (None = none retained when ``era_why`` is "ok"; otherwise the read
    failed for the reason ``era_why`` gives). Only consulted when the oldest
    entry is past ``ROTATED_AFTER_S``."""
    tail = f" ({why})" if why else ""
    if runtime_files is None:
        return Retention("unknown", None,
                         "UNKNOWN — runtime journal unreadable" + tail)
    if runtime_files is False:
        return Retention("sd", None,
                         "on the SD card (no RAM journal on this box)")
    if runtime_files is not True:   # a strict tri-state (Fable r2 #6)
        return Retention("unknown", None,
                         "UNKNOWN — runtime journal state malformed")
    if not _num(now_mono_s):
        return Retention("unknown", None,
                         "UNKNOWN — monotonic now unreadable")
    if not _num(oldest_mono_s):
        return Retention("unknown", None,
                         "UNKNOWN — RAM journal oldest entry unreadable" + tail)
    if oldest_mono_s > now_mono_s:
        return Retention("unknown", None,
                         "UNKNOWN — RAM journal oldest entry after now")
    if oldest_mono_s <= ROTATED_AFTER_S:
        h = (now_mono_s - oldest_mono_s) / 3600.0
        return Retention("not_rotated", h,
                         f"RAM, nothing dropped yet: holds ≥{h:.1f} h "
                         "(since boot — a lower bound, not its capacity)")
    h = (now_mono_s - oldest_mono_s) / 3600.0
    into = oldest_mono_s / 3600.0
    if era_why != "ok":
        return Retention("unknown", None,
                         f"UNKNOWN — oldest entry is {into:.1f} h into the "
                         "boot and journald's start record is unreadable: "
                         "cannot tell rotated from started late "
                         f"({era_why or 'not read'})")
    if era_start_mono_s is not None:
        if not _num(era_start_mono_s) or era_start_mono_s < oldest_mono_s:
            return Retention("unknown", None,
                             "UNKNOWN — journald start record inconsistent "
                             "with the oldest entry")
        if era_start_mono_s - oldest_mono_s <= ROTATED_AFTER_S:
            return Retention("not_rotated", h,
                             f"RAM, nothing dropped yet: holds ≥{h:.1f} h "
                             f"(since journald started {into:.1f} h into the "
                             "boot — a lower bound, not its capacity)")
    return Retention("rotating", h,
                     f"RAM, rotating: holds {h:.1f} h now "
                     "(measured; a log burst shrinks it)")


def _runtime_files(run_dir: str) -> Tuple[Optional[bool], str]:
    """Any ``*.journal`` file one level under ``run_dir`` (the machine-id
    directory). Absent dir = no RAM journal; unlistable or every file
    unreadable = unknown, with the cause named (r1 #3)."""
    found = readable = 0
    try:
        with os.scandir(run_dir) as top:
            subdirs = [e.path for e in top if e.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return False, "ok"
    except OSError as exc:
        return None, f"{run_dir} not listable ({type(exc).__name__})"
    try:
        for d in subdirs:
            with os.scandir(d) as inner:
                for e in inner:
                    if e.name.endswith(".journal"):
                        found += 1
                        readable += os.access(e.path, os.R_OK)
    except PermissionError:
        # the real machine-id dir is root:systemd-journal 2750 (Fable r4 N-1)
        return None, _NOT_READABLE
    except OSError as exc:
        # a subdir that vanished mid-walk is a degraded read, never "no RAM
        # journal" (Fable r3 #3)
        return None, f"journal dir changed while listed ({type(exc).__name__})"
    if not found:
        return False, "ok"
    if readable < found:
        # ANY unreadable file is a blind spot: journalctl may skip it and
        # read a later file as the "oldest" entry (Fable r2 #7)
        return None, f"{found - readable} of {found} journal file(s) {_NOT_READABLE}"
    return True, "ok"


def _first_line(argv, timeout_s: float) -> Tuple[Optional[str], str]:
    """The first stdout line of ``argv`` — then the process is killed, so a
    large journal never streams in full. (line, "ok") or (None, why)."""
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError as exc:
        return None, f"journalctl not runnable ({type(exc).__name__})"
    deadline = time.monotonic() + timeout_s
    buf = b""
    sel = selectors.DefaultSelector()
    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        while b"\n" not in buf:
            left = deadline - time.monotonic()
            if left <= 0 or not sel.select(left):
                return None, f"journalctl timeout ({timeout_s:g} s)"
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            buf += chunk
            if b"\n" not in buf and len(buf) > MAX_LINE_BYTES:
                return None, "journalctl first line too long"
        if b"\n" in buf:
            return buf.split(b"\n", 1)[0].decode("utf-8", "replace"), "ok"
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return None, f"journalctl timeout ({timeout_s:g} s)"
        if rc != 0:
            return None, f"journalctl rc={rc}"
        if buf.strip():
            return buf.decode("utf-8", "replace"), "ok"
        return None, _NO_ENTRIES
    finally:
        sel.close()
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        proc.stdout.close()


_DIGITS = re.compile(r"[0-9]{1,20}")


def _parse_mono(line: str) -> Optional[float]:
    """journalctl's JSON carries the field as a decimal STRING; anything
    else (a bool, a float, a list, absurd nesting) is unparseable."""
    try:
        raw = json.loads(line)["__MONOTONIC_TIMESTAMP"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    if not isinstance(raw, str) or not _DIGITS.fullmatch(raw):
        return None
    return int(raw) / 1_000_000.0


def _query(journalctl_path: str, run_dir: str, *match: str):
    return [journalctl_path, "--directory", run_dir, "-b", "0", "-o", "json",
            "--output-fields=__MONOTONIC_TIMESTAMP", "--no-pager", "-q",
            *match]


def read_retention(*, run_dir: Optional[str] = None,
                   journalctl_path: str = "journalctl",
                   now_mono_s: Optional[float] = None,
                   timeout_s: float = READ_TIMEOUT_S) -> Retention:
    """Read this box's RAM-journal retention, live. ``now_mono_s`` defaults
    to CLOCK_MONOTONIC — the clock ``__MONOTONIC_TIMESTAMP`` is on.
    ``run_dir`` defaults to ``RUN_DIR`` read at CALL time (the test suite
    pins it off the box)."""
    if run_dir is None:
        run_dir = RUN_DIR
    if not _num(timeout_s) or timeout_s <= 0 or timeout_s > 3600:
        # Fable r3 #9 / r4 N-5: a caller bug, named as one, value not echoed
        return Retention("unknown", None,
                         "UNKNOWN — journalctl timeout is not a usable duration")
    if now_mono_s is None:
        now_mono_s = time.monotonic()
    files, why = _runtime_files(run_dir)
    if not files:
        return judge_retention(runtime_files=files, oldest_mono_s=None,
                               now_mono_s=now_mono_s, why=why)
    t0 = time.monotonic()
    line, why = _first_line(_query(journalctl_path, run_dir), timeout_s)
    oldest = None
    if line is not None:
        oldest = _parse_mono(line)
        if oldest is None:
            why = "journalctl output unparseable"
    era_start, era_why = None, ""
    if oldest is not None and oldest > ROTATED_AFTER_S:
        # Only now: did journald START on this store mid-boot? (r1 #1)
        left = timeout_s - (time.monotonic() - t0)
        if left <= 0:
            era_why = f"journalctl timeout ({timeout_s:g} s)"
        else:
            eline, era_why = _first_line(
                _query(journalctl_path, run_dir,
                       f"MESSAGE_ID={JOURNAL_START_ID}"), left)
            if eline is None and era_why == _NO_ENTRIES:
                era_why = "ok"
            elif eline is not None:
                era_start = _parse_mono(eline)
                if era_start is None:
                    era_why = "journalctl output unparseable"
    return judge_retention(runtime_files=True, oldest_mono_s=oldest,
                           now_mono_s=now_mono_s, why=why,
                           era_start_mono_s=era_start, era_why=era_why)


def main(argv=None) -> int:
    """``python3 -m utils.journal_retention`` — one line; exit 0 = a reading
    (or the SD journal), 2 = UNKNOWN (never a pass)."""
    r = read_retention()
    print(f"Journal:  {r.text}")
    return 2 if r.state == "unknown" else 0


if __name__ == "__main__":
    raise SystemExit(main())
