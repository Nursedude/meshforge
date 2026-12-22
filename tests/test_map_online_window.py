"""The map's Meshtastic "online" window = firmware's (operator 2026-11-08).

Firmware v2.7.26.54e0d8d src/mesh/NodeDB.cpp:1692:
    #define NUM_ONLINE_SECS (60 * 60 * 2) // 2 hrs to consider someone offline
The map drew a node Offline after 15 min while the radio called it online for
2 h. Nodes broadcast position / telemetry / nodeinfo every 15 min – 3 h, so a
healthy GPS node (kiai, "1h ago") sat red between broadcasts. Measured 11-08:
of 22 nodes the radio decoded within 2 h AND the map knew fresh, 13 drew online.

Scope: the MAP only. The gateway's UnifiedNodeTracker keeps its own window for
every network (named divergence, queued); the map re-derives a tracker
feature's is_online from its own last_heard so one rule draws every marker.
"""
import json
import os
import time
from unittest.mock import MagicMock, patch

import pytest

from utils import map_data_collector as mdc
from utils.map_data_collector import MapDataCollector, FIRMWARE_ONLINE_WINDOW_S


def make(tmp_path, saved=None):
    home = tmp_path / "home"
    cfg = home / ".config" / "meshforge"
    cfg.mkdir(parents=True)
    if saved is not None:
        (cfg / "map_settings.json").write_text(json.dumps(saved))
    with patch("utils.map_data_collector.get_real_user_home", return_value=home):
        return MapDataCollector(cache_dir=tmp_path / "cache", enable_history=False,
                                config_dir=cfg)


def test_window_is_firmwares_two_hours():
    assert FIRMWARE_ONLINE_WINDOW_S == 2 * 60 * 60


def test_meshtastic_defaults_derive_from_the_one_constant():
    for name in ("DEFAULT_ONLINE_THRESHOLD_MINUTES", "DEFAULT_MESHTASTIC_THRESHOLD_MINUTES"):
        assert getattr(MapDataCollector, name) * 60 == FIRMWARE_ONLINE_WINDOW_S, name


def test_fresh_install_uses_two_hours(tmp_path):
    c = make(tmp_path)
    assert c.get_online_threshold_seconds() == FIRMWARE_ONLINE_WINDOW_S
    assert c.get_source_threshold_seconds("meshtastic") == FIRMWARE_ONLINE_WINDOW_S


def test_persisted_old_default_15_is_migrated(tmp_path):
    # the exact shape three fleet boxes carry (SettingsManager used to persist defaults)
    c = make(tmp_path, {"online_status_threshold_minutes": 15,
                        "meshtastic_threshold_minutes": 15,
                        "selected_region": "hawaii"})
    assert c.get_online_threshold_seconds() == FIRMWARE_ONLINE_WINDOW_S
    assert c.get_source_threshold_seconds("meshtastic") == FIRMWARE_ONLINE_WINDOW_S
    assert c._settings.get("selected_region") == "hawaii"


def test_a_deliberate_operator_value_is_kept(tmp_path):
    c = make(tmp_path, {"online_status_threshold_minutes": 30,
                        "meshtastic_threshold_minutes": 45})
    assert c.get_online_threshold_seconds() == 30 * 60
    assert c.get_source_threshold_seconds("meshtastic") == 45 * 60


def test_rns_and_aredn_windows_are_not_touched(tmp_path):
    c = make(tmp_path)
    assert c.get_source_threshold_seconds("rns") == 30 * 60
    assert c.get_source_threshold_seconds("aredn") == 60 * 60


@pytest.mark.parametrize("age_min, online", [(30, True), (119, True), (121, False)])
def test_node_heard_inside_two_hours_is_online(tmp_path, age_min, online):
    c = make(tmp_path)
    assert c._is_node_online(time.time() - age_min * 60, source="meshtastic") is online


def _real_tracker(*nodes):
    """A REAL UnifiedNodeTracker (cache load off) — review 11-08 F1: a mock
    invented the `last_heard` the real to_geojson never emitted."""
    from gateway.node_tracker import UnifiedNodeTracker
    from gateway.node_models import UnifiedNode
    with patch.object(UnifiedNodeTracker, "_load_cache"):
        t = UnifiedNodeTracker()
    for num, age_s in nodes:
        mesh = {"num": num, "user": {"id": f"!{num:08x}", "longName": f"n{num:x}"},
                "position": {"latitude": 19.43, "longitude": -155.2}}
        if age_s is not None:
            mesh["lastHeard"] = time.time() - age_s
        t.add_node(UnifiedNode.from_meshtastic(mesh))
    return t


