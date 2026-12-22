"""The map says how old a battery reading is (operator's Heltec V4, 2026-12-21).

It showed "22%" beside "Online" for a node whose last telemetry was over a week
old, and "100%" for nodes that report 101, Meshtastic's "external power". That Heltec sent 101 at 4.202 V UNPLUGGED: a board
with no USB sense calls anything above 4.2 V powered (firmware Power.cpp).
"""
import json
from types import SimpleNamespace

import pytest

from tests.test_peer_radio_heard import _HTML, _js_engine, _js_fn, _run_page_js
from utils import _map_battery_age as mba


def dm(level=80, uptime=100, **k):
    return {"batteryLevel": level, "uptimeSeconds": uptime, "voltage": 4.0, **k}


class TestAge:
    def look(self, t, metrics, at, node="!a", radio=None):
        props = {"id": node}
        t.stamp(props, metrics, radio, at)
        return props.get("battery_report")

    def test_first_sight_is_only_a_lower_bound(self):
        t = mba.BatteryAge()
        assert self.look(t, dm(), 1000) == {"battery": 80, "age_s": 0, "exact": False}
        assert self.look(t, dm(), 1060) == {"battery": 80, "age_s": 60, "exact": False}

    def test_a_new_report_with_the_same_percent_is_new(self):
        t = mba.BatteryAge(); self.look(t, dm(uptime=100), 1000)
        self.look(t, dm(uptime=100), 1300)
        # it came after 1300: dated there, so never called fresher than it is
        assert self.look(t, dm(uptime=1900), 1600) == {"battery": 80, "age_s": 300, "exact": True}
        assert self.look(t, dm(uptime=1900), 8500)["age_s"] == 7200

    def test_a_change_found_after_a_blind_gap_is_only_a_lower_bound(self):
        t = mba.BatteryAge(); self.look(t, dm(uptime=1), 0)
        assert self.look(t, dm(uptime=2), mba.GAP_S + 1)["exact"] is False

    def test_another_radios_older_row_is_not_a_new_report(self):           # Fable r1 F2
        t = mba.BatteryAge(); self.look(t, dm(22, 100), 0, radio="A")
        assert self.look(t, dm(22, 90), 300, radio="B")["exact"] is False
        assert self.look(t, dm(22, 100), 300, radio="A") == {"battery": 22, "age_s": 300, "exact": False}

    def test_an_unidentified_radio_never_makes_an_exact_age(self):         # Fable r2 N3
        t = mba.BatteryAge(); self.look(t, dm(22, 100), 0, radio=("m", None))
        assert self.look(t, dm(22, 90), 300, radio=("m", None))["exact"] is False
        self.look(t, dm(22, 90), 300, radio=("m", "!own"))
        assert self.look(t, dm(22, 95), 400, radio=("m", "!own"))["exact"] is True

    def test_nodes_no_longer_listed_are_forgotten(self):
        t = mba.BatteryAge(); self.look(t, dm(), 4000, node="!gone")
        self.look(t, dm(), 4000 + mba.KEEP_S + 1)
        assert [k[1] for k in t._seen] == ["!a"]

    def test_nodes_do_not_share_an_age(self):
        t = mba.BatteryAge(); self.look(t, dm(), 0)
        assert self.look(t, dm(), 500, node="!b")["age_s"] == 0

    @pytest.mark.parametrize("metrics", [None, {}, "junk", {"voltage": 4.0}, {"batteryLevel": None},
                                         {"batteryLevel": float("nan")}, {"batteryLevel": True}])
    def test_no_reading_no_report(self, metrics):
        assert self.look(mba.BatteryAge(), metrics, 0) is None


def test_the_radio_drain_stamps_both_kinds_of_node(tmp_path, monkeypatch):
    from utils.map_data_collector import MapDataCollector
    clock = [1000.0]; monkeypatch.setattr(mba, "_monotonic", lambda: clock[0])
    c = MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path, enable_history=False)
    nodes = {"!0000000a": {"num": 10, "user": {"id": "!0000000a", "longName": "a"}, "deviceMetrics": dm(22),
                           "position": {"latitude": 1.5, "longitude": 2.5}},
             "!0000000b": {"num": 11, "user": {"id": "!0000000b", "longName": "b"}, "deviceMetrics": dm(101)}}
    iface = SimpleNamespace(nodes=nodes, nodesByNum={n["num"]: n for n in nodes.values()},
                            myInfo=SimpleNamespace(my_node_num=99), localNode=None)
    c._drain_interface_nodes(iface, "meshtasticd"); clock[0] += 300
    feats, no_pos, _ = c._drain_interface_nodes(iface, "meshtasticd")
    assert feats[0]["properties"]["battery_report"] == {"battery": 22, "age_s": 300, "exact": False}
    assert no_pos[0]["battery_report"] == {"battery": 101, "age_s": 300, "exact": False}


def test_a_saved_age_is_never_served_again(tmp_path):
    from utils._map_last_known_cache import LastKnownCache
    feat = {"type": "Feature", "properties": {"id": "!a", "battery": 22, "battery_report": {"battery": 22, "age_s": 5, "exact": True}}}
    c = LastKnownCache(tmp_path / "m.geojson", persist=True); c.save({"type": "FeatureCollection", "features": [feat]}); c.flush()
    for cache in (c, LastKnownCache(tmp_path / "m.geojson")):
        props = cache.load()[0]["properties"]
        assert props["battery"] == 22 and "battery_report" not in props
    assert "battery_report" in feat["properties"]        # the live snapshot is untouched


