"""MAP-OFF slice 3: the maps the app saves to a file open with no internet.

Coverage map, heatmap, tactical map, topology and traffic paths each loaded
their libraries from outside, so with no internet all five were blank. The
background was wrong even WITH internet: OpenStreetMap answers a page opened
from a file with an "Access blocked" picture and HTTP 200 (seen 2026-12-27).

The browser tests open the REAL file in headless chromium with every outside
name unresolvable. Names in the data carry markup, as a node's name can.
"""
import json
import re
import shutil
from pathlib import Path

import pytest

from tests.test_map_offline import _browser_test

# Harmless on purpose: it would only set the page's title.
EVIL = "</script><img src=x onerror=\"document.title='PWNED'\"><b>bold</b>`${1}"


def _coverage(tmp_path):
    from utils.coverage_map import CoverageMapGenerator, MapNode
    g = CoverageMapGenerator()
    g.add_nodes([
        MapNode(id="!a", name=EVIL, latitude=19.8, longitude=-155.5, is_online=True,
                role=EVIL, hardware=EVIL, snr=float("nan"), rssi=-90, battery=101),
        MapNode(id="!b", name="Gate", latitude=20.7, longitude=-156.2, is_online=True, is_gateway=True),
        MapNode(id="!c", name="Old", latitude=21.4, longitude=-158.0)])
    g.add_link_with_quality("!a", "!b", snr=7.5, rssi=-80)
    return g, g.generate(str(tmp_path / "coverage.html"))


def _heatmap(tmp_path):
    g, _ = _coverage(tmp_path)
    return g, g.generate_heatmap(str(tmp_path / "heat.html"))


def _tactical(tmp_path):
    from tactical.models import CheckIn, ZoneMarking
    from tactical.tactical_map import generate_tactical_map
    zones = [ZoneMarking(EVIL, "hazard", 19.7, -155.1, radius_m=500),
             ZoneMarking("Area", "safe", vertices=[(19.6, -155.2), (19.7, -155.2), (19.7, -155.3)]),
             ZoneMarking("Dot", "", 19.65, -155.0)]
    checkins = [CheckIn(callsign=EVIL, latitude=19.72, longitude=-155.08, status="ok"),
                CheckIn(callsign="NOFIX")]
    return None, generate_tactical_map(
        zones, checkins, [{"lat": 19.71, "lon": -155.09, "type": "rally", "name": EVIL}],
        tmp_path / "tactical.html")


def _topology(tmp_path):
    from utils.topology_visualizer import TopologyVisualizer
    v = TopologyVisualizer()
    v.add_node("local", "Local")
    v.add_node("!a", EVIL, node_type="router", services=[EVIL])
    v.add_edge("local", "!a", hops=None, snr=3.0, interface=EVIL)
    v.add_event("NEW", node_id="<b>x</b>")
    return v, v.generate(str(tmp_path / "topology.html"), title=EVIL)


def _paths(tmp_path):
    from monitoring.path_visualizer import HopInfo, HopState, PathVisualizer
    v = PathVisualizer()
    v.add_path_trace("p1", [
        HopInfo(0, "a", EVIL, HopState.RECEIVED, snr=9.0, rssi=-80),
        HopInfo(1, "b", "Relay", HopState.RELAYED, snr=4.0, rssi=-95, latency_ms=100),
        HopInfo(2, "c", EVIL, HopState.DELIVERED, snr=-2.0, rssi=-101, latency_ms=90)])
    return v, v.generate(str(tmp_path / "paths.html"), title=EVIL)


WRITERS = {"coverage": _coverage, "heatmap": _heatmap, "tactical": _tactical,
           "topology": _topology, "paths": _paths}


