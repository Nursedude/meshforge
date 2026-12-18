"""A future-stamped record is a clock artifact, never "fresh" (hfm #6).

RTC-less Pis forge wall-clock: after a power cut the clock can come back
BEHIND the last record's stamp until NTP steps. Then ``now - ts`` is negative
and every ``age > window`` test passes the corpse as current. The watchdog's
gateway-state reader already refuses this (judge_gateway_state: "future").
Non-author review 2026-12-17 (17d6f49b) found three readers that did not:

- mini_dudeai.brief.read_delivery_snapshot — printed confirmation_rate from a
  file stamped 3000 s in the future;
- fleet_dup_view.classify_box_view — ``max(0, now - ts)`` clamped it to
  age 0 → "covered" → a JOIN input (and a NaN ts did the same);
- _map_collector_trackers._collect_mqtt — mtime age < 300 with a negative
  age served the MQTT cache as fresh.

The tolerance is the watchdog's (one constant, test-pinned — hfm #5).
"""
import json
import os
import time
from unittest.mock import patch

import pytest

NOW = 1_800_000_000.0


# ── mini_dudeai.brief ────────────────────────────────────────────────────────

def _snap_file(tmp_path, ts):
    p = tmp_path / "delivery_snapshot.json"
    p.write_text(json.dumps({"schema": 1, "host": "h", "ts": ts,
                             "snapshot": {"confirmation_rate": 0.5}}))
    return str(p)


def test_brief_refuses_a_future_stamped_snapshot(tmp_path):
    from mini_dudeai.brief import read_delivery_snapshot
    snap, err = read_delivery_snapshot(_snap_file(tmp_path, NOW + 3000), NOW)
    assert snap is None
    assert err and "future" in err


def test_brief_tolerates_small_forward_skew(tmp_path):
    from mini_dudeai.brief import read_delivery_snapshot
    snap, err = read_delivery_snapshot(_snap_file(tmp_path, NOW + 60), NOW)
    assert err is None and snap == {"confirmation_rate": 0.5}


def test_brief_refuses_a_non_finite_ts(tmp_path):
    """Python's json accepts NaN; a NaN age fails every comparison → fresh."""
    from mini_dudeai.brief import read_delivery_snapshot
    p = tmp_path / "delivery_snapshot.json"
    p.write_text('{"ts": NaN, "snapshot": {"confirmation_rate": 0.5}}')
    snap, err = read_delivery_snapshot(str(p), NOW)
    assert snap is None and err


def test_brief_future_slop_is_the_watchdog_s():
    from mini_dudeai import brief as b
    g = pytest.importorskip("utils.watchdog_probes_gateway")
    assert b.END_FUTURE_SLOP_S == g._DELIVERY_SNAPSHOT_FUTURE_SLOP_S


# ── utils.fleet_dup_view ─────────────────────────────────────────────────────

def _item(ts):
    return {"host": "moc", "error": None,
            "state": {"schema": 1, "host": "moc", "ts": ts,
                      "content_id_view": {}, "unconfirmable_sent": 0}}


def test_dup_view_future_stamped_box_is_a_gap_not_covered():
    from utils.fleet_dup_view import classify_box_view
    out = classify_box_view(_item(NOW + 3000), now=NOW, fresh_window_s=600)
    assert out["status"] == "future"
    assert "clock" in out["reason"]


def test_dup_view_small_forward_skew_is_still_covered():
    from utils.fleet_dup_view import classify_box_view
    out = classify_box_view(_item(NOW + 60), now=NOW, fresh_window_s=600)
    assert out["status"] == "covered"


@pytest.mark.parametrize("ts", [float("nan"), float("inf"), 10 ** 400])
def test_dup_view_non_finite_ts_is_malformed(ts):
    from utils.fleet_dup_view import classify_box_view
    out = classify_box_view(_item(ts), now=NOW, fresh_window_s=600)
    assert out["status"] == "malformed"


def test_dup_view_future_slop_is_the_watchdog_s():
    from utils import fleet_dup_view as v
    g = pytest.importorskip("utils.watchdog_probes_gateway")
    assert v.FUTURE_SLOP_S == g._DELIVERY_SNAPSHOT_FUTURE_SLOP_S


# ── utils._map_collector_trackers (MQTT cache fallback) ─────────────────────