def rep(b, age, exact=True):
    return {"battery": b, "age_s": age, "exact": exact}


CASES = [
    ({"battery": None}, "--"), ({}, "--"),
    ({"battery": 55}, "55% (age unknown)"),                                     # source gives no age
    ({"battery": 55, "battery_report": rep(55, 20)}, "55% (under 1 min ago)"),
    ({"battery": 55, "battery_report": rep(55, 7199, False)}, "55% (age unknown)"),
    ({"battery": 55, "battery_report": rep(55, 7200, False)}, "55% (at least 2 h old)"),
    ({"battery": 55, "battery_report": rep(55, 60, "false")}, "55% (age unknown)"),
    ({"battery": 55, "battery_report": rep(55, 120)}, "55% (2 min ago)"),
    ({"battery": 22, "battery_report": rep(22, 8 * 86400)}, "22% (8 d ago)"),
    ({"battery": 22, "battery_report": rep(22, 3 * 3600, False)}, "22% (at least 3 h old)"),
    ({"battery": 22, "battery_report": rep(22, 0, False)}, "22% (age unknown)"),
    ({"battery": 101, "battery_report": rep(101, 120)}, "Powered or full (2 min ago)"),
    ({"battery": 101}, "Powered or full (age unknown)"), ({"battery": 100}, "100% (age unknown)"), ({"battery": 0}, "0% (age unknown)"),
    ({"battery": 60, "battery_report": rep(22, 120)}, "60% (age unknown)"),                   # another source's reading
    ({"battery": "<b>x</b>"}, "--"),
]


def page(tmp_path, cases, snap_age, waited_ms=0):
    engine = _js_engine()
    if not engine:
        pytest.skip("no node and no headless chromium on this box: JS not executed")
    funcs = "".join("function %s\n" % _js_fn(f) for f in ("agoText", "dateBatteryReports", "batteryText"))
    expr = ("JSON.stringify(dateBatteryReports({features: %s.map(p => ({properties: p}))}, %s, 5000000)"
            ".features.map(f => batteryText(f.properties, 5000000 + %d)))" % (json.dumps(cases), snap_age, waited_ms))
    return _run_page_js(engine, funcs, expr, tmp_path)


def test_page_text(tmp_path):
    assert page(tmp_path, [c for c, _ in CASES], 0) == [want for _, want in CASES]


def test_an_old_snapshot_or_an_idle_page_never_makes_a_reading_fresh(tmp_path):   # Fable r1 F1
    c = [{"battery": 55, "battery_report": rep(55, 0)}]
    assert page(tmp_path, c, 21600) == ["55% (6 h ago)"]
    assert page(tmp_path, c, 0, waited_ms=3 * 3600 * 1000) == ["55% (3 h ago)"]
    assert page(tmp_path, c, "NaN") == ["55% (age unknown)"]


def test_a_popup_already_drawn_keeps_ageing(tmp_path):             # Fable r2 N1
    engine = _js_engine()
    if not engine:
        pytest.skip("no node and no headless chromium on this box: JS not executed")
    funcs = "".join("function %s\n" % _js_fn(f) for f in
                    ("agoText", "batteryText", "escHtml", "batteryTextHtml", "refreshBatteryText"))
    funcs += """
      const p = {battery: 55, battery_report: {battery: 55, exact: true, at_ms: 1000000}};
      const html = batteryTextHtml(p, 1000000 + 300000);
      const el = {textContent: />([^<]*)</.exec(html)[1],
                  getAttribute: () => /data-battery="([^"]*)"/.exec(html)[1].replace(/&quot;/g, '"')};
      const seen = [el.textContent];
      refreshBatteryText({querySelectorAll: s => s === '.battery-text' && html.includes('class="battery-text"') ? [el] : []},
                         1000000 + 3900000);
      seen.push(el.textContent);
    """
    assert _run_page_js(engine, funcs, "JSON.stringify(seen)", tmp_path) == ["55% (5 min ago)", "55% (1 h ago)"]


def test_every_place_uses_the_one_text():
    assert "${batteryTextHtml(props, performance.now())}" in _HTML
    assert "map.on('popupopen', () => refreshBatteryText(document, performance.now()))" in _HTML
    assert "setInterval(() => refreshBatteryText(document, performance.now()), 15000)" in _HTML
    assert _HTML.index("const askedMs = performance.now();") < _HTML.index("await fetch(geoUrl)")
    assert "headers.get('X-Snapshot-Age')), askedMs))" in _HTML
    assert "select('title').text(topoTip(d))" in _HTML
    assert "getElementById('card-battery').textContent = batteryText(props, performance.now())" in _HTML
    assert "batteryText(d, performance.now())" in _HTML
    assert "battPct}%</span>" not in _HTML and "battery + '%'" not in _HTML and "battery}%" not in _HTML
    assert "loadNodes(dateBatteryReports(await response.json()" in _HTML
