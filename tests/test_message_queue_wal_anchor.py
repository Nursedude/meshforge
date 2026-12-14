"""A processing queue holds one idle WAL anchor connection (REL-1 SD writes, 2026-12-13).

Measured on moc (gateway box): ``PersistentMessageQueue._get_connection`` opens
and closes a fresh connection per use, ~4.8/s per queue. Nothing else held the
DB open, so every close was the LAST connection: SQLite checkpointed and deleted
``-wal``/``-shm``, and the next open rebuilt a 32 KB ``-shm``. Replayed off-box:
32 KB per read-only poll, 80 KB per poll+write; with one connection held open,
0 KB and 4.2 KB. moc's three queues → ~31 GB/day of page writes; whole card
13.5 GB/day against the operator's 1-2 GB/day budget.

These tests pin the MECHANISM (the sidecar files survive a use cycle while the
queue processes), not byte counts: on a tmpfs CI runner write_bytes reads 0 no
matter what, so a byte assertion would pass with the bug present.
"""

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from gateway.message_queue import PersistentMessageQueue


def _sidecars(db: Path):
    return (db.with_name(db.name + "-wal").exists(),
            db.with_name(db.name + "-shm").exists())


def _use_once(q):
    with q._get_connection() as conn:
        conn.execute("SELECT COUNT(*) FROM messages").fetchone()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "q.db"


def test_without_processing_a_use_cycle_leaves_no_sidecars(db):
    """Control: the churn this fix removes is real in this environment.
    (If SQLite ever stops deleting sidecars on last close, this test says so
    instead of the anchor tests passing vacuously.)"""
    q = PersistentMessageQueue(db_path=str(db))
    _use_once(q)
    assert _sidecars(db) == (False, False)


def test_processing_queue_keeps_sidecars_across_use_cycles(db):
    q = PersistentMessageQueue(db_path=str(db))
    q.start_processing(interval=3600)
    try:
        for _ in range(3):
            _use_once(q)
            assert _sidecars(db) == (True, True), \
                "a use cycle was the LAST connection: -wal/-shm rebuilt every poll"
    finally:
        q.stop_processing()


def test_stop_processing_releases_the_anchor(db):
    q = PersistentMessageQueue(db_path=str(db))
    q.start_processing(interval=3600)
    _use_once(q)
    q.stop_processing()
    # The anchor's close is now the last close: SQLite checkpoints and removes
    # the sidecars. A leaked anchor would leave them (and an open fd) behind.
    assert _sidecars(db) == (False, False)
    assert q._wal_anchor is None


def test_a_queue_nobody_holds_has_no_anchor(db):
    """The exporters build a PersistentMessageQueue per scrape and never start
    or hold it: an anchor opened in __init__ would leak one connection per
    scrape."""
    q = PersistentMessageQueue(db_path=str(db))
    _use_once(q)
    assert q._wal_anchor is None


def test_hold_open_without_processing_keeps_sidecars_then_release(db):
    """MeshBridge drives its p2s/s2p queues WITHOUT start_processing (status
    reads + its own drain) — those two were moc's biggest churners. The anchor
    therefore has a public owner API, not only the processing thread."""
    q = PersistentMessageQueue(db_path=str(db))
    q.hold_open()
    q.hold_open()                                  # idempotent: one anchor
    for _ in range(3):
        _use_once(q)
        assert _sidecars(db) == (True, True)
    q.release()
    q.release()                                    # idempotent
    assert q._wal_anchor is None
    assert _sidecars(db) == (False, False)


def test_stop_processing_ends_any_hold(db):
    """MeshBridge.stop() already calls stop_processing() on both queues; that
    call is the release, so the 1,500-line bridge needs no stop-side change."""
    q = PersistentMessageQueue(db_path=str(db))
    q.hold_open()
    q.stop_processing()                            # never started: still releases
    assert q._wal_anchor is None


def test_mesh_bridge_start_holds_both_queues_and_stop_releases(tmp_path, monkeypatch):
    import gateway.mesh_bridge as mb
    from gateway.config import GatewayConfig, MeshtasticBridgeConfig, MeshtasticConfig
    monkeypatch.setattr(mb, "get_real_user_home", lambda: tmp_path)
    cfg = GatewayConfig()
    cfg.mesh_bridge = MeshtasticBridgeConfig(
        enabled=True,
        primary=MeshtasticConfig(host="127.0.0.1", port=1, preset="LONG_FAST"),
        secondary=MeshtasticConfig(host="127.0.0.1", port=2, preset="SHORT_TURBO"))
    bridge = mb.MeshtasticPresetBridge(config=cfg)
    for loop in ("_primary_loop", "_secondary_loop", "_bridge_loop", "_cleanup_loop"):
        monkeypatch.setattr(bridge, loop, lambda: None)   # no radio, no threads alive
    monkeypatch.setattr(bridge, "_disconnect_primary", lambda: None)
    monkeypatch.setattr(bridge, "_disconnect_secondary", lambda: None)
    queues = (bridge._primary_to_secondary, bridge._secondary_to_primary)
    assert all(q._wal_anchor is None for q in queues)
    assert bridge.start() is True
    try:
        assert all(q._wal_anchor is not None for q in queues), \
            "MeshBridge queues run connect-per-use: -shm rebuilt on every status read"
    finally:
        bridge.stop()
    assert all(q._wal_anchor is None for q in queues)


