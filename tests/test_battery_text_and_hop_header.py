"""MAP-H: a battery level over 100 is a flag, not a percent; a packet header
that cannot say its hop count is UNKNOWN, never "heard direct".

Meshtastic sends battery_level 101 for "powered". Seven screens printed it as
"101%". It is not proof of external power either: a board with no USB sense
sends 101 whenever its cell is above 4.2 V, so the words are "Powered or full",
the same words the map page uses.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.test_peer_radio_heard import _HTML


@pytest.mark.parametrize("level,want", [
    (101, "Powered or full"), (100, "100%"), (0, "0%"), (22, "22%"), (22.0, "22%"),
    (-3, "0%"), (None, "--"), ("<b>", "--"), (True, "--"), (float("nan"), "--"),
])
def test_battery_text(level, want):
    from utils.battery_level import battery_text
    assert battery_text(level) == want


def test_the_page_and_python_say_the_same_words():
    from utils.battery_level import POWERED_TEXT
    assert "'%s'" % POWERED_TEXT in _HTML


def test_one_constant():
    from utils import battery_level, node_history_analytics
    assert node_history_analytics.BATTERY_MAX_REAL is battery_level.BATTERY_MAX_REAL


def test_monitor_table(capsys):
    import monitor
    n = SimpleNamespace(node_id="!aabbccdd", long_name="Hill", short_name="HILL", hardware_model="TBEAM",
                        last_heard=None, metrics=SimpleNamespace(battery_level=101))
    monitor.print_node_table([n], "!x")
    out = capsys.readouterr().out
    assert "Powered or full" in out and "101" not in out
    head, _rule, row = [ln for ln in out.splitlines() if ln.strip()][-3:]
    assert row.index("Powered") == head.index("Battery")
    assert head.index("Last Heard") > row.index("Powered or full") + len("Powered or full")


def test_coverage_map_popup():
    from utils.coverage_map import CoverageMapGenerator, MapNode
    html = CoverageMapGenerator()._create_popup(
        MapNode(id="!a", name="a", latitude=1.0, longitude=2.0, battery=101))
    assert "Powered or full" in html and "101%" not in html


def test_sensor_summary():
    from gateway.node_models import Telemetry
    assert "Powered or full" in Telemetry(battery_level=101).get_sensor_summary()
    assert "🔋55%" in Telemetry(battery_level=55).get_sensor_summary()


@pytest.mark.parametrize("path", [
    "src/launcher_tui/handlers/mqtt.py", "src/launcher_tui/handlers/topology.py"])
def test_tui_detail_lines_use_the_one_text(path):
    text = (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
    assert "battery_text(" in text and "battery_level}%" not in text


# --- hops ------------------------------------------------------------------

@pytest.mark.parametrize("packet,want", [
    ({"hopStart": 3, "hopLimit": 3}, 0), ({"hopStart": 3, "hopLimit": 1}, 2),
    ({"hopStart": 3}, 3),                      # proto3 omits a zero hopLimit
    ({"hopLimit": 3}, None), ({}, None),       # no hopStart: cannot say
    ({"hopStart": 2, "hopLimit": 3}, None), ({"hopStart": "3", "hopLimit": 1}, None),
])
def test_packet_hops(packet, want):
    from utils.hop_header import packet_hops
    assert packet_hops(packet) == want


@pytest.mark.parametrize("header,want", [({"hopLimit": 3}, None), ({}, None), ({"hopStart": 3, "hopLimit": 3}, 0)])
def test_gateway_node_hops_from_a_packet(header, want):
    """It read `hopStart or 0 - hopLimit or 0`: -3 or 0 for a header without hopStart."""
    from gateway.meshtastic_handler import MeshtasticHandler
    h = MeshtasticHandler.__new__(MeshtasticHandler)
    h.node_tracker = MagicMock()
    h._on_receive({"from": 0xAABBCCDD, "decoded": {"portnum": "POSITION_APP"}, **header})
    (node,), _ = h.node_tracker.add_node.call_args
    assert node.hops == want


@pytest.mark.parametrize("first,second,want", [
    ({"hopLimit": 3}, None, None),                                  # never known: the edge says so
    ({"hopStart": 3, "hopLimit": 1}, {"hopLimit": 3}, 2),           # known before: kept, not zeroed
    ({"hopStart": 3, "hopLimit": 3}, {}, 0)])
def test_a_header_without_hop_start_never_draws_a_direct_link(first, second, want, tmp_path):
    """Through the REAL tracker and graph: the edge read `node.hops or 0`."""
    from gateway.meshtastic_handler import MeshtasticHandler
    from gateway.network_topology import NetworkTopology
    from gateway.node_tracker import UnifiedNodeTracker
    with patch.object(UnifiedNodeTracker, "_load_cache", lambda self: None):
        tracker = UnifiedNodeTracker()
    tracker._network_topology = topo = NetworkTopology()
    h = MeshtasticHandler.__new__(MeshtasticHandler)
    h.node_tracker = tracker
    for header in (first, second):
        if header is not None:
            h._on_receive({"from": 0xAABBCCDD, "decoded": {"portnum": "POSITION_APP"}, **header})
    (edge,) = topo._edges.values()
    assert edge.hops == want


def test_an_unknown_hop_count_through_every_reader_of_the_graph(tmp_path):
    from gateway.network_topology import NetworkTopology
    from utils.link_quality import score_topology_edges
    from utils.topology_visualizer import TopologyVisualizer
    topo = NetworkTopology()
    topo.add_edge("local", "!a", hops=None)
    topo.add_edge("local", "!b", hops=4)
    stats = topo.get_topology_stats()
    assert (stats["avg_hops"], stats["max_hops"]) == (4, 4)          # not averaged in as 0
    direct = NetworkTopology().add_edge("local", "!c", hops=0)
    assert direct.get_weight() < topo.get_edge("local", "!a").get_weight() < topo.get_edge("local", "!b").get_weight()
    scores = score_topology_edges(topo)
    assert scores["local_!a"].to_dict()["components"]["hops"] is None
    viz = TopologyVisualizer.from_topology(topo)
    viz.add_node("!a", hops=None)
    assert viz.get_stats()["avg_hops"] == 4
    assert "?hop" in viz.generate_ascii() and "Nonehop" not in viz.generate_ascii()
    nodes, edges = viz.export_csv(str(tmp_path))
    assert "None" not in Path(edges).read_text() and ",None," not in Path(nodes).read_text()
    assert "None" not in Path(viz.export_graphml(str(tmp_path / "g.graphml"))[0]).read_text()
    page = Path(viz.generate(str(tmp_path / "t.html"))).read_text()
    assert "d.hops === null ? 'unknown'" in page


def test_tui_hop_words():
    from utils.hop_header import hops_text
    assert [hops_text(h) for h in (None, 0, 3)] == ["unknown", "0", "3"]


def test_kilo_status_battery(capsys):
    from kilo import __main__ as k
    import inspect
    assert 'battery_text(d["value"]) if m == "battery_level"' in inspect.getsource(k)


def test_the_two_shared_rules_stay_parity_locked():
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("pc", root / "scripts/parity_check.py")
    pc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pc)
    assert {"src/utils/battery_level.py", "src/utils/hop_header.py"} <= set(pc.BYTE_IDENTICAL)
