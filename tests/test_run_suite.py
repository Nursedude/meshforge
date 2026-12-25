"""run_suite.sh — the ONE way to run the full suite on a box (2026-12-14).

Born from one session (12-14) where the suite runner broke flow four ways:
/tmp (a 3 GB tmpfs = RAM) hit 99% — pytest's default retention keeps 3 run
dirs and a full run leaves ~1.1 GB; a SIGINT'd / OOM-killed run strands its
dir because pytest cleans at atexit; two runs were VOIDED by tree edits made
mid-run and only caught by hand; one was OOM-killed under a 3G cap.

The launcher owns the run's lifecycle, not pytest:
- one private TMPDIR per run, removed by the UNIT's ExecStopPost (runs on
  success, failure, SIGINT, OOM kill) — and by the inner trap first;
- one suite at a time (refuses while another mf-suite-* unit is active);
- the tree is fingerprinted at start and end: a change = VOID, never a
  verdict about a tree nobody committed;
- the verdict comes from mf_pytest_checked (pytest's exit code flaps here).

These tests run the INNER mode and the clean helper directly against a tiny
scratch git repo, and the OUTER mode against PATH shims for systemctl /
systemd-run. No unit is started.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
RUN_SUITE = REPO / "scripts" / "run_suite.sh"
CLEAN = REPO / "scripts" / "lib" / "suite_tmp_clean.py"
VERDICT_SH = REPO / "scripts" / "pytest_verdict.sh"


def _git(repo: Path, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, timeout=30)


def _fake_repo(tmp_path: Path, test_body: str) -> Path:
    r = tmp_path / "repo"
    (r / "tests").mkdir(parents=True)
    (r / "tests" / "test_x.py").write_text(test_body)
    (r / "tracked.txt").write_text("a\n")
    (r / ".gitignore").write_text("__pycache__/\n")
    _git(r, "init", "-q")
    _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    return r


def _inner(tmp_path, repo: Path, run_id="t1", extra_env=None):
    state = tmp_path / "state"
    base = tmp_path / "tmpbase"
    base.mkdir(exist_ok=True)
    # Pin the OOM counter: the real one is the TEST RUNNER's cgroup here, and
    # an unrelated OOM in it mid-test would flip these verdicts.
    mev = tmp_path / "memory.events"
    if not mev.exists():
        mev.write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n")
    env = {**os.environ, "MF_SUITE_STATE": str(state), "MF_SUITE_TMP_BASE": str(base),
           "MF_REPO_ROOT": str(repo), "MF_PYTEST_VERDICT_SH": str(VERDICT_SH),
           "MF_SUITE_MEMEVENTS": str(mev), **(extra_env or {})}
    r = subprocess.run(["bash", str(RUN_SUITE), "--inner", run_id, "tests", "-q",
                        "-p", "no:cacheprovider"],
                       cwd=str(repo), env=env, capture_output=True, text=True, timeout=120)
    vfile = state / run_id / "verdict"
    return r, (vfile.read_text().strip() if vfile.exists() else ""), base


PASSING = ("import os\n"
           "def test_tmp(tmp_path):\n"
           "    (tmp_path / 'f').write_bytes(b'x' * 1000)\n"
           "    open(os.environ['WHERE'], 'w').write(str(tmp_path))\n")


def test_a_passing_run_says_pass_and_leaves_no_tmp(tmp_path, monkeypatch):
    where = tmp_path / "where"
    monkeypatch.setenv("WHERE", str(where))
    repo = _fake_repo(tmp_path, PASSING)
    r, verdict, base = _inner(tmp_path, repo)
    assert r.returncode == 0, r.stderr + r.stdout
    assert verdict.startswith("PASS"), verdict
    # tmp_path lived under THIS run's private dir, and that dir is gone
    assert where.read_text().startswith(str(base / "mf-suite-t1"))
    assert not (base / "mf-suite-t1").exists()


def test_a_failing_run_says_fail(tmp_path):
    repo = _fake_repo(tmp_path, "def test_no():\n    assert False\n")
    r, verdict, base = _inner(tmp_path, repo)
    assert r.returncode == 1, r.stderr
    assert verdict.startswith("FAIL"), verdict
    assert not (base / "mf-suite-t1").exists()


def test_a_tree_change_mid_run_is_void_never_a_verdict(tmp_path):
    body = ("from pathlib import Path\n"
            "def test_edit():\n"
            "    p = Path(__file__).resolve().parent.parent / 'tracked.txt'\n"
            "    p.write_text('edited mid-run\\n')\n")
    repo = _fake_repo(tmp_path, body)
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 5, r.stderr
    assert verdict.startswith("VOID"), verdict


def test_an_untracked_file_appearing_mid_run_is_void(tmp_path):
    body = ("from pathlib import Path\n"
            "def test_new():\n"
            "    (Path(__file__).resolve().parent / 'test_new_file.py').write_text('')\n")
    repo = _fake_repo(tmp_path, body)
    r, verdict, _ = _inner(tmp_path, repo)
    assert verdict.startswith("VOID"), verdict


def test_an_untracked_file_whose_bytes_change_mid_run_is_void(tmp_path):
    body = ("from pathlib import Path\n"
            "def test_touch():\n"
            "    (Path(__file__).resolve().parent.parent / 'scratch.txt').write_text('after')\n")
    repo = _fake_repo(tmp_path, body)
    (repo / "scratch.txt").write_text("before")  # untracked before the run
    r, verdict, _ = _inner(tmp_path, repo)
    assert verdict.startswith("VOID"), verdict


def test_the_log_is_kept_with_the_verdict(tmp_path, monkeypatch):
    monkeypatch.setenv("WHERE", str(tmp_path / "where"))
    repo = _fake_repo(tmp_path, PASSING)
    _inner(tmp_path, repo)
    log = tmp_path / "state" / "t1" / "log"
    assert log.exists() and "passed" in log.read_text()


# ── the clean helper (ExecStopPost) ─────────────────────────────────────────

def _clean(path: str, base: Path):
    return subprocess.run([sys.executable, "-I", str(CLEAN), path],
                          env={**os.environ, "MF_SUITE_TMP_BASE": str(base)},
                          capture_output=True, text=True, timeout=30)


def test_clean_removes_a_run_dir(tmp_path):
    d = tmp_path / "mf-suite-abc123"
    (d / "pytest-of-x" / "pytest-1").mkdir(parents=True)
    (d / "pytest-of-x" / "pytest-1" / "f").write_text("x")
    (d / "pytest-of-x" / "pytest-1" / "ro").mkdir()
    (d / "pytest-of-x" / "pytest-1" / "ro" / "g").write_text("y")
    (d / "pytest-of-x" / "pytest-1" / "ro").chmod(0o500)
    r = _clean(str(d), tmp_path)
    assert r.returncode == 0, r.stderr
    assert not d.exists()


@pytest.mark.parametrize("bad", ["/", "{base}", "{base}/other", "{base}/mf-suite-",
                                 "{base}/mf-suite-a/../x", "{base}/mf-suite-a b",
                                 "relative/mf-suite-a"])
def test_clean_refuses_anything_but_a_run_dir(tmp_path, bad):
    victim = tmp_path / "other"
    victim.mkdir()
    (victim / "keep").write_text("k")
    r = _clean(bad.format(base=tmp_path), tmp_path)
    assert r.returncode == 2, (bad, r.stderr)
    assert (victim / "keep").exists()


def test_clean_never_follows_a_symlinked_run_dir(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("k")
    (tmp_path / "mf-suite-lnk").symlink_to(victim)
    r = _clean(str(tmp_path / "mf-suite-lnk"), tmp_path)
    assert r.returncode == 2
    assert (victim / "keep").exists()


def test_clean_refuses_a_run_named_dir_outside_the_base(tmp_path):
    elsewhere = tmp_path / "sub" / "mf-suite-abc"
    elsewhere.mkdir(parents=True)
    (elsewhere / "keep").write_text("k")
    r = _clean(str(elsewhere), tmp_path)
    assert r.returncode == 2
    assert (elsewhere / "keep").exists()


@pytest.mark.parametrize("where", ["sub", "top"])
def test_clean_removes_mode_zero_dirs(tmp_path, where):
    # r1 #1: a retry hook crashed on a mode-0 dir (Py 3.13) -> run stranded.
    d = tmp_path / "mf-suite-m0"
    (d / "a" / "b").mkdir(parents=True)
    (d / "a" / "b" / "f").write_text("x")
    if where == "sub":
        (d / "a").chmod(0)
    else:
        (d / "a").chmod(0)
        d.chmod(0)
    r = _clean(str(d), tmp_path)
    assert r.returncode == 0, r.stderr
    assert not d.exists()


def test_clean_never_chmods_through_a_link(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    victim.chmod(0o555)
    d = tmp_path / "mf-suite-lk"
    d.mkdir()
    (d / "link").symlink_to(victim)
    r = _clean(str(d), tmp_path)
    assert r.returncode == 0, r.stderr
    assert oct(victim.stat().st_mode & 0o777) == "0o555"
    victim.chmod(0o755)


def test_clean_refuses_a_name_with_a_trailing_newline(tmp_path):
    d = tmp_path / "mf-suite-c4\n"
    d.mkdir()
    r = _clean(str(d), tmp_path)
    assert r.returncode == 2 and d.exists()


def test_clean_of_an_absent_dir_is_ok(tmp_path):
    assert _clean(str(tmp_path / "mf-suite-gone"), tmp_path).returncode == 0


# ── the outer launcher (shims, no unit started) ─────────────────────────────

def _shims(tmp_path, active: bool, systemctl_rc: int = 0) -> Path:
    """systemctl lists (or not) a running suite unit; systemd-run records its
    argv and plays the unit: marks it started and, if VERDICT is set, writes
    that verdict for the run id it was given."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    rec = tmp_path / "systemd-run.args"
    (d / "systemctl").write_text(
        "#!/bin/sh\n"
        'case "$*" in *ActiveState*) echo inactive; exit 0 ;; esac\n'
        + ("echo 'mf-suite-old.service loaded active running x'\n" if active else "") +
        f"exit {systemctl_rc}\n")
    (d / "systemd-run").write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > "{rec}"\n'
        'while [ $# -gt 0 ]; do [ "$1" = --inner ] && { id="$2"; break; }; shift; done\n'
        'mkdir -p "$MF_SUITE_STATE/$id" && : > "$MF_SUITE_STATE/$id/started"\n'
        '[ -n "${VERDICT:-}" ] && echo "$VERDICT" > "$MF_SUITE_STATE/$id/verdict"\n'
        'exit "${SDRUN_RC:-0}"\n')
    if not (d / "df").exists():
        # Pinned: the launcher picks its temp dir by free space, and a full
        # suite uses up the real /tmp while these tests run (2026-12-24).
        (d / "df").write_text("#!/bin/sh\necho header\necho 'x 1 1 9000 1% /'\n")
    for f in d.iterdir():
        f.chmod(0o755)
    return d


