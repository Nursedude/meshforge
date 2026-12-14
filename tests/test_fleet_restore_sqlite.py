"""fleet_restore must land each archived DB as what it holds — never beside the target's old -wal.

Born 2026-12-14 (Fable r1 of the backup-snapshot fix, finding #4, pre-existing):
the config leg did ``cp -a archive/* ~/.config/meshforge/``. A target that
still carried ``X.db-wal``/``-shm`` (the WAL-anchor seam makes a persistent
-wal the NORMAL state; a crash leaves one too) replays that OLD wal over the
restored file on the next open — repro: archive 1000 rows, target 600 + a
live -wal -> 600 rows after restore, integrity_check ok. Silent wrong data.

Also: ``cp`` onto an existing ``.db`` truncates the SAME inode a running
daemon has open. A DB some process still holds is refused LOUDLY (counted
in ETC_RESTORE_FAILED -> INCOMPLETE banner, exit 3), never overwritten.

These run the REAL restore function, extracted from the script, against
scratch dirs.
"""

import os
import signal
import sqlite3  # noqa: F401  (test fixtures may connect directly, MF013)
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FLEET_RESTORE = REPO / "scripts" / "fleet_restore.sh"
FNS = ("_db_holders() {", "_db_fail() {", "_db_entry() {", "restore_config_dbs() {",
       "restore_meshforge_config() {")


def _fns() -> str:
    src = FLEET_RESTORE.read_text()
    out = []
    for name in FNS:
        a = src.index(name)
        out.append(src[a:src.index("\n}\n", a) + 3])
    return "".join(out)


def _make_db(path: Path, rows: int, wal: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(x)")
    c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    c.commit()
    c.close()


def _rows(path: Path) -> int:
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        c.close()


def _leftover_wal_target(cfg: Path, name: str = "q.db") -> None:
    """A target DB with 600 rows, 100 of them only in a LEFTOVER -wal (no holder)."""
    stage = cfg.parent / "stage_old"
    stage.mkdir(parents=True, exist_ok=True)
    _make_db(stage / name, 500)
    h = sqlite3.connect(str(stage / name))
    h.execute("PRAGMA wal_autocheckpoint=0")
    h.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(100)])
    h.commit()
    cfg.mkdir(parents=True, exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        (cfg / (name + suf)).write_bytes((stage / (name + suf)).read_bytes())
    h.close()
    # Verify on a COPY: opening the target itself would checkpoint the
    # leftover -wal into it on close and delete it — the state under test.
    assert (cfg / (name + "-wal")).stat().st_size > 0
    probe = cfg.parent / ("probe_" + cfg.name)
    probe.mkdir(exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        (probe / (name + suf)).write_bytes((cfg / (name + suf)).read_bytes())
    assert _rows(probe / name) == 600


def _run(tmp_path, call="restore_meshforge_config", cwd=None):
    drv = tmp_path / "r.sh"
    drv.write_text("set -euo pipefail\nGREEN=; YELLOW=; RED=; NC=\nRESTORED=0\n"
                   "ETC_RESTORE_FAILED=0\n" + _fns() +
                   f'{call}\necho "R=$RESTORED F=$ETC_RESTORE_FAILED"\n')
    env = {**os.environ, "EXTRACT_DIR": str(tmp_path / "x"),
           "TARGET_HOME": str(tmp_path / "home"),
           "TARGET_USER": subprocess.run(["id", "-un"], capture_output=True,
                                         text=True).stdout.strip()}
    return subprocess.run(["bash", str(drv)], capture_output=True, text=True,
                          timeout=60, env=env, cwd=cwd)


def _archive(tmp_path) -> Path:
    a = tmp_path / "x" / "home" / "config" / "meshforge"
    a.mkdir(parents=True, exist_ok=True)
    return a


def _cfg(tmp_path) -> Path:
    return tmp_path / "home" / ".config" / "meshforge"


def test_restore_never_replays_the_targets_old_wal(tmp_path):
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)  # the snapshot shape (DELETE mode)
    _leftover_wal_target(_cfg(tmp_path))
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _rows(_cfg(tmp_path) / "q.db") == 1000
    assert "F=0" in r.stdout


def test_bridge_queue_dbs_are_restored_the_same_way(tmp_path):
    a = _archive(tmp_path)
    _make_db(a / "mesh_bridge_queues" / "p2s.db", 10, wal=False)
    _leftover_wal_target(_cfg(tmp_path) / "mesh_bridge_queues", "p2s.db")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _rows(_cfg(tmp_path) / "mesh_bridge_queues" / "p2s.db") == 10


def test_a_raw_copy_archive_lands_with_its_own_wal(tmp_path):
    # The backup's fallback shape: .db + its -wal (a named -gap archive).
    a = _archive(tmp_path)
    _make_db(a / "q.db", 500)
    h = sqlite3.connect(str(a / "q.db"))
    h.execute("PRAGMA wal_autocheckpoint=0")
    h.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(500)])
    h.commit()
    snap = {s: (a / ("q.db" + s)).read_bytes() for s in ("", "-wal")}
    h.close()
    for s, b in snap.items():
        (a / ("q.db" + s)).write_bytes(b)
    (a / "q.db-shm").unlink(missing_ok=True)
    _leftover_wal_target(_cfg(tmp_path))
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _rows(_cfg(tmp_path) / "q.db") == 1000


