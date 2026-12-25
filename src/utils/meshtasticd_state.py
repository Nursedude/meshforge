"""Where meshtasticd keeps this node's data, and how to read those files.

The folder comes from the service as systemd would launch it, never guessed; the
files are plain protobuf, read here without a dependency. One reader for the TX
power pane, the fleet backup and utils/radio_account.py.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
from __future__ import annotations

import pwd
import re
import shutil
import subprocess
from pathlib import Path
from typing import List, Tuple

from utils.observation import Failed, Observation, Seen, Unobservable, assert_never

UNIT = "meshtasticd"


# ── protobuf wire format (dependency-free on purpose) ─────────────────────

class _Malformed(Exception):
    pass


def _varint(buf: bytes, i: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise _Malformed()
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def _fields(buf: bytes) -> List[Tuple[int, int, object]]:
    """[(field_no, wire_type, int value | bytes payload)] for one message.
    Field number 0 is illegal in protobuf — a NUL-filled (power-loss) block
    raises instead of decoding as data."""
    out: List[Tuple[int, int, object]] = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if num == 0:
            raise _Malformed()
        if wt == 0:
            v, i = _varint(buf, i)
            out.append((num, wt, v))
        elif wt == 1:
            if i + 8 > len(buf):
                raise _Malformed()
            out.append((num, wt, buf[i:i + 8]))
            i += 8
        elif wt == 2:
            n, i = _varint(buf, i)
            if i + n > len(buf):
                raise _Malformed()
            out.append((num, wt, buf[i:i + n]))
            i += n
        elif wt == 5:
            if i + 4 > len(buf):
                raise _Malformed()
            out.append((num, wt, buf[i:i + 4]))
            i += 4
        else:
            raise _Malformed()
    return out


# ── the state root, from the unit ──────────────────────────────────────────

_RE_FSDIR = re.compile(r"(?:--fsdir[= ]|(?<!\S)-d\s+)(\S+)")


def prefs_path_from(exec_start: str, user: str, home_env: str = "") -> Observation[Path]:
    """State root from the unit as systemd would launch it: --fsdir / -d,
    else $HOME (Environment=HOME=), else User='s passwd home (name or uid),
    else root. An unresolvable User= is Unobservable — never a guessed /root."""
    m = _RE_FSDIR.search(exec_start)
    if m:
        root = m.group(1).rstrip(";")
        if not root.startswith("/"):
            return Unobservable(f"--fsdir {root!r} is relative — resolved against the unit's working dir, not ours")
        return Seen(Path(root) / "prefs" / "config.proto")
    if home_env:
        return Seen(Path(home_env) / ".portduino" / "default" / "prefs" / "config.proto")
    if not user or user == "root":
        return Seen(Path("/root/.portduino/default/prefs/config.proto"))
    try:
        entry = pwd.getpwuid(int(user)) if user.isdigit() else pwd.getpwnam(user)
    except (KeyError, ValueError):
        return Unobservable(f"meshtasticd User={user!r} does not resolve to a home directory")
    return Seen(Path(entry.pw_dir) / ".portduino" / "default" / "prefs" / "config.proto")


def _systemctl_show(prop: str) -> Observation[str]:
    if shutil.which("systemctl") is None:
        return Unobservable("systemctl not available")
    try:
        r = subprocess.run(["systemctl", "show", UNIT, "-p", prop, "--value"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Unobservable(f"systemctl show {prop}: {e.__class__.__name__}")
    if r.returncode != 0:
        return Unobservable(f"systemctl show {prop} rc={r.returncode}")
    return Seen(r.stdout.strip())


def _home_env(env: str) -> str:
    m = re.search(r"(?:^|\s)HOME=(\S+)", env)
    return m.group(1) if m else ""


def _unit_prefs_path() -> Observation[Path]:
    match _systemctl_show("ExecStart"):
        case Seen(value=exec_start):
            return _unit_prefs_from(exec_start)
        case Unobservable(why=why) | Failed(why=why):
            return Unobservable(f"cannot read the unit's ExecStart — {why}")
        case _ as unreachable:
            assert_never(unreachable)


def _unit_prefs_from(exec_start: str) -> Observation[Path]:
    match _systemctl_show("Environment"):
        case Seen(value=env):
            return _unit_prefs_with_env(exec_start, _home_env(env))
        case Unobservable(why=ewhy) | Failed(why=ewhy):
            return Unobservable(f"cannot read the unit's Environment — {ewhy}")
        case _ as unreachable:
            assert_never(unreachable)


def _unit_prefs_with_env(exec_start: str, home: str) -> Observation[Path]:
    if _RE_FSDIR.search(exec_start) or home:
        return prefs_path_from(exec_start, "", home)
    match _systemctl_show("User"):
        case Seen(value=user):
            return prefs_path_from(exec_start, user, "")
        case Unobservable(why=uwhy) | Failed(why=uwhy):
            return Unobservable(f"cannot read the unit's User= — {uwhy}")
        case _ as unreachable:
            assert_never(unreachable)


def unit_state_root() -> Observation[Path]:
    """The state root (fsdir) the meshtasticd unit launches with — the dir
    whose prefs/ hold the node identity. Same resolution as the prefs reader
    above; in MeshForge fleet_backup.sh consumes it via scripts/meshtasticd_state_root.py
    so the backup and the TX power pane can never disagree on WHICH tree is live.
    A loaded unit with an EMPTY ExecStart is Unobservable — prefs_path_from
    would otherwise resolve it to /root as if a root-run daemon existed."""
    match _systemctl_show("ExecStart"):
        case Seen(value=es) if not es.strip():
            return Unobservable("the meshtasticd unit has an empty ExecStart")
        case Seen() | Unobservable() | Failed():
            pass
        case _ as unreachable_es:
            assert_never(unreachable_es)
    match _unit_prefs_path():
        case Seen(value=p):
            return Seen(p.parent.parent)
        case Unobservable() | Failed() as other:
            return other
        case _ as unreachable:
            assert_never(unreachable)
