#!/usr/bin/env python3
"""Run the radio service (meshtasticd) as its own user, not root.

meshtasticd listens on the network, and units this project wrote ran it as
root. THE RISK IS THE DATA: a root one keeps the node's identity, keys and
channels under /root. Change the user without that folder and the node comes
back as a NEW node with no channels.

  radio_account.py check           say what would change; changes nothing
  radio_account.py apply           back up, copy, switch, start, prove; or put back
  radio_account.py undo BACKUP     root again, with the data as it is now

ONE file makes the switch: a drop-in, put in place by a rename after the data is
copied and on disk. No other service file is touched, and the old data stays
where it is until the new setup is proven. So a power cut at ANY moment leaves a
box that starts as the right node, either way.

The proof is the radio's own log (which folder it reads, every settings file
loaded, the radio chip opened), the same hardware and ports open, and the node
id. Settings files hold keys: they are compared by fingerprint, and nothing from
inside them, and no mesh traffic, is ever printed.

In the app: System > Radio Off Root. BYTE-IDENTICAL in MeshForge and MeshAnchor
(MeshForge scripts/parity_check.py).
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, NamedTuple, Optional, Tuple

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils.meshtasticd_state import _fields, _Malformed, unit_state_root  # noqa: E402
from utils.observation import Seen  # noqa: E402

UNIT = "meshtasticd.service"
USER = "meshtasticd"
ROOT_DATA = Path("/root/.portduino/default")
DROPIN = Path("/etc/systemd/system/meshtasticd.service.d/70-own-user.conf")
CONFIG = Path("/etc/meshtasticd")       # its settings and web certificate
BACKUPS = Path("/var/backups")
LOCK = Path("/run/meshtasticd-own-user.lock")
#: names the backup of a run that has not finished: the next run must see it
OPEN = "meshtasticd-own-user.unfinished"
#: rewritten while it runs (heard nodes, boot count): copied, never compared
LIVE_FILES = ("nodes.proto", "device.proto")
START_WAIT_S = 90       # the clock-sync hold is up to 60 s
SETTLE_S = 20           # longer than the 15 s a restart takes to come round
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Refused(RuntimeError):
    """Nothing was changed, and why."""


class Failed(RuntimeError):
    """It was tried; the text says how it ended."""


class _Stopped(BaseException):
    """A signal: the ssh session dropped, Ctrl-C, or somebody killed us."""


def _say(text: str) -> None:
    """A terminal that went away never stops the work."""
    with contextlib.suppress(OSError, ValueError):
        print(text, flush=True)


def _run(cmd: List[str], timeout: int = 60) -> Tuple[int, str]:
    try:                                # cwd: `find` fails in a folder its user cannot enter
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/",
                           stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, type(e).__name__
    return r.returncode, (r.stdout + (r.stderr if r.returncode else "")).strip()


def _must(cmd: List[str], timeout: int = 60) -> str:
    rc, out = _run(cmd, timeout)
    if rc:
        raise Failed(f"`{' '.join(cmd)}` failed ({rc}): {out[-300:]}")
    return out


class _Unread(Refused):
    """A question that got no answer this time; asked again while waiting."""


def _show(prop: str) -> str:
    rc, out = _run(["systemctl", "show", "-p", prop, "--value", UNIT])
    if rc:
        raise _Unread(f"systemctl could not say {prop}")
    return out


# --- the running service, measured -------------------------------------------

class Radio(NamedTuple):
    user: str
    data: Path                              # the folder it reads, from systemd's view
    needs: Tuple[Tuple[str, bool], ...]     # (path it has open, for writing)
    ports: Tuple[int, ...]

    @property
    def hardware(self) -> FrozenSet[str]:
        """Radio and bus devices. A USB device's number can change when it is
        opened again, so those count as one; terminals (a GPS) are not here."""
        return frozenset("a USB device" if p.startswith("/dev/bus/usb/") else p
                         for p, _ in self.needs
                         if p.startswith("/dev/") and not p.startswith("/dev/pts/"))

    @property
    def terminal(self) -> bool:
        return any(p.startswith("/dev/pts/") for p, _ in self.needs)


def _daemon_pid(main: int) -> int:
    """The process that IS the radio, not a start script around it."""
    pids = [main]
    group = _show("ControlGroup")
    if group:
        try:
            pids += [int(x) for x in Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split()]
        except (OSError, ValueError):
            pass                            # cgroup v1: the main process stays
    for pid in dict.fromkeys(pids):
        try:
            if "meshtasticd" in Path(os.readlink(f"/proc/{pid}/exe")).name:
                return pid
        except OSError:
            continue
    raise Refused("no meshtasticd process in the running service")


def _open_files(pid: int) -> Tuple[Dict[str, bool], set]:
    """({path: open for writing}, {socket links}) of a process."""
    files: Dict[str, bool] = {}
    sockets = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
            info = Path(f"/proc/{pid}/fdinfo/{fd}").read_text()
        except OSError:
            continue                        # closed while we looked
        if target.startswith("socket:"):
            sockets.add(target)
        elif target.startswith("/") and not target.endswith(" (deleted)") and target != "/dev/null":
            flags = int(next(ln.split()[1] for ln in info.splitlines()
                             if ln.startswith("flags:")), 8)
            files[target] = files.get(target, False) or bool(flags & (os.O_WRONLY | os.O_RDWR))
    return files, sockets


def _ports(sockets: set) -> Tuple[int, ...]:
    out = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for col in (r.split() for r in rows):
            if col[3] == "0A" and f"socket:[{col[9]}]" in sockets:
                out.add(int(col[1].rpartition(":")[2], 16))
    return tuple(sorted(out))


def _process_user(pid: int) -> str:
    line = next(ln for ln in Path(f"/proc/{pid}/status").read_text().splitlines()
                if ln.startswith("Uid:"))
    ids = [int(x) for x in line.split()[1:4]]
    return pwd.getpwuid(0 if 0 in ids else ids[1]).pw_name


def measure() -> Radio:
    main = int(_show("MainPID") or 0)
    if _show("ActiveState") != "active" or not main:
        raise Refused("the radio is not running. Start it first: what it has open now is "
                      "what its own user must be able to open")
    pid = _daemon_pid(main)
    root = unit_state_root()
    if not isinstance(root, Seen):
        raise Refused(f"where the radio keeps its data is unknown: {root}")
    files, sockets = _open_files(pid)
    return Radio(_process_user(pid), Path(root.value), tuple(sorted(files.items())),
                 _ports(sockets))


def _this_start() -> List[str]:
    """The radio's own log since it last started."""
    rc, out = _run(["journalctl", f"_SYSTEMD_INVOCATION_ID={_show('InvocationID')}",
                    "-o", "cat", "--no-pager"])
    if rc:                              # never its text: that is mesh traffic
        raise _Unread("the radio's log could not be read")
    return out.splitlines()


