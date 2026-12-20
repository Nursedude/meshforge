"""SQLite connection helpers — single source of truth for tuned pragmas.

Why this exists: a 1.95 GB rollback-journal-mode node_history.db wedged the
:5000 map service on a fleet box (2026-04-26) for 16+ minutes during a prune.
The fix was WAL + synchronous=NORMAL + journal_size_limit; this module
guarantees every SQLite consumer in MeshForge gets the same treatment.

Usage:
    from utils.db_helpers import connect_tuned

    conn = connect_tuned(self.db_path)
    try:
        conn.execute("INSERT INTO ...")
        conn.commit()
    finally:
        conn.close()

Phase 2 will add a lint rule (MF011) flagging bare sqlite3.connect() outside
this module + tests, mirroring MF007/MF008/MF009.
"""

import logging
import os
import sqlite3
import threading
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Dict, List, Optional, Union

logger = logging.getLogger(__name__)

# 64 MB cap on WAL/journal growth. Matches /opt/meshforge-maps'
# maps_node_history.db (commit 222265e, 2026-04-20) and node_history.db
# (commit fe11e83, 2026-04-26). Lower than that risks frequent
# checkpoints; higher risks the multi-GB SD-card wedge we just fixed.
DEFAULT_JOURNAL_SIZE_LIMIT = 67_108_864

# busy_timeout — how long a writer waits for a lock before SQLITE_BUSY.
# 30 s is generous for Pi-class storage where checkpoints can briefly
# block writers; matches NodeHistoryDB's prior `timeout=30`.
DEFAULT_BUSY_TIMEOUT_SECONDS = 30.0


# Sentinel for "use sqlite3's default isolation_level (deferred autocommit)".
_DEFAULT_ISOLATION = object()


def _is_readonly_uri(uri: bool, path: Union[str, Path]) -> bool:
    """True when this open is read-only, so file-writing pragmas are skipped.

    Only a URI open can be read-only, and only via a `mode=` parameter in its
    query string. Parsed rather than substring-matched so a database whose
    PATH happens to contain "mode=ro" is not mistaken for a read-only open.
    `mode=ro` is the read-only mode; `memory` is writable, `rw`/`rwc` are not
    read-only.
    """
    if not uri:
        return False
    try:
        query = urllib.parse.urlparse(str(path)).query
        return "ro" in urllib.parse.parse_qs(query).get("mode", [])
    except (ValueError, AttributeError):
        return False


def connect_tuned(
    path: Union[str, Path],
    *,
    busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
    journal_size_limit: int = DEFAULT_JOURNAL_SIZE_LIMIT,
    check_same_thread: bool = True,
    isolation_level=_DEFAULT_ISOLATION,
    uri: bool = False,
) -> sqlite3.Connection:
    """Open a SQLite connection with the MeshForge-standard pragmas.

    - journal_mode=WAL: per-commit fsyncs no longer rewrite the entire
      DB file. The change is persistent on the DB header — first open
      after a fresh file (or rollback-journal DB) performs the conversion.
    - synchronous=NORMAL: with WAL this is durable across power loss
      across most-recent commits; sufficient for telemetry. Per-connection.
    - journal_size_limit: caps WAL file growth so a long-running writer
      can't balloon it to multi-GB.
    - busy_timeout: configured via sqlite3.connect's `timeout` parameter,
      which sets PRAGMA busy_timeout for us.

    Args:
        path: Database file path (str or Path).
        busy_timeout_seconds: How long a writer waits for a lock.
        journal_size_limit: Cap on WAL file size in bytes.
        check_same_thread: Pass-through to sqlite3.connect. Set False
            when sharing the connection across threads with external locking.
        isolation_level: Pass-through. Default keeps sqlite3's default
            (auto-begin DEFERRED transactions). Pass None for autocommit
            or "DEFERRED"/"IMMEDIATE"/"EXCLUSIVE" for explicit modes.
        uri: Pass-through. Set True when path is a URI like
            "file:/.../db?mode=ro" (read-only readers).

    Returns:
        A tuned sqlite3.Connection. Caller owns lifecycle (close it).
    """
    kwargs = dict(
        timeout=busy_timeout_seconds,
        check_same_thread=check_same_thread,
        uri=uri,
    )
    if isolation_level is not _DEFAULT_ISOLATION:
        kwargs["isolation_level"] = isolation_level
    # Sensed BEFORE the open (Fable seam r1 F1): a -shm already on disk means
    # another connection — in ANY process, e.g. a WAL anchor the map service
    # holds — has this DB open, so our close will not be the last and will not
    # checkpoint. Such a connection gets synchronous=FULL below.
    shared = _shm_present(path, uri)
    conn = sqlite3.connect(str(path), **kwargs)
    # journal_mode / journal_size_limit WRITE to the database file, so on a
    # read-only connection they raise "attempt to write a readonly database"
    # and the connect fails outright. The docstring above has advertised
    # `mode=ro` readers since this helper was written, and MF013 requires every
    # consumer to come through here — so a read-only reader had to choose
    # between the lint rule and read-only, and the rule usually won. That is a
    # tool forcing the weaker guarantee (2026-09-05).
    #
    # WAL is a property of the DATABASE, not of a connection: whichever writer
    # opened it already set it, and a reader neither needs nor can change it.
    # Skipping these on a read-only open therefore loses nothing.
    if not _is_readonly_uri(uri, path):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA journal_size_limit={int(journal_size_limit)}")
    # synchronous is per-connection and legal read-only; harmless either way.
    # A SHARED open gets FULL: its close no longer checkpoints, so NORMAL would
    # leave commits unsynced until some later checkpoint. Decided from the FILE,
    # not this process's anchor table, so a writer in another process than the
    # anchor holder is covered too. Residual (named): a connection opened
    # BEFORE another process's anchor appears keeps NORMAL for its lifetime.
    conn.execute(f"PRAGMA synchronous={'FULL' if shared else 'NORMAL'}")
    return conn


