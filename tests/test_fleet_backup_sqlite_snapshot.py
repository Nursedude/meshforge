"""fleet_backup must archive what a WAL-mode database HOLDS, not just its .db file.

Born 2026-12-14 from the outside review of the WAL-anchor seam (372ad124):
the seam keeps one connection open per DB, so the ``-wal`` file persists and
recent commits live THERE until a checkpoint. ``safe_sqlite_backup`` used the
``sqlite3`` CLI when present (only moc1 had it) and otherwise ``cp -a``'d the
``.db`` ALONE -- every nightly archive on ten boxes dropped the WAL's rows
(measured: 500 committed rows in -wal -> 0 in the archive copy).

The fix: snapshot through the SQLite backup API (python3 is always present)
from a READ-ONLY connection; a read-only reader cannot checkpoint, so any
sidecar it had to create is handed to the DB's owner (a root-owned -shm
would lock the user's daemon out). If the snapshot fails, the .db is never
copied without its -wal, and the run is a named gap (``-gap`` archive,
exit 2) -- never a quiet torn copy.

These tests run the REAL shell function (sourced) and the REAL helper
against scratch DBs; nothing touches a live store.
"""

import importlib.util
import os
import sqlite3  # noqa: F401  (test fixtures may connect directly, MF013)
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FLEET_BACKUP = REPO / "scripts" / "fleet_backup.sh"
HELPER = REPO / "scripts" / "lib" / "sqlite_snapshot.py"


def _make_db(path: Path, rows: int = 500) -> None:
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(x)")
    c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    c.commit()
    c.close()


def _anchor(path: Path, more: int = 500) -> sqlite3.Connection:
    """Hold the DB open the way the WAL-anchor seam does, with rows in -wal."""
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(more)])
    c.commit()
    assert (path.parent / (path.name + "-wal")).stat().st_size > 0
    return c


def _rows(path: Path) -> int:
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        c.close()


def _run(tmp_path, call: str, extra_path: str = ""):
    gap = tmp_path / "gap"
    drv = tmp_path / "drv.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n' + call + "\n")
    env = {**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path),
           "IDENTITY_GAP_FLAG": str(gap)}
    if extra_path:
        env["PATH"] = extra_path + os.pathsep + env["PATH"]
    r = subprocess.run(["bash", str(drv)], env=env, capture_output=True,
                       text=True, timeout=60)
    return r, (gap.read_text() if gap.exists() else "")


def _broken_python(tmp_path) -> str:
    d = tmp_path / "fakebin"
    d.mkdir()
    p = d / "python3"
    p.write_text("#!/bin/sh\nexit 1\n")
    p.chmod(0o755)
    return str(d)


def test_anchored_db_snapshot_carries_the_wal_rows(tmp_path):
    src = tmp_path / "q.db"
    _make_db(src)
    holder = _anchor(src)
    try:
        r, gap = _run(tmp_path, 'safe_sqlite_backup "$T/q.db" "$T/out.db"')
    finally:
        holder.close()
    assert r.returncode == 0, r.stderr
    assert _rows(tmp_path / "out.db") == 1000
    assert gap == ""


def test_snapshot_never_needs_the_sqlite3_cli(tmp_path):
    # The CLI path was moc1-only and opened read-WRITE as root; one impl now.
    text = FLEET_BACKUP.read_text()
    body = text.split("safe_sqlite_backup() {", 1)[1].split("\n}\n", 1)[0]
    assert "sqlite3 " not in body.replace("sqlite_snapshot.py", "")


def test_helper_failure_copies_db_with_its_wal_and_is_a_gap(tmp_path):
    src = tmp_path / "q.db"
    _make_db(src)
    holder = _anchor(src)
    try:
        r, gap = _run(tmp_path, 'safe_sqlite_backup "$T/q.db" "$T/out/q.db"',
                      extra_path=_broken_python(tmp_path))
    finally:
        holder.close()
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "out" / "q.db-wal").exists()
    assert _rows(tmp_path / "out" / "q.db") == 1000
    assert "q.db" in gap


