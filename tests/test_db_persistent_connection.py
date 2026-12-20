"""utils.db_helpers.PersistentConnection — the owner-held writer seam
(REL-1 SD writes, 2026-12-19). Session semantics must match the per-use
``_get_connection`` helpers it replaces: commit on success, rollback on raise.
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from utils.db_helpers import PersistentConnection


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")


def _count(path):
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        c.close()


@pytest.fixture
def pc(tmp_path):
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    yield p
    p.close()


def test_commit_is_visible_to_another_connection(pc, tmp_path):
    with pc.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    assert _count(tmp_path / "x.db") == 1


def test_exception_rolls_back(pc, tmp_path):
    with pytest.raises(RuntimeError):
        with pc.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    assert _count(tmp_path / "x.db") == 0
    with pc.session() as c:                       # still usable afterwards
        c.execute("INSERT INTO t VALUES (2)")
    assert _count(tmp_path / "x.db") == 1


def test_nested_session_joins_outer_and_does_not_commit_early(pc, tmp_path):
    with pytest.raises(RuntimeError):
        with pc.session() as outer:
            outer.execute("INSERT INTO t VALUES (1)")
            with pc.session() as inner:
                assert inner is outer
                inner.execute("INSERT INTO t VALUES (2)")
            raise RuntimeError("outer fails after inner finished")
    assert _count(tmp_path / "x.db") == 0, "inner session committed the outer's work"


def test_same_connection_across_sessions(pc):
    with pc.session() as a:
        pass
    with pc.session() as b:
        pass
    assert a is b
    assert pc.active


def test_closed_owner_runs_per_use(pc, tmp_path):
    pc.close()
    with pc.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    assert _count(tmp_path / "x.db") == 1
    assert not pc.active


def test_rejects_unknown_synchronous(tmp_path):
    with pytest.raises(ValueError):
        PersistentConnection(tmp_path / "x.db", synchronous="normal; DROP")


def test_per_use_fallback_connection_is_closed(tmp_path, monkeypatch):
    """Review N3: a degraded/closed owner must not leak a connection per session."""
    from utils import db_helpers
    opened = []
    real = db_helpers.connect_tuned

    def recording(path, **kw):
        c = real(path, **kw)
        opened.append(c)
        return c

    monkeypatch.setattr(db_helpers, "connect_tuned", recording)
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    p.close()
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    assert opened, "fallback did not open a per-use connection"
    with pytest.raises(sqlite3.ProgrammingError):
        opened[-1].execute("SELECT 1")             # closed


def test_failed_open_backs_off_and_does_not_log_per_session(tmp_path, monkeypatch, caplog):
    """Review N4: 100 sessions with a failing persistent open -> one attempt
    inside the retry window, one WARNING — never a journal line per packet."""
    from utils import db_helpers
    real = db_helpers.connect_tuned
    attempts = []

    def flaky(path, **kw):
        if kw.get("check_same_thread") is False:
            attempts.append(1)
            raise sqlite3.OperationalError("planted")
        return real(path, **kw)

    monkeypatch.setattr(db_helpers, "connect_tuned", flaky)
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    p.RETRY_SECONDS = 3600.0      # r3 N8: pinned, never the real 30 s under load
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            for i in range(100):
                with p.session() as c:
                    c.execute("INSERT INTO t VALUES (?)", (i,))
        assert len(attempts) == 1
        assert p.open_failures == 1
        assert sum("not opened" in r.getMessage() for r in caplog.records) == 1
        assert _count(tmp_path / "x.db") == 100     # nothing lost while degraded
    finally:
        p.close()


def _wait_for(pred, timeout=10.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _main_file_count(db):
    """Rows in the MAIN DB file only — immutable=1 ignores the WAL, so this
    observes what a checkpoint made durable without checkpointing itself
    (Fable r2 F1b: the old test's own PASSIVE did the work it asserted)."""
    # immutable=1 takes no locks: before the first checkpoint the table is
    # not in the main file yet, and mid-backfill a read can be torn. Both
    # mean "not durable yet" (-1) — an instrument artifact, never production.
    c = sqlite3.connect(f"file:{db}?immutable=1", uri=True)
    try:
        return c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    except sqlite3.DatabaseError:
        return -1
    finally:
        c.close()


def test_unsynced_commit_is_checkpointed_within_the_bound(tmp_path):
    """The loss window is a stated number: a commit reaches the main file
    at most checkpoint_seconds later, with no further writes. (r4 I1: the
    open settles once, so the wait is on a checkpoint AFTER that baseline
    and on the age being cleared — never on the open's own count.)"""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.2)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()      # open + its settle
        base = p.checkpoints
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert p.unsynced_age_s() > 0.0
        assert _wait_for(lambda: p.checkpoints > base and p.unsynced_age_s() == 0.0
                         and _main_file_count(db) == 1, timeout=20.0), \
            "commit never reached the main file"
        assert p.max_unsynced_age_s > 0.0
    finally:
        p.close()


