"""ONE row per received id'd packet in messages.db — inside the inbox's
window (BIC-2 deferred `inbox-double-store-refuse-at-write-boundary`,
operator 12-14; redesigned 12-15 after Fable r2).

MEASURED 12-14 on moc (counts only): 1219 groups / 1260 extra rows of 6689
id'd rows (~19 %). On an mqtt_bridge box the gateway's mqtt_bridge handler
AND the MQTT listener both store each packet — identical text, one copy with
snr/rssi and one without, gap p50 0 s / p90 18 s / max 41 s. The inbox folded
them at READ time; every other reader (TUI, stats, exports, get_messages'
LIMIT) still saw doubles.

THE SEAM (r2 IMPORTANT): the r1 UNIQUE index had no time bound, but the
inbox reader's fold does — ``utils.inbox_heard.JOIN_AFTER_S``, because a
rebooted node reuses packet ids. The index merged copies days apart (a
message the inbox showed was deleted). So the writer IMPORTS the reader's
window (hfm #5) and there is no index: a window cannot be indexed.

- Key = (network, from_id, packet_id, content) on received id'd rows, within
  ``WINDOW_S`` of the KEPT (oldest) row — never transitively. Content rides
  the key: a sender reusing an id for DIFFERENT text keeps both rows.
- snr/rssi move as a PAIR, filled only into a row with neither (review r1).
  Which receiver measured it is NOT recorded — a named residual.
- The lookup and the insert share ONE ``BEGIN IMMEDIATE`` (hfm #8).
- Existing duplicates merge ONCE, by a WRITER that owns the store (r2 nit
  9), behind the ``messages_meta`` marker ``rx_dedup_v1``. A copy is taken
  first, only when rows will merge, INSIDE the lock (r2 nit 4), through a
  second connection (measured 12-15: VACUUM INTO refuses inside a
  transaction; ``conn.backup()`` from the locked connection BLOCKS FOREVER).
- A pre-merge copy is a rollback aid: kept COPY_KEEP_DAYS (7), and any
  clear_messages removes every copy (r3 nit 1).
- The store stays writable whatever happens here: a failed copy or merge
  leaves an ERROR, no partial copy (r2 nit 5), and one retry per hour per
  STORE (r2 nit 7) on a monotonic clock. SQLite < 3.27 (no VACUUM INTO)
  skips the migration; the writer's merge needs nothing newer.
- Residual (deploy window): a writer still on OLD code after the marker is
  set inserts plainly, so a copy can land until that process restarts.
  A first store that migrates can wait the busy timeout twice (r3 nit 4).
- The recipient decides too (r3 IMPORTANT): to_id "" = recipient UNKNOWN
  (the listener's default-key leg) pairs with any copy and ADOPTS a known
  copy's recipient/channel/DM flag; two known recipients never merge.
"""
import itertools
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from utils.db_helpers import connect_tuned
from utils.inbox_heard import JOIN_AFTER_S

logger = logging.getLogger(__name__)

#: the inbox reader's fold window — imported, never copied (hfm #5)
WINDOW_S = JOIN_AFTER_S
MARKER = "rx_dedup_v1"
RX = "packet_id IS NOT NULL AND from_id != 'local'"
SQLITE_OK = sqlite3.sqlite_version_info >= (3, 27, 0)    # VACUUM INTO
BACKUP_PREFIX = ".pre-rx-dedup-"
RETRY_S = 3600.0
#: monotonic retry deadline per store path (r2 nit 7)
_retry_at: dict = {}
_said_old = False
_said_foreign: set = set()
_seq = itertools.count(1)
_INSERT = ("INSERT INTO messages (network, from_id, to_id, content, channel, "
           "is_dm, snr, rssi, delivered, packet_id) "
           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)")
#: seconds between a stored row and "now" — the same CURRENT_TIMESTAMP clock
#: both rows were stamped by; |Δ| so a clock stepped back never matches
_AGE = "abs(julianday('now') - julianday(timestamp)) * 86400.0"


def _euid() -> int:
    return os.geteuid()


