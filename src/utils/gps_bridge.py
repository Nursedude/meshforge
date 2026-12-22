"""Is this box's GPS shared with meshtasticd? Thin reader of the one installer,
scripts/gps_bridge_setup.sh, for the TUI."""
import subprocess
from pathlib import Path
from typing import Tuple

from utils.paths import get_real_user_home
from utils.service_check import _sudo_cmd

SETUP = Path(__file__).resolve().parents[2] / "scripts" / "gps_bridge_setup.sh"

UNIT_FILE = Path("/etc/systemd/system/meshforge-gps-bridge.service")

ABSENT, PARTIAL, UP, WAITING, DOWN, UNKNOWN = "absent", "partial", "up", "waiting", "down", "unknown"


def _run(verb: str, timeout: int, root: bool = False) -> Tuple[int, str]:
    cmd = ["bash", str(SETUP), verb]
    try:
        p = subprocess.run(_sudo_cmd(cmd) if root else cmd,
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)
    return p.returncode, (p.stdout + p.stderr).strip()


def status() -> Tuple[str, str]:
    """(state, line for the operator). A check that could not run is UNKNOWN."""
    rc, out = _run("status", 15)
    if rc == 0 and "\n" in out:        # line 2+: the running bridge is another version
        out, _, note = out.partition("\n")
        state, line = _read(rc, out)
        return state, line + "\n  " + note.replace("\n", "\n  ")
    return _read(rc, out)


def _read(rc: int, out: str) -> Tuple[str, str]:
    if rc != 0:
        return UNKNOWN, f"UNKNOWN, could not check ({out or f'exit {rc}'})"
    if out == "absent":
        return ABSENT, "not set up (the radio does not use this GPS)"
    if out.startswith("partial:"):
        return PARTIAL, "setup is incomplete"
    unit, _, feed = out.partition(": ")
    if unit in ("inactive", "failed", "activating", "deactivating"):
        return DOWN, f"bridge is NOT running ({out})"
    if unit == "active":
        if feed.startswith("GPS feed UP"):
            return UP, "live, the radio is reading gpsd's data"
        if feed.startswith("GPS feed WAITING"):
            return WAITING, "GPS data is ready, waiting for the radio to read it (about a minute after a restart)"
        if feed.startswith("GPS feed UNREAD"):
            return DOWN, feed.partition(": ")[2]
        if feed.startswith("GPS feed"):
            return DOWN, f"no GPS data ({feed})"
    return UNKNOWN, f"UNKNOWN ({out or 'no answer'})"


def can_install() -> bool:
    """True only when the installer's own checks pass on this box."""
    return _run("check", 15)[0] == 0


def declined_marker() -> Path:
    return get_real_user_home() / ".config" / "meshforge" / "gps_bridge_declined"


def install() -> Tuple[bool, str]:
    rc, out = _run("install", 90, root=True)
    return rc == 0, out or f"installer exit {rc}"
