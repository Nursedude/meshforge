"""An RNS sender whose message stops at the gateway is told, cheaply and only
when he has proven who he is (operator 2026-12-23: "tell them once, rate
limited ... watch our overhead").

* not on ``bridge_source_identities``: one notice per sender per day, six an
  hour per gateway;
* just after a gateway restart his key is unknown, so his first refused
  ``@name`` message was refused in silence: it is checked again once the key
  is here;
* and the log never calls a message bridged before it is, nor quotes it.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from gateway import notice_limit
from tests.test_rns_ingress_signature import (  # noqa: F401 — fixtures
    LISTED, PEER, STRANGER, _bridge, _msg, _no_side_effects)
from tests.test_rns_private_address import SENDER, _run, gw  # noqa: F401
from tests.test_bridge_trace import (  # noqa: F401 — fixtures
    _isolate, bridge, live, queue, queue_mode, with_peers)


@pytest.fixture
def clock(monkeypatch):
    c = {"t": 1000.0}
    monkeypatch.setattr(notice_limit, "_mono", lambda: c["t"])
    return c


# ── the limit ──

def test_once_per_sender_until_the_window_passes(clock):
    lim = notice_limit.NoticeLimit(again_s=100)
    assert [lim.allow("a"), lim.allow("a"), lim.allow("b")] == [True, False, True]
    clock["t"] += 100
    assert lim.allow("a")


def test_an_hour_holds_so_many_whoever_asks(clock):
    lim = notice_limit.NoticeLimit(again_s=86400, per_hour=6)
    assert [lim.allow(str(i)) for i in range(8)] == [True] * 6 + [False] * 2
    clock["t"] += 3600
    assert lim.allow("7") and not lim.allow("0")


def test_the_memory_is_bounded(clock):
    lim = notice_limit.NoticeLimit(again_s=86400, cap=4)
    assert [lim.allow(str(i)) for i in range(6)] == [True] * 4 + [False] * 2


# ── not on the list ──

def _host(tmp_path, monkeypatch, policy="enforce", path=True):
    from gateway._private_address import PrivateAddressMixin
    from gateway._rns_bridge_xform import MessageTransformMixin
    b = _bridge(tmp_path, policy)
    b.sent = []
    b.send_to_rns = lambda text, dest=None, title=None, fields=None, *, source=None: (
        b.sent.append((dest.hex(), text, source)) or True)
    b._has_rns_path = lambda dest: path
    b._reply_excluded = MessageTransformMixin._reply_excluded.__get__(b)
    b._tell_unlisted = PrivateAddressMixin._tell_unlisted.__get__(b)
    for name in ("_limit", "_tell_unlisted_once", "_tell_when_proven",
                 "_tell_sender", "_drain_rechecks"):
        setattr(b, name, getattr(PrivateAddressMixin, name).__get__(b))
    b.key, b.asked = None, []
    b._rns_recall_identity = lambda dest: b.key
    b._rns_request_path = lambda dest: b.asked.append(dest.hex())
    b._rns_ingress_path_nudge = lambda h: None
    monkeypatch.setattr("gateway.bridge_rns_events_mixin._spawn",
                        lambda fn, *a: fn(*a))
    monkeypatch.setattr("gateway._private_address.reverified", lambda p: b.key)
    return b


def test_an_unlisted_sender_is_told_once(tmp_path, monkeypatch, clock):
    b = _host(tmp_path, monkeypatch)
    for _ in range(3):
        b._on_lxmf_receive(_msg(STRANGER, True))
    ((dest, text, source),) = b.sent
    assert (dest, source) == (STRANGER, "local")
    assert "Not sent" in text and "list" in text
    assert LISTED[:8] not in text and "hi" not in text.split()
    assert b._rns_to_mesh_queue.qsize() == 0
    clock["t"] += 86399
    b._on_lxmf_receive(_msg(STRANGER, True))
    assert len(b.sent) == 1                        # a DAY, not an hour
    clock["t"] += 1
    b._on_lxmf_receive(_msg(STRANGER, True))
    assert len(b.sent) == 2


def test_strangers_cannot_make_the_gateway_transmit(tmp_path, monkeypatch, clock):
    b = _host(tmp_path, monkeypatch)
    for i in range(40):
        b._on_lxmf_receive(_msg(f"{i:032x}", True))
    assert len(b.sent) == 6


@pytest.mark.parametrize("src,ok", [(STRANGER, False), (LISTED, False)])
def test_a_claimed_sender_is_never_written_to(tmp_path, monkeypatch, src, ok):
    b = _host(tmp_path, monkeypatch)
    b._on_lxmf_receive(_msg(src, ok, 0x02))
    assert b.sent == []


def test_no_route_means_no_search(tmp_path, monkeypatch):
    b = _host(tmp_path, monkeypatch, path=False)
    b._on_lxmf_receive(_msg(STRANGER, True))
    assert b.sent == []


@pytest.mark.parametrize("fields", [{"meshforge_relayed_by": "ee" * 16},
                                    {"meshforge_source_network": "meshtastic"}])
def test_a_gateway_s_copy_is_never_answered(tmp_path, monkeypatch, fields):
    b = _host(tmp_path, monkeypatch)
    m = _msg(STRANGER, True)
    m.fields = fields
    b._on_lxmf_receive(m)
    assert b.sent == []


@pytest.mark.parametrize("policy,src", [("observe", STRANGER), ("enforce", LISTED)])
def test_an_admitted_sender_gets_no_notice(tmp_path, monkeypatch, policy, src):
    b = _host(tmp_path, monkeypatch, policy=policy)
    b._on_lxmf_receive(_msg(src, True))
    assert b.sent == [] and b._rns_to_mesh_queue.qsize() == 1


def _unproven(src):
    m = _msg(src, False, 0x01)
    m.packed = b"signed"
    return m


@pytest.mark.parametrize("src,says", [(LISTED, "send the message again"),
                                      (STRANGER, "on its list")])
def test_after_a_restart_a_list_still_tells_him(tmp_path, monkeypatch, src, says):
    """Enforce refuses a source LXMF cannot check BEFORE any @name is read:
    the live moc shape. He is told once his key is here, never before."""
    b = _host(tmp_path, monkeypatch)
    b._on_lxmf_receive(_unproven(src))
    b._drain_rechecks()
    b._drain_rechecks()
    assert b.sent == [] and b.asked == [src]
    b.key = True
    b._drain_rechecks()
    b._drain_rechecks()
    ((dest, text, _),) = b.sent
    assert dest == src and "Not sent" in text and says in text
    assert b._rns_to_mesh_queue.qsize() == 0       # told, never bridged


def test_the_day_counts_for_a_late_key_too(tmp_path, monkeypatch, clock):
    b = _host(tmp_path, monkeypatch)
    b._on_lxmf_receive(_msg(STRANGER, True))
    b._on_lxmf_receive(_unproven(STRANGER))
    b.key = True
    b._drain_rechecks()
    assert len(b.sent) == 1


@pytest.mark.parametrize("m", [_msg(STRANGER, True), _unproven(STRANGER)])
def test_a_gateway_s_own_notice_is_never_answered(tmp_path, monkeypatch, m):
    b = _host(tmp_path, monkeypatch)
    b.key = True
    m.content = "✗ Not sent: this gateway knows no node".encode()
    b._on_lxmf_receive(m)
    b._drain_rechecks()
    assert b.sent == []


class _Rnsd:
    """What a program sees of rnsd just after ITS restart: ``has_path`` reads
    this process's own empty table; only the instance asks rnsd (live 12-23
    13:27: rnsd had the route, the gateway read "no path", he got nothing)."""

    def __init__(self, routes):
        self.routes, self.asked = routes, []
        self.Transport = SimpleNamespace(has_path=lambda d: False)
        inst = SimpleNamespace(get_next_hop=lambda d: (
            self.asked.append(d) or (b"via" if d in self.routes else None)))
        self.Reticulum = SimpleNamespace(get_instance=lambda: inst)


@pytest.mark.parametrize("known", [True, False])
def test_the_route_question_goes_to_rnsd(known):
    me = b"x" * 16
    rns = _Rnsd([me] if known else [])
    assert notice_limit.route_known(rns, me) is known
    assert rns.asked == [me]


def test_a_route_we_heard_ourselves_needs_no_question():
    rns = _Rnsd([])
    rns.Transport.has_path = lambda d: True
    assert notice_limit.route_known(rns, b"x" * 16) and rns.asked == []


def test_the_gateway_asks_that_question(monkeypatch):
    import sys
    from gateway._private_address import PrivateAddressMixin
    rns = _Rnsd([b"x" * 16])
    monkeypatch.setitem(sys.modules, "RNS", rns)
    assert PrivateAddressMixin()._has_rns_path(b"x" * 16) is True
    assert PrivateAddressMixin()._has_rns_path(b"y" * 16) is False


def test_the_installed_rns_has_the_question():
    RNS = pytest.importorskip("RNS")
    assert callable(RNS.Reticulum.get_next_hop)
    assert callable(RNS.Reticulum.get_instance)


def test_a_wedged_rnsd_ends_the_process_as_a_send_does(monkeypatch):
    """A route check with no abort parked the RNS loop for good."""
    pytest.importorskip("RNS")
    from gateway import bounded_rpc
    from gateway._private_address import PrivateAddressMixin
    seen = {}
    monkeypatch.setattr(bounded_rpc, "bounded_call",
                        lambda *a, **k: seen.update(k) or True)
    assert PrivateAddressMixin()._has_rns_path(b"x" * 16)
    assert seen.get("exit_on_wedge", True) and seen["timeout_s"] <= 3.0


def test_lxmf_s_unknown_source_is_the_one_we_wait_for():
    LXMF = pytest.importorskip("LXMF")
    from gateway import _private_address
    assert LXMF.LXMessage.SOURCE_UNKNOWN == _private_address.SOURCE_UNKNOWN


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
def test_a_failed_notice_changes_nothing(tmp_path, monkeypatch, error):
    b = _host(tmp_path, monkeypatch)
    b.send_to_rns = lambda *a, **k: (_ for _ in ()).throw(error("rns down"))
    b._on_lxmf_receive(_msg(STRANGER, True))
    assert b._rns_to_mesh_queue.qsize() == 0 and b.stats["errors"] == 0


# ── his key was not here yet ──

@pytest.fixture
def late(gw, monkeypatch, clock):  # noqa: F811
    """A gateway that cannot check SENDER's signature until ``key`` is set."""
    gw.asked, gw.path = [], True
    gw._has_rns_path = lambda dest: gw.path
    gw._rns_request_path = lambda dest: gw.asked.append(dest.hex()) or "sent"
    st = SimpleNamespace(b=gw, key=None, clock=clock)
    gw._rns_recall_identity = lambda dest: st.key
    st.opened = []
    monkeypatch.setattr("gateway._private_address.reverified",
                        lambda packed: st.opened.append(1) or st.key)
    monkeypatch.setattr("gateway.bridge_rns_events_mixin._spawn",
                        lambda fn, *a: fn(*a))
    return st


