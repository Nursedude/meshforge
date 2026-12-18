"""REL-1 SD budget: regenerable state files are rewritten WITHOUT an fsync.

Measured on moc (block-layer tracefs, 2026-12-17 14:1x, 30 min, traced bytes ==
/proc/diskstats): jbd2 commits are fsync-driven (20.3/min vs the 12/min 5 s
timer floor), and the gateway's atomic_write_text rewrites in
~/.local/share/meshforge were ~100 fsyncs / 30 min — the single largest
unit|dir commit bucket (111 of 610 commits credited).

These files are REGENERATED every publish tick and never read back as state
of record (the three gateway files carry a ``ts`` envelope; mqtt_nodes.json is
a map cache judged by mtime), so an fsync buys nothing: on ext4 data=ordered +
auto_da_alloc (moc's mount, measured) a rename over an existing file without
fsync leaves old-or-new after a crash, and the change rides the 5 s journal
timer instead of forcing its own commit. A first create can still crash to a
zero-length file — the readers map that to UNKNOWN (non-author review
2026-12-17 drilled empty / NUL / truncated shapes against each reader).

``test_non_durable_failure_leaves_no_tmp`` pins the cleanup path with the new
kwarg; it is not a revert detector (passes on every mutation).

Pins: (1) the seam's opt-out skips fsync and stays atomic; (2) the default
still fsyncs (durable config must never silently lose it); (3) each named
regenerable publisher actually uses the opt-out.
"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from utils import paths as paths_mod
from utils.paths import atomic_write_text


class _FsyncSpy:
    def __init__(self):
        self.calls = 0
        self._real = os.fsync

    def __call__(self, fd):
        self.calls += 1
        return self._real(fd)


@pytest.fixture
def fsync_spy():
    spy = _FsyncSpy()
    with patch.object(paths_mod.os, "fsync", spy):
        yield spy


def _leftover_tmps(d: Path):
    return [p for p in d.iterdir() if p.name.endswith(".tmp")]


def test_default_still_fsyncs(tmp_path, fsync_spy):
    target = tmp_path / "durable.json"
    atomic_write_text(target, "a")
    assert target.read_text() == "a"
    assert fsync_spy.calls == 1


def test_non_durable_skips_fsync_and_replaces_atomically(tmp_path, fsync_spy):
    target = tmp_path / "regen.json"
    target.write_text("old")
    old_ino = target.stat().st_ino
    atomic_write_text(target, "new", durable=False)
    assert target.read_text() == "new"
    assert fsync_spy.calls == 0
    # rename-over, not an in-place rewrite: a reader holding the old inode
    # keeps the old bytes.
    assert target.stat().st_ino != old_ino
    assert _leftover_tmps(tmp_path) == []


def test_non_durable_failure_leaves_no_tmp(tmp_path):
    target = tmp_path / "regen.json"
    with patch.object(paths_mod.os, "write", side_effect=OSError("ENOSPC")):
        with pytest.raises(OSError):
            atomic_write_text(target, "x", durable=False)
    assert not target.exists()
    assert _leftover_tmps(tmp_path) == []


def test_delivery_snapshot_publish_is_non_durable(tmp_path, fsync_spy):
    from gateway.delivery_counters import write_delivery_snapshot_state
    out = tmp_path / "delivery_snapshot.json"
    assert write_delivery_snapshot_state(snap={"sent": 1}, path=out,
                                         host="h", now=1.0) is True
    assert out.exists()
    assert fsync_spy.calls == 0


def test_content_id_view_publish_is_non_durable(tmp_path, fsync_spy):
    from gateway.delivery_counters import write_content_id_view_state
    out = tmp_path / "content_id_view.json"
    assert write_content_id_view_state(view={}, path=out, host="h",
                                       now=1.0) is True
    assert out.exists()
    assert fsync_spy.calls == 0


def test_queue_stats_publish_is_non_durable(tmp_path, fsync_spy):
    from gateway.message_queue import write_queue_stats_state
    out = tmp_path / "queue_stats.json"
    assert write_queue_stats_state(stats={"pending": 0}, path=out, host="h",
                                   now=1.0) is True
    assert out.exists()
    assert fsync_spy.calls == 0


def test_mqtt_map_cache_is_non_durable(tmp_path, fsync_spy):
    from monitoring import mqtt_subscriber as ms
    sub = ms.MQTTNodelessSubscriber.__new__(ms.MQTTNodelessSubscriber)
    geo = {"type": "FeatureCollection", "features": [{"id": "!a"}]}
    with patch.object(ms, "get_real_user_home", return_value=tmp_path), \
            patch.object(ms.MQTTNodelessSubscriber, "get_geojson",
                         return_value=geo):
        sub._persist_map_cache()
    out = tmp_path / ".local" / "share" / "meshforge" / "mqtt_nodes.json"
    assert out.exists()
    assert fsync_spy.calls == 0