def _open(path, tmp_path, script="", budget_ms=6000, edit=lambda html: html):
    """The page's DOM after it ran, opened from disk with no outside name."""
    from tests.test_peer_radio_heard import _dump_dom
    browser = shutil.which("chromium") or shutil.which("chromium-browser")
    if not browser:
        pytest.skip("no headless chromium on this box — the page was NOT executed")
    page = Path(path)
    html = edit(page.read_text(encoding="utf-8"))
    # Headless chromium drew no frame at all in 3 of 24 fresh starts (measured
    # 2026-12-27), and the graphs and canvases wait for one: use a timer instead.
    # The page's own policy (rightly) refuses scripts it does not know: let ours in.
    assert html.count("script-src ") == 1 and html.count("</body>") == 1 and html.count("<title>") == 1
    html = html.replace("script-src ", "script-src 'nonce-probe' ").replace(
        "<title>", '<script nonce="probe">window.requestAnimationFrame = f =>'
        " setTimeout(() => f(performance.now()), 16);"
        " window.cancelAnimationFrame = clearTimeout;</script><title>").replace(
        "</body>", f'<script nonce="probe">{script}</script></body>')
    page = tmp_path / "opened.html"
    page.write_text(html, encoding="utf-8")
    out, err = _dump_dom(browser, page.as_uri(), tmp_path, attempt_timeout=45.0, extra=(
        "--host-resolver-rules=MAP * ~NOTFOUND",
        "--window-size=1280,900", f"--virtual-time-budget={budget_ms}"))
    assert "<html" in out, err[-800:]
    return out


def _probe(js, after_ms=4000):
    """Runs `js` (which returns a value) late, and leaves its answer in the DOM."""
    return ("setTimeout(() => { let said; try { said = (() => {" + js + "})(); }"
            " catch (e) { said = 'THREW ' + e; }"
            " const el = document.createElement('pre'); el.id = 'probe';"
            f" el.textContent = JSON.stringify(said); document.body.append(el); }}, {after_ms});")


def _said(dom):
    m = re.search(r'<pre id="probe">([^<]*)</pre>', dom)
    assert m, "the probe never ran"
    import html
    return json.loads(html.unescape(m.group(1)))


def _rehash(html):
    """The test changed the page's own script (the last one), so its hash changed."""
    import base64
    import hashlib
    code = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
    sha = base64.b64encode(hashlib.sha256(code.encode()).digest()).decode()
    return html.replace("script-src ", f"script-src 'sha256-{sha}' ")


# --------------------------------------------------------------- every page
@pytest.mark.parametrize("kind", WRITERS)
def test_a_saved_page_loads_nothing_from_outside(kind, tmp_path):
    html = Path(WRITERS[kind](tmp_path)[1]).read_text(encoding="utf-8")
    ours = re.sub(r"<script[^>]*>.*?</script>|<style>.*?</style>|<!--.*?-->", "", html, flags=re.S)
    assert not re.findall(r"<[a-zA-Z][^>]*\s(?:src|href)\s*=", ours), ours[:2000]
    policy = re.search(r'Content-Security-Policy" content="([^"]*)"', html).group(1)
    for part in (p.strip() for p in policy.split(";")):
        if part.startswith("img-src"):
            assert part == "img-src data: https://server.arcgisonline.com"
        else:
            assert "http" not in part and "unsafe-eval" not in part, part
    script = next(p for p in policy.split(";") if "script-src" in p)
    assert "unsafe-inline" not in script and script.count("'sha256-") >= 2
    assert "Copyright" in html.split("-->")[0], "the libraries' licences stay behind"
    assert "openstreetmap.org/{z}" not in html, "it answers a file with 'Access blocked'"


@_browser_test
@pytest.mark.parametrize("kind,drawn", [
    ("coverage", r'class="[^"]*\bleaflet-overlay-pane\b[^"]*"[^>]*><canvas'),
    ("heatmap", r'<canvas class="[^"]*\bleaflet-heatmap-layer\b'),
    ("tactical", r'class="[^"]*\bleaflet-overlay-pane\b[^"]*"[^>]*><canvas'),
    ("topology", r'<circle class="node"[^>]*\bcx="\d'),
    ("paths", r'<line class="path-line[^>]*\bx1="\d'),
])
def test_a_saved_page_opens_with_no_internet(kind, drawn, tmp_path):
    dom = _open(WRITERS[kind](tmp_path)[1], tmp_path)
    assert re.search(drawn, dom), "blank: the page needs the internet"
    assert "<title>PWNED" not in dom and 'src="x"' not in dom, "a node's name ran as HTML"
    if "topology" in kind or "paths" in kind:
        assert 'id="notice"' not in dom          # no background there
    else:
        m = re.search(r'<div id="notice"([^>]*)>([^<]*)<', dom)
        assert m and "hidden" not in m.group(1) and "Outline map only" in m.group(2), m


