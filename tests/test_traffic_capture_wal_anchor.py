"""traffic_capture.db rides the WAL anchor seam (REL-1 SD writes, 2026-12-17).

Measured on moc (block-layer tracefs, 2 x 30 min, control == /proc/diskstats):
jbd2 commits are FSYNC-driven (~20/min vs 12/min timer-only) and the gateway's
single biggest fsync source was one triplet per capture_packet():
traffic_capture.db 60 + its directory 69 + a deleted -wal 74 per 30 min —
per-use connect/close with nothing holding the DB, so every close checkpoints,
unlinks the -wal, and the next open recreates it (fsyncing the directory).

The seam (utils.db_helpers.hold_wal_anchor, 12-13) already fixes that for any
DB a long-lived owner holds; traffic_capture simply never held it. The owner
is the process-global inspector (get_traffic_inspector) — the gateway's one
long-lived capture. Short-lived TrafficCapture()/TrafficInspector() instances
(TUI views, tests, tools) stay connect-per-use: opt-in, like node_history.

Tests pin the MECHANISM (sidecars survive a capture cycle), not bytes.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from utils import db_helpers
from monitoring.traffic_storage import TrafficCapture
from monitoring import traffic_inspector as ti


def _sidecars(db: Path):
    return (db.with_name(db.name + "-wal").exists(),
            db.with_name(db.name + "-shm").exists())


def _capture_once(cap):
    cap.capture_packet(b"\x01\x02\x03", {"protocol": "meshtastic",
                                         "direction": "incoming",
                                         "source": "!00000001"})


@pytest.fixture
def db(tmp_path):
    return tmp_path / "traffic_capture.db"


def test_control_unanchored_capture_leaves_no_sidecars(db):
    """Control: the churn is real here. If SQLite ever stops deleting the
    sidecars on last close, this says so instead of the anchor tests passing
    vacuously."""
    cap = TrafficCapture(db_path=str(db))
    _capture_once(cap)
    assert _sidecars(db) == (False, False)
    assert not db_helpers.wal_anchor_held(db)


def test_anchored_capture_keeps_sidecars_across_a_capture(db):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        assert db_helpers.wal_anchor_held(db)
        _capture_once(cap)
        assert _sidecars(db) == (True, True)
        assert cap.get_stats()["wal_anchor_held"] is True
    finally:
        cap.close()


def test_close_releases_and_is_idempotent(db):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    cap.close()
    assert not db_helpers.wal_anchor_held(db)
    cap.close()                                   # second close: no-op, no raise
    assert not db_helpers.wal_anchor_held(db)
    assert cap.get_stats()["wal_anchor_held"] is False


def test_close_never_releases_another_owners_hold(db):
    """Refcounted seam: an owner's close drops ITS count only."""
    other = db_helpers.hold_wal_anchor(db)
    assert other
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    cap.close()
    cap.close()
    assert db_helpers.wal_anchor_held(db), "a double close released another owner's hold"
    db_helpers.release_wal_anchor(db)
    assert not db_helpers.wal_anchor_held(db)


def test_failed_hold_is_witnessed_and_capture_still_works(db, monkeypatch):
    """An anchor that cannot open is an optimisation lost, not an outage."""
    monkeypatch.setattr(db_helpers, "hold_wal_anchor", lambda p: False)
    import monitoring.traffic_storage as ts
    monkeypatch.setattr(ts, "hold_wal_anchor", lambda p: False, raising=False)
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    _capture_once(cap)
    assert cap.get_stats()["wal_anchor_held"] is False
    assert cap.get_stats()["packets_captured"] == 1
    cap.close()                                   # unheld: must not release anything


def test_default_inspector_does_not_hold(db):
    insp = ti.TrafficInspector(db_path=str(db), enable_logging=False)
    try:
        assert not db_helpers.wal_anchor_held(db)
    finally:
        insp.close()


def test_global_inspector_is_the_long_lived_owner(db, monkeypatch):
    """get_traffic_inspector() — the gateway's one capture — holds the anchor."""
    monkeypatch.setattr(ti, "_global_inspector", None)
    real = ti.TrafficInspector

    def _isolated(*a, **kw):
        kw.setdefault("db_path", str(db))
        kw["enable_logging"] = False
        return real(*a, **kw)

    monkeypatch.setattr(ti, "TrafficInspector", _isolated)
    insp = ti.get_traffic_inspector()
    try:
        assert db_helpers.wal_anchor_held(db)
        assert ti.get_traffic_inspector() is insp      # still one owner, one hold
    finally:
        insp.close()
    assert not db_helpers.wal_anchor_held(db)