def test_any_raw_copy_is_a_gap_even_without_wal(tmp_path):
    # Fable r1: a raw copy is never verified (corrupt DB, or one taken under
    # the lock the snapshot timed out on) — always named.
    src = tmp_path / "q.db"
    _make_db(src)  # closed cleanly: checkpointed, no -wal
    r, gap = _run(tmp_path, 'safe_sqlite_backup "$T/q.db" "$T/out/q.db"',
                  extra_path=_broken_python(tmp_path))
    assert r.returncode == 0, r.stderr
    assert _rows(tmp_path / "out" / "q.db") == 500
    assert "q.db" in gap


def test_a_hung_snapshot_is_bounded_and_falls_through_to_a_gap(tmp_path):
    src = tmp_path / "q.db"
    _make_db(src)
    d = tmp_path / "hangbin"
    d.mkdir()
    (d / "python3").write_text("#!/bin/sh\nexec sleep 60\n")
    (d / "python3").chmod(0o755)
    gapf = tmp_path / "gap"
    drv = tmp_path / "drv.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'safe_sqlite_backup "$T/q.db" "$T/out/q.db"\n')
    env = {**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path),
           "IDENTITY_GAP_FLAG": str(gapf), "MF_SQLITE_SNAPSHOT_TIMEOUT": "2",
           "PATH": str(d) + os.pathsep + os.environ["PATH"]}
    r = subprocess.run(["bash", str(drv)], env=env, capture_output=True,
                       text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "q.db" in gapf.read_text()
    assert _rows(tmp_path / "out" / "q.db") == 500


def test_an_uncapturable_db_is_a_named_gap_never_quiet(tmp_path):
    # Fable r1 #1: `|| log_warn` was quiet — archive named complete, rc 0.
    if os.geteuid() == 0:
        pytest.skip("root reads a 000 file")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _make_db(cfg / "ok.db")
    _make_db(cfg / "eio.db")
    (cfg / "eio.db").chmod(0)
    try:
        r, gap = _run(tmp_path, 'backup_config_dbs "$T/cfg" "$T/st"')
    finally:
        (cfg / "eio.db").chmod(0o644)
    assert r.returncode == 0, r.stderr
    assert "eio.db (NOT captured)" in gap
    assert not (tmp_path / "st" / "eio.db").exists()
    assert _rows(tmp_path / "st" / "ok.db") == 500


def test_a_failed_wal_copy_leaves_no_half_db(tmp_path):
    # Fable r1 #1c: the .db alone staged = the exact bug being fixed.
    if os.geteuid() == 0:
        pytest.skip("root reads a 000 file")
    src = tmp_path / "q.db"
    _make_db(src)
    holder = _anchor(src)
    wal = tmp_path / "q.db-wal"
    wal.chmod(0)
    try:
        r, gap = _run(tmp_path,
                      'safe_sqlite_backup "$T/q.db" "$T/out/q.db" && echo RC0 || echo RC1',
                      extra_path=_broken_python(tmp_path))
    finally:
        wal.chmod(0o644)
        holder.close()
    assert "RC1" in r.stdout
    assert list((tmp_path / "out").glob("q.db*")) == []


def test_a_box_without_bridge_queues_is_not_a_gap(tmp_path):
    # Fable r2 nit 1: dropping the empty-glob guard stayed green, and would
    # name `mesh_bridge_queues/*.db` a gap on every queue-less box nightly.
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _make_db(cfg / "message_queue.db")
    r, gap = _run(tmp_path, 'backup_config_dbs "$T/cfg" "$T/st"')
    assert r.returncode == 0, r.stderr
    assert gap == ""
    empty = tmp_path / "empty"
    empty.mkdir()
    r, gap = _run(tmp_path, 'backup_config_dbs "$T/empty" "$T/st2"')
    assert r.returncode == 0, r.stderr
    assert gap == ""


def test_snapshot_timeout_default_is_bounded():
    # Fable r2 nit 6: a default of 999999 stayed green. 11 DBs x 120 s
    # already exceeds TimeoutStartSec=600 only if 5+ stick at once.
    import re
    m = re.search(r'MF_SQLITE_SNAPSHOT_TIMEOUT:-(\d+)', FLEET_BACKUP.read_text())
    assert m and 0 < int(m.group(1)) <= 120


def test_live_backup_path_calls_the_db_leg():
    # Fable r1 #3: replacing the call with `:` left 587 tests green.
    text = FLEET_BACKUP.read_text()
    body = text.split("do_local_backup() {", 1)[1].split("\n}\n", 1)[0]
    assert 'backup_config_dbs "$mf_config" "$staging/home/config/meshforge"' in body


def test_helper_is_a_required_lib():
    text = FLEET_BACKUP.read_text()
    line = next(ln for ln in text.splitlines() if ln.startswith("for _mf_lib in"))
    assert "sqlite_snapshot.py" in line


def test_symlinked_db_is_kept_as_a_link_never_followed(tmp_path):
    outside = tmp_path / "outside.db"
    _make_db(outside, rows=11)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "l.db").symlink_to(outside)
    r, gap = _run(tmp_path, 'backup_config_dbs "$T/cfg" "$T/st"')
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "st" / "l.db").is_symlink()


