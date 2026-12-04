"""`fleet_restore.sh --dry-run` runs WITHOUT root and writes nothing but its temp dir.

RESTORE-1 (operator 2026-12-03, "both — go"): the monthly restore drill must
never run the restore script as root. The full restore clones a repo, creates
accounts and installs private keys; with root required even for a preview, an
unattended drill would be one mis-parsed flag away from a real restore. The
dry-run's verdict (0 / 3 INCOMPLETE / 2 UNKNOWN) is derived from the archive's
own record alone, so it never needed root.

These run the REAL script on synthetic archives built in tmp_path, as the
(non-root) test user, with HOME and TMPDIR pointed into tmp_path so a write
anywhere else is visible as a non-empty directory.
"""

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FLEET_RESTORE = REPO / "scripts" / "fleet_restore.sh"

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="pins the NON-root path")


def _archive(tmp_path: Path, record: str | None, proto: bool = True) -> Path:
    """A minimal fleet_backup-shaped archive: <host>-<ts>/ with a manifest."""
    top = "drillbox-20261203-030000"
    members: dict[str, bytes] = {
        f"{top}/manifest.json": json.dumps(
            {"hostname": "drillbox", "timestamp": "20261203-030000",
             "meshforge_version": "test", "files": []}).encode(),
        f"{top}/etc/meshtasticd/config.yaml": b"Lora: {}\n",
    }
    if proto:
        members[f"{top}/root/.portduino/default/prefs/device.proto"] = b"dev"
    if record is not None:
        members[f"{top}/meshtasticd_state.txt"] = record.encode()
    out = tmp_path / "drillbox-20261203-030000.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return out


def _run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    tmp = tmp_path / "t"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp),
           "USER": os.environ.get("USER", "tester"), "LC_ALL": "C"}
    return subprocess.run(["bash", str(FLEET_RESTORE), *args], env=env,
                          capture_output=True, text=True, timeout=60)


COMPLETE = "live=/root/.portduino/default\nstate=running\nverdict=complete\nreason=\n"
GAP = "live=/root/.portduino/default\nstate=running\nverdict=gap\nreason=unreadable\n"


@pytest.mark.parametrize("record,proto,rc", [
    (COMPLETE, True, 0),   # complete record + identity proto
    (GAP, True, 3),        # writer said INCOMPLETE
    (None, True, 2),       # pre-record archive: UNKNOWN, never a pass
])
def test_dry_run_as_non_root_gives_the_archive_verdict(tmp_path, record, proto, rc):
    r = _run(tmp_path, str(_archive(tmp_path, record, proto)), "--dry-run")
    assert r.returncode == rc, r.stdout + r.stderr
    assert "DRY RUN" in r.stdout