def _collect(c, tracker, radio=(), mqtt=()):
    """collect() with only these sources answering — nothing live is touched."""
    real_timed = MapDataCollector._timed_collect

    def only(self, name, fn, *a, **kw):
        if name == "unified_tracker":
            return real_timed(self, name, fn, *a, **kw)
        return {"meshtasticd": list(radio), "mqtt": list(mqtt)}.get(name, [])

    with patch.object(mdc, "get_node_tracker", return_value=tracker), \
         patch.object(MapDataCollector, "_timed_collect", only), \
         patch.object(MapDataCollector, "_merge_federation", lambda self, f, pl, *a, **k: {}):
        geo = c.collect(max_age_seconds=0)
    return {f["properties"]["id"]: f["properties"] for f in geo["features"]}


def test_real_tracker_exports_its_heard_time():
    t = _real_tracker((0xAAAA0001, 1800))
    p = t.to_geojson()["features"][0]["properties"]
    assert p["last_heard"] == pytest.approx(time.time() - 1800, abs=5)


def test_tracker_node_heard_30_min_ago_is_online_on_the_map(tmp_path):
    # the tracker's own window (15 min) says offline; the map's (2 h) says online
    by = _collect(make(tmp_path), _real_tracker((0xAAAA0001, 1800)))
    assert by["!aaaa0001"]["is_online"] is True


def test_tracker_node_heard_3_h_ago_is_offline(tmp_path):
    by = _collect(make(tmp_path), _real_tracker((0xAAAA0002, 3 * 3600)))
    assert by["!aaaa0002"]["is_online"] is False


def test_tracker_node_without_a_heard_time_is_never_online(tmp_path):
    by = _collect(make(tmp_path), _real_tracker((0xAAAA0003, None)))
    assert by["!aaaa0003"]["is_online"] is False


def test_mqtt_node_is_judged_by_the_same_window(tmp_path):
    # the exact shape mqtt_subscriber.get_geojson emits (network meshtastic, via_mqtt)
    f = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-155.2, 19.4]},
         "properties": {"id": "!bbbb0001", "name": "m", "network": "meshtastic", "via_mqtt": True,
                        "is_online": False, "last_seen": "30m ago",
                        "last_heard": time.time() - 1800}}
    by = _collect(make(tmp_path), _real_tracker(), mqtt=[f])
    assert by["!bbbb0001"]["is_online"] is True


def test_mqtt_subscriber_exports_its_heard_time():
    s = _sub(FROM)
    p = s.get_geojson()["features"][0]["properties"]
    assert p["last_heard"] == pytest.approx(time.time() - THREE_H, abs=5)
    _msg(s)                                              # a packet FROM it
    p = s.get_geojson()["features"][0]["properties"]
    assert p["last_heard"] == pytest.approx(time.time(), abs=5)
    s._nodes[p["id"]].last_heard = None                  # only ever mentioned
    assert not s.get_geojson()["features"][0]["properties"]["last_heard"]


def test_tcp_path_judges_with_the_window_the_label_names(tmp_path):
    c = make(tmp_path, {"meshtastic_threshold_minutes": 45})
    now = time.time()
    node = {"num": 0xCCCC0001, "user": {"id": "!cccc0001", "longName": "t"},
            "position": {"latitude": 19.4, "longitude": -155.2}, "lastHeard": now - 50 * 60}
    f = c._parse_tcp_node("!cccc0001", node, now)
    assert f["properties"]["is_online"] is False          # 50 min > the 45-min window
    node["lastHeard"] = now - 40 * 60
    assert c._parse_tcp_node("!cccc0001", node, now)["properties"]["is_online"] is True


# --- the page names the window it was sent (never a hard-coded word) ---------

import os  # noqa: E402
import re  # noqa: E402

_HTML = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                          "node_map.html"), encoding="utf-8").read()


def _js_body(name):
    m = re.search(r"function %s\(([^)]*)\)\s*\{" % name, _HTML)
    assert m, name
    depth, i = 1, m.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(_HTML[i], 0)
        i += 1
    return _HTML[m.end():i]


def test_geojson_carries_the_meshtastic_window():
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "utils",
                            "map_data_collector.py"), encoding="utf-8").read()
    assert '"meshtastic_online_window_minutes": self.get_source_threshold_seconds("meshtastic") // 60' in src


def test_status_text_reads_the_window_for_meshtastic_only():
    body = _js_body("nodeStatusText")
    assert "meshtastic_online_window_minutes" in _js_body("meshtasticWindowText")
    assert "props.network === 'meshtastic'" in body
    # H14: 'here' — a peer's hearing can now follow on the same line
    assert "'Not heard here in '" in body


def test_popup_and_status_card_use_the_one_status_reader():
    assert "${props.is_online ? '● Online' : '○ Offline'}" not in _HTML
    assert "status.textContent = props.is_online ? 'Online' : 'Offline';" not in _HTML
    assert "nodeStatusText(props)" in _HTML[_HTML.index('<div class="info-label">Status</div>'):][:400]
    assert "status.textContent = nodeStatusText(props);" in _HTML


def test_window_text_is_null_when_not_sent():
    body = _js_body("meshtasticWindowText")
    assert "return null" in body and "isFinite" in body


