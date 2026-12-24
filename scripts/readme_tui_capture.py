#!/usr/bin/env python3
"""Render TUI screens to SVG for the README — real whiptail, no live box.

ROADMAP DOC-SHOW slice 3, the CI-only part (operator 12-08 README grilling,
`.claude/plans/doc_show_grilling_2026_12_08.md`): "TUI captures are text
rendered to SVG (`tui_smoke` + `freeze`), on CI from Demo Mode, never from a
live box."

How a screen becomes a picture:

1. ``scripts/tui_smoke.py`` builds the screen's choice list from the SAME
   code the launcher uses and draws it with REAL whiptail in a PTY. It never
   dispatches — no handler's ``execute()`` runs, nothing is restarted.
2. The bytes whiptail painted before Enter are fed to ``pyte`` (a VT100
   emulator) to get the settled screen as a cell grid with colours.
3. The grid is written as a plain SVG (one rect per background run, one
   ``<text>`` per foreground run). No timestamp is embedded, so the same
   whiptail + the same menu give a byte-identical file.

Why not ``freeze`` (charmbracelet), the design's named renderer: freeze
renders a LINEAR ANSI stream (code, or a command's scrolling output).
whiptail is a full-screen newt app — cursor addressing, an alternate
charset for the box lines, a teardown on exit — so freeze would need a
screen snapshot first anyway, which is exactly pyte's job. Doing the last
step in Python too keeps it to one pip package (no Go toolchain on CI) and
makes the output deterministic. Labelled as a deviation from the design.

Demo posture: nothing here reads a box. The main menu's subtitle is the
launcher's own no-environment fallback ("Network Operations Center"), the
string a fresh box shows before any service state is known, and the
registry is built with no deployment profile. Every rendered screen is
scanned for an operator LAN address (MF015, the ONE regex in
scripts/roadmap.py), the MF014 hostname patterns in scripts/lint.py, and this
machine's own hostname; a hit refuses to write the file.

Usage:
    python3 scripts/readme_tui_capture.py                       # main menu
    python3 scripts/readme_tui_capture.py --screens main,dashboard
    python3 scripts/readme_tui_capture.py --out-dir /tmp/caps --size 30x100

Needs: whiptail, pyte (``pip install pyte``). Exit 0 = every requested
screen written; 1 = a screen failed to render or carried a leak; 2 =
UNKNOWN, the driver could not run (no whiptail, no pyte, unknown screen).
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import sys
from pathlib import Path
from xml.sax.saxutils import escape

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
DEFAULT_OUT = REPO / "docs" / "img" / "readme"
DEFAULT_SIZE = (30, 100)
CAPTURE_TERM = "xterm-256color"

#: Subtitle the launcher shows when it has no environment state yet
#: (MeshForgeLauncher._get_menu_status_hint's fallback) — the demo posture.
DEMO_STATUS_HINT = "Network Operations Center"

# ---------------------------------------------------------------- palette
# pyte reports SGR colours by name; whiptail (newt) only uses the 8 basic
# colours plus bold. VGA-style values, so the picture reads like a console.
_PALETTE = {
    "black": "#000000", "red": "#aa0000", "green": "#00aa00",
    "brown": "#aa5500", "blue": "#0000aa", "magenta": "#aa00aa",
    "cyan": "#00aaaa", "white": "#aaaaaa",
    "brightblack": "#555555", "brightred": "#ff5555",
    "brightgreen": "#55ff55", "brightbrown": "#ffff55",
    "brightyellow": "#ffff55", "brightblue": "#5555ff",
    "brightmagenta": "#ff55ff", "brightcyan": "#55ffff",
    "brightwhite": "#ffffff",
}
_DEFAULT_FG = "#aaaaaa"
_DEFAULT_BG = "#000000"
CELL_W = 8.4
CELL_H = 17
FONT_SIZE = 14


def _colour(name, default, bright=False):
    if not name or name == "default":
        return default
    if bright and not name.startswith("bright") and ("bright" + name) in _PALETTE:
        name = "bright" + name
    if name in _PALETTE:
        return _PALETTE[name]
    # pyte passes 256-colour / truecolour values as 6 hex digits.
    if len(name) == 6 and all(c in "0123456789abcdefABCDEF" for c in name):
        return "#" + name.lower()
    return default


def _cell_style(ch):
    """(fg, bg) hex for one pyte Char, with reverse and bold applied."""
    fg = _colour(ch.fg, _DEFAULT_FG, bright=ch.bold)
    bg = _colour(ch.bg, _DEFAULT_BG)
    if ch.reverse:
        fg, bg = bg, fg
    return fg, bg


# ------------------------------------------------------------ grid -> svg

def _chunks(row, start, end):
    """(column, text) for each chunk of row[start:end] split on 2+ spaces."""
    text = "".join(c[0] for c in row[start:end])
    out = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] == " ":
            i += 1
        if i >= n:
            break
        j = i
        while j < n and not (text[j] == " " and (j + 1 >= n or text[j + 1] == " ")):
            j += 1
        out.append((start + i, text[i:j]))
        i = j
    return out


def grid_to_svg(grid, title):
    """Render a cell grid to an SVG string.

    ``grid`` is a list of rows; each row a list of (char, fg, bg) — plain
    tuples so this is testable without pyte or a terminal.
    """
    rows = len(grid)
    cols = max((len(r) for r in grid), default=0)
    width = round(cols * CELL_W, 1)
    height = rows * CELL_H
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="0 0 {width} {height}" role="img">',
        f"<title>{escape(title)}</title>",
        f'<rect width="100%" height="100%" fill="{_DEFAULT_BG}"/>',
    ]
    # Backgrounds: one rect per run of equal bg.
    for y, row in enumerate(grid):
        x = 0
        while x < len(row):
            bg = row[x][2]
            end = x
            while end < len(row) and row[end][2] == bg:
                end += 1
            if bg != _DEFAULT_BG:
                out.append(
                    f'<rect x="{round(x * CELL_W, 1)}" y="{y * CELL_H}" '
                    f'width="{round((end - x) * CELL_W, 1)}" '
                    f'height="{CELL_H}" fill="{bg}"/>')
            x = end
    out.append(
        f'<g font-family="DejaVu Sans Mono,Menlo,Consolas,monospace" '
        f'font-size="{FONT_SIZE}">')
    baseline = CELL_H - 4
    for y, row in enumerate(grid):
        x = 0
        while x < len(row):
            fg = row[x][1]
            end = x
            while end < len(row) and row[end][1] == fg:
                end += 1
            # One <text> per chunk between runs of 2+ spaces, each at its
            # own grid x: renderers that collapse whitespace (or ignore
            # xml:space) cannot then slide a column out of line.
            for start, body in _chunks(row, x, end):
                tx = round(start * CELL_W, 1)
                tw = round(len(body) * CELL_W, 1)
                # textLength pins the chunk to the grid whatever the
                # viewer's monospace font measures, so box lines meet.
                out.append(
                    f'<text x="{tx}" y="{y * CELL_H + baseline}" '
                    f'fill="{fg}" textLength="{tw}" '
                    f'lengthAdjust="spacingAndGlyphs">{escape(body)}</text>')
            x = end
    out.append("</g>")
    out.append("</svg>")
    return "\n".join(out) + "\n"


def screen_to_grid(raw, rows, cols):
    """Feed whiptail's bytes to a pyte screen; return the cell grid."""
    import pyte
    screen = pyte.Screen(cols, rows)
    stream = pyte.ByteStream(screen)
    stream.feed(raw)
    grid = []
    for y in range(rows):
        line = screen.buffer[y]
        row = []
        for x in range(cols):
            ch = line[x]
            fg, bg = _cell_style(ch)
            row.append((ch.data or " ", fg, bg))
        grid.append(row)
    return grid


