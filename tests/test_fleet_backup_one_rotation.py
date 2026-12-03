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
    err = "\x1b[0;33m!\x1b[0m warn" + (" INCOMPLETE: 1 identity category(ies)" if rc == 2 else "")
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, rc, out, err)):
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


# ── Fable r4 ──────────────────────────────────────────────────────────────────

def test_rc2_without_the_scripts_gap_words_is_a_failure_not_a_gap(tmp_path, env):
    """bash usage errors / a set -e death are rc 2 too: no archive facts."""
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, 2)):
        r = fb.run_backup()
    assert r.status == ResultStatus.ERROR and "-gap" not in r.message


@pytest.mark.parametrize("err,status", [
    ("push: pushed 0 failed 2", ResultStatus.WARNING),
    ("push: pushed 0 failed 0 (skipped: no ssh key)", ResultStatus.WARNING),
    ("", ResultStatus.WARNING),                       # never said = unobservable
    ("push: pushed 1 failed 1", ResultStatus.SUCCESS),
])
def test_a_push_that_reached_no_peer_is_not_complete(tmp_path, env, err, status):
    """r4: zero peers reached exited 0 and the TUI said 'Backup & Push Complete'."""
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, 0, "", err)):
        r = fb.run_backup(push=True)
    assert r.status == status, r.message
    if status == ResultStatus.WARNING:
        assert "off-box" in r.message


def test_non_utf8_output_never_crashes_the_tui(tmp_path, env):
    s = tmp_path / "stub.sh"
    s.write_text("#!/bin/bash\nprintf 'caf\\xe9\\n' >&2\nexit 0\n")
    with mock.patch.object(fb, "FLEET_BACKUP_SH", s):
        r = fb.run_backup()
    assert r.success


def test_banner_rows_never_reach_a_dialog():
    text = "╔════╗\n║  MeshForge Fleet Backup — Push  ║\n╚════╝\n  ! real line\n"
    assert fb._readable(text) == "! real line"


def _plant(d, name, data=b"x"):
    p = d / name
    p.write_bytes(data)
    return p


def test_list_marks_gap_and_survives_a_dangling_latest(tmp_path, env):
    d = tmp_path / "store" / "hostA"
    d.mkdir(parents=True)
    _plant(d, "hostA-20261201-030500.tar.gz")
    _plant(d, "hostA-20261202-030500-gap.tar.gz")
    (d / "latest.tar.gz").symlink_to("hostA-20261130-030500.tar.gz")   # dangling
    r = fb.list_backups()
    got = {a["name"]: a["incomplete"] for a in r.data["hosts"]["hostA"]}
    assert got == {"hostA-20261201-030500.tar.gz": False,
                   "hostA-20261202-030500-gap.tar.gz": True}


def test_verify_says_a_gap_archive_is_incomplete(tmp_path):
    import tarfile
    stage = tmp_path / "hostA-20261202-030500"
    stage.mkdir()
    (stage / "manifest.json").write_text("{}")
    a = tmp_path / "hostA-20261202-030500-gap.tar.gz"
    with tarfile.open(a, "w:gz") as t:
        t.add(stage, arcname=stage.name)
    r = fb.verify_backup(str(a))
    assert r.success and r.status == ResultStatus.WARNING and "INCOMPLETE" in r.message


def _handler(shown, yes=True):
    sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
    from handlers import fleet_backup as h
    handler = object.__new__(h.FleetBackupHandler)
    handler.ctx = SimpleNamespace(dialog=SimpleNamespace(
        msgbox=lambda t, m: shown.append((t, m)), yesno=lambda *a, **k: yes))
    return h, handler


def test_the_rotation_title_follows_the_status():
    shown = []
    h, handler = _handler(shown)
    res = fb.CommandResult(success=False, status=ResultStatus.WARNING, message="m")
    with mock.patch.object(h, "rotate_backups", return_value=res), \
         mock.patch.object(h, "load_fleet_config", return_value=None):
        handler._rotate_backups()
    assert shown and shown[0][0] == "Rotation INCOMPLETE"


def test_fleet_status_names_the_last_complete_archive():
    shown = []
    h, handler = _handler(shown)
    hosts = {"hostA": [
        {"name": "hostA-20261202-030500-gap.tar.gz", "size": 1, "is_latest": False,
         "modified": "2026-12-02T03:05:00", "incomplete": True},
        {"name": "hostA-20261201-030500.tar.gz", "size": 1, "is_latest": True,
         "modified": "2026-12-01T03:05:00", "incomplete": False}]}
    res = fb.CommandResult(success=True, status=ResultStatus.SUCCESS, message="", data={"hosts": hosts})
    with mock.patch.object(h, "list_backups", return_value=res):
        handler._fleet_status()
    body = shown[0][1]
    assert "INCOMPLETE" in body and "last COMPLETE: 2026-12-01T03:05:00" in body



# ── Fable r5 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rc", [0, 3, 4])
def test_zero_peers_is_never_complete_whatever_the_rc(tmp_path, env, rc):
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, rc, "", "push: pushed 0 failed 2")):
        r = fb.run_backup(push=True)
    assert r.status == ResultStatus.WARNING and "off-box" in r.message


def test_a_gap_push_that_reached_no_peer_says_both(tmp_path, env):
    err = "INCOMPLETE: 1 identity category(ies) ... push: pushed 0 failed 1"
    with mock.patch.object(fb, "FLEET_BACKUP_SH", _stub(tmp_path, 2, "", err)):
        r = fb.run_backup(push=True)
    assert "off-box" in r.message and "--push" in r.message


def test_a_timeout_is_an_error_never_success(tmp_path, env):
    s = tmp_path / "slow.sh"
    s.write_text("#!/bin/bash\nexec sleep 30\n")
    with mock.patch.object(fb, "FLEET_BACKUP_SH", s), mock.patch.object(fb, "BACKUP_TIMEOUT_S", 1):
        r = fb.run_backup()
    assert r.status == ResultStatus.ERROR and "did not FINISH" in r.message


def test_the_root_rerun_is_shell_quoted_for_a_custom_store(tmp_path):
    import shlex
    odd = tmp_path / "my backups" / "it's here"
    with mock.patch.object(fb, "get_backup_base", return_value=odd):
        cmd = fb._root_rerun()
    argv = shlex.split(cmd)
    assert argv[:2] == ["sudo", "env"] and argv[2] == f"MF_FLEET_BACKUP_BASE={odd}"
    assert argv[-1] == "--local"


def test_an_early_warning_is_never_cut_from_the_dialog():
    """r5: the 30-line tail hid a '!' line under a 'Complete' title."""
    text = "  ! /etc/mosquitto/ present but NOT captured\n" + "".join(
        f"  + item {i}\n" for i in range(60))
    out = fb._readable(text)
    assert out.splitlines()[0] == "! /etc/mosquitto/ present but NOT captured"
    assert "+ item 59" in out and "+ item 0\n" not in out
