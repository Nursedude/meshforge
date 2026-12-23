"""The traffic inspector's LIVE Meshtastic capture path, end to end.

Research artifact 2026-11-14 (2 m / fw 2.8 / sensors) found the dissector's
decoded-field branches keyed to the wrong port numbers (4 = POSITION,
5 = NODEINFO; firmware: 3 POSITION, 4 NODEINFO, 5 ROUTING). Following the
consumer path showed a deeper defect: the pubsub hook hands the dissector
meshtastic-python's portnum STRING ("POSITION_APP") and never the decoded
payload, so ``int(portnum)`` raised and every live packet degraded to a bare
UNKNOWN packet. These tests drive the real hook with the packet shape
meshtastic-python publishes on ``meshtastic.receive`` and assert the END: the
inspector's stored packet carries the decoded fields.
"""
import pytest

from monitoring import traffic_inspector as ti
from monitoring.traffic_models import MESHTASTIC_PORTS


class _Proto:
    """Top-level "raw" is the MeshPacket protobuf: no len(), not bytes."""
    def SerializeToString(self):
        return b"\x0d\x01"


class _FakePub:
    def __init__(self):
        self.cbs = {}

    def subscribe(self, cb, topic):
        self.cbs[topic] = cb


@pytest.fixture
def live(monkeypatch, tmp_path):
    """The real start_packet_capture() hook, wired to a fresh inspector."""
    pub = _FakePub()
    inspector = ti.TrafficInspector(db_path=str(tmp_path / "t.db"), enable_logging=False)
    monkeypatch.setattr(ti, "_pub", pub)
    monkeypatch.setattr(ti, "_HAS_PUBSUB", True)
    monkeypatch.setattr(ti, "_capture_subscribed", False)
    monkeypatch.setattr(ti, "get_traffic_inspector", lambda: inspector)
    assert ti.start_packet_capture() is True
    cb = pub.cbs["meshtastic.receive"]

    def feed(decoded):
        # The library's shape: "payload" is bytes, and the decoded protobuf
        # object sits beside its own dict as "raw" (mesh_interface.py).
        decoded = {k: {**v, "raw": object()} if isinstance(v, dict) else v
                   for k, v in decoded.items()}
        decoded.setdefault("payload", b"\x08\xff")
        pkt = {"from": 0x1234ABCD, "to": 0xFFFFFFFF, "fromId": "!1234abcd",
               "toId": "^all", "id": 42, "channel": 0, "hopLimit": 2,
               "hopStart": 3, "rxSnr": 5.25, "rxRssi": -97, "decoded": decoded,
               "raw": _Proto()}
        seen.clear()
        cb(pkt, interface=None)
        assert len(seen) == 1, "the hook captured no packet"
        return seen[0], inspector._capture.get_stats().get("dissect_errors", 0), inspector
    seen = []
    inspector._capture.register_callback(seen.append)
    feed.cb, feed.inspector, feed.packets = cb, inspector, {}
    inspector._capture.register_callback(lambda p: feed.packets.update({p.port_name: p}))
    return feed


def _fields(packet):
    assert packet.tree is not None, "packet was never dissected (no tree)"
    return packet.tree.get_all_fields()


def test_live_position_packet_is_dissected(live):
    p, errors, _ = live({"portnum": "POSITION_APP",
                    "position": {"latitude": 19.43, "longitude": -155.26, "altitude": 1210}})
    assert p.portnum == 3 and p.port_name == "POSITION"
    f = _fields(p)
    assert f["mesh.pos.lat"].value == 19.43
    assert f["mesh.pos.lon"].value == -155.26
    assert errors == 0, "the live hook degraded the packet (dissect_errors)"


def test_live_nodeinfo_packet_is_dissected(live):
    p, _, _ = live({"portnum": "NODEINFO_APP",
                    "user": {"longName": "moc lab", "shortName": "mocl", "hwModel": "RAK4631"}})
    assert p.portnum == 4 and p.port_name == "NODEINFO"
    assert _fields(p)["mesh.user.long"].value == "moc lab"


def test_live_routing_packet_gets_no_user_fields(live):
    """5 = ROUTING: the old branch read it as NODEINFO."""
    p, _, _ = live({"portnum": "ROUTING_APP", "routing": {"errorReason": "NONE"}})
    assert p.portnum == 5 and p.port_name == "ROUTING"
    assert "mesh.user.long" not in _fields(p)


