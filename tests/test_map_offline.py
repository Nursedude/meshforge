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
import json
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
    assert len(dirs) == 6, dirs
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
    assert m and "visible" in m.group(1) and "Outline map only" in m.group(2), m


# --------------------------------------------------------------- the coastline
LAND = VENDOR / "natural-earth-5.1.2/land.json"
# Public places, two decimals, well inside or well outside a shore.
ON_LAND = {"Mauna Kea": (19.82, -155.47), "Haleakala": (20.71, -156.25), "Oahu": (21.48, -158.00),
           "Kauai": (22.05, -159.50), "Molokai": (21.13, -157.00), "Lanai": (20.82, -156.92),
           "Denver": (39.74, -104.99), "Tasmania": (-42.00, 146.60), "Iceland": (64.90, -18.50),
           "East Antarctica": (-80.00, 0.00), "Marie Byrd Land": (-80.00, -120.00),
           "near the pole": (-85.00, -150.00)}
AT_SEA = {"Alenuihaha": (20.35, -156.00), "west of Kona": (19.60, -156.80),
          "Kauai channel": (21.80, -158.80), "Atlantic": (35.00, -45.00), "Caspian": (41.80, 50.50),
          "Weddell Sea": (-72.00, -45.00)}


def _land_polygons():
    for polygon in json.loads(LAND.read_text(encoding="utf-8")):
        rings = []
        for flat in polygon:
            x = y = 0
            ring = []
            for dx, dy in zip(flat[::2], flat[1::2]):
                x, y = x + dx, y + dy
                ring.append((x / 1000, y / 1000))
            rings.append(ring)
        yield rings


def _inside(rings, lat, lon):
    odd = False
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                odd = not odd
    return odd


def test_the_coastline_file_has_land_where_land_is():
    polygons = list(_land_polygons())
    assert len(polygons) > 9000
    for rings in polygons:
        for ring in rings:
            assert len(ring) >= 3
            assert all(-180 <= x <= 180 and -90 <= y <= 90 for x, y in ring)
    for name, (lat, lon) in ON_LAND.items():
        assert any(_inside(r, lat, lon) for r in polygons), f"{name} is in the sea"
    for name, (lat, lon) in AT_SEA.items():
        assert not any(_inside(r, lat, lon) for r in polygons), f"{name} is on land"


_PROBE = """<script>
setTimeout(() => {
    const said = {};
    map.setView([20.6, -157.3], 7, { animate: false });
    setTimeout(() => {
        const alpha = (lat, lon) => {
            const c = document.querySelector('.leaflet-coastline-pane canvas');
            if (!c) return 'no canvas';
            const box = c.getBoundingClientRect(), at = map.latLngToContainerPoint([lat, lon]);
            const home = map.getContainer().getBoundingClientRect();
            const x = at.x + home.left - box.left, y = at.y + home.top - box.top;
            return c.getContext('2d').getImageData(
                x * c.width / box.width, y * c.height / box.height, 1, 1).data[3];
        };
        for (const [name, lat, lon] of POINTS) said[name] = alpha(lat, lon);
        const z = (el) => el ? Number(getComputedStyle(el).zIndex) : null;
        said.pane = z(document.querySelector('.leaflet-coastline-pane'));
        said.tiles = z(map.getPane('tilePane'));
        // a click on land must reach the map, not the outline
        const at = map.latLngToContainerPoint([19.82, -155.47]);
        said.hit = document.elementFromPoint(at.x, at.y).id;
        // a sea inside a land, and the world's next copy to the west
        map.setView([41.8, 50.5], 5, { animate: false });
        said.caspian = alpha(41.8, 50.5); said.kazakhstan = alpha(44.0, 56.0);
        map.setView([36.0, 138.5 - 360], 6, { animate: false });
        said.japan_west = alpha(36.0, 138.5 - 360);
        const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = JSON.stringify(said);
        document.body.append(el);
    }, 1500);
}, 3000);
</script></body>"""


def _web_copy(tmp_path, monkeypatch, edit=lambda html: html):
    web = tmp_path / "web"
    shutil.copytree(WEB, web, ignore=shutil.ignore_patterns("moc_analyses", "cloud"))
    page = web / "node_map.html"
    page.write_text(edit(page.read_text(encoding="utf-8")), encoding="utf-8")
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    return web