def _collector(tmp_path):
    from utils.map_data_collector import MapDataCollector
    home = tmp_path / "home"
    cfg = home / ".config" / "meshforge"
    cfg.mkdir(parents=True)
    with patch("utils.map_data_collector.get_real_user_home",
               return_value=home):
        return MapDataCollector(cache_dir=tmp_path / "cache",
                                enable_history=False, config_dir=cfg)


def _mqtt_cache(c, mtime):
    c._cache_dir.mkdir(parents=True, exist_ok=True)
    p = c._cache_dir / "mqtt_nodes.json"
    p.write_text(json.dumps({"type": "FeatureCollection",
                             "features": [{"id": "!a"}]}))
    os.utime(p, (mtime, mtime))
    return p


def _collect(c):
    with patch("utils.map_data_collector.get_local_subscriber",
               return_value=None):
        return c._collect_mqtt()


def test_mqtt_cache_with_a_future_mtime_is_not_served(tmp_path):
    c = _collector(tmp_path)
    _mqtt_cache(c, time.time() + 3000)
    assert _collect(c) == []


def test_mqtt_cache_fresh_mtime_is_served(tmp_path):
    """Control: the same cache, honestly stamped, is used."""
    c = _collector(tmp_path)
    _mqtt_cache(c, time.time() - 10)
    assert _collect(c) == [{"id": "!a"}]


def test_mqtt_cache_future_slop_is_the_watchdog_s():
    from utils import _map_collector_trackers as t
    g = pytest.importorskip("utils.watchdog_probes_gateway")
    assert t.MQTT_CACHE_FUTURE_SLOP_S == g._DELIVERY_SNAPSHOT_FUTURE_SLOP_S


def test_mqtt_cache_small_forward_skew_is_served(tmp_path):
    c = _collector(tmp_path)
    _mqtt_cache(c, time.time() + 60)
    assert _collect(c) == [{"id": "!a"}]


def test_mqtt_cache_older_than_the_window_is_not_served(tmp_path):
    """Review r1 surviving mutant: the upper bound is pinned too."""
    c = _collector(tmp_path)
    _mqtt_cache(c, time.time() - 3600)
    assert _collect(c) == []


# ── round 2 (12-18): the rest of the class, through ONE helper ──────────────
# Recorded by the b034e928 review: the same future-ts hole lived in the
# /fleet/dups + /fleet/wan freshness axes, delivery_view (NaN served,
# 10**400 raised), kilo claw/scout ingest (a future tick lands readings that
# read fresh until the clock catches up) and the trackers' node/rns cache
# age gates. Six copies of one comparison → one reader rule (utils.stamp_age).

@pytest.mark.parametrize("ts,want", [
    (NOW - 10, "ok"), (NOW + 60, "ok"), (NOW + 3000, "future"),
    (float("nan"), "malformed"), (float("inf"), "malformed"),
    (float("-inf"), "malformed"), (10 ** 400, "malformed"),
    (True, "malformed"), ("1800000000", "malformed"), (None, "malformed"),
])
def test_stamp_age_classifies(ts, want):
    from utils.stamp_age import stamp_age
    status, age = stamp_age(ts, NOW)
    assert status == want
    assert (age is None) == (want == "malformed")


def test_stamp_age_slop_is_the_watchdog_s_and_every_copy_s():
    """hfm #5 — the copies that predate the helper are pinned to it."""
    from utils import stamp_age as sa
    from utils import fleet_dup_view, _map_collector_trackers as t
    from mini_dudeai import brief
    g = pytest.importorskip("utils.watchdog_probes_gateway")
    assert sa.FUTURE_SLOP_S == g._DELIVERY_SNAPSHOT_FUTURE_SLOP_S
    assert sa.FUTURE_SLOP_S == fleet_dup_view.FUTURE_SLOP_S
    assert sa.FUTURE_SLOP_S == t.MQTT_CACHE_FUTURE_SLOP_S
    assert sa.FUTURE_SLOP_S == brief.END_FUTURE_SLOP_S


# ── map /fleet/dups + /fleet/wan freshness axis ─────────────────────────────

def _endpoint_handler():
    from utils.map_http_handler import MapRequestHandler
    h = MapRequestHandler.__new__(MapRequestHandler)
    cap = {}
    h._serve_json = (lambda payload, status=200, **kw:
                     cap.update(payload=payload, status=status))
    h._cap = cap
    return h


