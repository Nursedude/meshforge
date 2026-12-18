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
import re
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


# ── round 3 (12-18): ONE print cap for an age stamp_age judged ──────────────
# Reviews of 9d76a42e, 02fafaba and the router-scout slice each recorded the
# same NIT: a finite-but-absurd stamp (±1e300) prints ~300 digits into an
# operator line, and the 10**9 cap that bounds it had been re-typed at each
# reader (stamp_age, kilo, the router-scout probe, its pull) — the same
# "the hole lives in the copies" class stamp_age was built to end. One
# formatter, every printing reader on it, and a guard against the next copy.

CAP_TXT = ">10000000000s"


@pytest.mark.parametrize("s,want", [
    (0, "0s"), (123.7, "123s"), (-5.2, "-5s"),
    # the RTC-less case (a 1970 clock or stamp) prints EXACTLY (r1 NIT-1)
    (1_797_000_000.0, "1797000000s"), (1e9, "1000000000s"),
    # the boundary, float and int, both signs (r1 NIT-6)
    (9_999_999_999.9, "9999999999s"), (1e10, CAP_TXT),
    (10 ** 10 - 1, "9999999999s"), (10 ** 10, CAP_TXT),
    (-9_999_999_999.9, "-9999999999s"), (-1e10, "<-10000000000s"),
    (-(10 ** 10) + 1, "-9999999999s"), (-(10 ** 10), "<-10000000000s"),
    (1e300, CAP_TXT), (10 ** 400, CAP_TXT),
    (-1e300, "<-10000000000s"), (-(10 ** 400), "<-10000000000s"),
    (float("nan"), "?s"), (float("inf"), "?s"), (float("-inf"), "?s"),
    (None, "?s"), (True, "?s"), ("12", "?s"),
])
def test_fmt_secs(s, want):
    from utils.stamp_age import fmt_secs
    assert fmt_secs(s) == want


def test_describe_uses_the_one_cap():
    from utils.stamp_age import FUTURE, describe
    assert CAP_TXT in describe(FUTURE, -1e300)
    assert "1234s" in describe(FUTURE, -1234.0)


def test_kilo_future_detail_is_capped_honestly():
    """min(int(-age), 10**9) printed '1000000000s' — an exact number that
    was false. The cap reads as a bound."""
    from kilo.ingest import _tick_clock_error
    msg = _tick_clock_error(1e300, now=NOW)
    assert CAP_TXT in msg and len(msg) < 300
    assert "1234s ahead" in _tick_clock_error(NOW + 1234, now=NOW)


def test_delivery_view_fmt_age_is_capped():
    from utils.delivery_view import fmt_age
    assert len(fmt_age(1e300)) < 40
    assert CAP_TXT in fmt_age(1e300)
    assert fmt_age(float("nan")).startswith("?")
    assert fmt_age(200000) == "2d old"          # real ages unchanged
    assert fmt_age(20 * 86400) == "20d old"
    assert fmt_age(1_780_000_000) == "20601d old"   # epoch-0: exact (NIT-1)
    assert fmt_age(1e10) == CAP_TXT + " old"     # the boundary (NIT-6)
    assert fmt_age(9_999_999_999) == "115740d old"
    assert fmt_age(-30) == "0s old"             # clamp unchanged


def test_cache_future_warning_is_capped(tmp_path, caplog):
    import logging
    from utils import _map_collector_trackers as t
    p = tmp_path / "node_cache.json"
    t._FUTURE_WARNED.discard(str(p))
    with caplog.at_level(logging.WARNING):
        assert t._future_mtime(p, -1e300) is True
    msg = caplog.records[-1].getMessage()
    assert CAP_TXT in msg and len(msg) < 300


def test_router_scout_probe_stale_detail_is_capped(tmp_path):
    from utils.watchdog_probes_env import probe_router_scout_degraded
    tick = ('{"device": "r", "captured_at": -1e300, "ok": true, '
            '"errors": []}')
    sp = str(tmp_path / "d.json")
    ticks = [("r_tick.json", tick, NOW - 60)]
    probe_router_scout_degraded(ticks=ticks, now=NOW, state_path=sp,
                                declared={})
    sig = probe_router_scout_degraded(ticks=ticks, now=NOW, state_path=sp,
                                      declared={})
    assert sig is not None and CAP_TXT in sig.detail
    assert len(sig.detail) < 600


def test_router_scout_probe_future_detail_is_a_bound(tmp_path):
    from utils.watchdog_probes_env import probe_router_scout_degraded
    tick = ('{"device": "r", "captured_at": 1e300, "ok": true, '
            '"errors": []}')
    sp = str(tmp_path / "d.json")
    ticks = [("r_tick.json", tick, NOW - 60)]
    probe_router_scout_degraded(ticks=ticks, now=NOW, state_path=sp,
                                declared={})
    sig = probe_router_scout_degraded(ticks=ticks, now=NOW, state_path=sp,
                                      declared={})
    assert sig is not None and CAP_TXT in sig.detail