def test_a_failed_copy_is_a_gap_and_a_failure(tmp_path):
    r, gap = _run(tmp_path, 'safe_sqlite_backup "$T/missing.db" "$T/o.db" && echo RC0 || echo RC1')
    assert "RC1" in r.stdout


def test_config_dbs_leg_includes_bridge_queues(tmp_path):
    cfg = tmp_path / "cfg"
    (cfg / "mesh_bridge_queues").mkdir(parents=True)
    _make_db(cfg / "message_queue.db")
    _make_db(cfg / "mesh_bridge_queues" / "s2p.db", rows=7)
    r, gap = _run(tmp_path, 'backup_config_dbs "$T/cfg" "$T/st"')
    assert r.returncode == 0, r.stderr
    assert _rows(tmp_path / "st" / "message_queue.db") == 500
    assert _rows(tmp_path / "st" / "mesh_bridge_queues" / "s2p.db") == 7
    assert gap == ""


def _load_helper():
    import sys
    spec = importlib.util.spec_from_file_location("sqlite_snapshot", HELPER)
    mod = importlib.util.module_from_spec(spec)
    prev, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no scripts/lib/__pycache__
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


def test_snapshot_opens_the_live_db_read_only(tmp_path, monkeypatch):
    # Fable r1 #3: dropping mode=ro stayed green — root must never write it.
    src = tmp_path / "q.db"
    _make_db(src)
    mod = _load_helper()
    seen = []
    real = mod.sqlite3.connect

    def spy(target, *a, **kw):
        seen.append((str(target), kw.get("uri")))
        return real(target, *a, **kw)

    monkeypatch.setattr(mod.sqlite3, "connect", spy)
    mod.snapshot(str(src), str(tmp_path / "o.db"))
    src_opens = [s for s in seen if "q.db" in s[0]]
    assert src_opens and all(t.startswith("file:") and t.endswith("?mode=ro") and uri
                             for t, uri in src_opens)


def test_snapshot_is_one_self_contained_file(tmp_path):
    # journal_mode=DELETE pinned (header bytes 18/19 = 1, not WAL's 2) and
    # the .part renamed away, not left beside it.
    src = tmp_path / "q.db"
    _make_db(src)
    mod = _load_helper()
    mod.snapshot(str(src), str(tmp_path / "o.db"))
    hdr = (tmp_path / "o.db").read_bytes()[:20]
    assert (hdr[18], hdr[19]) == (1, 1)
    assert sorted(p.name for p in tmp_path.glob("o.db*")) == ["o.db"]


