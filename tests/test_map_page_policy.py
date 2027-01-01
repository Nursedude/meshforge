"""Every HTML answer of the map carries the page policy (CSP), whatever the route.

It was sent route by route, so a page opened with a query (the line-of-sight
page always is), a folder listing and an error page went out without one
(found on the live map 2026-12-28). MeshAnchor's twin: tests/test_map_csp.py.
"""
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_map_offline import _OfflineHandler  # noqa: E402
from utils.map_data_service import _make_http_server  # noqa: E402

HTML = ["/", "/index.html", "/node_map.html", "/node_map.html?x=1", "/los_visualization.html",
        "/los_visualization.html?latA=19.5&lonA=-155.9&latB=19.6&lonB=-155.8",
        "/fleet", "/fleet.html?x=1", "/monitor", "/monitor.html", "/inbox", "/login", "/js/", "/no-such-page.html",
        "/no-such-file"]


@pytest.fixture(scope="module")
def box():
    srv = _make_http_server("127.0.0.1", 0)
    srv.RequestHandlerClass = _OfflineHandler
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def _headers(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


@pytest.mark.parametrize("path", HTML)
def test_every_html_answer_carries_one_policy(box, path):
    status, headers = _headers(box + path)
    assert headers.get_content_type() == "text/html", (status, path)
    got = headers.get_all("Content-Security-Policy") or []
    assert len(got) == 1, f"{path}: {len(got)} policies"
    d = dict(p.strip().split(" ", 1) for p in got[0].split(";") if p.strip())
    for name in ("script-src", "style-src", "default-src", "connect-src"):
        assert "http" not in d[name] and "*" not in d[name], (path, name, d[name])
    assert d["frame-ancestors"] == "'none'"
    assert headers.get_all("X-Content-Type-Options") == ["nosniff"]
    assert headers.get_all("X-Frame-Options") == ["DENY"]


@pytest.mark.parametrize("path", ["/sw-tiles.js", "/js/basemap.js", "/api/nodes/geojson"])
def test_an_answer_that_is_not_a_page_has_none(box, path):
    """A policy on sw-tiles.js would govern the worker and stop its tile fetches."""
    status, headers = _headers(box + path)
    assert status == 200 and headers.get("Content-Security-Policy") is None


def test_a_page_with_a_query_is_not_kept_by_the_browser(box):
    assert "no-store" in _headers(box + HTML[5])[1].get("Cache-Control", "")