def test_pinned_reader_makes_checkpoint_incomplete_and_it_is_retried(tmp_path):
    """r2 F1: a reader's snapshot blocks the backfill. The checkpoint must be
    counted INCOMPLETE (not durable), the age must keep growing, and a retry
    must finish the job once the reader lets go."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.2)
    p.RECHECK_SECONDS = 0.1
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()   # pins the snapshot
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        assert _wait_for(lambda: p.checkpoint_incomplete >= 1), \
            "a blocked checkpoint was not recognised as incomplete"
        assert _main_file_count(db) < 2
        assert p.unsynced_age_s() > 0.2, "age reset by a checkpoint that synced nothing"
        reader.execute("COMMIT")                               # let go
        assert _wait_for(lambda: _main_file_count(db) == 2
                         and p.unsynced_age_s() == 0.0), "never retried"
        assert p.unsynced_age_s() == 0.0
    finally:
        reader.close()
        p.close()


def test_superseded_timer_does_not_clobber_its_successor(tmp_path):
    """r2 N1: a timer that already fired must not null out a newer one."""
    import threading
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        base = p.checkpoints                   # the open settles once (r3 F1)
        live = p._timer
        assert live is not None
        p._checkpoint_due(threading.current_thread())   # a stale firing
        assert p._timer is live
        assert _locked(p, lambda: p.checkpoints) == base
    finally:
        p.close()


def test_unclosed_owner_is_not_kept_alive_by_its_timer(tmp_path):
    """r2 N2: the timer holds a weakref, so a dropped owner is collectable."""
    import gc
    import weakref
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    ref = weakref.ref(p)
    timer = p._timer
    del p, c
    gc.collect()
    try:
        assert ref() is None
    finally:
        timer.cancel()


def test_persistent_open_is_retried_after_the_backoff(tmp_path, monkeypatch):
    """r2 N7: recovery after the backoff window is pinned, not assumed."""
    from utils import db_helpers
    real = db_helpers.connect_tuned
    state = {"fail": True}

    def flaky(path, **kw):
        if state["fail"] and kw.get("check_same_thread") is False:
            raise sqlite3.OperationalError("planted")
        return real(path, **kw)

    monkeypatch.setattr(db_helpers, "connect_tuned", flaky)
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    p.RETRY_SECONDS = 0.1
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert not p.active
        state["fail"] = False
        assert _wait_for(lambda: _session_then_active(p)), "never recovered"
    finally:
        p.close()


def _session_then_active(p):
    with p.session() as c:
        c.execute("SELECT 1").fetchall()
    return p.active


def test_open_failure_logging_honours_log_every(tmp_path, monkeypatch, caplog):
    from utils import db_helpers

    real = db_helpers.connect_tuned

    def always(path, **kw):
        if kw.get("check_same_thread") is False:
            raise sqlite3.OperationalError("planted")
        return real(path, **kw)

    monkeypatch.setattr(db_helpers, "connect_tuned", always)
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    p.RETRY_SECONDS = 0.0
    p.LOG_EVERY = 5
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            for _ in range(10):
                with p.session() as c:
                    c.execute("SELECT 1").fetchall()
        assert p.open_failures == 10
        # failure #1, #5, #10
        assert sum("not opened" in r.getMessage() for r in caplog.records) == 3
    finally:
        p.close()


def test_malformed_db_counts_as_integrity_not_lost_optimisation(tmp_path, caplog):
    """r2 N4: a trashed header never reaches quick_check; it must still land
    in the INTEGRITY witness at ERROR, not as 'more SD writes' WARNING."""
    db = tmp_path / "x.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    c.close()
    with open(db, "r+b") as f:
        f.write(b"\x00" * 100)                   # header magic gone
    p = PersistentConnection(db, on_open=_schema, integrity_check=True)
    try:
        with caplog.at_level("ERROR", logger="utils.db_helpers"):
            with pytest.raises(sqlite3.DatabaseError):
                with p.session() as conn:
                    conn.execute("SELECT 1").fetchall()
        assert p.integrity_failures == 1
        assert any(r.levelname == "ERROR" for r in caplog.records)
        assert db.exists()
    finally:
        p.close()


def test_no_checkpoint_timer_without_unsynced_work(tmp_path):
    """Control: an idle owner must not checkpoint (no fsyncs for nothing)."""
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=0.1)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        base = p.checkpoints                   # the open settles once (r3 F1)
        assert p._timer is None
        assert not _wait_for(lambda: p.checkpoints > base, timeout=0.5)
    finally:
        p.close()


def test_close_checkpoints_the_unsynced_tail(tmp_path):
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    conn = p.connection_for_tests()
    p.close()
    # Last connection closed -> the WAL is gone and the row is in the .db.
    assert not (tmp_path / "x.db-wal").exists() or \
        (tmp_path / "x.db-wal").stat().st_size == 0
    assert _count(tmp_path / "x.db") == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_corrupt_db_is_shown_not_hidden(tmp_path, caplog):
    """quick_check at open: damage counted + ERROR, file left in place."""
    db = tmp_path / "x.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE t (x INTEGER)")
    c.execute("CREATE INDEX ix ON t(x)")
    c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(5000)])
    c.commit()
    c.close()
    size = db.stat().st_size
    with open(db, "r+b") as f:                   # trash a page mid-file
        f.seek((size // 4096 // 2) * 4096)
        f.write(b"\xff" * 4096)
    p = PersistentConnection(db, on_open=_schema, integrity_check=True)
    try:
        with caplog.at_level("ERROR", logger="utils.db_helpers"):
            try:
                with p.session() as conn:
                    conn.execute("SELECT 1").fetchall()
            except sqlite3.DatabaseError:
                pass
        assert p.integrity_failures + p.open_failures >= 1
        assert p.integrity_failures == 1 or p.open_failures == 1
        assert db.exists(), "the damaged DB must be left for inspection"
    finally:
        p.close()


def test_rejects_nonpositive_checkpoint_seconds(tmp_path):
    with pytest.raises(ValueError):
        PersistentConnection(tmp_path / "x.db", checkpoint_seconds=0)


def test_close_checkpoints_even_when_not_the_last_connection(tmp_path):
    """The gateway's anchor stays open past the writer's close, so SQLite's
    last-close checkpoint does NOT happen; the writer's own close must make
    the tail durable in the MAIN file (read with immutable=1, which ignores
    the WAL)."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    other = sqlite3.connect(str(db))               # stays open: close is not last
    try:
        other.execute("SELECT COUNT(*) FROM t").fetchone()
        p.close()
        main = sqlite3.connect(f"file:{db}?immutable=1", uri=True)
        try:
            assert main.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
        finally:
            main.close()
    finally:
        other.close()


