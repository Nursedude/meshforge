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


STAMPS = [f"202611{d:02d}-030500" for d in range(1, 11)]  # 10 days, oldest first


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
    burst = [f"20261111-0{m}0000" for m in range(1, 9)]  # 8 runs in one morning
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
    for s in ["20261101-010000", "20261101-230000", "20261102-010000",
              "20261102-120000", "20261103-050000"]:
        _archive(tmp_path, "Box", s)
    r = _rotate(tmp_path, 3, "Box")
    assert r.returncode == 0
    # newest 3 = 11-03 05h, 11-02 12h, 11-02 01h; days 11-03/11-02/11-01 add
    # 11-01's NEWEST (23h), never its 01h
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "Box-20261101-230000.tar.gz", "Box-20261102-010000.tar.gz",
        "Box-20261102-120000.tar.gz", "Box-20261103-050000.tar.gz"]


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
    # the builder ships THIS function's body (the remote-run tests execute it)
    assert "declare -f _mf_stamp_valid mf_rotate_dir" in LIB.read_text()


# ── review r2 (Fable, by running): each block kills a mutant that survived ──

SECRETS_LIB = REPO / "scripts" / "lib" / "backup_secrets.sh"


def test_symlinked_archive_name_is_never_counted_or_deleted(tmp_path):
    for s in STAMPS[:3]:
        _archive(tmp_path, "Box", s)
    (tmp_path / f"Box-{STAMPS[5]}.tar.gz").symlink_to(f"Box-{STAMPS[0]}.tar.gz")
    r = _rotate(tmp_path, 1, "Box")
    assert r.stdout.strip() == "rotate: kept 1 removed 2 failed 0"
    assert (tmp_path / f"Box-{STAMPS[5]}.tar.gz").is_symlink()


@pytest.mark.parametrize("bogus", [
    "99999999-999999", "18991201-000000", "20261301-000000", "20260001-000000",
    "20261100-000000", "20261132-000000", "20260231-000000", "20250229-000000",
    "20261101-240000", "20261101-006000", "20261101-000060",
    "20991201-000000"])   # every sub-pattern alone; Feb 31; non-leap Feb 29; future
def test_calendar_invalid_stamp_takes_no_slot_and_is_left_alone(tmp_path, bogus):
    for s in STAMPS[-3:]:
        _archive(tmp_path, "Box", s)
    _archive(tmp_path, "Box", bogus)
    r = _rotate(tmp_path, 2, "Box")
    assert r.stdout.strip() == "rotate: kept 2 removed 1 failed 0 ignored 1"
    assert (tmp_path / f"Box-{bogus}.tar.gz").exists()


def _remote(cmd_args, home, shell="bash"):
    built = subprocess.run(
        ["bash", "-c", 'source "$1"; shift; mf_remote_rotate_cmd "$@"', "_",
         str(LIB), *cmd_args], capture_output=True, text=True, timeout=30)
    if built.returncode != 0:
        return built
    # what the peer's LOGIN shell does with the string, from the peer's home
    return subprocess.run([shell, "-c", built.stdout.strip()], cwd=home,
                          env={"HOME": str(home), "PATH": os.environ["PATH"]},
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("shell", ["bash", "dash", "sh"])
def test_remote_command_prunes_the_right_dir_from_the_peer_home(tmp_path, shell):
    import shutil
    if not shutil.which(shell):
        pytest.skip(f"{shell} not installed")
    home = tmp_path / "peer"
    mine = home / ".meshforge-fleet-backups" / "mesh-box-a"
    sibling = home / ".meshforge-fleet-backups" / "mesh-box"
    mine.mkdir(parents=True)
    sibling.mkdir()
    for s in STAMPS:
        _archive(mine, "mesh-box-a", s)
        _archive(sibling, "mesh-box", s)
    r = _remote([".meshforge-fleet-backups/mesh-box-a", "3", "mesh-box-a"], home, shell)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "rotate: kept 3 removed 7 failed 0"
    assert len(list(mine.iterdir())) == 3
    assert len(list(sibling.iterdir())) == len(STAMPS)


@pytest.mark.parametrize("args", [
    ["/abs/dir", "3", "Box"], ["../up", "3", "Box"], ["d", "3;touch PWNED", "Box"],
    ["d", "3", "$(touch PWNED)"], ["d", "", "Box"], ["d e", "3", "Box"]])
def test_remote_command_refuses_before_anything_leaves(tmp_path, args):
    r = _remote(args, tmp_path)
    assert r.returncode == 2 and "REFUSED" in r.stderr
    assert not (tmp_path / "PWNED").exists()


def _copy(src, dst):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; mf_copy_tree_no_secrets "$2" "$3"', "_",
         str(SECRETS_LIB), str(src), str(dst)],
        capture_output=True, text=True, timeout=30)


