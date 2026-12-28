"""Coverage Map "Live from meshtasticd only" / "From MQTT broker" filters.

2026-09-26 live-truth pass: both filtered on ``properties.source``, a value
no feature ever carries for those choices (5 fleet boxes measured: local radio
nodes read ``source`` null or ``unified_tracker``), so both answered
"No nodes found" beside 196 radio nodes. The provenance tag is
``source_origin``; federated features copy the PEER's origin and must not
count as this box's radio. Fixture shapes are the live ones, not invented.
"""
from pathlib import Path
from unittest.mock import patch

import pytest

from launcher_tui.handlers import _ai_tools_coverage as cov

SRC = Path(__file__).resolve().parent.parent / "src"


def _f(fid, **props):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-155.0, 19.7]},
            "properties": {"id": fid, **props}}


LIVE_SHAPES = [
    _f("!a", network="meshtastic", source_origin="local_radio"),                 # source absent
    _f("!b", network="meshtastic", source="unified_tracker", source_origin="local_radio"),
    _f("!c", network="meshtastic", source="federation", source_origin="local_radio"),  # a PEER's radio
    _f("!d", network="meshtastic", source_origin="mqtt_local"),
    _f("mc:1", network="meshcore", source="federation", source_origin="meshcore_public"),
    _f("rns:1", network="rns", source_origin="rns_path_table"),
]


class _Collector:
    def collect(self):
        return {"type": "FeatureCollection", "features": list(LIVE_SHAPES)}


class _Host(cov.CoverageMapAndHeatmapMixin):
    pass


def _ids(source):
    with patch.object(cov, "_collect_geojson",
                      return_value=(_Collector().collect(), "test")):
        gj = _Host()._get_nodes_geojson_by_source(source)
    return sorted(f["properties"]["id"] for f in gj["features"])


@pytest.mark.parametrize("source,expected", [
    ("meshtasticd", ["!a", "!b"]),   # never the federated !c
    ("mqtt", ["!d"]),
    ("rns", ["rns:1"]),
    ("bogus", []),                   # unknown choice matches nothing, loudly empty
])
def test_filter_uses_this_boxes_origin(source, expected):
    assert _ids(source) == expected


def test_every_origin_is_one_the_collector_emits():
    """A renamed origin must fail here, not silently empty the menu."""
    text = (SRC / "utils" / "map_data_collector.py").read_text()
    for origin in cov._ORIGIN_FOR_SOURCE.values():
        assert f'"{origin}"' in text, origin


# --- _collect_geojson: the running service first, never a second radio client ---

class _Resp:
    def __init__(self, body):
        self._b = body

    def __enter__(self):
        import io
        return io.BytesIO(self._b)

    def __exit__(self, *a):
        return False


class _ExplodingCollector:
    def __init__(self):
        raise AssertionError("in-process collector built while the service answered")


def test_service_answer_is_used_and_no_collector_is_built():
    body = b'{"type":"FeatureCollection","features":[{"properties":{"id":"!a"}}]}'
    with patch("urllib.request.urlopen", return_value=_Resp(body)) as uo, \
         patch.object(cov, "_load_map_data_collector", return_value=_ExplodingCollector):
        gj, via = cov._collect_geojson()
    assert uo.call_args[0][0] == "http://127.0.0.1:5000/api/nodes/geojson"
    assert len(gj["features"]) == 1 and "map service" in via


@pytest.mark.parametrize("failure", [
    OSError("connection refused"),
    ValueError("not json"),
])
def test_service_down_falls_back_in_process_and_says_so(failure):
    with patch("urllib.request.urlopen", side_effect=failure), \
         patch.object(cov, "_load_map_data_collector", return_value=_Collector):
        gj, via = cov._collect_geojson()
    assert len(gj["features"]) == len(LIVE_SHAPES)
    assert "in-process" in via


def test_service_body_without_features_is_not_trusted():
    with patch("urllib.request.urlopen", return_value=_Resp(b'{"error":"warming"}')), \
         patch.object(cov, "_load_map_data_collector", return_value=_Collector):
        gj, via = cov._collect_geojson()
    assert "in-process" in via


def test_neither_available_is_none_with_a_reason():
    with patch("urllib.request.urlopen", side_effect=OSError("refused")), \
         patch.object(cov, "_load_map_data_collector", return_value=None):
        gj, via = cov._collect_geojson()
    assert gj is None and "not installed" in via


# --- a map service that is still starting, or cannot see ----------------------

def _refusal(body, code=503):
    import io
    from urllib.error import HTTPError
    return HTTPError("http://127.0.0.1:5000/api/nodes/geojson", code, "no", {}, io.BytesIO(body))


@pytest.mark.parametrize("body,words", [
    (b'{"state": "warming", "elapsed_s": 41.2}', ["still starting", "41 s", "minute"]),
    (b'{"state": "warming", "elapsed_s": null}', ["still starting", "minute"]),
    (b'{"state": "blind", "reason": "disk gone"}', ["cannot read its sources", "disk gone"]),
])
def test_a_starting_service_is_said_and_never_worked_around(body, words):
    """It answered 503, so the TUI read the radio itself: a second client beside
    the service's own (#17), and a map with a fraction of the nodes."""
    with patch("urllib.request.urlopen", side_effect=_refusal(body)), \
         patch.object(cov, "_load_map_data_collector", return_value=_ExplodingCollector):
        gj, via = cov._collect_geojson()
    assert gj is None and all(w in via for w in words), via


@pytest.mark.parametrize("body,code", [(b"<html>", 503), (b"[1]", 503), (b'{"error": "x"}', 500), (b"no", 404)])
def test_any_other_refusal_still_falls_back(body, code):
    with patch("urllib.request.urlopen", side_effect=_refusal(body, code)), \
         patch.object(cov, "_load_map_data_collector", return_value=_Collector):
        gj, via = cov._collect_geojson()
    assert gj["features"] and "in-process" in via


