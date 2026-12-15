"""Render text through the REAL whiptail textbox and return the screen rows.

Why this exists (COMPUTE-1, Fable r3, 2026-12-07): the Compute Workers pane's
tests counted LINES of the text handed to a stand-in dialog, and passed while
the real whiptail screen showed a worker-forged "pass" row — whiptail turns a
literal backslash-n into a line break and word-wraps long lines. A test of a
screen must look at the screen (calibrated_claims coverage #1).

Same argv as ``backend.textbox`` at its minimum size (``--scrolltext
--textbox FILE 22 78``) on a private 24x80 pty; a tiny VT100 interpreter turns
the byte stream into rows. Harness adapted from the Fable r3 reviewer's
``wt.py``. Callers skip when whiptail is not installed (CI images).
"""
from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import shutil
import signal
import struct
import termios
import time

ROWS, COLS = 24, 80

# The capture ends on an OBSERVED screen, not elapsed time (12-14: a fixed
# 1.5 s drain read a loaded box's late draw as a BLANK screen — 5 false FAILs
# in honest_status). Read until the screen shows something and the output has
# then been idle IDLE_S, capped at FIRST_OUTPUT_S. A whiptail that never draws
# still yields a blank screen.
FIRST_OUTPUT_S = 15.0
IDLE_S = 0.5


def available() -> bool:
    return shutil.which("whiptail") is not None


def _screen_of(data: bytes, cols: int) -> list:
    screen = [[" "] * cols for _ in range(ROWS)]
    _feed(screen, [0, 0], data, cols)
    return ["".join(r).rstrip() for r in screen]


def _drain_until_drawn(fd: int, cols: int) -> bytes:
    """Read until the screen SHOWS something and the output has then been idle
    IDLE_S, or FIRST_OUTPUT_S overall. Idle before anything is drawn does not
    end it: whiptail writes a blank backdrop first and the dialog after it
    (2 writes, Fable 12-14) — a stall between them must not read as a blank
    screen."""
    buf, start, last, drawn = b"", time.monotonic(), None, False
    while True:
        now = time.monotonic()
        if now - start > FIRST_OUTPUT_S:
            break
        if drawn and now - last >= IDLE_S:
            break
        r, _, _ = select.select([fd], [], [], 0.05)
        if not r:
            continue
        try:
            d = os.read(fd, 65536)
        except OSError:
            break
        if not d:
            break
        buf += d
        last = time.monotonic()
        drawn = drawn or any(_screen_of(buf, cols))
    return buf


def _feed(screen, cur, data: bytes, cols: int) -> None:
    s, i = data.decode("utf-8", "replace"), 0
    while i < len(s):
        ch = s[i]
        if ch == "\x1b":
            m = re.match(r"\x1b\[([0-9;?]*)([A-Za-z@])", s[i:])
            if m:
                p, c = m.group(1), m.group(2)
                nums = [int(x) if x.isdigit() else 0 for x in p.split(";")] if p else []
                n0 = nums[0] if nums and nums[0] else 1
                if c in "Hf":
                    cur[0] = n0 - 1
                    cur[1] = (nums[1] if len(nums) > 1 and nums[1] else 1) - 1
                elif c == "C":
                    cur[1] += n0
                elif c == "D":
                    cur[1] -= n0
                elif c == "A":
                    cur[0] -= n0
                elif c == "B":
                    cur[0] += n0
                elif c == "K":
                    for x in range(cur[1], cols):
                        screen[cur[0]][x] = " "
                elif c == "J":
                    for row in screen:
                        row[:] = [" "] * cols
                i += len(m.group(0))
                continue
            m = re.match(r"\x1b[()][A-Za-z0-9]|\x1b[=>78DME]", s[i:])
            i += len(m.group(0)) if m else 1
            continue
        if ch == "\r":
            cur[1] = 0
        elif ch == "\n":
            cur[0] += 1
        elif ch == "\b":
            cur[1] -= 1
        elif ord(ch) >= 32:
            if 0 <= cur[0] < ROWS and 0 <= cur[1] < cols:
                screen[cur[0]][cur[1]] = ch
            cur[1] += 1
        cur[0] = max(0, min(ROWS - 1, cur[0]))
        cur[1] = max(0, min(cols, cur[1]))
        i += 1


def render(text: str, tmp_path, title: str = "T", cols: int = COLS,
           box: int = 78) -> list:
    """The 24 screen rows whiptail draws for ``text`` (right-stripped), in a
    ``box``-wide textbox on a ``cols``-wide terminal."""
    f = tmp_path / "pane.txt"
    f.write_text(text)
    pid, fd = pty.fork()
    if pid == 0:  # child: exec whiptail by the resolved absolute path
        os.environ.update(TERM="vt100", LANG="C.UTF-8", LC_ALL="C.UTF-8")
        exe = shutil.which("whiptail")
        os.execv(exe, [exe, "--title", title, "--scrolltext",
                       "--textbox", str(f), "22", str(box)])
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, cols, 0, 0))
        os.kill(pid, signal.SIGWINCH)
        return _screen_of(_drain_until_drawn(fd, cols), cols)
    finally:
        try:
            os.write(fd, b"\r")
        except OSError:
            pass
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        os.close(fd)
