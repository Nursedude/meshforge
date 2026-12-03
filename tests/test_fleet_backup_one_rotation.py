"""commands/fleet_backup.py must not carry a second rotation policy.

Fable r2 (12-02): the TUI's Rotate Backups sorted *.tar.gz by mtime and kept
N — it deleted the last COMPLETE archive and left latest.tar.gz dangling. It
now runs THE rotation (scripts/fleet_backup.sh --rotate). The TUI's own
writer never captures the Meshtastic node identity, so where one exists its
archive is a -gap archive and never `latest`.
"""
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from commands import fleet_backup as fb  # noqa: E402


def _store(tmp_path):
    d = tmp_path / "store" / "hostA"
    d.mkdir(parents=True)
    complete = d / "hostA-20261101-030500.tar.gz"
    complete.write_bytes(b"x")
    (d / "latest.tar.gz").symlink_to(complete.name)
    for day in range(2, 6):
        (d / f"hostA-202611{day:02d}-030500-gap.tar.gz").write_bytes(b"x")
    # mtimes say the COMPLETE one is oldest — the old policy's victim
    os.utime(complete, (1, 1))
    return d, complete


def test_rotate_keeps_the_complete_archive_and_latest(tmp_path):
    d, complete = _store(tmp_path)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "fleet.json").write_text('{"keep_backups": 2}')
    with mock.patch.object(fb, "get_backup_base", return_value=tmp_path / "store"), \
         mock.patch.object(fb.MeshForgePaths, "get_config_dir", return_value=cfg):
        r = fb.rotate_backups()
    assert r.success, r.message
    assert complete.exists()
    assert (d / "latest.tar.gz").resolve().exists()
    assert len([p for p in d.iterdir() if not p.is_symlink()]) == 3


def test_rotate_failure_is_said(tmp_path):
    _store(tmp_path)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "fleet.json").write_text("{broken")
    with mock.patch.object(fb, "get_backup_base", return_value=tmp_path / "store"), \
         mock.patch.object(fb.MeshForgePaths, "get_config_dir", return_value=cfg):
        r = fb.rotate_backups()
    assert not r.success and "INCOMPLETE" in r.message and r.data["rc"] == 3


def test_no_second_rotation_policy_in_python():
    src = (REPO / "src" / "commands" / "fleet_backup.py").read_text()
    body = src[src.index("def rotate_backups("):src.index("\ndef ", src.index("def rotate_backups(") + 1)]
    assert "FLEET_BACKUP_SH" in body and ".unlink(" not in body and "st_mtime" not in body


@pytest.mark.parametrize("exists", [True, False])
def test_the_tui_writer_names_its_gap(tmp_path, exists):
    ident = tmp_path / ".portduino"
    if exists:
        ident.mkdir()
    with mock.patch.object(fb, "MESHTASTICD_IDENTITY_DIR", ident):
        name = fb.archive_filename("hostA-20261202-030500")
    assert name == ("hostA-20261202-030500-gap.tar.gz" if exists
                    else "hostA-20261202-030500.tar.gz")


def test_the_tui_writer_never_moves_latest_onto_a_gap():
    src = (REPO / "src" / "commands" / "fleet_backup.py").read_text()
    body = src[src.index("def create_local_backup("):src.index("\ndef ", src.index("def create_local_backup(") + 1)]
    assert "archive_filename(archive_name)" in body
    assert "if not incomplete:\n                latest = " in body
    push = src[src.index("def push_to_peers("):src.index("\ndef ", src.index("def push_to_peers(") + 1)]
    assert 'if archive_name.endswith("-gap.tar.gz"):' in push
