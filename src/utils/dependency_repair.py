"""Find and reinstall the packages this app needs: what "Configuration > Software Updates" promises.

Screens that meet a missing package send the user to Configuration > Software Updates. This
is the part that keeps that promise, with no git and no new version needed.

Rules:
  * Missing means it does not import (or, for Reticulum, its command does not
    run) for the user running the app. A check that could not finish is UNKNOWN
    and nothing is installed for it.
  * Reticulum comes first and only from the pin, into the system python where
    rnsd reads it; the app's venv sees system packages, so it gets no copy.
  * A working Reticulum is never replaced and rnsd is never restarted here.
    install.sh's default puts it in the app's venv, whose commands are on no
    PATH: there the repair copies those small scripts to where the screens
    look and adds no second Reticulum. Copies, not links: a dead link makes
    every later install of Reticulum fail or write through it.
  * Success is a second check after the install, never pip's exit code.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from utils.deployment_profiles import load_profile
from utils.pip_install import (
    PINNED_RNS, PipResult, check_import, install_pinned_rns, pip_install, resolve_target_python)
from utils.paths import ReticulumPaths, get_real_user_home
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

#: Where a venv's Reticulum commands are put so every screen finds them.
COMMAND_DIR = Path("/usr/local/bin")
_COMMANDS = ("rnsd", "rnstatus", "rnpath", "rnprobe", "rnid", "rncp", "rnx", "rnodeconf", "lxmd")

_PROBE_TIMEOUT = 30       # a cold import on a small Pi
_INSTALL_TIMEOUT = 600
_RNS_TIMEOUT = 900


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
    return (ReticulumPaths.get_interfaces_dir() / "Meshtastic_Interface.py").exists()


def _only_for_the_operator(module: str) -> str:
    """A note when the operator's own ~/.local has the module this user cannot load."""
    from utils.watchdog_probe_core import env_site_globs
    top, home = module.split(".")[0], get_real_user_home()
    for pattern in env_site_globs(labels=("user-site",))["user-site"]:
        if any(os.path.exists(os.path.join(site, name))
               for site in glob.glob(pattern.replace("{home}", str(home)))
               for name in (top, f"{top}.py")):
            return " (A copy in ~/.local works for your own user only; the app needs its own.)"
    return ""


