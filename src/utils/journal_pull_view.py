"""Journal History — the TUI's view of the SSH journal pull (a SURFACE only).

The ONE reader of pull state is ``scripts/journal_pull.py status``, run on the
center (where the state lives). This module runs it — locally when this box
IS the center, over the operator's admin ssh when this box is the manager
that installed a pull (``~/.config/meshforge/journal_pull/center``, written
by ``scripts/journal_pull_key_install.py``) — and returns exactly what it
printed. Anything that keeps that text from us is UNKNOWN, never a blank
pane and never "nothing pulled" (honest_failure_modes #1/#2).
"""
from __future__ import annotations

import os
import pwd
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, Optional, Tuple

from utils.paths import get_real_user_home

REPO = Path(__file__).resolve().parents[2]
STATUS = [sys.executable, "-I", str(REPO / "scripts" / "journal_pull.py"), "status"]
REMOTE_STATUS = "python3 -I /opt/meshforge/scripts/journal_pull.py status"
TIMEOUT_S = 30
#: the hourly check's cron name; its output file is <name>.out. The writer
#: (scripts/journal_pull_check.py) imports this.
CHECK_NAME = "journal_pull_check"
#: hourly cron; two missed runs plus slack
CHECK_STALE_S = 2.5 * 3600
_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

NOT_SET_UP = ("No journal pull is set up from this box.\n\n"
              "Box journals live in RAM (lost at reboot); the pull keeps their history\n"
              "on a center. Set one up from the manager:\n"
              "  scripts/journal_pull_key_install.py --box <box> --apply --start")


def center_file(home: str) -> str:
    return os.path.join(home, ".config", "meshforge", "journal_pull", "center")


def where(home: str) -> Tuple[Optional[str], Optional[str]]:
    """('local', None) when this box holds pulls; (alias, None) when a center
    is recorded; (None, None) when neither; (None, problem) when the record
    is unreadable or not an alias."""
    if os.path.isdir(os.path.join(home, ".local", "share", "meshforge", "journal_pull")):
        return "local", None
    try:
        with open(center_file(home), encoding="utf-8") as fh:
            alias = fh.read().strip()
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, f"{center_file(home)} unreadable: {e}"
    if not _ALIAS.match(alias):
        return None, f"{center_file(home)} does not hold an ssh alias"
    return alias, None


def _printable(raw: bytes) -> str:
    text = (raw or b"").decode("utf-8", errors="replace")
    return "".join(ch if ch == "\n" or (ch != "\\" and unicodedata.category(ch)[0] != "C")
                   else f"<U+{ord(ch):04X}>" for ch in text)


def as_operator(cmd: list, euid: Optional[int] = None,
                sudo_user: Optional[str] = None) -> Tuple[Optional[list], Optional[str]]:
    """The launcher runs the TUI under sudo; the pull's ssh keys, its user
    unit and its state belong to the OPERATOR. Under sudo drop to them; as
    plain root refuse — root has none of it (round 1: the pane was UNKNOWN in
    the normal launch mode). Same shape as handlers.fleet_posture.as_operator."""
    euid = os.geteuid() if euid is None else euid
    sudo_user = os.environ.get("SUDO_USER") if sudo_user is None else sudo_user
    if euid != 0:
        return cmd, None
    if sudo_user and sudo_user != "root":
        try:
            uid = pwd.getpwnam(sudo_user).pw_uid
        except KeyError:
            return None, f"SUDO_USER {sudo_user!r} is not a user on this box"
        # sudo resets the env: without XDG_RUNTIME_DIR the operator's
        # `systemctl --user` cannot find its bus and every unit reads
        # UNKNOWN on a center (Fable r2)
        return (["sudo", "-n", "-u", sudo_user, "-H", "env",
                 f"XDG_RUNTIME_DIR=/run/user/{uid}"] + cmd, None)
    return None, ("running as plain root (no SUDO_USER): the journal pull belongs to "
                  "your user — launch via scripts/meshforge-launcher.sh as your user")


def last_check(home: str, now: Callable[[], float] = time.time) -> str:
    """What the hourly scripts/journal_pull_check.py last said (its LAST line),
    with its age. Not run, empty or old is said: an old "OK" is not an OK."""
    path = os.path.join(home, ".local", "state", "meshforge", "cron_out",
                        CHECK_NAME + ".out")
    try:
        with open(path, "rb") as fh:
            lines = [ln for ln in _printable(fh.read(65536)).splitlines() if ln.strip()]
        age = now() - os.stat(path).st_mtime
    except FileNotFoundError:
        if not os.path.exists(center_file(home)):
            return "Hourly check: runs on the manager, not on this box"
        return ("Hourly check: has not run here. Schedule it:\n"
                "  scripts/journal_pull_check.py --ensure-cron --apply")
    except OSError as e:
        return f"Hourly check: UNKNOWN - {path} unreadable: {e}"
    if age < -60:
        when = "at a time in the future (clock moved)"
    else:
        when = f"{max(age, 0) / 60:.0f} min ago"
    if not lines:
        return f"Hourly check: UNKNOWN - no result, started {when}"
    if age > CHECK_STALE_S or age < -60:
        return f"Hourly check: STALE, last ran {when}. It said:\n  {lines[-1]}"
    return f"Hourly check, {when}:\n  {lines[-1]}"


def status_text(home: Optional[str] = None, run: Callable = subprocess.run,
                euid: Optional[int] = None, sudo_user: Optional[str] = None) -> str:
    home = home or str(get_real_user_home())
    at, problem = where(home)
    if problem:
        return f"UNKNOWN - {problem}"
    if at is None:
        return NOT_SET_UP
    return _center_text(at, run, euid, sudo_user) + "\n\n" + last_check(home)


def _center_text(at: str, run: Callable, euid: Optional[int],
                 sudo_user: Optional[str]) -> str:
    if at == "local":
        base, label = STATUS, "this box"
    else:
        base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", at, REMOTE_STATUS]
        label = f"center {at}"
    cmd, refused = as_operator(base, euid, sudo_user)
    if cmd is None:
        return f"UNKNOWN - {refused}"
    try:
        r = run(cmd, capture_output=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return f"UNKNOWN - {label} did not answer within {TIMEOUT_S}s"
    except OSError as e:
        return f"UNKNOWN - could not ask {label}: {e}"
    out = _printable(r.stdout).strip()
    if r.returncode != 0 or not out:
        detail = _printable(r.stderr).strip()[-300:] or out or "no output"
        return f"UNKNOWN - {label}: status exit {r.returncode}: {detail}"
    return f"Journal history on {label}:\n\n{out}"
