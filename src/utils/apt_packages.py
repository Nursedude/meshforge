"""In-app apt install — the SHARED implementation for TUI callers.

The In-Domain Principle (MF018) says the fix comes to the operator: when the
TUI needs a system package (``tmux`` for the NomadNet unit, ``dialog`` for
the in-app config editor — whiptail has no editbox), it offers the install
and runs it here instead of printing a shell command. Formerly a private
method of ``_nomadnet_service_ops.py``; lifted 2026-10-30 when the editor
needed the same act (a fixed mechanism with copies drifts). 2026-12-08: the
older copies (service_menu.py x2, radio_menu.py pipx with a 60 s timeout,
main.py's no-dialog-layer bootstrap, pip_install's python3-pip step, the
orchestrator's install_command runner) now call this; the dead
utils/emoji.py installer was deleted. ``tests/test_apt_install_one_path.py``
fails on a NEW copy. Only ``updates/meshtasticd_apt.py`` keeps its own argv:
a hold-aware ``--only-upgrade`` of an installed package is another act.

Contract: ``apt_install(*packages) -> (ok, output)``; never raises on a
failed install (timeout, missing apt, non-zero exit all return False with
the reason). No package, or a name apt would not read as ONE package,
raises ValueError — callers pass constants, so that is a programming error.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Tuple

#: Debian package-name grammar (policy 5.6.1): lowercase alnum, then
#: [a-z0-9+.-]; at least two characters; never a leading '-' (an option).
_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]+\Z")


#: Same room the other in-app installers get (pip_install 600 s): a timeout
#: SIGKILLs sudo mid-dpkg, leaving the lock held or dpkg "interrupted".
DEFAULT_TIMEOUT_S = 600


#: Output is CAPTURED (the TUI shows it after), so nothing can answer a
#: prompt: debconf goes noninteractive and a conffile conflict KEEPS the
#: operator's file (confdef, else confold) instead of waiting unseen until
#: the timeout kills dpkg mid-configure (review r1, 12-08). Same options
#: updates/meshtasticd_apt.py has run on the fleet since its upgrade path.
#: LC_ALL=C: the stale-index retry reads apt's TEXT, and a de_DE box says
#: "Paket … kann nicht gefunden werden" (Fable r2, 12-08). ``env`` rides
#: AFTER sudo so its env_reset cannot drop these; a sudoers rule that allows
#: only /usr/bin/apt-get would refuse the ``env`` command — same shape as
#: meshtasticd_apt.py, so not a new constraint on this fleet.
_APT_ENV_PREFIX = ["env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive"]
_APT_CONF_OPTS = ["-o", "Dpkg::Options::=--force-confdef",
                  "-o", "Dpkg::Options::=--force-confold"]


#: apt's C-locale text for "the package index is stale": an empty index
#: (fresh image), a version that left the mirror (lists weeks old → 404),
#: or a package the old index does not offer. Anything else is a real
#: failure and is NOT retried.
_STALE_INDEX_SIGNS = (
    "Unable to locate package",
    "Unable to fetch some archives",
    "has no installation candidate",
)


def _apt(args, timeout):
    argv = _APT_ENV_PREFIX + ["apt-get"] + args
    if os.geteuid() != 0:
        argv = ["sudo"] + argv
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"apt-get {' '.join(args)} timed out after {timeout}s"
    except (subprocess.SubprocessError, OSError) as e:
        return False, f"apt-get {' '.join(args)} failed: {e}"
    return proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or "")).strip()


def apt_install(*packages: str, timeout: int = DEFAULT_TIMEOUT_S) -> Tuple[bool, str]:
    """Install one or more apt packages in ONE apt-get call; returns (ok, combined_output).

    Root runs apt-get directly; a non-root TUI goes through ``sudo`` (the
    Admin-mode privilege separation in CLAUDE.md), which prompts on the
    operator's tty when a password is needed. A first failure that apt
    words as a stale index (``_STALE_INDEX_SIGNS``) refreshes the index ONCE
    and retries; any other failure is returned as is.
    """
    if not packages:
        raise ValueError("apt_install needs at least one package name")
    for package in packages:
        if not isinstance(package, str) or not _PACKAGE_RE.match(package) \
                or ".." in package:
            raise ValueError(f"not a single apt package name: {package!r}")
    args = ["install", "-y", *_APT_CONF_OPTS, *packages]
    ok, out = _apt(args, timeout)
    if ok or not any(sign in out for sign in _STALE_INDEX_SIGNS):
        return ok, out
    up_ok, up_out = _apt(["update"], timeout)
    if not up_ok:
        return False, f"{out}\n\napt-get update also failed:\n{up_out}"
    return _apt(args, timeout)
