"""A private RNS message reaches its one receiver or nobody (operator
2026-12-23). Three ways it went public or to a stranger:

* ``@name text`` that no node, or several nodes, answer to went out as a
  broadcast;
* the relay to peer gateways carried the text as TYPED: a peer matched a bare
  name again among its own contacts, and a routed reply, which has no address
  in its text at all, was put on the peer's channel;
* the same text was handed on to the MeshCore channel.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.bridge_health import SubsystemState
from tests.test_bridge_trace import (  # noqa: F401 — fixtures
    _isolate, _legs, bridge, live, queue, queue_mode, with_peers, OFF, UP)

NODE = "!aabbccdd"
SENDER = "cc" * 16
RELAYED = {"lxmf_fields": {"meshforge_relayed_by": "ee" * 16}}


@pytest.fixture(params=["direct", "queue"])
def gw(request, with_peers, queue):  # noqa: F811
    if request.param == "queue":
        request.getfixturevalue("queue_mode")
    b = with_peers
    b._persistent_queue = queue
    b.config.meshtastic.channel = 0
    b._mesh_handler.send_text.return_value = True
    b._reply_routing_on = lambda: False
    b.names = {}
    b.node_tracker.get_nodes_by_short_name = lambda n: b.names.get(n.lower(), [])
    b.node_tracker.get_node_by_short_name = lambda n: (
        b.names[n.lower()][0] if len(b.names.get(n.lower(), [])) == 1 else None)
    b.rns, b.sources = [], []
    b.send_to_rns = lambda text, dest=None, title=None, fields=None, *, source=None: (
        b.rns.append((dest.hex(), text)) or b.sources.append(source) or True)
    b._meshcore_handler = SimpleNamespace(can_broadcast=True)
    b.q = queue
    return b


def _node(i=NODE):
    return SimpleNamespace(meshtastic_id=i)


def _run(b, text, **meta):
    """One RNS message through the bridge loop's own body; what went where."""
    from gateway import bridge_trace as bt
    from gateway.rns_bridge import BridgedMessage
    msg = BridgedMessage(source_network="rns", source_id=SENDER,
                         destination_id=None, content=text, is_broadcast=True,
                         title="t", metadata=meta)
    with bt.message(msg, "rns", "meshtastic"):
        with b._peer_relay_owed(msg):
            b._handle_rns_to_mesh(msg)
        b._fan_out_to_meshcore(msg)
    radio = [(c.kwargs.get("destination") or (c.args[1] if len(c.args) > 1 else None),
              c.args[0]) for c in b._mesh_handler.send_text.call_args_list]
    b.q.register_sender("meshtastic", lambda p: radio.append(
        (p.get("destination"), p["message"])) or True)
    b.q.process_once()
    peers = [(d, t) for d, t in b.rns if d != SENDER]
    told = [t for d, t in b.rns if d == SENDER]
    return SimpleNamespace(radio=radio, peers=peers, told=told,
                           meshcore=b._bridge_to_meshcore_queue.qsize())


def test_control_a_public_message_goes_everywhere(gw):
    out = _run(gw, "hello all")
    assert out.radio == [(None, "[RNS:cccc] hello all")]
    assert out.peers == [(UP, "hello all"), (OFF, "hello all")]
    assert out.meshcore == 1 and out.told == []


# ── no such name, or several ──

@pytest.mark.parametrize("nodes", [[], [_node(), _node("!11223344")]])
@pytest.mark.parametrize("state", ["HEALTHY", "DISCONNECTED"])
def test_a_name_that_is_not_one_node_goes_nowhere(gw, nodes, state):
    gw.radio = getattr(SubsystemState, state)
    gw.names["borg"] = nodes
    out = _run(gw, "@BORG the gate code")
    assert (out.radio, out.peers, out.meshcore) == ([], [], 0)
    (text,) = out.told
    assert "Not sent" in text and "BORG" in text and "gate code" not in text
    assert ("no Meshtastic node" in text) == (not nodes)
    assert ("2 Meshtastic nodes" in text) == bool(nodes)
    assert "before the @" in text                 # how to post it publicly
    assert gw.sources == ["local"]                # ours, not a leg of his
    assert set(_legs().values()) == {"not_sent"}  # shown, with the reason


def test_an_unknown_name_is_never_sent_to_whom_i_last_talked_to(gw):
    gw._reply_routing_on = lambda: True
    gw._reply_excluded = lambda *a, **k: False
    gw._resolve_reply_token = lambda _t: NODE
    gw._correlation = MagicMock()
    out = _run(gw, "@BORG the gate code")
    assert out.radio == [] and out.peers == []


@pytest.mark.parametrize("text", ["@BORG", "@ hello", "ask @BORG about it"])
def test_text_with_no_address_is_still_public(gw, text):
    assert [d for d, _t in _run(gw, text).radio] == [None]


def test_a_relayed_mesh_mention_is_still_public(gw):
    """'@moc3 ACK!' was already read by everyone on the mesh."""
    out = _run(gw, "@moc3 ACK!", lxmf_fields={
        "meshforge_source_network": "meshtastic", "meshforge_from_id": "!0badcafe"})
    assert [d for d, _t in out.radio] == [None] and out.told == []