def test_quick_check_runs_once_per_owner_not_per_reopen(tmp_path):
    """r2 N3: a reopen/retry happens INSIDE a capture session under the lock,
    where a cold full-file read can take seconds — the check runs once."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, integrity_check=True)
    calls = []
    real = p._check_integrity
    p._check_integrity = lambda conn: (calls.append(1), real(conn))
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        assert p.reopens == 1
        assert len(calls) == 1
    finally:
        p.close()


# ── round 3: one settle seam for durability ────────────────────────────────

def test_inherited_wal_is_settled_by_the_next_owners_open(tmp_path):
    """r3 F1: an owner that stops WITHOUT close (crash, SIGTERM, a deploy
    restart) leaves unsynced frames; the next owner's open must make them
    durable and its witness must not read 0.0 while they are pending."""
    db = tmp_path / "x.db"
    first = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    with first.session() as c:
        c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(5)])
    assert _main_file_count(db) < 5          # control: really not yet durable
    # `first` is abandoned, never closed — its connection stays open, so no
    # last-close checkpoint happens either (the gateway's anchor case).
    second = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with second.session() as c:
            c.execute("SELECT 1").fetchall()
        assert _main_file_count(db) == 5, "inherited tail not settled at open"
        assert second.checkpoints >= 1 and second.unsynced_age_s() == 0.0
    finally:
        second.close()
        first._timer and first._timer.cancel()


def test_age_tracks_the_oldest_pending_commit(tmp_path):
    """r3 N2: a newer commit must not restart the clock."""
    import time
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        time.sleep(0.3)
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        assert p.unsynced_age_s() >= 0.3
    finally:
        p.close()


def test_bound_is_met_not_merely_eventual(tmp_path):
    """r3 N2: the completed window is close to checkpoint_seconds, not a
    multiple of it (a timer armed at 10x the bound would still 'complete').
    r4 I1: the age includes the settle's own fsync, measured at 1-2 s on a
    loaded SD — the ceiling allows that and still fails a 10x bound."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=1.0)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        base = p.checkpoints
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert _wait_for(lambda: p.checkpoints > base and p.unsynced_age_s() == 0.0,
                         timeout=20.0)
        # < 9.0: a loaded Pi took 6.1 s (r8 N4); a 10x bound (10 s) still fails.
        assert 0.95 <= p.max_unsynced_age_s < 9.0
    finally:
        p.close()


def test_worst_age_includes_a_window_that_never_completed(tmp_path):
    """r3 N3: closing while a reader pins the snapshot records that age."""
    import time
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        time.sleep(0.3)
        p.close()                                  # settle is blocked
        assert p.max_unsynced_age_s >= 0.3
    finally:
        reader.close()


def test_off_with_a_bound_is_refused(tmp_path):
    """r3 N4: at synchronous=OFF a checkpoint backfills without fsync."""
    with pytest.raises(ValueError):
        PersistentConnection(tmp_path / "x.db", synchronous="OFF",
                             checkpoint_seconds=1.0)


def test_failed_timer_start_is_retried_on_the_next_commit(tmp_path, monkeypatch):
    """r3 N5: a timer that never started must not be trusted as armed."""
    import threading
    real_start = threading.Timer.start
    state = {"fail": True}

    def start(self):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("can't start new thread (planted)")
        return real_start(self)

    monkeypatch.setattr(threading.Timer, "start", start)
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    try:
        with p.session() as c:                       # arm fails, commit stands
            c.execute("INSERT INTO t VALUES (1)")
        assert p._timer is None and p.checkpoint_errors >= 1
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        assert p._timer is not None and p._timer.is_alive()
    finally:
        p.close()