def test_federated_node_never_borrows_this_boxs_window():
    # review 11-08 F6: a peer judged it by ITS window; this box only knows its own radio
    body = _js_body("nodeStatusText")
    fed = body[body.index("if (props.federated) return"):]
    fed = fed[:fed.index(";") + 1]
    assert "meshtasticWindowText" not in fed and "this box" in fed
    # MAP-H H4a: the heard-here branch is THIS radio's verdict, so it may name
    # this box's window — but only where that window judged it (Meshtastic)
    assert body.count("meshtasticWindowText()") == 2
    assert body.count("props.network === 'meshtastic' ? meshtasticWindowText() : null") == 2


# --- review round 2 (Fable by running, 11-08): pin what 5 mutants survived ---

def test_a_source_saying_online_without_a_heard_time_is_overruled(tmp_path):
    c = make(tmp_path)
    for lh in (None, 0, time.time() - 3 * 3600):
        props = {"id": "mesh_!eeee0001", "network": "meshtastic", "is_online": True,
                 "last_heard": lh}
        c._normalize_meshtastic_props(props)
        assert props["is_online"] is False, lh


def test_both_comparisons_are_strict_at_the_window_edge(tmp_path):
    c = make(tmp_path)
    now = 1_800_000_000.0
    w = FIRMWARE_ONLINE_WINDOW_S
    with patch("time.time", return_value=now):
        assert c._is_node_online(now - w, source="meshtastic") is False
        assert c._is_node_online(now - w + 1, source="meshtastic") is True
    node = {"num": 0xCCCC0002, "user": {"id": "!cccc0002", "longName": "t"},
            "position": {"latitude": 19.4, "longitude": -155.2}, "lastHeard": now - w}
    assert c._parse_tcp_node("!cccc0002", node, now)["properties"]["is_online"] is False
    node["lastHeard"] = now - w + 1
    assert c._parse_tcp_node("!cccc0002", node, now)["properties"]["is_online"] is True


def test_mqtt_marker_is_judged_by_the_meshtastic_window_not_another(tmp_path):
    c = make(tmp_path, {"meshtastic_threshold_minutes": 45})
    props = {"id": "!bbbb0002", "network": "meshtastic", "via_mqtt": True,
             "is_online": True, "last_heard": time.time() - 50 * 60}
    c._normalize_meshtastic_props(props)
    assert props["is_online"] is False          # 50 min > the 45-min meshtastic window


def test_collector_built_without_settings_still_judges(tmp_path):
    # review round 2 F1: tests (and any __new__ path) build a collector with no _settings
    c = MapDataCollector.__new__(MapDataCollector)
    assert c.get_source_threshold_seconds("meshtastic") == FIRMWARE_ONLINE_WINDOW_S
    assert c.get_online_threshold_seconds() == FIRMWARE_ONLINE_WINDOW_S


# --- review round 3 (Fable by running, 11-08) --------------------------------

def test_node_cache_entry_keeps_its_heard_time_through_collect(tmp_path):
    # r3 Medium: the cache's heard time was dropped -> blanket "Not heard in 2 h"
    # (12-21: the time is `last_heard`; `last_seen` is a merge stamp, see below)
    c = make(tmp_path)
    entry = {"id": "mesh_!dddd0002", "network": "meshtastic", "name": "cached",
             "latitude": 19.4, "longitude": -155.2,
             "last_heard": time.time() - 600}
    cached = c._node_cache_to_feature(entry)
    real_timed = MapDataCollector._timed_collect

    def only(self, name, fn, *a, **kw):
        return [cached] if name == "node_tracker" else []

    with patch.object(MapDataCollector, "_timed_collect", only), \
         patch.object(MapDataCollector, "_merge_federation", lambda self, f, pl, *a, **k: {}):
        geo = c.collect(max_age_seconds=0)
    p = {f["properties"]["id"]: f["properties"] for f in geo["features"]}["!dddd0002"]
    assert p["is_online"] is True


def test_tcp_drain_uses_the_meshtastic_window_not_the_global(tmp_path):
    # r3 M6 survivor: pin the window lookup in the real drain, not _parse_tcp_node
    c = make(tmp_path, {"online_status_threshold_minutes": 30, "meshtastic_threshold_minutes": 45})
    iface = MagicMock()
    iface.nodes = {"!cccc0003": {"num": 0xCCCC0003, "user": {"id": "!cccc0003", "longName": "t"},
                                 "position": {"latitude": 19.4, "longitude": -155.2},
                                 "lastHeard": time.time() - 40 * 60}}
    feats, _, _ = c._drain_interface_nodes(iface, "meshtasticd")
    assert feats[0]["properties"]["is_online"] is True     # 40 min < 45 (meshtastic), > 30 (global)


def test_an_id_less_meshtastic_feature_is_not_given_an_id(tmp_path):
    c = make(tmp_path)
    props = {"network": "meshtastic", "is_online": True}
    c._normalize_meshtastic_props(props)
    assert "id" not in props


