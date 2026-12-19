"""The map never serves NaN / Infinity — the serving seam (hfm #1/#5/#9).

ACCEPTANCE (written before the code, 2026-12-19): with a hostile value
(NaN, +inf, -inf) in any numeric field of any payload, every map JSON
response's served bytes parse under STRICT JSON (`parse_constant` raises);
the node is still served, its stamp reads unknown (0 / null); no collector
parse raises on a non-finite `lastHeard`; and every scrub on the serve path
leaves a witness — `utils.strict_json.non_finite_scrubbed_total()` and the
`serving.non_finite_scrubbed` cell of `/api/status`.

Why: `json.dumps` emits the bare tokens `NaN` / `Infinity`, which are NOT
JSON. A browser's `JSON.parse` rejects the WHOLE payload, so one forged or
corrupt node stamp (third-party HTTP JSON is the most hostile input) could
blank the entire map, not just one node.

Two layers, one guarantee:
  * SERVE (the guarantee, any field, any endpoint): every serve module
    serializes through `utils.strict_json.dumps_bytes` — a tree guard below
    bans a bare `json.dumps(` in every module that writes a response.
  * SOURCE (hygiene): `_make_feature` — the one constructor every
    positioned-node parser funnels through — stores no non-finite float, and
    the meshtastic parsers no longer RAISE on a non-finite `lastHeard`.
"""
import json
import math
import os
import re
import sys
import time
from io import BytesIO
from unittest.mock import MagicMock

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
sys.path.insert(0, SRC)

HOSTILE = [float("nan"), float("inf"), float("-inf")]


def _strict_loads(raw: bytes):
    """Parse like a browser: the NaN/Infinity tokens are an error."""
    def _reject(tok):
        raise ValueError(f"non-JSON constant {tok!r} served")
    return json.loads(raw, parse_constant=_reject)


# ── the helper ──────────────────────────────────────────────────────────────

def test_healthy_payload_is_byte_identical_to_json_dumps():
    from utils.strict_json import dumps_bytes
    obj = {"a": [1, 2.5, None, "x", {"b": True}], "c": -0.0, "d": 1e308}
    assert dumps_bytes(obj) == json.dumps(obj).encode()


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_hostile_nested_payload_serves_strict_json(bad):
    from utils.strict_json import dumps_bytes
    obj = {"features": [{"properties": {"snr": bad, "ok": 3.5,
                                        "sensors": [1, bad, (bad, 2)]}}],
           "top": bad}
    out = _strict_loads(dumps_bytes(obj))
    props = out["features"][0]["properties"]
    assert props["snr"] is None and props["ok"] == 3.5
    assert props["sensors"] == [1, None, [None, 2]]
    assert out["top"] is None


def test_scrub_leaves_a_witness_and_a_healthy_payload_does_not():
    from utils import strict_json as map_json
    before = map_json.non_finite_scrubbed_total()
    map_json.dumps_bytes({"x": 1.0})
    assert map_json.non_finite_scrubbed_total() == before
    map_json.dumps_bytes({"x": float("nan"), "y": [float("inf")]})
    assert map_json.non_finite_scrubbed_total() == before + 1   # per response


def test_scrub_does_not_mutate_the_callers_object():
    from utils.strict_json import dumps_bytes
    obj = {"x": [float("nan")]}
    dumps_bytes(obj)
    assert math.isnan(obj["x"][0])      # cached snapshots are shared state


def test_circular_reference_stays_loud():
    # Only the non-finite-float refusal is absorbed (Fable r1 M21 survived).
    from utils.strict_json import dumps_bytes
    a = []
    a.append(a)
    with pytest.raises(ValueError, match="[Cc]ircular"):
        dumps_bytes(a)


def test_dict_and_list_subclasses_are_scrubbed():
    # Fable r1 M26 survived: `type(v) is dict` would skip these.
    from collections import OrderedDict, defaultdict
    from utils.strict_json import dumps_bytes

    class L(list):
        pass
    obj = OrderedDict(a=defaultdict(int, b=float("nan")), c=L([float("inf")]))
    assert _strict_loads(dumps_bytes(obj)) == {"a": {"b": None}, "c": [None]}


def test_non_json_type_still_raises_typeerror():
    # Scrubbing is for non-finite floats ONLY; an unserializable object is a
    # programming error and must stay loud, never be silently nulled.
    from utils.strict_json import dumps_bytes
    with pytest.raises(TypeError):
        dumps_bytes({"x": object()})


# ── the END: served bytes ───────────────────────────────────────────────────