def _unproven(log: List[str], data: Path, settings: Dict[str, str]) -> str:
    """What the radio's own log does not show yet; "" = it said it all."""
    text = "\n".join(log)
    roots = re.findall(r"VFS root at (\S+)", text)
    if {Path(r) for r in roots} != {data}:
        return f"the radio's log does not say it reads {data}" + (
            f" (it says {roots[-1]})" if roots else "")
    for name in settings:
        if f"Loaded /prefs/{name} successfully" not in text:
            return f"the radio's log does not say it loaded {name}"
    if not re.search(r"\binit success\b", text):
        return "the radio's log does not say the radio chip opened"
    return ""


def _denials() -> int:
    """How often the radio was refused something. Counted, never quoted, and
    lines about messages left out: a text from the mesh can say anything."""
    return sum(1 for ln in _this_start()
               if re.search(r"permission denied|read-only file system|EACCES", ln, re.I)
               and not re.search(r"msg=|\[Router\]", ln))


# --- the node's data ---------------------------------------------------------

def _manifest(folder: Path) -> Dict[str, str]:
    """{relative path: sha256}. A link or special file is refused, never followed."""
    out = {}
    if folder.is_symlink() or not folder.is_dir():
        raise Refused(f"{folder} is not a plain folder")
    for at, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = Path(at) / name
            if p.is_symlink() or not (p.is_dir() or p.is_file()):
                raise Refused(f"{p} is not a plain file or folder")
        for name in files:
            p = Path(at) / name
            out[str(p.relative_to(folder))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def node_id(data: Path) -> str:
    """The node's own id: DeviceState.owner (3) . id (1). Not a text search: a
    message kept in the same file may name another node."""
    path = data / "prefs" / "device.proto"
    try:
        owner = next(v for f, _, v in _fields(path.read_bytes()) if f == 3 and isinstance(v, bytes))
        found = next(v for f, _, v in _fields(owner) if f == 1 and isinstance(v, bytes)).decode()
    except OSError as e:
        raise Refused(f"{path}: {type(e).__name__}") from e
    except (_Malformed, StopIteration, UnicodeDecodeError):
        found = ""
    if not re.fullmatch(r"![0-9a-f]{8}", found):
        raise Refused(f"{path} does not say which node this is")
    return found


def settings_of(data: Path) -> Dict[str, str]:
    """{settings file: sha256}, LIVE_FILES left out."""
    prefs = data / "prefs"
    try:
        found = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(prefs.glob("*.proto")) if p.name not in LIVE_FILES}
    except OSError as e:
        raise Refused(f"{prefs}: {type(e).__name__}") from e
    if not found:
        raise Refused(f"{prefs} holds no settings files")
    return found