def test_secret_copy_drops_every_secret_shape_case_insensitively(tmp_path):
    src = tmp_path / "mosquitto"
    keep = ["mosquitto.conf", "conf.d/01-x.conf", "certs/ca.crt", "aclfile"]
    drop = ["passwd", "pwfile", "PSKFILE", "certs/SERVER.KEY", "Broker.PEM",
            "a.p12", "b.pfx", "api_token", "my_secret", "smtp_credentials",
            "transport_identity"]
    for rel in keep + drop:
        _archive_path = src / rel
        _archive_path.parent.mkdir(parents=True, exist_ok=True)
        _archive_path.write_text("x")
    r = _copy(src, tmp_path / "out")
    assert r.returncode == 0, r.stderr
    got = sorted(str(p.relative_to(tmp_path / "out"))
                 for p in (tmp_path / "out").rglob("*") if p.is_file())
    assert got == sorted(keep)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 files")
def test_secret_copy_failure_leaves_no_partial_tree(tmp_path):
    src = tmp_path / "mosquitto"
    src.mkdir()
    (src / "ok.conf").write_text("x")
    locked = src / "locked.conf"
    locked.write_text("x")
    locked.chmod(0)
    try:
        r = _copy(src, tmp_path / "out")
    finally:
        locked.chmod(0o644)
    assert r.returncode == 1
    assert not (tmp_path / "out").exists()


def test_push_rotation_uses_the_builder_and_flags_failure():
    src = _src()
    push = src[src.index("do_push()"):src.index("\n}\n", src.index("do_push()"))]
    assert 'mf_remote_rotate_cmd "${remote_dir}" "$keep" "$HOSTNAME_SHORT"' in push
    assert push.count("ROTATE_FAILED=true") >= 2  # refused build + ssh rc != 0


# ── fleet_backup.sh --rotate, end to end through its exit code ──

def _run_rotate(tmp_path, cfg_text):
    cfg = tmp_path / "fleet.json"
    if cfg_text is not None:
        cfg.write_text(cfg_text)
    return subprocess.run(
        ["bash", str(FLEET_BACKUP), "--rotate"],
        env={**os.environ, "MF_FLEET_BACKUP_BASE": str(tmp_path / "store"),
             "MF_FLEET_CONFIG": str(cfg)},
        capture_output=True, text=True, timeout=60)


def _store(tmp_path, host="hostA", n=5):
    d = tmp_path / "store" / host
    d.mkdir(parents=True)
    for s in STAMPS[:n]:
        _archive(d, host, s)
    return d


def test_rotate_end_to_end_clean_exit_0(tmp_path):
    d = _store(tmp_path)
    r = _run_rotate(tmp_path, '{"keep_backups": 2}')
    assert r.returncode == 0, r.stderr
    assert len(list(d.iterdir())) == 2


def test_rotate_absent_config_defaults_to_7(tmp_path):
    d = _store(tmp_path, n=9)
    r = _run_rotate(tmp_path, None)
    assert r.returncode == 0, r.stderr
    assert len(list(d.iterdir())) == 7


@pytest.mark.parametrize("bad", ["{broken", "[]", '{"keep_backups": null}'])
def test_rotate_unparseable_config_deletes_nothing_exit_3(tmp_path, bad):
    """review r2: a JSON typo silently became keep=7 and deleted archives."""
    d = _store(tmp_path, n=9)
    r = _run_rotate(tmp_path, bad)
    assert r.returncode == 3
    assert len(list(d.iterdir())) == 9


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir permissions")
def test_rotate_failed_delete_exits_3(tmp_path):
    d = _store(tmp_path)
    d.chmod(0o555)
    try:
        r = _run_rotate(tmp_path, '{"keep_backups": 1}')
    finally:
        d.chmod(0o755)
    assert r.returncode == 3
    assert "ROTATION INCOMPLETE" in r.stderr


def test_rotate_odd_dir_name_is_skipped_not_a_permanent_failure(tmp_path):
    _store(tmp_path)
    (tmp_path / "store" / "lost+found").mkdir()
    r = _run_rotate(tmp_path, '{"keep_backups": 2}')
    assert r.returncode == 0, r.stderr
    assert "lost+found" in r.stderr


# ── fleet_backup.sh SOURCED: the real functions, stubbed ssh/scp (review r3) ──

def _sourced(tmp_path, body, cfg=None, extra_env=None):
    """Run ``body`` in bash after sourcing the real fleet_backup.sh."""
    cfgp = tmp_path / "fleet.json"
    if cfg is not None:
        cfgp.write_text(cfg)
    driver = tmp_path / "driver.sh"
    driver.write_text("set -euo pipefail\nsource \"$FB\"\n" + body)
    env = {**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path),
           "MF_FLEET_BACKUP_BASE": str(tmp_path / "store"),
           "MF_FLEET_CONFIG": str(cfgp), **(extra_env or {})}
    return subprocess.run(["bash", str(driver)], env=env, capture_output=True,
                          text=True, timeout=60)