# --- a stamp is not a hearing (2026-12-21; MeshAnchor 4fe60629) ----------------
# The tracker's last_seen also means "merged just now": a connect sweep of the
# radio's whole nodeDB stamps it on nodes nobody heard. The MQTT subscriber's
# moves on a mention or a relay-byte guess. The map judges `last_heard` only.

HALF_H, THREE_H = 30 * 60, 3 * 3600
NUM, NID, MESH_ID = 0xAAAA0001, "!aaaa0001", "mesh_!aaaa0001"
FROM, UPLINK = 0x11112222, 0x33334444


def _swept(last_heard=None):
    from gateway.node_models import UnifiedNode
    mesh = {"num": NUM, "user": {"longName": "n"},
            "position": {"latitude": 19.43, "longitude": -155.2}}
    if last_heard is not None:
        mesh["lastHeard"] = last_heard
    return UnifiedNode.from_meshtastic(mesh)


def _stamp(kind):
    return {"ahead": time.time() + 3600, "ms": (time.time() - 60) * 1000}.get(kind, kind) \
        if isinstance(kind, str) else kind


def _feature(nid=NID, network="meshtastic", **props):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-155.2, 19.43]},
            "properties": {"id": nid, "name": nid, "network": network, **props}}


def _sources(tmp_path, tracker=None, direct=False, real=(), **feeds):
    """collect() from the named sources only; `real` ones run their own reader."""
    n = sum(1 for _ in tmp_path.glob("map*"))            # a fresh map box per call
    (tmp_path / f"map{n}").mkdir()
    c = make(tmp_path / f"map{n}")
    run = MapDataCollector._timed_collect

    def only(self, name, fn, *a, **kw):
        if name in real or (name == "unified_tracker" and tracker is not None):
            return run(self, name, fn, *a, **kw)
        return list(feeds.get(name, []))

    with patch.object(mdc, "get_node_tracker", return_value=tracker), \
         patch.object(mdc, "get_real_user_home", return_value=tmp_path / "gw"), \
         patch("utils.paths.MeshForgePaths.rns_nodes_cache_path",
               return_value=tmp_path / "gw" / ".config" / "meshforge" / "rns_nodes.json"), \
         patch.object(MapDataCollector, "_meshtasticd_present", lambda self: not direct), \
         patch.object(MapDataCollector, "_timed_collect", only), \
         patch.object(MapDataCollector, "_merge_federation", lambda self, f, pl, *a, **k: {}):
        geo = c.collect(max_age_seconds=0)
    ids = [f["properties"]["id"] for f in geo["features"]]
    assert len(ids) == len(set(ids)), ids
    return {f["properties"]["id"]: f["properties"] for f in geo["features"]}


def _near(stamp, age):
    return stamp == pytest.approx(time.time() - age, abs=5)


@pytest.mark.parametrize("bad", ["ahead", "ms", None, 0])
@pytest.mark.parametrize("first_age", [None, 20 * 3600])
def test_a_resweep_without_a_valid_heard_time_is_not_a_hearing(tmp_path, first_age, bad):
    t = _real_tracker((NUM, first_age))
    for _ in range(2):                                   # every reconnect sweeps again
        swept = _swept(_stamp(bad))
        assert swept.last_heard is None                  # never stored: "ahead" comes true later
        t.add_node(swept)
    p = _sources(tmp_path, t)[NID]
    assert p["is_online"] is False
    if first_age is None:
        assert not p["last_heard"]
        assert p["last_seen"] == "unknown"               # not the sweep's "0s ago"
    else:
        assert _near(p["last_heard"], first_age)
        assert p["last_seen"] == "20h ago"


def test_the_trackers_own_view_of_a_resweep_did_not_move():
    from datetime import datetime
    t = _real_tracker((NUM, 3 * 86400))
    assert t.get_node(MESH_ID).is_online is False
    t.add_node(_swept())
    n = t.get_node(MESH_ID)
    assert n.is_online is True and (datetime.now() - n.last_seen).total_seconds() < 5


@pytest.mark.parametrize("ages,want", [((THREE_H, HALF_H), HALF_H),     # outside the tracker's 15 min
                                       ((HALF_H, THREE_H), HALF_H),     # never goes back
                                       ((THREE_H, 60), 60)])
def test_a_resweep_advances_the_heard_time_to_the_freshest(tmp_path, ages, want):
    t = _real_tracker((NUM, ages[0]))
    t.add_node(_swept(time.time() - ages[1]))
    p = _sources(tmp_path, t)[NID]
    assert _near(p["last_heard"], want) and p["is_online"] is True


def test_a_held_time_the_clock_ran_ahead_of_yields_to_a_valid_one():
    # NTP stepped the clock back: max() alone would keep the forged stamp for good
    t = _real_tracker((NUM, HALF_H))
    t.get_node(MESH_ID).last_heard = time.time() + 86400
    assert t.to_geojson()["features"][0]["properties"]["last_heard"] is None
    t.add_node(_swept(time.time() - 60))
    assert _near(t.to_geojson()["features"][0]["properties"]["last_heard"], 60)


