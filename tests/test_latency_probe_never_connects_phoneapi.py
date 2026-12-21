"""The TUI latency probes must never CONNECT to meshtasticd's PhoneAPI port.

Deferred `tui-latency-probe-connects-phoneapi-4403-2026-12-01`: the "Service
Latency" action (handlers/node_health.py, and the Latency menu through
LatencyMonitor) did a plain `sock.connect(("localhost", 4403))`. :4403 is a
SINGLE-consumer stream (#17/#75): meshtasticd accepts the probe as a PhoneAPI
client and force-closes whoever held the stream — on a gateway box, the
gateway. Seen 12-01 on the manager box ("OPEN meshtasticd_tcp 0.4ms").

Pinned here: the PhoneAPI port is answered from the kernel LISTEN table
(`tcp_port_listening`), never a connect — in every TUI path; `probe_tcp`
REFUSES the port before opening a socket (any host: a remote :4403 is that
box's PhoneAPI); and an unreadable socket table reads UNKNOWN, not "not
listening".
"""
import contextlib
import io
import os
import socket
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "launcher_tui"))

from utils import latency_monitor as lm  # noqa: E402
from utils.ports import MESHTASTICD_PORT  # noqa: E402


class _ConnectSpy:
    """A socket.socket stand-in that records every connect target."""

    targets = []

    def __init__(self, *a, **k):
        pass

    def settimeout(self, _t):
        pass

    def connect(self, addr):
        _ConnectSpy.targets.append(addr)

    def connect_ex(self, addr):
        _ConnectSpy.targets.append(addr)
        return 0

    def close(self):
        pass


@pytest.fixture
def connect_spy(monkeypatch):
    _ConnectSpy.targets = []
    monkeypatch.setattr(socket, "socket", _ConnectSpy)
    monkeypatch.setattr(lm.socket, "socket", _ConnectSpy)
    return _ConnectSpy.targets


def _phoneapi_hits(targets):
    return [t for t in targets if isinstance(t, tuple) and t[1] == MESHTASTICD_PORT]


def test_probe_tcp_refuses_the_phoneapi_port_before_opening_a_socket(connect_spy):
    for host in ("localhost", "127.0.0.1", "10.0.0.5"):
        with pytest.raises(lm.PhoneAPIProbeRefused):
            lm.probe_tcp(host, MESHTASTICD_PORT)
    assert _phoneapi_hits(connect_spy) == []


def test_no_default_tcp_probe_targets_the_phoneapi_port():
    assert MESHTASTICD_PORT not in [p for _n, _h, p in lm.DEFAULT_SERVICES]
    assert ("meshtasticd_tcp", MESHTASTICD_PORT) in [
        (n, p) for n, p, _why in lm.LISTEN_OBSERVED]


def test_monitor_refuses_a_phoneapi_service_at_construction():
    with pytest.raises(ValueError):
        lm.LatencyMonitor(services=[("x", "localhost", MESHTASTICD_PORT)])


def test_listener_state_is_tristate(tmp_path):
    hdr = "  sl  local_address rem_address   st\n"
    listen = tmp_path / "tcp"
    listen.write_text(hdr + f"   0: 0100007F:{MESHTASTICD_PORT:04X} 00000000:0000 0A\n")
    other = tmp_path / "tcp_other"
    other.write_text(hdr + "   0: 0100007F:0050 00000000:0000 0A\n")
    missing = tmp_path / "nope"
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(listen),)) is True
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(other),)) is False
    # unreadable socket table = no observation, never "not listening"
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(missing),)) is None


def _run_node_health(listening):
    import handlers.node_health as nh
    h = nh.NodeHealthHandler()
    h.ctx = MagicMock()
    buf = io.StringIO()
    with patch.object(nh, "clear_screen", lambda: None), \
         patch.object(lm, "listener_state", lambda *a, **k: listening), \
         patch("service_remediation.offer_service_fix_chooser", lambda ctx, deg: False), \
         patch("service_remediation.collect_degraded_services", lambda names: []), \
         contextlib.redirect_stdout(buf):
        h._service_latency_probe()
    return buf.getvalue()


def test_node_health_probe_never_connects_phoneapi_and_shows_listen_state(connect_spy):
    out = _run_node_health(True)
    assert _phoneapi_hits(connect_spy) == []
    assert "meshtasticd_tcp" in out and "LISTENING" in out


def test_node_health_unreadable_listen_table_reads_unknown(connect_spy):
    out = _run_node_health(None)
    line = [ln for ln in out.splitlines() if "meshtasticd_tcp" in ln]
    assert line and "UNKNOWN" in line[0]
    assert _phoneapi_hits(connect_spy) == []


def test_latency_menu_probe_now_never_connects_phoneapi(connect_spy):
    from handlers import latency as L
    h = L.LatencyHandler.__new__(L.LatencyHandler)
    h.ctx = MagicMock()
    buf = io.StringIO()
    with patch.object(L, "get_latency_monitor", return_value=lm.LatencyMonitor()), \
         patch.object(lm, "listener_state", lambda *a, **k: True), \
         patch.object(L, "clear_screen", lambda: None), contextlib.redirect_stdout(buf):
        h._latency_probe_now()
    assert _phoneapi_hits(connect_spy) == []
    assert "meshtasticd_tcp" in buf.getvalue()