def _changed(before: Dict[str, str], now: Dict[str, str]) -> List[str]:
    return sorted(n for n in before if now.get(n) != before[n])


def _copy(src: Path, dst: Path) -> None:
    """A checked copy, on disk, under its name only when it is whole: a half
    one (a full disk) must never pass for the data."""
    os.rename(_copy_part(src, dst), dst)
    os.sync()


def _copy_part(src: Path, dst: Path) -> Path:
    part = dst.with_name(f".{dst.name}.part")
    if part.exists():
        shutil.rmtree(part)                 # our own half copy of an earlier try
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _must(["cp", "-a", "--no-target-directory", str(src), str(part)])
    if _manifest(part) != _manifest(src):
        raise Failed(f"the copy for {dst} is not identical to {src}")
    os.sync()
    return part


def _replace(src: Path, dst: Path, keep: Path) -> None:
    """``dst`` becomes a checked copy of ``src``. The copy is whole and on disk
    before ``dst`` moves, so there is no moment without the node's data that a
    sync could make last."""
    old = dst.with_name(f".{dst.name}.old")
    part = _copy_part(src, dst)
    if dst.exists():
        os.rename(dst, old)
    os.rename(part, dst)
    os.sync()
    if old.exists():
        _aside(old, keep, "rejected")


def _aside(path: Path, keep: Path, name: str) -> None:
    """Never deletes a node's data: it goes into the backup folder."""
    shutil.move(str(path), tempfile.mkdtemp(prefix=f"{name}-", dir=keep))
    os.sync()


# --- check -------------------------------------------------------------------

class Plan(NamedTuple):
    radio: Radio
    node: str
    target: Path
    dropin: str


def _as_user(path: str, write: bool) -> bool:
    test = ["test", "-r", path] + (["-a", "-w", path] if write else [])
    return _run(["runuser", "-u", USER, "--", *test], 20)[0] == 0


def _dropin_text() -> str:
    """The same user, group and capability as the Debian package's own service.
    The clock hold's helper needs root to arm its retry, and ``+`` gives one
    start step that. The step is repeated here: its own file stays untouched."""
    text = ("# Written by utils/radio_account.py: the radio does not run as root.\n"
            f"[Service]\nUser={USER}\nGroup={USER}\nAmbientCapabilities=CAP_NET_BIND_SERVICE\n")
    steps: Dict[str, List[str]] = {}
    for ln in _must(["systemctl", "cat", UNIT]).splitlines():
        m = re.match(r"(Exec(?:Condition|StartPre|StartPost|Stop|StopPost))\s*=\s*(.*)", ln)
        if m:                               # an empty one clears those before it
            name, step = m.group(1), m.group(2).strip()
            steps[name] = steps.get(name, []) + [step] if step else []
    pre = steps.get("ExecStartPre", [])
    holds = [s for s in pre if "/wait_for_ntp_sync.sh" in s]
    root = [s for all_ in steps.values() for s in all_ if "+" in s.split("/", 1)[0]]
    unknown = [s for all_ in steps.values() for s in all_ if s not in holds and s not in root]
    if unknown:
        raise Refused("the service has steps that run as root now, and this does not know "
                      "whether they can without: " + "; ".join(unknown))
    if all(s in root for s in holds):
        return text
    return text + "ExecStartPre=\n" + "".join(
        f"ExecStartPre={'-+' + s[s.index('/'):] if s in holds else s}\n" for s in dict.fromkeys(pre))