def test_a_db_a_process_holds_is_refused_loudly_never_overwritten(tmp_path):
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sqlite3,sys,time;c=sqlite3.connect(sys.argv[1]);"
         "c.execute('select count(*) from t').fetchone();"
         "print('ready',flush=True);time.sleep(60)", str(cfg / "q.db")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        r = _run(tmp_path)
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)
    assert r.returncode == 0, r.stderr
    assert "F=1" in r.stdout
    assert "q.db" in r.stderr and "open" in r.stderr
    assert _rows(cfg / "q.db") == 600


def test_non_db_files_still_restore_and_dbs_are_not_copied_twice(tmp_path):
    a = _archive(tmp_path)
    (a / "deployment.json").write_text("{}")
    (a / "gateway_identity").write_bytes(b"k" * 64)
    (a / "plugins").mkdir()
    (a / "plugins" / "p.yaml").write_text("x: 1")
    (a / "mesh_bridge_queues").mkdir()
    (a / "mesh_bridge_queues" / "README").write_text("q")
    _make_db(a / "q.db", 5, wal=False)
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    cfg = _cfg(tmp_path)
    assert (cfg / "deployment.json").read_text() == "{}"
    assert oct((cfg / "gateway_identity").stat().st_mode & 0o777) == "0o600"
    assert (cfg / "plugins" / "p.yaml").exists()
    assert (cfg / "mesh_bridge_queues" / "README").exists()
    assert _rows(cfg / "q.db") == 5
    assert "R=1" in r.stdout


def test_a_symlinked_db_in_the_archive_is_restored_as_the_link(tmp_path):
    a = _archive(tmp_path)
    (a / "l.db").symlink_to("/nonexistent/elsewhere.db")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert (_cfg(tmp_path) / "l.db").is_symlink()


def test_restore_replaces_the_inode_never_truncates_it(tmp_path):
    # cp onto an existing .db rewrites the inode a stopped-late daemon may
    # still map; the restore swaps a NEW file in.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 7, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 3)
    before = (cfg / "q.db").stat().st_ino
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert (cfg / "q.db").stat().st_ino != before
    assert _rows(cfg / "q.db") == 7


def test_the_live_restore_calls_the_function():
    text = FLEET_RESTORE.read_text()
    main = text.split("restore_meshtasticd_state\n", 2)[-1]
    assert "\nrestore_meshforge_config\n" in main


def test_incomplete_banner_names_databases():
    text = FLEET_RESTORE.read_text()
    banner = [ln for ln in text.splitlines()
              if "INCOMPLETE:" in ln and "ETC_RESTORE_FAILED" in ln]
    assert banner and all("database" in ln for ln in banner)


