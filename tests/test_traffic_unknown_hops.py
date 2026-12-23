"""An unknown hop count in the traffic inspector says "?", never a number.

0 is a measurement ("heard direct"). Before 2026-12-22 a Meshtastic packet
without hopStart was stored as 3 - hopLimit (0, or -4 for hopLimit 7), an RNS
announce with no known path as 0, and the list printed a real 0 as "-", so
direct and unknown looked the same. The statistics also left every direct
packet out of the average.
"""
import types
from unittest.mock import MagicMock, patch

import pytest

from monitoring import rns_sniffer as rs
from monitoring import traffic_inspector as ti
from monitoring.packet_dissectors import MeshtasticDissector, RNSDissector
from monitoring.traffic_models import MeshPacket, PacketProtocol

DST = bytes.fromhex("2b86f1b1f4f475aa" * 2)


@pytest.mark.parametrize("header, want", [
    ({}, None),
    ({"hopLimit": 3}, None),
    ({"hopLimit": 7}, None),                  # was -4
    ({"hopStart": 0, "hopLimit": 0}, None),
    ({"hopStart": 3, "hopLimit": 5}, None),
    ({"hopStart": 3, "hopLimit": 3}, 0),      # heard direct: a real 0
    ({"hopStart": 5, "hopLimit": 3}, 2),
    ({"hopStart": 5}, 5),                     # the library omits a 0 hopLimit
])
def test_meshtastic_hops_come_from_the_header(header, want):
    p = MeshtasticDissector().dissect(b"", {"protocol": "meshtastic", "from": 1, "to": 2, **header})
    assert p.hops_taken == want
    assert p.tree.get_field("mesh.hops").value == want
    back = MeshPacket.from_dict(p.to_dict())
    assert back.hops_taken == want
    assert back.hops_label == ("?" if want is None else str(want))


def test_a_header_that_cannot_say_shows_no_invented_fields():
    p = MeshtasticDissector().dissect(b"", {"protocol": "meshtastic", "from": 1, "to": 2})
    assert (p.hop_start, p.hop_limit) == (None, None)
    assert "Hops Taken: unknown" in _inspector_detail(p)


def _inspector_detail(packet):
    insp = ti.TrafficInspector.__new__(ti.TrafficInspector)
    return insp.format_packet_detail(packet)


@pytest.mark.parametrize("md, want", [
    ({}, None), ({"hops": None}, None), ({"hops": 128}, None), ({"hops": -1}, None),
    ({"hops": True}, None), ({"hops": 0}, 0), ({"hops": 4}, 4)])
def test_rns_hops(md, want):
    p = RNSDissector().dissect(None, {"protocol": "rns", **md})
    assert p.hops_taken == want
    assert p.hop_limit == (None if want is None else 128 - want)
    assert MeshPacket.from_dict(p.to_dict()).hops_taken == want


def test_a_model_keeps_the_hop_count_it_was_given():
    """__post_init__ overwrote it with hop_start - hop_limit, 3 - 3."""
    assert MeshPacket(protocol=PacketProtocol.RNS, hops_taken=4).hops_taken == 4
    got = rs.convert_to_mesh_packet(rs.RNSPacketInfo(destination_hash=DST, hops=4))
    assert got.hops_taken == 4
    assert rs.convert_to_mesh_packet(rs.RNSPacketInfo(destination_hash=DST)).hops_taken is None


@pytest.mark.parametrize("path, hops, want", [
    (False, 0, None), (True, 3, 3), (True, 0, 0), (True, 128, None), (True, None, None)])
def test_an_announce_with_no_path_has_unknown_hops(monkeypatch, path, hops, want):
    import sys
    fake = types.ModuleType("RNS")
    fake.Transport = types.SimpleNamespace(
        PATHFINDER_M=128, has_path=lambda h: path, hops_to=lambda h: hops)
    monkeypatch.setitem(sys.modules, "RNS", fake)
    monkeypatch.setattr(rs, "RNS", fake, raising=False)
    s = rs.RNSSniffer()
    s._running = True
    s._on_rns_announce(DST, types.SimpleNamespace(hash=b"\x01" * 16), b"", b"\x02" * 32)
    (packet,) = s.get_packets()
    (entry,) = s.get_path_table()
    assert (packet.hops, entry.hops) == (want, want)


def _sniffer_pane(method, sniffer):
    from handlers.rns_sniffer import RNSSnifferHandler
    h = RNSSnifferHandler()
    h.ctx = MagicMock()
    getattr(h, method)(sniffer)
    return " ".join(str(a) for c in h.ctx.dialog.method_calls for a in c.args)


