#!/usr/bin/env python3
"""REL-1 soak-row gate — every fleet deploy since t0 has a ledger row with a
FULL honest_status exit 0, or an operator ruling.

Operator 2026-12-06 ("yes build the gate"). The rule in
``.claude/plans/rel1_*_soak.md`` — one row per deploy, written the SAME
session; a row with no exit-0 run is a gap unless the operator rules — had
no reader: 13 deploys (12-04 → 12-06) went unrecorded. Writer with no
reader → this.

Deploys = the UNION of ``pull`` moves at/after the ledger's t0 in every
reachable fleet box's git reflog (``-n``, never ``--since``: that filters on
COMMIT date and hid deploys on 12-06). A box with no pull since t0 (the
manager commits, never pulls) is no evidence. The NEWEST deploy is exempt
only for NEWEST_GRACE_S: its row quotes the honest_status run checking it.

Exit 0 PASS · 1 FAIL · 2 UNKNOWN (no reflog with a pull, no t0, a truncated
reflog, any crash) — UNKNOWN is never a pass, and a crash is never a FAIL
that says "write the rows". One line on stdout.
"""
import argparse
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

#: zones the ledger may stamp t0 in — anything else is UNKNOWN, never guessed
_ZONES = {"HST": timezone(timedelta(hours=-10))}
#: the newest deploy's row may be owed this long (a FULL run + writing ≈ 1 h)
NEWEST_GRACE_S = 4 * 3600
REFLOG_N = 2000
_SSH_TIMEOUT_S = 25
_T0 = re.compile(r"\bt0 (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([A-Z]{2,5})\b")
_TITLE = re.compile(r"^# REL-1 (v\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\b", re.M)
_SHA = re.compile(r"`([0-9a-f]{7,40})`")
_EXIT0 = re.compile(r"\bexit 0\b")
#: the ledger's verdict is BOLDED; anything outside ** … ** is a quote
_BOLD = re.compile(r"\*\*(.+?)\*\*")
#: a backtick code span — its '*' are text, never bold markers (review r1 #4)
_CODE = re.compile(r"`[^`]*`")
#: clause separators the rows use between a failed run and its re-run
_CLAUSE_SEP = re.compile(r"[;→·—|]")
#: a ruling names its sha(s) with ACCEPTED right after (every real ruling:
#: "→ `fc9aac4c` ACCEPTED", "ruling on `dd113cbf`:** ACCEPTED"); a list
#: "`a`, `b` and `c` ACCEPTED" rules each (review r1 #5). A sha the ruling
#: merely CITES ("superseded by `55d0a149` exit 0") is not ruled.
_RULED = re.compile(
    r"((?:`[0-9a-f]{7,40}`(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*))*`[0-9a-f]{7,40}`)"
    r":?(?:\*\*)?:?\s*ACCEPTED\b", re.I)
_REFLOG = re.compile(r"^([0-9a-f]{40}) HEAD@\{(\d+)\} (.*)$")
#: fleet checkouts live at /opt/meshforge on every box (fleet_pull's path)
_REFLOG_CMD = (f"git -C /opt/meshforge reflog -n {REFLOG_N} --date=unix "
               "--format='%H %gd %gs'")


def parse_t0(text: str) -> Optional[int]:
    m = _T0.search(text)
    if not m or m.group(2) not in _ZONES:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return int(dt.replace(tzinfo=_ZONES[m.group(2)]).timestamp())


def parse_version(text: str) -> Optional[str]:
    m = _TITLE.search(text)
    return m.group(1) if m else None


#: the row shape the gate reads: Deploy | Fleet HEAD | Carries X? |
#: honest_status | Note. A row of any other width is NOT read positionally (review
#: 12-17 C1: a row missing "Carries X?" read its Note as honest_status and
#: passed on a quoted `exit 0`).
ROW_COLUMNS = 5


def _columns(line: str) -> Optional[List[str]]:
    """A table line's columns, edge pipes removed; None for a non-table line.
    ONE width rule for parse_rows and parse_malformed (they disagreed by one
    before: the 12-17 incident row was 3 columns, recorded as 4)."""
    if not line.startswith("|"):
        return None
    cells = [c.strip() for c in line.split("|")][1:]
    if cells and cells[-1] == "" and line.rstrip().endswith("|"):
        cells = cells[:-1]
    return cells


def _sha_row(line: str) -> Optional[Tuple[str, List[str]]]:
    cols = _columns(line)
    if not cols or len(cols) < 2:
        return None
    m = _SHA.fullmatch(cols[1])
    return (m.group(1), cols) if m else None


