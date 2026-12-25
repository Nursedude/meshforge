"""Which of this box's mesh services run as root, and which the network reaches.

Measured, never read from a unit file: the user is the owner of the running
process, the ports are the sockets its processes hold (utils.listen_sockets). A
drop-in, a hand edit or a service not restarted since cannot make it wrong.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import os
import pwd
import re
import subprocess
import textwrap
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from utils.listen_sockets import Listener, listeners, udp_receivers

#: the services this project installs, manages or depends on (system scope)
UNIT_PATTERNS = ("mesh*", "rnsd*", "lxmd*", "nomadnet*", "mosquitto*", "nats-server*")
_TIMEOUT_S = 10
_UNIT = re.compile(r"^[A-Za-z0-9:_.@\\-]+\.service$")
_CGROUP = "/sys/fs/cgroup"
_ORDER = ("!!", "Note:", "OK:")
_SOCKET = re.compile(r"^socket:\[(\d+)\]$")


class Service(NamedTuple):
    unit: str
    users: Tuple[str, ...]              # who its processes run as, main one first
    ports: Optional[Tuple[Listener, ...]]   # None = its sockets could not be read

    @property
    def root(self) -> bool:
        return "root" in self.users

    @property
    def lan_ports(self) -> Tuple[Tuple[str, int], ...]:
        """("TCP", 4403) …: what the network can reach."""
        return tuple(sorted({(p.proto, p.port) for p in self.ports or () if p.lan}))

    @property
    def mark(self) -> str:
        """"!!" = root (or a user we do not know) AND reachable from the
        network, or that cannot be ruled out. One rule for the words and the
        order (Fable r1 N-7)."""
        if self.users and not self.root:
            return "OK:"
        return "!!" if self.ports is None or self.lan_ports else "Note:"


def _systemctl(*args: str) -> Optional[str]:
    try:
        r = subprocess.run(["systemctl", *args], capture_output=True, text=True,
                           timeout=_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _running() -> Optional[Dict[str, Tuple[int, str]]]:
    """{unit: (main pid, cgroup path)} of the running ones; None = not read."""
    listed = _systemctl("list-units", "--type=service", "--state=running", "--plain",
                        "--no-legend", "--no-pager", *UNIT_PATTERNS)
    if listed is None:
        return None
    units = [ln.split()[0] for ln in listed.splitlines() if ln.split()]
    units = [u for u in units if _UNIT.match(u)]
    if not units:
        return {}
    shown = _systemctl("show", "-p", "Id", "-p", "MainPID", "-p", "ControlGroup", *units)
    if shown is None:
        return None
    out = {}
    for block in shown.split("\n\n"):
        kv = dict(ln.split("=", 1) for ln in block.splitlines() if "=" in ln)
        if kv.get("Id") and kv.get("MainPID", "").isdigit():
            out[kv["Id"]] = (int(kv["MainPID"]), kv.get("ControlGroup", ""))
    for u in units:
        out.setdefault(u, (0, ""))      # listed, not described: UNKNOWN, never dropped
    return out


def _pids(main: int, cgroup: str) -> List[int]:
    """The unit's processes, main first: a shell wrapper's child holds the
    sockets (meshtasticd-start.sh), or one in a cgroup below (a container)."""
    pids = [main] if main else []
    if cgroup.startswith("/") and ".." not in cgroup:
        for folder, _, _ in os.walk(_CGROUP + cgroup):
            try:
                with open(f"{folder}/cgroup.procs", encoding="ascii") as f:
                    pids += [int(x) for x in f.read().split()]
            except (OSError, ValueError):
                pass                    # cgroup v1 or a race: the main process stays
    return list(dict.fromkeys(pids))


def _user(pid: int) -> Optional[str]:
    # Its effective uid, but root when the real or saved one is: such a process
    # can take root back. Not the owner of /proc/<pid>: the kernel shows that as
    # root for any process that is not dumpable.
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as f:
            ids = next([int(x) for x in ln.split()[1:4]] for ln in f if ln.startswith("Uid:"))
        uid = 0 if 0 in ids else ids[1]
    except (OSError, StopIteration, IndexError, ValueError):
        return None                     # it ended
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _inodes(pid: int) -> Optional[Set[str]]:
    """Sockets a process holds; None = not ours to look at (needs Admin)."""
    found = set()
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                m = _SOCKET.match(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except FileNotFoundError:
                continue                # closed while we looked
            if m:
                found.add(m.group(1))
    except FileNotFoundError:
        return set()                    # it ended
    except OSError:
        return None
    return found


def services() -> Optional[List[Service]]:
    """Every running mesh service, the exposed ones first; None = systemd
    could not be asked."""
    running = _running()
    if running is None:
        return None
    tcp, udp = listeners(), udp_receivers()
    table = None if tcp is None or udp is None else tcp + udp
    out = []
    for unit, (main, cgroup) in running.items():
        pids = _pids(main, cgroup)
        users = tuple(dict.fromkeys(u for u in map(_user, pids) if u))
        held = [_inodes(p) for p in pids]
        ports = None
        if table is not None and pids and None not in held:
            mine = set().union(*held)
            ports = tuple(x for x in table if x.inode in mine)
        out.append(Service(unit, users, ports))
    return sorted(out, key=lambda s: (_ORDER.index(s.mark), not s.lan_ports, s.unit))


_WIDTH = 64
_MAX_PORTS = 6
#: unit prefix -> what an operator can do about "runs as root". Only what is true
#: today; a service not named here gets no advice.
_ABOUT_ROOT = (
    ("meshtasticd-alt", "There is no fix in the app yet."),
    ("meshtasticd", "System > Radio Off Root moves it to its own user."),
    ("rnsd", "The app offers to change it only when an RNS tool cannot connect."),
    ("meshforge-watchdog", "By design: it watches and repairs system services."),
    ("meshanchor.service", "By design for now: it starts and stops rnsd and "
                           "meshtasticd."),
    ("meshanchor-", "MeshAnchor's scripts/update.sh changes it to your user."),
)


def _wrap(mark: str, text: str, indent: str = "   ") -> List[str]:
    return textwrap.wrap(f"{mark} {text}".strip(), _WIDTH, subsequent_indent=indent,
                         break_on_hyphens=False, break_long_words=False)


def service_lines(found: Optional[List[Service]]) -> List[str]:
    """One entry per service. "!!" = root AND reachable from the network, or
    that cannot be ruled out; "Note:" = root, this box only; "OK:" = not root."""
    if found is None:
        return _wrap("!!", "UNKNOWN: systemd could not be asked which services run.")
    if not found:
        return _wrap("Note:", "none of this project's system services is running.")
    out: List[str] = []
    if os.geteuid() != 0 and any(s.ports is None for s in found):
        out += _wrap("", "Not in Admin mode: the ports of other users' services "
                     "cannot be read.", "")
    for s in found:
        name = s.unit[:-len(".service")]
        name = name if len(name) <= 50 else name[:47] + "..."
        who = " and ".join(s.users) if s.users else "a user that is UNKNOWN"
        if s.ports is None:
            where = "its open ports are UNKNOWN"
        elif s.lan_ports:
            shown = [f"{proto} {n}" for proto, n in s.lan_ports[:_MAX_PORTS]]
            more = len(s.lan_ports) - len(shown)
            where = ("open to the network on " + ", ".join(shown)
                     + (f" and {more} more" if more else ""))
        else:
            where = "not open to the network"
        out += _wrap(s.mark, f"{name} runs as {who}, {where}.")
        advice = next((t for p, t in _ABOUT_ROOT if s.unit.startswith(p)), "") if s.root else ""
        if s.root and s.lan_ports:
            advice = (advice + " Keep its ports on a network you trust.").strip()
        if advice:
            out += textwrap.wrap(advice, _WIDTH, initial_indent="   ", subsequent_indent="   ")
    return out


def screen_lines(broker_lines: List[str]) -> List[str]:
    """The Security screen. ``broker_lines`` = broker_exposure.exposure_lines()."""
    body = service_lines(services())
    return (["WHO RUNS AS ROOT, AND WHAT THE NETWORK CAN REACH"] + body
            + ["", "THE MQTT BROKER"] + broker_lines
            + ["", "WHAT THIS DOES NOT CHECK"]
            + _wrap("", "A firewall. Services in your own user session. Programs not "
                    "started by systemd, and services still starting. Services this "
                    "project does not use. Nothing here changes anything.", ""))