@pytest.mark.parametrize("meta", [RELAYED, {"source_verified": False}])
def test_only_the_verified_author_is_told(gw, meta):
    out = _run(gw, "@BORG the gate code", **meta)
    assert (out.radio, out.told) == ([], [])


def test_a_sender_that_repeats_is_not_answered_every_time(gw):
    for _ in range(5):
        out = _run(gw, "@BORG the gate code")
    assert len(out.told) == 1


# ── a receiver we know: the peers get his id, never a bare name or no name ──

@pytest.mark.parametrize("text", ["@BORG the gate code", f"@{NODE} the gate code",
                                  "  @BORG the gate code"])
def test_the_relay_names_the_exact_node(gw, text):
    gw.names["borg"] = [_node()]
    out = _run(gw, text)
    assert out.radio == [(NODE, "[RNS:cccc] the gate code")]
    assert out.peers == [(UP, f"@{NODE} the gate code"),
                         (OFF, f"@{NODE} the gate code")]
    assert out.meshcore == 0 and out.told == []


@pytest.mark.parametrize("name", ["@BORG:", "@borg,", f"@{NODE}:"])
def test_a_name_typed_with_punctuation_is_that_name(gw, name):
    gw.names["borg"] = [_node()]
    out = _run(gw, f"{name} the gate code")
    assert out.radio == [(NODE, "[RNS:cccc] the gate code")] and not out.told


def test_punctuation_is_dropped_only_when_nobody_has_the_typed_name(gw):
    third = _node("!00000003")
    gw.names.update({"ab:": [_node()], "ab": [third]})
    assert _run(gw, "@AB: one").radio == [(NODE, "[RNS:cccc] one")]


def test_a_typed_name_two_nodes_have_never_goes_to_a_third(gw):
    gw.names.update({"ab:": [_node(), _node("!11223344")],
                     "ab": [_node("!00000003")]})
    out = _run(gw, "@AB: secret")
    assert (out.radio, out.peers, out.meshcore) == ([], [], 0)
    assert "2 Meshtastic nodes are called AB:" in out.told[0]


@pytest.mark.parametrize("text", ["", "   "])
def test_a_reply_with_no_text_is_not_relayed(gw, text):
    """A peer would read the lone id as public text and air it."""
    gw._reply_routing_on = lambda: True
    gw._reply_excluded = lambda *a, **k: False
    gw._resolve_reply_token = lambda _t: NODE
    gw._correlation = MagicMock()
    out = _run(gw, text)
    assert out.peers == [] and out.meshcore == 0
    assert None not in [d for d, _t in out.radio]
    assert _legs()[("rns", UP)] == "not_sent"


def test_a_partly_queued_message_is_relayed_under_the_node_id(with_peers):  # noqa: F811
    b = with_peers
    b._reply_routing_on = lambda: False
    b.rns = []
    b.send_to_rns = lambda text, dest=None, **k: b.rns.append(text) or True
    b.config.meshtastic.channel = 0
    b.config.bridge_mode = "mqtt_bridge"
    b._persistent_queue = MagicMock()
    b._persistent_queue.enqueue.side_effect = ["id1"] + [None] * 50
    b._persistent_queue.is_recent_duplicate.return_value = False
    from unittest.mock import patch
    from tests.test_bridge_trace import _from_rns_text
    text = "\n".join(f"line {i:03d} of the report" for i in range(40))
    with patch("gateway.rns_bridge.HAS_PERSISTENT_QUEUE", True):
        _from_rns_text(b, f"@{NODE.upper()} {text}")
    assert b.rns == [f"@{NODE} {text}"] * 2


def test_a_routed_reply_is_relayed_with_its_receiver(gw):
    gw._reply_routing_on = lambda: True
    gw._reply_excluded = lambda *a, **k: False
    gw._resolve_reply_token = lambda _t: NODE
    gw._correlation = MagicMock()
    out = _run(gw, "yes, 1400 works")
    assert [d for d, _t in out.radio] == [NODE]
    assert {t for _d, t in out.peers} == {f"@{NODE} yes, 1400 works"}
    assert out.meshcore == 0


def test_an_error_before_the_receiver_is_known_reaches_no_channel(gw):
    gw._resolve_mesh_destination = MagicMock(side_effect=RuntimeError("x"))
    out = _run(gw, "@BORG the gate code")
    assert (out.radio, out.peers, out.meshcore) == ([], [], 0)


def test_the_log_never_carries_a_refused_text(gw, caplog):
    caplog.set_level("DEBUG")
    _run(gw, "@BORG the gate code")
    assert "gate code" not in caplog.text


def test_the_tracker_lists_every_holder_of_a_short_name():
    from gateway.node_tracker import UnifiedNodeTracker
    t = UnifiedNodeTracker.__new__(UnifiedNodeTracker)
    import threading
    t._lock = threading.RLock()
    n = [SimpleNamespace(meshtastic_id=i, short_name=s) for i, s in
         ((NODE, "BORG"), ("!11223344", "borg"), (None, "BORG"), ("!55667788", "X"))]
    t._nodes = dict(enumerate(n))
    assert t.get_nodes_by_short_name(" Borg ") == n[:2]
    assert t.get_node_by_short_name("BORG") is None
    assert t.get_node_by_short_name("x") is n[3]
    assert t.get_nodes_by_short_name("") == []