@_browser_test
@pytest.mark.parametrize("kind,js", [
    ("topology", "document.getElementById('btn-labels').click();"
                 " return getComputedStyle(document.querySelector('.node-label')).display === 'none';"),
    ("paths", "document.getElementById('anim-btn').click();"
              " return document.getElementById('anim-btn').innerText.includes('Stop')"
              " && document.querySelectorAll('.hop-detail').length === 2;"),
])
def test_the_buttons_work_under_the_pages_own_policy(kind, js, tmp_path):
    assert _said(_open(WRITERS[kind](tmp_path)[1], tmp_path, _probe(js))) is True


@_browser_test
def test_topology_shows_hostile_names_as_text(tmp_path):
    """The policy alone would stop a script; the markup must not go in either."""
    js = """
    const tip = document.getElementById('tooltip'), said = [];
    for (const el of document.querySelectorAll('circle.node, line.link')) {
        el.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
        said.push(tip.innerText);
        if (tip.querySelector('img, b, script')) return 'markup in the tooltip';
    }
    if (document.querySelector('#events b')) return 'markup in the events';
    return said.join(' ').split('PWNED').length - 1;"""
    # the name and the service of one node, the interface of the link
    assert _said(_open(_topology(tmp_path)[1], tmp_path, _probe(js))) == 3


@_browser_test
def test_a_path_is_selected_before_the_graph_has_moved(tmp_path):
    """Seen on a loaded box: the first tick came after the 1 s auto-select,
    the lines had no data yet, and the hop details never showed."""
    def edit(html):
        old = "simulation.on('tick',"
        assert html.count(old) == 1
        return _rehash(html.replace(old, "simulation.stop().on('tick',"))
    dom = _open(_paths(tmp_path)[1], tmp_path, edit=edit)
    assert dom.count('class="hop-detail"') == 2


# --------------------------------------------------------------- the map page
_PIXEL = """
const canvas = (pane) => document.querySelector(`.leaflet-${pane}-pane canvas`);
const at = (pane, lat, lon) => {
    const c = canvas(pane), box = c.getBoundingClientRect(), p = window.savedMap.latLngToContainerPoint([lat, lon]);
    return [...c.getContext('2d').getImageData((p.x - box.left) * c.width / box.width,
                                               (p.y - box.top) * c.height / box.height, 1, 1).data];
};
"""


def _show_map(html):
    """Hand the probe the page's own map; the page itself keeps it private."""
    old = "const map = L.map('map',"
    assert html.count(old) == 1
    html = html.replace(old, "const map = window.savedMap = L.map('map',")
    return _rehash(html)


@_browser_test
def test_the_coverage_map_shows_nodes_land_and_a_card(tmp_path):
    js = _PIXEL + """
    const map = window.savedMap, said = {};
    said.online = at('overlay', 19.8, -155.5); said.gateway = at('overlay', 20.7, -156.2);
    said.offline = at('overlay', 21.4, -158.0); said.nothing = at('overlay', 20.35, -157.0)[3];
    said.link = at('overlay', 20.25, -155.85)[3];
    said.land = at('coastline', 19.6, -155.5)[3]; said.sea = at('coastline', 20.35, -157.0)[3];
    const p = map.latLngToContainerPoint([19.8, -155.5]), box = map.getContainer().getBoundingClientRect();
    for (const type of ['mousemove', 'mousedown', 'mouseup', 'click']) {
        canvas('overlay').dispatchEvent(new MouseEvent(type, { bubbles: true, view: window,
            clientX: p.x + box.left, clientY: p.y + box.top }));
    }
    const card = document.querySelector('.leaflet-popup-content');
    said.card = card && card.innerText; said.html = card && card.querySelectorAll('img, b, script').length;
    said.face = card && card.querySelectorAll('.face svg').length;
    return said;"""
    _, path = _coverage(tmp_path)
    said = _said(_open(path, tmp_path, _probe(js), edit=_show_map))
    assert isinstance(said, dict), said
    assert said["online"] == [0, 128, 0, 255] or said["online"][1] > 100 > said["online"][0], said
    assert said["gateway"][0] > 90 and said["gateway"][2] > 90 > said["gateway"][1], said
    assert len(set(said["offline"][:3])) == 1 and said["offline"][3] > 200, said
    assert said["nothing"] == 0 and said["link"] > 0, said
    assert said["land"] > 0 and said["sea"] == 0, said
    assert said["html"] == 0 and said["face"] == 1, said
    for words in ("PWNED", "Powered or full", "RSSI", "-90 dBm", "19.800000, -155.500000"):
        assert words in said["card"], said["card"]