@pytest.mark.parametrize("kind", [None, 0, -5, True, float("nan"), "ahead", "ms", "text"], ids=str)
def test_only_a_valid_lastheard_is_a_heard_time(kind):
    from gateway.node_models import valid_heard
    assert valid_heard(_stamp(kind)) is None


# TRACKER-FORGET retention reads last_seen, as before: the map must neither drop
# a node the gateway still merges, nor hold an ancient one as "unknown age".

@pytest.mark.parametrize("seen_h,heard_h,kept", [(1, 100, True), (1, None, True),
                                                 (100, 100, False), (100, None, False)])
def test_retention_still_reads_the_merge_stamp(tmp_path, seen_h, heard_h, kept):
    from datetime import datetime, timedelta
    t = _real_tracker((NUM, 60))
    n = t.get_node(MESH_ID)
    n.last_seen = datetime.now() - timedelta(hours=seen_h)
    n.last_heard = None if heard_h is None else time.time() - heard_h * 3600
    by = _sources(tmp_path, t)
    assert (NID in by) is kept
    assert not kept or "last_seen_epoch" not in by[NID]  # the reader's own stamp is not served


@pytest.mark.parametrize("network", ["rns", "meshcore", "both"])
def test_other_networks_export_what_they_did(network):
    from datetime import datetime, timedelta
    t = _real_tracker((NUM, 60))
    n = t.get_node(MESH_ID)
    n.network, n.last_seen = network, datetime.now() - timedelta(seconds=HALF_H)
    p = t.to_geojson()["features"][0]["properties"]
    assert p["last_heard"] == n.last_seen.timestamp()
    assert n.to_dict()["last_heard"] is None             # so file readers keep last_seen


# --- every packet receipt path marks the hearing -------------------------------

def _handler(path, tracker):
    import importlib
    mod, cls = path.rsplit(".", 1)
    h = getattr(importlib.import_module(mod), cls)
    h = h.__new__(h)
    h.node_tracker = tracker
    return h


BRIDGE = "gateway.mqtt_bridge_handler.MQTTBridgeHandler"


def test_a_received_packet_is_a_hearing(tmp_path):
    t = _real_tracker((NUM, 20 * 3600))
    _handler("gateway.meshtastic_handler.MeshtasticHandler", t)._on_receive(
        {"from": NUM, "fromId": NID, "id": 1, "rxSnr": 5.0, "decoded": {"portnum": "X"}})
    p = _sources(tmp_path, t)[NID]
    assert _near(p["last_heard"], 0) and p["is_online"] is True


def test_the_gateways_relay_guess_does_not_mark_the_guessed_node():
    t = _real_tracker((0xDEAD0077, THREE_H))
    h = _handler("gateway.meshtastic_handler.MeshtasticHandler", t)
    h._network_topology = MagicMock()
    h._on_receive({"from": FROM, "id": 1, "relayNode": 0x77, "decoded": {"portnum": "X"}})
    assert h._network_topology.add_edge.call_args.kwargs["source_id"] == "mesh_!dead0077"
    assert _near(t.get_node("mesh_!dead0077").last_heard, THREE_H)
    h._on_receive({"from": FROM, "id": 2, "relayNode": 0x88, "decoded": {"portnum": "X"}})
    assert t.get_node("!????88").last_heard is None


@pytest.mark.parametrize("method,payload", [("_update_node_from_mqtt", {}),
                                            ("_update_nodeinfo", {"longname": "L"})])
def test_the_bridge_marks_the_originator_never_the_uplinker(method, payload):
    t = _real_tracker()
    h = _handler(BRIDGE, t)
    getattr(h, method)({"from": NUM, "sender": "!bbbb0001", "payload": payload})
    assert _near(t.get_node(NID).last_heard, 0) and t.get_node("!bbbb0001") is None
    # N2: no `from` -> the pinned uplinker fallback still draws it, but a relayed
    # nodeinfo is not a hearing of the radio that relayed it
    getattr(h, method)({"sender": "!bbbb0001", "payload": payload})
    assert t.get_node("!bbbb0001").last_heard is None


@pytest.mark.parametrize("method,decoded", [
    ("_handle_position", {"position": {"latitudeI": 194300000, "longitudeI": -1552000000}}),
    ("_handle_telemetry", {"telemetry": {"deviceMetrics": {"batteryLevel": 80}}}),
    ("_handle_telemetry", {"telemetry": {"environmentMetrics": {"temperature": 20.0}}}),
    ("_handle_telemetry", {"telemetry": {"airQualityMetrics": {"co2": 400}}})])
def test_a_packet_the_listener_received_is_a_hearing(method, decoded):
    from gateway.node_models import UnifiedNode
    from utils import message_listener as ml
    t = _real_tracker()
    t.add_node(UnifiedNode(id=NID, network="meshtastic"))
    listener = ml.MessageListener.__new__(ml.MessageListener)
    with patch.object(ml, "get_node_tracker", return_value=t):
        getattr(listener, method)({}, decoded, NID)
    assert _near(t.get_node(NID).last_heard, 0)


