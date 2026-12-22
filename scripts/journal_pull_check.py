#!/usr/bin/env python3
"""journal_pull_check.py — is every box that logs to RAM being copied, and is
each copy keeping up?

Born 2026-12-22. Boxes were moved to RAM journals on 12-09, the pull to the
center was set up for ONE of them, and nothing noticed for 13 days: a box's
December history was gone when it was needed. Two questions, both asked of the
machines themselves:

  coverage  a fleet box whose LIVE journal file is under /run/log/journal must
            be pulled to the center (a disk-journal box needs no copy)
  freshness the copy's newest entry vs the BOX's own newest entry. Both stamps
            come from the box's clock, so a wrong clock cannot forge a lag; the
            boxes are asked FIRST and the center after, so a healthy copy is
            never behind.

Runs on the MANAGER (hourly cron, `--ensure-cron --apply` installs it; the pull installer
does that on --start) and reports through scripts/cron_verdict.sh. An hourly
cron must miss twice in a row before the watchdog pages, so no debounce here.

A box that does not answer is NOT judged here (fleet_offline_check owns "box
down") but it is always named; a box declared dormant/detached is skipped and
named. If no box answers, the center does not, or there is no fleet list to say
which boxes exist, the result is exit 2.

The center must run a MeshForge that knows `status --json` (2026-12-22). It is
often outside fleet_hosts, so update it by hand BEFORE this is scheduled.

Exit: 0 every reachable RAM box is copied and current (or no pull is set up)
      1 a box is not copied, or its copy is stopped or behind
      2 could not check — never a pass
The LAST line is the verdict: the TUI (Logs > Journal History) shows it and
cron_verdict quotes it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, NamedTuple, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_REPO, "src"))

from utils import fleet_posture, journal_pull_view as view  # noqa: E402
from utils.fleet_hosts import resolve_fleet_hosts  # noqa: E402
from utils.paths import get_real_user_home  # noqa: E402

#: The relay's restart backoff tops out at 15 min (RestartMaxDelaySec), so a
#: copy may honestly be that far behind after a box returns.
MAX_LAG_S = 30 * 60
#: The relay saves its state on a timer, not per entry; look again before
#: calling a copy behind.
RECHECK_S = 35
SSH_TIMEOUT_S = 25
WORKERS = 6
RAM, DISK, UNKNOWN = "ram", "disk", "unknown"

BOX_CMD = ("journalctl --header 2>/dev/null | grep -E '^(File path|State):'; "
           "journalctl -b -n 1 -o json --output-fields=PRIORITY --no-pager 2>/dev/null")


class Box(NamedTuple):
    answered: bool
    storage: str = UNKNOWN
    newest_us: Optional[int] = None


def parse_box(out: str) -> Box:
    """Where the box writes NOW, and its newest entry (pure). The live file
    decides, not the config: a box configured for disk that is really writing
    to /run loses its log at reboot just the same. A leftover disk file still
    marked ONLINE beside a live /run one is history."""
    path, live, newest = None, [], None
    for line in (out or "").splitlines():
        if line.startswith("File path:"):
            path = line.split(":", 1)[1].strip()
        elif line.startswith("State:"):
            if path and line.split(":", 1)[1].strip() == "ONLINE":
                live.append(path)
            path = None
        elif line.startswith("{"):
            try:
                newest = int(json.loads(line)["__REALTIME_TIMESTAMP"])
            except (ValueError, KeyError, TypeError):
                newest = None
    if any(p.startswith("/run/log/journal/") for p in live):
        storage = RAM
    elif any(p.startswith("/var/log/journal/") for p in live):
        storage = DISK
    else:
        storage = UNKNOWN
    return Box(True, storage, newest)


def _run(argv: List[str], timeout: int = SSH_TIMEOUT_S) -> Tuple[Optional[int], str, str]:
    """(None, "", why) when the command gave no answer of its own."""
    try:
        r = subprocess.run(argv, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "", f"no answer within {timeout}s"
    except OSError as e:
        return None, "", str(e)
    return (r.returncode, r.stdout.decode("utf-8", "replace"),
            r.stderr.decode("utf-8", "replace").strip()[-200:])


def ask_box(alias: str) -> Box:
    for _ in range(2):          # one lost ssh is not a finding
        rc, out, _err = _run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                              "--", alias, BOX_CMD])
        if rc is not None and rc != 255:
            return parse_box(out)
    return Box(False)


def ask_center(at: str) -> Tuple[Optional[Dict[str, dict]], str]:
    """The pull state by box, or (None, why)."""
    if at == "local":
        argv = view.STATUS + ["--json"]
    else:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", at,
                view.REMOTE_STATUS + " --json"]
    rc, out, err = _run(argv)
    if rc != 0:
        if "unrecognized arguments: --json" in err:
            return None, "its MeshForge is older than this check, update it there"
        return None, err or f"exit {rc}"
    try:
        rows = {}
        for b in json.loads(out)["boxes"]:
            have = b["last_realtime"]
            if b["active"] not in (True, False, None) or not isinstance(b["granted"], bool) \
                    or not (have is None or type(have) is int):
                raise ValueError("bad row")
            if b["granted"]:        # revoked: only its old data is left there
                rows[b["box"]] = b
        return rows, ""
    except (ValueError, KeyError, TypeError) as e:
        return None, f"unreadable answer ({type(e).__name__})"


def _span(seconds: float) -> str:
    return f"{seconds / 3600:.0f} h" if seconds >= 7200 else f"{seconds / 60:.0f} min"


def copy_problem(row: dict, box: Box) -> Tuple[Optional[str], Optional[str]]:
    """(finding, blind) for one box that is being pulled (pure)."""
    active = row.get("active")
    if active is False:
        return "collection is stopped", None
    if not box.answered:
        return None, None
    if active is None:
        return None, "the center could not say if collection runs"
    if row.get("problem"):
        return None, f"its state on the center is unreadable ({row['problem']})"
    if box.newest_us is None:
        return None, "its own newest log line was not readable"
    have = row.get("last_realtime")
    if have is None:
        return "collection runs but has copied nothing", None
    lag = (box.newest_us - have) / 1e6
    if lag > MAX_LAG_S:
        return f"its copy is {_span(lag)} behind", None
    if lag < -MAX_LAG_S:
        return None, "its clock moved back, so the copy cannot be judged"
    return None, None


def judge(boxes: Dict[str, Box], pulled: Dict[str, dict],
          skipped: Dict[str, str], have_list: bool = True) -> Tuple[int, List[str]]:
    """(exit code, report lines; the last one is the verdict) — pure."""
    bad: List[str] = []
    blind: List[str] = []
    silent: List[str] = []
    ok, disk = [], []
    for name in sorted(boxes):
        b, row = boxes[name], pulled.get(name)
        if not b.answered:
            silent.append(name)
        if row is not None:
            found, dark = copy_problem(row, b)
            if found:
                bad.append(f"{name}: {found}")
            elif dark:
                blind.append(f"{name}: {dark}")
            elif b.answered:
                ok.append(name)
        elif b.answered and b.storage == RAM:
            bad.append(f"{name}: logs are in memory only, no copy is collected")
        elif b.answered and b.storage == DISK:
            disk.append(name)
        elif b.answered:
            blind.append(f"{name}: could not tell where it keeps its log")
    if not have_list:
        blind.append("no fleet list here, so a box without a copy cannot be found")
    lines = []
    if ok:
        lines.append("copied and current: " + ", ".join(ok))
    if disk:
        lines.append("log on their own disk, no copy needed: " + ", ".join(disk))
    for name in sorted(skipped):
        lines.append(f"skipped {name}: {skipped[name]}")
    if silent:
        lines.append("did not answer, not judged: " + ", ".join(silent))
    if bad:
        return 1, lines + ["LOG COPIES NEED ATTENTION: " + "; ".join(bad + blind)]
    if blind or not (ok or disk):
        why = blind or ["no box answered"]
        return 2, lines + ["UNKNOWN: " + "; ".join(why)]
    tail = f" ({len(silent)} did not answer)" if silent else ""
    return 0, lines + [f"OK: {len(ok)} copied and current, {len(disk)} on disk{tail}"]


def check(home: str, sleep=time.sleep) -> Tuple[int, List[str]]:
    at, problem = view.where(home)
    if problem:
        return 2, [f"UNKNOWN: {problem}"]
    if at is None:
        return 0, ["OK: no log collection is set up from this box"]
    pulled, why = ask_center(at)
    if pulled is None:
        return 2, [f"UNKNOWN: the center did not give its state: {why}"]
    try:
        hosts = resolve_fleet_hosts(_REPO)
    except (OSError, ValueError, RuntimeError) as e:
        return 2, [f"UNKNOWN: the fleet list is unreadable: {e}"]
    posture = fleet_posture.read_posture(home=home)
    skipped, names = {}, []
    for name in sorted(set(hosts) | set(pulled)):
        off = fleet_posture.silenced_peer(name, posture)
        if off is not None:
            skipped[name] = f"declared {off.state}"
        else:
            names.append(name)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        boxes = dict(zip(names, pool.map(ask_box, names)))
    # The center again, AFTER the boxes: a healthy copy is then never behind.
    for wait in (0, RECHECK_S):
        if wait:
            sleep(wait)
        pulled, why = ask_center(at)
        if pulled is None:
            return 2, [f"UNKNOWN: the center did not give its state: {why}"]
        rc, lines = judge(boxes, pulled, skipped, bool(hosts))
        if rc == 0:
            break
    return rc, lines


# ── the cron that runs this ──────────────────────────────────────────────

CRON_NAME = view.CHECK_NAME
_RUNS = re.compile(r"(?<![\w.-])journal_pull_check\.py(?![\w.-])")


def cron_line(repo: str = _REPO) -> str:
    return (f"27 * * * * {repo}/scripts/journal_pull_check.py "
            f'>"$HOME/.local/state/meshforge/cron_out/{CRON_NAME}.out" 2>&1; '
            f"{repo}/scripts/cron_verdict.sh {CRON_NAME} $?")


def ensure_cron(home: str, apply: bool, crontab: str = "crontab") -> Tuple[int, str]:
    """Add the hourly line where no line runs it. A commented-out line is a
    human's decision and stays. An unreadable crontab is an error, never
    empty: writing over it would replace what we could not see."""
    if os.geteuid() == 0:
        return 1, "error: run this as your user, not root (it would edit root's crontab)"
    try:
        r = subprocess.run([crontab, "-l"], capture_output=True, timeout=15,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"error: crontab unreadable: {e}"
    # surrogateescape: bytes we cannot decode go back exactly as they were
    cur = r.stdout.decode("utf-8", "surrogateescape")
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip()
        if "no crontab for" not in err.lower():
            return 1, f"error: crontab unreadable: {err or r.returncode}"
        cur = ""
    hits = [ln for ln in cur.splitlines() if _RUNS.search(ln)]
    if any(not ln.lstrip().startswith("#") for ln in hits):
        return 0, "present"
    if hits:
        return 0, "opted_out: a commented-out line, left alone"
    if not apply:
        return 0, "would_add: " + cron_line()
    state = os.path.join(home, ".local", "state", "meshforge")
    try:
        os.makedirs(os.path.join(state, "cron_out"), exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        fd = os.open(os.path.join(state, f"crontab.bak-{stamp}-{os.getpid()}"),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(cur.encode("utf-8", "surrogateescape"))
        new = cur + ("" if not cur or cur.endswith("\n") else "\n") + cron_line() + "\n"
        r = subprocess.run([crontab, "-"], input=new.encode("utf-8", "surrogateescape"),
                           capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"error: crontab not changed: {e}"
    if r.returncode != 0:
        return 1, f"error: crontab refused: {r.stderr.decode('utf-8', 'replace').strip()[-120:]}"
    return 0, "added: " + cron_line()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check that every RAM-journal box is copied.")
    ap.add_argument("--ensure-cron", action="store_true",
                    help="show whether the hourly check is scheduled (with --apply: add it)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    home = str(get_real_user_home())
    if a.ensure_cron:
        rc, line = ensure_cron(home, a.apply)
        print(line)
        return rc
    rc, lines = check(home)
    # one line each: the LAST line is the verdict, whatever ssh said in it
    print("\n".join(" ".join(ln.split()) for ln in lines))
    return rc


if __name__ == "__main__":
    sys.exit(main())
