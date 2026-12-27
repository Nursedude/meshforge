"""Find and reinstall the packages this app needs: what "Settings > Updates" promises.

Screens that meet a missing package send the user to Settings > Updates. This
is the part that keeps that promise, with no git and no new version needed.

Rules:
  * Missing means it does not import (or, for Reticulum, its command does not
    run) for the user running the app. A check that could not finish is UNKNOWN
    and nothing is installed for it.
  * Reticulum comes first and only from the pin, into the system python where
    rnsd reads it; the app's venv sees system packages, so it gets no copy.
  * A working Reticulum is never replaced and rnsd is never restarted here.
  * Success is a second check after the install, never pip's exit code.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, List, Optional

from utils.deployment_profiles import load_profile
from utils.pip_install import (
    PINNED_RNS, PipResult, check_import, install_pinned_rns, pip_install, resolve_target_python)
from utils.requirements_floor import read_floor

OK = "ok"
MISSING = "missing"
UNKNOWN = "could not check"
OFF = "off"            # not part of this box's saved profile
BLOCKED = "blocked"    # missing, but installing it would replace a working Reticulum

REQUIREMENTS = PINNED_RNS.parents[1] / "requirements.txt"
RNS = "Reticulum (RNS, LXMF)"
#: Files requirements.txt includes that this does not install line by line:
#: rns.txt has its own installer, dev.txt is for tests.
_NOT_LINE_BY_LINE = ("rns.txt", "dev.txt")

#: Package name -> the module that proves it. A test pins it to requirements.txt.
MODULES = {
    "rich": "rich", "pyyaml": "yaml", "requests": "requests", "distro": "distro",
    "meshtastic": "meshtastic", "folium": "folium", "paho-mqtt": "paho.mqtt.client",
    "psutil": "psutil", "websockets": "websockets", "prometheus_client": "prometheus_client",
    "qrcode": "qrcode",
}

_PROBE_TIMEOUT = 30       # a cold import on a small Pi
_INSTALL_TIMEOUT = 600


@dataclass(frozen=True)
class Part:
    """One thing the app needs, and how it stands."""

    name: str
    state: str
    detail: str = ""
    spec: str = ""        # what pip is asked for; empty for Reticulum
    module: str = ""
    python: str = ""


def requirement_name(spec: str) -> str:
    return re.split(r"[\s<>=!~;\[]", spec.strip(), maxsplit=1)[0].lower()


def requirement_specs() -> List[str]:
    """Every package line requirements.txt leads to. Raises OSError if unreadable."""
    specs = []

    def read(path: Path) -> None:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if line.startswith("-r "):
                child = path.parent / line[3:].strip()
                if child.name not in _NOT_LINE_BY_LINE:
                    read(child)
            elif line:
                specs.append(line)

    read(REQUIREMENTS)
    return specs


def pinned_rns_version() -> str:
    """The Reticulum version rns.txt pins, or '' if it cannot be read."""
    try:
        m = re.search(r"^# MF-FORK-PIN rns (\S+)", PINNED_RNS.read_text(encoding="utf-8"), re.M)
    except OSError:
        return ""
    return m.group(1) if m else ""


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else ""


def _rnsd_uses_meshtastic() -> bool:
    return Path("/etc/reticulum/interfaces/Meshtastic_Interface.py").exists()


def _rns_command_fault() -> Optional[str]:
    """Why the Reticulum commands do not run; '' if they do, None if unknown.

    ``--version`` runs the script in its own python, so one left behind without
    its package is seen. It opens no connection to rnsd.
    """
    for name in ("rnsd", "rnstatus"):
        if not shutil.which(name):
            return f"the {name} command is not installed"
    try:
        r = subprocess.run([shutil.which("rnstatus"), "--version"],
                           capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
    except (subprocess.SubprocessError, OSError):
        return None
    if r.returncode == 0:
        return ""
    return "rnstatus does not run: " + (_last_line(r.stderr) or f"exit code {r.returncode}")


def _import(module: str, python: str) -> PipResult:
    return check_import(module, python=python, timeout=_PROBE_TIMEOUT)


def _check_rns(python: str) -> Part:
    command = _rns_command_fault()
    rns, lxmf = _import("RNS", python), _import("LXMF", python)
    if command:
        state, why = MISSING, command
    elif not rns.ok and rns.returncode is not None:
        state, why = MISSING, _last_line(rns.detail)
    elif command is None or not rns.ok:
        return Part(RNS, UNKNOWN, "the check did not finish", python=python)
    elif lxmf.ok:
        return Part(RNS, OK, rns.stdout.strip(), python=python)
    elif lxmf.returncode is None:
        return Part(RNS, UNKNOWN, "the LXMF check did not finish", python=python)
    else:
        # Reticulum works and only LXMF is gone. The two are pinned together,
        # so LXMF can be added only beside the pinned Reticulum.
        system = _import("RNS", "python3")
        have, pin = system.stdout.strip(), pinned_rns_version()
        if system.ok and pin and have == pin:
            state, why = MISSING, "LXMF is not installed"
        else:
            state, why = BLOCKED, (
                f"LXMF is not installed. Reticulum {have or '(unknown version)'} works and is not "
                f"the version this app pins ({pin or 'unreadable'}), so it was left alone. Move "
                "Reticulum first (scripts/fork_roll_install.py), then repair again.")
    profile = load_profile()
    if profile is not None and profile.feature_flags.get("rns") is False:
        return Part(RNS, OFF, f"not used by this box's profile ({profile.display_name})",
                    python=python)
    return Part(RNS, state, why, python=python)


def _check(part: Part) -> Part:
    """The same part, looked at now."""
    if part.name == RNS:
        return _check_rns(part.python)
    r = _import(part.module, part.python)
    if r.ok:
        return replace(part, state=OK, detail="")
    if r.returncode is None:
        return replace(part, state=UNKNOWN, detail=_last_line(r.detail))
    return replace(part, state=MISSING, detail=_last_line(r.detail))


def survey() -> List[Part]:
    """Every part this app needs, checked now. Installs nothing."""
    python = resolve_target_python()
    parts = [_check_rns(python)]
    try:
        specs = requirement_specs()
    except OSError as e:
        return parts + [Part("Python packages", UNKNOWN, f"the package list is unreadable: {e}")]
    for spec in specs:
        name = requirement_name(spec)
        if name == "meshtastic":
            # the reviewed version, never "whatever is newest today"
            floor = read_floor(name)
            spec = f"{name}=={floor}" if floor else spec
        part = Part(name, UNKNOWN, spec=spec, module=MODULES.get(name, name), python=python)
        parts.append(_check(part))
        # rnsd's radio plugin reads it from the system python (Issue #24)
        if name == "meshtastic" and python != "python3" and _rnsd_uses_meshtastic():
            parts.append(_check(replace(part, name="meshtastic (for rnsd)", python="python3")))
    return parts


def _install_rns(part: Part) -> PipResult:
    if _rns_command_fault() == "" and _import("RNS", part.python).ok:
        # only LXMF is gone: add it, leave the pinned Reticulum's files alone
        return pip_install([], python="python3", requirements_file=PINNED_RNS, sudo=True,
                           retry_on_conflict=False, timeout=_INSTALL_TIMEOUT)
    return install_pinned_rns()


def _install(part: Part) -> Part:
    if part.name == RNS:
        result = _install_rns(part)
        now = _check(part)
    else:
        kw = dict(python=part.python, sudo=part.python == "python3", timeout=_INSTALL_TIMEOUT)
        result = pip_install([part.spec], **kw)
        now = _check(part)
        if result.ok and now.state == MISSING:
            # pip counts it as installed and it still does not import: its files
            # are damaged. Once more, this package alone.
            result = pip_install([part.spec], extra_args=["--force-reinstall", "--no-deps"], **kw)
            now = _check(part)
    if now.state != OK and not result.ok:
        return replace(now, detail=(result.detail or now.detail)[-400:])
    return now


def repair(parts: List[Part], progress: Callable[[str], None] = lambda name: None) -> List[Part]:
    """Install every MISSING part and return each one as it stands afterwards."""
    done = []
    for part in parts:
        if part.state == MISSING:
            progress(part.name)
            done.append(_install(part))
    return done