def _outer(tmp_path, active=False, *args, systemctl_rc=0, extra_env=None):
    shims = _shims(tmp_path, active, systemctl_rc)
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
           "MF_SUITE_STATE": str(tmp_path / "state"),
           # a real suite elsewhere on the box must not flip these tests
           "MF_SUITE_OTHER_SCAN": "0", **(extra_env or {})}
    for seam in ("MF_SUITE_TMP_BASE", "MF_SUITE_TMP_DISK", "MF_SUITE_TMP_NEED_MB"):
        env.pop(seam, None)          # the caller's own run may set them
    return subprocess.run(["bash", str(RUN_SUITE), *args], env=env, cwd=str(REPO),
                          capture_output=True, text=True, timeout=90)


def test_outer_refuses_while_another_suite_runs(tmp_path):
    r = _outer(tmp_path, True)
    assert r.returncode == 3
    assert "mf-suite-old" in r.stderr
    assert not (tmp_path / "systemd-run.args").exists()


def test_outer_refuses_when_it_cannot_list_units(tmp_path):
    # r1 nit: a systemctl error launched anyway (fail-open gate).
    r = _outer(tmp_path, False, systemctl_rc=1)
    assert r.returncode == 3
    assert not (tmp_path / "systemd-run.args").exists()


def test_outer_refuses_while_the_run_lock_is_held(tmp_path):
    # r1 #4: two launches raced past the unit check; the run lock closes it.
    import fcntl
    state = tmp_path / "state"
    state.mkdir()
    fh = open(state / ".run.lock", "w")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r = _outer(tmp_path, False)
    finally:
        fh.close()
    assert r.returncode == 3 and "run.lock" in r.stderr
    assert not (tmp_path / "systemd-run.args").exists()