class _CheckpointFails:
    """Proxy for the persistent connection: wal_checkpoint raises."""

    def __init__(self, conn):
        self._c = conn

    def execute(self, sql, *a):
        if "wal_checkpoint" in sql:
            raise sqlite3.OperationalError("planted checkpoint failure")
        return self._c.execute(sql, *a)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_checkpoint_error_is_counted_rearmed_and_rate_limited(tmp_path, caplog):
    """r3 N6: the error branch re-arms, counts, and does not log per retry."""
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=0.05)
    p.RECHECK_SECONDS = 0.02
    try:
        with p.session() as c:
            pass
        real = p._conn
        p._conn = _CheckpointFails(real)
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (1)")
            assert _wait_for(lambda: p.checkpoint_errors >= 10)
            failed_lines = sum("failed: planted" in r.getMessage()
                               for r in caplog.records)
            assert failed_lines <= 2
            assert p.unsynced_age_s() > 0.0
            with p._lock:
                p._conn = real                       # heal
            assert _wait_for(lambda: p.unsynced_age_s() == 0.0), "never re-armed"
    finally:
        p.close()


def test_explicit_commit_then_raise_still_starts_the_clock(tmp_path):
    """r3 N7: a commit made inside a session that later raises is unsynced."""
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema,
                             checkpoint_seconds=3600)
    try:
        with pytest.raises(RuntimeError):
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (1)")
                c.commit()
                raise RuntimeError("after an explicit commit")
        assert p.unsynced_age_s() > 0.0 and p._timer is not None
    finally:
        p.close()


def test_every_blocked_episode_logs_its_start_and_end(tmp_path, caplog):
    """r3 N1: the journal is the out-of-process witness — a SECOND episode
    must be as loud as the first, with its recovery age."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.05)
    p.RECHECK_SECONDS = 0.05
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            for n in (1, 2):
                reader = sqlite3.connect(str(db), isolation_level=None)
                with p.session() as c:
                    c.execute("INSERT INTO t VALUES (?)", (n * 10,))
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM t").fetchone()
                with p.session() as c:
                    c.execute("INSERT INTO t VALUES (?)", (n * 10 + 1,))
                assert _wait_for(lambda: p._episode >= 1)
                reader.execute("COMMIT")
                reader.close()
                assert _wait_for(lambda: p._episode == 0 and p.unsynced_age_s() == 0.0)
        starts = sum("INCOMPLETE" in r.getMessage() for r in caplog.records)
        ends = sum("complete after" in r.getMessage() for r in caplog.records)
        assert starts >= 2 and ends == 2
    finally:
        p.close()


def test_read_only_session_after_a_settled_commit_arms_nothing(tmp_path):
    """Control: once a commit is settled, a later read-only session must not
    start the clock or a timer (no checkpoints for nothing)."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.1)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert _wait_for(lambda: p.unsynced_age_s() == 0.0 and p._timer is None)
        base = p.checkpoints
        with p.session() as c:
            c.execute("SELECT COUNT(*) FROM t").fetchone()
        assert p._timer is None and p.unsynced_age_s() == 0.0
        assert not _wait_for(lambda: p.checkpoints > base, timeout=0.4)
    finally:
        p.close()


# ── round 4 ─────────────────────────────────────────────────────────────────

def test_ddl_commit_starts_the_clock(tmp_path):
    """r4 N1: a commit that writes WAL frames but changes no rows (DDL) must
    still start the clock — the -wal's own (size, mtime) is the evidence."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        assert p.unsynced_age_s() == 0.0
        with p.session() as c:
            c.execute("CREATE TABLE extra (y)")
            c.execute("CREATE INDEX extra_y ON extra(y)")
        assert p.unsynced_age_s() > 0.0 and p._timer is not None
    finally:
        p.close()


def test_blocked_open_settle_starts_the_clock_at_open(tmp_path):
    """r4 N2: an inherited tail the open CANNOT settle (a reader pins it) is
    pending from the open on — the witness must not read 0.0."""
    db = tmp_path / "x.db"
    first = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    with first.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    reader = sqlite3.connect(str(db), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t").fetchone()
    with first.session() as c:
        c.execute("INSERT INTO t VALUES (2)")       # beyond the reader's mark
    second = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    second.RECHECK_SECONDS = 0.05
    try:
        with second.session() as c:
            c.execute("SELECT 1").fetchall()
            # r5 N7: pending from the OPEN, not from the session's exit.
            assert second.unsynced_age_s() > 0.0
        assert second.unsynced_age_s() > 0.0, "blocked inherited tail read as 0.0"
        assert second._episode >= 1
        reader.execute("COMMIT")
        assert _wait_for(lambda: second.unsynced_age_s() == 0.0
                         and _main_file_count(db) == 2)
    finally:
        reader.close()
        second.close()
        first._timer and first._timer.cancel()


def test_global_inspector_registers_close_at_exit(monkeypatch, tmp_path):
    """r4 N3: the clean-exit settle is wired, not merely possible."""
    import atexit
    from monitoring import traffic_inspector as ti
    registered = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn))
    monkeypatch.setattr(ti, "_global_inspector", None)
    real = ti.TrafficInspector
    monkeypatch.setattr(ti, "TrafficInspector", lambda *a, **kw: real(
        *a, db_path=str(tmp_path / "traffic_capture.db"),
        enable_logging=False, **kw))
    insp = ti.get_traffic_inspector()
    try:
        assert insp.close in registered
    finally:
        insp.close()


def test_close_while_blocked_says_not_durable(tmp_path, caplog):
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            p.close()
        msgs = [r.getMessage() for r in caplog.records]
        assert any("NOT yet durable" in m for m in msgs)
        assert any("no retry: closing" in m for m in msgs)
    finally:
        reader.close()


def test_one_episode_logs_once_not_per_retry(tmp_path, caplog):
    """r4 N3: a long-blocked episode must not log every RECHECK."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.02)
    p.RECHECK_SECONDS = 0.02
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (2)")
            assert _wait_for(lambda: p._episode >= 20)
        starts = sum("INCOMPLETE" in r.getMessage() for r in caplog.records)
        assert starts == 1
    finally:
        reader.close()
        p.close()


