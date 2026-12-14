#!/usr/bin/env python3
"""ONE consistent snapshot of a SQLite DB for fleet_backup.sh (2026-12-14).

Usage::

    sqlite_snapshot.py SRC DST      # exit 0 = DST is a complete snapshot

WHY: the WAL-anchor seam (372ad124) keeps a connection open per DB, so the
``-wal`` persists and recent commits live THERE. A ``cp`` of the ``.db``
alone drops them (outside review: 500 rows -> 0). The SQLite backup API
reads through the WAL and yields one transaction-consistent copy.

Read-only (``mode=ro``) so the backup can never write the live DB. A
read-only connection cannot checkpoint, so on a DB with no sidecars it
LEAVES ``-wal``/``-shm`` behind; under the root backup timer those would be
root-owned and lock the user's daemon out of its own DB. Any sidecar this
reader created is handed to the DB file's owner. Pre-existing sidecars are
never touched.

Near-standalone (fleet_backup.sh runs before any MeshForge install exists):
stdlib only. Raw ``sqlite3.connect`` is deliberate and lint-allowlisted
(MF013) for the same reason as ``db_audit.py``: ``connect_tuned`` would
APPLY pragmas to the store it is only reading.

DST is written to ``DST.part`` and renamed only after an integrity check, so
a failure leaves no partial destination.
"""

import os
import sqlite3
import sys
import urllib.parse

SIDECARS = ("-wal", "-shm")


def snapshot(src: str, dst: str) -> None:
    st = os.stat(src)
    before = {s for s in SIDECARS if os.path.lexists(src + s)}
    part = dst + ".part"
    for stale in (part, part + "-wal", part + "-shm", part + "-journal"):
        if os.path.lexists(stale):
            os.unlink(stale)
    try:
        s = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(src), uri=True,
                            timeout=30)
        try:
            d = sqlite3.connect(part)
            try:
                s.backup(d)
                ok = d.execute("PRAGMA quick_check").fetchone()[0]
                if ok != "ok":
                    raise sqlite3.DatabaseError("snapshot quick_check: %s" % ok)
                # One self-contained file: no -wal beside the archived copy.
                d.execute("PRAGMA journal_mode=DELETE")
            finally:
                d.close()
        finally:
            s.close()
        os.replace(part, dst)
    except BaseException:
        for stale in (part, part + "-wal", part + "-shm", part + "-journal"):
            if os.path.lexists(stale):
                os.unlink(stale)
        raise
    finally:
        _hand_back(src, before, st)


def _hand_back(src: str, before: set, st: os.stat_result) -> None:
    """Give sidecars THIS reader created to the DB owner.

    Never follows a link (root, in a user-writable dir: a link planted at
    -wal would hand its target to the user — Fable r1) and never touches a
    non-regular file. A failed chown is said, not raised: as non-root the
    sidecar is already ours, and raising would turn a good snapshot into
    the shell's torn-copy fallback.
    """
    import stat as _stat
    for side in SIDECARS:
        p = src + side
        if side in before:
            continue
        try:
            lst = os.lstat(p)
        except FileNotFoundError:
            continue
        if not _stat.S_ISREG(lst.st_mode):
            print("sqlite_snapshot: %s is not a regular file; left alone" % p,
                  file=sys.stderr)
            continue
        if (lst.st_uid, lst.st_gid) == (st.st_uid, st.st_gid):
            continue
        try:
            os.chown(p, st.st_uid, st.st_gid, follow_symlinks=False)
        except OSError as e:
            print("sqlite_snapshot: could not hand %s to the DB owner: %s" % (p, e),
                  file=sys.stderr)


def main(argv) -> int:
    if len(argv) != 3:
        print("usage: sqlite_snapshot.py SRC DST", file=sys.stderr)
        return 2
    try:
        snapshot(argv[1], argv[2])
    except (OSError, sqlite3.Error) as e:
        print("sqlite_snapshot: %s: %s" % (argv[1], e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