@pytest.mark.parametrize("hops, shown", [(None, "?"), (0, "0"), (3, "3")])
def test_sniffer_panes(hops, shown):
    from datetime import datetime
    entry = rs.RNSPathEntry(destination_hash=DST, hops=hops, interface_name="", expires=0)
    pkt = rs.RNSPacketInfo(packet_type=rs.RNSPacketType.ANNOUNCE, destination_hash=DST, hops=hops,
                           announce_aspect="lxmf.delivery", timestamp=datetime(2026, 1, 1))
    s = MagicMock()
    s.get_path_table.return_value = [entry]
    s.get_packets.return_value = [pkt]
    s.get_announces.return_value = [pkt]
    row = next(ln for ln in _sniffer_pane("_rns_sniffer_path_table", s).splitlines() if DST.hex() in ln)
    assert row.split()[1] == shown
    row = next(ln for ln in _sniffer_pane("_rns_sniffer_announces", s).splitlines() if DST.hex() in ln)
    assert row.split()[-1] == shown
    assert f"h={shown}" in pkt.get_summary()


@pytest.fixture
def inspector(tmp_path):
    return ti.TrafficInspector(db_path=str(tmp_path / "t.db"), enable_logging=False)


def _feed(inspector, *headers):
    for n, header in enumerate(headers):
        inspector.capture(b"", {"protocol": "meshtastic", "from": 0x10 + n, "to": 2, **header})


def test_statistics_count_direct_and_leave_unknown_out(inspector):
    _feed(inspector, {"hopStart": 3, "hopLimit": 3}, {"hopStart": 4, "hopLimit": 2}, {}, {"hopLimit": 7})
    s = inspector.get_stats()
    assert (s.avg_hops, s.max_hops, s.hops_unknown) == (1.0, 2, 2)
    assert s.hops_distribution == {0: 1, 2: 1}
    text = inspector.format_stats(inspector.get_stats())
    assert "Average: 1.00" in text and "Unknown: 2 packets" in text


def test_statistics_with_only_unknown_print_no_number(inspector):
    _feed(inspector, {}, {"hopLimit": 3})
    s = inspector.get_stats()
    assert (s.avg_hops, s.max_hops) == (None, None)
    text = inspector.format_stats(inspector.get_stats())
    assert "Average" not in text and "Unknown: 2 packets" in text


def test_a_packet_nobody_dissected_is_unknown():
    p = MeshPacket()
    assert (p.hop_start, p.hop_limit, p.hops_taken, p.hops_label) == (None, None, None, "?")
    p = MeshPacket.from_dict({"protocol": "meshtastic"})
    assert (p.hop_start, p.hop_limit, p.hops_label) == (None, None, "?")


def test_a_row_stored_by_the_old_code_loses_its_negative_count():
    row = {"protocol": "meshtastic", "hop_start": 3, "hop_limit": 7, "hops_taken": -4}
    assert MeshPacket.from_dict(row).hops_taken is None


def test_rns_ttl_starts_at_the_rns_maximum():
    p = RNSDissector().dissect(None, {"protocol": "rns", "hops": 4})
    assert (p.hop_start, p.hop_limit) == (128, 124)


def test_the_packet_menu_tells_direct_from_unknown(inspector):
    from handlers.traffic_inspector import TrafficInspectorHandler
    _feed(inspector, {}, {"hopStart": 3, "hopLimit": 3})
    h = TrafficInspectorHandler()
    h.ctx = MagicMock()
    h.ctx.dialog.menu.return_value = None
    with patch.object(h, "_get_inspector", lambda: inspector):
        h._traffic_packet_list()
    choices = next(a for c in h.ctx.dialog.menu.call_args_list for a in (*c.args, *c.kwargs.values()) if isinstance(a, list))
    assert sorted(label.split()[-1] for _, label in choices) == ["h0", "h?"]


def test_the_metrics_page_has_no_sample_for_an_unknown_path():
    """"None" is not a number: a scraper can refuse the whole page over it."""
    from utils import prometheus_exporter as pe
    s = rs.RNSSniffer()
    for n, hops in ((1, None), (2, 0), (3, 3)):
        s._update_path_table(bytes([n]) * 16, hops)
    with patch.object(pe, "get_rns_sniffer", lambda: s), patch.object(pe, "_HAS_RNS_SNIFFER", True):
        lines = pe.PrometheusExporter()._collect_rns_metrics()
    samples = {ln.split('"')[1][:2]: ln.split()[-1] for ln in lines if ln.startswith("meshforge_rns_path_hops{")}
    assert samples == {"02": "0", "03": "3"}


def test_the_filter_never_matches_an_unknown(inspector):
    _feed(inspector, {}, {"hopStart": 3, "hopLimit": 3}, {"hopStart": 3, "hopLimit": 1})
    for expr, want in (("mesh.hops == 0", 1), ("mesh.hops < 9", 2), ("mesh.hops != 0", 1), ("mesh.hops > 1", 1)):
        assert len(inspector.get_packets(filter=expr)) == want, expr