# --- non-author review r1 (2026-12-20): every reader of the monitor must see
# the listen-observed rows, and an unreadable table is never "not listening".

def test_listener_state_unknown_when_the_table_cannot_be_opened(tmp_path):
    # os.access says readable, open() fails (a directory stands in for an
    # AppArmor/sandbox denial at open time): no table was read -> None.
    d = tmp_path / "tcp_is_a_dir"
    d.mkdir()
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(d),)) is None


def test_listen_observed_states_is_the_one_reader():
    with patch.object(lm, "listener_state", lambda *a, **k: False):
        rows = lm.listen_observed_states()
    assert [(r["name"], r["port"], r["state"]) for r in rows] == [
        ("meshtasticd_tcp", MESHTASTICD_PORT, False)]


def _healthy_monitor():
    m = lm.LatencyMonitor(services=[("svc", "127.0.0.1", 1)])
    with patch.object(lm, "probe_tcp", return_value=(True, 1.0)):
        m.probe_once()
    return m


def _degraded_pane(state):
    from handlers import latency as L
    h = L.LatencyHandler.__new__(L.LatencyHandler)
    h.ctx = MagicMock()
    buf = io.StringIO()
    with patch.object(L, "get_latency_monitor", return_value=_healthy_monitor()), \
         patch.object(lm, "listener_state", lambda *a, **k: state), \
         patch.object(L, "clear_screen", lambda: None), contextlib.redirect_stdout(buf):
        h._show_degraded_services()
    return buf.getvalue()


def test_degraded_pane_names_a_phoneapi_that_is_not_listening():
    out = _degraded_pane(False)
    assert "All services healthy" not in out
    assert "meshtasticd_tcp" in out and "NOT LISTENING" in out


def test_degraded_pane_unreadable_listen_table_is_unknown_not_healthy():
    out = _degraded_pane(None)
    assert "All services healthy" not in out
    assert "meshtasticd_tcp" in out and "UNKNOWN" in out


def test_degraded_pane_still_says_healthy_when_it_is():
    assert "All services healthy" in _degraded_pane(True)


def _assistant_context(state):
    from utils import claude_assistant as ca
    a = ca.ClaudeAssistant.__new__(ca.ClaudeAssistant)
    a._network_context = {}
    with patch.object(ca, "get_latency_monitor", return_value=_healthy_monitor()), \
         patch.object(lm, "listener_state", lambda *a, **k: state):
        return a._build_context_string()


def test_assistant_context_carries_the_phoneapi_listen_state():
    assert "meshtasticd_tcp:NOT LISTENING" in _assistant_context(False)
    assert "DEGRADED" in _assistant_context(False)
    assert "meshtasticd_tcp:UNKNOWN" in _assistant_context(None)
    assert "meshtasticd_tcp:LISTENING" in _assistant_context(True)


# --- Fable review r2 (2026-12-20)

def test_degraded_pane_shows_phoneapi_before_any_probe_data():
    from handlers import latency as L
    h = L.LatencyHandler.__new__(L.LatencyHandler)
    h.ctx = MagicMock()
    buf = io.StringIO()
    with patch.object(L, "get_latency_monitor", return_value=lm.LatencyMonitor()), \
         patch.object(lm, "listener_state", lambda *a, **k: False), \
         patch.object(L, "clear_screen", lambda: None), contextlib.redirect_stdout(buf):
        h._show_degraded_services()
    out = buf.getvalue()
    assert "meshtasticd_tcp" in out and "NOT LISTENING" in out


def test_listen_state_one_family_unreadable_is_unknown(tmp_path):
    hdr = "  sl  local_address rem_address   st\n"
    v4 = tmp_path / "tcp"
    v4.write_text(hdr)                      # read: nothing listens on v4
    v6_denied = tmp_path / "tcp6_dir"
    v6_denied.mkdir()                       # open fails (not ENOENT)
    v6_absent = tmp_path / "tcp6_missing"   # IPv6 off: no table = no v6 listener
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(v4), str(v6_denied))) is None
    assert lm.listener_state(MESHTASTICD_PORT, proc_paths=(str(v4), str(v6_absent))) is False


def test_degraded_count_includes_listen_rows():
    out = _degraded_pane(False)
    assert "All services healthy" not in out
    m = lm.LatencyMonitor(services=[("svc", "127.0.0.1", 1)])
    with patch.object(lm, "probe_tcp", return_value=(False, 1.0)):
        m.probe_once()
    from handlers import latency as L
    h = L.LatencyHandler.__new__(L.LatencyHandler)
    h.ctx = MagicMock()
    buf = io.StringIO()
    with patch.object(L, "get_latency_monitor", return_value=m), \
         patch.object(lm, "listener_state", lambda *a, **k: False), \
         patch.object(L, "clear_screen", lambda: None), contextlib.redirect_stdout(buf):
        h._show_degraded_services()
    assert "2 service(s) need attention" in buf.getvalue()
