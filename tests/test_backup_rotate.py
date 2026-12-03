"""fleet_backup rotation — ONE implementation (scripts/lib/backup_rotate.sh),
run locally after every backup AND on each peer after every push.

Origin (2026-12-02, measured): the timer ran only `--push`; nothing ever ran
`--rotate`. The SoT box held 221 local archives (477 MB) plus ~201 on each of 4
peers (~430 MB each) against keep_backups=7.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts" / "lib" / "backup_rotate.sh"
FLEET_BACKUP = REPO / "scripts" / "fleet_backup.sh"


def _rotate(dir_, keep, prefix):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; mf_rotate_dir "$2" "$3" "$4"', "_",
         str(LIB), str(dir_), str(keep), prefix],
        capture_output=True, text=True, timeout=30,
    )


def _archive(d, prefix, stamp, mtime=None):
    p = d / f"{prefix}-{stamp}.tar.gz"
    p.write_bytes(b"x")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


STAMPS = [f"202612{d:02d}-030500" for d in range(1, 11)]  # 10 days, oldest first


def test_keeps_newest_by_name_not_mtime(tmp_path):
    # mtimes REVERSED vs names: the RTC-less-Pi case (#6). Name wins.
    for i, s in enumerate(STAMPS):
        _archive(tmp_path, "Box", s, mtime=2_000_000_000 - i * 1000)
    r = _rotate(tmp_path, 7, "Box")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "rotate: kept 7 removed 3 failed 0"
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == [f"Box-{s}.tar.gz" for s in STAMPS[3:]]


def test_a_burst_cannot_rotate_away_the_daily_history(tmp_path):
    """12-02 measured: the 7 newest were one hour of manual drill runs."""
    for s in STAMPS:                                    # 10 nightly
        _archive(tmp_path, "Box", s)
    burst = [f"20261211-0{m}0000" for m in range(1, 9)]  # 8 runs in one morning
    for s in burst:
        _archive(tmp_path, "Box", s)
    r = _rotate(tmp_path, 3, "Box")
    assert r.returncode == 0, r.stderr
    left = sorted(p.name for p in tmp_path.iterdir())
    # newest 3 overall (all burst) + newest of each of the newest 3 days
    # (12-11 is already kept; 12-10, 12-09 added)
    assert left == sorted([f"Box-{s}.tar.gz" for s in burst[-3:]]
                          + [f"Box-{STAMPS[-1]}.tar.gz", f"Box-{STAMPS[-2]}.tar.gz"])


def test_daily_keep_takes_the_newest_of_each_day(tmp_path):
    for s in ["20261201-010000", "20261201-230000", "20261202-010000",
              "20261202-120000", "20261203-050000"]:
        _archive(tmp_path, "Box", s)
    r = _rotate(tmp_path, 3, "Box")
    assert r.returncode == 0
    # newest 3 = 12-03 05h, 12-02 12h, 12-02 01h; days 12-03/12-02/12-01 add
    # 12-01's NEWEST (23h), never its 01h
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "Box-20261201-230000.tar.gz", "Box-20261202-010000.tar.gz",
        "Box-20261202-120000.tar.gz", "Box-20261203-050000.tar.gz"]


def test_never_touches_other_files(tmp_path):
    for s in STAMPS:
        _archive(tmp_path, "Box", s)
    others = [
        "Other-20260101-000000.tar.gz",       # another host's prefix
        "Box-20260101-000000.tar.gz.part",    # partial upload
        "Box-2026010-000000.tar.gz",          # malformed stamp
        "notes.txt",
        "Boxy-20260101-000000.tar.gz",        # prefix must match EXACTLY
    ]
    for n in others:
        (tmp_path / n).write_bytes(b"y")
    r = _rotate(tmp_path, 2, "Box")
    assert r.returncode == 0, r.stderr
    for n in others:
        assert (tmp_path / n).exists(), n
    assert "removed 8" in r.stdout


def test_latest_symlink_target_survives_and_link_is_not_counted(tmp_path):
    for s in STAMPS:
        _archive(tmp_path, "Box", s)
    oldest = f"Box-{STAMPS[0]}.tar.gz"
    (tmp_path / "latest.tar.gz").symlink_to(oldest)
    r = _rotate(tmp_path, 3, "Box")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / oldest).exists()
    assert (tmp_path / "latest.tar.gz").exists()
    assert r.stdout.strip() == "rotate: kept 4 removed 6 failed 0"


@pytest.mark.parametrize("keep", ["0", "", "abc", "-1", "3x"])
def test_refuses_bad_keep_and_deletes_nothing(tmp_path, keep):
    for s in STAMPS:
        _archive(tmp_path, "Box", s)
    r = _rotate(tmp_path, keep, "Box")
    assert r.returncode == 2
    assert "REFUSED" in r.stderr
    assert len(list(tmp_path.iterdir())) == len(STAMPS)


@pytest.mark.parametrize("prefix", ["", "*", "../x", "a b", "-rf"])
def test_refuses_unsafe_prefix(tmp_path, prefix):
    _archive(tmp_path, "Box", STAMPS[0])
    r = _rotate(tmp_path, 1, prefix)
    assert r.returncode == 2
    assert len(list(tmp_path.iterdir())) == 1


def test_absent_dir_is_a_clean_noop(tmp_path):
    r = _rotate(tmp_path / "nope", 7, "Box")
    assert r.returncode == 0
    assert r.stdout.strip() == "rotate: kept 0 removed 0 failed 0"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir permissions")
def test_failed_delete_is_witnessed_rc1(tmp_path):
    for s in STAMPS[:4]:
        _archive(tmp_path, "Box", s)
    tmp_path.chmod(0o555)
    try:
        r = _rotate(tmp_path, 1, "Box")
    finally:
        tmp_path.chmod(0o755)
    assert r.returncode == 1
    assert r.stdout.strip() == "rotate: kept 1 removed 0 failed 3"


# ── wiring: fleet_backup.sh uses the ONE implementation, on both sides ──────

def _src():
    return FLEET_BACKUP.read_text()


def test_fleet_backup_sources_the_lib():
    src = _src()
    assert re.search(r'^\s*(source|\.)\s+"\$\{_MF_BACKUP_LIB_DIR\}/backup_rotate\.sh"', src, re.M)
    assert re.search(r'^_MF_BACKUP_LIB_DIR=.*\)/lib"$', src, re.M)


def test_no_second_rotation_implementation():
    # The old do_rotate sorted by `ls -t` (mtime) and counted latest.tar.gz.
    src = _src()
    body = src[src.index("do_rotate() {"):src.index("\n}\n", src.index("do_rotate() {"))]
    assert "mf_rotate_dir" in body
    assert "ls " not in body and "rm " not in body


def test_local_and_push_rotate_after_backup():
    src = _src()
    case = src[src.index('case "$ACTION" in'):]
    local_arm = case[case.index("local)"):case.index(";;", case.index("local)"))]
    push_arm = case[case.index("push)"):case.index(";;", case.index("push)"))]
    assert "do_rotate" in local_arm
    assert "do_rotate" in push_arm


def test_push_ships_the_same_function_to_peers():
    src = _src()
    push = src[src.index("do_push()"):src.index("\n}\n", src.index("do_push()"))]
    assert "declare -f mf_rotate_dir" in push
