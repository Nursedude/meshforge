"""utils.service_exposure + utils.listen_sockets, and the Security screen.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import os
import pwd
import socket
import subprocess
import sys
from unittest.mock import patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..", "src", "launcher_tui"), os.path.join(_HERE, "..", "src")):
    sys.path.insert(0, _p)              # so this file also runs alone
from utils import listen_sockets as ls  # noqa: E402
from utils import service_exposure as se  # noqa: E402

ME = pwd.getpwuid(os.getuid()).pw_name
WATCHED = ("mesh*", "rnsd*", "lxmd*", "nomadnet*", "mosquitto*", "nats-server*")


# --- the kernel's table ------------------------------------------------------

def _hexed(ip):
    raw = socket.inet_pton(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip)
    return "".join(f"{int.from_bytes(raw[i:i + 4], sys.byteorder):08X}"
                   for i in range(0, len(raw), 4))


def test_the_kernel_table_is_read_as_written(tmp_path):
    head = "  sl  local_address rem_address   st\n"
    row = "   0: {}:C738 00000000:0000 {} 0:0 0:0 0 1000 0 {} 1\n"      # 0xC738 = 51000
    v4, v6 = tmp_path / "tcp", tmp_path / "tcp6"
    paths = (str(v4), str(v6))
    v4.write_text(head + row.format(_hexed("127.0.0.1"), "0A", 11)
                  + row.format(_hexed("198.51.100.7"), "01", 12))       # not LISTEN
    v6.write_text(head + row.format(_hexed("::1"), "0A", 13) + row.format(_hexed("::"), "0A", 15)
                  + row.format(_hexed("::ffff:198.51.100.9"), "0A", 14))
    got = ls.listeners(paths)
    assert [(x.addr, x.port, x.inode, x.lan) for x in got] == [
        ("127.0.0.1", 51000, "11", False), ("::1", 51000, "13", False),
        ("::", 51000, "15", True), ("198.51.100.9", 51000, "14", True)]
    v6.unlink()
    v6.mkdir()                                  # there, and not readable
    assert ls.listeners(paths) is None
    v6.rmdir()                                  # a kernel without IPv6
    assert len(ls.listeners(paths)) == 1
    v4.write_text(head + "garbage\n")
    assert ls.listeners(paths) is None
    v4.unlink()
    assert ls.listeners(paths) is None


def test_udp_counts_only_sockets_open_to_anybody(tmp_path):
    """Fable r1 I-1: Reticulum is UDP; a root rnsd read "not open"."""
    head = "  sl  local_address rem_address   st\n"
    row = "   0: {}:C738 00000000:0000 {} 0:0 0:0 0 1000 0 {} 1\n"
    udp = tmp_path / "udp"
    udp.write_text(head + row.format(_hexed("0.0.0.0"), "07", 21)
                   + row.format(_hexed("0.0.0.0"), "01", 22))         # connected to one peer
    assert ls.udp_receivers((str(udp),)) == [ls.Listener("0.0.0.0", 51000, "21", "UDP")]
    assert ls.listeners((str(udp),)) == []
    assert ls.udp_receivers((str(tmp_path / "none"),)) is None


def test_a_real_udp_socket_is_found():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        u.bind(("127.0.0.1", 0))
        with _systemd({"meshx.service": (os.getpid(), "")}):
            s, = se.services()
        assert ("UDP", u.getsockname()[1]) in {(p.proto, p.port) for p in s.ports}
        assert ("UDP", u.getsockname()[1]) not in s.lan_ports       # loopback only


# --- the services ------------------------------------------------------------

def _systemd(units, state="running"):
    """systemctl for {unit: (pid, cgroup)}; None = it fails."""
    def fake(*args):
        if units is None:
            return None
        if args[0] == "list-units":
            assert f"--state={state}" in args and "--type=service" in args
            assert set(WATCHED) <= set(args)        # left out = never shown, silently
            return "".join(f"{u} loaded active running x\n" for u in units)
        return "\n\n".join(f"MainPID={p}\nControlGroup={c}\nId={u}"
                           for u, (p, c) in units.items()) + "\n"
    return patch.object(se, "_systemctl", fake)


def test_a_real_process_and_its_real_sockets():
    lan, box = socket.socket(), socket.socket()
    try:
        box.bind(("127.0.0.1", 0))
        box.listen(1)
        lan.bind(("127.0.0.1", 0))          # bound, NOT listening: never counted
        with _systemd({"meshx.service": (os.getpid(), "")}):
            s, = se.services()
        assert s.users == (ME,) and s.root == (ME == "root")
        assert box.getsockname()[1] in {p.port for p in s.ports}
        assert lan.getsockname()[1] not in {p.port for p in s.ports}
        assert box.getsockname()[1] not in s.lan_ports
    finally:
        lan.close()
        box.close()


@pytest.mark.parametrize("below", ["", "payload"])
def test_a_child_of_the_main_process_counts(tmp_path, below):
    """moc2: the main process is a shell, its child holds the ports. ``below``:
    a cgroup under the unit's (Delegate=yes, a container)."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import socket,sys; s=socket.socket(); s.bind(('127.0.0.1',0)); "
         "s.listen(1); print(s.getsockname()[1], flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        port = int(child.stdout.readline())
        (tmp_path / "x" / below).mkdir(parents=True)
        (tmp_path / "x" / "cgroup.procs").write_text(f"{os.getpid()}\n")
        (tmp_path / "x" / below / "cgroup.procs").write_text(f"{os.getpid()}\n{child.pid}\n")
        with patch.object(se, "_CGROUP", str(tmp_path)), \
                _systemd({"meshx.service": (os.getpid(), "/x")}):
            s, = se.services()
        assert port in {p.port for p in s.ports}
    finally:
        child.stdin.close()
        child.wait(timeout=10)
        child.stdout.close()