def _handler():
    from utils.map_http_handler import MapRequestHandler
    h = MapRequestHandler.__new__(MapRequestHandler)
    h.headers = {}
    h.wfile = BytesIO()
    h.send_response = MagicMock()
    h.send_header = MagicMock()
    h.end_headers = MagicMock()
    h._send_cors_header = MagicMock()
    return h


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_serve_json_end_is_strict(bad):
    h = _handler()
    h._serve_json({"nodes": [{"id": "!a", "snr": bad, "battery": bad}]})
    out = _strict_loads(h.wfile.getvalue())
    assert out["nodes"][0]["id"] == "!a"          # the node is still served


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_status_end_is_strict_and_carries_the_witness(bad):
    from utils import strict_json as map_json
    def serve():
        h = _handler()
        h.collector = None
        h._get_radio_status_summary = lambda: {"snr": bad}
        h._get_local_radio_config = lambda: {}
        h._read_watchdog_block = lambda: {"age": bad}
        h._read_mini_state_block = lambda: {}
        h._read_claw_state_block = lambda: {}
        h._read_sdr_block = lambda: None
        h._serve_status()
        return _strict_loads(h.wfile.getvalue())

    first = serve()["serving"]["non_finite_scrubbed"]
    second = serve()["serving"]["non_finite_scrubbed"]
    # The cell is read before its own payload serializes: it counts the
    # responses served BEFORE it — so the first hostile status shows next time.
    assert isinstance(second, int) and second == first + 1
    assert map_json.non_finite_scrubbed_total() == second + 1


def test_geojson_builder_end_is_strict():
    from utils._map_node_endpoints import build_geojson_response
    feat = {"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-155.08, 19.7]},
            "properties": {"id": "!a", "network": "meshtastic",
                           "snr": float("nan"), "last_heard": float("inf")}}
    snap = MagicMock()
    snap.geojson = {"type": "FeatureCollection", "features": [feat],
                    "properties": {}}
    collector = MagicMock()
    collector.get_view_preset = MagicMock(return_value=None)
    raw, _gz = build_geojson_response(collector, None, None, None,
                                      10 ** 9, snapshot=snap)
    out = _strict_loads(raw)
    assert [f["properties"]["id"] for f in out["features"]] == ["!a"]


class _FakeWS:
    """A websocket stand-in: records frames, never binds a port."""
    remote_address = ("127.0.0.1", 1)

    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_websocket_history_and_broadcast_frames_are_strict(bad):
    # Fable r1 I-1: node_map.html JSON.parse()s every frame inside a catch
    # that only logs — one hostile message in `_history` made the history
    # frame unparseable for EVERY new connection until it aged out.
    import asyncio
    pytest.importorskip("websockets")
    from utils.websocket_server import MessageWebSocketServer
    s = MessageWebSocketServer()
    s._history.append({"type": "mesh_message",
                       "data": {"from_id": "!a", "snr": bad, "rssi": bad}})
    s._history.append({"type": "mesh_message",
                       "data": {"from_id": "!ok", "snr": 5.0}})
    ws = _FakeWS()
    asyncio.run(s._handle_client(ws))
    frames = [_strict_loads(p) for p in ws.sent]
    hist = [f for f in frames if f.get("type") == "history"][0]
    assert [m["data"]["from_id"] for m in hist["messages"]] == ["!a", "!ok"]

    ws2 = _FakeWS()
    s._clients.add(ws2)
    asyncio.run(s._broadcast_async({"type": "node_update",
                                    "data": {"node_id": "!a", "snr": bad}}))
    assert [_strict_loads(p)["data"]["data"]["snr"] for p in ws2.sent] == [None]


# ── the source layer ────────────────────────────────────────────────────────

@pytest.fixture
def collector(tmp_path, monkeypatch):
    import utils._map_collector_rns as rns_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(rns_mod, "get_real_user_home", lambda: home)
    from utils.map_data_collector import MapDataCollector
    return MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path,
                            enable_history=False)


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_make_feature_stores_no_non_finite_float(collector, bad):
    f = collector._make_feature(
        "!a", "n", 19.7, -155.08, snr=bad, battery=bad, voltage=bad,
        last_seen=bad, last_heard=bad, rssi=bad, temperature=bad,
        humidity=bad, pressure=bad, pm25=bad, co2=bad, iaq=bad,
        channel_utilization=bad, air_util_tx=bad, hops_away=bad)
    json.dumps(f, allow_nan=False)                 # raises on NaN/inf
    p = f["properties"]
    assert p["last_heard"] == 0                    # unknown, never a stamp
    assert p["last_seen"] in ("online", "unknown")


@pytest.mark.parametrize("bad", HOSTILE, ids=repr)
def test_tcp_parsers_do_not_raise_on_a_non_finite_lastheard(collector, bad):
    now = time.time()
    node = {"num": 0xAAAA0001, "user": {"id": "!aaaa0001", "longName": "t"},
            "position": {"latitude": 19.4, "longitude": -155.2},
            "lastHeard": bad}
    f = collector._parse_tcp_node("!aaaa0001", node, now)
    assert f is not None and f["properties"]["is_online"] is False
    json.dumps(f, allow_nan=False)
    info = collector._extract_node_info_without_position("!aaaa0001", node, now)
    assert info is not None
    json.dumps(info, allow_nan=False)


