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
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

_SRC = str(Path(__file__).resolve().parent.parent / "src")


def _ledger():
    """calibration_ledger, imported at CALL time (review 12-21): a module-level
    import failure escaped main's crash→UNKNOWN net and read as rc 1, 'write
    the rows' — a blind reader reported as a gap."""
    if _SRC not in sys.path:
        sys.path.insert(0, _SRC)
    from mini_dudeai import calibration_ledger
    return calibration_ledger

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


def _first_pulls(logs: List[str], t0: int) -> Dict[str, int]:
    """full sha -> its FIRST pull ts at/after t0: deploy-history order for
    fold pairs (review r1 F5 — a lagging box or a rollback re-pulls an older
    sha later; ordering by the newest pull compared the wrong pairs)."""
    first: Dict[str, int] = {}
    for log in logs:
        for m in (_REFLOG.match(l.strip()) for l in log.splitlines()):
            if m and m.group(3).startswith("pull") and int(m.group(2)) >= t0:
                ts = int(m.group(2))
                first[m.group(1)] = min(ts, first.get(m.group(1), ts))
    return first


#: A commit whose diff touches ONLY a soak ledger changes no running code
#: (12-21). Anchored: a backup, a subdir or another plan is NOT the ledger.
LEDGER_PATH = re.compile(r"\A\.claude/plans/rel1_[^/]+_soak\.md\Z")
#: diff_names(older_full_sha, newer_full_sha) -> changed paths, or None when
#: the diff could not be read.
DiffNames = Callable[[str, str], Optional[List[str]]]
#: is_ancestor(a, b) -> True/False, or None when git could not say.
IsAncestor = Callable[[str, str], Optional[bool]]


def ledger_only(names) -> Optional[bool]:
    """True only for a NON-EMPTY diff of ledger paths alone; None when the
    diff was unreadable (never evidence — hfm #1); False otherwise."""
    if names is None:
        return None
    return bool(names) and all(isinstance(n, str) and LEDGER_PATH.match(n)
                               for n in names)


def _match(sha: str, keys) -> List[str]:
    return [k for k in keys if sha.startswith(k)]