def _late_run(b, text="[unverified] @GHOST secret", packed=b"signed", **meta):
    from gateway.rns_bridge import BridgedMessage
    real = BridgedMessage.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self.lxmf_recheck = packed
    BridgedMessage.__init__ = init
    try:
        return _run(b, text, source_verified=False, **meta)
    finally:
        BridgedMessage.__init__ = real


def test_he_is_told_once_his_key_arrives(late):
    out = _late_run(late.b)
    assert (out.radio, out.peers, out.told) == ([], [], [])
    late.b._drain_rechecks()
    assert late.b.asked == [SENDER] and late.b.rns == []
    late.b._drain_rechecks()
    assert late.b.asked == [SENDER]                # asked once, not hammered
    assert late.opened == []                       # nor opened every second
    late.key = True
    late.b._drain_rechecks()
    late.b._drain_rechecks()
    ((dest, text),) = late.b.rns
    assert dest == SENDER and "GHOST" in text and "secret" not in text


def test_a_forged_sender_is_never_told(late):
    late.key = False                               # key here, signature wrong
    _late_run(late.b)
    late.b._drain_rechecks()
    late.key = True
    late.b._drain_rechecks()
    assert late.b.rns == []


def test_the_wait_ends(late):
    _late_run(late.b)
    late.b._drain_rechecks()
    late.clock["t"] += 61
    late.b._drain_rechecks()
    late.key = True
    late.b._drain_rechecks()
    assert late.b.rns == []