# ------------------------------------------------------------ leak check

def leak_patterns():
    """(regex, message) pairs a published capture must not match.

    Imported, never retyped (honest_failure_modes #5): MF015's private-IP
    regex lives in scripts/roadmap.py, MF014's hostname/operator patterns
    (tracked + this box's untracked local file) in scripts/lint.py.
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import lint
    import roadmap
    pats = [(roadmap._PRIVATE_IP, "MF015 private LAN address")]
    pats += list(lint.MF014_PATTERNS)
    pats += list(lint._MF014_LOCAL_PATTERNS)
    return pats


def find_leaks(text, hostname=None):
    """Every leak in ``text``: MF015/MF014 patterns + this box's hostname."""
    hits = [msg for rx, msg in leak_patterns() if rx.search(text)]
    host = (hostname if hostname is not None else socket.gethostname()) or ""
    short = host.split(".")[0]
    if len(short) >= 4 and short.lower() not in ("localhost",) \
            and short.lower() in text.lower():
        hits.append(f"this machine's hostname {short!r}")
    return hits


# ------------------------------------------------------------------ main

def _screens_by_name():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import tui_smoke
    screens = {}
    for name, title, subtitle, choices in tui_smoke.collect_screens():
        screens[name] = (title, subtitle, choices, {})
    # Same rule for the sections: run each real menu method once against a
    # dialog that records what it was asked to draw, then "presses" Back.
    import main as tui_main
    from types import SimpleNamespace
    for name, (_t, _s, choices, _k) in list(screens.items()):
        method = getattr(tui_main.MeshForgeLauncher, f"_{name}_menu", None)
        if method is None or _s != f"{name} section:":
            continue
        seen = []
        method(SimpleNamespace(
            _build_section_menu=lambda *a, _c=choices, **k: _c,
            dialog=SimpleNamespace(
                menu=lambda t, s, c, **kw: seen.append((t, s, c, kw)))))
        if seen:
            screens[name] = seen[0]
    if "main" in screens:
        # The real main menu's title and Cancel label, not the smoke
        # driver's shorthand — the picture must be the screen a user sees.
        from __version__ import __version__
        _t, _s, choices, _k = screens["main"]
        screens["main"] = (f"MeshForge NOC v{__version__}", DEMO_STATUS_HINT,
                           choices,
                           {"cancel_label": tui_main.TOP_LEVEL_CANCEL_LABEL})
    return tui_smoke, screens


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--screens", default="main",
                   help="comma list of screen names (tui_smoke names)")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT))
    p.add_argument("--size", default=f"{DEFAULT_SIZE[0]}x{DEFAULT_SIZE[1]}",
                   help="ROWSxCOLS of the PTY")
    args = p.parse_args(argv)

    if not shutil.which("whiptail"):
        print("UNKNOWN: no whiptail — nothing rendered", file=sys.stderr)
        return 2
    try:
        import pyte  # noqa: F401
    except ImportError as exc:
        print(f"UNKNOWN: pyte unusable ({exc}; pip install pyte) — nothing "
              "rendered", file=sys.stderr)
        return 2
    rows, cols = (int(v) for v in args.size.lower().split("x"))
    # whiptail inherits this. A CI runner has NO TERM (newt then exits at
    # once: first CI run 2026-12-19, "selected None"), and a different
    # TERM paints different escapes — pin it so a runner and a Pi draw
    # the same picture.
    os.environ["TERM"] = CAPTURE_TERM

    tui_smoke, screens = _screens_by_name()
    wanted = [s.strip() for s in args.screens.split(",") if s.strip()]
    unknown = [s for s in wanted if s not in screens]
    if unknown or not wanted:
        print(f"UNKNOWN: no such screen(s) {unknown}; known: "
              f"{sorted(screens)}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rc = 0
    for name in wanted:
        title, subtitle, choices, kwargs = screens[name]
        r = tui_smoke.render_in_pty(title, subtitle, choices, rows, cols,
                                    menu_kwargs=kwargs, keep_raw=True)
        if not r["ok"] or not r["raw"]:
            print(f"FAIL {name}: did not render ({r['note'] or 'no bytes'})")
            rc = 1
            continue
        grid = screen_to_grid(r["raw"], rows, cols)
        text = "\n".join("".join(c[0] for c in row) for row in grid)
        if r["painted"] < r["total"]:
            print(f"FAIL {name}: only {r['painted']}/{r['total']} labels "
                  f"painted at {rows}x{cols} — a cropped menu is not the "
                  f"screen; try a taller --size")
            rc = 1
            continue
        leaks = find_leaks(text)
        if leaks:
            print(f"FAIL {name}: refusing to write — {', '.join(leaks)}")
            rc = 1
            continue
        path = out_dir / f"tui_{name}_menu.svg"
        svg = grid_to_svg(grid, f"MeshForge TUI — {title}")
        path.write_text(svg, encoding="utf-8")
        print(f"ok   {name}: {r['painted']}/{r['total']} labels, "
              f"{rows}x{cols} -> {path} ({len(svg.encode())} bytes)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
