"""MAP-OFF slice 1 — the map pages work on a LAN with no internet.

Leaflet, its plugins, D3 and Chart.js used to load from unpkg.com and
jsdelivr.net. With no WAN ``L`` was undefined, so the page script died before
a single pin — and before the "Map blind" banner — could be drawn. They are now
served by the box from ``web/vendor/``.

The browser tests run the REAL handler and the REAL page in headless chromium
with every outside name unresolvable; only the node data is a stub.
"""
import base64
import hashlib
import re
import shutil
import threading
from pathlib import Path

import pytest

from utils.map_data_service import _make_http_server
from utils.map_http_handler import MapRequestHandler

WEB = Path(__file__).resolve().parent.parent / "web"
VENDOR = WEB / "vendor"

# The sha384 values the pages pinned while they still loaded from the CDN:
# the vendored bytes are the reviewed bytes.
PINNED = {
    "leaflet-1.9.4/leaflet.css":
        "sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H",
    "leaflet-1.9.4/leaflet.js":
        "cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH",
    "leaflet.markercluster-1.5.3/MarkerCluster.css":
        "pmjIAcz2bAn0xukfxADbZIb3t8oRT9Sv0rvO+BR5Csr6Dhqq+nZs59P0pPKQJkEV",
    "leaflet.markercluster-1.5.3/MarkerCluster.Default.css":
        "wgw+aLYNQ7dlhK47ZPK7FRACiq7ROZwgFNg0m04avm4CaXS+Z9Y7nMu8yNjBKYC+",
    "leaflet.markercluster-1.5.3/leaflet.markercluster.js":
        "eXVCORTRlv4FUUgS/xmOyr66XBVraen8ATNLMESp92FKXLAMiKkerixTiBvXriZr",
    "leaflet.heat-0.2.0/leaflet-heat.js":
        "mFKkGiGvT5vo1fEyGCD3hshDdKmW3wzXW/x+fWriYJArD0R3gawT6lMvLboM22c0",
    "d3-7.8.5/d3.min.js":
        "su5kReKyYlIFrI62mbQRKXHzFobMa7BHp1cK6julLPbnYcCW9NIZKJiTODjLPeDh",
    "chart.js-4.5.1/chart.umd.min.js":
        "jb8JQMbMoBUzgWatfe6COACi2ljcDdZQ2OxczGA3bGNeWe+6DChMTBJemed7ZnvJ",
}

