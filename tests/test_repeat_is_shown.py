"""A repeated mesh message that is not bridged says so on the screen.

Found by the operator's live drill, 2026-12-23: "Live aloha" sent again 43 s
later never crossed the gateway and left no trace. The echo guard drops the
same text from the same sender for 120 s, and it only told a debug log.
"""
from __future__ import annotations

import logging

import pytest

import gateway.base_handler as bh
from gateway import bridge_trace as bt
from gateway.config import RNSConfig
from tests.test_bridge_trace import _isolate  # noqa: F401 — fixture

SENDER = 0x6201CE25
WHO = "!6201ce25"


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bh.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(bh, "_rf_tx_registry", bh.RecentRfTxRegistry())
    return now


def _guard(h):
    h.config.rns = RNSConfig()
    h.config.rns.true_origin_downlink_enabled = True
    h.config.rns.true_origin_loop_guard_window_sec = 120
    h._oracle = None
    return h


@pytest.fixture(params=["mqtt", "meshtastic"])
def ingress(request, clock):
    """send(text) through a real ingress handler; both must behave the same."""
    if request.param == "mqtt":
        from tests.test_mqtt_bridge_handler import _make_bridge_handler
        h = _guard(_make_bridge_handler(own_id="!32962f10"))

        def send(text, frm=SENDER):
            h._bridge_text_message(
                {"from": frm, "sender": f"!{frm:08x}", "to": 0xFFFFFFFF,
                 "payload": {"text": text}, "channel": 2},
                topic=f"msh/US/2/json/meshforge/!{frm:08x}")
    else:
        h = _guard(request.getfixturevalue("tcp_handler"))

        def send(text, frm=SENDER):
            h._handle_text_message(
                {"toId": "^all", "to": 0xFFFFFFFF, "channel": 0},
                {"payload": text.encode()}, f"!{frm:08x}")
    send.kind, send.handler = request.param, h
    return send


@pytest.fixture
def tcp_handler():
    import threading
    from unittest.mock import MagicMock
    from gateway.config import GatewayConfig
    from gateway.meshtastic_handler import MeshtasticHandler
    return MeshtasticHandler(
        config=GatewayConfig(), node_tracker=MagicMock(), health=MagicMock(),
        stop_event=threading.Event(), stats={}, stats_lock=threading.Lock(),
        message_queue=MagicMock(), message_callback=MagicMock(),
        status_callback=MagicMock(), should_bridge=lambda m: True)


def _entries():
    from gateway import delivery_counters as dc
    return dc.snapshot()["traces"]["messages"]


def _repeats():
    return [(e["source"], e["origin"], leg["protocol"], leg["reason"])
            for e in _entries() for leg in e["legs"] if leg["state"] == "not_sent"]


def test_a_dropped_repeat_has_its_own_entry(ingress, clock):
    ingress("Live aloha")
    clock[0] += 43
    ingress("Live aloha")
    assert _repeats() == [
        (ingress.kind, WHO, "rns", "same text from this sender 43 s ago")]
    assert ingress.handler.stats["mesh_repeat_not_bridged"] == 1


def test_every_repeat_is_shown_and_the_first_is_the_clock(ingress, clock):
    ingress("help")
    for _ in range(3):
        clock[0] += 39
        ingress("help")
    assert sorted(r[3] for r in _repeats()) == [
        f"same text from this sender {n} s ago" for n in (117, 39, 78)]
    clock[0] += 4          # 121 s after the one that was bridged
    ingress("help")
    assert len(_repeats()) == 3


def test_a_different_text_or_sender_is_not_a_repeat(ingress, clock):
    ingress("Live aloha")
    ingress("Wx")
    ingress("Live aloha", frm=0x0DAEE001)
    assert _repeats() == []


def test_the_gateways_own_delivery_heard_back_is_not_an_entry(ingress):
    """RNS content this box put on the radio itself already has its entry."""
    bh.get_rf_tx_registry().register_content_id(
        bh.mesh_origin_content_id(WHO, "bot says hi"))
    ingress("bot says hi")
    assert _entries() == []
    assert not ingress.handler.stats.get("mesh_repeat_not_bridged")


def test_an_old_hand_off_does_not_claim_our_own_later_delivery(ingress, clock):
    ingress("bot says hi")
    clock[0] += 130
    bh.get_rf_tx_registry().register_content_id(
        bh.mesh_origin_content_id(WHO, "bot says hi"))
    ingress("bot says hi")
    assert _repeats() == []


def test_a_tagged_echo_is_not_an_entry(ingress):
    ingress("[RNS:cccc] hello")
    ingress("[RNS:cccc] hello")
    assert _entries() == []


def test_a_tagged_echo_of_a_bridged_message_is_not_an_entry(ingress, clock):
    """Review 2026-12-23: the content id ignores tags, so the tagged copy a
    gateway put on the air read as the sender repeating themselves."""
    ingress("Live aloha")
    clock[0] += 11
    ingress("[RNS:cccc] Live aloha")
    assert _repeats() == []
    assert not ingress.handler.stats.get("mesh_repeat_not_bridged")


def test_a_forged_sender_cannot_write_a_log_line(clock, caplog):
    from types import SimpleNamespace
    import threading
    from gateway._repeat_guard import note_repeat
    h = _guard(SimpleNamespace(config=SimpleNamespace(), stats={},
                               _stats_lock=threading.Lock()))
    bh.get_rf_tx_registry().register_handoff("c")
    with caplog.at_level(logging.INFO):
        note_repeat(h, WHO, "c", "hi", "mqtt", "!aa\nINFO forged" + "A" * 400)
    line, = [r.getMessage() for r in caplog.records if "same text" in r.getMessage()]
    assert "\n" not in line and len(line) < 160


def test_the_log_says_when_and_who_but_not_what(ingress, clock, caplog):
    ingress("the gate code is 1234")
    clock[0] += 5
    with caplog.at_level(logging.INFO):
        ingress("the gate code is 1234")
    line, = [r.getMessage() for r in caplog.records
             if r.levelno == logging.INFO and "same text" in r.getMessage()]
    assert "5 s ago" in line and WHO in line and "1234" not in line


def test_a_broken_record_never_stops_the_guard(ingress, clock, monkeypatch):
    ingress("Live aloha")
    n = ingress.handler._message_queue.put.call_count
    monkeypatch.setattr(bt, "message", lambda *a, **k: 1 / 0)
    ingress("Live aloha")
    assert ingress.handler._message_queue.put.call_count == n