def test_end_log_reports_the_real_age(tmp_path, caplog):
    """r4 N3: the END line's age is the episode's, not 0.0."""
    import re
    import time
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.05)
    p.RECHECK_SECONDS = 0.05
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (2)")
            time.sleep(0.4)
            reader.execute("COMMIT")
            assert _wait_for(lambda: p._episode == 0 and p.unsynced_age_s() == 0.0)
        ends = [r.getMessage() for r in caplog.records if "complete after" in r.getMessage()]
        assert len(ends) == 1
        age = float(re.search(r"durable after ([0-9.]+)s", ends[0]).group(1))
        assert age >= 0.4
    finally:
        reader.close()
        p.close()


def _blocked_episode(db, p):
    """Commit, pin a reader, commit past its mark, wait for the episode."""
    reader = sqlite3.connect(str(db), isolation_level=None)
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t").fetchone()
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (2)")
    assert _wait_for(lambda: p._episode >= 1)
    return reader


def _unlink_db(db):
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)


def test_abandoned_episode_is_never_logged_as_durable(tmp_path, caplog):
    """r4 N5 via the SESSION path: the reader stays pinned until after the
    session (r5 I1: closing it first raced the recheck timer)."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.05)
    p.RECHECK_SECONDS = 0.05
    reader = None
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            reader = _blocked_episode(db, p)
            _unlink_db(db)
            with p.session() as c:
                c.execute("SELECT 1").fetchall()
        msgs = [r.getMessage() for r in caplog.records]
        assert any("abandoned (" in m for m in msgs)
        assert not any("complete after" in m for m in msgs)
    finally:
        if reader is not None:
            reader.close()
        p.close()


def test_timer_never_settles_a_replaced_files_dead_inode(tmp_path, caplog):
    """r5 I1: reader gone, file deleted, and the RECHECK TIMER is first (the
    common order on a quiet mesh). It must say 'abandoned' — never 'commits
    durable' — and count no checkpoint for rows that no longer exist."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.05)
    p.RECHECK_SECONDS = 0.05
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            reader = _blocked_episode(db, p)
            base = p.checkpoints
            _unlink_db(db)      # while the reader still pins: deletion strictly first
            reader.close()      # only now can a settle proceed — on a dead file
            assert _wait_for(lambda: _locked(p, lambda: p._episode == 0
                                             and p.unsynced_age_s() == 0.0))
        msgs = [r.getMessage() for r in caplog.records]
        assert any("abandoned (timer)" in m for m in msgs)
        assert not any("complete after" in m for m in msgs)
        assert _locked(p, lambda: p.checkpoints) == base
    finally:
        p.close()


def test_no_abandoned_line_at_close_or_without_pending(tmp_path, caplog):
    """r5 N3: 'abandoned' only when commits were pending AND the file went —
    not at a blocked close (the file is intact) and not on a replace with
    nothing pending."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    reader = None
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p.session() as c:
                c.execute("SELECT 1").fetchall()
            _unlink_db(db)                      # nothing pending
            with p.session() as c:
                c.execute("SELECT 1").fetchall()
            assert p.reopens == 1
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (1)")
            reader = sqlite3.connect(str(db), isolation_level=None)
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM t").fetchone()
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (2)")
            p.close()                           # blocked close, file intact
        # match the log TEXT, not the tmp path (pytest names it after this test)
        assert not any("abandoned (" in r.getMessage() for r in caplog.records)
    finally:
        if reader is not None:
            reader.close()
        p.close()


def test_error_episode_logs_its_reason_once(tmp_path, caplog):
    """r5 N2: an error episode starts with ONE line carrying the reason (no
    second INCOMPLETE line), and an error arriving mid-episode is named."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        real = p._conn
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p._lock:
                p._conn = _CheckpointFails(real)
                p._settle(p._conn, "timer")
                p._settle(p._conn, "timer")
        msgs = [r.getMessage() for r in caplog.records]
        assert sum("FAILED: planted" in m for m in msgs) == 1
        assert not any("INCOMPLETE" in m for m in msgs)
        caplog.clear()
        # Mid-episode: a blocked attempt first, then an error — both named.
        with p._lock:
            p._conn = real
            p._reset_episode()
        reader = sqlite3.connect(str(db), isolation_level=None)
        try:
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (1)")
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM t").fetchone()
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (2)")
            with caplog.at_level("WARNING", logger="utils.db_helpers"):
                with p._lock:
                    assert p._settle(real, "timer") == "pending"  # INCOMPLETE
                    p._conn = _CheckpointFails(real)
                    p._settle(p._conn, "timer")                   # then an error
                    p._conn = real
            msgs = [r.getMessage() for r in caplog.records]
            assert any("INCOMPLETE" in m for m in msgs)
            assert any("FAILED: planted" in m for m in msgs)
        finally:
            reader.close()
    finally:
        p.close()


