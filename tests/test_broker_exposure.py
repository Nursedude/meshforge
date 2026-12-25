"""utils.broker_exposure + mosquitto_conf_scan.broker_openings: who can get in.

Measured 2026-12-25: a later conf.d file with ``allow_anonymous true`` opened a
broker whose own file required a password, and no screen said so.
BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..", "src", "launcher_tui"), os.path.join(_HERE, "..", "src")):
    sys.path.insert(0, _p)              # so this file also runs alone
from utils import broker_exposure as ex  # noqa: E402
from utils import mosquitto_conf_scan as sc  # noqa: E402

OURS = (getattr(sc, "MESHFORGE_CONF_PATH", None) or sc.MESHANCHOR_CONF_PATH).name


@pytest.fixture
def confd(tmp_path):
    d = tmp_path / "etc-mosquitto" / "conf.d"
    d.mkdir(parents=True)
    with patch.object(sc, "_default_conf_dir", lambda: d):
        yield d


def _broker(answers):
    """The running broker: {port: (login answer, listens beyond this box)}."""
    return patch.multiple(
        ex, listening_on=lambda n: [("127.0.0.1", answers[n][1])] if n in answers else [],
        anonymous_login=lambda host, n: (answers[n][0], "why"))


def _lines(answers, port=1883, **kw):
    with _broker(answers):
        return ex.exposure_lines(port, **kw)


def _said(lines):
    return " ".join(" ".join(lines).split())


# --- the probe ---------------------------------------------------------------

_open = []      # (listening socket, stop event, thread) of this test's fake brokers


@pytest.fixture(autouse=True)
def _close_fake_brokers():
    """A fake broker never outlives its test: one closing later moved the fd
    count another file's test compares (1 failure in 6 runs, 2026-12-25)."""
    yield
    while _open:
        srv, stop, thread = _open.pop()
        stop.set()
        try:
            srv.shutdown(socket.SHUT_RDWR)      # wakes a blocked accept()
        except OSError:
            pass                                # it already closed itself
        thread.join(5)
        assert not thread.is_alive()