@_browser_test
def test_no_notice_when_the_pictures_load_and_each_background_answers_for_itself(tmp_path):
    """The control, and the switch: Street loads, Satellite does not."""
    blank = tmp_path / "tile.svg"
    blank.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256">'
                     '<rect width="256" height="256" fill="#abc"/></svg>')

    def edit(html):
        old = "L.tileLayer(`${ESRI}${service}/MapServer/tile/{z}/{y}/{x}`"
        assert html.count(old) == 1
        html = html.replace(old, "L.tileLayer(service === 'World_Imagery' ? 'https://nowhere.invalid/{z}/{x}/{y}'"
                                 f" : '{blank.as_uri()}?{{z}}/{{x}}/{{y}}'")
        return _show_map(html.replace("img-src data:", "img-src file: data:"))

    js = """
    const words = () => { const n = document.getElementById('notice'); return n.hidden ? '' : n.textContent; };
    const pick = (name) => [...document.querySelectorAll('.leaflet-control-layers-base label')]
        .find(l => l.innerText.trim() === name).querySelector('input').click();
    window.log = [words()];
    pick('Satellite');
    setTimeout(() => { window.log.push(words()); pick('Street'); }, 1500);
    setTimeout(() => { window.log.push(words()); const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = JSON.stringify(window.log); document.body.append(el); }, 3500);"""
    _, path = _coverage(tmp_path)
    said = _said(_open(path, tmp_path, "setTimeout(() => {" + js + "}, 3000);", budget_ms=9000, edit=edit))
    assert said[0] == "" and said[2] == "" and "Outline map only" in said[1], said


@_browser_test
def test_an_empty_map_still_opens(tmp_path):
    from utils.coverage_map import CoverageMapGenerator
    dom = _open(CoverageMapGenerator().generate(str(tmp_path / "none.html")), tmp_path)
    assert "leaflet-container" in dom and "Total: 0 nodes" in dom


def _data(path):
    html = Path(path).read_text(encoding="utf-8")
    return json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S).group(1))


def test_a_node_without_a_position_is_counted_not_drawn(tmp_path):
    from utils.coverage_map import CoverageMapGenerator
    g = CoverageMapGenerator()
    g.add_nodes_from_geojson({"features": [
        {"geometry": None, "properties": {"id": "!1", "name": "no geometry"}},
        {"geometry": {"type": "Point", "coordinates": [0, 0]}, "properties": {"id": "!2"}},
        {"geometry": {"type": "Point", "coordinates": [float("nan"), 20]}, "properties": {"id": "!3"}},
        {"geometry": {"type": "Point", "coordinates": [-155, 0.0]}, "properties": {"id": "!4"}}]})
    path = g.generate(str(tmp_path / "m.html"))
    dots = [s for group in _data(path)["groups"] for s in group["shapes"]]
    assert [s["at"] for s in dots] == [[0.0, -155]]        # on the equator is a real place
    text = Path(path).read_text(encoding="utf-8")
    assert "Total: 4 nodes" in text and "Mapped: 1<" in text
    assert "Mapped: 1 of 4" in Path(g.generate_heatmap(str(tmp_path / "h.html"))).read_text(encoding="utf-8")


