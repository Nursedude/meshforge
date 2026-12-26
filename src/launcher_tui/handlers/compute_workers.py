"""Compute Workers — COMPUTE-1's TUI surface over ``scripts/compute_job.py status``.

A SURFACE, never a second reader: the pane runs the CLI's own ``status`` in a
child process and shows exactly what it printed. The script is never imported
here — its import guard ``os._exit(2)``s, which would take the TUI down with
it. Anything that keeps the pane from getting that text is UNKNOWN, never a
blank pane and never "no workers" (honest_failure_modes #1/#2).

Read-only: enroll and run stay in the CLI (they ssh and take minutes).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import unicodedata
from pathlib import Path

from handler_protocol import BaseHandler
from utils import compute_job as cj

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "compute_job.py"
STATUS_TIMEOUT_S = 30
TITLE = "Compute Workers"

# Wrapped to the live box width by _footer(). No bare "UNKNOWN" here: tui_leaf_walk reads that word as the screen admitting it
# could not see, so a healthy pane would score as blind (Fable r3 I3).
_FOOTER = (
    "\n\nA verdict counts only for its exact tree + env.\n"
    "pass / fail: the witness matched the job and the suite ran.\n"
    "refused / unjudged: no suite verdict - never a pass, never a fail.\n"
    "Run a job from a shell: scripts/compute_job.py run NAME [TEST ...]\n"
    "Run every test on all workers: scripts/compute_job.py suite"
)


def _printable(raw: bytes) -> str:
    """Decode the child's bytes; keep LF; print every other control char and
    every backslash as <U+XXXX> — whiptail turns a literal backslash-n into a
    line break (Fable r3). Bytes, not text=True: universal-newline decoding
    would turn a CR into a line break before we could see it. Defence in
    depth: the CLI already escapes its own fields."""
    text = (raw or b"").decode("utf-8", errors="replace")
    return "".join(
        ch if ch == "\n" or (ch != "\\" and unicodedata.category(ch)[0] != "C"
                             and unicodedata.category(ch) not in ("Zl", "Zp"))
        else f"<U+{ord(ch):04X}>"
        for ch in text)


#: Narrowest screen this pane draws verdicts on — the CLI's own minimum, read
#: from the one constant both sides share. Below it the pane refuses.
MIN_TEXT_COLS = cj.MIN_STATUS_WIDTH
#: Render attempts when the terminal changes size while the child runs.
_RENDER_TRIES = 3
#: Columns kept free on the right of every line (a multi-column glyph, a
#: terminal that counts the marker differently): never draw to the edge.
_MARGIN = 2


def _unknown(msg: str, width: int) -> str:
    """The pane's own UNKNOWN text: printable ASCII (a C locale draws a dash
    as byte garbage) and wrapped to the box, so all of it is seen — the
    operator must not have to leave the app to learn why (Fable r6, MF018)."""
    flat = "".join(c if " " <= c <= "~" else ("-" if c == "\u2014" else
                   " " if c.isspace() else f"<U+{ord(c):04X}>")
                   for c in "UNKNOWN - " + msg)
    return textwrap.fill(flat, max(width, 20), break_long_words=True)


def status_text(width: int, timeout: int = STATUS_TIMEOUT_S) -> str:
    """The CLI's status output rendered to ``width``, or text that starts
    with UNKNOWN."""
    if width < MIN_TEXT_COLS:
        return _unknown(f"the terminal is too narrow: the box shows "
                        f"{width + _MARGIN} columns and verdicts need "
                        f"{MIN_TEXT_COLS + _MARGIN} to be drawn without "
                        "wrapping. Widen the terminal and open this again.",
                        max(width, 20))
    cmd = [sys.executable, str(SCRIPT), "status", "--width", str(width)]
    # UTF-8 whatever the TUI's locale: a non-UTF-8 stdout makes the CLI fall
    # back to backslash escapes, and the lines grow past the width (Fable r4)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        return _unknown(f"status did not answer within {timeout}s", width)
    except (subprocess.SubprocessError, OSError) as e:
        return _unknown(f"status could not run: {e}", width)
    out = _printable(r.stdout).strip()
    if r.returncode != 0 or not out:
        detail = _printable(r.stderr).strip() or out or "no output"
        # the CLI already says UNKNOWN on its own errors — say it once (r1 N5)
        for cli_prefix in ("UNKNOWN \u2014 ", "UNKNOWN - "):
            detail = detail.removeprefix(cli_prefix)
        return _unknown(f"status exit {r.returncode}: {detail}", width)
    return out


def _footer(width: int) -> str:
    return "\n\n" + "\n".join(
        textwrap.fill(p, width) for p in _FOOTER.strip().split("\n"))


class ComputeWorkersHandler(BaseHandler):
    """Enrolled radio-less compute workers and each one's last verdict."""

    handler_id = "compute_workers"
    menu_section = "fleet"

    def menu_items(self):
        return [
            ("compute_workers",
             "Compute Workers     Enrolled workers; last verdict each", None),
        ]

    def execute(self, action):
        if action == "compute_workers":
            # textbox scrolls: a msgbox cuts the tail — the last workers and
            # the footer — off a 24x80 terminal (r1 N6)
            self.ctx.dialog.textbox(TITLE, self.render())

    def render(self) -> str:
        """Render to the box as it is NOW (phone SSH, split pane), never to a
        guessed width — a narrower box re-wraps (Fable r4). The width is
        measured again AFTER the child returns: a resize while it ran would
        hand text wrapped for the old box to a narrower one (Fable r5). The
        window left is the few ms between this last measure and whiptail
        reading the size itself; a resize while the box is SHOWN clips, it
        does not re-wrap (observed, Fable r5)."""
        dialog = self.ctx.dialog
        for _ in range(_RENDER_TRIES):
            width = dialog.textbox_text_columns() - _MARGIN
            text = status_text(width)
            if dialog.textbox_text_columns() - _MARGIN == width:
                if not text.startswith("UNKNOWN"):
                    text += _footer(width)
                return text
        return _unknown("the terminal kept changing size while the pane "
                        "rendered. Open it again once the window is still.",
                        max(width, 20))