def test_dry_run_writes_nothing_outside_its_temp_dir(tmp_path):
    arc = _archive(tmp_path, COMPLETE)
    before = sorted(p.name for p in tmp_path.iterdir())
    r = _run(tmp_path, str(arc), "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert list((tmp_path / "home").iterdir()) == []
    assert list((tmp_path / "t").iterdir()) == []          # its temp dir cleaned up
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(before + ["home", "t"])


def test_real_restore_as_non_root_is_still_refused(tmp_path):
    r = _run(tmp_path, str(_archive(tmp_path, COMPLETE)), "--no-confirm")
    assert r.returncode == 1
    assert "must be run as root" in r.stdout


def test_pull_from_dry_run_as_non_root_is_refused(tmp_path):
    """--pull-from writes a fixed /tmp path and uses ssh keys: root-only still."""
    r = _run(tmp_path, "--pull-from", "192.0.2.1", "--hostname", "x", "--dry-run")
    assert r.returncode == 1
    assert "must be run as root" in r.stdout


def test_dry_run_extracts_under_the_callers_tmpdir(tmp_path):
    """The drill points TMPDIR at private tmpfs; a fixed /tmp path would put
    extracted keys on whatever /tmp is. An unwritable TMPDIR must make the run
    FAIL — proof the extraction goes there, nowhere else."""
    arc = _archive(tmp_path, COMPLETE)
    ro = tmp_path / "t"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        r = _run(tmp_path, str(arc), "--dry-run")
    finally:
        ro.chmod(0o700)
    assert r.returncode != 0


def test_unextractable_archive_is_a_refusal_not_unknown(tmp_path):
    """Lists fine (tar -t passes) but cannot EXTRACT: a file, then a dir under
    that file's name — the extraction branch itself must exit 1, not tar's 2 (r3 m10)."""
    top = "x-20261203-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in (f"{top}/a", f"{top}/a/b"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
    bad = tmp_path / f"{top}.tar.gz"
    bad.write_bytes(buf.getvalue())
    r = _run(tmp_path, str(bad), "--dry-run")
    assert r.returncode == 5, r.stdout + r.stderr       # non-root: UNKNOWN to the drill
    assert "could not extract the archive" in r.stderr


def test_archive_top_dir_name_is_never_executed(tmp_path):
    """Review r4 F1: the manifest path was pasted into `python3 -c` source; a
    quote in the archive's top-dir name ran code. Now it is an argv. (A bare
    marker name: a '/' would split the top dir; cwd is the tmp dir, so a
    regression writes THERE, never into the repo.)"""
    top = "a'+str(__import__('os').system('touch pwned_r4'))+'"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = json.dumps({"hostname": "evilhost", "timestamp": "t"}).encode()
        ti = tarfile.TarInfo(f"{top}/manifest.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    arc = tmp_path / "evil.tar.gz"
    arc.write_bytes(buf.getvalue())
    work = tmp_path / "cwd"
    work.mkdir()
    (tmp_path / "home").mkdir()
    (tmp_path / "t").mkdir()
    r = subprocess.run(["bash", str(FLEET_RESTORE), str(arc), "--dry-run"], cwd=work,
                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
                            "TMPDIR": str(tmp_path / "t"), "LC_ALL": "C"},
                       capture_output=True, text=True, timeout=60)
    assert not (work / "pwned_r4").exists(), "archive data was executed"
    assert "evilhost" in r.stdout                                  # the manifest WAS read


def test_manifest_values_are_flattened_to_one_printable_line(tmp_path):
    arc = _archive(tmp_path, COMPLETE)
    with tarfile.open(arc, "r:gz") as tf:
        members = [(m, tf.extractfile(m).read() if m.isreg() else None) for m in tf]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for m, data in members:
            if m.name.endswith("manifest.json"):
                data = json.dumps({"hostname": "two\nlines\x1b[31m"}).encode()
                m.size = len(data)
            tf.addfile(m, io.BytesIO(data) if data is not None else None)
    arc.write_bytes(buf.getvalue())
    r = _run(tmp_path, str(arc), "--dry-run")
    assert "two?lines?[31m" in r.stdout


def test_corrupt_archive_is_rc4_unusable(tmp_path):
    bad = tmp_path / "x-20261203-030000.tar.gz"
    bad.write_bytes(b"not gzip at all")
    assert _run(tmp_path, str(bad), "--dry-run").returncode == 4



def test_archive_without_a_top_directory_is_rc4(tmp_path):
    """r5 N4 (M13): the 'no directory structure' refusal is an ARCHIVE verdict."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo("loose-file")
        ti.size = 1
        tf.addfile(ti, io.BytesIO(b"x"))
    arc = tmp_path / "x-20261203-030000.tar.gz"
    arc.write_bytes(buf.getvalue())
    r = _run(tmp_path, str(arc), "--dry-run")
    assert r.returncode == 4 and "expected directory structure" in r.stdout


def test_manifest_backslash_sequences_are_flattened(tmp_path):
    """r5 N6: echo -e turned a literal \\033 in a manifest value into a real ESC."""
    top = "y-20261203-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = json.dumps({"hostname": "h", "timestamp": "\\033[2J"}).encode()
        ti = tarfile.TarInfo(f"{top}/manifest.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    arc = tmp_path / f"{top}.tar.gz"
    arc.write_bytes(buf.getvalue())
    r = _run(tmp_path, str(arc), "--dry-run")
    assert "?033[2J" in r.stdout and "\x1b[2J" not in r.stdout