def test_every_node_is_drawn_at_its_own_place_whatever_its_id(tmp_path):
    """Review r1: positions were looked up by id, so nodes from a file with no
    ids were all drawn at the last one's place."""
    from utils.coverage_map import CoverageMapGenerator
    g = CoverageMapGenerator()
    places = [[19.7, -155.1], [21.3, -157.8], [22.0, -159.5], [20.8, -156.3]]
    g.add_nodes_from_geojson({"features": [
        {"geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": {"is_online": True, **props}}
        for (lat, lon), props in zip(places, ({}, {}, {"id": "!a"}, {"id": ["odd"]}))]})
    shapes = [s for group in _data(g.generate(str(tmp_path / "m.html")))["groups"] for s in group["shapes"]]
    for kind in ("dot", "circle"):
        assert [s["at"] for s in shapes if s["kind"] == kind] == places


def test_a_reading_that_is_not_a_number_is_not_shown_as_one():
    from utils.coverage_map import CoverageMapGenerator, MapNode
    card = CoverageMapGenerator._card(MapNode(
        id="!a", name="a", latitude=1.0, longitude=2.0,
        snr=float("nan"), rssi=float("inf"), altitude=float("nan")))
    assert not {"SNR", "RSSI", "Altitude"} & {label for label, _ in card["rows"]}


def test_the_tactical_map_says_what_it_could_not_draw(tmp_path):
    _, path = _tactical(tmp_path)
    text = Path(path).read_text(encoding="utf-8")
    assert "Check-ins: 1<" in text and "Not drawn, no position: 1" in text
    kinds = [s["kind"] for g in _data(path)["groups"] for s in g["shapes"]]
    assert sorted(kinds) == ["area", "circle", "dot", "dot", "dot"]


def test_a_node_costs_little_enough_for_fifty_thousand(tmp_path):
    """The map service here holds 49,942 nodes; a node cost folium about 8.5 KB."""
    from utils.coverage_map import CoverageMapGenerator, MapNode
    g = CoverageMapGenerator()
    g.add_nodes([MapNode(id=f"{i:064x}", name=f"Node {i}", latitude=20 + i / 1e4, longitude=-155.0,
                         network="meshcore", last_seen="2026-12-27T18:00:00") for i in range(5000)])
    size = Path(g.generate(str(tmp_path / "big.html"))).stat().st_size
    empty = Path(CoverageMapGenerator().generate(str(tmp_path / "empty.html"))).stat().st_size
    assert (size - empty) / 5000 < 600


def test_a_missing_library_is_an_error_not_a_blank_file(tmp_path, monkeypatch):
    import utils.saved_page as sp
    monkeypatch.setattr(sp, "WEB", tmp_path)
    with pytest.raises(OSError):
        _coverage(tmp_path)
    assert not (tmp_path / "coverage.html").exists()


def test_sample_paths_say_so_in_the_file_itself(tmp_path, monkeypatch):
    """The file outlives the dialog that said the hops were invented."""
    from unittest.mock import MagicMock
    from launcher_tui.handlers.traffic_inspector import TrafficInspectorHandler
    monkeypatch.setattr("monitoring.path_visualizer.get_real_user_home", lambda: tmp_path)
    monkeypatch.setenv("SSH_TTY", "x")
    h = TrafficInspectorHandler()
    h.ctx = MagicMock()
    monkeypatch.setattr(h, "_get_inspector", lambda: MagicMock(get_packets=lambda limit: []))
    h._path_html_view()
    (page,) = tmp_path.rglob("path_visualization.html")
    assert "<title>SAMPLE DATA, not real traffic</title>" in page.read_text(encoding="utf-8")


def _diag(**reasons):
    return {"source_diagnostics": {k: {"reason_if_zero": v, "yielded": 0} for k, v in reasons.items()}}


def _peers(*last_syncs, peers=None):
    return {"federation": {"enabled": True, "peers": peers or [f"p{i}" for i in range(len(last_syncs))],
                           "peer_status": [{"hostname": f"p{i}", "last_sync": t} for i, t in enumerate(last_syncs)]}}