def verdict(text: str, logs: List[str], tagged: bool,
            now: Optional[float] = None, *,
            diff_names: Optional[DiffNames] = None,
            before_deploy: Optional[str] = None,
            is_ancestor: Optional[IsAncestor] = None,
            records: Optional[Sequence[dict]] = (),
            garbled: int = 0,
            history: Optional[str] = None) -> Tuple[str, str]:
    """(pass|fail|unknown, note) for one ledger.

    12-21 (operator: "gaps are one thing being blind another"): a deploy
    whose diff from the previous deploy touches only the soak ledger is the
    SAME code deploy — it FOLDS into it (an exit-0 row or ruling on either
    covers the group) and every fold is NAMED in the note. Grace runs from
    the group's CODE deploy. ``before_deploy`` (fleet_sync's gate): would
    deploying that sha supersede the newest group with no exit-0 run or
    ruling? In grace is not verified — that is a fail, unless the new sha
    folds into it."""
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
        if before_deploy and any(l.strip() for l in logs):
            # review r1 F1: boxes ANSWERED and none pulled since t0 — the
            # soak's first deploy supersedes nothing (no box answering stays
            # UNKNOWN below)
            return "pass", f"{ver}: no deploy since t0 — nothing to supersede"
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
    first = _first_pulls(logs, t0)
    asc = sorted(seen, key=lambda s: first.get(s, seen[s]))
    root: Dict[str, str] = {}
    folded, undiffable = [], []
    for i, sha in enumerate(asc):
        if i and diff_names is not None:
            lo = ledger_only(diff_names(asc[i - 1], sha))
            if lo:
                root[sha] = root[asc[i - 1]]
                continue
            if lo is None:
                undiffable.append(sha[:8])
        root[sha] = sha
    pulled: Dict[str, List[str]] = {}
    for sha in asc:
        pulled.setdefault(root[sha], []).append(sha)
    # review r2 F4: the ROOT (the code deploy whose ruling counts) comes from
    # git ancestry, never pull time — one slow-clock box made the ledger child
    # the root. Ancestry unreadable → pull order, SAID.
    groups: Dict[str, List[str]] = {}
    by_pull = []
    for key, members in pulled.items():
        rk = key
        if len(members) > 1 and is_ancestor is not None:
            verdicts = {m: [is_ancestor(m, x) for x in members if x != m] for m in members}
            firsts = [m for m, v in verdicts.items() if all(x is True for x in v)]
            if len(firsts) == 1:
                rk = firsts[0]
            else:       # unreadable OR no unique ancestor (r3 N2): SAID
                by_pull.append(key[:8])
        elif len(members) > 1:
            by_pull.append(key[:8])
        groups[rk] = [rk] + [m for m in members if m != rk]
        for m in members:
            root[m] = rk
    folded = [f"{m[:8]}\u2192{r[:8]}" for r, ms in groups.items() for m in ms[1:]]
    # Fix 2 (12-21): honest_status's OWN per-SHA record is evidence beside the
    # hand-written rows. A history this reader cannot fully see adds no pass,
    # is SAID, and turns an otherwise uncovered deploy UNKNOWN — a record for
    # it may sit in what was unreadable (Fable r3 F-C: blind is never a gap).
    blind = ""
    if records is None:
        blind = "honest_status verdict history UNREADABLE"
    elif garbled:
        blind = f"honest_status verdict history has {garbled} unreadable line(s)"
    said += f"; {blind} — its records may be missing" if blind else ""
    recs = records or ()
    by_record = []
    said += ("; %d ledger-only deploy(s) folded into their code deploy: %s"
             % (len(folded), ", ".join(folded)) if folded else "")
    said += ("; diff unreadable (not folded): %s" % ", ".join(undiffable)
             if undiffable else "")
    said += ("; root by pull order (ancestry unreadable or no unique root): %s" % ", ".join(by_pull)
             if by_pull and is_ancestor is not None else "")
    order = sorted(groups, key=lambda r: max(seen[m] for m in groups[r]), reverse=True)
    newest = order[0]
    in_grace = now - seen[newest] <= NEWEST_GRACE_S
    supersedes = False
    if before_deploy:
        last = groups[newest][-1]
        same = last.startswith(before_deploy) or before_deploy.startswith(last)
        folds = (not same and diff_names is not None
                 and ledger_only(diff_names(last, before_deploy)) is True)
        supersedes = not (same or folds)
    owed, no_row, no_exit0, unreadable, blocked = "", [], [], [], []
    for sha in order:
        members = groups[sha]
        cells = [c for m in members for k in _match(m, rows) for c in rows[k]]
        # an exit-0 FULL run on ANY member judges the same code; a ruling
        # covers only the CODE deploy it names (self-review 12-21)
        ok = (bool(_match(sha, ruled))
              or any(row_has_exit0(c) for c in cells))
        if not ok and recs and any(_ledger().record_verifies(r, m)
                                   for m in members for r in recs):
            by_record.append(sha[:8])
            ok = True
        if ok:
            continue
        # review r1 F2: a ruling on a folded ledger commit is SAID, never
        # silently dropped — it does not cover the code deploy (self-review)
        for m in members[1:]:
            if _match(m, ruled):
                said += (f"; ruling on folded ledger-only {m[:8]} does not cover "
                         f"code deploy {sha[:8]}")
        if sha == newest and in_grace:
            if supersedes:
                blocked.append(label(sha))
            else:
                owed = (f"; row for newest {sha[:8]} owed "
                        f"(\u2264 {NEWEST_GRACE_S // 3600} h after its pull)")
        elif cells:
            no_exit0.append(label(sha))
        elif any(_match(m, bad) for m in members):
            unreadable.append(label(sha))
        else:
            no_row.append(label(sha))
    said += ("; %d deploy(s) verified by honest_status's own record (no exit-0 row): %s"
             % (len(by_record), ", ".join(by_record)) if by_record else "")
    if no_row or no_exit0 or unreadable or blocked:
        parts = ([f"NO row: {', '.join(no_row)}"] if no_row else []) + (
            [f"row MALFORMED (wrong column count — not read): {', '.join(unreadable)}"]
            if unreadable else []) + (
            [f"row without exit 0 or a ruling: {', '.join(no_exit0)}"] if no_exit0 else []) + (
            [f"deploying {before_deploy[:8]} would supersede {', '.join(blocked)} with no "
             f"exit-0 run or ruling (run the FULL honest_status on it first)"]
            if blocked else [])
        n = len(no_row) + len(no_exit0) + len(unreadable) + len(blocked)
        if blind:
            # Fable r4 nit 2: a blind UNKNOWN names what clears it
            where = history or "the honest_status verdict history"
            # r5 F1/F3/nit 1: name the reader's REAL rule; an unopenable
            # file is not told to edit lines; clearing the blindness is not
            # clearing the gate
            fix = (f"; to clear the blindness: {where} — "
                   + ("remove or repair each line that is not one plain-ASCII "
                      "JSON object (a torn append, NULs, or any non-ASCII byte)"
                      if records is not None else "make it readable")
                   + "; each listed deploy still needs an exit-0 row or an "
                     "ACCEPTED ruling unless a valid record covers it")
            return "unknown", (f"{ver}: {n} of {len(order)} deploy(s) since t0 lack a row "
                               f"or ruling and the verdict history is blind — "
                               f"{'; '.join(parts)}{owed}{said}{fix}")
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