def _serve(reply, seen=None, second=None):
    """A fake broker for two logins; returns its port. ``second`` = the answer
    to the second one (default: the same)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    stop = threading.Event()

    def one(reply):
        c, _ = srv.accept()
        with c:
            data = c.recv(200)
            if seen is not None:
                seen.append(data)
            if reply is None:
                stop.wait(5)
                return
            for b in reply:                     # one byte at a time: a short read
                c.sendall(bytes([b]))           # is not the whole answer
                time.sleep(0.005)
            c.settimeout(2)
            try:
                c.recv(10)
            except OSError:
                pass

    def run():
        with srv:
            srv.settimeout(5)
            try:
                one(reply)
                one(reply if second is None else second)
            except OSError:
                pass
    port = srv.getsockname()[1]
    thread = threading.Thread(target=run, daemon=True)
    _open.append((srv, stop, thread))
    thread.start()
    return port


@pytest.mark.parametrize("reply,want", [
    (b"\x20\x02\x00\x00", "accepted"),
    (b"\x20\x02\x00\x05", "refused"),
    (b"\x20\x02\x00\x04", "refused"),
    (b"\x20\x02\x00\x02", "unknown"),           # client id refused: not a login verdict
    (b"\x15\x03\x01\x00\x02\x02\x46", "unknown"),   # a TLS alert
    (b"\x20\x02", "unknown"),
    (b"\x20\x03\x00\x00", "unknown"),           # not a CONNACK of length 2
    (b"", "unknown"),
])
def test_probe_answers(reply, want):
    assert ex.anonymous_login("127.0.0.1", _serve(reply))[0] == want


def test_probe_sends_no_username_and_no_password():
    seen = []
    ex.anonymous_login("127.0.0.1", _serve(b"\x20\x02\x00\x00", seen))
    assert seen[0][0] == 0x10 and seen[0][2:9] == b"\x00\x04MQTT\x04"
    assert seen[0][9] == 0x02                   # clean session only
    assert seen[0][1] == len(seen[0]) - 2


def test_probe_silent_server_is_unknown_and_bounded():
    t = time.monotonic()
    assert ex.anonymous_login("127.0.0.1", _serve(None), timeout=0.3)[0] == "unknown"
    assert time.monotonic() - t < 0.9


def test_probe_second_login_has_a_user_name_and_still_no_password():
    """r1 I-2: use_username_as_clientid refuses the login without a name."""
    seen = []
    port = _serve(b"\x20\x02\x00\x05", seen, second=b"\x20\x02\x00\x00")
    assert ex.anonymous_login("127.0.0.1", port)[0] == "accepted"
    assert seen[1][9] == 0x82 and seen[1].endswith(b"\x00\x0aopen-check")


def test_probe_nothing_there_is_unknown_never_refused():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert ex.anonymous_login("127.0.0.1", port)[0] == "unknown"


def test_the_suite_never_asks_the_live_broker():
    """tests/conftest.py: no socket and no connection below port 10000."""
    with pytest.raises(ConnectionRefusedError):
        ex._connect("127.0.0.1", 1883, 1)
    assert ex._sockets(22) == [] and ex._sockets(1883) == []


# --- the sockets -------------------------------------------------------------

def test_listening_on_a_real_socket():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    assert ex.listening_on(port) == []          # bound, not listening
    s.listen(1)
    assert ex.listening_on(port) == [("127.0.0.1", False)]
    s.close()


@pytest.mark.parametrize("socks,want", [
    (["127.0.0.1", "::1"], [("127.0.0.1", False)]),
    (["0.0.0.0", "::"], [("127.0.0.1", True)]),
    (["::"], [("::1", True)]),
    (["::1"], [("::1", False)]),
    (["198.51.100.7"], [("198.51.100.7", True)]),
    (["127.0.0.1", "198.51.100.7"], [("127.0.0.1", False), ("198.51.100.7", True)]),
    ([], []),
    (None, [("127.0.0.1", None)]),
])
def test_who_to_ask(socks, want):
    with patch.object(ex, "_sockets", lambda n: socks):
        assert ex.listening_on(1883) == want


def _hexed(ip):
    raw = socket.inet_pton(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip)
    return "".join(f"{int.from_bytes(raw[i:i + 4], sys.byteorder):08X}"
                   for i in range(0, len(raw), 4))


def test_the_kernel_table_is_read_as_written(tmp_path):
    head = "  sl  local_address rem_address   st\n"
    row = "   0: {}:C738 00000000:0000 {} 00000000:00000000\n"      # 0xC738 = 51000
    v4, v6 = tmp_path / "tcp", tmp_path / "tcp6"
    v4.write_text(head + row.format(_hexed("127.0.0.1"), "0A")
                  + row.format(_hexed("198.51.100.7"), "01"))       # not LISTEN
    v6.write_text(head + row.format(_hexed("::1"), "0A")
                  + row.format(_hexed("::ffff:198.51.100.9"), "0A"))
    with patch.object(ex, "_PROC_TCP", (str(v4), str(v6))):
        assert ex._sockets(51000) == ["127.0.0.1", "::1", "198.51.100.9"]
        assert ex._sockets(51001) == []
        v6.unlink()
        v6.mkdir()                              # there, and not readable
        assert ex._sockets(51000) is None
        v6.rmdir()                              # a kernel without IPv6
        assert ex._sockets(51000) == ["127.0.0.1"]
        v4.write_text(head + "garbage\n")
        assert ex._sockets(51000) is None
        v4.unlink()
        assert ex._sockets(51000) is None


# --- the files ---------------------------------------------------------------

def test_openings_lists_other_ports_and_anonymous_lines(confd):
    (confd.parent / "mosquitto.conf").write_text(f"listener 1885 0.0.0.0\ninclude_dir {confd}\n")
    (confd / OURS).write_text("listener 1883 localhost\nallow_anonymous false\n")
    (confd / "zz.conf").write_text("listener 1884 127.0.0.1\nallow_anonymous true\n"
                                   "listener 0 /run/m.sock\n")
    got = sc.broker_openings()
    assert got.unknown is None and got.more == 0
    assert [(Path(r.path).name, r.port, r.lan, r.ours) for r in got.rows] == [
        ("zz.conf", None, True, False),
        ("mosquitto.conf", 1885, True, False),
        ("zz.conf", 1884, False, False),
        (OURS, 1883, False, True)]


@pytest.mark.parametrize("text", ["allow_anonymous false\n", "# allow_anonymous true\n",
                                  "allow_anonymous 0\n"])
def test_openings_ignores_what_opens_nothing(confd, text):
    (confd / "zz.conf").write_text(text)
    assert sc.broker_openings() == sc.Openings((), 0, None)


@pytest.mark.parametrize("text,lan", [
    ("bind_address 0.0.0.0\n", True), ("port 1884\n", True),
    ("port 1884\nbind_address 127.0.0.1\n", False)])
def test_openings_sees_the_default_listener(confd, text, lan):
    (confd / "zz.conf").write_text(text)
    row, = sc.broker_openings().rows
    assert row.lan is lan and row.port == (1884 if "1884" in text else 1883)


@pytest.mark.parametrize("per,want", [("true", False), ("false", True)])
def test_an_anonymous_line_is_judged_by_the_listener_it_covers(confd, per, want):
    """r1 N-1: a per-listener loopback line alarmed forever."""
    (confd / OURS).write_text(f"per_listener_settings {per}\nlistener 1883\n"
                              "allow_anonymous false\n")
    (confd / "local.conf").write_text("listener 1884 127.0.0.1\nallow_anonymous 1\n")
    row, = [r for r in sc.broker_openings().rows if r.port is None]
    assert row.lan is want and row.line == "allow_anonymous 1"


@pytest.mark.parametrize("first,second,where", [
    ("true", "false", "main"), ("false", "true", "main"), ("true", "0", "sibling")])
def test_mixed_per_listener_settings_never_quiet_an_anonymous_line(confd, first, second, where):
    """r3 I-1, measured on 2.0.21: true then false is GLOBAL, and our LAN
    listener was open with no "!!" while the broker was stopped. Which value is
    parsed last is not modelled: mixed = the line may cover every listener."""
    main = f"per_listener_settings {first}\n"
    zz = "listener 1884 127.0.0.1\nallow_anonymous true\n"
    if where == "main":
        main += f"per_listener_settings {second}\n"
    else:
        zz = f"per_listener_settings {second}\n" + zz
    (confd.parent / "mosquitto.conf").write_text(main + f"include_dir {confd}\n")
    (confd / OURS).write_text("listener 1883\n")
    (confd / "zz.conf").write_text(zz)
    assert [l for l in _lines({}, claim_shown=False) if l.startswith("!!")]


def test_an_anonymous_line_beside_an_unread_file_may_reach_the_lan(confd):
    (confd / "a.conf").write_text("listener 1883 127.0.0.1\nallow_anonymous true\n")
    (confd / "gone.conf").symlink_to(confd / "nowhere")
    row, = [r for r in sc.broker_openings().rows if r.port is None]
    assert row.lan is True


def test_a_per_listener_line_above_any_listener_covers_the_default_one(confd):
    (confd / "a.conf").write_text("per_listener_settings true\nallow_anonymous true\n"
                                  "bind_address 0.0.0.0\nlistener 1884 127.0.0.1\n")
    row, = [r for r in sc.broker_openings().rows if r.port is None]
    assert row.lan is True


def test_openings_unreadable_or_torn_is_unknown_never_short_and_quiet(confd):
    (confd / "gone.conf").symlink_to(confd / "nowhere")
    assert "gone.conf" in sc.broker_openings().unknown
    (confd / "gone.conf").unlink()
    (confd / "bad.conf").write_text("listener 99999999\n")
    assert "bad.conf" in sc.broker_openings().unknown
    for torn in ("listener 1884\t127.0.0.1\n", "max_qos\t1\n"):
        (confd / "bad.conf").write_text(torn)
        assert "bad.conf" in (sc.broker_openings().unknown or ""), torn
    (confd / "bad.conf").unlink()
    (confd / OURS).symlink_to(confd / "nowhere")
    assert OURS in sc.broker_openings().unknown
    (confd / OURS).unlink()
    (confd / OURS).write_text("listener 1883 127.0.0.1\n" * 9)
    with patch.object(sc, "_MAX_CONF_BYTES", 100):      # a regular file, not readable
        assert OURS in sc.broker_openings().unknown


def test_openings_are_capped_and_counted_lan_first(confd):
    (confd / "a.conf").write_text("".join(f"listener {n} 127.0.0.1\n" for n in range(2000, 2040)))
    (confd / "z.conf").write_text("listener 3000\nallow_anonymous true\n")
    got = sc.broker_openings()
    assert len(got.rows) == sc._MAX_HITS and got.more == 42 - sc._MAX_HITS
    assert [r.port for r in got.rows[:2]] == [None, 3000]   # never crowded out (N-6)
    assert "more such line(s), not shown" in _said(_lines({}))


# --- the words ---------------------------------------------------------------

@pytest.mark.parametrize("login,lan,mark,words", [
    ("accepted", True, "!!", "WITHOUT a password, and it listens on the network"),
    ("accepted", None, "!!", "whether it listens beyond this box is UNKNOWN (login tried"),
    ("accepted", False, "Note:", "it listens on this box only"),
    ("refused", True, "OK:", "refused a login without a password"),
    ("unknown", True, "!!", "is UNKNOWN (why)"),
    ("unknown", None, "!!", "is UNKNOWN (why)"),
    ("unknown", False, "Note:", "is UNKNOWN (why)"),
])
def test_the_running_broker_line(confd, login, lan, mark, words):
    out = _lines({1883: (login, lan)})
    assert out[0].startswith(mark) and words in _said(out)
    with _broker({1883: (login, lan)}):
        assert bool(ex.exposure_warning(1883)) == (mark == "!!")


def test_reach_is_the_sockets_never_the_files(confd):
    """r1 I-3: the file was already loopback, the old process still served the
    LAN, and the screen said the config keeps the LAN out."""
    (confd / OURS).write_text("listener 1883 localhost\nallow_anonymous false\n")
    text = _said(_lines({1883: ("accepted", True)}))
    assert "!! port 1883: the running broker lets a client in WITHOUT" in text
    assert "!! No config file allows that" in text and "Restart it" in text


@pytest.mark.parametrize("extra", ["allow_anonymous true\n", None])
def test_no_mismatch_claim_when_a_file_allows_it_or_none_defines_a_listener(confd, extra):
    if extra:
        (confd / "a.conf").write_text("listener 1883\n" + extra)
    assert "No config file allows" not in _said(_lines({1883: ("accepted", True)}))


def test_no_mismatch_claim_over_a_partial_read(confd):
    (confd / OURS).write_text("listener 1883\n")
    (confd / "gone.conf").symlink_to(confd / "nowhere")
    text = _said(_lines({1883: ("accepted", True)}))
    assert "No config file allows" not in text and "could not be read in full" in text


def test_lan_broker_opened_by_another_file_warns(confd):
    (confd / OURS).write_text("listener 1883\nallow_anonymous false\n")
    (confd / "zz.conf").write_text("allow_anonymous true\n")
    text = _said(_lines({1883: ("refused", True)}))     # not restarted yet
    assert "OK: port 1883" in text
    assert "!! " + str(confd / "zz.conf") in text and "sets 'allow_anonymous true'" in text


def test_loopback_only_open_broker_is_a_note_never_an_alarm(confd):
    """The stock shape and MeshAnchor's own drop-in: an alarm here teaches
    people to skip the real one."""
    (confd / "01-x.conf").write_text("listener 1883 127.0.0.1\nallow_anonymous true\n")
    out = _lines({1883: ("accepted", False)}, claim_shown=False)
    assert len(out) > 3 and not [l for l in out if l.startswith("!!")]


@pytest.mark.parametrize("port", [1883, 1899])
def test_our_own_lan_listener_with_a_password_is_never_an_alarm(confd, port):
    """r2 N-1: the LAN mode this app offers read as a fault. 1899 = the
    installed profile is not the active one, so the screen asks for 1883."""
    (confd / OURS).write_text(f"listener {port}\nallow_anonymous false\npassword_file /x\n")
    out = _lines({port: ("refused", True)}, claim_shown=False)
    assert not [l for l in out if l.startswith("!!")]
    assert "this app's own config" in _said(out) and f"listener {port}" in _said(out)
    with _broker({port: ("refused", True)}):
        assert ex.exposure_warning(1883) == []


def test_our_own_lan_listener_without_a_password_still_warns(confd):
    (confd / OURS).write_text("listener 1883\nallow_anonymous true\n")
    out = _lines({}, claim_shown=False)         # stopped: only the file speaks
    assert [l for l in out if l.startswith("!!")] and "sets 'allow_anonymous true'" in _said(out)


def test_another_files_lan_listener_warns_even_with_a_password(confd):
    (confd / "zz.conf").write_text("listener 1884\nallow_anonymous false\n")
    text = _said(_lines({1884: ("refused", True)}, claim_shown=False))
    assert f"!! {confd / 'zz.conf'} opens a listener: listener 1884" in text


def test_another_open_listener_is_asked_and_named(confd):
    (confd / OURS).write_text("listener 1883 localhost\n")
    (confd / "zz.conf").write_text("listener 1884\nallow_anonymous true\n")
    text = _said(_lines({1883: ("refused", False), 1884: ("accepted", True)}))
    assert "OK: port 1883" in text and "!! port 1884: the running broker lets" in text
    assert "opens a listener: listener 1884" in text


def test_nothing_listening_is_said(confd):
    assert _lines({}) == ["Note: no program listens on port 1883 of this box now."]


def test_ports_not_tried_are_counted(confd):
    (confd / "a.conf").write_text("".join(f"listener {n}\n" for n in range(2000, 2006)))
    text = _said(_lines({n: ("refused", True) for n in [1883, *range(2000, 2006)]}))
    assert f"!! {7 - ex._MAX_PROBES} more listening address(es) were not tried" in text


def test_slow_answers_are_bounded_for_the_whole_screen(confd):
    """r1 N-4: four silent ports held one menu redraw for 8 s."""
    (confd / "a.conf").write_text("".join(f"listener {n}\n" for n in range(2000, 2003)))
    clock = iter(range(0, 100, 2))              # each look at the clock: 2 s later
    with patch.object(ex, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        text = _said(_lines({n: ("unknown", True) for n in (1883, 2000, 2001, 2002)}))
    assert "were not tried" in text and text.count("is UNKNOWN (why)") < 3


def test_a_second_claim_on_our_port_is_named_only_when_the_screen_has_not(confd):
    (confd / "zz.conf").write_text("listener 1883\n")
    assert "opens a listener" in _said(_lines({}, claim_shown=False))
    assert "opens a listener" not in _said(_lines({}))


def test_a_long_path_is_never_broken_across_lines(confd):
    f = confd / ("x" * 90 + ".conf")
    f.write_text("listener 1884\n")
    assert any(str(f) in line for line in _lines({}))


# --- the screens call it -----------------------------------------------------

def _handler():
    from handler_test_utils import make_handler_context
    from handlers.broker import BrokerHandler
    ctx = make_handler_context()
    h = BrokerHandler()
    h.set_context(ctx)
    return h, ctx


def _profile():
    from utils.broker_profiles import create_private_profile
    p = create_private_profile(password="pw")
    p.port = 1899
    return p


def test_reach_lines_carry_the_exposure(confd):
    h, _ = _handler()
    with _broker({1899: ("accepted", True)}):
        text = _said(h._reach_lines(_profile()))
    assert "port 1899: the running broker lets a client in WITHOUT a password" in text


@pytest.mark.parametrize("lan", [True, False])
def test_profile_menu_warns(confd, lan):
    h, ctx = _handler()
    with _broker({1899: ("accepted", lan)}):
        h._profile_detail_menu("p", {"p": _profile()})
    assert ("This broker may be open" in repr(ctx.dialog.calls)) is lan


@pytest.mark.parametrize("active,asked", [("none", 1883), ("private", 1899), ("remote", 1883)])
def test_status_screen_asks_this_box_broker(confd, active, asked):
    """A remote profile's port is another machine's: never asked here. The
    answer stands ABOVE systemd's lines in a box that scrolls: the msgbox cut
    it off on every real terminal (r1 I-1)."""
    h, ctx = _handler()
    p = _profile()
    if active == "remote":
        p.broker_type = "public"
    (confd / "zz.conf").write_text(f"listener {asked}\n")
    unit = MagicMock(returncode=0, stdout="\n".join(f"unit line {n}" for n in range(20)))
    with _broker({asked: ("accepted", True)}), \
            patch("handlers.broker.get_active_profile",
                  return_value=None if active == "none" else p), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.check_mosquitto_running", return_value=(True, "ok")), \
            patch("handlers.broker.subprocess.run", return_value=unit):
        h._show_mosquitto_status()
    (kind, (_, text), _), = [c for c in ctx.dialog.calls if c[1][0] == "Mosquitto Status"]
    assert kind == "textbox"
    assert text.index("WHO CAN GET IN:") < text.index("SYSTEMD STATUS:")
    assert f"!! port {asked}: the running broker lets a client in" in text
    assert ("port 1899" in text) is (active == "private")
    assert "opens a listener" in text           # no other line on this screen names it


# --- a real broker -----------------------------------------------------------

_MOSQ = shutil.which("mosquitto") or shutil.which("mosquitto", path="/usr/sbin")


@pytest.mark.skipif(_MOSQ is None, reason="mosquitto not installed")
@pytest.mark.skipif(os.geteuid() == 0, reason="as root mosquitto drops to its own user, "
                                               "which cannot read this test's password file")
@pytest.mark.parametrize("ours,other,want", [
    ("allow_anonymous false\npassword_file {pw}\n", "allow_anonymous true\n", "accepted"),
    ("allow_anonymous false\npassword_file {pw}\n", "allow_anonymous false\n", "refused"),
    ("allow_anonymous true\nuse_username_as_clientid true\n", "", "accepted"),
])
def test_real_broker(confd, tmp_path, ours, other, want):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    pw = tmp_path / "pw"
    pw.touch(mode=0o600)
    main = confd.parent / "mosquitto.conf"
    main.write_text(f"include_dir {confd}\n")
    (confd / OURS).write_text(f"listener {port} 127.0.0.1\n" + ours.format(pw=pw))
    (confd / "zz.conf").write_text(other)
    proc = subprocess.Popen([_MOSQ, "-c", str(main)], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        end = time.monotonic() + 10
        while not ex.listening_on(port) and time.monotonic() < end:
            time.sleep(0.05)
        assert ex.listening_on(port) == [("127.0.0.1", False)]
        assert ex.anonymous_login("127.0.0.1", port)[0] == want
        named = [r for r in sc.broker_openings().rows if r.port is None]
        assert bool(named) == (want == "accepted")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