# ── WAL anchor seam (REL-1 SD writes, 2026-12-13) ───────────────────────────
# Per-use connect_tuned + close: when nothing else holds the DB every close is
# the LAST, so SQLite checkpoints, unlinks -wal/-shm, and the next open
# rebuilds a 32 KB -shm (>= 6 DBs across both twins, 12-13). A long-lived
# owner holds ONE idle connection per resolved path; every per-use call site
# then stops churning, unchanged. Refcounted: owners of one DB share it.
# Release ONLY a hold that returned True — a failed hold owns no count.
_anchor_lock = threading.Lock()
_anchors: Dict[str, List] = {}        # key -> [connection, refcount]
_anchor_failures = 0


def _anchor_key(path: Union[str, Path], uri: bool = False) -> Optional[str]:
    """Resolved DB file path, or None (memory DB, unparsable). Never raises."""
    try:
        s = str(path)
        if uri and s.startswith("file:"):    # a plain path with uri=True is a path
            s = urllib.parse.unquote(urllib.parse.urlparse(s).path)
        if not s or s == ":memory:":
            return None
        return os.path.realpath(s)
    except (ValueError, TypeError, OSError):  # e.g. a NUL byte in the path
        return None


def _shm_present(path: Union[str, Path], uri: bool) -> bool:
    key = _anchor_key(path, uri)
    return key is not None and os.path.exists(key + "-shm")


def hold_wal_anchor(path: Union[str, Path]) -> bool:
    """Hold one idle connection on ``path`` (refcounted). True = held.

    False = could not open (counted in ``wal_anchor_failures``): an
    optimisation lost, not an outage — per-use connects keep working.
    Never queried; autocommit, so it can never pin a WAL snapshot.
    """
    global _anchor_failures
    key = _anchor_key(path)
    if key is None:
        return False
    with _anchor_lock:
        if key in _anchors:
            _anchors[key][1] += 1
            return True
    # Opened OUTSIDE the lock: the open may wait out busy_timeout, which must
    # not stall another owner's release.
    try:
        conn = connect_tuned(key, check_same_thread=False, isolation_level=None)
        # One autocommit read OPENS the -wal/-shm (r6 N2): on a just-created
        # file `journal_mode=WAL` alone never does, and an anchor that is
        # never queried was hollow — sidecars still unlinked on every per-use
        # close. Autocommit: the read ends at once, no snapshot is pinned.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except Exception as e:                # never raises into an owner's start path
        with _anchor_lock:
            _anchor_failures += 1
        logger.warning("WAL anchor not held on %s (%s): connect-per-use "
                       "continues (more SD writes)", key, e)
        return False
    with _anchor_lock:
        if key in _anchors:               # lost a race: share the winner's
            _anchors[key][1] += 1
        else:
            _anchors[key], conn = [conn, 1], None
    if conn is not None:
        conn.close()
    return True