PUSH_STUBS = r"""
HOSTNAME_SHORT=hostA
PEER="$T/peer"
ssh() {
    printf 'ssh' >> "$T/calls"; printf ' [%s]' "$@" >> "$T/calls"; echo >> "$T/calls"
    case " $* " in *" -n "*) ;; *) echo "SSH-WITHOUT-n" >> "$T/calls" ;; esac
    local cmd="${@: -1}"
    if [[ -n "${SSH_FAIL_ROTATE:-}" && "$cmd" == *"base64 -d"* ]]; then return 255; fi
    ( cd "$PEER" && HOME="$PEER" sh -c "$cmd" )   # the peer's login shell
}
scp() {
    local src="${@: -2:1}" dst="${@: -1}"
    dst="${dst#*:}"; dst="${dst/#\~/$PEER}"
    cp "$src" "$dst"
}
"""


def _peer_setup(tmp_path, keep="3"):
    (tmp_path / "key").write_text("k")
    peer_dir = tmp_path / "peer" / ".meshforge-fleet-backups" / "hostA"
    peer_dir.mkdir(parents=True)
    for s in STAMPS:
        _archive(peer_dir, "hostA", s)
    arch = tmp_path / "hostA-20261115-030000.tar.gz"
    arch.write_bytes(b"x")
    cfg = ('{"this_host": "hostA", "ssh_key": "%s", "keep_backups": %s, '
           '"peers": {"hostA": {"backup_targets": ["p1"]}, "p1": {"name": "p1"}}}'
           % (tmp_path / "key", keep))
    return peer_dir, arch, cfg


