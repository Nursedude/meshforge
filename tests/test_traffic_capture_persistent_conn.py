"""traffic_capture.db: the long-lived owner WRITES THROUGH one connection
(REL-1 SD writes, 2026-12-19).

The 12-17 WAL anchor kept -wal/-shm alive, but every capture still opened a
NEW connection, and SQLite fsyncs the DIRECTORY on a connection's first WAL
sync (the WAL is opened O_CREATE per connection). Measured 12-19:
  * moc 14:14-14:44 trace: top fsync inode = ~/.config/meshforge (94 / 30 min,
    `datasync 1` = SQLite's directory sync), then traffic_capture.db-wal (57).
  * strace, SQLite 3.46.1 on SD ext4, 50 inserts: per-use 200 fdatasync,
    idle anchor + per-use FULL 104, ONE persistent connection NORMAL 4.

Tests pin the mechanism: the owner opens no connection per capture, survives
its DB file being replaced, and degrades to per-use (witnessed) when its
persistent open fails. Short-lived instances stay per-use (control).
"""

import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from utils import db_helpers
from monitoring.traffic_storage import TrafficCapture


def _capture(cap, n=1):
    for i in range(n):
        cap.capture_packet(b"\x01\x02\x03", {"protocol": "meshtastic",
                                             "direction": "incoming",
                                             "source": f"!{i:08x}"})


@pytest.fixture
def db(tmp_path):
    return tmp_path / "traffic_capture.db"


@pytest.fixture
def connects(monkeypatch):
    """Count sqlite3.connect calls on traffic_capture paths."""
    seen = []
    real = sqlite3.connect

    def counting(database, *a, **kw):
        if "traffic_capture" in str(database):
            seen.append(str(database))
        return real(database, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", counting)
    return seen


def test_control_unowned_capture_connects_per_capture(db, connects):
    """Control: without an owner every capture opens its own connection — if
    this ever stops being true the owner test below would pass vacuously."""
    cap = TrafficCapture(db_path=str(db))
    before = len(connects)
    _capture(cap, 5)
    assert len(connects) - before >= 5


def test_owner_opens_no_connection_per_capture(db, connects):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 1)                 # first session may open the writer
        before = len(connects)
        _capture(cap, 20)
        assert len(connects) == before, "owner opened a connection per capture"
        assert cap.get_packet_count() == 21
        assert cap.get_stats()["persistent_writer"] is True
    finally:
        cap.close()