def _serve_dups(tmp_path, monkeypatch, raw):
    import utils.fleet_dup_collector as col
    p = tmp_path / "r.json"
    p.write_text(raw)
    monkeypatch.setattr(col, "rollup_state_path", lambda: p)
    h = _endpoint_handler()
    h._serve_fleet_dups()
    return h._cap


@pytest.mark.parametrize("gen", ["time.time() + 3000", "NaN", "Infinity",
                                 "1" + "0" * 400])
def test_fleet_dups_future_or_nonfinite_rollup_is_stale(tmp_path, monkeypatch,
                                                        gen):
    if gen.startswith("time"):
        gen = repr(time.time() + 3000)
    cap = _serve_dups(tmp_path, monkeypatch,
                      '{"status": "ok", "fleet_duplicate_pairs": 0, '
                      '"generated_at": %s}' % gen)
    assert cap["status"] == 200
    fr = cap["payload"]["freshness"]
    assert fr["stale"] is True and fr.get("reason")
    assert fr["clock"] in ("future", "malformed")   # fleet.html staleAge key
    # the served body must stay strict JSON (no NaN age)
    json.dumps(cap["payload"], allow_nan=False)


def test_fleet_dups_small_forward_skew_is_fresh(tmp_path, monkeypatch):
    cap = _serve_dups(tmp_path, monkeypatch, json.dumps(
        {"status": "ok", "generated_at": time.time() + 60}))
    assert cap["payload"]["freshness"]["stale"] is False
    assert "clock" not in cap["payload"]["freshness"]


def _serve_wan(tmp_path, monkeypatch, gen, trace_gen=None):
    import utils.wan_path as wp
    import utils.wan_autotrace as wa
    p = tmp_path / "wan.json"
    p.write_text('{"verdict": "clean", "generated_at": %s}' % gen)
    monkeypatch.setattr(wp, "state_path", lambda: p)
    monkeypatch.setattr(wp, "read_history", lambda *a, **k: [])
    tr = None if trace_gen is None else {"generated_at": trace_gen}
    monkeypatch.setattr(wa, "read_trace_state", lambda *a, **k: tr)
    h = _endpoint_handler()
    h._serve_fleet_wan()
    return h._cap


@pytest.mark.parametrize("gen", ["FUTURE", "NaN", "1" + "0" * 400])
def test_fleet_wan_future_or_nonfinite_state_is_stale(tmp_path, monkeypatch,
                                                      gen):
    if gen == "FUTURE":
        gen = repr(time.time() + 3000)
    cap = _serve_wan(tmp_path, monkeypatch, gen)
    assert cap["status"] == 200
    fr = cap["payload"]["freshness"]
    assert fr["stale"] is True and fr.get("reason")
    assert fr["clock"] in ("future", "malformed")   # fleet.html staleAge key
    json.dumps(cap["payload"], allow_nan=False)


def test_fleet_wan_future_trace_is_stale(tmp_path, monkeypatch):
    cap = _serve_wan(tmp_path, monkeypatch, repr(time.time()),
                     trace_gen=time.time() + 3000)
    assert cap["payload"]["freshness"]["stale"] is False  # control: state ok
    assert "clock" not in cap["payload"]["freshness"]
    assert cap["payload"]["trace"]["freshness"]["stale"] is True
    assert cap["payload"]["trace"]["freshness"]["clock"] == "future"


def test_fleet_page_reads_the_clock_key_at_every_stale_age():
    """r2 IMPORTANT: server key and page reader share ``clock`` with nothing
    tying them (hfm #5). Reverting staleAge's clock branch, or a STALE call
    site going back to fmtAge, brings back "STALE 0s" for a future stamp."""
    import re
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "web" / "fleet.html"
            ).read_text(encoding="utf-8")
    m = re.search(r"function staleAge\(fr\) \{(.*?)\n    \}", html, re.S)
    assert m, "staleAge() not found in web/fleet.html"
    body = m.group(1)
    # the GUARD itself, not just a mention (r3 drill: `if (false)` kept
    # esc(fr.clock) and passed a looser pin)
    assert re.search(r"if \(fr && fr\.clock\) return", body), body
    assert "esc(fr.clock)" in body and "esc(fr.reason" in body
    assert "STALE ' + staleAge(fr)" in html
    assert "(fr.stale ? ' (STALE ' : ' (') +\n            staleAge(fr)" in html
    assert "STALE ' + fmtAge(" not in html


