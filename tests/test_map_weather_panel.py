"""The map's weather panel says what NOAA sent, and says so when it sent nothing."""
import html
import json
import re
import urllib.request
from unittest.mock import patch

import pytest

from commands import propagation
from commands.base import CommandResult
from tests.test_map_offline import _OfflineHandler, _browser_test, _dom_without_internet, _web_copy, box  # noqa: F401


def _served(**weather):
    """What the real handler answers for this NOAA result."""
    sent = []

    class _Handler(_OfflineHandler):
        def __init__(self):
            self._serve_json = lambda data, **_k: sent.append(data)
    d = {"solar_flux": 102.0, "k_index": 2, "a_index": 5, "xray_class": "B3.4", "geomag_storm": "Quiet",
         "band_conditions": {"40m": "Good", "20m": "Fair", "10m": "Very Poor"}, **weather}
    bands = CommandResult.ok("", data={"bands": d["band_conditions"]}) if d["band_conditions"] \
        else CommandResult.fail("UNKNOWN")
    with patch.object(propagation, "get_space_weather", return_value=CommandResult.ok("", data=d)), \
            patch.object(propagation, "get_band_conditions", return_value=bands):
        _Handler()._fetch_and_serve_weather(_Handler, 1.0)
    return sent[0]


NO_KP = {"k_index": None, "geomag_storm": "UNKNOWN (Kp not reported)", "band_conditions": {}}


@pytest.mark.parametrize("kp, impact", [(None, "unknown"), (0, "nominal"), (2, "nominal"), (5, "degraded")])
def test_no_kp_reading_is_not_called_favorable(kp, impact):
    d = _served(k_index=kp)
    assert d["mesh_impact"] == impact
    assert ("favorable" in d["mesh_impact_note"]) is (impact == "nominal")


def test_no_solar_flux_reading_is_not_called_favorable():
    d = _served(solar_flux=None)
    assert d["mesh_impact"] == "unknown" and "solar flux" in d["mesh_impact_note"]
    assert _served(solar_flux=None, k_index=6)["mesh_impact"] == "degraded"


def _panel(url, tmp_path, monkeypatch, answer):
    real = _OfflineHandler._dispatch_get

    def get(self, path):
        if path == "/api/weather":
            self._serve_json(answer)
        else:
            real(self, path)
    monkeypatch.setattr(_OfflineHandler, "_dispatch_get", get)
    return _dom_without_internet(url + "/", tmp_path)


def _color(dom, what):
    m = re.search(r'style="color: ([^;"]+);?[^"]*"[^>]*>' + re.escape(what), dom)
    return m and m.group(1).strip()


@_browser_test
def test_a_good_band_is_not_red(box, tmp_path, monkeypatch):  # noqa: F811
    dom = _panel(box, tmp_path, monkeypatch, _served())
    seen = [_color(dom, w) for w in ("40m: Good", "20m: Fair", "10m: Very Poor")]
    assert None not in seen and len(set(seen)) == 3, seen


@_browser_test
def test_without_kp_the_panel_says_what_is_missing(box, tmp_path, monkeypatch):  # noqa: F811
    dom = _panel(box, tmp_path, monkeypatch, _served(**NO_KP))
    grid = re.search(r'id="wx-band-grid"[^>]*>([^<]*)<', dom)
    assert grid and "needs solar flux and Kp" in grid.group(1), grid
    assert re.search(r'id="wx-bands"[^>]*display: block', dom)
    assert "did not report Kp" in dom and "favorable for mesh" not in dom


LATER = {
    "no Kp": (200, lambda: _served(**NO_KP), {"wx-kp", "wx-geomag"}),
    "only Kp": (200, lambda: _served(solar_flux=None, a_index=None, xray_class=None, band_conditions={}),
                {"wx-sfi", "wx-a", "wx-xray"}),
    "NOAA failed": (200, lambda: {"error": "NOAA is away", "mesh_impact": "unknown"}, None),
    "service failed": (503, lambda: {"error": "x"}, None),
}


@_browser_test
def test_a_refresh_never_leaves_an_old_reading_on_screen(box, tmp_path, monkeypatch):  # noqa: F811
    """One page, a good answer, then each worse one in turn, read after each."""
    good = _served(updated="2026-12-28T10:00:00")
    answers = []
    for status, make, _gone in LATER.values():
        answers += [(200, good), (status, make())]
    real, asked = _OfflineHandler._dispatch_get, []

    def get(self, path):
        if path in ("", "/"):   # a browser that had to be started twice begins again
            asked.clear()
        if path != "/api/weather":
            return real(self, path)
        asked.append(1)
        status, body = answers[min(len(asked) - 2, len(answers) - 1)] if len(asked) > 1 else (200, good)
        self._serve_json(body, status=status)
    monkeypatch.setattr(_OfflineHandler, "_dispatch_get", get)
    _web_copy(tmp_path, monkeypatch, lambda page: page.replace("</body>", """<script>
setTimeout(async () => {
    const said = [];
    for (let i = 0; i < %d; i++) {
        await refreshWeather();
        const now = {};
        for (const el of document.querySelectorAll('#weather-body [id^=wx-]')) now[el.id] = el.textContent.trim();
        said.push(now);
    }
    const pre = document.createElement('pre');
    pre.id = 'probe'; pre.textContent = JSON.stringify(said);
    document.body.appendChild(pre);
}, 1500);
</script></body>""" % len(answers)))
    for _ in range(3):     # what a first, killed browser would have used up
        with urllib.request.urlopen(box + "/api/weather", timeout=10) as r:
            r.read()
    dom = _dom_without_internet(box + "/", tmp_path)
    said = json.loads(html.unescape(re.search(r'<pre id="probe">([^<]*)<', dom).group(1)))
    assert len(said) == len(answers)
    for (name, (_s, _m, gone)), before, after in zip(LATER.items(), said[::2], said[1::2]):
        assert before["wx-kp"] == "2" and before["wx-sfi"] == "102", (name, before)
        cells = {"wx-sfi", "wx-kp", "wx-a", "wx-xray", "wx-geomag"} if gone is None else gone
        for c in cells:
            assert after[c] == "--" or after[c].startswith("UNKNOWN"), (name, c, after)
        assert after["wx-mesh-impact"] == "Unknown", (name, after)
        assert "unavailable" in after["wx-band-grid"] and "Good" not in after["wx-band-grid"], (name, after)
        assert "favorable" not in after["wx-note"], (name, after)
        if gone is None:
            assert "No space weather" in after["wx-note"] and not after["wx-updated"], (name, after)