def test_hand_back_never_follows_a_planted_link(tmp_path, monkeypatch):
    src = tmp_path / "q.db"
    _make_db(src)
    victim = tmp_path / "victim"
    victim.write_text("x")
    (tmp_path / "q.db-wal").symlink_to(victim)
    mod = _load_helper()
    calls = []
    monkeypatch.setattr(mod.os, "chown", lambda *a, **k: calls.append(a))
    st = os.stat(src)
    other = os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                            st.st_uid + 1, st.st_gid, st.st_size, 0, 0, 0))
    mod._hand_back(str(src), set(), other)  # uid differs: only the link check stops it
    assert calls == []


def test_a_chown_failure_does_not_fail_a_good_snapshot(tmp_path, monkeypatch):
    src = tmp_path / "q.db"
    _make_db(src)
    mod = _load_helper()
    st = os.stat(src)
    fake = os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                           st.st_uid + 1, st.st_gid, st.st_size, 0, 0, 0))

    def boom(*a, **k):
        raise PermissionError("not root")

    monkeypatch.setattr(mod.os, "chown", boom)
    (tmp_path / "q.db-shm").write_bytes(b"")
    mod._hand_back(str(src), set(), fake)  # must not raise


def test_sidecars_the_reader_creates_are_handed_to_the_db_owner(tmp_path, monkeypatch):
    # A read-only reader cannot checkpoint, so on a DB with no sidecars it
    # LEAVES -wal/-shm behind. Under the root timer those would be root-owned
    # and lock the user's daemon out of its own DB.
    src = tmp_path / "q.db"
    _make_db(src)
    assert not (tmp_path / "q.db-shm").exists()
    mod = _load_helper()
    mod.snapshot(str(src), str(tmp_path / "o.db"))
    left = [s for s in ("q.db-wal", "q.db-shm") if (tmp_path / s).exists()]
    assert left, "the ro reader is expected to leave sidecars behind"
    # As the root timer: the sidecars are "someone else's" relative to the DB
    # owner — model that with an owner uid the files do not carry.
    st = src.stat()
    owner = os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                            st.st_uid + 1, st.st_gid, st.st_size, 0, 0, 0))
    calls = []
    monkeypatch.setattr(mod.os, "chown",
                        lambda p, u, g, **k: calls.append((Path(p).name, u, g, k)))
    mod._hand_back(str(src), set(), owner)
    assert sorted(n for n, *_ in calls) == sorted(left)
    assert all((u, g, k) == (st.st_uid + 1, st.st_gid, {"follow_symlinks": False})
               for _, u, g, k in calls)


def test_preexisting_sidecars_are_left_alone(tmp_path, monkeypatch):
    src = tmp_path / "q.db"
    _make_db(src)
    holder = _anchor(src)
    try:
        calls = []
        mod = _load_helper()
        monkeypatch.setattr(mod.os, "chown", lambda *a, **k: calls.append(a))
        # Owner uid the sidecars do NOT carry, so only the `before` set can
        # stop a chown (a uid match would pass this vacuously).
        real_stat = mod.os.stat

        def other_owner(p, *a, **k):
            st = real_stat(p, *a, **k)
            if str(p) == str(src):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                       st.st_uid + 1, st.st_gid, st.st_size, 0, 0, 0))
            return st

        monkeypatch.setattr(mod.os, "stat", other_owner)
        mod.snapshot(str(src), str(tmp_path / "o.db"))
    finally:
        holder.close()
    assert calls == []


def test_snapshot_leaves_no_partial_destination(tmp_path):
    mod = _load_helper()
    (tmp_path / "bad.db").write_bytes(b"not a database" * 100)
    with pytest.raises(Exception):
        mod.snapshot(str(tmp_path / "bad.db"), str(tmp_path / "o.db"))
    assert list(tmp_path.glob("o.db*")) == []