def test_outer_refuses_while_a_suite_runs_outside_the_launcher(tmp_path):
    # r1 #4: honest_status's own full suite was invisible to the unit check.
    # a REAL process whose argv parses as a full-suite pytest (bash posing as
    # `pytest -c <cfg> tests/`): the scan judges argv fields, not text, so a
    # `python -c … -m pytest` stand-in no longer counts.
    fake = subprocess.Popen(["pytest", "-c", "sleep 60; true", "tests/"],
                            executable="/bin/bash", cwd=str(REPO))
    try:
        r = _outer(tmp_path, False, extra_env={"MF_SUITE_OTHER_SCAN": "1"})
    finally:
        fake.kill()
        fake.wait(timeout=10)
    assert r.returncode == 3 and str(fake.pid) in r.stderr
    assert not (tmp_path / "systemd-run.args").exists()


def test_outer_launches_a_unit_that_owns_its_cleanup(tmp_path):
    r = _outer(tmp_path, False)
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "systemd-run.args").read_text().splitlines()
    joined = "\n".join(args)
    assert "--user" in args and "--collect" in args
    assert "KillSignal=SIGINT" in joined
    assert "MemoryMax=" in joined and "RuntimeMaxSec=" in joined
    run_id = args[args.index("--inner") + 1]
    stoppost = [a for a in args if a.startswith("ExecStopPost=")]
    assert stoppost and "suite_tmp_clean.py" in stoppost[0]
    # the cleanup targets THIS run's dir, under the base the unit is told
    assert stoppost[0].endswith(f"/tmp/mf-suite-{run_id}"), stoppost
    assert "MF_SUITE_TMP_BASE=/tmp" in args