def test_fleet_wan_fresh_trace_is_fresh(tmp_path, monkeypatch):
    cap = _serve_wan(tmp_path, monkeypatch, repr(time.time()),
                     trace_gen=time.time() - 10)
    assert cap["payload"]["trace"]["freshness"]["stale"] is False


# ── delivery_view published envelopes ───────────────────────────────────────

@pytest.mark.parametrize("ts", ["NaN", "Infinity", "1" + "0" * 400])
def test_delivery_view_nonfinite_ts_is_misshaped_not_served(tmp_path, ts):
    from utils import delivery_view as dv
    p = tmp_path / "snap.json"
    p.write_text('{"ts": %s, "snapshot": {"confirmation_rate": 0.5}}' % ts)
    body, age, why = dv._read_published(str(p), "snapshot", NOW)
    assert body is None and age is None and "misshaped" in why


# ── kilo claw / scout ingest ────────────────────────────────────────────────

def _kilo_tick(tmp_path, captured_at, name="claw_last_tick.json"):
    p = tmp_path / name
    p.write_text('{"device": "dudeclaw-99", "captured_at": %s, "ok": true, '
                 '"device_info": {"heap_free_bytes": 1, "uptime_s": 2}}'
                 % captured_at)
    return str(p)


@pytest.mark.parametrize("which", ["claw", "scout"])
@pytest.mark.parametrize("cap", ["FUTURE", "NaN", "1" + "0" * 400])
def test_kilo_future_or_nonfinite_tick_lands_nothing(tmp_path, which, cap):
    from kilo import ingest, store
    future = cap == "FUTURE"
    if future:
        cap = repr(time.time() + 3000)
    conn = store.open_db(str(tmp_path / "kilo.db"))
    fn = ingest.collect_claw if which == "claw" else ingest.collect_scout
    leg = fn(conn, [], tick_path=_kilo_tick(tmp_path, cap))
    assert leg["state"] == "error" and leg["ok"] is False
    assert leg["readings_written"] == 0
    assert leg["error"]
    if future:
        # the stamp is the device's clock — never blame this box (r1 nit)
        assert "either clock may be wrong" in leg["error"]
    json.dumps(leg, allow_nan=False)


def test_kilo_small_forward_skew_tick_still_lands(tmp_path):
    from kilo import ingest, store
    conn = store.open_db(str(tmp_path / "kilo.db"))
    leg = ingest.collect_claw(
        conn, [], tick_path=_kilo_tick(tmp_path, repr(time.time() + 60)))
    assert leg["state"] == "ok" and leg["readings_written"] > 0


# ── trackers node_cache / rns cache age gates ───────────────────────────────

@pytest.mark.parametrize("future", [True, False])
def test_node_cache_gate_refuses_a_future_mtime(tmp_path, future):
    home = tmp_path / "home"
    cfg = home / ".config" / "meshforge"
    cfg.mkdir(parents=True)
    p = cfg / "node_cache.json"
    p.write_text(json.dumps({"nodes": [{
        "id": "!a", "name": "a", "last_seen": time.time() - 5,
        "latitude": 19.5, "longitude": -155.5}]}))
    m = time.time() + (3000 if future else -10)
    os.utime(p, (m, m))
    from utils.map_data_collector import MapDataCollector
    with patch("utils.map_data_collector.get_real_user_home",
               return_value=home), \
         patch("utils._map_collector_trackers.get_real_user_home",
               return_value=home, create=True):
        c = MapDataCollector(cache_dir=tmp_path / "cache",
                             enable_history=False, config_dir=cfg)
        feats = c._collect_node_tracker()
    assert (feats == []) is future


def test_future_mtime_warns_once_per_episode(tmp_path, caplog):
    """hfm #9 witness without SD journal spam: one WARNING per episode,
    re-armed by a sane read."""
    import logging
    from utils import _map_collector_trackers as t
    p = tmp_path / "rns_nodes.json"
    t._FUTURE_WARNED.discard(str(p))
    with caplog.at_level(logging.WARNING, logger=t.__name__):
        assert t._future_mtime(p, -3000) is True
        assert t._future_mtime(p, -3000) is True
        assert t._future_mtime(p, -60) is False      # sane → re-armed
        assert t._future_mtime(p, -3000) is True
    warns = [r for r in caplog.records if "in the future" in r.getMessage()]
    assert len(warns) == 2