def release_wal_anchor(path: Union[str, Path]) -> None:
    """Drop one hold; the last one closes the anchor. Unheld = no-op."""
    key = _anchor_key(path)
    with _anchor_lock:
        ent = _anchors.get(key)
        if ent is None:
            return
        ent[1] -= 1
        if ent[1] > 0:
            return
        del _anchors[key]
    try:
        ent[0].close()
    except sqlite3.Error as e:
        logger.debug("WAL anchor close on %s: %s", key, e)


def wal_anchor_held(path: Union[str, Path]) -> bool:
    return _anchor_key(path) in _anchors


def wal_anchor_connection(path: Union[str, Path]) -> Optional[sqlite3.Connection]:
    """The idle anchor itself (introspection/tests only — never query it)."""
    ent = _anchors.get(_anchor_key(path))
    return ent[0] if ent else None


def wal_anchor_failures() -> int:
    """Process-wide count of anchor opens that failed (witness, #9)."""
    return _anchor_failures


# ── Persistent writer seam (REL-1 SD writes, 2026-12-19) ────────────────────
# The anchor above stops the -wal/-shm churn, but each per-use connection
# still opens the WAL with O_CREATE, and SQLite fsyncs the DIRECTORY on that
# connection's first WAL sync. Measured 12-19 (strace, SQLite 3.46.1, SD
# ext4, 50 inserts): per-use 200 fdatasync · anchor + per-use FULL 104 · ONE
# persistent connection NORMAL 4. On moc the config DIR was the top fsync
# inode (94 / 30 min). A long-lived owner therefore writes through ONE
# connection; everyone else stays per-use.
SETTLE_DURABLE = "durable"        # every WAL frame is in the synced DB file
SETTLE_PENDING = "pending"        # not yet: the clock runs, a recheck is armed
SETTLE_ABANDONED = "abandoned"    # the file was replaced/deleted: commits gone
_UNKNOWN = object()               # a stat that failed for a reason other than ENOENT


def _fd_idents() -> Optional[Dict[int, tuple]]:
    """{fd: (dev, ino)} of every fd this process holds (Linux /proc), or None
    when unreadable. stat() on /proc/self/fd/N follows the magic link to the
    OPEN file, so a deleted file still reports the inode the fd is on."""
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        return None
    out: Dict[int, tuple] = {}
    for name in names:
        try:
            st = os.stat(f"/proc/self/fd/{name}")
        except OSError:
            continue                      # closed meanwhile (or the listdir fd)
        out[int(name)] = (st.st_dev, st.st_ino)
    return out


def _real_ident(ident) -> bool:
    """A (dev, ino) pair — not None (absent) and not _UNKNOWN (stat failed)."""
    return isinstance(ident, tuple)


class _IdentityNotEstablished(Exception):
    """A persistent open whose file identity could not be pinned (r7 I1)."""