def _df(tmp_path, mb):
    """A df that answers per path; a path not in ``mb`` cannot be measured."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    cases = "".join(f'  {p}) echo "x 1 1 {n} 1% /" ;;\n' for p, n in mb.items())
    (d / "df").write_text('#!/bin/sh\nfor p; do :; done\necho header\ncase "$p" in\n'
                          + cases + '  *) exit 1 ;;\nesac\n')
    (d / "df").chmod(0o755)


def _space(tmp_path, ram, disk):
    mb = {}
    if ram is not None:
        mb["/tmp"] = ram
    if disk is not None:
        mb["/var/tmp"] = disk
    _df(tmp_path, mb)
    r = _outer(tmp_path, False)
    rec = tmp_path / "systemd-run.args"
    return r, rec.read_text().splitlines() if rec.exists() else None


def test_enough_ram_disk_space_stays_there_and_says_nothing(tmp_path):
    r, args = _space(tmp_path, 1500, 9000)
    assert r.returncode == 0 and "MF_SUITE_TMP_BASE=/tmp" in args
    assert "free" not in r.stderr


@pytest.mark.parametrize("ram", [1499, 0, None])
def test_too_little_or_unmeasurable_space_moves_the_run_to_disk(tmp_path, ram):
    # 2026-12-24: /tmp filled at 94 % of the suite, 559 false failures.
    r, args = _space(tmp_path, ram, 9000)
    assert r.returncode == 0, r.stderr
    assert "MF_SUITE_TMP_BASE=/var/tmp" in args
    stop = [a for a in args if a.startswith("ExecStopPost=")][0]
    assert f"/var/tmp/mf-suite-{args[args.index('--inner') + 1]}" in stop
    assert "/var/tmp" in r.stderr and ("unreadable" in r.stderr) == (ram is None)


@pytest.mark.parametrize("disk", [1499, None])
def test_no_room_anywhere_refuses_before_starting(tmp_path, disk):
    r, args = _space(tmp_path, 10, disk)
    assert r.returncode == 3 and args is None
    assert "REFUSED" in r.stderr and "not enough temp space" in r.stderr


@pytest.mark.parametrize("verdict,rc", [("PASS 1 passed", 0), ("FAIL 1 failed", 1),
                                        ("VOID tree changed", 5), ("UNKNOWN why", 2)])
def test_wait_maps_the_verdict_to_the_exit_code(tmp_path, verdict, rc):
    # r1 #3: UNKNOWN->0 and VOID->0 mutations stayed green.
    r = _outer(tmp_path, False, "--wait", extra_env={"VERDICT": verdict})
    assert r.returncode == rc, (verdict, r.stdout, r.stderr)
    assert verdict in r.stdout


def test_wait_without_a_verdict_is_unknown(tmp_path):
    r = _outer(tmp_path, False, "--wait", extra_env={"SDRUN_RC": "1"})
    assert r.returncode == 2 and "UNKNOWN" in r.stdout


def test_a_failed_launch_is_not_a_run(tmp_path):
    r = _outer(tmp_path, False, extra_env={"SDRUN_RC": "1"})
    assert r.returncode == 2 and "no run" in r.stderr


# ── round-1 folds: inner mode ───────────────────────────────────────────────

def test_a_tree_git_cannot_read_is_unknown_never_pass(tmp_path, monkeypatch):
    # r1 #2: both fingerprints hashed the same empty input -> edited tree PASS.
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    shim = tmp_path / "gitbin"
    shim.mkdir()
    (shim / "git").write_text("#!/bin/sh\nexit 128\n")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    r, verdict, base = _inner(tmp_path, repo)
    assert r.returncode == 2
    assert verdict.startswith("UNKNOWN") and "fingerprint" in verdict and "not run" in verdict
    assert not (base / "mf-suite-t1").exists()


def test_an_interrupted_run_is_unknown_never_fail(tmp_path):
    # r1 #5: SIGINT (the documented stop) read as FAIL.
    body = ("import os, signal\n"
            "def test_interrupt():\n"
            "    os.kill(os.getppid(), signal.SIGINT)\n"
            "    raise KeyboardInterrupt\n")
    repo = _fake_repo(tmp_path, body)
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 2, (r.stderr, verdict)
    assert verdict.startswith("UNKNOWN") and "interrupted" in verdict


def test_inner_refuses_a_path_shaped_run_id(tmp_path):
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    r, verdict, _ = _inner(tmp_path, repo, run_id="../../escape")
    assert r.returncode == 2
    assert not (tmp_path / "escape").exists() and not (tmp_path.parent / "escape").exists()


def test_inner_refuses_while_another_run_holds_the_lock(tmp_path):
    import fcntl
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    state = tmp_path / "state"
    state.mkdir()
    fh = open(state / ".run.lock", "w")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r, verdict, _ = _inner(tmp_path, repo)
    finally:
        fh.close()
    assert r.returncode == 3 and verdict.startswith("UNKNOWN refused")


def test_inner_never_reuses_an_existing_run_dir(tmp_path):
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    base = tmp_path / "tmpbase"
    (base / "mf-suite-t1").mkdir(parents=True)
    (base / "mf-suite-t1" / "planted").write_text("x")
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 2 and "FRESH" in verdict


def test_retention_is_one_run():
    text = (REPO / "pyproject.toml").read_text()
    assert "tmp_path_retention_count = 1" in text


# ── 2026-12-14: honest_status + calibration_reverify launch through here ────

def test_wait_names_the_log_on_stderr_in_the_format_consumers_parse(tmp_path):
    # honest_status.sh parses `run_suite: id=<id>  ...  log: <path>` to keep a
    # failing run's log (sed 's/^run_suite: id=.*  log: //'). One producer,
    # one consumer — the format is pinned here (honest_failure_modes #5).
    r = _outer(tmp_path, False, "--wait", extra_env={"VERDICT": "PASS 1 passed"})
    lines = [ln for ln in r.stderr.splitlines() if ln.startswith("run_suite: id=")]
    assert len(lines) == 1, r.stderr
    run_id = lines[0].split("id=", 1)[1].split()[0]
    assert lines[0].endswith(f"  log: {tmp_path / 'state' / run_id / 'log'}"), lines[0]


def test_the_callers_interpreter_is_forwarded_into_the_unit(tmp_path):
    # honest_status tests the consumer-of-record venv python; a transient unit
    # does not inherit the caller's env, so an unforwarded MF_PYTEST_PY would
    # silently run the suite on system python3.
    r = _outer(tmp_path, False, extra_env={"MF_PYTEST_PY": sys.executable})
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "systemd-run.args").read_text().splitlines()
    assert f"MF_PYTEST_PY={sys.executable}" in args


def test_a_bare_interpreter_name_is_resolved_on_the_callers_path(tmp_path):
    # review 12-14: a bare `python3` resolved on the USER MANAGER's PATH, not
    # the caller's — two interpreters for one job.
    r = _outer(tmp_path, False, extra_env={"MF_PYTEST_PY": "python3"})
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "systemd-run.args").read_text().splitlines()
    want = subprocess.run(["bash", "-c", "command -v python3"], capture_output=True,
                          text=True, timeout=10).stdout.strip()
    assert f"MF_PYTEST_PY={want}" in args and want.startswith("/")


def test_an_unresolvable_interpreter_refuses_the_launch(tmp_path):
    r = _outer(tmp_path, False, extra_env={"MF_PYTEST_PY": "/nonexistent/python"})
    assert r.returncode == 3 and "MF_PYTEST_PY" in r.stderr
    assert not (tmp_path / "systemd-run.args").exists()


def test_a_collection_error_is_fail_not_interrupted(tmp_path):
    # review 12-14 (reproduced): "!!! Interrupted: 1 error during collection"
    # matched the interrupt grep — a broken import read UNKNOWN, not FAIL.
    repo = _fake_repo(tmp_path, "import nonexistent_mod_xyz_12_14\n")
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 1 and verdict.startswith("FAIL"), (r.stderr, verdict)


def test_a_signalled_launcher_stops_the_unit_not_just_the_wait(tmp_path):
    # review 12-14 (reproduced by analogue): Ctrl-C ended `systemd-run --wait`
    # but the unit ran on (up to RuntimeMaxSec) and REFUSED every later launch.
    import signal
    import time
    shims = _shims(tmp_path, False)
    (shims / "systemctl").write_text(
        "#!/bin/sh\n"
        f'[ "$2" = kill ] && echo "$*" >> "{tmp_path}/killed"\n'
        "exit 0\n")
    (shims / "systemd-run").write_text(
        "#!/bin/bash\n"
        f': > "{tmp_path}/sdrun-started"\n'
        "exec sleep 30\n")
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
           "MF_SUITE_STATE": str(tmp_path / "state"), "MF_SUITE_OTHER_SCAN": "0"}
    p = subprocess.Popen(["bash", str(RUN_SUITE), "--wait"], env=env, cwd=str(REPO),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            if (tmp_path / "sdrun-started").exists():
                break
            time.sleep(0.1)
        assert (tmp_path / "sdrun-started").exists()
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)          # the pid alone, as honest_status's trap does
        out, err = p.communicate(timeout=15)
        assert time.monotonic() - t0 < 10, "the trap waited for the run to end"
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate(timeout=10)
    assert p.returncode == 2, (out, err)
    assert out.startswith("UNKNOWN interrupted"), out
    killed = (tmp_path / "killed").read_text()
    assert "kill -s INT mf-suite-" in killed, killed


def test_a_cron_env_without_xdg_runtime_dir_still_reaches_the_user_bus(tmp_path):
    # cron has no XDG_RUNTIME_DIR; `systemctl --user` then exits 1 (measured
    # 12-14) and every 04:45 calibration_reverify launch would be REFUSED.
    shims = _shims(tmp_path, False)
    (shims / "systemctl").write_text(
        "#!/bin/sh\n"
        f'echo "${{XDG_RUNTIME_DIR:-UNSET}}" > "{tmp_path}/xdg"\n'
        '[ -n "$XDG_RUNTIME_DIR" ] || exit 1\n')
    env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
    env.update(PATH=f"{shims}{os.pathsep}{os.environ['PATH']}",
               MF_SUITE_STATE=str(tmp_path / "state"), MF_SUITE_OTHER_SCAN="0")
    r = subprocess.run(["bash", str(RUN_SUITE)], env=env, cwd=str(REPO),
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "xdg").read_text().strip() == f"/run/user/{os.getuid()}"


def test_inner_judges_with_the_harness_classifier_not_the_trees(tmp_path):
    # MF_REPO_ROOT may be a fake/old tree with no scripts/pytest_verdict.sh;
    # without the seam the run must still be classified (sibling default),
    # not read UNKNOWN "classifier missing".
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    state, base = tmp_path / "state", tmp_path / "tmpbase"
    base.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "MF_PYTEST_VERDICT_SH"}
    env.update(MF_SUITE_STATE=str(state), MF_SUITE_TMP_BASE=str(base),
               MF_REPO_ROOT=str(repo))
    r = subprocess.run(["bash", str(RUN_SUITE), "--inner", "cls", "tests", "-q",
                        "-p", "no:cacheprovider"], cwd=str(repo), env=env,
                       capture_output=True, text=True, timeout=120)
    verdict = (state / "cls" / "verdict").read_text()
    assert r.returncode == 0 and verdict.startswith("PASS"), (r.stderr, verdict)


def test_the_proc_scan_prints_no_noise_for_a_vanishing_process(tmp_path):
    # 12-14: `tr ... <"$p/cmdline" 2>/dev/null` — the < opens BEFORE stderr is
    # redirected, so a process exiting mid-scan printed "No such file".
    src = RUN_SUITE.read_text()
    assert "2>/dev/null <\"$p/cmdline\"" in src
    assert "<\"$p/cmdline\" 2>/dev/null" not in src


# ── fold 2 (Fable re-review 12-14) ───────────────────────────────────────────

def test_a_signal_killed_pytest_is_unknown_never_fail(tmp_path):
    # An OOM kill under the unit's MemoryMax arrives as SIGKILL; the classifier
    # reads "crashed, nonzero" as FAIL and calibration_reverify would mint
    # `broke` from a run that observed nothing about the code.
    repo = _fake_repo(tmp_path, "import os, signal\n"
                                "def test_die():\n"
                                "    os.kill(os.getpid(), signal.SIGKILL)\n")
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 2, (r.stderr, verdict)
    assert verdict.startswith("UNKNOWN pytest killed by signal 9 from outside"), verdict


def _signal_run(tmp_path, sig, kill_rc=0):
    import signal  # noqa: F401
    import time
    shims = _shims(tmp_path, False)
    (shims / "systemctl").write_text(
        "#!/bin/sh\n"
        f'[ "$2" = kill ] && {{ echo "$*" >> "{tmp_path}/killed"; exit {kill_rc}; }}\n'
        "exit 0\n")
    (shims / "systemd-run").write_text(
        "#!/bin/bash\n"
        f': > "{tmp_path}/sdrun-started"\n'
        "exec sleep 30\n")
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
           "MF_SUITE_STATE": str(tmp_path / "state"), "MF_SUITE_OTHER_SCAN": "0"}
    p = subprocess.Popen(["bash", str(RUN_SUITE), "--wait"], env=env, cwd=str(REPO),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            if (tmp_path / "sdrun-started").exists():
                break
            time.sleep(0.1)
        p.send_signal(sig)
        out, err = p.communicate(timeout=15)
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate(timeout=10)
    return p.returncode, out, err


def test_a_hangup_stops_the_unit_too(tmp_path):
    # an ssh drop mid-run must not orphan the unit
    import signal
    rc, out, err = _signal_run(tmp_path, signal.SIGHUP)
    assert rc == 2, (out, err)
    assert "kill -s INT mf-suite-" in (tmp_path / "killed").read_text()


def test_an_unconfirmed_stop_is_not_claimed(tmp_path):
    import signal
    rc, out, err = _signal_run(tmp_path, signal.SIGTERM, kill_rc=1)
    assert rc == 2, (out, err)
    assert "NOT confirmed" in out and "SIGINT sent" not in out, out


def test_a_failed_systemd_run_with_a_live_unit_does_not_say_no_run(tmp_path):
    shims = _shims(tmp_path, False)
    (shims / "systemctl").write_text(
        "#!/bin/sh\n"
        'case "$*" in *ActiveState*) echo active ;; esac\n'
        "exit 0\n")
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
           "MF_SUITE_STATE": str(tmp_path / "state"), "MF_SUITE_OTHER_SCAN": "0",
           "SDRUN_RC": "137"}
    # the _shims systemd-run writes no verdict without VERDICT set
    r = subprocess.run(["bash", str(RUN_SUITE), "--wait"], env=env, cwd=str(REPO),
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 2
    assert "NOT stopped" in r.stderr and "no run" not in r.stderr, r.stderr


# ── fold 3: ONE seam decides "stopped from outside" (Fable round 3) ─────────

def test_a_segfault_in_the_code_under_test_is_fail(tmp_path):
    # SEGV/ABRT are the code failing, not an outside stop — they must not
    # leave a persistently crashing HEAD "open" forever.
    repo = _fake_repo(tmp_path, "import os, signal\n"
                                "def test_crash():\n"
                                "    os.kill(os.getpid(), signal.SIGSEGV)\n")
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 1 and verdict.startswith("FAIL"), (r.stderr, verdict)


def _oom_body(tmp_path, then):
    mev = tmp_path / "memory.events"
    mev.write_text("oom 0\noom_kill 0\n")
    return ("import os, signal\n"
            "def test_oom():\n"
            f"    open({str(mev)!r}, 'w').write('oom 1\\noom_kill 1\\n')\n"
            f"    {then}\n")


def test_an_oom_kill_during_the_run_is_unknown_even_beside_a_fail(tmp_path):
    # a killed worker/subprocess: pytest itself finishes and prints FAIL
    repo = _fake_repo(tmp_path, _oom_body(tmp_path, "assert False"))
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 2, (r.stderr, verdict)
    assert verdict.startswith("UNKNOWN OOM-killed"), verdict
    assert "oom_kill 0→1" in verdict


def test_an_oom_kill_is_named_even_when_the_stop_also_interrupted(tmp_path):
    # OOMPolicy=stop SIGINTs the rest of the unit — the OOM, not "interrupted",
    # is the cause (round 3, reproduced in a 100M unit).
    repo = _fake_repo(tmp_path, _oom_body(tmp_path, "raise KeyboardInterrupt"))
    r, verdict, _ = _inner(tmp_path, repo)
    assert r.returncode == 2 and verdict.startswith("UNKNOWN OOM-killed"), verdict


def test_an_unreadable_oom_counter_does_not_invent_an_oom(tmp_path):
    repo = _fake_repo(tmp_path, "def test_ok():\n    pass\n")
    r, verdict, _ = _inner(tmp_path, repo,
                           extra_env={"MF_SUITE_MEMEVENTS": str(tmp_path / "absent")})
    assert r.returncode == 0 and verdict.startswith("PASS"), verdict


def test_an_unobservable_unit_state_is_not_reported_as_no_run(tmp_path):
    shims = _shims(tmp_path, False)
    (shims / "systemctl").write_text(
        "#!/bin/sh\n"
        'case "$*" in *ActiveState*) exit 1 ;; esac\n'
        "exit 0\n")
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
           "MF_SUITE_STATE": str(tmp_path / "state"), "MF_SUITE_OTHER_SCAN": "0",
           "SDRUN_RC": "1"}
    r = subprocess.run(["bash", str(RUN_SUITE), "--wait"], env=env, cwd=str(REPO),
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 2
    assert "UNOBSERVABLE" in r.stderr and "no run" not in r.stderr, r.stderr


# ── the /proc scan matches a REAL pytest, never a mention (12-14 10:51) ─────

def _fake_proc(tmp_path, argvs, cwd=None):
    root = tmp_path / "proc"
    for i, argv in enumerate(argvs, start=900001):
        (root / str(i)).mkdir(parents=True)
        (root / str(i) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        if cwd is not None:
            os.symlink(cwd, root / str(i) / "cwd")
    return root


def _scan(tmp_path, argv, cwd=None):
    env = {"MF_SUITE_OTHER_SCAN": "1", "MF_SUITE_PROC": str(_fake_proc(tmp_path, [argv], cwd))}
    env.pop("MF_REPO_ROOT", None)
    return _outer(tmp_path, False, extra_env=env)


R = str(REPO)
NOT_A_SUITE = [
    # the 12-14 10:51 false refusal: an observer shell's COMMAND TEXT
    ["bash", "-c", "pgrep -af 'pytest' | grep -v mf-suite | grep tests | head -3"],
    ["grep", "-rn", "pytest tests/", "docs/"],
    ["vim", "tests/", "pytest"],
    # r1 of this fix: a `-m pytest` pair in a program that is not python
    ["git", "commit", "-m", "pytest", "tests/"],
    ["grep", "-m", "pytest", "tests"],
    ["bash", "x.sh", "-m", "pytest", "tests/"],
    # python running something else
    ["python3", "-c", "import time", "-m", "pytest", "tests/"],
    ["python3", "-m", "pip", "install", "pytest", "tests/"],
    # pytest, but not the full suite
    ["python3", "-m", "pytest", "tests/test_one.py", "-q"],
    ["python3", "-m", "pytest", "-k", "tests", "tests/test_one.py"],
    ["pytest", "--ignore", "tests", "other/"],
    ["pytest", f"{R}/tests/test_one.py"],
]
A_SUITE = [
    ["/opt/meshforge/venv/bin/python", "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider"],
    ["python3", "-m", "pytest", "--color=no", "tests", "-q"],
    ["python", "-m", "pytest", "tests/", "-v"],                  # ci.yml
    ["python3", "-I", "-m", "pytest", "tests/"],
    ["python3", "-mpytest", "tests/"],
    ["python3", "-u", "/usr/bin/pytest", "tests/"],
    ["/usr/bin/python3", "/usr/bin/pytest", f"{R}/tests"],
    ["pytest", f"{R}/tests/", "-x"],
    ["py.test-3", "tests/"],
    ["pytest", "tests//"],
    ["pytest", "./tests/"],
    ["pytest", f"{R}/./tests"],
    ["python3", "-m", "pytest", "-q"],                           # testpaths = ["tests"]
]


@pytest.mark.parametrize("argv", NOT_A_SUITE, ids=lambda a: " ".join(a)[:60])
def test_the_scan_ignores_what_is_not_a_full_suite_pytest(tmp_path, argv):
    r = _scan(tmp_path, argv, cwd=R)
    assert r.returncode == 0, (argv, r.stderr)


@pytest.mark.parametrize("argv", A_SUITE, ids=lambda a: " ".join(a)[:60])
def test_the_scan_refuses_a_real_full_suite_pytest(tmp_path, argv):
    r = _scan(tmp_path, argv, cwd=R)
    assert r.returncode == 3 and "900001" in r.stderr, (argv, r.stderr)
    assert not (tmp_path / "systemd-run.args").exists()


def test_a_relative_suite_in_another_repo_is_not_this_repos(tmp_path):
    # MeshAnchor's `cd /opt/meshanchor && pytest tests/` must not block ours
    other = tmp_path / "otherrepo"
    other.mkdir()
    r = _scan(tmp_path, ["python3", "-m", "pytest", "tests/"], cwd=str(other))
    assert r.returncode == 0, r.stderr


def test_an_unreadable_cwd_refuses_on_the_safe_side(tmp_path):
    r = _scan(tmp_path, ["python3", "-m", "pytest", "tests/"], cwd=None)
    assert r.returncode == 3, r.stderr