def _rns_command_fault(folder: Optional[Path] = None) -> Tuple[Optional[str], str]:
    """(why the Reticulum commands do not run, their version).

    The reason is '' if they run and None if unknown. ``folder`` looks there
    instead of on the PATH.
    ``--version`` runs the script in its own python, so one left behind without
    its package is seen. It opens no connection to rnsd.
    """
    for name in ("rnsd", "rnstatus"):
        if not _command(name, folder):
            return f"the {name} command is not installed", ""
    try:
        r = subprocess.run([_command("rnstatus", folder), "--version"],
                           capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
    except OSError as e:       # its python is gone, say after a system upgrade
        return f"rnstatus does not run: {e}", ""
    except subprocess.SubprocessError:
        return None, ""
    if r.returncode == 0:
        words = (r.stdout or "").split()
        return "", words[-1] if words else ""
    return "rnstatus does not run: " + (_last_line(r.stderr) or f"exit code {r.returncode}"), ""


def _command(name: str, folder: Optional[Path]) -> Optional[str]:
    return shutil.which(name, path=str(folder)) if folder else shutil.which(name)


def _venv_commands(python: str) -> Optional[Path]:
    """The venv's command folder, if Reticulum's commands run from there."""
    folder = Path(python).parent
    if not folder.is_absolute() or _rns_command_fault(folder)[0] != "":
        return None
    return folder


def _import(module: str, python: str) -> PipResult:
    return check_import(module, python=python, timeout=_PROBE_TIMEOUT)


def _blocked(have: str, what: str) -> Tuple[str, str]:
    return BLOCKED, (
        f"{what} Reticulum {have or '(unknown version)'} works and is not the version this app "
        f"pins ({pinned_rns_version() or 'unreadable'}), so it was left alone. Move Reticulum "
        "first (scripts/fork_roll_install.py), then repair again.")


def _judge_rns(python: str) -> Tuple[str, str]:
    command, command_version = _rns_command_fault()
    rns, lxmf = _import("RNS", python), _import("LXMF", python)
    pin = pinned_rns_version()
    loads = rns.stdout.strip() if rns.ok else ""
    if command is None or (not rns.ok and rns.returncode is None):
        return UNKNOWN, "the check did not finish"
    if command:
        if not rns.ok:
            return MISSING, command + "." + _only_for_the_operator("RNS")
        if _venv_commands(python):
            return MISSING, (f"Reticulum {loads} works inside this app, but its commands are not "
                             f"where the screens look. The repair puts them in {COMMAND_DIR}.")
        # the module loads and its commands are gone: the same version may be
        # laid down again, another version is somebody's working Reticulum
        return (MISSING, command) if pin and loads == pin else _blocked(loads, command + ".")
    if not rns.ok:
        if pin and command_version == pin:
            return MISSING, "the app cannot load it: " + _last_line(rns.detail)
        return _blocked(command_version, "This app cannot load it.")
    if lxmf.ok:
        return OK, loads
    if lxmf.returncode is None:
        return UNKNOWN, "the LXMF check did not finish"
    # Only LXMF is gone. The two are pinned together, so it can be added only
    # beside the pinned Reticulum.
    if pin and loads == pin:
        return MISSING, "LXMF is not installed." + _only_for_the_operator("LXMF")
    return _blocked(loads, "LXMF is not installed.")


def _check_rns(python: str) -> Part:
    state, why = _judge_rns(python)
    if state != OK:
        profile = load_profile()
        if profile is not None and profile.feature_flags.get("rns") is False:
            state, why = OFF, f"not used by this box's profile ({profile.display_name})"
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
    return replace(part, state=MISSING,
                   detail=_last_line(r.detail) + _only_for_the_operator(part.module))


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


def _runs(command: Path) -> bool:
    """False only when the command certainly does not run."""
    try:
        return subprocess.run([str(command), "--version"], capture_output=True, text=True,
                              timeout=_PROBE_TIMEOUT).returncode == 0
    except OSError:
        return False
    except subprocess.SubprocessError:
        return True


def _clear_dead_links() -> None:
    for name in _COMMANDS:
        link = COMMAND_DIR / name
        if link.is_symlink() and not link.exists():
            link.unlink()


def _place_commands(folder: Path) -> PipResult:
    """Copy a venv's Reticulum commands into COMMAND_DIR, never over one that runs."""
    try:
        for name in _COMMANDS:
            source, target = folder / name, COMMAND_DIR / name
            if source.exists() and not (target.exists() and _runs(target)):
                # beside it, then moved over: never written through a link
                fresh = COMMAND_DIR / f".{name}.meshforge"
                shutil.copyfile(source, fresh)
                fresh.chmod(0o755)
                os.replace(fresh, target)
    except OSError as e:
        return PipResult(False, detail=f"could not place the Reticulum commands: {e}")
    return PipResult(True, detail=f"commands placed from {folder}")


def _install_rns(part: Part) -> PipResult:
    app = part.python

    def into_app() -> PipResult:
        return pip_install([], python=app, requirements_file=PINNED_RNS, ignore_installed=True,
                           timeout=_RNS_TIMEOUT, verify_import="RNS")

    try:
        _clear_dead_links()
    except OSError as e:
        return PipResult(False, detail=f"could not clear a dead Reticulum link: {e}")
    command = _rns_command_fault()[0]
    loads, system = _import("RNS", app).ok, _import("RNS", "python3")
    if loads and command:
        folder = _venv_commands(app)
        if folder:
            return _place_commands(folder)
        if not system.ok:
            # it lives in the app's venv and its scripts are gone: put it back there
            result = into_app()
            return _place_commands(Path(app).parent) if result.ok else result
    elif loads:
        # only LXMF is gone: add it beside the pinned Reticulum, whose own
        # files are left alone
        home = "python3" if system.ok and system.stdout.strip() == pinned_rns_version() else app
        return pip_install([], python=home, requirements_file=PINNED_RNS, sudo=home == "python3",
                           retry_on_conflict=False, timeout=_INSTALL_TIMEOUT)
    if command or not system.ok:
        result = install_pinned_rns(timeout=_RNS_TIMEOUT)
        if not result.ok:
            return result
    # a venv that cannot see system packages needs its own
    return PipResult(True) if _import("RNS", app).ok else into_app()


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
    if now.state != OK:
        return replace(now, detail=f"The repair ran and did not fix this. {now.detail}")
    return now


def repair(parts: List[Part], progress: Callable[[str], None] = lambda name: None) -> List[Part]:
    """Install every MISSING part and return each one as it stands afterwards."""
    done = []
    for part in parts:
        if part.state == MISSING:
            progress(part.name)
            done.append(_install(part))
    return done
