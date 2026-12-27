#!/usr/bin/env python3
"""No exact map position goes into this repository (lint MF031).

2026-12-26: the operator's home, to the metre, had been the example in two
"enter your coordinates" screens, a radio preset and the tests since January,
and a pushed research branch named it again. Every other private value had a
check; positions had none.

Exact = 5 or more decimals of a degree (about a metre). Four (about 10 m) is
enough for a town centre or a summit and passes: it is for PUBLIC places. A home
or a site gets two at most, and no check can tell which place is which.

Looks at every tracked text file as git holds it (staged, so what a commit will
carry, whatever the disk says), `.claude/` too. Zeros at the end do not count:
7.07400 is a frequency. Names the file and line, never the position: a CI log is
public. A number that is no place, or a made-up one a test needs, goes in
APPROVED. BYTE-IDENTICAL in MeshForge and MeshAnchor.

Not seen: degrees with minutes, locators, a drawing (.svg), a position cut in two.

Exit: 0 none, 1 found, 2 could not look (never a pass).
"""
import re
import subprocess
import sys
from pathlib import Path

APPROVED = {
    "85.0511287798",                              # the edge of a web map (Mercator)
    "3.2808399",                                  # feet in a metre (Leaflet)
    "35.123456", "35.1234561",                    # made up: a rounding test
    "21.30694567", "157.85834567",                # Honolulu with invented digits
    "19.500001", "155.500001",                    # made up: two marks a step apart
}
_SKIP = (b".svg", b".min.js", b".lock")
_QUICK = re.compile(rb"\.\d{5}|[iI][^A-Za-z0-9]{1,4}-?\d{8}")   # is the file worth reading?
_NUM = r"-?\d{1,3}\.\d{4,}"
_SHORT = r"-?\d{1,3}\.\d{4,9}(?!\d)"             # with no name near, more is arithmetic
_NAME = r"(?:(?<![A-Za-z])(?:set|SET|m)?|(?<=[a-z])(?=L))(?i:lat(?:itude)?|lon(?:gitude)?|lng)(?:s|[Dd]eg)?(?![a-zA-Z])"
_WORD = re.compile(_NAME)
_NAMED = re.compile(_NAME + r"(?:_\w+)?[\"'`*]*\s*(?:[:=(,|]|is|==)?\s*(?:[a-z_.]+\()?[\"'`*]*(" + _NUM + ")")
_PAIR = re.compile(r"(?<![\d.])(" + _SHORT + r")[\"'`°]*\s*[NS]?\s*(?:[,/;|]|%2C)\s*[\"'`]*(" + _SHORT + r")(?!\.)")
_BARE = re.compile(r"(?<![\d.\w])" + _NUM + r"(?![.%])")
_SCALED = re.compile(r"(?i)(?:lat|lon|latitude|longitude)_?i[\"'`]*\s*[:=]\s*(-?\d{8,10})\b")
_NEAR = 4        # a prompt says "Latitude" and gives its example some lines on


def _exact(number: str) -> bool:
    size = number.lstrip("-")
    # nine decimals at most: 48.858400000001 is 48.8584 as a computer prints it
    return (len(size.partition(".")[2][:9].rstrip("0")) >= 5 and size not in APPROVED
            and abs(float(number)) <= 180)


def exact_positions(text: str) -> list:
    """Line numbers that hold an exact position."""
    lines = []
    said = -_NEAR - 1
    for n, line in enumerate(text.splitlines(), 1):
        if _WORD.search(line):
            said = n
        found = _NAMED.findall(line)
        for a, b in _PAIR.findall(line):
            low, high = sorted((abs(float(a)), abs(float(b))))
            if low <= 90 and 1 < high <= 180:
                found += [a, b]
        if n - said <= _NEAR:
            found += [x for x in _BARE.findall(line) if abs(float(x)) >= 1]
        # Meshtastic sends degrees x 10^7: the last three digits are the metre
        if any(map(_exact, found)) or any(int(x) % 1000 for x in _SCALED.findall(line)):
            lines.append(n)
    return lines


def _git(root: Path, *args, **kw) -> bytes:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=60, **kw)
    if r.returncode:
        raise OSError(f"git {args[0]} failed")
    return r.stdout


def _staged(root: Path):
    """(name, bytes) of every staged file, from git's own store.

    Plumbing only: `git grep` chose the files once, and a colour setting or a
    `binary` attribute made it choose none (review r2).
    """
    entries = []
    rows = _git(root, "ls-files", "-s", "-z").split(b"\0")[:-1]
    if not rows:
        raise OSError("no staged files to look at")
    for row in rows:
        meta, name = row.split(b"\t", 1)
        mode, blob, _stage = meta.split()
        if mode.startswith(b"100") and not name.endswith(_SKIP):
            entries.append((name, blob))
    for at in range(0, len(entries), 200):
        part = entries[at:at + 200]
        out = _git(root, "cat-file", "--batch", input=b"\n".join(b for _, b in part) + b"\n")
        pos = 0
        for name, blob in part:
            end = out.index(b"\n", pos)
            head = out[pos:end].split()
            if len(head) != 3 or head[0] != blob or head[1] != b"blob":
                raise OSError("git could not give a staged file")
            size = int(head[2])
            yield name, out[end + 1:end + 1 + size]
            pos = end + 1 + size + 1


def check(root: Path) -> list:
    """(file, line) of every exact position. Raises when it cannot look."""
    hits = []
    for name, raw in _staged(root):
        if b"\0" in raw[:8000] or not _QUICK.search(raw):
            continue
        shown = name.decode("utf-8", "backslashreplace")
        hits += [(shown, n) for n in exact_positions(raw.decode("utf-8", "replace"))]
    return hits


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    try:
        hits = check(root)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"position check: UNKNOWN, could not look ({type(e).__name__})")
        return 2
    for name, n in hits:
        print(f"{name}:{n}: an exact map position (5+ decimals). Use a public place, "
              "4 decimals at most; a home or a site, 2")
    print(f"position check: {len(hits)} found" if hits else "position check: none")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