def test_no_route_no_search_for_a_key_either(late):
    late.b.path = False
    _late_run(late.b)
    late.b._drain_rechecks()
    assert late.b.asked == [] and late.b.rns == []


def test_claims_cannot_make_the_gateway_ask_the_network(late, monkeypatch):
    import tests.test_rns_private_address as mod
    for i in range(20):
        monkeypatch.setattr(mod, "SENDER", f"{i:032x}")
        _late_run(late.b)
    late.b._drain_rechecks()
    assert len(late.b.asked) == 6


@pytest.mark.parametrize("packed,meta", [
    (None, {}), (b"signed", {"lxmf_fields": {"meshforge_relayed_by": "ee" * 16}})])
def test_nothing_to_check_or_not_his_copy(late, packed, meta):
    late.key = True
    _late_run(late.b, packed=packed, **meta)
    late.b._drain_rechecks()
    assert late.b.rns == [] and late.b.asked == []


@pytest.mark.parametrize("reason,kept", [(0x01, b"signed"), (0x02, None)])
def test_only_an_unknown_source_keeps_its_bytes(tmp_path, reason, kept):
    """A signature that is WRONG stays wrong: nothing to check later."""
    b = _bridge(tmp_path, "open")
    m = _msg(STRANGER, False, reason)
    m.packed = b"signed"
    b._on_lxmf_receive(m)
    assert getattr(b._rns_to_mesh_queue.get_nowait(), "lxmf_recheck", None) == kept