def test_open_says_when_it_made_an_inherited_tail_durable(tmp_path, caplog):
    """r4 N6 / r5 N1: the journal can tell 'open settled a tail' from 'open
    found nothing' — and states only what is true (all frames in the DB)."""
    db = tmp_path / "x.db"
    first = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    with first.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    second = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with caplog.at_level("INFO", logger="utils.db_helpers"):
            with second.session() as c:
                c.execute("SELECT 1").fetchall()
        assert any("WAL frame(s) are in the DB file" in r.getMessage()
                   for r in caplog.records)
    finally:
        second.close()
        first._timer and first._timer.cancel()


# ── round 6: the file-identity check lives inside _settle ──────────────────

def _locked(p, fn):
    """Read owner state atomically w.r.t. the timer thread (r6 N3: unlocked
    reads could land between an abandon and a later step)."""
    with p._lock:
        return fn()


@pytest.mark.parametrize("blocked", [False, True])
def test_close_after_delete_abandons_never_promises(tmp_path, caplog, blocked):
    """r6 I1: delete the DB, then stop the service (close/atexit) — the third
    settle site. Pending commits must END as 'abandoned (close)': never
    'durable', never 'the next owner's open settles them' (a new file)."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    p.RECHECK_SECONDS = 3600
    reader = None
    with p.session() as c:
        c.execute("INSERT INTO t VALUES (1)")
    if blocked:
        reader = sqlite3.connect(str(db), isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        with p._lock:
            assert p._settle(p._conn, "timer") == "pending"
    base = p.checkpoints
    _unlink_db(db)
    if reader is not None:
        reader.close()
    with caplog.at_level("WARNING", logger="utils.db_helpers"):
        p.close()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("abandoned (close)" in m for m in msgs)
    assert not any("complete after" in m for m in msgs)
    assert not any("next owner's open settles" in m for m in msgs)
    assert p.checkpoints == base


def test_timer_abandons_pending_commits_without_an_episode(tmp_path, caplog):
    """r6 N3: the COMMON real case — a commit pending (no blocked episode),
    the file deleted, the timer first."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.3)
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p._lock:                       # commit + delete before the timer
                with p.session() as c:
                    c.execute("INSERT INTO t VALUES (1)")
                base = p.checkpoints
                _unlink_db(db)
            assert _wait_for(lambda: _locked(p, lambda: p.unsynced_age_s() == 0.0
                                             and p._timer is None))
        assert any("abandoned (timer)" in r.getMessage() for r in caplog.records)
        assert _locked(p, lambda: p.checkpoints) == base
        assert p.max_unsynced_age_s > 0.0       # the window is folded, not lost
    finally:
        p.close()


def test_timer_abandon_leaves_the_reopen_to_the_session(tmp_path):
    """r6 N3: after a timer abandon the NEXT SESSION reopens — once — with
    on_reopen run first (the anchor must move before the writer opens)."""
    db = tmp_path / "x.db"
    calls = []
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.05,
                             on_reopen=lambda: calls.append("reopen"))
    try:
        with p._lock:
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (1)")
            _unlink_db(db)
        assert _wait_for(lambda: _locked(p, lambda: p.unsynced_age_s() == 0.0
                                         and p._timer is None))
        assert p.reopens == 0 and p.active      # the timer did not reopen
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        assert p.reopens == 1 and calls == ["reopen"]
        assert _count(db) == 1                  # the new file has the new row
    finally:
        p.close()


def test_wal_only_deletion_is_seen_by_the_timer(tmp_path, caplog):
    """r6 N3: the timer's check covers the -wal, not only the .db."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=0.3)
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p._lock:
                with p.session() as c:
                    c.execute("INSERT INTO t VALUES (1)")
                for suffix in ("-wal", "-shm"):
                    Path(str(db) + suffix).unlink(missing_ok=True)
            assert _wait_for(lambda: _locked(p, lambda: p.unsynced_age_s() == 0.0
                                             and p._timer is None))
        assert any("abandoned (timer)" in r.getMessage() for r in caplog.records)
    finally:
        p.close()


def test_transient_stat_error_never_abandons_live_commits(tmp_path, monkeypatch):
    """r6 N1: EIO/EACCES on stat is not evidence the file went."""
    import errno
    from utils import db_helpers
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        real_stat = os.stat

        def flaky(path, *a, **k):
            if str(path).startswith(str(db)):
                raise OSError(errno.EIO, "planted EIO")
            return real_stat(path, *a, **k)

        monkeypatch.setattr(db_helpers.os, "stat", flaky)
        with p._lock:
            assert p._changed() is False
            result = p._settle(p._conn, "timer")
        monkeypatch.setattr(db_helpers.os, "stat", real_stat)
        assert result == "durable"
        assert _main_file_count(db) == 1
    finally:
        p.close()


def test_periodic_line_every_log_every_attempts(tmp_path, caplog):
    """r6 N3: a long episode logs at attempt 1 and every LOG_EVERY-th."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    p.LOG_EVERY = 3
    reader = sqlite3.connect(str(db), isolation_level=None)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (2)")
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p._lock:
                for _ in range(6):
                    p._settle(p._conn, "timer")
        lines = [r.getMessage() for r in caplog.records if "INCOMPLETE" in r.getMessage()]
        assert [("attempt 1 " in m, "attempt 3 " in m, "attempt 6 " in m) for m in lines] \
            == [(True, False, False), (False, True, False), (False, False, True)]
    finally:
        reader.close()
        p.close()