# ── r1 review folds (Fable 12-18) ───────────────────────────────────────────

def test_stamp_age_overflowing_age_is_malformed_and_describe_never_raises():
    from utils.stamp_age import FUTURE, MALFORMED, describe, stamp_age
    assert stamp_age(1e308, -1e308) == (MALFORMED, None)
    assert describe(FUTURE, float("-inf"))           # no OverflowError
    assert describe(FUTURE, None)
    status, age = stamp_age(1e308, NOW)
    assert status == FUTURE
    assert len(describe(status, age)) < 120          # no 309-digit reason


def test_fleet_dups_small_skew_age_is_never_negative(tmp_path, monkeypatch):
    cap = _serve_dups(tmp_path, monkeypatch, json.dumps(
        {"status": "ok", "generated_at": time.time() + 60}))
    assert cap["payload"]["freshness"]["age_s"] >= 0


@pytest.mark.parametrize("future", [True, False])
def test_rns_cache_gate_refuses_a_future_mtime(tmp_path, future):
    home = tmp_path / "home"
    cfg = home / ".config" / "meshforge"
    cfg.mkdir(parents=True)
    rns = tmp_path / "rns_nodes.json"
    rns.write_text(json.dumps({"nodes": [{
        "id": "abcd", "name": "r", "last_seen": time.time() - 5,
        "latitude": 19.5, "longitude": -155.5}]}))
    m = time.time() + (3000 if future else -10)
    os.utime(rns, (m, m))
    from utils.map_data_collector import MapDataCollector
    from utils.paths import MeshForgePaths
    with patch("utils.map_data_collector.get_real_user_home",
               return_value=home), \
         patch.object(MeshForgePaths, "rns_nodes_cache_path",
                      return_value=rns):
        c = MapDataCollector(cache_dir=tmp_path / "cache",
                             enable_history=False, config_dir=cfg)
        feats = c._collect_node_tracker()
    assert (feats == []) is future


@pytest.mark.parametrize("probe", ["probe_gateway_dup_degraded",
                                   "probe_gateway_dual_homed_exposure"])
@pytest.mark.parametrize("fresh,want", [
    ({"stale": True, "clock": "future",
      "reason": "stamped 3000s in the future — x"}, "stamped 3000s"),
    ({"stale": True}, "collector cron dead"),
])
def test_dups_probes_say_why_the_rollup_is_stale(tmp_path, probe, fresh, want):
    """Both /fleet/dups consumers carry freshness.reason (r1 F2/F3)."""
    import io
    gw = pytest.importorskip("utils.watchdog_probes_gateway")
    body = json.dumps({"status": "ok", "fleet_duplicate_pairs": 0,
                       "dual_homed_recipient_hashes": [],
                       "freshness": fresh}).encode()
    seen = []
    with patch.object(gw, "urlopen", return_value=io.BytesIO(body)), \
         patch.object(gw, "note_disposition",
                      side_effect=lambda cls, d, reason="", **k:
                      seen.append((cls, d, reason))), \
         patch.object(gw, "operator_cron_wired", return_value=True):
        kw = ({"debounce_path": str(tmp_path / "d.json")}
              if probe == "probe_gateway_dup_degraded"
              else {"state_path": str(tmp_path / "s.json")})
        assert getattr(gw, probe)(**kw) is None
    reasons = [r for _c, d, r in seen if d == "indeterminate"]
    assert reasons and want in reasons[-1], seen


# ── brief reason text is stable across ticks (12-18, SD) ────────────────────

@pytest.mark.parametrize("offset", [-3000.0, 3000.0])   # stale, future
def test_brief_reason_is_identical_across_ticks(tmp_path, offset):
    """The reason used to embed int(age), which changes every tick: the
    brief's unchanged-skip (an SD-wear guard) then rewrote the brief every
    30 s for as long as the record stayed stale. The record's own stamp is
    stable; the age is not."""
    from mini_dudeai.brief import read_delivery_snapshot
    path = _snap_file(tmp_path, NOW + offset)
    _s1, e1 = read_delivery_snapshot(path, NOW)
    _s2, e2 = read_delivery_snapshot(path, NOW + 30)
    assert e1 and e1 == e2
    assert ("future" in e1) is (offset > 0)
    assert ("stale" in e1) is (offset < 0)
