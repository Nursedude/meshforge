"""The one place that decides which meshtasticd service a box runs.

Every installer comes here: scripts/install_noc.sh, the in-app install and the
orchestrator's repair. The radio must not run as root, and THE RISK IS THE DATA:
a radio that ran as root keeps the node's identity and channels under /root, and
under another user it comes back as a NEW node. So:

  * the Debian package's own unit (it runs as ``meshtasticd``) is used as it is;
  * a unit somebody chose, or an older install wrote, is never touched. Moving
    such a radio off root is utils/radio_account.py's job: it takes the data
    along and proves the result;
  * the "No radio detected" placeholder an old install wrote (it only echoes)
    gives way to the package's unit;
  * a self-built binary without the package gets a unit for the ``meshtasticd``
    user, which is made when missing;
  * only where this box's node is still under /root and no chosen unit runs it
    is a root unit written, and the message says so.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).

  sudo python3 src/utils/meshtasticd_setup.py     what the installer runs
"""
import logging
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Tuple

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils.service_check import _sudo_cmd, _sudo_write  # noqa: E402

logger = logging.getLogger(__name__)

#: Longer than the package unit's RestartSec=3. How long a daemon without a
#: radio takes to give up is NOT measured: the dialog names the seconds.
SETTLE_S = 6.0

MAIN_CONFIG = Path('/etc/meshtasticd/config.yaml')
CONFIG_TEMPLATE = Path(__file__).resolve().parents[2] / 'templates' / 'config.yaml'
LOCAL_UNIT = Path('/etc/systemd/system/meshtasticd.service')
PACKAGE_UNITS = (Path('/usr/lib/systemd/system/meshtasticd.service'),
                 Path('/lib/systemd/system/meshtasticd.service'))
UNIT_TEMPLATE = CONFIG_TEMPLATE.parent / 'systemd' / 'meshtasticd-native.service'
USER = 'meshtasticd'
HOME = Path('/var/lib/meshtasticd')
#: the groups the Debian package gives its user, those that exist here
GROUPS = ('spi', 'gpio', 'i2c', 'dialout', 'plugdev')
#: a root radio's data is there once this file is (the folder alone is not:
#: `meshtasticd --version` as root can leave an empty one)
ROOT_NODE = Path('/root/.portduino/default/prefs/device.proto')


def ensure_main_config() -> Tuple[bool, str]:
    """Write config.yaml only when it is missing or empty."""
    try:
        if MAIN_CONFIG.exists() and MAIN_CONFIG.read_text().strip():
            return True, "config.yaml kept as it is"
        content = CONFIG_TEMPLATE.read_text()
    except (OSError, UnicodeDecodeError) as e:
        return False, f"config.yaml could not be checked: {e}"
    if not MAIN_CONFIG.parent.is_dir():
        return False, f"{MAIN_CONFIG.parent} does not exist: meshtasticd is not installed"
    return _sudo_write(str(MAIN_CONFIG), content)


def package_unit_present() -> bool:
    return any(p.is_file() for p in PACKAGE_UNITS)