def test_restart_reopens_the_anchor(db):
    q = PersistentMessageQueue(db_path=str(db))
    q.start_processing(interval=3600)
    q.stop_processing()
    q.start_processing(interval=3600)
    try:
        _use_once(q)
        assert _sidecars(db) == (True, True)
    finally:
        q.stop_processing()
    assert q._wal_anchor is None


def test_per_use_commits_are_fsynced_full(db):
    """Fable r1 I1: with the anchor held, a per-use close is no longer the
    checkpointing last close, so synchronous=NORMAL would leave an accepted
    enqueue / a delivered mark unsynced until the next ~4 MB auto-checkpoint
    (power cut → lost message or an RF re-send). FULL = fsync per commit."""
    q = PersistentMessageQueue(db_path=str(db))
    q.hold_open()
    try:
        with q._get_connection() as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2   # FULL
    finally:
        q.release()


def test_the_anchor_never_holds_a_transaction(db):
    """Fable r1 N3: an anchor inside a read transaction would pin the WAL
    snapshot and starve every checkpoint — unbounded -wal growth."""
    q = PersistentMessageQueue(db_path=str(db))
    q.hold_open()
    try:
        for _ in range(3):
            with q._get_connection() as conn:
                conn.execute("UPDATE messages SET status=status")
            assert not q._wal_anchor.in_transaction
        with q._get_connection() as conn:
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert busy == 0, "a reader pinned the WAL: checkpoint blocked"
    finally:
        q.release()


def test_release_from_another_thread(db):
    """Fable r1 N5: MeshBridge.stop / stop_processing may run on any thread."""
    q = PersistentMessageQueue(db_path=str(db))
    q.hold_open()
    errs = []
    t = threading.Thread(target=lambda: errs.append(q.release()))
    t.start()
    t.join(5)
    assert errs == [None] and q._wal_anchor is None
    assert _sidecars(db) == (False, False)


def test_a_stop_racing_start_never_leaves_a_stopped_queue_holding(db):
    """Fable r1 N1: a stop landing right after start claims _processing must
    release the anchor — it used to be taken AFTER that point and survived."""
    q = PersistentMessageQueue(db_path=str(db))
    real_lock, fired = q._lock, []

    class StopOnFirstExit:
        def __enter__(self):
            return real_lock.__enter__()

        def __exit__(self, *exc):
            r = real_lock.__exit__(*exc)
            if not fired:
                fired.append(1)
                q.stop_processing()          # the racing stop, other "thread"
            return r

    q._lock = StopOnFirstExit()
    q.start_processing(interval=3600)
    try:
        assert fired
        assert q._wal_anchor is None, "a stopped queue kept its anchor"
    finally:
        q._lock = real_lock
        q.stop_processing()


def test_wedged_worker_stop_still_releases_the_anchor(db, monkeypatch):
    """stop_processing returns early when the worker is stuck in a send past
    the join budget. The anchor must not leak on that path."""
    release, inside = threading.Event(), threading.Event()

    def stuck(*a, **k):
        inside.set()
        release.wait(30)

    q = PersistentMessageQueue(db_path=str(db))
    monkeypatch.setattr(q, "process_once", stuck)
    q.start_processing(interval=3600)
    assert inside.wait(10)               # worker is inside process_once (Fable r1 N4: no sleep)
    real_join = q._process_thread.join
    monkeypatch.setattr(q._process_thread, "join", lambda timeout=None: real_join(0.05))
    try:
        q.stop_processing()
        assert q._process_thread.is_alive()     # the early-return path ran
        assert q._wal_anchor is None
    finally:
        release.set()
        real_join(5)


def test_anchor_open_failure_never_stops_processing(db, monkeypatch):
    """The anchor is an optimisation: if it cannot open, the queue still runs
    (connect-per-use, today's behaviour) and SAYS so through its stats."""
    import utils.db_helpers as mq          # the anchor opens inside the seam (12-13)
    real = mq.connect_tuned
    calls = {"n": 0}

    def flaky(path, **kw):
        if kw.get("check_same_thread") is False:      # the anchor's open
            calls["n"] += 1
            raise OSError("planted anchor failure")
        return real(path, **kw)

    q = PersistentMessageQueue(db_path=str(db))
    monkeypatch.setattr(mq, "connect_tuned", flaky)
    q.start_processing(interval=3600)
    try:
        assert calls["n"] == 1
        assert q._process_thread.is_alive()
        assert q._wal_anchor is None
        _use_once(q)                                   # still works per-use
        q.hold_open()                                  # the bridge's path fails soft too
        assert q._wal_anchor is None
        assert q.get_stats()["wal_anchor_failures"] == 2
    finally:
        q.stop_processing()