# ── Fable r1 folds ──────────────────────────────────────────────────────────

def _shim(tmp_path, name: str, body: str) -> str:
    d = tmp_path / ("shim_" + name)
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return str(d)


def _run_path(tmp_path, extra: str):
    old = os.environ["PATH"]
    os.environ["PATH"] = extra + os.pathsep + old
    try:
        return _run(tmp_path)
    finally:
        os.environ["PATH"] = old


def test_a_stale_waltmp_from_an_aborted_run_is_never_adopted(tmp_path):
    # I1: the last mv tested the TARGET-side temp -> stale -wal adopted ->
    # malformed DB with F=0.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _leftover_wal_target(cfg)
    (cfg / "q.db.mf-restore-waltmp").write_bytes((cfg / "q.db-wal").read_bytes())
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "F=0" in r.stdout
    assert _rows(cfg / "q.db") == 1000
    assert not (cfg / "q.db.mf-restore-waltmp").exists()


@pytest.mark.parametrize("kind", ["symlink", "dir"])
def test_an_odd_target_is_refused_loudly(tmp_path, kind):
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    cfg.mkdir(parents=True)
    if kind == "symlink":
        _make_db(tmp_path / "ssd" / "q.db", 600)
        (cfg / "q.db").symlink_to(tmp_path / "ssd" / "q.db")
    else:
        (cfg / "q.db").mkdir()
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "F=1" in r.stdout and "not a regular file" in r.stderr
    if kind == "symlink":
        assert (cfg / "q.db").is_symlink()
        assert _rows(tmp_path / "ssd" / "q.db") == 600


def test_a_hot_rollback_journal_on_the_target_is_removed(tmp_path):
    # P2 stayed green: a target -journal would roll the restored file back.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 3, wal=False)
    (cfg / "q.db-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\0" * 504)
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert not (cfg / "q.db-journal").exists()
    assert _rows(cfg / "q.db") == 1000


def test_a_holder_of_only_the_db_file_is_seen(tmp_path):
    # P5 stayed green: the test holder had all three files open. A
    # DELETE-mode reader holds the .db alone.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600, wal=False)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sqlite3,sys,time;c=sqlite3.connect(sys.argv[1]);"
         "c.execute('select count(*) from t').fetchone();"
         "print('ready',flush=True);time.sleep(60)", str(cfg / "q.db")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        assert not (cfg / "q.db-wal").exists()
        r = _run(tmp_path)
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)
    assert "F=1" in r.stdout
    assert _rows(cfg / "q.db") == 600


def test_an_unreadable_proc_scan_is_unobservable_never_nobody(tmp_path):
    # N5: `find` failing mapped to "no holders" -> a held DB replaced.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600)
    r = _run_path(tmp_path, _shim(tmp_path, "find", "exit 1"))
    assert "F=1" in r.stdout and "UNOBSERVABLE" in r.stderr
    assert _rows(cfg / "q.db") == 600


def test_a_failed_copy_leaves_the_target_untouched_and_counts(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads a 000 file")
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    (a / "q.db").chmod(0)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600, wal=False)
    try:
        r = _run(tmp_path)
    finally:
        (a / "q.db").chmod(0o644)
    assert "F=1" in r.stdout and "copy or old-sidecar removal failed" in r.stderr
    assert _rows(cfg / "q.db") == 600
    assert list(cfg.glob("q.db.mf-restore*")) == []


def test_a_failed_wal_placement_is_said_as_partial(tmp_path):
    # N4: the .db was already swapped; "copy failed" was a lie.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 10)
    (a / "q.db-wal").write_bytes(b"\0" * 32)
    mv = _shim(tmp_path, "mv", 'case "$2" in *waltmp) exit 1;; esac; exec /bin/mv "$@"')
    r = _run_path(tmp_path, mv)
    assert "F=1" in r.stdout and "PARTIAL" in r.stderr


# ── Fable r2 folds ──────────────────────────────────────────────────────────