# The guard. r1 NIT-2/3/4: a list of import spellings and literal spellings
# missed `import utils.stamp_age as _sa`, relative imports, `1e+9`, `1.0e9`,
# `int(1E9)`, `pow(10, 9)` — a guard covering PART of the tree is the one
# shape the 12-18 NIT measurement saw escalate. So: any file that NAMES
# stamp_age is a reader (noise over blindness); every numeric token is
# EVALUATED, not spelled; the old 1e9 cap counts as a copy too; comments are
# ignored; a deliberate non-age use opts out per line with `noqa: age-cap`.
_NUM_TOKEN = re.compile(r"(?<![\w.])\d[\d_]*(?:\.\d*)?(?:[eE][+-]?\d+)?")
_CAP_EXPR = re.compile(
    r"\b10\s*\*\*\s*(?:9|10)\b|\b1000\s*\*\*\s*3\b"
    r"|\bpow\(\s*10\s*,\s*(?:9|10)\s*\)")
_CAP_VALUES = (1e9, 1e10)


def _line_retypes_cap(line: str) -> bool:
    if "noqa: age-cap" in line.lower():
        return False
    code = line.split("#", 1)[0]
    if _CAP_EXPR.search(code):
        return True
    for tok in _NUM_TOKEN.findall(code):
        try:
            if float(tok.replace("_", "")) in _CAP_VALUES:
                return True
        except (ValueError, OverflowError):
            continue
    return False


def _cap_retypes(root):
    """Files under root/src and root/scripts that name stamp_age and
    re-type the cap (stamp_age.py itself excepted)."""
    offenders = []
    for base in ("src", "scripts"):
        for p in sorted((root / base).rglob("*.py")):
            if p.name == "stamp_age.py":
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            if not re.search(r"\bstamp_age\b", text):
                continue
            if any(_line_retypes_cap(ln) for ln in text.splitlines()):
                offenders.append(str(p.relative_to(root)))
    return offenders


def test_no_reader_of_stamp_age_retypes_the_cap():
    """THE guard (hfm #5): a file that takes its age from stamp_age prints
    it through fmt_secs — it never re-types the cap. Four copies existed
    before this; the next one fails here, not in a review NIT."""
    from pathlib import Path
    assert _cap_retypes(Path(__file__).resolve().parent.parent) == []


@pytest.mark.parametrize("typed", [
    "min(int(-age), 10**9)", "x = 10 ** 9", "1e9", "1E9", "int(1E9)",
    "1e+9", "1.0e9", "1e09", "10e8", "1_000_000_000", "1000000000",
    "pow(10, 9)", "1000**3", "10**10", "1e10", "10_000_000_000",
])
def test_the_cap_guard_catches_every_spelling(typed):
    assert _line_retypes_cap(typed), typed


@pytest.mark.parametrize("clean", [
    "age = now - ts", "x = 1e8", "n = 999_999_999", "y = 10**8",
    "z = 1e9  # noqa: age-cap  (ns→s, not the age cap)",
    "# the old cap was 1e9", "v = 2e9",
])
def test_the_cap_guard_ignores_non_caps(clean):
    assert not _line_retypes_cap(clean), clean


def test_the_cap_guard_walk_can_fail(tmp_path):
    """r1 NIT-3: the walk + the name-AND-literal logic, by a planted tree."""
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    plants = {
        "src/pkg/a.py": "import utils.stamp_age as _sa\nX = 1e+9\n",
        "src/pkg/b.py": "from .stamp_age import fmt_secs\nY = pow(10, 9)\n",
        "scripts/c.py": "from utils import paths, stamp_age\nZ = 10**10\n",
        "src/pkg/d.py": "X = 1e9\n",                       # no stamp_age
        "src/pkg/e.py": "from utils import stamp_age\nN = 1e9  # noqa: age-cap\n",
        "src/utils/stamp_age.py": "AGE_PRINT_CAP_S = 1e10\n",  # the source
    }
    for rel, body in plants.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(body)
    assert sorted(_cap_retypes(tmp_path)) == [
        "scripts/c.py", "src/pkg/a.py", "src/pkg/b.py"]


def test_stamp_age_is_byte_identical_tracked_in_parity_check():
    """The MeshAnchor copy is byte-identical by intent; without a
    parity_check entry nothing would notice it drift."""
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "parity_check_mod", root / "scripts" / "parity_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "src/utils/stamp_age.py" in mod.BYTE_IDENTICAL