def test_live_source_and_hops_survive(live):
    p, _, _ = live({"portnum": "TEXT_MESSAGE_APP", "text": "aloha"})
    assert p.port_name == "TEXT_MESSAGE"
    assert _fields(p)["mesh.text"].value == "aloha"
    assert "1234abcd" in p.source.lower()
    assert p.hops_taken == 1


def test_an_unknown_portnum_string_is_witnessed_not_crashed(live):
    p, errors, _ = live({"portnum": "SOME_FUTURE_APP"})
    assert p.port_name == "SOME_FUTURE_APP"
    assert errors == 0


def test_dissector_port_branches_use_the_shared_port_table():
    """Honest-failure rule 5: the dissector branches on port NAMES from the
    one table (traffic_models.MESHTASTIC_PORTS), never on its own numbers —
    its literals said 4 = POSITION / 5 = NODEINFO while firmware says 3/4."""
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "src/monitoring/packet_dissectors.py").read_text()
    assert not re.search(r"packet\.portnum\s*==\s*\d", src)
    for name in ("TEXT_MESSAGE", "POSITION", "NODEINFO", "TELEMETRY", "TRACEROUTE"):
        assert f'port == "{name}"' in src, name
        assert name in MESHTASTIC_PORTS.values(), name
    assert MESHTASTIC_PORTS[3] == "POSITION" and MESHTASTIC_PORTS[4] == "NODEINFO"


def test_a_packet_with_bytes_and_a_protobuf_is_stored(live):
    """12-22: json.dumps refused both, so the live packet was dropped silently."""
    _, _, inspector = live({"portnum": "TEXT_MESSAGE_APP", "payload": b"hi", "text": "hi"})
    row, = inspector.get_packets()
    assert row.decoded_payload == {"portnum": "TEXT_MESSAGE_APP", "payload": "6869", "text": "hi"}
    live({"portnum": "POSITION_APP", "position": {"latitude": 19.43}})
    row, = [r for r in inspector.get_packets() if r.port_name == "POSITION"]
    assert row.decoded_payload["position"] == {"latitude": 19.43}


def test_a_packet_that_cannot_be_stored_is_counted(tmp_path, monkeypatch):
    from monitoring.traffic_storage import TrafficCapture
    cap = TrafficCapture(db_path=str(tmp_path / "t.db"))

    def refuse(packet):
        raise TypeError("not serializable")
    monkeypatch.setattr(cap, "_store_packet", refuse)
    with pytest.raises(TypeError):
        cap.capture_packet(b"", {"protocol": "meshtastic"})
    with pytest.raises(TypeError):      # lost before the store, still counted
        cap.capture_packet(object(), {"protocol": "meshtastic"})
    assert cap.get_stats()["store_errors"] == 2
    assert cap.get_stats()["packets_captured"] == 0


def test_an_old_undissected_row_has_no_hop_count():
    """Rows the old code could not dissect hold its 3/3/0 defaults."""
    from monitoring.traffic_models import MeshPacket
    old = {"protocol": "unknown", "hop_start": 3, "hop_limit": 3, "hops_taken": 0}
    p = MeshPacket.from_dict(old)
    assert (p.hop_start, p.hop_limit, p.hops_taken, p.hops_label) == (None, None, None, "?")
    assert MeshPacket.from_dict({**old, "protocol": "meshtastic"}).hops_taken == 0
    assert MeshPacket.from_dict({**old, "hops_taken": 2}).hops_taken == 2


def test_json_safe_copies_and_never_changes_the_packet():
    import json
    from monitoring.traffic_models import json_safe
    pkt = {"payload": bytearray(b"\x01"), "route": [1, b"\x02", {"raw": object(), "a": 0}],
           "odd": object(), 7: None}
    before = {k: (dict(v) if isinstance(v, dict) else v) for k, v in pkt.items()}
    out = json.loads(json.dumps(json_safe(pkt)))
    assert out["payload"] == "01" and out["route"] == [1, "02", {"a": 0}] and out["7"] is None
    assert pkt == before and "raw" in pkt["route"][2]


