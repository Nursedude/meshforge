"""An RNS message addressed to ONE mesh node never goes out as a broadcast.

Found 2026-12-22 (BIC-2 review): with the radio marked down, the raw text was
queued before its receiver was worked out. The retry had no destination, and
no destination means everyone. The error path of the normal send did the same.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gateway.bridge_health import SubsystemState
from tests.test_bridge_trace import (  # noqa: F401 — fixtures
    _from_rns_text, _isolate, _legs, bridge, live, queue, queue_mode, with_peers)

NODE = "!aabbccdd"
DM = f"@{NODE} the gate code is changed"


def _drain(q):
    """What the queue hands the radio: [(destination, text)]."""
    out = []
    q.register_sender("meshtastic", lambda p: out.append(
        (p.get("destination"), p["message"])) or True)
    q.process_once()
    return out


@pytest.fixture(params=["direct", "queue"])
def gw(request, with_peers, queue):  # noqa: F811
    if request.param == "queue":
        request.getfixturevalue("queue_mode")
    with_peers._persistent_queue = queue
    with_peers.config.meshtastic.channel = 0
    return with_peers


@pytest.mark.parametrize("state", ["DISCONNECTED", "DISABLED"])
def test_a_dm_that_waits_for_the_radio_keeps_its_receiver(gw, queue, state):  # noqa: F811
    gw.radio = getattr(SubsystemState, state)
    _from_rns_text(gw, DM)
    gw._mesh_handler.send_text.assert_not_called()
    assert _drain(queue) == [(NODE, "[RNS:cccc] the gate code is changed")]
    assert _legs()[("meshtastic", NODE)] == "sent_no_proof"


def test_a_broadcast_that_waits_still_goes_to_everyone(gw, queue):  # noqa: F811
    gw.radio = SubsystemState.DISCONNECTED
    _from_rns_text(gw, "hello all")
    # tagged like any bridged line: an untagged one can be bridged back
    assert _drain(queue) == [(None, "[RNS:cccc] hello all")]


def test_a_long_message_that_waits_is_not_cut(gw, queue):  # noqa: F811
    gw.radio = SubsystemState.DISCONNECTED
    _from_rns_text(gw, "\n".join(f"line {i:03d} of the report" for i in range(40)))
    sent = _drain(queue)
    assert len(sent) > 1 and all(len(t.encode()) <= 228 for _d, t in sent)
    assert "line 039" in sent[-1][1]


def test_a_reply_routed_to_one_node_stays_private(gw, queue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(gw, "_reply_routing_on", lambda: True)
    monkeypatch.setattr(gw, "_reply_excluded", lambda *a, **k: False)
    monkeypatch.setattr(gw, "_resolve_reply_token", lambda _t: NODE)
    gw._correlation = MagicMock()
    gw.radio = SubsystemState.DISCONNECTED
    _from_rns_text(gw, "yes, 1400 works")
    assert [d for d, _t in _drain(queue)] == [NODE]


def test_waiting_never_claims_a_true_origin_delivery(gw, queue, monkeypatch):  # noqa: F811
    # that path only proves the broker took it; with the radio down it is lost
    monkeypatch.setattr(gw, "_true_origin_on", lambda: True)
    monkeypatch.setattr(gw, "_deliver_true_origin", MagicMock(return_value=True))
    gw.radio = SubsystemState.DISCONNECTED
    _from_rns_text(gw, "bot says hi", lxmf_fields={
        "meshforge_source_network": "meshtastic", "meshforge_from_id": "!0badcafe"})
    gw._deliver_true_origin.assert_not_called()
    assert len(_drain(queue)) == 1


def test_no_queue_says_failed_and_sends_nothing(with_peers):  # noqa: F811
    with_peers._persistent_queue = None
    with_peers.radio = SubsystemState.DISCONNECTED
    _from_rns_text(with_peers, DM)
    with_peers._mesh_handler.send_text.assert_not_called()
    assert _legs()[("meshtastic", NODE)] == "failed"


# ── the error path of the normal send ────────────────────────────────

def test_a_send_that_raises_is_retried_to_the_same_node(with_peers, queue):  # noqa: F811
    with_peers._persistent_queue = queue
    with_peers._mesh_handler.send_text.side_effect = RuntimeError("boom")
    _from_rns_text(with_peers, DM)
    assert _drain(queue) == [(NODE, "[RNS:cccc] the gate code is changed")]


def test_an_error_after_the_send_never_sends_again(with_peers, queue, monkeypatch):  # noqa: F811
    with_peers._persistent_queue = queue
    monkeypatch.setattr(with_peers, "_maybe_touch_session_r2m",
                        MagicMock(side_effect=RuntimeError("late")))
    _from_rns_text(with_peers, DM)
    assert with_peers._mesh_handler.send_text.call_count == 1
    assert _drain(queue) == []
    assert "failed" not in [s for (p, _r), s in _legs().items() if p == "meshtastic"]


def test_only_the_parts_not_sent_are_retried(with_peers, queue):  # noqa: F811
    with_peers._persistent_queue = queue
    with_peers._mesh_handler.send_text.side_effect = [True, False, RuntimeError("x")]
    _from_rns_text(with_peers, "\n".join(f"row {i:03d} abcdefgh" for i in range(40)))
    first = with_peers._mesh_handler.send_text.call_args_list[0].args[0]
    texts = [t for _d, t in _drain(queue)]
    assert len(texts) >= 2 and first not in texts


def test_a_part_that_may_have_been_sent_is_not_retried(with_peers, queue):  # noqa: F811
    from utils.radio_send import SendResult, SendUnknown
    with_peers._persistent_queue = queue
    sends = with_peers._mesh_handler.send_text
    sends.side_effect = [SendUnknown(SendResult.unknown("no answer", 7)), False] + [True] * 9
    _from_rns_text(with_peers, "\n".join(f"row {i:03d} abcdefgh" for i in range(40)))
    parts = [c.args[0] for c in sends.call_args_list]
    assert [t for _d, t in _drain(queue)] == [parts[1]]      # only what was NOT sent
    assert with_peers.stats["rns_to_mesh_unknown"] == 1


def test_an_error_before_the_receiver_is_known_sends_nothing(with_peers, queue, monkeypatch):  # noqa: F811
    with_peers._persistent_queue = queue
    monkeypatch.setattr(with_peers, "_resolve_mesh_destination",
                        MagicMock(side_effect=RuntimeError("lookup")))
    _from_rns_text(with_peers, DM)
    assert _drain(queue) == []
    assert _legs()[("meshtastic", "")] == "failed"


def test_nothing_queues_a_raw_message_for_the_radio(bridge):  # noqa: F811
    bridge._persistent_queue = MagicMock()
    assert bridge._requeue_failed_message(MagicMock(content=DM), "meshtastic") is False
    bridge._persistent_queue.enqueue.assert_not_called()
    import gateway
    for p in Path(gateway.__file__).parent.rglob("*.py"):
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "_requeue_failed_message"):
                target = n.args[1] if len(n.args) > 1 else None
                assert getattr(target, "value", None) != "meshtastic", f"{p}:{n.lineno}"


# ── the queue itself fails, and the last step before the radio ────────

@pytest.mark.parametrize("radio_down", [True, False])
def test_a_retry_that_cannot_be_saved_reads_failed(with_peers, queue, monkeypatch, radio_down):  # noqa: F811
    with_peers._persistent_queue = queue
    monkeypatch.setattr(queue, "enqueue", MagicMock(side_effect=OSError("disk")))
    if radio_down:
        with_peers.radio = SubsystemState.DISCONNECTED
    with_peers._mesh_handler.send_text.side_effect = RuntimeError("boom")
    _from_rns_text(with_peers, DM)
    assert _legs()[("meshtastic", NODE)] == "failed"


def _handlers():
    from gateway.meshtastic_handler import MeshtasticHandler
    from gateway.mqtt_bridge_handler import MQTTBridgeHandler
    return [MQTTBridgeHandler, MeshtasticHandler]


@pytest.mark.parametrize("cls", _handlers(), ids=lambda c: c.__name__)
def test_a_queued_row_with_no_receiver_recorded_is_never_sent(cls):
    h = MagicMock(spec=cls)
    h._truncate_if_needed = lambda m, destination=None: m
    assert cls.queue_send(h, {"message": DM}) is False
    h.send_text.assert_not_called()


@pytest.mark.parametrize("dest,sends", [
    ("!zzzz", False), (NODE, True), (None, True), ("^all", True)])
def test_an_unreadable_node_id_is_never_a_broadcast(dest, sends):
    from gateway.mqtt_bridge_handler import MQTTBridgeHandler as H
    h = MagicMock(spec=H)
    h._truncate_if_needed = lambda m, destination=None: m
    h._node_id_to_num = H._node_id_to_num
    h._send_text_once = lambda *a: H._send_text_once(h, *a)
    h._send_via_http_protobuf.return_value = True
    assert H.send_text(h, "private", dest) is sends
    assert h._send_via_http_protobuf.called is sends
    h._send_via_cli.assert_not_called()


LONG_DM = f"@{NODE} " + "\n".join(f"row {i:03d} abcdefgh" for i in range(40))


@pytest.mark.parametrize("how", ["down", "raises", "refused"])
@pytest.mark.parametrize("bad", [0, 1, -1])
def test_a_part_that_could_not_be_saved_is_never_covered_by_the_rest(
        with_peers, queue, monkeypatch, how, bad):  # noqa: F811
    """Review 2026-12-23: four parts queued, one lost: read queued, then sent."""
    from gateway.base_handler import chunk_for_mesh, mesh_text_budget
    n = len(chunk_for_mesh(LONG_DM.split(" ", 1)[1], prefix="[RNS:cccc] ",
                           max_bytes=mesh_text_budget(NODE)))
    assert n >= 3
    with_peers._persistent_queue = queue
    real, seen = queue.enqueue, []

    def enqueue(**kw):
        seen.append(1)
        if len(seen) - 1 == bad % n:
            raise OSError("disk")
        return real(**kw)
    monkeypatch.setattr(queue, "enqueue", enqueue)
    if how == "down":
        with_peers.radio = SubsystemState.DISCONNECTED
    elif how == "raises":
        with_peers._mesh_handler.send_text.side_effect = RuntimeError("boom")
    else:
        with_peers._mesh_handler.send_text.return_value = False
    _from_rns_text(with_peers, LONG_DM)
    assert _legs()[("meshtastic", NODE)] == "failed"
    assert len(_drain(queue)) == n - 1
    assert _legs()[("meshtastic", NODE)] == "failed"


def test_a_lost_part_counts_once():
    from gateway import bridge_trace as bt

    def mark(kind):
        return {"kind": kind, "protocol": "meshtastic", "recipient": NODE,
                "reason": kind, "event_id": ""}
    row = {"id": "q1", "state": "queued", "protocol": "meshtastic",
           "recipient": NODE, "drop_reason": "", "benign": False}
    leg, = bt.judge([row], [mark("failed"), mark("failed"), mark("lost")])
    assert (leg["state"], leg["parts"], leg["parts_in_state"]) == ("failed", 2, 1)