# ── wan_path details name the STAMP, never an age (cap-seam r2 IMPORTANT) ───
# Every condition detail is re-rendered each 30 s tick and the mini brief
# prints it (engine last_detail → brief "Still active now"). A detail that
# embeds an age differs every tick and defeats the brief's unchanged-skip,
# the SD-wear guard 0e5d1dd0 restored for the END line. r2 measured the
# 1e10 cap fold turning a 1970 box's future reason from a constant into an
# exact, per-tick age: brief rewrites 1/6 → 6/6.

@pytest.mark.parametrize("ts,want", [
    (True, "an unrepresentable time"), ("1800000000", "an unrepresentable time"),
    (None, "an unrepresentable time"), (float("nan"), "an unrepresentable time"),
    (float("inf"), "an unrepresentable time"), (1e300, "an unrepresentable time"),
    (-1e300, "an unrepresentable time"), (10 ** 400, "an unrepresentable time"),
])
def test_stamp_label_never_raises(ts, want):
    from utils.stamp_age import stamp_label
    assert stamp_label(ts) == want


def test_stamp_label_names_the_stamp_with_its_year():
    import datetime as _dt
    from utils.stamp_age import stamp_label
    want = _dt.datetime.fromtimestamp(NOW).strftime("%Y-%m-%d %H:%M")
    assert stamp_label(NOW) == want
    assert stamp_label(int(NOW)) == want


T0 = 1_797_000_000.0


def _wan(tmp_path, gen, *, status="fail", trace_gen=None):
    from mini_dudeai.sources.wan_path import WanPathSource
    lp = tmp_path / "wan_path.json"
    lp.write_text(json.dumps({"generated_at": gen, "status": status,
                              "cause": "transit", "message": "m"}))
    tp = tmp_path / "wan_trace.json"
    if trace_gen is not None:
        tp.write_text(json.dumps({"generated_at": trace_gen,
                                  "summary": "loss at hop 3"}))
    return WanPathSource(ladder_path=str(lp), trace_path=str(tp))


def _details_at(monkeypatch, src, now):
    from types import SimpleNamespace
    from mini_dudeai.sources import wan_path as wp
    monkeypatch.setattr(wp, "time", SimpleNamespace(time=lambda: now))
    return [c.detail for c in src.collect()]


@pytest.mark.parametrize("now,gen,trace_gen", [
    (T0, T0 - 7200, None),               # stale
    (T0, T0 + 5000, None),               # future (small)
    (100_000.0, T0, None),               # a 1970 box reading a real stamp
    (T0, T0 + 2.2e10, None),             # future past the print cap
    (T0, -1e300, None),                  # absurd but finite → stale
    (T0, "x", None),                     # malformed
    (T0, T0 - 60, T0 - 300),             # fresh fail + latest trace
    (T0, T0 - 60, T0 + 5000),            # fresh fail + future trace
    (T0, T0 - 60, T0 - 7200),            # fresh fail + HISTORICAL trace
])
def test_wan_path_details_are_tick_stable(tmp_path, monkeypatch, now, gen,
                                          trace_gen):
    """THE gate: unchanged inputs → byte-identical details across ticks."""
    src = _wan(tmp_path, gen, trace_gen=trace_gen)
    seen = [_details_at(monkeypatch, src, now + dt) for dt in (0, 30, 600)]
    assert seen[0], seen
    assert seen[0] == seen[1] == seen[2], seen


def test_wan_path_stale_names_the_stamp(tmp_path, monkeypatch):
    from utils.stamp_age import stamp_label
    d = _details_at(monkeypatch, _wan(tmp_path, T0 - 7200), T0)[0]
    assert "last ran %s (more than 25 min ago)" % stamp_label(T0 - 7200) in d


def test_wan_path_future_names_the_stamp(tmp_path, monkeypatch):
    from utils.stamp_age import stamp_label
    d = _details_at(monkeypatch, _wan(tmp_path, T0), 100_000.0)[0]
    assert ("stamped %s, in the future (more than 900s ahead"
            % stamp_label(T0)) in d
    assert "box clock went backward?" in d


def test_wan_path_absurd_stamps_stay_short(tmp_path, monkeypatch):
    for gen in (-1e300, T0 + 1e300):
        d = _details_at(monkeypatch, _wan(tmp_path, gen), T0)[0]
        assert "an unrepresentable time" in d and len(d) < 400, d


def test_wan_path_trace_names_its_stamp(tmp_path, monkeypatch):
    from utils.stamp_age import stamp_label
    d = _details_at(monkeypatch, _wan(tmp_path, T0 - 60,
                                      trace_gen=T0 - 300), T0)[0]
    assert "latest trace (from %s): loss at hop 3" % stamp_label(T0 - 300) in d