def _no_links(path: Path) -> None:
    for p in (path, *path.parents):
        if p.is_symlink():
            raise Refused(f"{p} is a link")


def _unfinished() -> Optional[Path]:
    with contextlib.suppress(OSError):
        return Path((BACKUPS / OPEN).read_text().strip())
    return None


def plan() -> Plan:
    """Everything that can be known before touching anything."""
    if os.geteuid() != 0:
        raise Refused("this needs root (Admin mode)")
    cut_off = _unfinished()
    if cut_off:
        raise Refused(f"an earlier run was cut off. Put it back first: undo {cut_off}")
    try:
        account = pwd.getpwnam(USER)
    except KeyError:
        raise Refused(f"there is no '{USER}' user here; the Debian package makes it") from None
    radio = measure()
    if radio.user != "root":
        raise Refused(f"nothing to do: the radio already runs as {radio.user}")
    target = Path(account.pw_dir) / ".portduino" / "default"
    if radio.data not in (ROOT_DATA, target):
        raise Refused(f"its data is in {radio.data}, which this does not know how to move")
    if DROPIN.exists():
        raise Refused(f"{DROPIN} exists already, and the radio is still root")
    _no_links(target)
    _manifest(radio.data)
    settings = settings_of(radio.data)
    log = _this_start()
    if any("VFS root at" in ln for ln in log):      # else it has rolled over: not known
        gap = _unproven(log, radio.data, settings)
        if gap:
            raise Refused(f"already now, as root, {gap}: a working switch could not be proven")
    if not radio.ports or not radio.hardware:
        raise Refused("the radio has no port or no radio hardware open now, so a working "
                      "switch could not be told from a broken one")
    denied = [p for p, w in radio.needs
              if not p.startswith(f"{radio.data}/") and not _as_user(p, w)]
    if denied:
        raise Refused(f"user {USER} cannot open what the radio has open: " + ", ".join(denied))
    # read at start and closed again, so never among the open ones
    rc, out = _run(["runuser", "-u", USER, "--", "find", str(CONFIG), "!", "-readable", "-print"])
    if rc or out:
        raise Refused(f"user {USER} cannot read all of {CONFIG}: {out.splitlines()[0] if out else rc}")
    return Plan(radio, node_id(radio.data), target, _dropin_text())


def backups() -> List[Path]:
    """The folders `undo` takes, newest first. Refused = they cannot be read."""
    try:
        return sorted((p for p in BACKUPS.glob("meshtasticd-own-user-*")
                       if (p / "record.json").is_file()), key=lambda p: p.name, reverse=True)
    except OSError as e:
        raise Refused(f"{BACKUPS} could not be read ({type(e).__name__})") from e


def check() -> Plan:
    """plan(), but never beside a run that is working: its open backup would read
    as "cut off", and undoing that is the wrong thing to do."""
    if os.geteuid() != 0:
        raise Refused("this needs root (Admin mode)")
    with _alone():
        return plan()


# --- apply and undo ----------------------------------------------------------

@contextlib.contextmanager
def _alone() -> Iterator[None]:
    """One run at a time, and a signal becomes an exception we can put right."""
    def stop(signum: int, frame: Any) -> None:
        _deaf()                 # first: a session that ends sends TERM and HUP together
        raise _Stopped(signal.Signals(signum).name)
    with open(LOCK, "w", encoding="ascii") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("another run is working on this radio") from None
        old = {s: signal.signal(s, stop) for s in _SIGNALS}
        try:
            yield
        finally:
            for s, how in old.items():
                signal.signal(s, how)


def _deaf() -> None:
    """While the radio is being put back, nothing interrupts it."""
    for s in _SIGNALS:
        signal.signal(s, signal.SIG_IGN)


