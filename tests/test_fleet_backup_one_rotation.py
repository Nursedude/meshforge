"""The TUI runs THE backup writer, pusher and rotation (scripts/fleet_backup.sh).

Fable r2/r3 (2026-12-02): commands/fleet_backup.py carried its own writer,
push and mtime-sorted rotation; each drifted from the archive-name contract
(deleted the last COMPLETE archive, named an identity-less archive complete
and made it `latest`, a unique suffix escaped the rotation glob). Now the
module only runs the script and reports its exit code honestly.

⚠️ Every test that executes the REAL script goes through ``guarded_script``:
a wrapper that refuses unless MF_FLEET_BACKUP_BASE points into the test's
tmp dir. Fable r3: dropping one env line in the code under test made a test
rotate the developer's REAL ~/.meshforge-fleet-backups with keep=2.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from commands import fleet_backup as fb  # noqa: E402
from commands.base import ResultStatus  # noqa: E402


@pytest.fixture
def guarded_script(tmp_path):
    """FLEET_BACKUP_SH -> a wrapper that runs the real script ONLY against a
    store inside tmp_path (exit 99 + 'REFUSED' otherwise)."""
    w = tmp_path / "guarded_fleet_backup.sh"
    w.write_text(
        "#!/bin/bash\n"
        f'case "${{MF_FLEET_BACKUP_BASE:-}}" in "{tmp_path}"/*) ;; '
        '*) echo "REFUSED: store outside the test dir" >&2; exit 99 ;; esac\n'
        f'case "${{MF_FLEET_CONFIG:-}}" in "{tmp_path}"/*) ;; '
        '*) echo "REFUSED: config outside the test dir" >&2; exit 99 ;; esac\n'
        f'exec bash "{fb.FLEET_BACKUP_SH}" "$@"\n')
    with mock.patch.object(fb, "FLEET_BACKUP_SH", w):
        yield w


@pytest.fixture
def env(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    with mock.patch.object(fb, "get_backup_base", return_value=tmp_path / "store"), \
         mock.patch.object(fb.MeshForgePaths, "get_config_dir", return_value=cfg):
        yield cfg


def _store(tmp_path):
    d = tmp_path / "store" / "hostA"
    d.mkdir(parents=True)
    complete = d / "hostA-20261101-030500.tar.gz"
    complete.write_bytes(b"x")
    (d / "latest.tar.gz").symlink_to(complete.name)
    for day in range(2, 6):
        (d / f"hostA-202611{day:02d}-030500-gap.tar.gz").write_bytes(b"x")
    os.utime(complete, (1, 1))        # the OLD mtime policy's victim
    return d, complete


def test_the_guard_refuses_a_store_outside_the_test(tmp_path, guarded_script):
    """The wrapper itself must be able to fail (a guard that never failed)."""
    with mock.patch.object(fb, "get_backup_base", return_value=Path("/nonexistent/real")):
        r = fb.rotate_backups()
    assert not r.success and r.data["rc"] == 99


def test_rotate_keeps_the_complete_archive_and_latest(tmp_path, guarded_script, env):
    d, complete = _store(tmp_path)
    (env / "fleet.json").write_text('{"keep_backups": 2}')
    r = fb.rotate_backups()
    assert r.success, r.message
    assert complete.exists() and (d / "latest.tar.gz").resolve().exists()
    assert len([p for p in d.iterdir() if not p.is_symlink()]) == 3
    assert "\x1b[" not in r.message                  # no raw ANSI in a dialog


def test_rotate_failure_is_said(tmp_path, guarded_script, env):
    _store(tmp_path)
    (env / "fleet.json").write_text("{broken")
    r = fb.rotate_backups()
    assert not r.success and "INCOMPLETE" in r.message and r.data["rc"] == 3


def _stub(tmp_path, rc, out="", err=""):
    s = tmp_path / "stub.sh"
    s.write_text(f"#!/bin/bash\nprintf '%s' '{out}'\nprintf '%s' '{err}' >&2\nexit {rc}\n")
    return s


@pytest.mark.parametrize("rc,status,word", [
    (0, ResultStatus.SUCCESS, "done"),
    (2, ResultStatus.WARNING, "INCOMPLETE"),
    (3, ResultStatus.WARNING, "ROTATION"),
    (1, ResultStatus.ERROR, "FAILED"),
])
def test_the_exit_code_is_the_verdict(tmp_path, env, rc, status, word):
    out = "/s/hostA/hostA-20261202-030500" + ("-gap" if rc == 2 else "") + ".tar.gz\n"
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, rc, out, "\x1b[0;33m!\x1b[0m warn")):
        r = fb.run_backup()
    assert r.status == status and r.success == (rc == 0)
    assert word in r.message and "\x1b[" not in r.message
    assert r.data["archive_path"] == out.strip()


def test_no_second_writer_push_or_rotation_in_python():
    src = (REPO / "src" / "commands" / "fleet_backup.py").read_text()
    for banned in ('"w:gz"', "scp", ".unlink(", "symlink_to(", "st_mtime, reverse=True)[",
                   "def create_local_backup", "def push_to_peers"):
        assert banned not in src, banned


@pytest.mark.parametrize("status,ok,title", [
    (ResultStatus.SUCCESS, True, "Backup Complete"),
    (ResultStatus.WARNING, False, "Backup INCOMPLETE"),
    (ResultStatus.ERROR, False, "Backup Failed"),
])
def test_the_tui_title_follows_the_status(status, ok, title):
    """Fable r3: an INCOMPLETE backup showed 'Backup Complete'."""
    sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
    from handlers import fleet_backup as h
    shown = []
    handler = object.__new__(h.FleetBackupHandler)
    handler.ctx = SimpleNamespace(dialog=SimpleNamespace(msgbox=lambda t, m: shown.append((t, m))))
    res = fb.CommandResult(success=ok, status=status, message="the script's words")
    with mock.patch.object(h, "run_backup", return_value=res), \
         mock.patch.object(h, "clear_screen", lambda: None):
        handler._backup_local()
    assert shown == [(title, "the script's words")]