def test_the_real_lxmf_answers_the_second_check():
    """Against the installed RNS + LXMF: unknown, then valid, then forged."""
    RNS = pytest.importorskip("RNS")
    LXMF = pytest.importorskip("LXMF")
    import RNS.vendor.umsgpack as msgpack
    me, him = RNS.Identity(), RNS.Identity()
    dst = RNS.Destination.hash(me, "lxmf", "delivery")
    src = RNS.Destination.hash(him, "lxmf", "delivery")
    body = msgpack.packb([1.0, b"", b"@GHOST secret", {}])
    part = dst + src + body
    sig = him.sign(part + RNS.Identity.full_hash(part))
    packed = dst + src + sig + body
    assert LXMF.LXMessage.DESTINATION_LENGTH == len(src)
    known = RNS.Identity.known_destinations
    assert notice_limit.reverified(packed) is None
    try:
        known[src] = [0, b"", him.get_public_key(), None, 0]
        assert notice_limit.reverified(packed) is True
        assert notice_limit.reverified(
            dst + src + bytes(len(sig)) + body) is False
    finally:
        known.pop(src, None)


# ── the log ──

def test_the_log_neither_claims_a_bridge_nor_quotes(monkeypatch):
    from gateway import bridge_cli
    from gateway.rns_bridge import BridgedMessage
    lines = []
    monkeypatch.setattr(bridge_cli, "logger", SimpleNamespace(info=lines.append))
    bridge_cli.on_message(BridgedMessage(
        source_network="rns", source_id=SENDER, destination_id=None,
        content="@ZZZZ the gate code"))
    (line,) = lines
    assert "gate" not in line and "ZZZZ" not in line
    assert "Message bridged" not in line and "rns" in line


def test_a_delivered_private_message_is_not_quoted_in_the_log(gw, caplog):  # noqa: F811
    from tests.test_rns_private_address import _node
    caplog.set_level(logging.DEBUG)
    gw.names["borg"] = [_node()]
    assert _run(gw, "@BORG the gate code").radio
    ours = [r.getMessage() for r in caplog.records if "xform" in r.name]
    assert ours and not [m for m in ours if "gate" in m]
    caplog.clear()
    _run(gw, "hello all of you")
    assert [r for r in caplog.records if "hello all" in r.getMessage()]


def test_the_running_rns_loop_does_the_second_look(gw):  # noqa: F811
    ticks = []
    gw._connected_rns = True
    gw._maybe_reannounce = lambda: None
    gw._drain_rechecks = lambda: ticks.append(1)
    gw._stop_event = SimpleNamespace(
        wait=lambda _t=None: setattr(gw, "_running", False),
        is_set=lambda: False)
    gw._running = True
    gw._rns_loop()
    assert ticks == [1]


def test_the_menu_lists_what_was_bridged_only(tmp_path):
    from launcher_tui.handlers.gateway import GatewayHandler
    yes = ["Bridge RNS→Mesh (queued): a...", "Bridge RNS→Mesh -> !aabbccdd: (private)",
           "Bridge RNS→Mesh: b...", "Bridge Mesh→RNS: t — c"]
    no = ["Bridge RNS→Mesh dropped under queue pressure", "Message received: from rns",
          "Bridge RNS→Mesh suppressed (dual-path", "Bridge RNS→Mesh fully dup-suppressed"]
    (tmp_path / "meshforge_1.log").write_text(
        "".join(f"t | INFO | {ln}\n" for ln in yes + no), encoding="utf-8")
    assert GatewayHandler._recent_bridge_log_lines(tmp_path) == yes