def _write(path: Path, text: str) -> None:
    """All of it or none of it, and on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.sync()
    os.replace(tmp, path)
    os.sync()


def _finished() -> None:
    (BACKUPS / OPEN).unlink(missing_ok=True)
    os.sync()


def _start() -> None:
    os.sync()
    _must(["systemctl", "daemon-reload"])
    _run(["systemctl", "reset-failed", UNIT])
    _must(["systemctl", "start", UNIT], START_WAIT_S + 60)


def _wait_up(user: str, want: Radio, data: Path,
             settings: Optional[Dict[str, str]] = None) -> Radio:
    """Up as ``user`` with the same hardware and ports open, and still so after
    SETTLE_S without a crash. With ``settings``: its own log must prove it."""
    end, since, crashes = time.monotonic() + START_WAIT_S, None, 0
    while True:
        now = None
        try:
            now = measure()
            gone = [f"port {p}" for p in want.ports if p not in now.ports]
            gone += sorted(want.hardware - now.hardware)
            why = f"not open: {', '.join(gone)}" if gone else ""
            if now.user != user:
                why = f"it runs as {now.user}, wanted {user}"
            if not why and settings is not None:
                why = _unproven(_this_start(), data, settings)
            crashes = int(_show("NRestarts") or 0)      # a timer's restart is not a crash
        except (Refused, OSError, StopIteration) as e:
            why = str(e) or type(e).__name__
        if not why and crashes:
            raise Failed("it crashed and was started again")
        if why:
            since = None
        elif since is None:
            since = time.monotonic()
        elif now is not None and time.monotonic() - since >= SETTLE_S:
            return now
        if since is None and time.monotonic() >= end:
            raise Failed(f"not proven after {START_WAIT_S} s: {why}")
        time.sleep(2)


def apply(say: Callable[[str], None] = _say) -> Path:
    if os.geteuid() != 0:
        raise Refused("this needs root (Admin mode)")
    with _alone():
        return _apply(plan(), say)


def _apply(p: Plan, say: Callable[[str], None]) -> Path:
    source, moving = p.radio.data, p.radio.data != p.target
    BACKUPS.mkdir(parents=True, exist_ok=True)
    keep = Path(tempfile.mkdtemp(prefix=time.strftime("meshtasticd-own-user-%Y%m%dT%H%M%S-"),
                                 dir=BACKUPS))      # mode 0700: it holds the node's keys
    say(f"node {p.node}: backing up to {keep}")
    _write(keep / "record.json", json.dumps(dict(
        source=str(source), target=str(p.target), node=p.node, ports=list(p.radio.ports),
        needs=[list(n) for n in p.radio.needs]), indent=1))
    try:
        _write(BACKUPS / OPEN, str(keep))
        _must(["systemctl", "stop", UNIT], 120)
        if node_id(source) != p.node:
            raise Failed("its data names another node than before it stopped")
        before = settings_of(source)            # after the stop: it may save on the way out
        _copy(source, keep / "data")
        if moving:
            if p.target.exists():               # left by an earlier start as this user
                _aside(p.target, keep, "older-target")
            _copy(source, p.target)
        _must(["chown", "-R", "--no-dereference", f"{USER}:{USER}", str(p.target.parent)])
        _write(DROPIN, p.dropin)                # THE switch
        _start()
        up = _wait_up(USER, p.radio, p.target, before)
        if node_id(p.target) != p.node:
            raise Failed(f"it came back as {node_id(p.target)}")
        lost = _changed(before, settings_of(p.target))
        if lost:
            raise Failed("its settings changed: " + ", ".join(lost))
        denied = _denials()
        if denied:
            raise Failed(f"its log has {denied} 'permission denied' line(s)")
        _deaf()                                 # proven: finish, whatever arrives
        if moving:                              # one identity on the box, not two
            _aside(source, keep, "old-root-data")
        _finished()
    except BaseException as e:
        _deaf()
        why = str(e) or type(e).__name__
        say(f"NOT switched: {why}. Putting it back")
        try:
            _put_back(keep, p.radio, source, p.target, p.node, moving)
        except BaseException as again:
            raise Failed(f"{why}. AND the way back failed: {str(again) or type(again).__name__}. "
                         f"The backup is {keep}. Look at: systemctl status {UNIT}") from again
        raise Failed(f"{why}. It runs as root again, the same node; the backup is {keep}") from e
    say(f"node {p.node} runs as {USER}: same settings, ports {list(up.ports)}")
    if p.radio.terminal and not up.terminal:
        say("NOTE: before, it also had a terminal open (a GPS?); not yet now")
    say(f"{keep} holds the node's keys: delete it when you no longer need the way back")
    return keep


def _put_back(keep: Path, want: Radio, source: Path, target: Path, node: str,
              moving: bool) -> None:
    """After a switch that failed: minutes old, so the backup is the truth."""
    _must(["systemctl", "stop", UNIT], 120)
    if moving:                              # its data was never touched: root first
        DROPIN.unlink(missing_ok=True)
        os.sync()
    if (keep / "data").is_dir():
        good = settings_of(keep / "data")
        try:
            same = node_id(source) == node and not _changed(good, settings_of(source))
        except Refused:
            same = False
        if not same:
            _replace(keep / "data", source, keep)
    DROPIN.unlink(missing_ok=True)
    os.sync()
    _start()
    _wait_up("root", want, source)
    if node_id(source) != node:
        raise Failed(f"it came back as {node_id(source)}")
    half = target.with_name(f".{target.name}.part")
    if half.exists():
        _aside(half, keep, "half-copy")
    if moving:
        older = list(keep.glob("older-target-*/*"))
        if target.exists() and (keep / "data").is_dir():
            _aside(target, keep, "tried")
        if older:
            shutil.move(str(older[0]), str(target))
    _finished()


def undo(keep: Path, say: Callable[[str], None] = _say) -> None:
    """Root again. The data as it is NOW goes along: settings changed since the
    switch and nodes heard since then are kept, never replaced by the backup."""
    if os.geteuid() != 0:
        raise Refused("this needs root (Admin mode)")
    try:
        facts = json.loads((keep / "record.json").read_text())
        source, target, node = Path(facts["source"]), Path(facts["target"]), facts["node"]
        want = Radio("root", source, tuple((p, w) for p, w in facts["needs"]),
                     tuple(facts["ports"]))
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Refused(f"{keep} is not a backup of this tool ({type(e).__name__})") from e
    keep = keep.resolve()
    with _alone():
        cut_off = _unfinished()
        if cut_off and cut_off.resolve() != keep:
            raise Refused(f"another run was cut off. Put that one back first: undo {cut_off}")
        switched = DROPIN.exists() and source != target
        # Cut off: the original is still there, and the copy was never proven.
        original = bool(switched and cut_off and source.exists())
        now = target if switched and not original else source
        if node_id(now) != node:
            raise Refused(f"{now} is node {node_id(now)}, but this backup is of {node}; its "
                          f"data is in {keep}/data")
        _deaf()
        try:
            _must(["systemctl", "stop", UNIT], 120)
            if now != source:
                if source.exists():
                    _aside(source, keep, "old-root-data")
                _copy(now, source)
                _must(["chown", "-R", "--no-dereference", "root:root", str(source)])
            DROPIN.unlink(missing_ok=True)
            os.sync()
            _start()
            _wait_up("root", want, source)
        except (Refused, Failed, OSError) as e:
            how = "it is still switched and running" if _as_it_was(want, target) else (
                f"the radio is NOT proven to run: systemctl status {UNIT}")
            raise Failed(f"{e}. After that {how}. The backup is {keep}") from e
        differs = []
        if source != target and target.exists():
            with contextlib.suppress(Refused):
                differs = _changed(settings_of(target), settings_of(source))
            _aside(target, keep, "was-own-user")
        _finished()
    if original and differs:
        say(f"node {node} runs as root again with its ORIGINAL settings: that run was cut off. "
            f"The other copy differs in {', '.join(differs)}; it is in {keep}/was-own-user-*")
    else:
        say(f"node {node} runs as root again, with its settings as they are now")


def _as_it_was(want: Radio, target: Path) -> bool:
    """An undo that failed with the switch still in place: start it again."""
    if not DROPIN.exists():
        return False
    try:
        _start()
        _wait_up(USER, want, target)
    except (Refused, Failed, OSError):
        return False
    return True


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("do", choices=("check", "apply", "undo"))
    ap.add_argument("backup", nargs="?", type=Path)
    a = ap.parse_args(argv)
    try:
        if a.do == "check":
            p = check()
            move = "" if p.radio.data == p.target else f" -> {p.target}"
            _say(f"node {p.node}: can run as {USER}\n  data: {p.radio.data}{move}\n"
                 f"  ports: {list(p.radio.ports)}\n"
                 f"  opens: {', '.join(x for x, _ in p.radio.needs)}\n  {DROPIN}:\n"
                 + "".join(f"    {ln}\n" for ln in p.dropin.splitlines()))
        elif a.do == "apply":
            _say(f"the way back: {sys.argv[0]} undo {apply()}")
        elif a.backup is None:
            raise Refused("undo needs the backup folder")
        else:
            undo(a.backup)
    except (Refused, _Stopped) as e:        # _Stopped gets here only before the first stop
        print(f"Nothing changed: {e}", file=sys.stderr)
        return 2
    except Failed as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