def _same_dest(a_to, a_ch, b_to, b_ch) -> bool:
    """Can two copies be ONE packet's? ``to_id == ''`` = recipient UNKNOWN
    (the listener's default-key /e/ leg, ``_mqtt_message_decoder``) — it may
    pair with any copy; two KNOWN recipients must agree, channel too (r3
    IMPORTANT: the '' copy absorbed a DM and filed it under channel 0)."""
    if a_to == "" or b_to == "":
        return True
    return a_to == b_to and a_ch == b_ch


def insert_received(conn, network, from_id, to_id, content, channel,
                    snr, rssi, pid) -> int:
    """Store one received row; return its id. An id'd copy of a row already
    stored within the window lands on that row: the signal pair fills only a
    row with neither, and a row whose recipient is unknown ('') ADOPTS a
    known copy's recipient, channel and DM flag. Opens the transaction; the
    CALLER commits."""
    args = (network, from_id, to_id, content, channel, to_id is not None,
            snr, rssi, pid)
    if pid is None or from_id == "local":
        return conn.execute(_INSERT, args).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    rows = conn.execute(
        f"SELECT id, snr, rssi, to_id, channel FROM messages WHERE network = ? "
        f"AND from_id = ? AND packet_id = ? AND content = ? AND {_AGE} <= ? "
        f"ORDER BY id DESC",
        (network, from_id, pid, content, WINDOW_S)).fetchall()
    row = next((r for r in rows if _same_dest(r[3], r[4], to_id, channel)), None)
    if row is None:
        return conn.execute(_INSERT, args).lastrowid
    if row[1] is None and row[2] is None and (snr is not None or rssi is not None):
        conn.execute("UPDATE messages SET snr = ?, rssi = ? WHERE id = ?",
                     (snr, rssi, row[0]))
    if row[3] == "" and to_id != "":
        conn.execute("UPDATE messages SET to_id = ?, channel = ?, is_dm = ? "
                     "WHERE id = ?", (to_id, channel, to_id is not None, row[0]))
    return row[0]


def backup_path(db_path: Path) -> Path:
    """Unique per second, process, thread AND call (r2 nit 6)."""
    return db_path.with_name(
        f"{db_path.name}{BACKUP_PREFIX}{time.strftime('%Y%m%dT%H%M%S')}"
        f"-{os.getpid()}-{threading.get_ident()}-{next(_seq)}")


def _marked(conn) -> bool:
    return conn.execute("SELECT 1 FROM messages_meta WHERE key = ?",
                        (MARKER,)).fetchone() is not None


def ensure_migrated(conn, db_path: Path) -> None:
    """Merge the duplicates older writers left, once. Writers only.
    NEVER raises: the store stays writable."""
    global _said_old
    if not SQLITE_OK:
        if not _said_old:
            _said_old = True
            logger.warning("messages: SQLite %s < 3.27 — existing received "
                           "duplicates are NOT merged", sqlite3.sqlite_version)
        return
    key = str(db_path)
    try:
        if _marked(conn) or time.monotonic() < _retry_at.get(key, 0.0):
            return
        owner = os.stat(db_path).st_uid
        if _euid() != owner:
            # the owner's writer migrates; never a foreign-owned copy. Said
            # once per store (r3 nit 2: a silent skip forever is blindness)
            if key not in _said_foreign:
                _said_foreign.add(key)
                logger.warning("messages: not merging received duplicates in %s "
                               "— uid %d does not own it (owner %d); its owner's "
                               "writer will", key, _euid(), owner)
            return
        _migrate(conn, db_path)
    except Exception as e:      # noqa: BLE001 — never-raise is the contract
        _retry_at[key] = time.monotonic() + RETRY_S
        logger.error("messages: received-duplicate merge FAILED (%s) — writes "
                     "go on unmerged; retry in %.0f s", e, RETRY_S)