@pytest.mark.parametrize("ids,uid", [
    ("65534\t65534\t65534", 65534), ("1\t65534\t1", 65534),
    ("0\t65534\t65534", 0), ("65534\t65534\t0", 0), ("65534\t0\t65534", 0)])
def test_root_when_it_can_become_root(ids, uid):
    text = f"Name:\tx\nUid:\t{ids}\t7\nGid:\t0\t0\t0\t0\n"
    with patch("builtins.open", lambda *a, **k: __import__("io").StringIO(text)):
        assert se._user(1) == pwd.getpwuid(uid).pw_name


def test_a_unit_systemd_lists_but_does_not_describe_is_shown():
    def fake(*args):
        return "meshx.service loaded\nmeshy.service loaded\n" if args[0] == "list-units" \
            else f"MainPID={os.getpid()}\nControlGroup=\nId=meshx.service\n"
    with patch.object(se, "_systemctl", fake):
        got = {s.unit: s for s in se.services()}
    assert got["meshy.service"].users == () and got["meshy.service"].mark == "!!"


def test_sockets_we_may_not_read_are_unknown_never_none():
    with patch.object(se.os, "listdir", side_effect=PermissionError):
        assert se._inodes(1) is None
    with patch.object(se, "_inodes", lambda pid: None), \
            _systemd({"meshx.service": (os.getpid(), "")}):
        assert se.services()[0].ports is None


@pytest.mark.parametrize("table", ["listeners", "udp_receivers"])
def test_an_unread_table_is_unknown(table):
    with patch.object(se, table, lambda: None), \
            _systemd({"meshx.service": (os.getpid(), "")}):
        assert se.services()[0].ports is None


def test_a_process_that_ended_is_not_a_failure():
    gone = subprocess.Popen(["true"])
    gone.wait(timeout=10)
    with _systemd({"meshx.service": (gone.pid, "")}):
        s, = se.services()
    assert s.users == () and s.ports == ()
    assert _said(se.service_lines([s])).startswith("Note: meshx runs as a user that is UNKNOWN")


def test_systemd_unasked_is_unknown_and_nothing_running_is_said():
    with _systemd(None):
        assert se.services() is None
    with _systemd({}):
        assert se.services() == []
    assert "UNKNOWN" in se.service_lines(None)[0] and se.service_lines(None)[0].startswith("!!")
    assert se.service_lines([])[0].startswith("Note:")


