"""COMPUTE-1 phase 1 — a worker's result counts only for its tree + env.

Acceptance (operator 2026-12-06, accepted as written): the manager hands a
worker a (commit, env) job; the worker returns a witness (tree hash,
interpreter, env fingerprint, rc, junit counts); the manager accepts ONLY
when every field matches what it asked for and the witness is internally
consistent. A planted lying worker is refused for: wrong tree, wrong env,
rc 0 with failures in the junit, missing junit, zero tests. The witness
proves CONSISTENCY, not honesty.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from utils import compute_job as cj  # noqa: E402
from utils import compute_worker_agent as agent  # noqa: E402

SHA = "a" * 40
TREE = "b" * 40
ENV = "c" * 64
INTERP = "cpython 3.14.10 x86_64"
AGENT_SHA = "d" * 64

JUNIT_PASS = (b'<?xml version="1.0" encoding="utf-8"?><testsuites>'
              b'<testsuite name="pytest" errors="0" failures="0" skipped="1" '
              b'tests="3" time="0.1"/></testsuites>')
JUNIT_FAIL = (b'<?xml version="1.0" encoding="utf-8"?><testsuites>'
              b'<testsuite name="pytest" errors="0" failures="2" skipped="0" '
              b'tests="3" time="0.1"/></testsuites>')
JUNIT_ZERO = (b'<?xml version="1.0" encoding="utf-8"?><testsuites>'
              b'<testsuite name="pytest" errors="0" failures="0" skipped="0" '
              b'tests="0" time="0.0"/></testsuites>')


def _job(**kw):
    base = dict(job_id="20261206T190000-aaaaaaaaaaaa", commit=SHA, tree=TREE,
                worker="pro", env_fingerprint=ENV, interpreter=INTERP,
                agent_sha256=AGENT_SHA, test_args=("tests/",), timeout_s=60,
                repo="meshforge")
    base.update(kw)
    return cj.Job(**base)


def _witness(junit=JUNIT_PASS, rc=0, **kw):
    counts = agent.parse_junit(junit) if junit else None
    w = dict(schema=agent.WITNESS_SCHEMA, job_id="20261206T190000-aaaaaaaaaaaa",
             commit=SHA, tree=TREE, dirty=False, interpreter=INTERP,
             env_fingerprint=ENV, agent_sha256=AGENT_SHA, rc=rc,
             junit_sha256=hashlib.sha256(junit).hexdigest() if junit else None,
             junit=counts)
    w.update(kw)
    return w


# --- the honest worker -------------------------------------------------------

def test_honest_pass_is_accepted():
    v = cj.verify(_job(), _witness(), JUNIT_PASS)
    assert v.accepted and v.outcome == "pass", v.reasons
    assert v.counts == {"tests": 3, "failures": 0, "errors": 0, "skipped": 1}


def test_honest_fail_is_accepted_as_fail():
    v = cj.verify(_job(), _witness(junit=JUNIT_FAIL, rc=1), JUNIT_FAIL)
    assert v.accepted and v.outcome == "fail", v.reasons


# --- the planted lying worker: every row must be REFUSED --------------------

LIES = {
    "wrong tree": (_witness(tree="e" * 40), JUNIT_PASS),
    "wrong commit": (_witness(commit="e" * 40), JUNIT_PASS),
    "dirty checkout": (_witness(dirty=True), JUNIT_PASS),
    "wrong env": (_witness(env_fingerprint="f" * 64), JUNIT_PASS),
    "wrong interpreter": (_witness(interpreter="cpython 3.13.5 aarch64"),
                          JUNIT_PASS),
    "wrong agent": (_witness(agent_sha256="0" * 64), JUNIT_PASS),
    "wrong job id": (_witness(job_id="other"), JUNIT_PASS),
    "rc 0 with failures in junit": (_witness(junit=JUNIT_FAIL, rc=0),
                                    JUNIT_FAIL),
    "rc 1 with no failures": (_witness(rc=1), JUNIT_PASS),
    "missing junit": (_witness(), None),
    "empty junit": (_witness(), b""),
    "junit swapped after witness": (_witness(), JUNIT_FAIL),
    "counts lie vs junit": (
        {**_witness(), "junit": dict(tests=3, failures=0, errors=0,
                                     skipped=0)},
        JUNIT_PASS),
    "zero tests": (_witness(junit=JUNIT_ZERO), JUNIT_ZERO),
    "rc 5 no tests collected": (_witness(rc=5), JUNIT_PASS),
    "rc 2 interrupted": (_witness(rc=2), JUNIT_PASS),
    "unknown schema": (_witness(schema=99), JUNIT_PASS),
    "rc not an int": (_witness(rc="0"), JUNIT_PASS),
    "rc bool": (_witness(rc=False), JUNIT_PASS),
    "missing field": ({k: v for k, v in _witness().items() if k != "tree"},
                      JUNIT_PASS),
    "not a dict": ([], JUNIT_PASS),
    "malformed junit": (_witness(), b"<testsuites><testsuite"),
}


@pytest.mark.parametrize("name", sorted(LIES))
def test_lying_worker_is_refused(name):
    witness, junit = LIES[name]
    v = cj.verify(_job(), witness, junit)
    assert not v.accepted, name
    assert v.outcome == "refused"
    assert v.reasons, "a refusal must say why"


def test_refusal_never_reads_as_a_pass_or_fail():
    v = cj.verify(_job(), _witness(tree="e" * 40), JUNIT_PASS)
    assert v.outcome not in ("pass", "fail")
    assert "UNKNOWN" in v.line()


# --- job validation (manager side, before anything leaves the box) ----------

@pytest.mark.parametrize("bad", [
    ("../etc",), ("/abs/tests",), ("tests/../../x",), ("-p", "evil"),
    ("--rootdir=/",), ("tests/ x",), (), ("src/",),
])
def test_job_refuses_test_args_outside_tests(bad):
    with pytest.raises(ValueError):
        _job(test_args=bad).validate()


@pytest.mark.parametrize("field,value", [
    ("commit", "abc"), ("tree", "z" * 40), ("env_fingerprint", "x"),
    ("timeout_s", 0), ("timeout_s", 10 ** 7), ("job_id", "a/b"),
    ("worker", "x;rm"),
])
def test_job_refuses_malformed_fields(field, value):
    with pytest.raises(ValueError):
        _job(**{field: value}).validate()


def test_job_roundtrips_through_json():
    j = _job(test_args=("tests/test_a.py", "tests/b/test_c.py::T::t"))
    j.validate()
    assert cj.Job.from_dict(json.loads(json.dumps(j.to_dict()))) == j


# --- junit parser: ONE implementation shared by worker and manager ----------

def test_manager_parses_junit_with_the_workers_parser():
    assert cj.parse_junit is agent.parse_junit


def test_parse_junit_sums_suites_and_refuses_garbage():
    two = (b'<testsuites><testsuite tests="2" failures="1" errors="0" '
           b'skipped="0"/><testsuite tests="3" failures="0" errors="1" '
           b'skipped="1"/></testsuites>')
    assert agent.parse_junit(two) == {"tests": 5, "failures": 1,
                                      "errors": 1, "skipped": 1}
    bare = b'<testsuite tests="1" failures="0" errors="0" skipped="0"/>'
    assert agent.parse_junit(bare)["tests"] == 1
    for bad in (b"", b"<x/>", b"<testsuite tests='-1'/>",
                b"<testsuite tests='a'/>", b"<testsuites></testsuites>"):
        with pytest.raises(ValueError):
            agent.parse_junit(bad)


# --- END to end: the REAL agent on a REAL bundle, locally -------------------

def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, timeout=60,
                   capture_output=True)


@pytest.fixture
def tiny_repo(tmp_path):
    repo = tmp_path / "src_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_tiny.py").write_text(
        "def test_one():\n    assert 1\n\n"
        "def test_two():\n    assert 2\n")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "tiny")
    return repo


def _rev(repo, rev):
    return subprocess.run(["git", "rev-parse", rev], cwd=repo, check=True,
                          timeout=30, capture_output=True,
                          text=True).stdout.strip()


def _enrolled_fingerprint():
    """What ENROLL records: the agent's own CLI, as the manager runs it."""
    r = subprocess.run([sys.executable, "-I", agent.__file__, "fingerprint"],
                       timeout=120, capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


def test_child_env_is_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/x")
    monkeypatch.setenv("PYTHONUSERBASE", "/y")
    monkeypatch.setenv("SUDO_USER", "root")
    monkeypatch.setenv("LOGNAME", "wh6gxz")
    env = agent.child_env(tmp_path)
    assert env["HOME"] == str(tmp_path)
    assert not [k for k in env if k.startswith("PYTHON")]
    assert "SUDO_USER" not in env and "LOGNAME" not in env


def test_witness_env_is_measured_where_pytest_runs(tiny_repo, tmp_path):
    """Regression (found red 12-06): an in-process fingerprint under -I hid
    the user site that pytest saw. Enroll and run must measure ONE way."""
    _, witness, _, _ = _run_agent_locally(tiny_repo, tmp_path)
    fp = _enrolled_fingerprint()
    assert witness["env_fingerprint"] == fp["env_fingerprint"]
    assert witness["interpreter"] == fp["interpreter"]


def _run_agent_locally(repo, tmp_path, test_args=("tests/",)):
    commit = _rev(repo, "HEAD")
    jobdir = tmp_path / "job"
    jobdir.mkdir()
    cj.write_bundle(repo, commit, jobdir / agent.BUNDLE_NAME, job_tag="t1")
    fp = _enrolled_fingerprint()
    job = _job(commit=commit, tree=_rev(repo, "HEAD^{tree}"),
               env_fingerprint=fp["env_fingerprint"],
               interpreter=fp["interpreter"],
               agent_sha256=agent.self_sha256(), test_args=test_args)
    job.validate()
    (jobdir / agent.JOB_NAME).write_text(json.dumps(job.to_dict()))
    r = subprocess.run([sys.executable, "-I", agent.__file__, "run",
                        "--jobdir", str(jobdir)], timeout=120,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    witness = json.loads((jobdir / agent.WITNESS_NAME).read_text())
    junit = (jobdir / agent.JUNIT_NAME).read_bytes()
    return job, witness, junit, jobdir


def test_real_agent_on_a_real_bundle_is_accepted(tiny_repo, tmp_path):
    job, witness, junit, jobdir = _run_agent_locally(tiny_repo, tmp_path)
    v = cj.verify(job, witness, junit)
    assert v.accepted and v.outcome == "pass", v.reasons
    assert v.counts["tests"] == 2
    # the checkout was a real git checkout (.git present), then cleaned up
    assert not (jobdir / agent.REPO_DIR).exists()
    assert not (jobdir / agent.BUNDLE_NAME).exists()


def test_real_agent_failing_test_reads_fail(tiny_repo, tmp_path):
    (tiny_repo / "tests" / "test_bad.py").write_text(
        "def test_bad():\n    assert 0\n")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "bad")
    job, witness, junit, _ = _run_agent_locally(tiny_repo, tmp_path)
    v = cj.verify(job, witness, junit)
    assert v.accepted and v.outcome == "fail", v.reasons
    assert v.counts["failures"] == 1


def test_real_agent_witness_tampered_is_refused(tiny_repo, tmp_path):
    job, witness, junit, _ = _run_agent_locally(tiny_repo, tmp_path)
    witness["tree"] = "0" * 40
    assert not cj.verify(job, witness, junit).accepted


def test_agent_refuses_a_bundle_whose_commit_is_not_the_job(tiny_repo,
                                                           tmp_path):
    commit = _rev(tiny_repo, "HEAD")
    jobdir = tmp_path / "job"
    jobdir.mkdir()
    cj.write_bundle(tiny_repo, commit, jobdir / agent.BUNDLE_NAME, job_tag="t2")
    fp = _enrolled_fingerprint()
    job = _job(commit="1" * 40, tree=_rev(tiny_repo, "HEAD^{tree}"),
               env_fingerprint=fp["env_fingerprint"],
               interpreter=fp["interpreter"], agent_sha256=agent.self_sha256())
    (jobdir / agent.JOB_NAME).write_text(json.dumps(job.to_dict()))
    r = subprocess.run([sys.executable, "-I", agent.__file__, "run",
                        "--jobdir", str(jobdir)], timeout=120,
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert not (jobdir / agent.WITNESS_NAME).exists()


def test_write_bundle_leaves_no_temp_ref(tiny_repo, tmp_path):
    commit = _rev(tiny_repo, "HEAD")
    cj.write_bundle(tiny_repo, commit, tmp_path / "x.bundle", job_tag="t3")
    refs = subprocess.run(["git", "for-each-ref", "refs/compute/"],
                          cwd=tiny_repo, timeout=30, capture_output=True,
                          text=True).stdout
    assert refs == ""


# --- manager CLI (no ssh: pure parts + the scale-down line) -----------------

def _cli(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "compute_job_cli",
        Path(__file__).resolve().parent.parent / "scripts" / "compute_job.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "get_real_user_home", lambda: tmp_path)
    return mod


def test_status_says_no_workers_configured(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    assert "no workers configured" in cli.status()


def test_run_on_an_unenrolled_worker_is_unknown(monkeypatch, tmp_path, capsys):
    cli = _cli(monkeypatch, tmp_path)
    assert cli.main(["run", "pro"]) == 2
    assert "not enrolled" in capsys.readouterr().err


@pytest.mark.parametrize("rel", ["../x", "/abs", "a/../b", "a b", "a;b",
                                 "$(x)", "", "a//b"])
def test_worker_paths_must_be_plain_home_relative(monkeypatch, tmp_path, rel):
    cli = _cli(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        cli._h(rel)


def test_workers_config_roundtrip_and_status(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": {"ssh": "meshforge-pro", "python": "v/bin/python",
                              "root": "mf-compute", "interpreter": INTERP,
                              "env_fingerprint": ENV, "enrolled_at": 1}})
    assert cli.load_workers()["pro"]["ssh"] == "meshforge-pro"
    assert "no job judged yet" in cli.status()


# --- r1 folds (code-review medium, 2026-12-06) ------------------------------

class _FakeSSH:
    """Scripted worker: maps a remote-command substring -> (rc, stdout)."""

    def __init__(self, script, raise_on=None):
        self.script, self.raise_on, self.calls = script, raise_on, []

    def __call__(self, host, remote, *, data=None, timeout=60):
        self.calls.append(remote)
        if self.raise_on and self.raise_on in remote:
            raise subprocess.TimeoutExpired(["ssh"], timeout)
        for key, (rc, out) in self.script.items():
            if key in remote:
                return subprocess.CompletedProcess([], rc, out, b"")
        if remote.endswith(" fingerprint"):     # the env check before a run
            return subprocess.CompletedProcess([], 0, json.dumps(
                {"interpreter": INTERP, "env_fingerprint": ENV,
                 "agent_sha256": agent.self_sha256()}).encode(), b"")
        return subprocess.CompletedProcess([], 0, b"", b"")


_PRO = {"ssh": "meshforge-pro", "python": "v/bin/python", "root": "mf",
        "interpreter": INTERP, "env_fingerprint": ENV, "enrolled_at": 1}


def test_r1_unexpected_exception_is_unknown_never_accepted_fail(
        monkeypatch, tmp_path, capsys):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": {"ssh": "h"}})      # hand-edited, keys missing
    assert cli.main(["run", "pro"]) == 2
    assert "UNKNOWN" in capsys.readouterr().err


def _started(monkeypatch, cli, fake):
    monkeypatch.setattr(cli, "ssh", fake)
    monkeypatch.setattr(cli.cj, "stream_bundle", lambda *a, **k: None)
    # r2 N1: never read the ambient repo's HEAD (a bare copy has no .git)
    monkeypatch.setattr(cli, "_rev", lambda rev, repo: TREE if "tree" in rev else SHA)
    cli.save_workers({"pro": dict(_PRO)})


def test_r1_poll_stall_kills_unit_and_records_refusal(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({}, raise_on="ActiveState")
    _started(monkeypatch, cli, fake)
    clock = iter(range(0, 10 ** 6, 100))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    job, v, rec = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert v.outcome == "refused"
    assert any("kill -s INT" in c for c in fake.calls), fake.calls
    assert rec.exists()
    assert any(c.startswith("rm -rf") or "ls -1" in c for c in fake.calls)


def test_r1_interrupt_after_start_kills_unit_and_records(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({})
    _started(monkeypatch, cli, fake)

    def boom(_s):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cli.run_job("pro", "HEAD", [], 60, wait=boom)
    assert any("kill -s INT" in c for c in fake.calls)
    recs = list(cli.records_dir().glob("*.json"))
    assert len(recs) == 1
    assert json.loads(recs[0].read_text())["outcome"] == "refused"


def test_r1_enroll_refuses_without_linger(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "ssh", _FakeSSH({"Linger": (0, b"no\n")}))
    with pytest.raises(RuntimeError, match="[Ll]inger"):
        cli.enroll("pro", "meshforge-pro", "v/bin/python", "mf")
    assert cli.load_workers() == {}


@pytest.mark.parametrize("host", ["-oProxyCommand=touch /tmp/x", "", "a b",
                                  "h;x", "-h"])
def test_r1_ssh_host_is_validated(monkeypatch, tmp_path, host, capsys):
    cli = _cli(monkeypatch, tmp_path)

    def never(*a, **k):  # a refusal test must never exec the real ssh
        raise AssertionError(f"ssh reached with host {host!r}")

    monkeypatch.setattr(cli, "ssh", never)
    monkeypatch.setattr(cli.subprocess, "run", never)
    with pytest.raises(ValueError):
        cli.enroll("pro", host, "v/bin/python", "mf")
    cli.save_workers({"pro": dict(_PRO, ssh=host)})
    assert cli.main(["run", "pro"]) == 2
    err = capsys.readouterr().err
    assert "ssh host" in err and "AssertionError" not in err, err


def test_r1_ssh_argv_ends_options_before_host():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cj_cli2", Path(__file__).resolve().parent.parent / "scripts" /
        "compute_job.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    argv = mod._ssh_argv("meshforge-pro", "true")
    assert argv[argv.index("meshforge-pro") - 1] == "--"


def test_r1_job_ids_are_unique_within_one_second(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    ids = {cli._new_job_id("a" * 40) for _ in range(50)}
    assert len(ids) == 50
    assert all(cj.valid_name(i) for i in ids)


def test_r1_records_order_survives_a_backward_clock(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": dict(_PRO)})
    j_new = _job(job_id="20261206T190000-aaaaaaaaaaaa-01", worker="pro")
    j_old_clock = _job(job_id="20240101T000000-aaaaaaaaaaaa-02", worker="pro")
    cli._record(j_new, cj.Verdict("pass", [], None))
    cli._record(j_old_clock, cj.Verdict("refused", ["x"], None))  # clock stepped back
    s = cli.status()
    assert "verdict: refused" in s and "job: 20240101T000000-aaaaaaaaaaaa-02" in s


def test_r1_unreadable_record_is_counted_not_silently_skipped(monkeypatch,
                                                              tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": dict(_PRO)})
    cli._record(_job(worker="pro"), cj.Verdict("pass", [], None))
    (cli.records_dir() / "zzz-torn.json").write_text("{")
    assert "1 unreadable record" in cli.status()


def test_r1_temp_ref_cleanup_never_masks_the_real_error(tiny_repo, tmp_path):
    commit = _rev(tiny_repo, "HEAD")
    with pytest.raises(RuntimeError, match="bundle transfer failed"):
        cj.stream_bundle(tiny_repo, commit, ["false"], job_tag="t9")
    refs = subprocess.run(["git", "for-each-ref", "refs/compute/"],
                          cwd=tiny_repo, timeout=30, capture_output=True,
                          text=True).stdout
    assert refs == ""


# --- r2 folds (Fable by running, 2026-12-06) --------------------------------

JUNIT_ALL_SKIPPED = (b'<testsuites><testsuite errors="0" failures="0" '
                     b'skipped="4" tests="4"/></testsuites>')
JUNIT_IMPOSSIBLE = (b'<testsuites><testsuite errors="0" failures="7" '
                    b'skipped="0" tests="1"/></testsuites>')


@pytest.mark.parametrize("junit,rc", [(JUNIT_ALL_SKIPPED, 0),
                                      (JUNIT_IMPOSSIBLE, 1)])
def test_r2_i1_nothing_executed_or_impossible_counts_is_refused(junit, rc):
    v = cj.verify(_job(), _witness(junit=junit, rc=rc), junit)
    assert v.outcome == "refused", v.reasons


@pytest.mark.parametrize("var", ["PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                                 "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                                 "GIT_CONFIG_GLOBAL", "LD_PRELOAD",
                                 "PYTHONPATH"])
def test_r2_i2_child_env_is_an_allowlist(monkeypatch, tmp_path, var):
    monkeypatch.setenv(var, "x")
    # the ambient value never reaches the job (GIT_CONFIG_GLOBAL is SET by
    # the agent itself, to /dev/null)
    assert agent.child_env(tmp_path).get(var) != "x"


def test_r2_i2_ambient_pytest_addopts_cannot_change_the_run(
        tiny_repo, tmp_path, monkeypatch):
    (tiny_repo / "tests" / "test_bad.py").write_text(
        "def test_bad():\n    assert 0\n")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "bad")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    job, witness, junit, _ = _run_agent_locally(tiny_repo, tmp_path)
    v = cj.verify(job, witness, junit)
    assert v.outcome == "fail" and v.counts["tests"] == 3, (v.outcome, v.counts)


def test_r2_i3_worker_git_config_cannot_rewrite_the_checkout(
        tiny_repo, tmp_path, monkeypatch):
    (tiny_repo / "tests" / "data.txt").write_bytes(b"a\nb\n")
    (tiny_repo / "tests" / "test_bytes.py").write_text(
        "from pathlib import Path\n"
        "def test_lf():\n"
        "    assert b'\\r' not in (Path(__file__).parent / 'data.txt')"
        ".read_bytes()\n")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "bytes")
    cfg = tmp_path / "evil.gitconfig"
    cfg.write_text("[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    job, witness, junit, _ = _run_agent_locally(tiny_repo, tmp_path)
    v = cj.verify(job, witness, junit)
    assert v.outcome == "pass", (v.outcome, v.counts, v.reasons)


def test_r2_i4_stalled_start_call_still_sends_the_stop(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({}, raise_on="systemd-run")
    _started(monkeypatch, cli, fake)
    with pytest.raises(subprocess.TimeoutExpired):
        cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert any("kill -s INT" in c for c in fake.calls), fake.calls
    rec = json.loads(next(cli.records_dir().glob("*.json")).read_text())
    assert "never started" not in " ".join(rec["reasons"])


@pytest.mark.parametrize("s", ["pro\n", "mf/x\n"])
def test_r2_n5_validators_refuse_a_trailing_newline(s):
    assert not cj.valid_name(s) or "/" in s
    assert not cj.valid_rel_path(s)


def test_r2_n5_job_fields_refuse_a_trailing_newline():
    with pytest.raises(ValueError):
        _job(job_id="x\n").validate()
    with pytest.raises(ValueError):
        _job(test_args=("tests/\n",)).validate()


@pytest.mark.parametrize("patch", [
    {"schema": True}, {"schema": 1.0},
    {"junit": {"tests": 3.0, "failures": 0, "errors": 0, "skipped": 1}},
    {"junit": {"tests": 3, "failures": False, "errors": 0, "skipped": 1}},
    {"extra": 1},
])
def test_r2_n6_witness_types_are_exact(patch):
    v = cj.verify(_job(), {**_witness(), **patch}, JUNIT_PASS)
    assert v.outcome == "refused", patch


def test_r2_n7_witness_fetch_transport_failure_is_named(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n"),
                     "witness.json": (255, b"")})
    _started(monkeypatch, cli, fake)
    _job_, v, _rec = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert v.outcome == "refused"
    assert "transport" in " ".join(v.reasons), v.reasons


def test_r2_n3_pth_file_changes_the_fingerprint(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    before = agent.site_fingerprint([str(site)])
    (site / "evil.pth").write_text("import os\n")
    assert agent.site_fingerprint([str(site)]) != before


# --- r3 folds (Fable by running, 2026-12-06) --------------------------------

JUNIT_FAIL_PLUS_TEARDOWN = (b'<testsuites><testsuite errors="3" failures="3" '
                            b'skipped="0" tests="3"/></testsuites>')


def test_r3_i1_failure_plus_teardown_error_in_one_case_is_an_honest_fail():
    """Measured by Fable r3: a case failing in call AND erroring in teardown
    is ONE testcase with both — failures+errors exceeds tests legitimately."""
    v = cj.verify(_job(), _witness(junit=JUNIT_FAIL_PLUS_TEARDOWN, rc=1),
                  JUNIT_FAIL_PLUS_TEARDOWN)
    assert v.outcome == "fail", v.reasons


@pytest.mark.parametrize("attrs", ['failures="4"', 'errors="4"',
                                   'skipped="4"'])
def test_r3_i1_each_part_is_bounded_by_tests(attrs):
    base = {"failures": "0", "errors": "0", "skipped": "0"}
    k, val = attrs.split("=")
    base[k] = val.strip('"')
    junit = ('<testsuites><testsuite tests="3" ' + " ".join(
        f'{a}="{b}"' for a, b in base.items()) + '/></testsuites>').encode()
    v = cj.verify(_job(), _witness(junit=junit, rc=1), junit)
    assert v.outcome == "refused"


def test_r3_i2_unjudged_record_is_written_before_the_start_call(monkeypatch,
                                                                tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    seen = {}

    class Spy(_FakeSSH):
        def __call__(self, host, remote, **kw):
            if "systemd-run" in remote:
                recs = list(cli.records_dir().glob("*.json"))
                seen["outcomes"] = [json.loads(p.read_text())["outcome"]
                                    for p in recs]
            return super().__call__(host, remote, **kw)

    fake = Spy({"ActiveState": (0, b"inactive\n")})
    _started(monkeypatch, cli, fake)
    cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert seen["outcomes"] == ["unjudged"]
    assert len(list(cli.records_dir().glob("*.json"))) == 1  # replaced


def test_r3_i2_unjudged_shows_in_status(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": dict(_PRO)})
    cli._record(_job(worker="pro"), cj.Verdict("unjudged", ["started"], None))
    assert "unjudged" in cli.status()


def test_r3_i2_unit_carries_a_hard_runtime_bound(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n")})
    _started(monkeypatch, cli, fake)
    cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    start = next(c for c in fake.calls if "systemd-run" in c)
    assert f"RuntimeMaxSec={60 + cli.DEADLINE_SLACK_S}" in start


@pytest.mark.parametrize("sig", ["SIGHUP", "SIGTERM"])
def test_r3_i2_hup_and_term_take_the_abort_path(monkeypatch, tmp_path, sig):
    import signal
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({})
    _started(monkeypatch, cli, fake)

    def deliver(_s):
        signal.raise_signal(getattr(signal, sig))

    with cli._signals_raise():
        with pytest.raises(cli.Aborted):
            cli.run_job("pro", "HEAD", [], 60, wait=deliver)
    assert any("kill -s INT" in c for c in fake.calls)
    rec = json.loads(next(cli.records_dir().glob("*.json")).read_text())
    assert rec["outcome"] == "refused"


def test_r3_n2_ambient_values_are_pinned_not_passed(monkeypatch, tmp_path):
    for k, v in (("TZ", "Pacific/Honolulu"), ("LC_ALL", "de_DE.UTF-8"),
                 ("PATH", "/evil:/usr/bin"), ("TMPDIR", "/evil")):
        monkeypatch.setenv(k, v)
    env = agent.child_env(tmp_path)
    assert env["TZ"] == "UTC" and env["PATH"].endswith(agent.PINNED_PATH)
    assert "/evil" not in env["PATH"]
    assert "TMPDIR" not in env and env.get("LC_ALL") == "C.UTF-8"


@pytest.mark.parametrize("which,rc,label", [
    ("junit.xml", 255, "transport"), ("witness.json", 255, "transport"),
    ("witness.json", 3, "no witness")])
def test_r3_n3_n4_fetch_labels_from_exit_code_not_stderr(monkeypatch, tmp_path,
                                                         which, rc, label):
    cli = _cli(monkeypatch, tmp_path)
    w = json.dumps(_witness()).encode()
    script = {"ActiveState": (0, b"inactive\n"), "witness.json": (0, w),
              "junit.xml": (0, JUNIT_PASS)}
    script[which] = (rc, b"")
    fake = _FakeSSH(script)
    _started(monkeypatch, cli, fake)
    _j, v, _r = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert v.outcome == "refused"
    assert label in " ".join(v.reasons), v.reasons


def test_r3_n6_refusal_line_does_not_assert_a_mismatch():
    v = cj.Verdict("refused", ["witness fetch failed (transport rc 255)"])
    assert "UNKNOWN" in v.line() and "does not match" not in v.line()


# --- r4 folds (Fable by running, 2026-12-06) --------------------------------

def test_r4_i1_enrolled_interpreter_dir_leads_the_pinned_path(tmp_path):
    """A test shelling out to `python3` must get the ENROLLED interpreter's
    dir first (= venv activation), never the system python the fingerprint
    does not cover."""
    env = agent.child_env(tmp_path)
    first = env["PATH"].split(":")[0]
    assert first == str(Path(sys.executable).parent)
    assert env["PATH"].endswith(agent.PINNED_PATH)


def test_r4_i1_python3_in_a_job_is_the_enrolled_interpreter(tiny_repo,
                                                            tmp_path):
    (tiny_repo / "tests" / "test_which.py").write_text(
        "import shutil, sys\nfrom pathlib import Path\n"
        "def test_python_dir_first():\n"
        "    import os\n"
        "    assert os.environ['PATH'].split(':')[0] == "
        "str(Path(sys.executable).parent)\n")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(tiny_repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "which")
    job, witness, junit, _ = _run_agent_locally(tiny_repo, tmp_path)
    assert cj.verify(job, witness, junit).outcome == "pass"


def test_r4_n2_an_inherited_sighup_ignore_is_kept(monkeypatch, tmp_path):
    import signal
    cli = _cli(monkeypatch, tmp_path)
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with cli._signals_raise():
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
            assert signal.getsignal(signal.SIGTERM) not in (
                signal.SIG_IGN, signal.SIG_DFL)
    finally:
        signal.signal(signal.SIGHUP, old)


def test_r4_n3_dead_stderr_still_exits_2(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)

    class Dead:
        def write(self, *_a):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    monkeypatch.setattr(cli.sys, "stderr", Dead())
    monkeypatch.setattr(cli.sys, "stdout", Dead())
    assert cli.main(["run", "nobody"]) == 2


def test_r4_n3_dead_stdout_does_not_abort_a_healthy_job(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n"),
                     "witness.json": (0, json.dumps(_witness()).encode()),
                     "junit.xml": (0, JUNIT_PASS)})
    _started(monkeypatch, cli, fake)

    def dead_print(*a, **k):
        raise BrokenPipeError

    monkeypatch.setattr(cli, "print", dead_print, raising=False)
    monkeypatch.setattr(cli.agent, "self_sha256", lambda: AGENT_SHA)
    _j, v, _r = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert not any("kill -s INT" in c for c in fake.calls)
    assert v.outcome == "refused"     # job id differs from the canned witness
    assert "aborted" not in " ".join(v.reasons)


def test_r4_n4_a_verdict_record_never_prunes_itself(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    mine = _job(job_id="mine-0001", worker="pro")
    cli._record(mine, cj.Verdict("unjudged", ["x"]))
    for i in range(cli.KEEP_LOCAL_RECORDS - 1):   # Fable r4's exact shape
        cli._record(_job(job_id=f"other-{i:04d}", worker="pro"),
                    cj.Verdict("pass", [], None))
    p = cli._record(mine, cj.Verdict("pass", [], None))
    assert p.exists()
    assert len(list(cli.records_dir().glob("*.json"))) == cli.KEEP_LOCAL_RECORDS


def test_f6_pruning_never_takes_a_quiet_workers_last_verdict(monkeypatch,
                                                            tmp_path):
    """Fable r6: 50 pass records for a busy worker pruned a quiet worker's
    last FAIL, and the pane then said 'no job judged yet' for it."""
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": {"ssh": "a", "env_fingerprint": ENV},
                      "pilina": {"ssh": "b", "env_fingerprint": ENV}})
    cli._record(_job(job_id="pilina-0001", worker="pilina"),
                cj.Verdict("fail", [], {"tests": 9, "failures": 2,
                                        "errors": 0, "skipped": 0}))
    for i in range(cli.KEEP_LOCAL_RECORDS + 5):
        cli._record(_job(job_id=f"pro-{i:04d}", worker="pro"),
                    cj.Verdict("pass", [], None))
    s = cli.status()
    assert s.split("  pilina\n", 1)[1].startswith("    verdict: fail"), s
    # the bound still holds: exactly KEEP_LOCAL_RECORDS, pilina's among them
    assert len(list(cli.records_dir().glob("*.json"))) == \
        cli.KEEP_LOCAL_RECORDS


def test_r4_n5_prune_garbage_never_discards_a_verdict(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n"),
                     "ls -1": (0, b"\xff\xfe bad")})
    _started(monkeypatch, cli, fake)
    _j, v, _r = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert v.outcome == "refused"     # no witness — but it RETURNED a verdict


@pytest.mark.parametrize("t,f,e,s", [(2, 2, 0, 1), (3, 1, 2, 2), (1, 0, 1, 1)])
def test_r4_n6_pytest_invariant_skipped_plus_max_bounded(t, f, e, s):
    junit = (f'<testsuites><testsuite tests="{t}" failures="{f}" '
             f'errors="{e}" skipped="{s}"/></testsuites>').encode()
    v = cj.verify(_job(), _witness(junit=junit, rc=1), junit)
    assert v.outcome == "refused", (t, f, e, s)


def test_r4_n8_enroll_refuses_an_interpreter_without_dash_P(monkeypatch,
                                                            tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fp = json.dumps({"interpreter": "cpython 3.10.12 x86_64",
                     "env_fingerprint": ENV,
                     "agent_sha256": agent.self_sha256()}).encode()
    monkeypatch.setattr(cli, "ssh", _FakeSSH({"Linger": (0, b"yes\n"),
                                              "fingerprint": (0, fp)}))
    with pytest.raises(RuntimeError, match="3.11"):
        cli.enroll("pro", "meshforge-pro", "v/bin/python", "mf")


# --- r5 folds (Fable by running, 2026-12-06) --------------------------------

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compute_job.py"


def _real_cli(tmp_path, args, **streams):
    """The REAL script in a REAL process — r5: a mocked print cannot see the
    interpreter's exit-time flush that turned exit 2 into 120."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("SUDO_USER", "LOGNAME")}
    env["HOME"] = str(tmp_path)
    return subprocess.run([sys.executable, str(_SCRIPT), *args], env=env,
                          timeout=60, **streams).returncode


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
@pytest.mark.parametrize("args,stream,rc", [
    (["status"], "stdout", 0), (["run", "nobody"], "stderr", 2),
    (["run", "nobody"], "stdout", 2)])
def test_r5_i1_a_dead_stream_never_changes_the_exit_code(tmp_path, args,
                                                         stream, rc):
    with open("/dev/full", "w") as full:
        other = "stderr" if stream == "stdout" else "stdout"
        assert _real_cli(tmp_path, args, **{stream: full,
                                            other: subprocess.DEVNULL}) == rc


def test_r5_i1_a_closed_pipe_never_changes_the_exit_code(tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("SUDO_USER", "LOGNAME")}
    env["HOME"] = str(tmp_path)
    p = subprocess.Popen([sys.executable, str(_SCRIPT), "run", "nobody"],
                         env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    p.stdout.close()
    p.stderr.close()
    assert p.wait(timeout=60) == 2


def test_r5_n1_a_refused_job_exits_2(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n"),
                     "witness.json": (0, json.dumps(
                         _witness(tree="e" * 40)).encode()),
                     "junit.xml": (0, JUNIT_PASS)})
    _started(monkeypatch, cli, fake)
    assert cli.main(["run", "pro"]) == 2


def test_r5_n2_records_never_exceed_the_keep_bound(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    for i in range(cli.KEEP_LOCAL_RECORDS + 7):
        j = _job(job_id=f"j-{i:04d}", worker="pro")
        cli._record(j, cj.Verdict("unjudged", ["w"]))
        cli._record(j, cj.Verdict("pass", [], None))
        n = len(list(cli.records_dir().glob("*.json")))
        assert n <= cli.KEEP_LOCAL_RECORDS
    assert n == cli.KEEP_LOCAL_RECORDS


# --- r6 folds (Fable by running, 2026-12-06): ONE exit seam -----------------

def _sh_cli(tmp_path, shell_tail, extra_env=None):
    """Run the REAL script under sh so fds can be CLOSED (`>&-`)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("SUDO_USER", "LOGNAME")}
    env.update(HOME=str(tmp_path), **(extra_env or {}))
    cmd = f'"{sys.executable}" "{_SCRIPT}" {shell_tail}'
    return subprocess.run(["sh", "-c", cmd], env=env, timeout=60,
                          capture_output=True)


@pytest.mark.parametrize("tail,rc", [
    ("status >&-", 0), ("status 2>&-", 0), ("run nobody >&-", 2),
    ("run nobody 2>&-", 2), ("run nobody >&- 2>&-", 2),
    ("run nobody >&- 2>&- <&-", 2)])
def test_r6_i1_closed_fds_never_change_the_exit_code(tmp_path, tail, rc):
    assert _sh_cli(tmp_path, tail).returncode == rc


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
@pytest.mark.parametrize("tail,rc", [
    ("run 2>/dev/full", 2), ("bogus 2>/dev/full", 2),
    ("run nobody --timeout abc 2>/dev/full", 2),
    ("--help >/dev/full", 0), ("status --help >/dev/full", 0)])
def test_r6_n1_argparse_exits_go_through_the_seam(tmp_path, tail, rc):
    assert _sh_cli(tmp_path, tail).returncode == rc


def test_r6_n2_a_non_utf8_stdout_is_never_blanked(tmp_path):
    r = _sh_cli(tmp_path, "status", {"PYTHONIOENCODING": "latin-1"})
    assert r.returncode == 0
    assert b"no workers configured" in r.stdout


def test_r6_n3_closed_stderr_never_lands_on_stdout(tmp_path):
    r = _sh_cli(tmp_path, "run nobody 2>&-")
    assert r.returncode == 2
    assert b"UNKNOWN" not in r.stdout


def test_r6_n4_ssh_never_inherits_the_managers_stdin(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    cli.ssh("meshforge-pro", "true")
    assert seen.get("stdin") is subprocess.DEVNULL and "input" not in seen


# --- the env is checked BEFORE the run (2026-12-23: a job ran 27 min, then
# was refused for a venv that had changed before it started) ----------------

def _fp(**kw):
    return (0, json.dumps({"interpreter": INTERP, "env_fingerprint": ENV,
                           **kw}).encode())


@pytest.mark.parametrize("answer,word", [
    (_fp(env_fingerprint="f" * 64), "env"),
    (_fp(interpreter="cpython 3.12.1 aarch64"), "interpreter"),
])
def test_a_changed_env_is_refused_before_anything_runs(
        monkeypatch, tmp_path, capsys, answer, word):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({" fingerprint": answer,
                     "ActiveState": (0, b"inactive\n")})
    _started(monkeypatch, cli, fake)
    monkeypatch.setattr(cli, "POLL_S", 0)
    sent = []
    monkeypatch.setattr(cli.cj, "stream_bundle", lambda *a, **k: sent.append(a))
    assert cli.main(["run", "pro"]) == 2
    assert not sent and not any("systemd-run" in c for c in fake.calls)
    rec = json.loads(next(cli.records_dir().glob("*.json")).read_text())
    why = " ".join(rec["reasons"])
    assert rec["outcome"] == "refused"
    assert word in why and "enroll" in why and "nothing was run" in why


@pytest.mark.parametrize("answer", [(1, b""), (0, b""), (0, b"[]"), (0, b"{}")])
def test_an_unreadable_env_is_unknown_and_runs_nothing(monkeypatch, tmp_path,
                                                       answer):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({" fingerprint": answer,
                     "ActiveState": (0, b"inactive\n")})
    _started(monkeypatch, cli, fake)
    monkeypatch.setattr(cli, "POLL_S", 0)
    assert cli.main(["run", "pro"]) == 2
    assert not any("systemd-run" in c for c in fake.calls)
    rec = json.loads(next(cli.records_dir().glob("*.json")).read_text())
    assert rec["outcome"] == "refused"


def test_an_unchanged_env_still_runs(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({"ActiveState": (0, b"inactive\n")})
    _started(monkeypatch, cli, fake)
    cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    order = [next(i for i, c in enumerate(fake.calls) if k in c)
             for k in (" fingerprint", "systemd-run")]
    assert order == sorted(order)


def test_a_workers_huge_answer_is_clipped_in_the_record(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    fake = _FakeSSH({" fingerprint": _fp(env_fingerprint="f" * 100_000)})
    _started(monkeypatch, cli, fake)
    assert cli.main(["run", "pro"]) == 2
    rec = next(cli.records_dir().glob("*.json")).read_text()
    assert len(rec) < 5000


# ── run --repo: a sister repo's tests on the same workers (2026-12-24) ───────

def _sister(tmp_path, name="meshanchor"):
    repo = tmp_path / name
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args],
                       cwd=repo, env=env, check=True, timeout=30)
    return repo


def test_repo_sends_that_repos_commit_and_names_it_everywhere(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    real_rev = cli._rev
    repo = _sister(tmp_path)
    head = _rev(repo, "HEAD")
    _started(monkeypatch, cli, _FakeSSH({}, raise_on="ActiveState"))
    monkeypatch.setattr(cli, "_rev", real_rev)
    sent = []
    monkeypatch.setattr(cli.cj, "stream_bundle",
                        lambda r, commit, *a, **k: sent.append((r, commit)))
    clock = iter(range(0, 10 ** 6, 100))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    job, _v, rec = cli.run_job("pro", "HEAD", [], 60, repo=str(repo),
                               wait=lambda s: None)
    assert sent == [(repo, head)]
    assert (job.repo, job.commit, job.tree) == (
        "meshanchor", head, _rev(repo, "HEAD^{tree}"))
    assert json.loads(rec.read_text())["job"]["repo"] == "meshanchor"
    assert "    repo: meshanchor" in cli.status().splitlines()


def test_without_repo_the_job_is_this_checkout(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    _started(monkeypatch, cli, _FakeSSH({}, raise_on="ActiveState"))
    clock = iter(range(0, 10 ** 6, 100))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    job, _v, _rec = cli.run_job("pro", "HEAD", [], 60, wait=lambda s: None)
    assert job.repo == cli.REPO.name


@pytest.mark.parametrize("bad", ["absent", "not-a-repo", "meshanchor/sub"])
def test_a_path_that_is_not_a_checkout_root_is_refused_before_ssh(
        monkeypatch, tmp_path, capsys, bad):
    # "sub" is inside a checkout: git would quietly answer for the parent
    cli = _cli(monkeypatch, tmp_path)
    (_sister(tmp_path) / "sub").mkdir()
    (tmp_path / "not-a-repo").mkdir()
    fake = _FakeSSH({})
    _started(monkeypatch, cli, fake)
    assert cli.main(["run", "pro", "--repo", str(tmp_path / bad)]) == 2
    err = capsys.readouterr().err
    assert "UNKNOWN" in err and "--repo" in err
    assert fake.calls == []


def test_a_record_from_before_repo_says_it_was_not_recorded(monkeypatch, tmp_path):
    cli = _cli(monkeypatch, tmp_path)
    cli.save_workers({"pro": dict(_PRO)})
    p = cli._record(_job(), cj.Verdict("pass", []))
    rec = json.loads(p.read_text())
    del rec["job"]["repo"]
    p.write_text(json.dumps(rec))
    assert "    repo: (not recorded)" in cli.status().splitlines()


@pytest.mark.parametrize("bad", ["", "a b", "../x", None])
def test_a_job_refuses_a_repo_name_it_cannot_print(bad):
    with pytest.raises(ValueError, match="repo"):
        _job(repo=bad).validate()