LIVE_PAGES = ["node_map.html", "los_visualization.html", "fleet.html", "inbox.html"]
_ASSET = re.compile(r"""<(?:script|link|img|iframe)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)

NODES = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
     "properties": {"id": nid, "name": name, "network": "meshtastic", "is_online": True}}
    for nid, name, lat, lon in (("!0ff11e01", "Offline A", 19.5, -155.9),
                                ("!0ff11e02", "Offline B", 20.8, -156.3))]}


@pytest.mark.parametrize("rel,sha", sorted(PINNED.items()))
def test_vendored_bytes_are_the_pinned_bytes(rel, sha):
    got = base64.b64encode(hashlib.sha384((VENDOR / rel).read_bytes()).digest()).decode()
    assert got == sha, rel


def test_every_vendored_library_carries_its_licence():
    dirs = [d for d in VENDOR.iterdir() if d.is_dir()]
    assert len(dirs) == 5, dirs
    for d in dirs:
        assert [f for f in d.iterdir() if "licen" in f.name.lower()], f"{d.name}: no licence file"


@pytest.mark.parametrize("page", LIVE_PAGES)
def test_live_page_loads_code_and_style_only_from_the_box(page):
    refs = _ASSET.findall((WEB / page).read_text(encoding="utf-8"))
    if page in LIVE_PAGES[:2]:
        assert refs, "the scan matched nothing — it would pass on any page"
    for ref in refs:
        assert not re.match(r"(?:https?:)?//", ref), f"{page} loads {ref} from outside"
        if not ref.startswith(("data:", "#")):
            assert (WEB / ref.lstrip("/")).is_file(), f"{page} names a missing file: {ref}"


@pytest.mark.parametrize("page,libs", [
    ("node_map.html", ["leaflet-1", "leaflet.markercluster", "leaflet.heat", "d3-"]),
    ("los_visualization.html", ["leaflet-1", "chart.js"])])
def test_page_names_every_file_of_the_libraries_it_uses(page, libs):
    html = (WEB / page).read_text(encoding="utf-8")
    for rel in PINNED:
        if rel.startswith(tuple(libs)):
            assert f'"vendor/{rel}"' in html, f"{page} lost {rel}"


@pytest.mark.parametrize("page", LIVE_PAGES)
def test_live_page_imports_no_stylesheet(page):
    assert "@import" not in (WEB / page).read_text(encoding="utf-8")


def test_stylesheet_images_are_vendored_too():
    found = 0
    for css in VENDOR.rglob("*.css"):
        for ref in re.findall(r"url\(([^)#]+)\)", css.read_text(encoding="utf-8")):
            found += 1
            assert (css.parent / ref.strip("'\"")).is_file(), f"{css.name}: {ref}"
    assert found


# --------------------------------------------------------------- real browser
# The browser is a 300 MB program: 0.7 s to start from memory, 4-5 s from an idle
# disk, over 10 s from a busy one. CI's first browser test was killed twice at
# 10 s while still starting (2026-12-27). Slow is not hung: 45 s an attempt, two
# attempts, and room for both above CI's 30 s per-test cap.
_browser_test = pytest.mark.timeout(120)


class _OfflineHandler(MapRequestHandler):
    web_dir = str(WEB)
    collector = None
    is_warming = False

    def _dispatch_get(self, path_only):
        # Pages, static files and the two stubs only: the page also polls the
        # radio, fleet and weather endpoints, and those reach live services.
        if path_only == "/api/settings":   # region chosen: no first-visit picker
            self._serve_json({"selected_region": "hawaii"})
            return
        if (path_only.startswith(("/api/", "/json/", "/mesh"))
                and path_only != "/api/nodes/geojson"
                and not path_only.startswith("/api/los/")):
            self._serve_json({"error": "not in this test"}, status=503)
            return
        super()._dispatch_get(path_only)

    def _serve_geojson(self):
        self._serve_json(NODES)

    def _serve_los(self, parts):
        pts = [{"distance_m": d, "elevation_m": 10, "los_height_m": 30,
                "fresnel_top": 40, "fresnel_bottom": 20} for d in (0, 7000, 15000)]
        self._serve_json({"distance_m": 15000, "is_clear": True, "terrain_complete": True,
                          "fresnel_clearance_pct": 90, "fspl_db": 115.0, "profile": pts})

    def log_message(self, *args):
        pass


@pytest.fixture
def box():
    srv = _make_http_server("127.0.0.1", 0)
    srv.RequestHandlerClass = _OfflineHandler
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def _dom_without_internet(url, tmp_path, budget_ms=6000):
    from tests.test_peer_radio_heard import _dump_dom
    browser = shutil.which("chromium") or shutil.which("chromium-browser")
    if not browser:
        pytest.skip("no headless chromium on this box — the page was NOT executed")
    out, err = _dump_dom(browser, url, tmp_path, attempt_timeout=45.0, extra=(
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--window-size=1280,900", f"--virtual-time-budget={budget_ms}"))
    assert "<html" in out, err[-800:]
    return out


@_browser_test
def test_map_draws_pins_with_no_internet(box, tmp_path):
    dom = _dom_without_internet(box + "/", tmp_path)
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2, \
        "no pins: the page needs the internet to draw"
    # and it says why there is no picture behind them
    m = re.search(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<', dom)
    assert m and "visible" in m.group(1) and "No background map" in m.group(2), m


def test_the_failed_tile_picture_is_transparent():
    """It was an opaque blue pixel: with no internet the whole map was blue."""
    html = (WEB / "node_map.html").read_text(encoding="utf-8")
    m = re.search(r"errorTileUrl: 'data:image/gif;base64,([^']+)'", html)
    assert m
    gif = base64.b64decode(m.group(1))
    gce = gif.index(b"\x21\xf9\x04")
    lzw = gif[gif.index(b"\x2c", gce) + 10:]
    assert gif[6:10] == b"\x01\x00\x01\x00"      # 1x1
    assert gif[gce + 3] & 1 and gif[gce + 6] == 0   # colour 0 is transparent ...
    assert lzw[:3] == b"\x02\x01\x44"             # ... and it is the one pixel drawn


@_browser_test
def test_no_background_notice_when_the_pictures_load(box, tmp_path, monkeypatch):
    """The control: same page, tiles answer — the notice must stay away."""
    html = (WEB / "node_map.html").read_text(encoding="utf-8")
    url = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
    assert html.count(url) == 1
    web = tmp_path / "web"
    shutil.copytree(WEB, web, ignore=shutil.ignore_patterns("moc_analyses", "cloud"))
    (web / "node_map.html").write_text(
        html.replace(url, "vendor/leaflet-1.9.4/images/layers.png?{z}/{y}/{x}"), encoding="utf-8")
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    dom = _dom_without_internet(box + "/", tmp_path)
    m = re.search(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<', dom)
    assert m and "visible" not in m.group(1) and not m.group(2).strip(), m and m.groups()
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2, "the page script died"


@_browser_test
def test_the_background_comes_back_by_itself(box, tmp_path, monkeypatch):
    """Every tile fails once, then answers: no pan, no reload, notice gone."""
    html = (WEB / "node_map.html").read_text(encoding="utf-8")
    url = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
    assert html.count(url) == 1
    web = tmp_path / "web"
    shutil.copytree(WEB, web, ignore=shutil.ignore_patterns("moc_analyses", "cloud"))
    (web / "node_map.html").write_text(html.replace(url, "tile-test/{z}/{y}/{x}"), encoding="utf-8")
    asked = []
    real = _OfflineHandler._dispatch_get

    def dispatch(self, *args):
        path = self.path.split("?")[0]
        if not path.startswith("/tile-test/"):
            return real(self, *args)
        first = path not in asked
        asked.append(path)
        if first:
            return self.send_error(404)
        png = (VENDOR / "leaflet-1.9.4/images/layers.png").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png)))
        self.end_headers()
        self.wfile.write(png)

    monkeypatch.setattr(_OfflineHandler, "_dispatch_get", dispatch)
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    dom = _dom_without_internet(box + "/", tmp_path, budget_ms=36000)
    assert len(asked) > len(set(asked)) > 0, "no failed tile was asked for again"
    m = re.search(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<', dom)
    assert m and "visible" not in m.group(1), m and m.groups()
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2, "the page script died"


@_browser_test
def test_a_missing_library_is_said_not_a_blank_page(box, tmp_path, monkeypatch):
    web = tmp_path / "web"
    shutil.copytree(WEB, web, ignore=shutil.ignore_patterns("moc_analyses", "cloud"))
    (web / "vendor/leaflet-1.9.4/leaflet.js").unlink()
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    dom = _dom_without_internet(box + "/", tmp_path)
    assert '<p id="map-library-missing"' in dom


def test_live_pages_allow_no_outside_script():
    csp = MapRequestHandler._CSP_POLICY
    for part in csp.split(";"):
        if part.strip().startswith(("script-src", "style-src", "default-src", "connect-src")):
            assert "http" not in part, part


@_browser_test
def test_los_page_builds_its_map_with_no_internet(box, tmp_path):
    dom = _dom_without_internet(
        box + "/los_visualization.html?latA=19.5&lonA=-155.9&latB=19.6&lonB=-155.8", tmp_path)
    assert re.search(r'<div id="rf-map"[^>]*class="[^"]*\bleaflet-container\b', dom)
    # Chart.js sets the canvas size only when it really built the chart
    assert re.search(r'<canvas id="elevationChart"[^>]*\bwidth="[1-9]', dom)
