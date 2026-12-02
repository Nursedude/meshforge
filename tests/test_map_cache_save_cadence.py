"""the SoT lab Pi SD-card writes — the map's last-known cache has ONE writer
(the map service) and is written at most once per ``CACHE_SAVE_MIN_INTERVAL_S``.

MEASURED 2026-12-02 08:57–09:12 HST on the SoT lab Pi (map PID 56008, strace -s 0
+ /proc/<pid>/io every 10 s, 15 min): four ~29 MB write bursts, each one a full
``map_nodes.geojson.tmp`` write + fsync (29.9 MB in ~3,650 write() calls);
``node_history.db`` + WAL took ~270 KB per cycle. ≈ 11–13 GB/day from one
fallback file, on a 128 GB SD card already stalling 1.5–9.5 s per write.

Acceptance (written before code; r1 review folded):
  1. Owner: the first save writes; saves inside the interval write nothing;
     once the interval elapses the LATEST snapshot is written.
  2. Monotonic interval (honest_failure_modes #6).
  3. A failed write is counted and arms the interval (no 30 MB retry per
     cycle on a full card).
  4. Non-owner collectors (exporters, TUI fallbacks) never write; only the
     map service constructs an owner. Refuse by default.
  5. In-process replay serves the latest snapshot (a copy), not the
     possibly-older disk file; ``flush`` writes it once on service stop.
  6. Unique temp per write, file mode 0644 kept.
  7. /api/status carries ``cache_persist`` (over HTTP, not a grep).
  r2 (Fable, by running): 8. age is the SNAPSHOT's — a stop-flush of an old
     held snapshot is stamped with its collection time, so a restart replays
     it as old; both load branches expire at 24 h. 9. the owner sweeps temps a
     killed write left. 10. the write is fsynced.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from utils import _map_last_known_cache as lkc
from utils._map_last_known_cache import CACHE_SAVE_MIN_INTERVAL_S, LastKnownCache
from utils.map_data_collector import MapDataCollector

# the live-HTTP server + collector fixtures (radio probes stubbed) live with H3
from tests.test_map_request_never_waits_on_collect import (  # noqa: F401
    _get, collector, server)


def _geo(n, online=True):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature",
         "geometry": {"type": "Point", "coordinates": [-155.0, 19.4]},
         "properties": {"id": f"!{i:08x}", "network": "meshtastic",
                        "is_online": online}}
        for i in range(n)]}


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(lkc, "_monotonic", c)   # the seam, not time.monotonic
    return c


@pytest.fixture
def owner(tmp_path):
    return LastKnownCache(tmp_path / "map_nodes.geojson", persist=True)


def _on_disk(cache):
    return len(json.loads(cache.path.read_text())["features"])


def _stats(cache):
    st = cache.stats()
    return st["saves"], st["skipped"], st["errors"]


# ── 1/2. cadence ────────────────────────────────────────────────────────────

def test_interval_is_longer_than_a_collect_cycle():
    assert CACHE_SAVE_MIN_INTERVAL_S >= 15 * 60


def test_first_save_writes_then_inside_interval_skips(owner, clock):
    owner.save(_geo(3))
    assert _on_disk(owner) == 3
    clock.t += CACHE_SAVE_MIN_INTERVAL_S - 1
    owner.save(_geo(7))
    assert _on_disk(owner) == 3
    assert _stats(owner) == (1, 1, 0)


def test_after_interval_the_latest_snapshot_is_written(owner, clock):
    owner.save(_geo(3))
    clock.t += 60
    owner.save(_geo(5))
    clock.t += CACHE_SAVE_MIN_INTERVAL_S
    owner.save(_geo(9))
    assert _on_disk(owner) == 9
    assert _stats(owner) == (2, 1, 0)


def test_wall_clock_step_does_not_unleash_writes(owner, clock, monkeypatch):
    owner.save(_geo(3))
    real = lkc._wall
    monkeypatch.setattr(lkc, "_wall", lambda: real() + 86400)
    owner.save(_geo(7))
    assert _on_disk(owner) == 3


# ── 3. failure ──────────────────────────────────────────────────────────────

def test_failed_write_is_counted_and_arms_the_interval(owner, clock):
    with patch.object(lkc.os, "replace", side_effect=OSError("ENOSPC")):
        owner.save(_geo(3))
    assert not owner.path.exists()
    assert _stats(owner) == (0, 0, 1)
    owner.save(_geo(4))                      # same window: NOT another 30 MB try
    assert not owner.path.exists()
    assert _stats(owner) == (0, 1, 1)
    assert not list(owner.path.parent.glob("*.tmp"))   # temp cleaned up
    clock.t += CACHE_SAVE_MIN_INTERVAL_S
    owner.save(_geo(5))
    assert _on_disk(owner) == 5


# ── 4. one writer ───────────────────────────────────────────────────────────

def test_non_owner_never_writes(tmp_path, clock):
    c = LastKnownCache(tmp_path / "map_nodes.geojson")     # default
    c.save(_geo(3))
    assert c.flush() is True
    assert not c.path.exists()
    assert c.stats()["owner"] is False


def _collector(tmp_path, **kw):
    fake_home = tmp_path / "home"
    cfg = fake_home / ".config" / "meshforge"
    cfg.mkdir(parents=True, exist_ok=True)
    with patch("utils.map_data_collector.get_real_user_home", return_value=fake_home):
        return MapDataCollector(cache_dir=tmp_path / "cache",
                                enable_history=False, config_dir=cfg, **kw)


def test_a_plain_collector_is_not_the_owner(tmp_path):
    c = _collector(tmp_path)
    c._save_cache(_geo(3))
    assert not c._cache_file.exists()


def test_only_the_map_service_constructs_an_owner():
    import pathlib
    import re
    src = pathlib.Path(__file__).resolve().parent.parent / "src"
    owners = sorted(str(p.relative_to(src)) for p in src.rglob("*.py")
                    if re.search(r"persist_cache\s*=\s*True",
                                 p.read_text(errors="ignore")))
    assert owners == ["utils/map_data_service.py"]


def test_map_service_collector_is_the_owner(tmp_path):
    from utils.map_data_service import MapServer
    (tmp_path / "cfg").mkdir()
    srv = MapServer(port=0, cache_dir=tmp_path / "cache", config_dir=tmp_path / "cfg")
    assert srv.collector.get_cache_persist_stats()["owner"] is True


# ── 5. replay + flush ───────────────────────────────────────────────────────

def test_replay_serves_the_latest_snapshot_as_a_copy(owner, clock):
    owner.save(_geo(3))
    clock.t += 60
    latest = _geo(8)
    owner.save(latest)                       # held, not written
    assert _on_disk(owner) == 3
    got = owner.load()
    assert len(got) == 8
    got[0]["properties"]["is_online"] = "mutated"
    assert latest["features"][0]["properties"]["is_online"] is True


def test_replay_of_an_old_held_snapshot_reads_offline(owner, clock):
    owner.save(_geo(2))
    clock.t += lkc.CACHE_ONLINE_AGE_S + 1
    got = owner.load()
    assert got and all(f["properties"]["is_online"] is False for f in got)


def test_fresh_process_replays_the_disk_file(owner):
    owner.save(_geo(4))
    again = LastKnownCache(owner.path)       # a restarted process
    assert len(again.load()) == 4


def test_flush_writes_the_held_snapshot_once(owner, clock):
    owner.save(_geo(3))
    clock.t += 60
    owner.save(_geo(6))
    assert owner.flush() is True
    assert _on_disk(owner) == 6
    saves = owner.stats()["saves"]
    assert owner.flush() is True             # nothing pending: no write
    assert owner.stats()["saves"] == saves


def test_service_stop_flushes_the_cache():
    from utils.map_data_service import MapServer
    srv = MapServer.__new__(MapServer)
    srv.collector = MagicMock()
    srv.collector.flush_cache.return_value = True
    srv._stop_message_listener = MagicMock()
    srv._stop_websocket_server = MagicMock()
    srv._stop_all_services()
    srv.collector.flush_cache.assert_called_once_with()


# ── 6. the file ─────────────────────────────────────────────────────────────

def test_unique_temp_and_mode_kept(owner, clock):
    seen = []
    real = lkc.os.replace

    def spy(src, dst):
        seen.append(src)
        return real(src, dst)

    with patch.object(lkc.os, "replace", side_effect=spy):
        owner.save(_geo(1))
        clock.t += CACHE_SAVE_MIN_INTERVAL_S
        owner.save(_geo(2))
    assert len(set(seen)) == 2
    assert not any(s.endswith("map_nodes.geojson.tmp") for s in seen)
    assert owner.path.stat().st_mode & 0o777 == 0o644


# ── 7. /api/status ──────────────────────────────────────────────────────────

def test_status_carries_cache_persist(server, collector):
    status, _h, body, _t = _get(server, "/api/status")
    assert status == 200
    cp = json.loads(body)["cache_persist"]
    assert cp["owner"] is False              # the fixture's plain collector
    assert set(cp) >= {"interval_s", "saves", "skipped", "errors", "last_save_age_s"}



# ── 8. the snapshot's age, not the write's (r2) ─────────────────────────────

def test_stop_flush_of_an_old_snapshot_replays_old_after_restart(owner, clock):
    owner.save(_geo(3))
    clock.t += 60
    owner.save(_geo(5))                      # held, unwritten
    clock.t += 10 * 3600                     # blind for 10 h (replays never save)
    assert owner.flush() is True
    again = LastKnownCache(owner.path)       # restarted process
    got = again.load()
    assert len(got) == 5
    assert all(f["properties"]["is_online"] is False for f in got)
    assert all(f["properties"]["last_seen"] == "cached" for f in got)


def test_stop_flush_of_a_day_old_snapshot_is_expired_after_restart(owner, clock):
    owner.save(_geo(3))
    clock.t += 60
    owner.save(_geo(5))
    clock.t += lkc.CACHE_MAX_AGE_S + 60
    owner.flush()
    assert LastKnownCache(owner.path).load() == []


def test_held_snapshot_expires_at_the_same_bound(owner, clock):
    owner.save(_geo(3))
    clock.t += lkc.CACHE_MAX_AGE_S - 1
    assert len(owner.load()) == 3
    clock.t += 2
    assert owner.load() == []


def test_a_fresh_write_reads_online_after_restart(owner, clock):
    owner.save(_geo(2))
    got = LastKnownCache(owner.path).load()
    assert got and all(f["properties"]["is_online"] is True for f in got)


# ── 9. stale temps (r2) ─────────────────────────────────────────────────────

def test_owner_sweeps_stale_temps_and_keeps_fresh_ones(owner, clock):
    import os
    d = owner.path.parent
    d.mkdir(parents=True, exist_ok=True)
    dead = [d / ".map_nodes.geojson.abc123.tmp", d / "map_nodes.geojson.tmp"]
    live = d / ".map_nodes.geojson.zzz999.tmp"
    other = d / ".other.json.abc.tmp"
    old = lkc._wall() - lkc.STALE_TEMP_AGE_S - 5
    for p in [*dead, live, other]:
        p.write_text("x")
    for p in [*dead, other]:
        os.utime(p, (old, old))
    owner.save(_geo(1))
    assert not any(p.exists() for p in dead)
    assert live.exists() and other.exists()


def test_non_owner_never_sweeps(tmp_path):
    import os
    t = tmp_path / ".map_nodes.geojson.abc.tmp"
    t.write_text("x")
    os.utime(t, (1, 1))
    c = LastKnownCache(tmp_path / "map_nodes.geojson")
    c.save(_geo(1))
    c.flush()
    assert t.exists()


# ── 10. durability ──────────────────────────────────────────────────────────

def test_the_write_is_fsynced(owner, clock):
    with patch.object(lkc.os, "fsync", wraps=lkc.os.fsync) as fs:
        owner.save(_geo(1))
    assert fs.call_count == 1