def parse_rows(text: str) -> Dict[str, List[str]]:
    """sha (column 2) → that row's honest_status cells (column 4); only rows
    of exactly ROW_COLUMNS width (a stray pipe shifts every later cell)."""
    rows: Dict[str, List[str]] = {}
    for line in text.splitlines():
        hit = _sha_row(line)
        if hit and len(hit[1]) == ROW_COLUMNS:
            rows.setdefault(hit[0], []).append(hit[1][3])
    return rows


def parse_malformed(text: str) -> List[Tuple[str, int]]:
    """(sha, column count) for every table row that names a sha in the Fleet
    HEAD column but is not exactly ROW_COLUMNS wide — the rows parse_rows will
    not read. Said, never absorbed (honest_failure_modes #3): 12-17 a
    3-column 3075baef row was skipped and the gate reported "NO row" while
    the row sat in the ledger."""
    bad: List[Tuple[str, int]] = []
    for line in text.splitlines():
        hit = _sha_row(line)
        if hit and len(hit[1]) != ROW_COLUMNS:
            bad.append((hit[0], len(hit[1])))
    return bad


def row_has_exit0(cell: str) -> bool:
    """True iff a BOLDED span of the honest_status cell says ``exit 0`` and is
    not a ``--quick`` run. 12-14 audit: ``exit 0`` anywhere in the cell passed
    three rows whose gate run was exit 1 or --quick — the match came from a
    quoted sub-result ("suite 35492 passed … exit 0"). A failed run followed
    by a bolded FULL re-run at exit 0 still counts (ce3db40e, a3246963).
    A 'quick' anywhere in the verdict's own CLAUSE (last separator before the
    bold → its end) disqualifies it; one earlier in the cell does not.

    KNOWN HOLES (Fable r2 12-14, NOT CLEAN, shipped as strictly tighter than
    the old any-`exit 0` read by operator call — prose cannot be parsed
    safely; the durable fix is a machine witness): (1) 'quick' after the bold
    or before a `time→time ·` prefix is not seen — `**exit 0** (--quick)`
    passes; (2) ANY bolded span containing `exit 0` counts, so a bolded
    sub-result (`**exit 1 (suite exit 0)**`) passes. Write the gate verdict
    as the ONLY bolded `exit N`, never bold a quick run's exit."""
    flat = _CODE.sub(lambda m: m.group(0).replace("*", ""), cell)
    for m in _BOLD.finditer(flat):
        if not _EXIT0.search(m.group(1)):
            continue
        start = max((s.end() for s in _CLAUSE_SEP.finditer(flat, 0, m.start())), default=0)
        if "quick" not in flat[start:m.end()].lower():
            return True
    return False