# ── round 7: no trusted open without a complete, stable identity ───────────

def test_delete_inside_the_open_window_is_refused_not_ghosted(tmp_path):
    """r7 I1: the DB (and sidecars) deleted DURING the open. The open must be
    refused (per-use from then on: loud, self-healing), never become a blind
    writer into the dead inode — every row must be on disk and intact."""
    db = tmp_path / "x.db"
    state = {"deleted": False}

    def schema_then_delete(conn):
        _schema(conn)
        if not state["deleted"]:
            state["deleted"] = True
            conn.commit()
            _unlink_db(db)

    p = PersistentConnection(db, on_open=schema_then_delete, checkpoint_seconds=3600)
    p.RETRY_SECONDS = 3600
    try:
        for i in range(5):
            with p.session() as c:
                c.execute("INSERT INTO t VALUES (?)", (i,))
        assert p.open_failures >= 1 and not p.active
        assert _count(db) == 5                  # on disk, a fresh reader sees them
        c = sqlite3.connect(str(db))
        try:
            assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            c.close()
    finally:
        p.close()


def test_stat_error_at_open_refuses_the_open(tmp_path, monkeypatch):
    """r7 I1: an identity that is UNKNOWN at open is not recorded — the open
    fails instead (r6 N1 must not turn into permanent blindness)."""
    import errno
    from utils import db_helpers
    db = tmp_path / "x.db"
    real_stat = os.stat
    state = {"fail": True}

    def flaky(path, *a, **k):
        if state["fail"] and str(path) == str(db) + "-wal":
            raise OSError(errno.EIO, "planted EIO")
        return real_stat(path, *a, **k)

    monkeypatch.setattr(db_helpers.os, "stat", flaky)
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    p.RETRY_SECONDS = 3600
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert not p.active and p.open_failures == 1
        assert p._ident is None
    finally:
        state["fail"] = False
        p.close()


def test_an_incomplete_record_reads_as_changed(tmp_path):
    """r7 I1 defence in depth: a recorded None/UNKNOWN never means
    'unchanged forever'."""
    from utils import db_helpers
    p = PersistentConnection(tmp_path / "x.db", on_open=_schema)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        real = p._ident
        U = db_helpers._UNKNOWN
        for i in range(3):
            for bad in (None, U):
                rec = list(real)
                rec[i] = bad
                rec = tuple(rec)
                p._ident = rec
                assert p._changed() is True, rec
        p._ident = real
        assert p._changed() is False
    finally:
        p.close()


def test_db_only_replacement_is_detected(tmp_path):
    """r7 N1: the .db replaced by another file while the -wal stays."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        other = tmp_path / "other.db"
        o = sqlite3.connect(str(other))
        o.execute("CREATE TABLE t (x INTEGER)")
        o.commit()
        o.close()
        with p._lock:
            assert p._settle(p._conn, "timer") in ("durable", "pending")
        os.replace(other, db)
        with p._lock:
            assert p._changed() is True
            assert p._settle(p._conn, "timer") == "abandoned"   # r7 N2
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        assert p.reopens == 1
    finally:
        p.close()


def test_replace_inside_the_open_window_is_refused(tmp_path):
    """r7 I1: the DB REPLACED (not deleted) during the open — the identity
    before and after differ, so the connection may be on either inode."""
    db = tmp_path / "x.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    c.close()
    state = {"done": False}

    def schema_then_replace(conn):
        _schema(conn)
        if not state["done"]:
            state["done"] = True
            other = tmp_path / "other.db"
            o = sqlite3.connect(str(other))
            o.execute("CREATE TABLE t (x INTEGER)")
            o.commit()
            o.close()
            os.replace(other, db)

    p = PersistentConnection(db, on_open=schema_then_replace, checkpoint_seconds=3600)
    p.RETRY_SECONDS = 3600
    try:
        with p.session() as conn:
            conn.execute("INSERT INTO t VALUES (1)")
        assert p.open_failures == 1 and not p.active
        assert _count(db) == 1
    finally:
        p.close()


def test_fresh_file_without_on_open_still_opens_persistent(tmp_path):
    """r7: a brand-new file with no schema step must still get a full
    identity (the forced read opens the -wal) — not be refused forever."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        assert p.active and p.open_failures == 0
    finally:
        p.close()