# --- the files -----------------------------------------------------------------

def _gw(tmp_path):
    d = tmp_path / "gw" / ".config" / "meshforge"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _files(tmp_path):
    d = _gw(tmp_path)
    return (patch("gateway.node_tracker.UnifiedNodeTracker.get_cache_file",
                  return_value=d / "node_cache.json"),
            patch("utils.paths.MeshForgePaths.rns_nodes_cache_path", return_value=d / "rns_nodes.json"),
            patch("utils.paths.MeshForgePaths.legacy_rns_nodes_cache_path", return_value=d / "legacy"),
            patch("utils.paths.chown_to_operator"))


def _save(tmp_path, tracker, hot=False):
    a, b, c, d = _files(tmp_path)
    with a, b, c, d:
        tracker._save_hot_cache() if hot else tracker._save_cache()


def _load(tmp_path):
    from gateway.node_tracker import UnifiedNodeTracker
    a, b, c, d = _files(tmp_path)
    with a, b, c, d:
        return UnifiedNodeTracker()


def test_the_heard_time_survives_save_hot_save_and_load(tmp_path):
    t = _real_tracker((NUM, THREE_H))
    _save(tmp_path, t)
    assert _near(_load(tmp_path).get_node(MESH_ID).last_heard, THREE_H)
    t.add_node(_swept(time.time() - HALF_H))
    t.add_node(_swept())                                 # last_seen = now, heard 30 min ago
    t._hot_ids = {MESH_ID}
    _save(tmp_path, t, hot=True)
    assert (_gw(tmp_path) / "node_cache.hot.json").exists()
    p = _sources(tmp_path, _load(tmp_path))[NID]
    assert _near(p["last_heard"], HALF_H) and p["is_online"] is True
    p = _sources(tmp_path, real=("node_tracker",))[NID]  # the file reader, same pair
    assert _near(p["last_heard"], HALF_H) and p["is_online"] is True


def test_the_cache_file_carries_the_heard_time_not_the_stamp(tmp_path):
    t = _real_tracker((NUM, None))
    t.add_node(_swept())                                 # never heard, stamped now
    _save(tmp_path, t)
    p = _sources(tmp_path, real=("node_tracker",))[NID]
    assert p["is_online"] is False and p["last_seen"] == "unknown"


def test_an_old_format_cache_file_means_not_known_to_be_heard(tmp_path):
    """No `last_heard` KEY = written before the field existed. Its last_seen may
    be a sweep's stamp and nothing in the file says which, so it is no evidence:
    offline until the gateway rewrites the file."""
    old = _real_tracker((NUM, 60)).get_node(MESH_ID).to_dict()
    old.pop("last_heard", None)
    (_gw(tmp_path) / "node_cache.json").write_text(json.dumps({"nodes": [old]}))
    assert _sources(tmp_path, real=("node_tracker",))[NID]["is_online"] is False
    t = _load(tmp_path)
    assert _sources(tmp_path, t)[NID]["is_online"] is False
    t.add_node(_swept(time.time() - HALF_H))             # the next sweep heals it
    assert _sources(tmp_path, t)[NID]["is_online"] is True


def test_the_web_copy_of_the_cache_is_judged_and_named_the_same(tmp_path):
    """rns_nodes.json is a hard link of node_cache.json, so it holds Meshtastic
    nodes too. They were drawn a second time, as network "rns" under
    `mesh_!x`, online by the gateway's own merge stamp."""
    t = _real_tracker((NUM, None))
    t.add_node(_swept())
    assert t.get_node(MESH_ID).is_online is True         # the gateway's claim
    _save(tmp_path, t)
    by = _sources(tmp_path, real=("node_tracker",))
    assert set(by) == {NID}
    assert (by[NID]["network"], by[NID]["is_online"]) == ("meshtastic", False)
    (_gw(tmp_path) / "node_cache.json").unlink()         # the web copy alone
    by = _sources(tmp_path, real=("node_tracker",))
    assert (set(by), by[NID]["network"], by[NID]["is_online"]) == ({NID}, "meshtastic", False)


def test_the_cache_reader_moves_meshtastic_only(tmp_path):
    from datetime import datetime
    c, now = make(tmp_path), time.time()
    base = {"id": "x", "latitude": 19.4, "longitude": -155.2,
            "last_seen": datetime.fromtimestamp(now - 60).isoformat()}
    got = {n: c._node_cache_to_feature({**base, "network": n})["properties"]["last_heard"]
           for n in ("rns", "meshcore", "both", "meshtastic")}
    assert got.pop("meshtastic") == 0
    assert all(v == pytest.approx(now - 60, abs=1) for v in got.values())
    f = c._rns_cache_to_feature({**base, "network": "rns", "is_online": True})
    assert (f["properties"]["network"], f["properties"]["is_online"]) == ("rns", True)


# --- the MQTT subscriber: a mention or a guess is not a hearing (R6) ------------