def test_systemctl_failure_shapes():
    for bad in (FileNotFoundError(), subprocess.TimeoutExpired("x", 1)):
        with patch.object(se.subprocess, "run", side_effect=bad):
            assert se.services() is None
    with patch.object(se.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")):
        assert se.services() is None


# --- the words ---------------------------------------------------------------

def _said(lines):
    return " ".join(" ".join(lines).split())


def _svc(unit, user, *ports, unread=False):
    return se.Service(unit + ".service", (user,) if user else (),
                      None if unread else tuple(ls.Listener(a, p, "1", *t) for a, p, *t in ports))


@pytest.mark.parametrize("svc,want", [
    (_svc("meshx", "root", ("0.0.0.0", 4403)), "!! meshx runs as root, open to the network on TCP 4403. Keep its ports on a network you trust."),
    (_svc("meshx", "root", ("127.0.0.1", 4403)), "Note: meshx runs as root, not open to the network."),
    (_svc("meshx", "root", unread=True), "!! meshx runs as root, its open ports are UNKNOWN."),
    (_svc("meshx", "bob", ("::", 5000), ("0.0.0.0", 5001)), "OK: meshx runs as bob, open to the network on TCP 5000, TCP 5001."),
    (_svc("meshx", "bob", unread=True), "OK: meshx runs as bob, its open ports are UNKNOWN."),
    (_svc("meshx", None, ("0.0.0.0", 1)), "!! meshx runs as a user that is UNKNOWN, open to the network on TCP 1."),
    (_svc("meshx", "bob", ("ff12::1", 29716, "UDP"), ("0.0.0.0", 1)), "OK: meshx runs as bob, open to the network on TCP 1, UDP 29716."),
    (_svc("meshx", "bob", *[("0.0.0.0", n) for n in range(1, 10)]), "OK: meshx runs as bob, open to the network on TCP 1, TCP 2, TCP 3, TCP 4, TCP 5, TCP 6 and 3 more."),
    (se.Service("meshx.service", ("bob", "root"), ()), "Note: meshx runs as bob and root, not open to the network."),
])
def test_one_service_line(svc, want):
    with patch.object(se.os, "geteuid", lambda: 0):
        assert _said(se.service_lines([svc])) == want


@pytest.mark.parametrize("euid,unread,said", [(1000, True, True), (0, True, False), (1000, False, False)])
def test_admin_mode_is_named_only_when_it_would_help(euid, unread, said):
    with patch.object(se.os, "geteuid", lambda: euid):
        text = _said(se.service_lines([_svc("meshx", "bob", unread=unread)]))
    assert text.startswith("Not in Admin mode") is said


def test_a_very_long_unit_name_is_cut():
    assert max(map(len, se.service_lines([_svc("mesh" + "x" * 200, "bob")]))) <= 72


@pytest.mark.parametrize("unit,words", [
    ("meshtasticd", "System > Radio Off Root"), ("meshtasticd-alt", "no fix in the app yet"),
    ("rnsd", "only when an RNS tool cannot connect"), ("meshforge-watchdog", "By design"),
    ("meshanchor", "starts and stops rnsd"), ("meshanchor-map", "scripts/update.sh"),
])
def test_advice_only_for_root(unit, words):
    assert words in _said(se.service_lines([_svc(unit, "root", ("0.0.0.0", 1))]))
    assert words not in _said(se.service_lines([_svc(unit, "bob", ("0.0.0.0", 1))]))


def test_the_worst_comes_first():
    me = os.getpid()
    units = {f"mesh{c}.service": (me, "") for c in "abcde"}
    shape = {"mesha.service": ("bob", True), "meshb.service": ("root", False),
             "meshc.service": ("bob", False), "meshd.service": ("root", True),
             "meshe.service": (None, True)}              # user unknown: with the "!!"
    order = iter(units)
    cur = {}

    def pids(main, cgroup):
        cur["u"] = next(order)
        return [me]
    row = ls.Listener("0.0.0.0", 1, "7")
    with _systemd(units), patch.object(se, "_pids", pids), \
            patch.object(se, "_user", lambda pid: shape[cur["u"]][0]), \
            patch.object(se, "_inodes", lambda pid: {"7"} if shape[cur["u"]][1] else set()), \
            patch.object(se, "listeners", lambda: [row]):
        assert [s.unit[4] for s in se.services()] == ["d", "e", "b", "a", "c"]


# --- the screen --------------------------------------------------------------

@pytest.mark.parametrize("active,asked", [("none", 1883), ("private", 1899), ("remote", 1883)])
def test_the_screen_shows_services_and_the_broker(active, asked):
    from handler_test_utils import make_handler_context
    from handlers.security_check import SecurityCheckHandler
    from utils.broker_profiles import create_private_profile
    ctx = make_handler_context()
    h = SecurityCheckHandler()
    h.set_context(ctx)
    p = create_private_profile(password="pw")
    p.port = 1899
    if active == "remote":
        p.broker_type = "public"
    ports = []
    with patch.object(se, "services", lambda: [_svc("meshtasticd", "root", ("0.0.0.0", 4403))]), \
            patch("utils.broker_profiles.get_active_profile", return_value=None if active == "none" else p), \
            patch("utils.broker_exposure.exposure_lines",
                  lambda n, claim_shown: ports.append((n, claim_shown)) or ["BROKER SAYS"]):
        h.execute("security_check")
    (kind, (title, text), _), = ctx.dialog.calls
    assert kind == "textbox" and title == "Security Check"      # a msgbox cuts long text off
    assert ports == [(asked, False)]
    assert text.index("!! meshtasticd runs as root") < text.index("BROKER SAYS") \
        < text.index("DOES NOT CHECK")
    tail = " ".join(text[text.index("DOES NOT CHECK"):].split())
    for gap in ("firewall", "user session", "not started by systemd", "still starting"):
        assert gap in tail


def test_the_screen_is_in_the_system_menu():
    from handlers import get_all_handlers
    h, = [c for c in get_all_handlers() if c.__name__ == "SecurityCheckHandler"]
    assert h.menu_section == "system" and h().menu_items()[0][0] == "security_check"