class _Dialog:
    def __init__(self, choice):
        self.choice, self.said = choice, []

    def menu(self, *a):
        return self.choice

    def infobox(self, *a):
        pass

    def msgbox(self, title, text):
        self.said.append((title, text))


def _run(choice, answer, tmp_path, heat=False):
    from types import SimpleNamespace
    host = _Host()
    host.ctx = SimpleNamespace(dialog=_Dialog(choice))
    host._open_in_browser = lambda url: None
    with patch.object(cov, "_collect_geojson", return_value=answer), \
         patch("utils.paths.get_real_user_home", return_value=tmp_path):
        (host._generate_heatmap if heat else host._generate_coverage_map)()
    return host.ctx.dialog.said, list(tmp_path.rglob("coverage_*.html"))


@pytest.mark.parametrize("choice", ["all", "live", "mqtt", "heat"])
def test_no_node_data_gives_the_real_reason_and_saves_nothing(choice, tmp_path):
    """'live' and 'mqtt' said 'No nodes found. Ensure meshtasticd is running.'"""
    said, files = _run(choice, (None, "the map service is still starting"), tmp_path, heat=choice == "heat")
    assert len(said) == 1 and "still starting" in said[0][1] and not files, said


_UNREAD = {"source_diagnostics": {"meshcore_public": {"reason_if_zero": "collect_timeout"},
                                  "mqtt": {"reason_if_zero": "ok"}, "meshtasticd": {"reason_if_zero": "ok"}}}


@pytest.mark.parametrize("choice,named", [("all", True), ("heat", True), ("live", False), ("mqtt", False)])
def test_the_dialog_and_the_file_name_what_was_not_read(choice, named, tmp_path):
    """Only what the chosen source needs: the public map is no gap in 'live'."""
    said, files = _run(choice, ({"features": list(LIVE_SHAPES), "properties": _UNREAD}, "test"),
                       tmp_path, heat=choice == "heat")
    assert len(files) == 1 and len(said) == 1, said
    for text in (said[0][1], files[0].read_text(encoding="utf-8")):
        assert ("MeshCore public map: not read" in text) == named


@pytest.mark.parametrize("choice,named", [("all", True), ("heat", True), ("live", True), ("mqtt", False)])
def test_no_nodes_names_the_source_that_was_not_read(choice, named, tmp_path):
    """'Ensure meshtasticd is running' was all it said beside a read that timed out."""
    props = {"source_diagnostics": {"meshtasticd": {"reason_if_zero": "collect_timeout"}}}
    said, files = _run(choice, ({"features": [], "properties": props}, "test"), tmp_path, heat=choice == "heat")
    assert len(said) == 1 and not files and "No nodes found" in said[0][1]
    assert ("Meshtastic radio here: not read" in said[0][1]) == named


def _collect_local_radio(tmp_path, present, devices, connect):
    """The two Meshtastic legs of a real collect; every transport is a stub."""
    from unittest.mock import MagicMock
    from utils.map_data_collector import MapDataCollector
    c = MapDataCollector(cache_dir=tmp_path, enable_history=False, config_dir=tmp_path)
    c._source_diagnostics["direct_radio"] = {"reason_if_zero": "ok", "yielded": 9}   # the last cycle's
    manager = MagicMock()
    manager._create_interface.side_effect = connect

    def closed():
        c._record_diagnostic("meshtasticd", attempted=0, yielded=0,
                             reason_if_zero="unreachable", notes="localhost:4403 closed")
        return []
    others = [n for n in dir(c) if n.startswith("_collect_") and callable(getattr(c, n)) and n not in (
        "_collect_locked", "_collect_direct_radio", "_collect_interface_bounded", "_collect_meshtasticd",
        "_collect_deadline_s")]
    base = "utils._map_collector_meshtastic."
    with patch.multiple(c, **{n: lambda *a, **k: [] for n in others}), \
         patch.object(c, "_collect_meshtasticd", closed), \
         patch.object(c, "_meshtasticd_present", lambda: present), \
         patch("glob.glob", lambda pattern: list(devices) if "ACM" in pattern else []), \
         patch(base + "reset_connection_manager"), \
         patch(base + "get_connection_manager", return_value=manager):
        return c._collect_locked()["properties"]


@pytest.mark.parametrize("present,devices,expected", [
    (False, [], []),                                                    # no radio on this box
    (False, ["/dev/ttyACM0"], ["Meshtastic radio here: not read"]),     # one that will not open
    (True, [], ["Meshtastic radio here: not read"]),                    # meshtasticd is down
])
def test_a_box_with_no_radio_and_a_radio_that_fails_are_told_apart(present, devices, expected, tmp_path):
    """Through the real collector: hand-made reports hid this in review r2."""
    from utils.map_source_reasons import unread_sources
    props = _collect_local_radio(tmp_path, present, devices, OSError("could not open port: busy"))
    report = {"source_diagnostics": {k: v for k, v in props["source_diagnostics"].items()
                                     if k in ("meshtasticd", "direct_radio")}}
    assert unread_sources(report) == expected, report
    assert ("direct_radio" in report["source_diagnostics"]) == (not present)


def test_a_failed_radio_is_named_in_the_live_map_too(tmp_path):
    props = {"source_diagnostics": {"meshtasticd": {"reason_if_zero": "collect_timeout"}}}
    said, _ = _run("live", ({"features": list(LIVE_SHAPES), "properties": props}, "test"), tmp_path)
    assert "Meshtastic radio here: not read" in said[0][1]