GAP_CASES = [
    # all read, off by design, or a helper that never reports: nothing to say
    (_diag(meshtasticd="ok", mqtt="no_data", aredn="not_configured", aredn_worldmap="source_disabled",
           rns_direct="deferred_to_gateway", node_tracker=None, unified_tracker="unreachable"), []),
    (_diag(meshcore_public="collect_timeout"), ["MeshCore public map: not read"]),
    (_diag(meshcore_public="stale_cached"), ["MeshCore public map: not fresh, an older list"]),
    (_diag(**{"<b>x</b>": "unreachable"}), ["<b>x</b>: not read"]),
    (_diag(mqtt="a reason nobody knows"), ["MQTT: not known if it was read"]),
    # the USB radio stands in for a meshtasticd that is not there ...
    (_diag(meshtasticd="unreachable", direct_radio="ok"), []),
    # ... and its own answer is an old one once meshtasticd is read
    (_diag(meshtasticd="ok", direct_radio="unreachable"), []),
    (_diag(meshtasticd="unreachable", direct_radio="unreachable"), ["Meshtastic radio here: not read"]),
    # no meshtasticd installed and no USB radio: this box has no radio to read (review r1)
    ({"source_diagnostics": {"meshtasticd": {"reason_if_zero": "unreachable", "notes": "localhost:4403 closed"},
                             "direct_radio": {"reason_if_zero": "not_configured", "yielded": 0}}}, []),
    # a USB radio that would not open leaves no reason: not the same (review r2)
    ({"source_diagnostics": {"meshtasticd": {"reason_if_zero": "unreachable", "notes": "localhost:4403 closed"},
                             "direct_radio": {"reason_if_zero": None, "yielded": 0}}},
     ["Meshtastic radio here: not read"]),
    # ... but one on another host that does not answer is a gap
    ({"source_diagnostics": {"meshtasticd": {"reason_if_zero": "unreachable", "notes": "radio.example:4403 closed"},
                             "direct_radio": {"reason_if_zero": "not_configured", "yielded": 0}}},
     ["Meshtastic radio here: not read"]),
    ({"source_diagnostics": {"aredn": {"reason_if_zero": "neighbors_unread", "yielded": 4}}},
     ["AREDN nodes here: only partly read"]),
    # other boxes: asked but silent, and not asked at all yet
    (_peers(1.0, 2.0), []),
    (_peers(1.0, None, None), ["Other boxes: 2 of 3 not read"]),
    (_peers(peers=["a", "b"]), ["Other boxes: 2 of 2 not read"]),
    ({"federation": {"enabled": False, "peers": ["a"]}}, []),
    ({"source_diagnostics": ["odd"], "federation": "odd"}, []),
    # a node file can hold anything; it must still load
    ({"federation": {"enabled": True, "peers": 5, "peer_status": 7}}, []),
    ({"source_diagnostics": {"mqtt": {"reason_if_zero": ["x"], "yielded": "x"}, 5: {"reason_if_zero": "unreachable"}}},
     ["5: not read", "MQTT: not known if it was read"]),
]


# ------------------------------------------- a map saved before all was read
def _saved(tmp_path, properties):
    from utils.coverage_map import CoverageMapGenerator
    g = CoverageMapGenerator()
    g.add_nodes_from_geojson({"properties": properties, "features": [
        {"geometry": {"type": "Point", "coordinates": [-155.1, 19.7]}, "properties": {"id": "!a"}}]})
    return g, [Path(p).read_text(encoding="utf-8") for p in (
        g.generate(str(tmp_path / "m.html")), g.generate_heatmap(str(tmp_path / "h.html")))]


_GAP_HEAD = "Not everything was read when this was saved"


@pytest.mark.parametrize("properties,expected", GAP_CASES)
def test_a_saved_map_names_what_was_not_read_yet(properties, expected, tmp_path):
    """A map saved while the service was still collecting held 310 of 49,909
    nodes and looked finished (2026-12-27)."""
    import html
    g, pages = _saved(tmp_path, properties)
    assert g.unread == expected
    for page in pages:
        text = html.unescape(page)
        assert (_GAP_HEAD in text) == bool(expected)
        assert all(line in text for line in expected)
        assert "<b>x</b>" not in page


def test_a_node_file_with_no_report_claims_nothing(tmp_path):
    from utils.coverage_map import CoverageMapGenerator
    for odd in ({}, {"properties": None}, {"properties": []}, {"properties": "x"}):
        g = CoverageMapGenerator()
        g.add_nodes_from_geojson({"features": [], **odd})
        assert g.unread == []