def test_packets_from_the_real_library_are_stored(live, monkeypatch):
    """The library's own receive function builds the packet; no transport."""
    pytest.importorskip("meshtastic")
    from meshtastic import mesh_interface as mi
    from meshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
    sent = []
    monkeypatch.setattr(mi, "publishingThread", type("Now", (), {"queueWork": staticmethod(lambda f: f())}))
    monkeypatch.setattr(mi, "pub", type("Pub", (), {
        "sendMessage": staticmethod(lambda topic, packet=None, **kw: sent.append(packet))}))
    iface = mi.MeshInterface(noProto=True)
    iface.nodes, iface.nodesByNum = {}, {}
    P = portnums_pb2.PortNum
    payloads = {
        "TEXT_MESSAGE": (P.TEXT_MESSAGE_APP, b"aloha"),
        "POSITION": (P.POSITION_APP, mesh_pb2.Position(
            latitude_i=194300000, longitude_i=-1552600000).SerializeToString()),
        "NODEINFO": (P.NODEINFO_APP, mesh_pb2.User(
            id="!00000001", long_name="Hilo", short_name="hi", macaddr=b"\x01" * 6).SerializeToString()),
        "TELEMETRY": (P.TELEMETRY_APP, telemetry_pb2.Telemetry(
            device_metrics=telemetry_pb2.DeviceMetrics(battery_level=88)).SerializeToString()),
    }
    for port, body in payloads.values():
        mp = mesh_pb2.MeshPacket(id=9, hop_start=3, hop_limit=2)
        setattr(mp, "from", 1)
        mp.to = 0xFFFFFFFF
        mp.decoded.portnum, mp.decoded.payload = port, body
        iface._handlePacketFromRadio(mp)
    enc = mesh_pb2.MeshPacket(id=10, encrypted=b"\x09\x08")
    setattr(enc, "from", 1)
    iface._handlePacketFromRadio(enc)
    assert len(sent) == 5
    for packet in sent:
        live.cb(packet, interface=None)
    rows = {r.port_name: r for r in live.inspector.get_packets()}
    assert set(payloads) <= set(rows) and len(live.inspector.get_packets()) == 5
    stats = live.inspector.get_capture_stats()
    assert (stats.get("dissect_errors", 0), stats["store_errors"]) == (0, 0)
    f = {name: p.tree.get_all_fields() for name, p in live.packets.items() if p.tree}
    assert f["TEXT_MESSAGE"]["mesh.text"].value == "aloha"
    assert round(f["POSITION"]["mesh.pos.lat"].value, 2) == 19.43
    assert f["NODEINFO"]["mesh.user.long"].value == "Hilo"
    assert rows["TEXT_MESSAGE"].hops_taken == 1 and rows["TEXT_MESSAGE"].size > 0


def test_the_live_view_shows_lost_packets():
    import inspect
    from handlers.traffic_inspector import TrafficInspectorHandler
    assert "Not stored (errors): {stats.get('store_errors', 0)}" in inspect.getsource(
        TrafficInspectorHandler._traffic_live_view)


def test_the_real_pubsub_keeps_the_listener_until_stop(monkeypatch, tmp_path):
    """12-22, moc4: 6 packets delivered, 0 stored. pubsub holds listeners weakly
    and the hook was a closure nothing else held; stop never unsubscribed."""
    pub = pytest.importorskip("pubsub.pub")
    import gc
    inspector = ti.TrafficInspector(db_path=str(tmp_path / "t.db"), enable_logging=False)
    monkeypatch.setattr(ti, "_pub", pub)
    monkeypatch.setattr(ti, "_HAS_PUBSUB", True)
    monkeypatch.setattr(ti, "_capture_subscribed", False)
    monkeypatch.setattr(ti, "get_traffic_inspector", lambda: inspector)

    def stored():
        gc.collect()
        pub.sendMessage("meshtastic.receive", interface=None, packet={
            "from": 1, "to": 2, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "x"}})
        return len(inspector.get_packets())
    try:
        assert ti.start_packet_capture() and ti.is_capture_running()
        assert stored() == 1
        assert ti.stop_packet_capture() and not ti.is_capture_running()
        assert stored() == 1, "still capturing after stop"
        assert ti.start_packet_capture()
        assert stored() == 2, "a restart captures each packet once"
    finally:
        ti.stop_packet_capture()