def test_owner_reopens_when_db_file_replaced(db):
    """A persistent connection to an unlinked inode would write into a ghost
    forever (honest_failure_modes #2): the owner re-checks the inode."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 2)
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        _capture(cap, 1)
        assert db.exists()
        # The packet must be in the file ON DISK, read by a fresh connection.
        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0] == 1
        finally:
            conn.close()
        assert cap.get_stats()["persistent_reopens"] >= 1
    finally:
        cap.close()


def test_failed_persistent_open_degrades_to_per_use_witnessed(db, monkeypatch):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        real = db_helpers.connect_tuned
        state = {"fail": True}

        def flaky(path, **kw):
            if state["fail"] and kw.get("check_same_thread") is False:
                raise sqlite3.OperationalError("planted: persistent open refused")
            return real(path, **kw)

        monkeypatch.setattr(db_helpers, "connect_tuned", flaky)
        cap.close()                      # drop any writer opened at init
        cap2 = TrafficCapture(db_path=str(db), hold_anchor=True)
        try:
            _capture(cap2, 3)
            st = cap2.get_stats()
            assert st["packets_captured"] == 3
            assert cap2.get_packet_count() == 3
            assert st["persistent_open_failures"] >= 1
            assert st["persistent_writer"] is False
        finally:
            cap2.close()
    finally:
        cap.close()


def test_close_is_idempotent_and_capture_after_close_still_lands(db):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    _capture(cap, 1)
    cap.close()
    cap.close()
    _capture(cap, 1)                     # per-use after close, never lost
    assert cap.get_packet_count() == 2
    assert cap.get_stats()["persistent_writer"] is False


def test_owner_is_thread_safe(db):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        threads = [threading.Thread(target=_capture, args=(cap, 25))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        assert cap.get_packet_count() == 100
    finally:
        cap.close()


def test_writer_runs_synchronous_normal(db):
    """The persistent writer's durability is a DECISION (regenerable 24 h
    diagnostic ring, same class as 17d6f49b's durable=False files): NORMAL,
    set explicitly — not inherited from connect_tuned's -shm sensing, which
    would pick FULL when another connection already holds the DB (review N2:
    pinned by opening one FIRST, so -shm exists before the writer opens)."""
    other = db_helpers.connect_tuned(str(db))
    try:
        other.execute("CREATE TABLE IF NOT EXISTS keepalive (x)")
        other.commit()
        assert Path(str(db) + "-shm").exists()
        cap = TrafficCapture(db_path=str(db), hold_anchor=True)
        try:
            _capture(cap, 1)
            conn = cap._writer.connection_for_tests()
            assert conn is not None
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        finally:
            cap.close()
    finally:
        other.close()


def test_owner_reopens_when_only_the_wal_is_deleted(db):
    """Review N1: -wal/-shm unlinked under a live owner while the .db stays —
    the owner must not keep writing into the unlinked WAL."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 3)
        before = cap.get_stats()["persistent_reopens"]
        for suffix in ("-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        _capture(cap, 1)
        assert cap.get_stats()["persistent_reopens"] == before + 1
        assert Path(str(db) + "-wal").exists()
        # A row written AFTER the reopen is visible to another process's view.
        conn = sqlite3.connect(str(db))
        try:
            n = conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
        finally:
            conn.close()
        assert n >= 1
    finally:
        cap.close()


def test_anchor_moves_to_the_new_file_after_reopen(db):
    """Review N6: after a replace the idle anchor must not pin the dead inode."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 1)
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        _capture(cap, 1)
        anchor = db_helpers.wal_anchor_connection(db)
        assert anchor is not None and cap.get_stats()["wal_anchor_held"] is True
        # The anchor sees the NEW file's row — it is on the live inode.
        assert anchor.execute("SELECT COUNT(*) FROM packets").fetchone()[0] == 1
    finally:
        cap.close()


def test_owner_states_its_loss_window(db):
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        st = cap.get_stats()
        assert st["persistent_loss_window_s"] == TrafficCapture.WRITER_CHECKPOINT_SECONDS
        assert st["persistent_integrity_failures"] == 0
    finally:
        cap.close()


def test_owner_writer_carries_the_integrity_check_and_the_bound(db):
    """r3 N9: the owner's integrity check and loss bound are wired, not
    merely available in the seam."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        assert cap._writer._integrity is True
        assert cap._writer.checkpoint_seconds == TrafficCapture.WRITER_CHECKPOINT_SECONDS
    finally:
        cap.close()


def test_stats_report_the_writers_live_witness(db):
    """r4 N3: get_stats passes the writer's age/max/errors through — never a
    hard-wired 0.0."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 1)
        w = cap._writer
        import time
        w._unsynced_since = time.monotonic() - 5.0   # a known pending age
        w.max_unsynced_age_s = 12.5
        w.checkpoint_errors = 3
        w.checkpoint_incomplete = 4
        st = cap.get_stats()
        assert st["persistent_unsynced_age_s"] >= 5.0
        assert st["persistent_max_unsynced_age_s"] == 12.5
        assert st["persistent_checkpoint_errors"] == 3
        assert st["persistent_checkpoint_incomplete"] == 4
    finally:
        cap.close()


def test_moved_anchor_really_holds_the_sidecars(db):
    """r6 N2: after a delete-reopen the moved anchor must OPEN the new -wal,
    so a per-use close no longer unlinks the sidecars (it was hollow)."""
    cap = TrafficCapture(db_path=str(db), hold_anchor=True)
    try:
        _capture(cap, 1)
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        _capture(cap, 1)                        # reopen + anchor moved
        cap._writer.close()                     # force per-use from here on
        for _ in range(3):
            _capture(cap, 1)
        assert Path(str(db) + "-wal").exists(), "per-use close unlinked the -wal"
        assert Path(str(db) + "-shm").exists()
    finally:
        cap.close()