def _run(argv, privileged: bool = True) -> Tuple[bool, str]:
    try:
        r = subprocess.run(_sudo_cmd(argv) if privileged else argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{' '.join(argv)}: {e}"
    return r.returncode == 0, (r.stderr or r.stdout or '').strip()


def _settings(unit_text: str):
    """(key, value) pairs as systemd reads them: spaces around = are ignored."""
    for ln in unit_text.splitlines():
        ln = ln.strip()
        if '=' in ln and not ln.startswith(('#', ';')):
            key, value = ln.split('=', 1)
            yield key.strip(), value.strip()


def is_placeholder(unit_text: str) -> bool:
    """True when the unit's only command is the installer's /bin/echo."""
    starts = [v for k, v in _settings(unit_text) if k == 'ExecStart']
    return bool(starts) and all(v.startswith('/bin/echo') for v in starts)


#: Drop-in settings that say when or how hard to run, never what runs or as
#: whom. Anything else is somebody's choice of service. An allowlist: a key
#: nobody thought of must protect the unit, not expose it.
_HARMLESS_KEYS = frozenset({
    'After', 'Wants', 'ExecStartPre', 'TimeoutStartSec', 'TimeoutStopSec',
    'Restart', 'RestartSec', 'StartLimitBurst', 'StartLimitIntervalSec',
    'MemoryMax', 'LogFilterPatterns', 'Description', 'Documentation',
})


def _dropin_is_a_choice() -> bool:
    folder = LOCAL_UNIT.with_name(LOCAL_UNIT.name + '.d')
    return any(key not in _HARMLESS_KEYS
               for conf in sorted(folder.glob('*.conf'))
               for key, _ in _settings(conf.read_text()))


def _there(path: Path) -> bool:
    return _run(['test', '-e', str(path)])[0]


def node_is_roots(running_package: bool = False) -> Optional[bool]:
    """Is this box's node the one in root's home? None = could not be asked.

    Both homes can hold one: the package migrates by COPY and leaves root's, and
    its first start makes a new one beside a root radio's. The one written last is
    the one that ran. ``running_package``: the package's service is already in
    charge, so only a home without any node of its own says otherwise."""
    if not _run(['true'])[0]:
        return None                     # no privilege: `test` below would say "no"
    if not _there(ROOT_NODE):
        return False
    own = HOME / '.portduino' / 'default' / 'prefs' / 'device.proto'
    if not _there(own):
        return True
    return not running_package and _run(['test', str(ROOT_NODE), '-nt', str(own)])[0]


def ensure_user() -> Tuple[bool, str]:
    """The account the Debian package makes, for a binary that came without it."""
    steps = []
    try:
        pwd.getpwnam(USER)
    except KeyError:
        steps.append(['useradd', '--system', '--user-group', '--no-create-home',
                      '--home-dir', str(HOME), '--shell', '/usr/sbin/nologin', USER])
    # always: a run that stopped after useradd is finished by the next one
    here = [g for g in GROUPS if _run(['getent', 'group', g], privileged=False)[0]]
    if here:
        steps.append(['usermod', '-a', '-G', ','.join(here), USER])
    steps.append(['install', '-d', '-o', USER, '-g', USER, '-m', '0755', str(HOME)])
    return _steps(steps)


def ready_user() -> Tuple[bool, str]:
    """The account is there and can read its settings."""
    ok, out = ensure_user()
    return _steps([_own_settings()]) if ok else (ok, out)


def _steps(steps: List[List[str]]) -> Tuple[bool, str]:
    """Run each; stop at, and name, the first that fails."""
    for argv in steps:
        ok, out = _run(argv)
        if not ok:
            return False, f"{' '.join(argv)} failed: {out or 'no reason given'}"
    return True, ""


def _own_settings() -> List[str]:
    """What the package does on install: its user owns the settings folder. The
    installer's own ssl/ (root, 0700) would keep the web certificate from it."""
    return ['chown', '-R', '--no-dereference', f'{USER}:{USER}', str(MAIN_CONFIG.parent)]


def _write_unit(as_root: bool, before: List[List[str]], dropin: bool) -> Tuple[bool, str]:
    """``before``, then the unit LAST: a step that failed leaves the old file, so
    the next try starts over instead of finding a finished-looking service."""
    binary = shutil.which('meshtasticd')
    if not binary:
        return False, "no meshtasticd program was found, so no service can start one"
    try:
        text = UNIT_TEMPLATE.read_text().replace('@MESHTASTICD_BIN@', binary)
    except (OSError, UnicodeDecodeError) as e:
        return False, f"the service template could not be read: {e}"
    if as_root:
        text = text.replace(f'User={USER}\nGroup={USER}\n', 'User=root\n')
    else:
        ok, out = ready_user()
        if not ok:
            return False, f"the {USER} user could not be made ready: {out}"
    ok, out = _steps(before)
    if not ok:
        return False, out
    ok, out = _sudo_write(str(LOCAL_UNIT), text)
    if not ok:
        return False, f"{LOCAL_UNIT} was not written: {out}"
    ok, out = _steps([['systemctl', 'daemon-reload']])
    if not ok:
        return False, out
    if dropin:
        return True, "wrote a service; this box's own drop-in changes who or what it runs"
    if as_root:
        return True, ("the radio's data is still in root's home, so its service runs as "
                      "root and it stays the same node. System > Radio Off Root "
                      "in the app moves it to its own user")
    return True, f"wrote a service that runs as the {USER} user"


def settle_unit() -> Tuple[bool, str]:
    """Leave exactly one usable meshtasticd unit."""
    if LOCAL_UNIT.is_symlink() and str(LOCAL_UNIT.readlink()) == '/dev/null':
        return False, "the meshtasticd service is masked (switched off on purpose)"
    reload = ['systemctl', 'daemon-reload']
    stop: List[List[str]] = []
    try:
        chosen = _dropin_is_a_choice()
        local = LOCAL_UNIT.exists() or LOCAL_UNIT.is_symlink()
        if local:
            chosen = chosen or not is_placeholder(LOCAL_UNIT.read_text())
    except (OSError, UnicodeDecodeError) as e:
        return False, f"the existing service files could not be read: {e}"
    package = package_unit_present()
    if chosen and (local or package):
        # The reload finishes an earlier try that stopped there: systemd would
        # still run the placeholder it holds in memory.
        ok, out = _steps([reload])
        return ok, (f"kept the existing service file {LOCAL_UNIT}" if local else
                    "kept the package's service with this box's own changes") if ok else out
    if local:
        # Stop first: the placeholder stays "active (exited)", and a later start
        # then returns 0 without starting anything (drilled 2026-12-25).
        stop = [['systemctl', 'stop', 'meshtasticd']]
    in_root = node_is_roots(running_package=package and not local)
    if in_root is None:
        return False, "whether root's home holds this node's identity could not be checked"
    if in_root or not package:
        return _write_unit(in_root, stop, chosen)
    if not local:
        ok, out = _steps([_own_settings(), reload])
        left = (f". Another node's data is in {ROOT_NODE.parents[1]}: this service does not "
                "use it") if _there(ROOT_NODE) else ""
        return ok, f"using the package's own service{left}" if ok else out
    # reenable, not enable: enable leaves the boot link pointing at the file
    # removed here. Only when it was enabled: this repair must not change
    # whether the service starts at boot.
    steps = [_own_settings(), *stop, ['rm', '-f', str(LOCAL_UNIT)], reload]
    if _run(['systemctl', 'is-enabled', 'meshtasticd'], privileged=False)[0]:
        steps.append(['systemctl', 'reenable', 'meshtasticd'])
    ok, out = _steps(steps)
    if not ok:
        return False, out
    logger.info("Removed the placeholder meshtasticd unit; the package's unit applies")
    return True, "replaced the placeholder with the package's own service"


def remove_usb_config() -> Tuple[bool, str]:
    """Remove config.d/usb-serial.yaml. The package gives /etc/meshtasticd to
    its own user, so a plain unlink fails for a normal operator."""
    path = MAIN_CONFIG.parent / 'config.d' / 'usb-serial.yaml'
    try:
        if not (path.exists() or path.is_symlink()):
            return True, ""
    except OSError:
        pass  # a closed directory: rm -f below decides, with privilege
    ok, out = _run(['rm', '-f', str(path)])
    return ok, "removed usb-serial.yaml" if ok else f"{path} was not removed: {out}"


def _main_pid() -> Optional[int]:
    """The daemon's PID, 0 when nothing runs, None when it cannot be read."""
    ok, out = _run(['systemctl', 'show', '-p', 'MainPID', '--value', 'meshtasticd'],
                   privileged=False)
    return int(out) if ok and out.isdigit() else None


def stays_running(wait_s: float = SETTLE_S) -> Optional[bool]:
    """True when the same process is there before and after a wait; None when
    that could not be observed.

    A started unit proves nothing: a daemon that finds no radio exits, and
    systemd keeps starting it again.
    """
    before = _main_pid()
    if not before:
        return None if before is None else False
    time.sleep(wait_s)
    after = _main_pid()
    return None if after is None else after == before


class Installed(NamedTuple):
    running: Optional[bool]     # still up after SETTLE_S; None = could not tell
    unit: str                   # which service it uses, in words
    problems: List[str]


def finish_install(enable: Callable[..., Tuple[bool, str]]) -> Installed:
    """What the in-app install does once the program is there. ``enable`` =
    service_check.enable_service."""
    problems = [msg for ok, msg in (ensure_main_config(), remove_usb_config()) if not ok]
    ok, unit = settle_unit()
    if ok:
        ok, msg = enable('meshtasticd', start=True)
        if not ok:
            problems.append(msg)
    else:
        problems.append(unit)
    if problems:
        return Installed(False, unit, problems)
    running = stays_running()
    if running is None:
        problems.append("meshtasticd was started, but whether it stays running "
                        "could not be checked.")
    elif not running:
        problems.append("meshtasticd was started but does not stay running. "
                        "That is expected until your radio is selected.")
    return Installed(running, unit, problems)


def main() -> int:
    if os.geteuid() != 0:
        print("this needs root (Admin mode)", file=sys.stderr)
        return 2
    ok, msg = settle_unit()
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