def _holder(path: Path, comm: str = ""):
    code = ("import sqlite3,sys,time\n"
            "if sys.argv[2]:\n"
            "    open('/proc/self/comm','w').write(sys.argv[2])\n"
            "c=sqlite3.connect(sys.argv[1]);c.execute('select count(*) from t').fetchone()\n"
            "print('ready',flush=True);time.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(path), comm],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    return p


def _kill(p):
    p.send_signal(signal.SIGKILL)
    p.wait(timeout=10)


@pytest.mark.parametrize("kind", ["file", "dangling"])
def test_a_non_dir_queue_path_never_aborts_the_restore(tmp_path, kind):
    a = _archive(tmp_path)
    _make_db(a / "mesh_bridge_queues" / "p.db", 3, wal=False)
    (a / "mesh_bridge_queues" / "keep.txt").write_text("q")
    (a / "zzz.json").write_text("{}")
    cfg = _cfg(tmp_path)
    cfg.mkdir(parents=True)
    if kind == "file":
        (cfg / "mesh_bridge_queues").write_text("x")
    else:
        (cfg / "mesh_bridge_queues").symlink_to(tmp_path / "unmounted" / "q")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "R=1" in r.stdout and "F=0" not in r.stdout
    assert (cfg / "zzz.json").exists()


def test_a_holder_name_is_never_glob_expanded(tmp_path):
    # r2 N4: `$(echo $holders)` globbed a comm of `*` into the cwd listing.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600, wal=False)
    (tmp_path / "SENTINEL_FILE").write_text("")
    h = _holder(cfg / "q.db", comm="*")
    try:
        r = _run(tmp_path, cwd=str(tmp_path))
    finally:
        _kill(h)
    assert "held open by" in r.stderr
    assert "SENTINEL_FILE" not in r.stderr


def test_unit_naming_never_names_the_user_manager():
    text = FLEET_RESTORE.read_text()
    body = text.split("_db_holders() {", 1)[1].split("\n}\n", 1)[0]
    assert "grep -v '^user@'" in body


def test_a_held_queue_db_is_not_overwritten_by_the_plain_copy(tmp_path):
    # M6: the queue loop's _db_entry skip was unpinned.
    a = _archive(tmp_path)
    _make_db(a / "mesh_bridge_queues" / "p.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "mesh_bridge_queues" / "p.db", 6, wal=False)
    h = _holder(cfg / "mesh_bridge_queues" / "p.db")
    try:
        r = _run(tmp_path)
    finally:
        _kill(h)
    assert "F=1" in r.stdout
    assert _rows(cfg / "mesh_bridge_queues" / "p.db") == 6


def test_an_unremovable_stale_temp_is_refused(tmp_path):
    # M12: the stale-temp refusal was unpinned.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    _make_db(cfg / "q.db", 600, wal=False)
    (cfg / "q.db.mf-restore-tmp").mkdir()
    (cfg / "q.db.mf-restore-tmp" / "x").write_text("")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "F=1" in r.stdout and "cannot be removed" in r.stderr
    assert _rows(cfg / "q.db") == 600


def test_a_process_that_opens_it_mid_swap_is_said(tmp_path, monkeypatch):
    # r2 N1 witness: the post-swap holder scan. Shim `find` so the SECOND
    # scan reports a holder of the target.
    a = _archive(tmp_path)
    _make_db(a / "q.db", 1000, wal=False)
    cfg = _cfg(tmp_path)
    cfg.mkdir(parents=True)
    target = os.path.realpath(cfg) + "/q.db"
    cnt = tmp_path / "findcount"
    shim = _shim(tmp_path, "find",
                 f'if [ -f "{cnt}" ]; then printf "/proc/1/fd\\t%s\\n" "{target}"; '
                 f'else : > "{cnt}"; printf "/proc/1/fd\\t/dev/null\\n"; fi')
    r = _run_path(tmp_path, shim)
    assert "F=1" in r.stdout and "DURING the swap" in r.stderr