def _sub(*known):
    """A real subscriber, no broker; `known` = node numbers last heard 3 h ago."""
    from datetime import datetime, timedelta
    from monitoring.mqtt_subscriber import MQTTNode, MQTTNodelessSubscriber
    s = MQTTNodelessSubscriber()
    for num in known:
        nid = f"!{num:08x}"
        s._nodes[nid] = MQTTNode(node_id=nid, latitude=19.4, longitude=-155.2,
                                 last_seen=datetime.now() - timedelta(seconds=THREE_H))
        s._nodes[nid].last_heard = time.time() - THREE_H
    return s


def _msg(s, kind="position", payload=None, **over):
    data = {"from": FROM, "sender": f"!{UPLINK:08x}", "type": kind, "payload":
            {"latitude_i": 194300000, "longitude_i": -1552000000} if payload is None else payload, **over}
    s._handle_json_message("msh/US/2/json/LongFast/!33334444", json.dumps(data).encode())


def _ages(s):
    return {nid: None if n.last_heard is None else round(time.time() - n.last_heard)
            for nid, n in s._nodes.items()}


def test_a_relay_guess_is_not_a_hearing(tmp_path):
    # the relay byte names 1 node in 256; the first known match may be another node
    from datetime import datetime
    s = _sub(0xDEAD0077)
    _msg(s, relay_node=0x77)
    n = s._nodes["!dead0077"]
    assert (datetime.now() - n.last_seen).total_seconds() < 5        # its own rule did not move
    by = _sources(tmp_path, mqtt=s.get_geojson()["features"])
    assert (by["!dead0077"]["is_online"], by["!dead0077"]["last_seen"]) == (False, "3h ago")
    assert by[f"!{FROM:08x}"]["is_online"] is True                   # the node it was FROM


def test_a_relay_placeholder_and_its_merge_are_not_a_hearing():
    s = _sub()
    for _ in range(2):                                               # minted, then stamped again
        _msg(s, relay_node=0x77)
    assert _ages(s)["!????77"] is None
    s._ensure_node("!dead0077")                                      # full id learned by a mention
    ages = _ages(s)
    assert "!????77" not in ages and ages["!dead0077"] is None


@pytest.mark.parametrize("known", [False, True])
def test_the_uplinker_and_a_node_a_payload_names_are_not_heard(known):
    third = 0x55556666
    s = _sub(UPLINK, third) if known else _sub()
    _msg(s, "nodeinfo", {"id": f"!{third:08x}", "longname": "x"})
    s._handle_encrypted_message("msh/US/2/e/LongFast/!33334444", b"")  # topic id = the uplinker
    ages = _ages(s)
    want = THREE_H if known else None
    assert (ages[f"!{UPLINK:08x}"], ages[f"!{third:08x}"]) == (want, want)
    assert ages[f"!{FROM:08x}"] == 0


@pytest.mark.parametrize("kind,payload", [
    ("position", None), ("telemetry", {"device_metrics": {"battery_level": 80}}),
    ("nodeinfo", {"id": "!11112222", "longname": "n"}), ("text", {"text": "hi"}),
    ("text", "a bare string"),                           # its handler raises on this shape
    ("neighborinfo", {}), ("", {})])
def test_any_message_from_a_node_is_a_hearing(kind, payload):
    s = _sub()
    try:
        _msg(s, kind, payload)
    except AttributeError:
        pass                                             # the subscriber counts it; it was heard
    assert _ages(s)[f"!{FROM:08x}"] == 0


# N1: one id rule. A `from` the handlers draw a node for is a hearing of THAT
# node, whatever its spelling; one that names no node is nobody's hearing.

@pytest.mark.parametrize("spelling,nid", [
    (FROM, "!11112222"), (str(FROM), "!11112222"), ("!11112222", "!11112222"),
    ("!ABCD1234", "!ABCD1234"), (0xAAAA0001 - 2 ** 32, "!aaaa0001")])
def test_every_from_the_handlers_draw_is_heard(tmp_path, spelling, nid):
    s = _sub()
    _msg(s, **{"from": spelling})
    assert _ages(s)[nid] == 0
    by = _sources(tmp_path, mqtt=s.get_geojson()["features"])
    assert by[nid]["is_online"] is True


@pytest.mark.parametrize("bad", [None, 0, 0xFFFFFFFF, True, "junk", "!????22", "!zz", [1]])
def test_a_from_that_names_nobody_is_nobodys_hearing(bad):
    s = _sub(FROM, UPLINK)
    _msg(s, "", {}, **{"from": bad})
    assert {a for a in _ages(s).values() if a is not None} == {THREE_H}


def test_a_decrypted_text_is_a_hearing_of_its_sender():
    s = _sub()
    s._process_decrypted_text({"sender": FROM, "text": "hi"}, [])
    assert _ages(s) == {"!11112222": 0}
    s = _sub(FROM)                                       # the JSON leg already carries the text
    with patch.object(type(s), "_json_leg_covers", return_value=True):
        s._process_decrypted_text({"sender": FROM, "text": "hi"}, [])
    assert _ages(s) == {"!11112222": 0}


