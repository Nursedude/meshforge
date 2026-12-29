"""The RNS 1.6 address book (known_destinations.db) must survive backup and restore.

BIC-4, 2026-12-29: RNS 1.6 moves known_destinations AND the ratchet files into
one WAL-mode SQLite file and removes the old ones. Both scripts copied only the
old names, so after the move an archive would hold no address book at all.
Runs the REAL shell functions, extracted, on scratch dirs.
"""

import os
import sqlite3  # noqa: F401  (test fixtures may connect directly, MF013)
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKUP = REPO / "scripts" / "fleet_backup.sh"
RESTORE = REPO / "scripts" / "fleet_restore.sh"


def _db(path: Path, rows: int) -> sqlite3.Connection:
    """Held open with every row still in the -wal, as a live rnsd holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.execute("CREATE TABLE known_destinations(x)")
    c.executemany("INSERT INTO known_destinations VALUES (?)", [(i,) for i in range(rows)])
    c.commit()
    return c


def _rows(path: Path) -> int:
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT count(*) FROM known_destinations").fetchone()[0]
    finally:
        c.close()


def _sh(tmp_path, body, **env):
    drv = tmp_path / "drv.sh"
    drv.write_text("set -euo pipefail\n" + body + "\n")
    e = {**os.environ, **{k: str(v) for k, v in env.items()}}
    return subprocess.run(["bash", str(drv)], env=e, capture_output=True, text=True, timeout=60)


def _restore_fns() -> str:
    src = RESTORE.read_text()
    out = ['RED= GREEN= YELLOW= BOLD= NC=; RESTORED=0; ETC_RESTORE_FAILED=0\n']
    for name in ("_db_holders() {", "_db_fail() {", "_db_entry() {",
                 "restore_config_dbs() {", "restore_rns_address_books() {"):
        a = src.index(name)
        out.append(src[a:src.index("\n}\n", a) + 3])
    return "".join(out)


def test_backup_captures_rows_that_live_in_the_wal(tmp_path):
    held = _db(tmp_path / "live" / "known_destinations.db", 42)
    gap = tmp_path / "gap"
    r = _sh(tmp_path, f'source "{BACKUP}"\nbackup_rns_address_book "{tmp_path}/live" "{tmp_path}/st/known_destinations.db" label',
            IDENTITY_GAP_FLAG=gap)
    held.close()
    assert r.returncode == 0, r.stderr
    assert _rows(tmp_path / "st" / "known_destinations.db") == 42
    assert not gap.exists()


def test_no_database_is_silent_and_captures_nothing(tmp_path):
    (tmp_path / "live").mkdir()
    gap = tmp_path / "gap"
    r = _sh(tmp_path, f'source "{BACKUP}"\nbackup_rns_address_book "{tmp_path}/live" "{tmp_path}/st/known_destinations.db" label',
            IDENTITY_GAP_FLAG=gap)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "st" / "known_destinations.db").exists() and not gap.exists()


@pytest.mark.parametrize("held", [False, True])
def test_restore_replaces_the_store_or_refuses_a_held_one(tmp_path, held):
    _db(tmp_path / "x/etc/reticulum/storage/known_destinations.db", 42).close()
    _db(tmp_path / "x/home/reticulum/storage/known_destinations.db", 7).close()
    etc = tmp_path / "etc/reticulum/storage/known_destinations.db"
    live = _db(etc, 3)
    if not held:
        live.close()
    r = _sh(tmp_path, _restore_fns() + 'restore_rns_address_books\necho "F=$ETC_RESTORE_FAILED"',
            EXTRACT_DIR=tmp_path / "x", TARGET_HOME=tmp_path / "home", MF_RESTORE_ROOT=tmp_path)
    assert r.returncode == 0, r.stderr
    if held:
        live.close()
        assert "F=1" in r.stdout and "/etc/reticulum/storage" in r.stderr
        assert _rows(etc) == 3
    else:
        assert "F=0" in r.stdout, r.stderr
        assert _rows(etc) == 42
    assert _rows(tmp_path / "home/.reticulum/storage/known_destinations.db") == 7


def test_both_scripts_call_what_they_define():
    b, r = BACKUP.read_text(), RESTORE.read_text()
    assert b.count("backup_rns_address_book ") >= 2      # /etc/reticulum and ~/.reticulum
    assert r.count("\nrestore_rns_address_books\n") == 1