def _rulings_section(text: str) -> str:
    m = re.search(r"^## Rulings on gaps.*?$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def parse_ruled(text: str) -> Set[str]:
    """shas ACCEPTED in the ``## Rulings on gaps`` section — not every sha the
    section mentions (12-14: a cited sha was silently ruled)."""
    return {s.lower() for m in _RULED.finditer(_rulings_section(text))
            for s in re.findall(r"`([0-9A-Fa-f]{7,40})`", m.group(1))}


def _deploys(logs: List[str], t0: int) -> Tuple[Dict[str, int], bool, bool]:
    """(full sha → newest pull ts, any host had a pull, any host truncated)."""
    seen: Dict[str, int] = {}
    any_pull = truncated = False
    for log in logs:
        parsed = [m for m in (_REFLOG.match(l.strip()) for l in log.splitlines()) if m]
        if len(parsed) >= REFLOG_N and int(parsed[-1].group(2)) >= t0:
            truncated = True
        for m in parsed:
            ts = int(m.group(2))
            if m.group(3).startswith("pull") and ts >= t0:
                any_pull = True
                seen[m.group(1)] = max(ts, seen.get(m.group(1), 0))
    return seen, any_pull, truncated


def _match(sha: str, keys) -> List[str]:
    return [k for k in keys if sha.startswith(k)]


def verdict(text: str, logs: List[str], tagged: bool,
            now: Optional[float] = None) -> Tuple[str, str]:
    """(pass|fail|unknown, note) for one ledger."""
    now = time.time() if now is None else now
    ver = parse_version(text) or "?"
    if tagged:
        return "pass", f"{ver} soak closed (tag exists)"
    t0 = parse_t0(text)
    if t0 is None:
        return "unknown", f"{ver}: ledger t0 unreadable (want `t0 YYYY-MM-DD HH:MM:SS HST`)"
    seen, any_pull, truncated = _deploys(logs, t0)
    if truncated:
        return "unknown", f"{ver}: a reflog hit -n {REFLOG_N} still inside the soak — older deploys unseen"
    if not any_pull:
        return "unknown", f"{ver}: no reachable box shows a pull since t0 — deploys unobserved"
    rows, ruled = parse_rows(text), parse_ruled(text)
    # a row too narrow to read is SAID, never absorbed (12-17: a 3-column
    # 3075baef row read as "NO row" while it sat in the ledger)
    malformed = parse_malformed(text)
    bad = {sha for sha, _ in malformed}
    said = ("; MALFORMED row(s) ignored (want %d columns): %s" % (
        ROW_COLUMNS, ", ".join(f"{s[:8]} ({n} col)" for s, n in malformed))
        if malformed else "")
    # a gap the Rulings section names but does not ACCEPT is said, never
    # silent: a ruling in a form this reader misses (review r1 #5)
    named = set(_SHA.findall(_rulings_section(text)))

    def label(sha: str) -> str:
        return sha[:8] + (" [named in Rulings, not ACCEPTED]" if _match(sha, named) else "")
    order = sorted(seen, key=seen.get, reverse=True)
    newest = order[0]
    in_grace = now - seen[newest] <= NEWEST_GRACE_S
    owed, no_row, no_exit0, unreadable = "", [], [], []
    for sha in order:
        cells = [c for k in _match(sha, rows) for c in rows[k]]
        ok = _match(sha, ruled) or any(row_has_exit0(c) for c in cells)
        if ok:
            continue
        if sha == newest and in_grace:
            owed = f"; row for newest {sha[:8]} owed (≤ {NEWEST_GRACE_S // 3600} h after its pull)"
        elif cells:
            no_exit0.append(label(sha))
        elif _match(sha, bad):
            unreadable.append(label(sha))
        else:
            no_row.append(label(sha))
    if no_row or no_exit0 or unreadable:
        parts = ([f"NO row: {', '.join(no_row)}"] if no_row else []) + (
            [f"row MALFORMED (wrong column count — not read): {', '.join(unreadable)}"]
            if unreadable else []) + (
            [f"row without exit 0 or a ruling: {', '.join(no_exit0)}"] if no_exit0 else [])
        n = len(no_row) + len(no_exit0) + len(unreadable)
        return "fail", f"{ver}: {n} of {len(order)} deploy(s) since t0 — {'; '.join(parts)}{owed}{said}"
    done = len(order) - (1 if owed else 0)
    return "pass", f"{ver}: {done}/{done} deploys since t0 have an exit-0 row or a ruling{owed}{said}"


def _one(host: str) -> str:
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
                            host, _REFLOG_CMD], capture_output=True, text=True,
                           timeout=_SSH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def fetch_reflogs(hosts: List[str]) -> List[str]:
    """Every host at once: bounded by one ssh timeout, not their sum."""
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        return list(ex.map(_one, hosts))


def _tagged(repo: Path, version: str) -> bool:
    r = subprocess.run(["git", "-C", str(repo), "tag", "-l", version],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"git tag -l rc {r.returncode}")
    return r.stdout.strip() == version


def _run(a) -> int:
    repo = Path(a.repo)
    ledgers = sorted((repo / ".claude" / "plans").glob("rel1_*_soak.md"))
    if not ledgers:
        print("no REL-1 soak ledger in .claude/plans — nothing to check")
        return 0
    logs = fetch_reflogs(a.hosts)
    worst, notes = "pass", []
    rank = {"pass": 0, "unknown": 1, "fail": 2}
    for f in ledgers:
        text = f.read_text(encoding="utf-8", errors="replace")
        ver = parse_version(text)
        st, note = verdict(text, logs, bool(ver) and _tagged(repo, ver))
        notes.append(note)
        worst = st if rank[st] > rank[worst] else worst
    answered = sum(1 for l in logs if l.strip())
    print("; ".join(notes) + f" (reflogs from {answered}/{len(a.hosts)} box(es))")
    return {"pass": 0, "fail": 1, "unknown": 2}[worst]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--hosts", nargs="*", default=[])
    a = ap.parse_args(argv)
    try:
        return _run(a)
    except Exception as e:      # noqa: BLE001 — a crash is UNKNOWN, never "write the rows"
        print(f"UNKNOWN — soak_rows_check crashed: {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