def test_the_list_tells_direct_from_unknown(inspector):
    _feed(inspector, {}, {"hopStart": 3, "hopLimit": 3})
    rows = [ln for ln in inspector.format_packet_list(inspector.get_packets()).splitlines() if "<-" in ln]
    assert sorted(r.split()[-2] for r in rows) == ["0", "?"]
    assert sorted(p.get_summary().split("h=")[1][0] for p in inspector.get_packets()) == ["0", "?"]


def test_the_log_file_tells_direct_from_unknown(tmp_path):
    from monitoring.traffic_storage import TrafficLogger
    log = tmp_path / "t.log"
    tl = TrafficLogger(log_path=str(log))
    for header in ({}, {"hopStart": 3, "hopLimit": 3}):
        tl.log_packet(MeshtasticDissector().dissect(b"", {"protocol": "meshtastic", "from": 1, "to": 2, **header}))
    rows = [ln.split() for ln in log.read_text().splitlines() if "<-" in ln]
    assert [r[-3] for r in rows] == ["?", "0"]


def test_csv_export_leaves_unknown_blank_and_keeps_zero(inspector, tmp_path, monkeypatch):
    from handlers import traffic_inspector as h
    _feed(inspector, {"rxSnr": 0.0, "rxRssi": -90}, {"hopStart": 3, "hopLimit": 3})
    handler = h.TrafficInspectorHandler()
    handler.ctx = MagicMock()
    handler.ctx.dialog.menu.side_effect = ["2", None]
    monkeypatch.setattr("utils.paths.get_real_user_home", lambda: tmp_path)
    with patch.object(handler, "_get_inspector", lambda: inspector):
        handler._traffic_export()
    (out,) = tmp_path.rglob("traffic_*.csv")
    rows = {r.split(",")[4]: r.split(",")[7:10] for r in out.read_text().splitlines()[1:]}
    assert rows["!00000010"] == ["", "0.0", "-90"]      # unknown hops blank; 0 dB is a reading
    assert rows["!00000011"][0] == "0"


def test_topology_stats_with_no_known_hop_count(tmp_path):
    from gateway.network_topology import NetworkTopology
    from utils.topology_visualizer import TopologyVisualizer
    topo = NetworkTopology()
    topo.add_edge("local", "!a", hops=None)
    s = topo.get_topology_stats()
    assert (s["avg_hops"], s["max_hops"]) == (None, None)
    viz = TopologyVisualizer.from_topology(topo)
    assert (viz.get_stats()["avg_hops"], viz.get_stats()["max_hops"]) == (None, None)
    assert "Avg Hops: unknown | Max Hops: unknown" in viz.generate_ascii()
    page = open(viz.generate(str(tmp_path / "t.html"))).read()
    assert "stats.avg_hops === null ? 'unknown'" in page and "stats.max_hops === null ? 'unknown'" in page
    topo.add_edge("local", "!b", hops=0)
    s = topo.get_topology_stats()
    assert (s["avg_hops"], s["max_hops"]) == (0, 0)


# --- pins left by the MAP-H review: None through the topology panes ---------

def _topology_pane(method, topo, **dialog):
    from handlers import topology as t
    h = t.TopologyHandler()
    h.ctx = MagicMock()
    h.ctx.dialog.inputbox.return_value = dialog.get("answer")
    with patch.object(h, "_get_topology", lambda: topo), \
         patch.object(t, "graph_observable", lambda topo: True):
        getattr(h, method)()
    return " ".join(str(a) for c in h.ctx.dialog.msgbox.call_args_list for a in c.args)


def test_the_edge_pane_says_unknown():
    from gateway.network_topology import NetworkTopology
    topo = NetworkTopology()
    topo.add_edge("local", "!a", hops=None)
    assert "Hops: unknown" in _topology_pane("_show_topology_edges", topo)


def test_the_trace_pane_says_unknown():
    topo = MagicMock()
    topo.trace_path.return_value = {"found": True, "total_hops": None, "path": ["local", "x"]}
    assert "Total Hops: unknown" in _topology_pane("_trace_path", topo, answer=DST.hex())


def test_an_edge_that_loses_its_count_keeps_it_and_says_nothing():
    from gateway.network_topology import NetworkTopology, TopologyEventType
    topo = NetworkTopology()
    topo.add_edge("local", "!a", hops=2)
    topo.add_edge("local", "!a", hops=None)
    assert topo.get_edge("local", "!a").hops == 2
    assert not [e for e in topo._path_monitor.get_recent_events() if e.event_type == TopologyEventType.EDGE_UPDATED]