def git_diff_names(repo: Path) -> DiffNames:
    """The live diff reader: None on any failure (never "ledger only")."""
    def fn(older: str, newer: str) -> Optional[List[str]]:
        try:
            # --no-renames (review r2 F1): a rename prints only its
            # destination — `git mv src/x.py <ledger>` read as ledger-only
            r = subprocess.run(["git", "-C", str(repo), "diff", "--no-renames",
                                "--name-only", older, newer], capture_output=True,
                               text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        return [l for l in r.stdout.splitlines() if l.strip()]
    return fn


def git_is_ancestor(repo: Path) -> IsAncestor:
    """``git merge-base --is-ancestor``: rc 0 True, rc 1 False, else None."""
    def fn(a: str, b: str) -> Optional[bool]:
        try:
            r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor",
                                a, b], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return {0: True, 1: False}.get(r.returncode)
    return fn


def _run(a) -> int:
    repo = Path(a.repo)
    ledgers = sorted((repo / ".claude" / "plans").glob("rel1_*_soak.md"))
    if not ledgers:
        print("no REL-1 soak ledger in .claude/plans — nothing to check")
        return 0
    logs = fetch_reflogs(a.hosts)
    cl = _ledger()
    hist_path = a.verdict_history or cl.verdict_history_path()
    hist = cl.read_verdict_history(hist_path)
    records, garbled = (None, 0) if hist is None else hist
    worst, notes = "pass", []
    rank = {"pass": 0, "unknown": 1, "fail": 2}
    for f in ledgers:
        text = f.read_text(encoding="utf-8", errors="replace")
        ver = parse_version(text)
        st, note = verdict(text, logs, bool(ver) and _tagged(repo, ver),
                           diff_names=git_diff_names(repo),
                           is_ancestor=git_is_ancestor(repo),
                           before_deploy=a.before_deploy, records=records,
                           garbled=garbled, history=hist_path)
        notes.append(note)
        worst = st if rank[st] > rank[worst] else worst
    answered = sum(1 for l in logs if l.strip())
    print("; ".join(notes) + f" (reflogs from {answered}/{len(a.hosts)} box(es))")
    return {"pass": 0, "fail": 1, "unknown": 2}[worst]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--hosts", nargs="*", default=[])
    ap.add_argument("--before-deploy", default=None, metavar="SHA",
                    help="fleet_sync gate: fail if deploying SHA would supersede the "
                         "newest deploy before it has an exit-0 run or a ruling")
    ap.add_argument("--verdict-history", default=None, metavar="PATH",
                    help="honest_status per-SHA records (default: "
                         "calibration_ledger.verdict_history_path())")
    a = ap.parse_args(argv)
    try:
        return _run(a)
    except Exception as e:      # noqa: BLE001 — a crash is UNKNOWN, never "write the rows"
        print(f"UNKNOWN — soak_rows_check crashed: {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