def test_a_text_opened_with_our_own_key_is_a_hearing_of_its_sender():
    from monitoring import _mqtt_own_key_leg as leg
    s = _sub()
    s._config = {**s._config, "ack_witness": True}
    f = {"from_node": FROM, "to_node": 1, "packet_id": 7, "text": "hi", "channel_index": 0}
    with patch.object(leg, "open_text", return_value=(leg.TEXT, f)):
        assert s._own_key_text_leg(b"x") is True
    assert _ages(s) == {"!11112222": 0}


# --- the freshest hearing wins, whichever source came first (F2) ----------------

def test_a_fresher_node_cache_beats_the_trackers_snapshot(tmp_path):
    # the map's tracker is a snapshot from map start; the gateway keeps writing the file
    _save(tmp_path, _real_tracker((NUM, THREE_H)))
    snap = _load(tmp_path)
    _save(tmp_path, _real_tracker((NUM, HALF_H)))
    p = _sources(tmp_path, snap, real=("node_tracker",))[NID]
    assert _near(p["last_heard"], HALF_H)
    assert (p["is_online"], p["last_seen"], p["source"]) == (True, "30m ago", "unified_tracker")


MESH_SOURCES = ["tracker", "meshtasticd", "direct_radio", "mqtt", "node_tracker"]


# direct USB runs only without meshtasticd: those two are never both live
@pytest.mark.parametrize("fresh,stale", [
    (a, b) for a in MESH_SOURCES for b in MESH_SOURCES
    if a != b and {a, b} != {"meshtasticd", "direct_radio"}])
def test_any_two_sources_merge_by_freshest_valid_heard_time(tmp_path, fresh, stale):
    now = time.time()
    for other in (now - THREE_H, 0, None, "junk", now + 9000, now * 1000):
        feeds = {fresh: _feature(last_heard=now - HALF_H, is_online=True),
                 stale: _feature(last_heard=other, is_online=False)}
        tracker = None
        if "tracker" in feeds:
            tracker = MagicMock()
            tracker.get_all_nodes.return_value = tracker.get_nodes_with_position.return_value = []
            tracker.to_geojson.return_value = {"features": [feeds.pop("tracker")]}
        p = _sources(tmp_path, tracker, direct=True, **{k: [v] for k, v in feeds.items()})[NID]
        assert (p["is_online"], p["last_heard"]) == (True, now - HALF_H), other


def test_the_radio_still_replaces_all_but_a_fresher_hearing(tmp_path):
    now = time.time()
    t = _real_tracker((NUM, 60))
    for name in ("meshtasticd", "direct_radio"):
        radio = _feature(source="radio", snr=9, last_heard=now - HALF_H, is_online=True,
                         last_seen="30m ago", radio_last_heard=now - HALF_H)
        p = _sources(tmp_path, t, direct=True, **{name: [radio]})[NID]
        assert (p["source"], p["snr"]) == ("radio", 9)
        assert _near(p["last_heard"], 60) and p["last_seen"] in ("1m ago", "59s ago")
        assert p["radio_last_heard"] == now - HALF_H      # H14: THIS radio's stamp never moves


def test_other_networks_still_keep_the_first_source(tmp_path):
    now = time.time()
    for net in ("rns", "meshcore", "aredn"):
        first = _feature("x", net, is_online=False, last_heard=now - THREE_H, last_seen="3h ago")
        later = _feature("x", net, is_online=True, last_heard=now, last_seen="0s ago")
        p = _sources(tmp_path, node_tracker=[first, later], aredn=[later], rns_direct=[later])["x"]
        assert (p["is_online"], p["last_heard"], p["last_seen"]) == (False, now - THREE_H, "3h ago"), net


@pytest.mark.parametrize("held,other", [("meshtastic", "rns"), ("rns", "meshtastic")])
def test_a_heard_time_never_crosses_networks(tmp_path, held, other):
    now = time.time()
    nodes = [_feature(NID, held, last_heard=now - THREE_H), _feature(NID, other, last_heard=now - 60)]
    assert _sources(tmp_path, node_tracker=nodes)[NID]["last_heard"] == now - THREE_H


def test_the_judged_time_is_left_as_an_epoch(tmp_path):
    from datetime import datetime
    heard = time.time() - HALF_H
    feeds = [_feature("!00000001", last_heard=str(heard), last_seen="0s ago"),
             _feature("!00000002", last_heard=datetime.fromtimestamp(heard).isoformat()),
             _feature("!00000003", last_heard=heard * 1000, last_seen="0s ago")]
    by = _sources(tmp_path, mqtt=feeds)
    for nid in ("!00000001", "!00000002"):
        assert by[nid]["last_heard"] == pytest.approx(heard, abs=1), nid
        assert (by[nid]["is_online"], by[nid]["last_seen"]) == (True, "30m ago")
    p = by["!00000003"]
    assert (p["is_online"], p["last_heard"], p["last_seen"]) == (False, 0, "unknown")
