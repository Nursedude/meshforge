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
import urllib.parse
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