class PersistentConnection:
    """One owner-held connection, serialised by a lock, used as a session.

    ``session()`` yields the connection and commits on success / rolls back
    on an exception, like the per-use ``_get_connection`` helpers it
    replaces. A nested session on the same thread joins the outer one
    (no inner commit; the outer decides). Use it as a plain ``with`` only:
    a session suspended inside a generator and finalised on ANOTHER thread
    cannot release the lock (RLock is owner-bound).

    Honest degradation, never a silent ghost:
      * the DB file OR its -wal replaced/deleted (identity changed) -> close
        + reopen, counted in ``reopens`` — a connection to an unlinked inode
        would otherwise write into nothing forever (review N1: a deleted
        -wal alone made the owner write into a ghost; per-use raised);
      * the open fails -> per-use ``connect_tuned`` sessions (the old
        behaviour), counted in ``open_failures``; the persistent open is
        retried after ``RETRY_SECONDS``, logged on the first failure and
        every ``LOG_EVERY``-th (review N4: never a journal line per packet);
      * ``quick_check`` not ok at open -> ERROR log + ``integrity_failures``;
        the DB is never deleted or rewritten here — damage is SHOWN.

    Durability (owner's decision, ``synchronous``). SQLite's documented
    guarantee: WAL + NORMAL does not corrupt the DB on power loss (frames
    are checksummed, a torn tail is discarded) — PROVIDED the storage
    honours flush; the newest commits may roll back. NOT covered: the
    upstream WAL-reset race (SQLite 3.7.0-3.51.2, fixed 3.51.3; NOT in
    Debian's 3.46.1-7+deb13u2, the fleet's lib 12-19) — two connections
    writing/checkpointing at the same instant. This owner serialises its
    writes AND checkpoints on one connection (fewer concurrent actors than
    per-use); other processes' connections remain a residual. With
    ``checkpoint_seconds`` set, the first unsynced commit starts a monotonic
    clock and a PASSIVE checkpoint makes it durable that many seconds later.
    A reader pinning a snapshot can make that checkpoint INCOMPLETE: it is
    then counted and retried every RECHECK_SECONDS, and ``unsynced_age_s()``
    keeps growing — the bound is witnessed by that age, never assumed.
    Named residuals (Fable r4): an idle second owner (an open TUI) does not
    settle ANOTHER owner's orphaned tail until its own next session or the
    next owner's open; the open-time settle holds the lock for the inherited
    WAL's backfill (0.1 s at 4 MB, ~3.6 s at 64 MB on a loaded SD); an
    atexit close waits on the lock (up to busy_timeout) and is best-effort
    where another atexit ends in os._exit (RNS) — the next open settles.
    (Fable r5) Every owner settles ANY pending frame, its own or another
    process's: an open TUI is a second PASSIVE checkpointer (<= one per
    checkpoint_seconds) beside the gateway — one more actor for the WAL-reset
    race above. The -wal (size, mtime_ns) start relies on fine-grained mtime
    (kernel >= 6.13; moc4 ran 6.12 on 12-20): there a same-size, no-row
    commit in the settle's own tick can be missed (DML is caught by
    total_changes; TrafficCapture's only DDL is settled at open).

    ``on_open(conn)`` runs on every (re)open — row_factory, per-connection
    pragmas, CREATE IF NOT EXISTS schema (a replaced file is empty).
    ``on_reopen()`` runs after the drop and BEFORE the reopen (e.g. move a WAL
    anchor off the dead inode).
    """

    RETRY_SECONDS = 30.0
    LOG_EVERY = 100

    def __init__(self, path: Union[str, Path], *, synchronous: str = "NORMAL",
                 on_open=None, on_reopen=None,
                 checkpoint_seconds: Optional[float] = None,
                 integrity_check: bool = False):
        if synchronous not in ("OFF", "NORMAL", "FULL", "EXTRA"):
            raise ValueError(f"synchronous={synchronous!r}")
        if checkpoint_seconds is not None and not checkpoint_seconds > 0:
            raise ValueError(f"checkpoint_seconds={checkpoint_seconds!r}")
        if checkpoint_seconds is not None and synchronous == "OFF":
            # A checkpoint at OFF backfills without fsync: the bound's witness
            # would report durability that never happened (r3 N4).
            raise ValueError("checkpoint_seconds needs synchronous >= NORMAL")
        # realpath: SQLite puts -wal/-shm beside a symlink's TARGET (r8 N2).
        self._path = os.path.realpath(str(path))
        self._reopen_pending = False  # an on_reopen is owed before the next open
        self._sync = synchronous
        self._on_open = on_open
        self._on_reopen = on_reopen
        self._ckpt_s = checkpoint_seconds
        self._integrity = integrity_check
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._ident = None            # ((db dev, ino), (wal dev, ino) | None)
        self._depth = 0
        self._session_conn: Optional[sqlite3.Connection] = None
        self._closed = False
        self._retry_at = 0.0          # monotonic; no persistent open before it
        self._timer: Optional[threading.Timer] = None
        self._synced_changes = 0      # conn.total_changes at the last checkpoint
        self._unsynced_since: Optional[float] = None   # monotonic, first unsynced commit
        self._integrity_done = False
        self._episode = 0             # failed settles since the last success
        self._err_logged = False      # this episode already said its error
        self._inc_logged = False      # this episode already said INCOMPLETE
        self._settled_wal_sig = None  # -wal (size, mtime_ns) at the last settle
        self.reopens = 0
        self.open_failures = 0
        self.integrity_failures = 0
        self.checkpoints = 0
        self.checkpoint_incomplete = 0
        self.checkpoint_errors = 0
        self.max_unsynced_age_s = 0.0  # high-water of a COMPLETED window

    @staticmethod
    def _stat_ident(path: str):
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        except OSError:
            return _UNKNOWN          # EIO/EACCES/ENOMEM: cannot tell (r6 N1)
        return (st.st_dev, st.st_ino)

    def _file_ident(self):
        """(db, wal, shm) at the PATHS. -shm included (r8 P1): deleting only
        the -shm under a live owner let a second process build a new one and
        corrupt the DB — pre-existing at HEAD, now detected as a change."""
        return (self._stat_ident(self._path),
                self._stat_ident(self._path + "-wal"),
                self._stat_ident(self._path + "-shm"))

    def _changed(self) -> bool:
        cur = self._file_ident()
        if _UNKNOWN in cur:
            # A transient stat error NOW is not evidence the file went: never
            # abandon live commits on it (r6 N1); the next check decides.
            return False
        if not all(_real_ident(r) for r in self._ident):
            # An incomplete RECORD must never mean "unchanged forever" (r7
            # I1): treat it as changed, so the session reopens and the open
            # re-establishes a full identity (or fails loudly).
            return True
        return cur != self._ident

    def _abandon(self, where: str) -> None:
        """Lock held. The DB file (or its -wal) was replaced/deleted while
        commits were pending: they ENDED, and not as "durable" (r4 N5). ONE
        path for every place that can notice — the session's reopen AND the
        recheck timer (r5 I1: the timer used to settle the DEAD inode and log
        "commits durable" for rows that were gone)."""
        if self._unsynced_since is not None or self._episode:
            logger.warning("checkpoint on %s abandoned (%s) after %d failed "
                           "attempt(s) and %.1fs: the DB file was replaced or "
                           "deleted, its unsynced commits may have gone with it",
                           self._path, where, self._episode,
                           self.unsynced_age_s())
        self._fold_age()
        self._unsynced_since = None
        self._reset_episode()

    def _drop(self) -> None:
        self._fold_age()
        conn, self._conn, self._ident = self._conn, None, None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as e:
                logger.debug("persistent connection close on %s: %s",
                             self._path, e)

    def _open(self) -> Optional[sqlite3.Connection]:
        if time.monotonic() < self._retry_at:
            return None
        conn = None
        # DB identity BEFORE the connect (review N7): a replace in between
        # then reads as "changed" on the next session -> a harmless reopen,
        # never a connection on the old inode recorded as the new one.
        db_ident = self._stat_ident(self._path)
        try:
            conn = connect_tuned(self._path, check_same_thread=False)
            conn.execute(f"PRAGMA synchronous={self._sync}")
            if self._on_open is not None:
                self._on_open(conn)
                conn.commit()
            # Force the -wal open (a fresh file's WAL may not exist yet), then
            # establish what this connection is ON. Fable r7 I1: an identity
            # recorded as None/UNKNOWN (a delete inside the open window, a
            # stat error) blinded _changed() for the process's life — ghost
            # writes with "durable" witnesses, and silent corruption once a
            # second process wrote the new file. An open without a complete,
            # stable identity is NOT trusted: it fails like any other open
            # (per-use, loud, retried) instead of becoming a blind writer.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            post_db, post_wal, post_shm = self._file_ident()
            # r8 I1: the PATH being stable is not enough — files deleted and
            # RE-CREATED by another process inside the window look stable.
            # The truth is what this PROCESS holds: each of db/-wal/-shm at
            # the path must be held by one of our fds. A file another process
            # re-created is held by none of ours. (NOT "fds opened by this
            # open": SQLite parks a closed connection's fd while others in
            # the process hold locks on the inode and REUSES it on the next
            # open — a legitimately reused fd carries the right inode.)
            # Residual: another connection IN THIS PROCESS opening the
            # re-created file inside the same window.
            fds_after = _fd_idents()
            if fds_after is None:
                raise _IdentityNotEstablished("cannot read /proc/self/fd")
            held = set(fds_after.values())
            if not all(_real_ident(i) for i in (post_db, post_wal, post_shm)) \
                    or (db_ident is not None and db_ident != post_db) \
                    or not {post_db, post_wal, post_shm} <= held:
                raise _IdentityNotEstablished(
                    f"file identity not established across the open "
                    f"(before={db_ident!r} db={post_db!r} wal={post_wal!r} "
                    f"shm={post_shm!r}; held by this process: "
                    f"db={post_db in held} wal={post_wal in held} "
                    f"shm={post_shm in held}) — replaced/deleted while "
                    f"opening, or stat failed")
        except Exception as e:        # an optimisation lost, not an outage
            self.open_failures += 1
            self._retry_at = time.monotonic() + self.RETRY_SECONDS
            if isinstance(e, sqlite3.DatabaseError) and \
                    not isinstance(e, sqlite3.OperationalError):
                # "file is not a database" / "malformed": damage, not a lost
                # optimisation (r2 N4) — the integrity witness, at ERROR.
                self.integrity_failures += 1
                logger.error("SQLite DB on %s is damaged (%s) — left in place "
                             "for inspection", self._path, e)
            elif self.open_failures == 1 or self.open_failures % self.LOG_EVERY == 0:
                logger.warning("persistent connection not opened on %s (%s; "
                               "failure #%d): per-use connects continue (more "
                               "SD writes), retry in %.0fs", self._path, e,
                               self.open_failures, self.RETRY_SECONDS)
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            return None
        # Once per owner (r2 N3): a later reopen/retry runs inside a capture
        # session under the lock, where a cold full-file read can take seconds.
        if self._integrity and not self._integrity_done:
            self._integrity_done = True
            self._check_integrity(conn)
        self._conn = conn
        self._ident = (post_db, post_wal, post_shm)   # verified above, all held
        self._synced_changes = conn.total_changes
        # Whatever is pending is decided by SQLite, not by us (r3 F1): a WAL
        # INHERITED from a previous owner (restart, crash, deploy) may hold
        # commits nobody synced. Settle it now — an empty WAL costs no fsync;
        # if a reader blocks it, the clock starts at this open (an UNDER-
        # estimate of the inherited tail's true age, which predates us).
        # Commits pending on a dropped connection of OURS went to a file that
        # was replaced under us; their age was folded into the max in _drop.
        self._unsynced_since = None
        if self._ckpt_s is not None:
            self._settle(conn, "open")
        return conn

    def _check_integrity(self, conn: sqlite3.Connection) -> None:
        try:
            rows = conn.execute("PRAGMA quick_check(5)").fetchall()
            bad = [r[0] for r in rows if r[0] != "ok"]
        except sqlite3.DatabaseError as e:
            bad = [str(e)]
        if bad:
            self.integrity_failures += 1
            logger.error("SQLite quick_check NOT ok on %s: %s — the DB is "
                         "left in place for inspection", self._path,
                         "; ".join(bad))

    def _current(self) -> Optional[sqlite3.Connection]:
        if self._closed:
            return None
        if self._conn is not None and self._changed():
            self._abandon("reopen")
            self._drop()
            self.reopens += 1
            # BETWEEN drop and open: SQLite shares ONE -shm node per DB inode
            # in a process, so any other in-process connection (an idle WAL
            # anchor) still on the deleted -shm makes the new open fail with
            # "disk I/O error". The hook releases/re-holds such connections.
            self._reopen_pending = True
            return self._open_after_hook()
        if self._conn is None:
            # r8 N1: a refused reopen left the anchor wherever the hook put
            # it; every retry re-runs the hook, or a stale anchor (on a -shm
            # deleted again inside the window) fails every capture forever.
            return self._open_after_hook() if self._reopen_pending else self._open()
        return self._conn

    def _open_after_hook(self) -> Optional[sqlite3.Connection]:
        if time.monotonic() < self._retry_at:
            return None                   # backing off: no hook, no open
        if self._on_reopen is not None:
            try:
                self._on_reopen()
            except Exception as e:
                logger.warning("on_reopen for %s failed: %s", self._path, e)
        conn = self._open()
        if conn is not None:
            self._reopen_pending = False
        return conn

    # ── bounded loss window — ONE seam for "is anything not yet durable?" ──
    # Fable r2 F1 and r3 F1 were the same defect kind: in-process bookkeeping
    # claimed durability SQLite never did (a pinned checkpoint counted as
    # done; a WAL inherited across an owner restart read as age 0.0). The
    # seam: pending-ness is decided ONLY by SQLite's own checkpoint row, in
    # ONE method (_settle), called at every point where durability is
    # asserted — open (an inherited tail), the timer, and close. A commit
    # only STARTS the clock; it never ends it.
    RECHECK_SECONDS = 5.0

    def _arm(self, delay: float) -> None:
        """Lock held. A weakref, so an unclosed owner is not kept alive by
        its own timer (r2 N2). ``_timer`` is set only once the thread really
        started (r3 N5): a failed start leaves it None, so the next commit
        or settle re-arms instead of trusting a dead timer."""
        ref = weakref.ref(self)

        def fire() -> None:
            owner = ref()
            if owner is not None:
                owner._checkpoint_due(threading.current_thread())

        t = threading.Timer(delay, fire)
        t.daemon = True
        try:
            t.start()
        except RuntimeError as e:             # "can't start new thread"
            self.checkpoint_errors += 1
            logger.warning("checkpoint timer for %s not started (%s); the "
                           "unsynced age keeps growing", self._path, e)
            return
        self._timer = t

    def _start_clock(self) -> None:
        """Lock held. The OLDEST pending commit sets the clock (never reset
        by a newer one)."""
        if self._unsynced_since is None:
            self._unsynced_since = time.monotonic()

    def _after_commit(self) -> None:
        """Lock held. A commit (or a rollback after an explicit commit, r3
        N7) on the persistent connection may leave frames unsynced."""
        if self._ckpt_s is None or self._conn is None:
            return
        # total_changes misses frame-writing commits that change no rows
        # (DDL, PRAGMA user_version, ANALYZE — r4 N1); the WAL file's own
        # (size, mtime) is SQLite-side evidence of a write since the settle.
        if (self._conn.total_changes == self._synced_changes
                and self._wal_sig() == self._settled_wal_sig):
            return
        self._start_clock()
        if self._timer is None:
            self._arm(self._ckpt_s)

    def _wal_sig(self):
        try:
            st = os.stat(self._path + "-wal")
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns)

    def _fold_age(self) -> None:
        """Lock held. The worst observed age, INCLUDING a window that never
        completed (r3 N3) — called before the clock is reset or abandoned."""
        if self._unsynced_since is not None:
            self.max_unsynced_age_s = max(self.max_unsynced_age_s,
                                          time.monotonic() - self._unsynced_since)

    def _settle(self, conn: sqlite3.Connection, why: str) -> str:
        """Lock held. THE durability decision. PASSIVE checkpoint; True only
        when its own row says every WAL frame is backfilled (and, with
        synchronous >= NORMAL — enforced at construction — fsynced). On
        anything else the clock runs (started now if it was not) and a
        recheck is armed. Never raises.

        Journal contract (the out-of-process witness): ONE line when an
        episode starts (per KIND — a blocked checkpoint and an error each
        say why, once; r5 N2), one every LOG_EVERY attempts while it lasts,
        and ONE end line: "complete … durable after Ns" or "abandoned".

        Returns SETTLE_DURABLE, SETTLE_PENDING or SETTLE_ABANDONED. The
        replaced/deleted-file check is HERE, not at the call sites: r5 I1
        (timer) and r6 I1 (close) were the same lie at two callers that had
        each forgotten it — a dead inode is never settled, by anyone."""
        if self._ident is not None and self._changed():
            self._abandon(why)
            return SETTLE_ABANDONED
        changes = conn.total_changes
        err: Optional[Exception] = None
        try:
            busy, log, done = conn.execute(
                "PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        except sqlite3.Error as e:
            err = e
            busy, log, done = None, None, None
        if err is None and busy == 0 and log is not None and log >= 0 \
                and log == done:
            if self._episode:
                logger.warning("checkpoint (%s) on %s complete after %d failed "
                               "attempt(s): commits durable after %.1fs (bound "
                               "%.0fs)", why, self._path, self._episode,
                               self.unsynced_age_s(), self._ckpt_s)
            elif why == "open" and log:
                # `log` is the WAL's frame count, not what THIS call copied
                # (r5 N1) — so say only what is true: all of it is in the DB.
                logger.info("checkpoint (open) on %s: all %d WAL frame(s) are "
                            "in the DB file — any tail a previous owner left "
                            "is durable", self._path, log)
            self._reset_episode()
            self._fold_age()
            self._synced_changes = changes
            self._settled_wal_sig = self._wal_sig()
            self._unsynced_since = None
            self.checkpoints += 1
            return SETTLE_DURABLE
        self._episode += 1
        then = ("no retry: closing — the next owner's open settles it"
                if why == "close" else f"retry in {self.RECHECK_SECONDS:.0f}s")
        periodic = self._episode % self.LOG_EVERY == 0
        if err is not None:
            self.checkpoint_errors += 1
            if not self._err_logged or periodic:
                self._err_logged = True
                logger.warning("checkpoint (%s) on %s FAILED: %s — commits not "
                               "yet durable, %s (attempt %d of this episode, "
                               "error #%d)", why, self._path, err, then,
                               self._episode, self.checkpoint_errors)
        else:
            self.checkpoint_incomplete += 1
            if not self._inc_logged or periodic:
                self._inc_logged = True
                logger.warning("checkpoint (%s) on %s INCOMPLETE (busy=%s log=%s "
                               "checkpointed=%s) — commits not yet durable, %s "
                               "(attempt %d of this episode)", why, self._path,
                               busy, log, done, then, self._episode)
        self._start_clock()
        if self._timer is None and not self._closed:
            self._arm(min(self.RECHECK_SECONDS, self._ckpt_s))
        return SETTLE_PENDING

    def _reset_episode(self) -> None:
        self._episode = 0
        self._err_logged = False
        self._inc_logged = False

    def _checkpoint_due(self, me: threading.Thread) -> None:
        with self._lock:
            if self._timer is not me:         # cancelled or superseded (r2 N1)
                return
            self._timer = None
            conn = self._conn
            if conn is None or self._closed:
                return
            # A replaced/deleted file is abandoned INSIDE _settle; the
            # connection is left for the next session's _current to drop +
            # reopen (with on_reopen moving the anchor first).
            self._settle(conn, "timer")

    def unsynced_age_s(self) -> float:
        """Seconds the oldest not-yet-durable commit has waited (0.0 = none).
        The loss window holds while this stays <= checkpoint_seconds (+ the
        timer's own latency)."""
        since = self._unsynced_since
        return 0.0 if since is None else max(0.0, time.monotonic() - since)

    @property
    def active(self) -> bool:
        return self._conn is not None and not self._closed

    @property
    def checkpoint_seconds(self) -> Optional[float]:
        return self._ckpt_s

    def connection_for_tests(self) -> Optional[sqlite3.Connection]:
        return self._conn

    def session(self):
        """Context manager: the persistent connection, or a per-use fallback."""
        return _PersistentSession(self)

    def close(self) -> None:
        """Close for good (idempotent); later sessions run per-use. The tail
        is settled first; if that is incomplete it is SAID, and the next
        owner's open settles it (r3 F1) — durability never rests on close()
        being called."""
        with self._lock:
            if self._closed:
                return
            if self._conn is not None and self._ckpt_s is not None:
                if self._settle(self._conn, "close") == SETTLE_PENDING:
                    logger.warning("closing %s with %.0fs of commits NOT yet "
                                   "durable; the next owner's open settles them",
                                   self._path, self.unsynced_age_s())
            self._closed = True
            self._drop()


class _PersistentSession:
    def __init__(self, owner: PersistentConnection):
        self._o = owner
        self._conn: Optional[sqlite3.Connection] = None
        self._per_use = False
        self._outer = False

    def __enter__(self) -> sqlite3.Connection:
        o = self._o
        o._lock.acquire()
        try:
            if o._depth > 0:
                self._conn = o._session_conn      # nested: join the outer
            else:
                self._conn = o._current()
                self._outer = True
                if self._conn is None:            # closed, failed, or backing off
                    self._per_use = True
                    self._conn = connect_tuned(o._path)
                    if o._on_open is not None:
                        o._on_open(self._conn)
                o._session_conn = self._conn
            o._depth += 1
            return self._conn
        except BaseException:
            if self._per_use and self._conn is not None:
                self._conn.close()
            o._lock.release()
            raise

    def __exit__(self, exc_type, exc, tb) -> bool:
        o = self._o
        try:
            if self._outer:
                try:
                    if exc_type is None:
                        self._conn.commit()
                    else:
                        self._conn.rollback()
                finally:
                    # Also after a rollback: an explicit conn.commit() inside
                    # a session that later raised is still unsynced (r3 N7).
                    if not self._per_use:
                        o._after_commit()
        finally:
            o._depth -= 1
            if self._outer:
                o._session_conn = None
            if self._per_use:
                self._conn.close()
            o._lock.release()
        return False


def ensure_column(conn: sqlite3.Connection, table: str, column: str,
                  decl: str) -> bool:
    """Add ``column`` (``decl`` = its type/default) to a table created before
    it existed. Returns True when this call added it.

    Several processes open the same DB (map, TUI, gateway on a deploy), so
    PRAGMA-then-ALTER can race: the loser's ALTER fails. That failure is
    tolerated ONLY when a re-read shows the column is really there — a
    locked / read-only / corrupt DB still raises (an error-string match would
    also tolerate a half-migrated DB in another locale). ``table``/``column``
    /``decl`` are code constants, never user input.

    The one helper for additive columns (2026-11-07). Older private copies
    still live in delivery_counters, node_history, message_queue and
    meshtastic_broadcast_bridge — queued to move here."""
    def present() -> bool:
        return column in {r[1] for r in
                          conn.execute(f"PRAGMA table_info({table})")}
    if present():
        return False
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError:
        if not present():
            raise
        return False
    return True