@_browser_test
def test_the_islands_are_drawn_with_no_internet(box, tmp_path, monkeypatch):
    """Reads the drawn picture itself: land has colour, sea has none."""
    points = [[n, *at] for n, at in (ON_LAND | AT_SEA).items() if -161 < at[1] < -154]
    assert len(points) == 9
    probe = _PROBE.replace("POINTS", json.dumps(points))

    def edit(html):
        assert html.count("</body>") == 1
        return html.replace("</body>", probe)

    _web_copy(tmp_path, monkeypatch, edit)
    dom = _dom_without_internet(box + "/", tmp_path, budget_ms=9000)
    m = re.search(r'<pre id="probe">([^<]*)<', dom)
    assert m, "the page script died"
    said = json.loads(m.group(1))
    for name, *_ in points:
        want_land = name in ON_LAND
        assert isinstance(said[name], int) and (said[name] > 0) == want_land, (name, said)
    assert said["pane"] < said["tiles"], "the outline would cover real pictures"
    assert said["hit"] == "map", said
    assert said["caspian"] == 0 and said["kazakhstan"] > 0 and said["japan_west"] > 0, said


_NOTICE = re.compile(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<')


@_browser_test
def test_the_notice_follows_what_is_on_screen(box, tmp_path, monkeypatch):
    """Review r1: the last error was judged while old pictures were still up;
    they went, nothing judged again, and the outline stood there unexplained."""
    probe = """<script>setTimeout(() => {
        const said = [], note = () => said.push(document.getElementById('offline-indicator').textContent);
        const picture = { src: 'x' };
        note();
        basemap.fire('tileload', { tile: picture }); note();
        basemap.fire('tileunload', { tile: picture }); note();
        const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = JSON.stringify(said); document.body.append(el);
    }, 4000);</script></body>"""
    _web_copy(tmp_path, monkeypatch, lambda html: html.replace("</body>", probe))
    dom = _dom_without_internet(box + "/", tmp_path)
    m = re.search(r'<pre id="probe">([^<]*)<', dom)
    assert m, "the page script died"
    nothing, some, nothing_again = json.loads(m.group(1))
    assert "Outline map only" in nothing and nothing_again == nothing, m.group(1)
    assert "Part of the background" in some, m.group(1)


@_browser_test
def test_a_cancelled_tile_does_not_keep_the_notice_up(box, tmp_path, monkeypatch):
    """Review r2: an animated zoom cancels waiting tiles. Leaflet says so with
    `tileabort` and never `tileunload`, so the notice stayed up for good."""
    url = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
    probe = """<script>setTimeout(() => {
        const said = [], note = () => said.push(document.getElementById('offline-indicator').textContent);
        const tile = { src: 'x' };
        note();
        basemap.fire('tileerror', { tile }); note();
        basemap.fire('tileabort', { tile }); note();
        const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = JSON.stringify(said); document.body.append(el);
    }, 4000);</script></body>"""
    _web_copy(tmp_path, monkeypatch, lambda html: html.replace(
        url, "vendor/leaflet-1.9.4/images/layers.png?{z}/{y}/{x}").replace("</body>", probe))
    dom = _dom_without_internet(box + "/", tmp_path)
    m = re.search(r'<pre id="probe">([^<]*)<', dom)
    assert m, "the page script died"
    assert json.loads(m.group(1)) == ["", "Part of the background did not load.", ""]


@_browser_test
def test_a_missing_background_script_does_not_take_the_pins(box, tmp_path, monkeypatch):
    web = _web_copy(tmp_path, monkeypatch)
    (web / "js/basemap.js").unlink()
    dom = _dom_without_internet(box + "/", tmp_path)
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2, "the page script died"


@_browser_test
def test_a_missing_coastline_script_does_not_take_the_pins(box, tmp_path, monkeypatch):
    web = _web_copy(tmp_path, monkeypatch)
    (web / "js/coastline.js").unlink()
    dom = _dom_without_internet(box + "/", tmp_path)
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2, "the page script died"
    m = _NOTICE.search(dom)
    assert m and "visible" in m.group(1) and "No background map" in m.group(2), m and m.groups()


@_browser_test
def test_a_failed_coastline_is_asked_for_again_but_not_at_once(box, tmp_path, monkeypatch):
    asked = []
    real = _OfflineHandler._dispatch_get

    def dispatch(self, *args):
        if self.path.endswith("/land.json"):
            asked.append(self.path)
            if len(asked) == 1:
                return self.send_error(503)
        return real(self, *args)

    # a jump at 5 s brings a new burst of failed tiles; look again at 15 s
    probe = """<script>setTimeout(() => map.setView([45, 10], 6, { animate: false }), 5000);
    setTimeout(() => {
        const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = document.getElementById('offline-indicator').textContent;
        document.body.append(el);
    }, 15000);</script></body>"""
    _web_copy(tmp_path, monkeypatch, lambda html: html.replace("</body>", probe))
    monkeypatch.setattr(_OfflineHandler, "_dispatch_get", dispatch)
    dom = _dom_without_internet(box + "/", tmp_path, budget_ms=70000)
    assert "No background map" in re.search(r'<pre id="probe">([^<]*)<', dom).group(1), "asked again at once"
    assert len(asked) == 2, asked
    assert "Outline map only" in _NOTICE.search(dom).group(2)


@_browser_test
def test_without_the_coastline_file_the_pins_stay_and_the_notice_is_true(box, tmp_path, monkeypatch):
    web = _web_copy(tmp_path, monkeypatch)
    (web / "vendor/natural-earth-5.1.2/land.json").unlink()
    dom = _dom_without_internet(box + "/", tmp_path)
    m = re.search(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<', dom)
    assert m and "visible" in m.group(1) and "No background map" in m.group(2), m and m.groups()
    assert len(re.findall(r'class="[^"]*\bleaflet-marker-icon\b', dom)) >= 2


@pytest.mark.parametrize("page", ["node_map.html", "los_visualization.html", "js/saved_map.js"])
def test_the_failed_tile_picture_is_transparent(page):
    """It was an opaque blue pixel: with no internet the whole map was blue."""
    html = (WEB / page).read_text(encoding="utf-8")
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
        html.replace(url, "vendor/leaflet-1.9.4/images/layers.png?{z}/{y}/{x}")
        # after the 8 s slow-uplink timer, a jump that replaces every picture
        .replace("</body>", "<script>setTimeout(() => map.setView([45, 10], 6, "
                 "{ animate: false }), 9500);"
                 "setTimeout(() => map.setView([20, -155.5], 8, { animate: false }), 11000)"
                 "</script></body>"), encoding="utf-8")
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    asked = []
    monkeypatch.setattr(_OfflineHandler, "log_message", lambda self, *a: asked.append(self.path))
    dom = _dom_without_internet(box + "/", tmp_path, budget_ms=13000)
    m = re.search(r'<div class="([^"]*)" id="offline-indicator"[^>]*>([^<]*)<', dom)
    assert m and "visible" not in m.group(1) and not m.group(2).strip(), m and m.groups()
    assert any("leaflet.js" in p for p in asked), "the log saw nothing"
    assert not any("land.json" in p for p in asked), "1.5 MB sent to a page that has its pictures"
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


# ------------------------------------------------------- the line-of-sight page
_LOS = "/los_visualization.html?latA=19.5&lonA=-155.9&latB=19.6&lonB=-155.3"
_DARK = ("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base"
         "/MapServer/tile/{z}/{y}/{x}")


def _los_said(box, tmp_path, monkeypatch, js, edit=lambda html: html, budget_ms=9000, drop=()):
    """What `js` (a function body) returns 5 s after the line-of-sight page opened."""
    web = _web_copy(tmp_path, monkeypatch)
    for rel in drop:
        (web / rel).unlink()
    page = web / "los_visualization.html"
    html = edit(page.read_text(encoding="utf-8"))
    assert html.count("</body>") == 1
    page.write_text(html.replace("</body>", """<script>setTimeout(async () => {
        const wait = (ms) => new Promise(r => setTimeout(r, ms));
        const notice = () => { const el = document.getElementById('map-notice');
            return !el ? 'NO NOTICE' : el.hidden ? '' : el.textContent; };
        let said; try { said = await (async () => {""" + js + """})(); } catch (e) { said = 'THREW ' + e; }
        const el = document.createElement('pre');
        el.id = 'probe'; el.textContent = JSON.stringify(said); document.body.append(el);
    }, 5000);</script></body>"""), encoding="utf-8")
    dom = _dom_without_internet(box + _LOS, tmp_path, budget_ms=budget_ms)
    m = re.search(r'<pre id="probe">([^<]*)<', dom)
    assert m, "the probe never ran"
    return json.loads(m.group(1))


@_browser_test
def test_los_page_says_it_shows_an_outline_and_draws_one(box, tmp_path, monkeypatch):
    said = _los_said(box, tmp_path, monkeypatch, """
        const c = document.querySelector('.leaflet-coastline-pane canvas');
        const px = c ? c.getContext('2d').getImageData(0, 0, c.width, c.height).data : [];
        let land = 0; for (let i = 3; i < px.length; i += 4) land += px[i] > 0;
        return { notice: notice(), land: land > 1000, status: document.getElementById('losStatus').textContent };""")
    assert "Outline map only" in said["notice"], said
    assert said["land"] and "Clear LOS" in said["status"], said


@_browser_test
def test_a_second_path_keeps_one_map_and_a_true_notice(box, tmp_path, monkeypatch):
    """The page built a new map for each path. The old one's notice, retry timer
    and listeners would have lived on and spoken for the new map."""
    said = _los_said(box, tmp_path, monkeypatch, """
        const marks = () => document.querySelectorAll('#rf-map path').length;
        const before = [notice(), marks()];
        document.getElementById('presetA').value = 'honolulu';
        document.getElementById('presetB').value = 'diamond_head';
        calculateFromInputs();
        await wait(2500);
        return { before, after: [notice(), marks()], maps: document.querySelectorAll('.leaflet-map-pane').length,
                 legends: document.querySelectorAll('.map-legend').length,
                 on_map: rfMap.getBounds().contains([21.2614, -157.8056]) };""")
    assert "Outline map only" in said["before"][0] and said["after"] == said["before"], said
    assert said["maps"] == 1 and said["legends"] == 1 and said["on_map"], said


@_browser_test
def test_los_page_has_no_notice_when_the_pictures_load(box, tmp_path, monkeypatch):
    def edit(html):
        assert html.count(_DARK) == 1
        return html.replace(_DARK, "vendor/leaflet-1.9.4/images/layers.png?{z}/{y}/{x}")
    said = _los_said(box, tmp_path, monkeypatch, """await wait(5000);
        return { notice: notice(), pictures: document.querySelectorAll('img.leaflet-tile-loaded').length };""",
                     edit, budget_ms=14000)
    assert said["notice"] == "" and said["pictures"] > 0, said


@_browser_test
def test_los_page_without_the_background_scripts_still_draws_the_path(box, tmp_path, monkeypatch):
    said = _los_said(box, tmp_path, monkeypatch, """return {
        path: document.querySelectorAll('#rf-map path').length,
        notice: document.getElementById('notice').textContent };""",
                     drop=("js/basemap.js", "js/coastline.js"))
    assert said["path"] >= 3 and said["notice"] == "", said


@_browser_test
def test_los_page_gives_no_verdict_when_the_terrain_does_not_answer(box, tmp_path, monkeypatch):
    """Ground nobody measured is not flat ground: MeshAnchor's page asked an
    outside site, and with no internet gave a verdict over 0 m everywhere."""
    monkeypatch.setattr(_OfflineHandler, "_serve_los",
                        lambda self, parts: self._serve_json({"error": "no terrain"}, status=503))
    said = _los_said(box, tmp_path, monkeypatch, """return {
        status: document.getElementById('losStatus').textContent,
        shown: document.getElementById('content').style.display,
        notice: (document.getElementById('notice') || {}).textContent };""")
    assert said["status"] == "--" and said["shown"] == "none", said
    assert "Could not render this path" in said["notice"], said


def test_los_page_asks_no_outside_site_for_data():
    html = (WEB / "los_visualization.html").read_text(encoding="utf-8")
    outside = set(re.findall(r"""['"`](https?://[^/'"`]+)""", html))
    assert outside == {"https://server.arcgisonline.com"}
