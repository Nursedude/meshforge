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