def test_push_prunes_the_peer_with_the_real_do_push(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{arch}"\necho "RF=$ROTATE_FAILED"\n', cfg)
    assert r.returncode == 0, r.stderr
    assert "RF=false" in r.stdout
    names = sorted(p.name for p in peer_dir.iterdir())
    assert names == ["hostA-20261109-030500.tar.gz", "hostA-20261110-030500.tar.gz",
                     "hostA-20261115-030000.tar.gz", "latest.tar.gz"]
    assert "SSH-WITHOUT-n" not in (tmp_path / "calls").read_text()


def test_push_peer_rotation_failure_is_flagged(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{arch}"\necho "RF=$ROTATE_FAILED"\n',
                 cfg, {"SSH_FAIL_ROTATE": "1"})
    assert r.returncode == 0, r.stderr
    assert "RF=true" in r.stdout
    assert len(list(peer_dir.iterdir())) == len(STAMPS) + 2  # nothing pruned


@pytest.mark.parametrize("keep", ['"abc"', "null", "0", "true"])
def test_push_bad_keep_never_falls_back_and_is_flagged(tmp_path, keep):
    peer_dir, arch, cfg = _peer_setup(tmp_path, keep)
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{arch}"\necho "RF=$ROTATE_FAILED"\n', cfg)
    assert "RF=true" in r.stdout, r.stderr
    assert len(list(peer_dir.iterdir())) == len(STAMPS) + 2


@pytest.mark.parametrize("rf,gap,rc", [("false", "", 0), ("true", "", 3),
                                       ("false", "x", 2), ("true", "x", 2)])
def test_exit_status_precedence_and_both_said(tmp_path, rf, gap, rc):
    body = (f'ROTATE_FAILED={rf}\nIDENTITY_GAP_FLAG="$T/gap"\n'
            f'printf "{gap}" > "$T/gap"\n'
            'set +e; fleet_backup_exit_status; echo "RC=$?"\n')
    r = _sourced(tmp_path, body)
    assert f"RC={rc}" in r.stdout, r.stderr
    assert ("ROTATION INCOMPLETE" in r.stderr) == (rf == "true")
    assert ("identity category" in r.stderr) == bool(gap)


def test_etc_trees_copy_minus_secrets_and_count(tmp_path):
    etc = tmp_path / "etc"
    for rel in ["meshforge/noc.yaml", "meshforge/secrets/acl.conf",
                "meshforge/passwords/users.db", "meshforge/a.KEY"]:
        (etc / rel).parent.mkdir(parents=True, exist_ok=True)
        (etc / rel).write_text("x")
    (etc / "meshforge" / "noc.yaml").chmod(0o640)
    staging = tmp_path / "staging"
    staging.mkdir()
    r = _sourced(tmp_path, 'backup_etc_trees "$T/staging"\n', None,
                 {"MF_ETC_ROOT": str(etc)})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "1"
    got = sorted(str(p.relative_to(staging)) for p in staging.rglob("*") if p.is_file())
    assert got == ["etc/meshforge/noc.yaml"]
    assert ((staging / "etc/meshforge/noc.yaml").stat().st_mode & 0o777) == 0o640  # -p


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 files")
def test_etc_tree_failure_is_warned_not_counted_and_leaves_nothing(tmp_path):
    etc = tmp_path / "etc"
    (etc / "mosquitto").mkdir(parents=True)
    (etc / "mosquitto" / "ok.conf").write_text("x")
    (etc / "meshforge").mkdir()
    (etc / "meshforge" / "noc.yaml").write_text("x")
    locked = etc / "mosquitto" / "locked.conf"
    locked.write_text("x")
    locked.chmod(0)
    (tmp_path / "staging").mkdir()
    try:
        r = _sourced(tmp_path, 'backup_etc_trees "$T/staging"\n', None,
                     {"MF_ETC_ROOT": str(etc)})
    finally:
        locked.chmod(0o644)
    assert r.stdout.strip() == "1"
    assert "/etc/mosquitto/ present but NOT captured" in r.stderr
    assert not (tmp_path / "staging" / "etc" / "mosquitto").exists()
    assert (tmp_path / "staging" / "etc" / "meshforge" / "noc.yaml").exists()


def test_missing_lib_is_refused(tmp_path):
    d = tmp_path / "scripts"
    d.mkdir()
    (d / "fleet_backup.sh").write_text(FLEET_BACKUP.read_text())
    r = subprocess.run(["bash", str(d / "fleet_backup.sh"), "--help"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "refusing to run" in r.stderr


def test_rotate_config_without_keep_defaults_to_7(tmp_path):
    d = _store(tmp_path, n=9)
    r = _run_rotate(tmp_path, "{}")
    assert r.returncode == 0, r.stderr
    assert len(list(d.iterdir())) == 7


@pytest.mark.parametrize("kind", ["dir", "dangling"])
def test_rotate_config_present_but_not_a_file_deletes_nothing(tmp_path, kind):
    d = _store(tmp_path, n=9)
    cfg = tmp_path / "fleet.json"
    if kind == "dir":
        cfg.mkdir()
    else:
        cfg.symlink_to(tmp_path / "nowhere.json")
    r = subprocess.run(
        ["bash", str(FLEET_BACKUP), "--rotate"],
        env={**os.environ, "MF_FLEET_BACKUP_BASE": str(tmp_path / "store"),
             "MF_FLEET_CONFIG": str(cfg)},
        capture_output=True, text=True, timeout=60)
    assert r.returncode == 3
    assert len(list(d.iterdir())) == 9


# ── fleet_restore.sh: the REAL restore_etc_trees, extracted and run ──

RESTORE = REPO / "scripts" / "fleet_restore.sh"


def _restore_fn():
    src = RESTORE.read_text()
    a = src.index("restore_etc_trees() {")
    return src[a:src.index("\n}\n", a) + 3]


def _run_restore(tmp_path, extra=""):
    drv = tmp_path / "r.sh"
    drv.write_text("set -euo pipefail\nGREEN=; YELLOW=; NC=\nRESTORED=0\n"
                   "ETC_RESTORE_FAILED=0\n" + _restore_fn() + extra +
                   'restore_etc_trees\necho "R=$RESTORED F=$ETC_RESTORE_FAILED"\n')
    return subprocess.run(["bash", str(drv)], capture_output=True, text=True,
                          timeout=30, env={**os.environ,
                          "EXTRACT_DIR": str(tmp_path / "x"),
                          "MF_RESTORE_ROOT": str(tmp_path / "root")})


def _extract(tmp_path):
    for rel in ["etc/meshforge/noc.yaml", "etc/mosquitto/mosquitto.conf"]:
        (tmp_path / "x" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "x" / rel).write_text(rel)


def test_restore_puts_each_tree_in_its_own_place(tmp_path):
    _extract(tmp_path)
    r = _run_restore(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "R=2 F=0" in r.stdout
    root = tmp_path / "root"
    assert (root / "etc/meshforge/noc.yaml").read_text() == "etc/meshforge/noc.yaml"
    assert (root / "etc/mosquitto/mosquitto.conf").read_text() == "etc/mosquitto/mosquitto.conf"
    assert not (root / "etc/meshforge/mosquitto.conf").exists()


@pytest.mark.parametrize("bad", ["meshforge", "mosquitto"])
def test_restore_failure_is_counted_and_continues(tmp_path, bad):
    _extract(tmp_path)
    (tmp_path / "root" / "etc").mkdir(parents=True)
    (tmp_path / "root" / "etc" / bad).write_text("a FILE where the dir goes")
    r = _run_restore(tmp_path)
    assert r.returncode == 0, r.stderr        # set -e did NOT abort
    assert "R=1 F=1" in r.stdout


def test_restore_final_banner_and_exit_follow_the_failure_count():
    src = RESTORE.read_text()
    assert src.count("if [[ $ETC_RESTORE_FAILED -gt 0 ]]; then") == 2
    banner = src.index("Restore INCOMPLETE")
    assert src.rindex("if [[ $ETC_RESTORE_FAILED -gt 0 ]]; then", 0, banner) > banner - 200
    last = src[src.rindex("if [[ $ETC_RESTORE_FAILED -gt 0 ]]; then"):]
    assert "exit 3" in last
    assert "restore_etc_trees\n" in src.replace("restore_etc_trees() {", "")


# ── review r4 (Fable, by running) ──

def test_tomorrow_is_the_boundary(tmp_path):
    """review r4 #43/#44: today and tomorrow count; the day after is ignored."""
    import datetime as dt
    today = dt.date.today()
    names = {}
    for k in (0, 1, 2):
        stamp = (today + dt.timedelta(days=k)).strftime("%Y%m%d") + "-010000"
        names[k] = _archive(tmp_path, "Box", stamp).name
    r = _rotate(tmp_path, 9, "Box")
    assert r.stdout.strip() == "rotate: kept 2 removed 0 failed 0 ignored 1"


def test_quiet_rotation_still_says_ignored(tmp_path):
    """review r4 I3: the timer runs --quiet; a never-pruned store must SAY so."""
    d = tmp_path / "store" / "hostA"
    d.mkdir(parents=True)
    for s in ["20991201-000000", "20991202-000000"]:
        _archive(d, "hostA", s)
    (tmp_path / "fleet.json").write_text('{"keep_backups": 1}')
    r = subprocess.run(
        ["bash", str(FLEET_BACKUP), "--rotate", "--quiet"],
        env={**os.environ, "MF_FLEET_BACKUP_BASE": str(tmp_path / "store"),
             "MF_FLEET_CONFIG": str(tmp_path / "fleet.json")},
        capture_output=True, text=True, timeout=60)
    assert r.returncode == 0
    assert "ignored 2" in r.stderr and "never pruned" in r.stderr


def test_no_temp_flag_leaks(tmp_path):
    """review r4 P1: one mf-backup-idgap.* per run used to leak."""
    _store(tmp_path)
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    (tmp_path / "fleet.json").write_text('{"keep_backups": 2}')
    r = subprocess.run(
        ["bash", str(FLEET_BACKUP), "--rotate"],
        env={**os.environ, "MF_FLEET_BACKUP_BASE": str(tmp_path / "store"),
             "MF_FLEET_CONFIG": str(tmp_path / "fleet.json"), "TMPDIR": str(tmpd)},
        capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert list(tmpd.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir permissions")
def test_secret_copy_write_side_failure_is_rc1(tmp_path):
    """review r4 #59: the EXTRACT side's rc counts too."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.conf").write_text("x")
    dst = tmp_path / "dst"
    dst.mkdir()
    dst.chmod(0o555)
    try:
        r = _copy(src, dst)
    finally:
        if dst.exists():
            dst.chmod(0o755)
    assert r.returncode == 1


def test_secret_copy_missing_source_is_rc1(tmp_path):
    r = _copy(tmp_path / "nope", tmp_path / "out")
    assert r.returncode == 1 and not (tmp_path / "out").exists()


@pytest.mark.parametrize("present,count", [(("mosquitto",), "1"),
                                           (("meshforge", "mosquitto"), "2")])
def test_etc_tree_count_is_per_captured_tree(tmp_path, present, count):
    """review r4 #60."""
    etc = tmp_path / "etc"
    for d in present:
        (etc / d).mkdir(parents=True)
        (etc / d / "x.conf").write_text("x")
    (tmp_path / "staging").mkdir()
    r = _sourced(tmp_path, 'backup_etc_trees "$T/staging"\n', None,
                 {"MF_ETC_ROOT": str(etc)})
    assert r.stdout.strip() == count, r.stderr


def test_do_local_backup_calls_the_etc_legs():
    """review r4 #76/#77: the tested function's only production call site."""
    src = _src()
    body = src[src.index("do_local_backup() {"):src.index("\n}\n", src.index("do_local_backup() {"))]
    assert 'backed_up=$((backed_up + $(backup_etc_trees "$staging")))' in body


def test_local_run_leaks_no_temp_flag(tmp_path):
    """review r5 N5: the leak was on --local (do_local_backup's own EXIT trap
    replaces the flag cleanup); drive the REAL main with that trap shape."""
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    (tmp_path / "store").mkdir()
    body = ('do_local_backup() { trap "true" EXIT; echo "$T/a.tar.gz"; trap - EXIT; }\n'
            'fleet_backup_main --local --quiet\n')
    r = _sourced(tmp_path, body, '{"keep_backups": 2}', {"TMPDIR": str(tmpd)})
    assert r.returncode == 0, r.stderr
    assert list(tmpd.iterdir()) == []


def test_push_remote_ignored_is_a_warning(tmp_path):
    """review r5: the REMOTE leg's never-pruned witness, like the local one."""
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    for s in ["20991201-000000", "20991202-000000"]:
        _archive(peer_dir, "hostA", s)
    r = _sourced(tmp_path, PUSH_STUBS + f'QUIET=true\ndo_push "{arch}"\n', cfg)
    assert r.returncode == 0, r.stderr
    assert "ignored 2" in r.stderr and "never pruned" in r.stderr


def test_secret_copy_shares_the_audits_rule(tmp_path):
    """review r6 N2: ONE rule — exempt-suffix FILES are copied, any-size
    *identity* dropped, a secret-named DIR dropped whole (suffix or not)."""
    src = tmp_path / "meshforge"
    copied = ["noc.yaml", "token_refresh.sh", "pskfile.example", "sub/notes.md"]
    dropped = ["identity_map.yaml", "secrets/rotate.sh", "secrets/a/b.conf",
               "Tokens/x.py", "weird *name.key"]
    for rel in copied + dropped:
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text("x")
    r = _copy(src, tmp_path / "out")
    assert r.returncode == 0, r.stderr
    got = sorted(str(p.relative_to(tmp_path / "out"))
                 for p in (tmp_path / "out").rglob("*") if p.is_file())
    assert got == sorted(copied)


def test_secret_copy_of_an_all_secret_tree_is_empty_not_a_failure(tmp_path):
    src = tmp_path / "mosquitto"
    src.mkdir()
    (src / "passwd").write_text("x")
    r = _copy(src, tmp_path / "out")
    assert r.returncode == 0, r.stderr
    assert [p for p in (tmp_path / "out").rglob("*") if p.is_file()] == []


def test_secret_copy_exempt_suffix_is_case_insensitive_and_modes_kept(tmp_path):
    """review r7 survivors: -iname on the exempt suffix; -xpf (not -xf)."""
    src = tmp_path / "meshforge"
    src.mkdir()
    (src / "token_refresh.SH").write_text("x")
    (src / "noc.yaml").write_text("x")
    (src / "noc.yaml").chmod(0o666)
    (src / "sub").mkdir()
    (src / "sub").chmod(0o2770)
    r = _copy(src, tmp_path / "out")
    assert r.returncode == 0, r.stderr
    out = tmp_path / "out"
    assert (out / "token_refresh.SH").exists()
    assert ((out / "noc.yaml").stat().st_mode & 0o777) == 0o666
    assert ((out / "sub").stat().st_mode & 0o7777) == 0o2770


# ── N3 (Fable r12 residual + 12-02 r1): completeness is in the archive NAME ──
# A gap run (identity unreadable, exit 2) writes <host>-<stamp>-gap.tar.gz.
# Gap archives rotate like any other (bounded — a gap that never clears must
# not grow the store, r1), but the newest COMPLETE archive is always kept,
# by every rotation — not just the gap run's own (r1: a later --rotate
# deleted the last archive holding the identity).

def _gap(d, prefix, stamp):
    p = d / f"{prefix}-{stamp}-gap.tar.gz"
    p.write_bytes(b"x")
    return p


def test_a_gap_that_never_clears_is_bounded_and_keeps_the_complete_one(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    _archive(d, "hostA", "20261001-030500")                   # last COMPLETE
    for day in range(1, 21):
        _gap(d, "hostA", f"202611{day:02d}-030500")
    r = _rotate(d, 2, "hostA")
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in d.iterdir()) == [
        "hostA-20261001-030500.tar.gz",
        "hostA-20261119-030500-gap.tar.gz", "hostA-20261120-030500-gap.tar.gz"]


def test_a_later_rotate_never_deletes_the_last_complete_archive(tmp_path):
    """r1's scenario: keep=2, run 1 complete, runs 2-5 gap, then --rotate."""
    d = tmp_path / "s"
    d.mkdir()
    first = _archive(d, "hostA", STAMPS[0])
    for s_ in STAMPS[1:5]:
        _gap(d, "hostA", s_)
    r = _rotate(d, 2, "hostA")
    assert r.returncode == 0, r.stderr
    assert first.exists()
    assert len(list(d.iterdir())) == 3


def test_a_newer_complete_archive_releases_the_old_one(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    first = _archive(d, "hostA", STAMPS[0])
    for s_ in STAMPS[1:5]:
        _gap(d, "hostA", s_)
    newest = _archive(d, "hostA", STAMPS[5])
    r = _rotate(d, 2, "hostA")
    assert r.returncode == 0, r.stderr
    assert newest.exists() and not first.exists()


def test_a_gap_name_sorts_by_its_stamp(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    for s_ in STAMPS[:4]:
        _archive(d, "hostA", s_)
    newest_gap = _gap(d, "hostA", STAMPS[4])
    r = _rotate(d, 1, "hostA")
    assert r.returncode == 0, r.stderr
    # newest overall (the gap one) + the newest complete; nothing older
    assert sorted(p.name for p in d.iterdir()) == [
        f"hostA-{STAMPS[3]}.tar.gz", newest_gap.name]


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_the_peer_keeps_the_complete_archive_too(tmp_path, shell):
    home = tmp_path / "peer"
    d = home / ".meshforge-fleet-backups" / "hostA"
    d.mkdir(parents=True)
    first = _archive(d, "hostA", STAMPS[0])
    for s_ in STAMPS[1:8]:
        _gap(d, "hostA", s_)
    r = _remote(([".meshforge-fleet-backups/hostA", "2", "hostA"]), home, shell)
    assert r.returncode == 0, r.stderr
    assert first.exists() and len(list(d.iterdir())) == 3


def test_a_gap_push_never_moves_the_peers_latest(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    gap_arch = arch.with_name(arch.name.replace(".tar.gz", "-gap.tar.gz"))
    arch.rename(gap_arch)
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{gap_arch}"\necho "RF=$ROTATE_FAILED"\n', cfg)
    assert r.returncode == 0, r.stderr
    assert "RF=false" in r.stdout
    assert not (peer_dir / "latest.tar.gz").exists()
    names = {p.name for p in peer_dir.iterdir()}
    assert gap_arch.name in names and len(names) == 3   # gap + newest complete + daily


@pytest.mark.parametrize("gap", ["", "meshtasticd-node-identity\n"])
def test_write_archive_names_a_gap_run_and_keeps_latest_off_it(tmp_path, gap):
    """Fable r2: this_run_incomplete -> `false` survived the text pin."""
    (tmp_path / "gap").write_text(gap)
    stage = tmp_path / "stage" / "hostA-20261202-030500"
    stage.mkdir(parents=True)
    (stage / "manifest.json").write_text("{}")
    store = tmp_path / "store" / "hostA"
    store.mkdir(parents=True)
    _archive(store, "hostA", "20261201-030500")
    (store / "latest.tar.gz").symlink_to("hostA-20261201-030500.tar.gz")
    body = ('HOSTNAME_SHORT=hostA\nIDENTITY_GAP_FLAG="$T/gap"\n'
            'p=$(write_archive "$T/stage" hostA-20261202-030500)\necho "P=$p"\n')
    r = _sourced(tmp_path, body)
    assert r.returncode == 0, r.stderr
    want = "hostA-20261202-030500" + ("-gap" if gap else "") + ".tar.gz"
    assert f"P={store / want}" in r.stdout
    assert (store / want).stat().st_mode & 0o777 == 0o600
    latest = (store / "latest.tar.gz").resolve().name
    assert latest == ("hostA-20261201-030500.tar.gz" if gap else want)
    import tarfile
    with tarfile.open(store / want) as t:             # inner dir never suffixed
        assert t.getnames()[0] == "hostA-20261202-030500"


def test_do_local_backup_writes_through_write_archive():
    src = _src()
    body = src[src.index("do_local_backup() {"):src.index("\n}\n\n# ───", src.index("do_local_backup() {"))]
    assert 'archive_path=$(write_archive "$tmpdir" "$archive_name")' in body
    assert "tar -czf" not in body and "latest.tar.gz" not in body


def test_a_failed_tar_fails_write_archive_and_never_moves_latest(tmp_path):
    """Fable r3: inside $(write_archive) set -e is OFF — a failed tar moved
    latest onto the truncated archive at rc 0."""
    (tmp_path / "gap").write_text("")
    stage = tmp_path / "stage" / "hostA-20261202-030500"
    stage.mkdir(parents=True)
    store = tmp_path / "store" / "hostA"
    store.mkdir(parents=True)
    _archive(store, "hostA", "20261201-030500")
    (store / "latest.tar.gz").symlink_to("hostA-20261201-030500.tar.gz")
    body = ('HOSTNAME_SHORT=hostA\nIDENTITY_GAP_FLAG="$T/gap"\n'
            'tar() { printf 12345 > "$2"; return 1; }\n'
            'if p=$(write_archive "$T/stage" hostA-20261202-030500); then echo "RC=0 P=$p"; '
            'else echo "RC=$?"; fi\n')
    r = _sourced(tmp_path, body)
    assert "RC=1" in r.stdout, (r.stdout, r.stderr)
    assert not (store / "hostA-20261202-030500.tar.gz").exists()
    assert (store / "latest.tar.gz").resolve().name == "hostA-20261201-030500.tar.gz"
    assert "FAILED" in r.stderr


def test_do_local_backup_stops_on_a_failed_archive_write():
    src = _src()
    body = src[src.index("do_local_backup() {"):src.index("\n}\n\n# ───", src.index("do_local_backup() {"))]
    assert 'archive_path=$(write_archive "$tmpdir" "$archive_name") || return 1' in body



@pytest.mark.parametrize("fail", ["mkdir", "chmod", "ln"])
def test_every_write_archive_failure_is_rc1_said_and_latest_kept(tmp_path, fail):
    """Fable r4: mkdir/chmod/ln failures returned a bare rc 1 (and the
    mutants that dropped them survived)."""
    (tmp_path / "gap").write_text("")
    stage = tmp_path / "stage" / "hostA-20261202-030500"
    stage.mkdir(parents=True)
    (stage / "m").write_text("x")
    store = tmp_path / "store" / "hostA"
    store.mkdir(parents=True)
    _archive(store, "hostA", "20261201-030500")
    (store / "latest.tar.gz").symlink_to("hostA-20261201-030500.tar.gz")
    body = ('HOSTNAME_SHORT=hostA\nIDENTITY_GAP_FLAG="$T/gap"\n'
            f'{fail}() {{ return 1; }}\n'
            'if p=$(write_archive "$T/stage" hostA-20261202-030500); then echo "RC=0"; '
            'else echo "RC=$?"; fi\n')
    r = _sourced(tmp_path, body)
    assert "RC=1" in r.stdout, (r.stdout, r.stderr)
    assert (store / "latest.tar.gz").resolve().name == "hostA-20261201-030500.tar.gz"
    assert ("FAILED" in r.stderr) or ("could NOT be moved" in r.stderr)
    if fail == "chmod":
        assert not (store / "hostA-20261202-030500.tar.gz").exists()


def test_push_always_says_its_count(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{arch}"\n', cfg)
    assert "push: pushed 1 failed 0" in r.stderr, r.stderr


def test_push_without_a_fleet_config_says_zero(tmp_path):
    arch = tmp_path / "hostA-20261115-030000.tar.gz"
    arch.write_bytes(b"x")
    r = _sourced(tmp_path, PUSH_STUBS + f'do_push "{arch}"\n')
    assert "push: pushed 0 failed 0 (skipped: no fleet config)" in r.stderr, r.stderr


def test_an_empty_memory_dir_cannot_kill_local():
    """Fable r4: `ls *.md | wc -l` under pipefail + set -e ended --local at
    rc 2 with no words on a box whose ~/.claude/memory holds no .md."""
    src = _src()
    assert 'mem_count=$(ls "$claude_dir/memory/"*.md' not in src
    assert "mem_count=$(find \"$claude_dir/memory\" -maxdepth 1 -name '*.md'" in src



# ── Fable r5 ──────────────────────────────────────────────────────────────────

def test_push_stops_on_a_failed_copy_like_local(tmp_path):
    """r5: under --push do_local_backup ran inside $(...) (set -e OFF): a failed
    identity cp was logged as captured, archive COMPLETE, push ran, rc 0."""
    body = ('do_local_backup() { cp "$T/nonexistent" "$T/x"; LAST_ARCHIVE="$T/a.tar.gz"; echo "$T/a.tar.gz"; }\n'
            'do_push() { echo "PUSH-RAN" >&2; }\n'
            'fleet_backup_main --push --quiet\n')
    r = _sourced(tmp_path, body)
    assert r.returncode != 0
    assert "PUSH-RAN" not in r.stderr


def test_push_hands_the_archive_over_without_a_subshell():
    src = _src()
    assert "archive_path=$(do_local_backup)" not in src
    assert 'do_push "$LAST_ARCHIVE"' in src


SSH_DOWN = 'ssh() { return 255; }\n'


def test_an_unreachable_peer_is_failed_not_pushed_and_exits_4(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    body = (PUSH_STUBS + SSH_DOWN + 'IDENTITY_GAP_FLAG="$T/gap"; : > "$T/gap"\n'
            f'do_push "{arch}"\nset +e; fleet_backup_exit_status; echo "RC=$?"\n')
    r = _sourced(tmp_path, body, cfg)
    assert "push: pushed 0 failed 1" in r.stderr, r.stderr
    assert "RC=4" in r.stdout and "PUSH INCOMPLETE" in r.stderr


def test_a_missing_ssh_key_with_a_fleet_config_exits_4(tmp_path):
    _, arch, cfg = _peer_setup(tmp_path)
    (tmp_path / "key").unlink()
    body = (PUSH_STUBS + 'IDENTITY_GAP_FLAG="$T/gap"; : > "$T/gap"\n'
            f'do_push "{arch}"\nset +e; fleet_backup_exit_status; echo "RC=$?"\n')
    r = _sourced(tmp_path, body, cfg)
    assert "skipped: no ssh key" in r.stderr and "RC=4" in r.stdout


def test_no_fleet_config_is_local_only_by_design_exit_0(tmp_path):
    arch = tmp_path / "hostA-20261115-030000.tar.gz"
    arch.write_bytes(b"x")
    body = (PUSH_STUBS + 'IDENTITY_GAP_FLAG="$T/gap"; : > "$T/gap"\n'
            f'do_push "{arch}"\nset +e; fleet_backup_exit_status; echo "RC=$?"\n')
    r = _sourced(tmp_path, body)
    assert "RC=0" in r.stdout, r.stderr


def test_the_push_summary_survives_quiet(tmp_path):
    peer_dir, arch, cfg = _peer_setup(tmp_path)
    r = _sourced(tmp_path, PUSH_STUBS + f'QUIET=true\ndo_push "{arch}"\n', cfg)
    assert "push: pushed 1 failed 0" in r.stderr, r.stderr


@pytest.mark.parametrize("pn,rf,gap,rc", [("true", "false", "", 4), ("true", "true", "", 4),
                                          ("true", "false", "x", 2)])
def test_exit_precedence_gap_then_push_then_rotation(tmp_path, pn, rf, gap, rc):
    body = (f'PUSH_NONE={pn}\nROTATE_FAILED={rf}\nIDENTITY_GAP_FLAG="$T/gap"\n'
            f'printf "{gap}" > "$T/gap"\nset +e; fleet_backup_exit_status; echo "RC=$?"\n')
    r = _sourced(tmp_path, body)
    assert f"RC={rc}" in r.stdout, r.stderr
    assert "PUSH INCOMPLETE" in r.stderr