def _plan(conn):
    """{kept id: {column: value}} updates and the ids to drop. Each copy is
    judged against the KEPT rows of its key (time from the kept row, never
    the copy before it — no chain) and their EFFECTIVE recipient (after any
    adoption), so one row can never collect two different recipients."""
    rows = conn.execute(
        f"SELECT id, network, from_id, packet_id, content, "
        f"julianday(timestamp) * 86400.0, snr, rssi, to_id, channel, is_dm "
        f"FROM messages WHERE {RX} "
        f"ORDER BY network, from_id, packet_id, content, id").fetchall()
    drop, upd = [], {}
    run_key, kept = None, []
    for r in rows:
        if r[1:5] != run_key:
            run_key, kept = r[1:5], []
        k = None
        if r[5] is not None:
            k = next((k for k in kept if abs(r[5] - k["t"]) <= WINDOW_S
                      and _same_dest(k["to_id"], k["channel"], r[8], r[9])), None)
        if k is None:
            kept.append(dict(id=r[0], t=r[5], snr=r[6], rssi=r[7], to_id=r[8],
                             channel=r[9]))
            continue
        drop.append(r[0])
        u = upd.setdefault(k["id"], {})
        if k["snr"] is None and k["rssi"] is None and (r[6] is not None or r[7] is not None):
            k["snr"], k["rssi"] = u["snr"], u["rssi"] = r[6], r[7]  # earliest with either
        if k["to_id"] == "" and r[8] != "":
            k["to_id"], k["channel"] = u["to_id"], u["channel"] = r[8], r[9]
            u["is_dm"] = r[10]
    return drop, {i: u for i, u in upd.items() if u}

def _vacuum_into(db_path: Path, target: Path) -> None:
    src = connect_tuned(db_path)
    try:
        src.execute("VACUUM INTO ?", (str(target),))
    finally:
        src.close()


_COLS = ("snr", "rssi", "to_id", "channel", "is_dm")    # the only columns _plan sets


def _migrate(conn, db_path: Path) -> None:
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    target = None
    try:
        if _marked(conn):                   # another process got here first
            conn.rollback()
            return
        drop, upd = _plan(conn)
        if drop:
            path = backup_path(db_path)
            # O_EXCL + 0600: never another file (measured 12-14: VACUUM INTO
            # OVERWRITES a non-empty target), never world-readable text
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            target = path                   # ours from here: unlinked on ANY failure
            _vacuum_into(db_path, target)
            logger.warning("messages: merging %d duplicated received row(s); "
                           "pre-merge copy at %s", len(drop), target)
            for i, u in upd.items():
                cols = [c for c in _COLS if c in u]
                conn.execute(f"UPDATE messages SET {', '.join(c + ' = ?' for c in cols)} "
                             f"WHERE id = ?", [u[c] for c in cols] + [i])
            conn.executemany("DELETE FROM messages WHERE id = ?",
                             [(i,) for i in drop])
        conn.execute("INSERT INTO messages_meta (key, value) VALUES (?, ?)",
                     (MARKER, len(drop)))
        conn.commit()
    except BaseException:
        conn.rollback()
        if target is not None:              # r2 nit 5 + r3 nit 3: no orphan copy
            target.unlink(missing_ok=True)
        raise


#: a pre-merge copy is a ROLLBACK aid, not an archive: it holds text up to
#: the retention old at copy time, so it lives a fixed short time (r3 nit 1)
COPY_KEEP_DAYS = 7


def prune_backups(db_path: Path, now: float, keep_days: float) -> None:
    """Remove pre-merge copies older than ``keep_days`` (0 = every copy).
    Auto-prune passes min(COPY_KEEP_DAYS, retention); clear_messages passes
    0 — a user clearing text clears its copies too. A future mtime (clock
    stepped) is kept unless keep_days is 0."""
    keep_s = keep_days * 86400
    for p in db_path.parent.glob(f"{db_path.name}{BACKUP_PREFIX}*"):
        try:
            if keep_days <= 0 or now - p.stat().st_mtime > keep_s:
                p.unlink()
                logger.info("messages: pruned pre-merge copy %s", p.name)
        except OSError as e:
            logger.warning("messages: could not prune %s: %s", p.name, e)