def test_absent_record_and_absent_file_reads_as_changed(tmp_path):
    """r7 I1, the ghost state itself: the record says 'absent' and the file
    IS absent now — None == None must not read as unchanged."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema)
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        _unlink_db(db)
        p._ident = (None, None, None)
        assert p._changed() is True
    finally:
        p.close()


# ── round 8: identity from what this PROCESS holds ──────────────────────────

_HOLDER = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("PRAGMA journal_mode=WAL")
c.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
c.execute("INSERT INTO t VALUES (999)")
c.execute("SELECT 1").fetchall()
print("ready", flush=True)
sys.stdin.readline()
c.close()
"""


def test_files_recreated_by_another_process_inside_the_open_are_refused(tmp_path):
    """r8 I1: deleted AND re-created by ANOTHER process inside the open window
    — the path looks stable, but no fd of ours holds the new inodes. The open
    must be refused (per-use), never a blind writer on the dead inode."""
    import subprocess
    import sys
    db = tmp_path / "x.db"
    holder_py = tmp_path / "holder.py"
    holder_py.write_text(_HOLDER)
    procs = []

    def schema_then_swap(conn):
        _schema(conn)
        if not procs:
            conn.commit()
            _unlink_db(db)
            pr = subprocess.Popen([sys.executable, "-I", str(holder_py), str(db)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True)
            procs.append(pr)
            assert pr.stdout.readline().strip() == "ready"

    p = PersistentConnection(db, on_open=schema_then_swap, checkpoint_seconds=3600)
    p.RETRY_SECONDS = 3600
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert not p.active and p.open_failures == 1, "trusted a re-created file"
    finally:
        p.close()
        for pr in procs:
            try:
                pr.communicate("\n", timeout=30)
            except subprocess.TimeoutExpired:
                pr.kill()
                pr.communicate(timeout=30)
    assert _count(db) == 2                      # holder's row + ours, on disk
    c = sqlite3.connect(str(db))
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        c.close()


def test_refused_reopen_reruns_the_hook_on_every_retry(tmp_path, monkeypatch):
    """r8 N1: a reopen whose open is refused owes on_reopen again before the
    retry — otherwise a stale anchor fails every later capture."""
    from utils import db_helpers
    db = tmp_path / "x.db"
    calls = []
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600,
                             on_reopen=lambda: calls.append(1))
    p.RETRY_SECONDS = 0.0
    try:
        with p.session() as c:
            c.execute("SELECT 1").fetchall()
        real = db_helpers.connect_tuned
        state = {"fail": 1}

        def flaky(path, **kw):
            if state["fail"] and kw.get("check_same_thread") is False:
                state["fail"] -= 1
                raise sqlite3.OperationalError("planted refused reopen")
            return real(path, **kw)

        monkeypatch.setattr(db_helpers, "connect_tuned", flaky)
        _unlink_db(db)
        with p.session() as c:                  # reopen: hook, open refused
            c.execute("SELECT 1").fetchall()
        assert calls == [1] and not p.active
        with p.session() as c:                  # retry: hook AGAIN, then open
            c.execute("SELECT 1").fetchall()
        assert calls == [1, 1] and p.active
        with p.session() as c:                  # settled: no more hooks
            c.execute("SELECT 1").fetchall()
        assert calls == [1, 1]
    finally:
        p.close()


def test_symlinked_db_opens_persistent(tmp_path):
    """r8 N2: SQLite puts the sidecars beside the symlink's TARGET."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "link.db"
    link.symlink_to(real_dir / "x.db")
    p = PersistentConnection(link, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        assert p.active and p.open_failures == 0
    finally:
        p.close()


def test_refused_open_is_logged_and_its_connection_closed(tmp_path, caplog):
    """r8 N3: a refusal is SAID, and the refused connection does not leak."""
    db = tmp_path / "x.db"

    def schema_then_delete(conn):
        _schema(conn)
        conn.commit()
        _unlink_db(db)

    p = PersistentConnection(db, on_open=schema_then_delete, checkpoint_seconds=3600)
    p.RETRY_SECONDS = 3600
    try:
        with caplog.at_level("WARNING", logger="utils.db_helpers"):
            with p.session() as c:
                c.execute("SELECT 1").fetchall()
        assert any("identity not established" in r.getMessage() for r in caplog.records)
        held = os.listdir("/proc/self/fd")
        leaked = [n for n in held
                  if os.path.realpath(f"/proc/self/fd/{n}").startswith(str(db))
                  and "(deleted)" in os.readlink(f"/proc/self/fd/{n}")]
        assert leaked == [], f"refused connection still holds {leaked}"
    finally:
        p.close()


def test_shm_only_deletion_is_a_change(tmp_path):
    """r8 P1: deleting only the -shm (pre-existing corruption path at HEAD
    once a second process builds a new one) is detected as a change."""
    db = tmp_path / "x.db"
    p = PersistentConnection(db, on_open=_schema, checkpoint_seconds=3600)
    try:
        with p.session() as c:
            c.execute("INSERT INTO t VALUES (1)")
        Path(str(db) + "-shm").unlink()
        with p._lock:
            assert p._changed() is True
            assert p._settle(p._conn, "timer") == "abandoned"
    finally:
        p.close()