def test_tcp_parsers_keep_a_healthy_int_stamp_an_int(collector):
    # Fable r1 N-4: `finite(...) or 0` turned 1797720181 into 1797720181.0.
    now = time.time()
    stamp = int(now) - 30
    node = {"num": 0xAAAA0002, "user": {"id": "!aaaa0002", "longName": "t"},
            "position": {"latitude": 19.4, "longitude": -155.2},
            "lastHeard": stamp}
    f = collector._parse_tcp_node("!aaaa0002", node, now)
    assert f["properties"]["last_heard"] == stamp
    assert type(f["properties"]["last_heard"]) is int
    info = collector._extract_node_info_without_position("!aaaa0002", node, now)
    assert type(info["last_heard"]) is int


# ── the tree guard ──────────────────────────────────────────────────────────
# Fable r1 12-19 I-2: a line regex walked past `_json.dumps(` (the
# `import json as _json` idiom is live in a sibling mixin) and
# `from json import dumps`. The guard now RESOLVES how each module binds the
# json module, by AST, and flags any call to its dumps/dump.

import ast  # noqa: E402

_SERVE_MARK = re.compile(
    r"wfile\.write\(|_send_prebuilt_json\(|_serve_json\(|_serve_text\("
    r"|websocket\.send\(")


def serve_modules():
    """Every src module that writes a response body or a browser-facing frame,
    or hands one to a serve helper — DERIVED, so a new endpoint module is
    covered the day it lands (hfm #5)."""
    out = []
    for root, _dirs, files in os.walk(SRC):
        for name in sorted(files):
            if not name.endswith(".py") or name == "strict_json.py":
                continue
            path = os.path.join(root, name)
            text = open(path, encoding="utf-8").read()
            if _SERVE_MARK.search(text):
                out.append((os.path.relpath(path, SRC), text))
    return sorted(out)


def bare_dumps_lines(text: str):
    """Line numbers of every call to the json module's dumps/dump, however the
    module was bound (`import json`, `import json as _j`, `from json import
    dumps as d`)."""
    tree = ast.parse(text)
    mod_names, fn_names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "json":
                    mod_names.add(a.asname or "json")
        elif isinstance(node, ast.ImportFrom) and node.module == "json":
            for a in node.names:
                if a.name in ("dumps", "dump", "*"):
                    fn_names.add(a.asname or a.name)
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if (isinstance(f, ast.Attribute) and f.attr in ("dumps", "dump")
                and isinstance(f.value, ast.Name) and f.value.id in mod_names):
            hits.append(node.lineno)
        elif isinstance(f, ast.Name) and (f.id in fn_names
                                          or ("*" in fn_names
                                              and f.id in ("dumps", "dump"))):
            hits.append(node.lineno)
    return sorted(hits)


def test_guard_finds_the_serve_modules():
    names = {n for n, _ in serve_modules()}
    # The derivation must see the known serve modules, or it guards nothing.
    assert {"utils/map_http_handler.py", "utils/_map_node_endpoints.py",
            "utils/_map_status_endpoints.py", "utils/_map_visualization.py",
            "utils/websocket_server.py",
            "utils/_map_fleet_endpoints.py"} <= names


@pytest.mark.parametrize("planted,line", [
    ("import json\ndef f(s):\n    s.wfile.write(json.dumps(x).encode())\n", 3),
    ("def f(s):\n    import json as _json\n    return _json.dumps(x)\n", 3),
    ("from json import dumps\ny = dumps(x)\n", 2),
    ("from json import dumps as d\ny = d(x)\n", 2),
    ("from json import *\ny = dumps(x)\n", 2),
    ("import json\njson.dump(x, s.wfile)\n", 2),
], ids=["plain", "aliased", "from-import", "from-import-as", "star", "dump"])
def test_guard_fires_on_every_spelling(planted, line):
    assert bare_dumps_lines(planted) == [line]


def test_guard_ignores_the_helper_and_loads():
    ok = ("import json\nfrom utils.strict_json import dumps_bytes\n"
          "raw = dumps_bytes(x)\ny = json.loads(raw)\n")
    assert bare_dumps_lines(ok) == []


def test_no_serve_module_calls_bare_json_dumps():
    offenders = {n: bare_dumps_lines(t) for n, t in serve_modules()}
    offenders = {n: ls for n, ls in offenders.items() if ls}
    assert not offenders, (
        "serve modules must serialize through utils.strict_json "
        f"(non-finite floats → null): {offenders}")
