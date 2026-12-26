"""`compute_job.py suite`: the whole suite, split over the workers (COMPUTE-1)."""
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from utils import compute_job as cj
from utils import compute_suite as cs

# not in sys.modules: test_compute_handler proves the app never imports it
_spec = importlib.util.spec_from_file_location("compute_cli_suite", ROOT / "scripts" / "compute_job.py")
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)
cli_run_job = cli.run_job

A, B, C = "tests/test_a.py", "tests/sub/test_b.py", "tests/test_c.py"


def junit(*cases):
    return ("<testsuites><testsuite>" + "".join(
        f'<testcase classname="{c}" name="{n}" time="{t}">{x}</testcase>' for c, n, t, x in cases)
        + "</testsuite></testsuites>").encode()


# --- pure --------------------------------------------------------------------

def test_per_file_reads_time_skips_and_the_failed_names():
    files, failed = cs.per_file(junit(
        ("tests.test_a", "one", "1.5", ""), ("tests.test_a.TestX", "two", "0.5", "<skipped/>"),
        ("tests.sub.test_b.TestY", "three", "2", "<failure>assert 1 == 2</failure>"), ("", "tests.test_c", "0", "<skipped/>")), [A, B, C])
    assert files == {A: (2.0, 1, 2), B: (2.0, 0, 1), C: (0.0, 1, 1)}
    assert failed == {"tests.sub.test_b.TestY::three": "assert 1 == 2"}


@pytest.mark.parametrize("t", ["nan", "inf", "-5", "soon"])
def test_a_workers_absurd_time_counts_as_none(t):
    assert cs.per_file(junit(("tests.test_a", "x", t, "")), [A])[0] == {A: (0.0, 0, 1)}


def test_huge_times_never_sum_to_infinity():
    files, _ = cs.per_file(junit(*[("tests.test_a", str(i), "1e308", "") for i in range(3)]), [A])
    assert files[A][0] < 1e6


def test_a_file_with_no_case_at_all_did_not_run():
    r = cs.Result(cs.Part("w", (A,)), "pass", [], {"tests": 1}, {A: (0.0, 0, 0)}, [])
    assert cs.judge([A], [r])[0] == "refused"


def test_a_similar_name_is_not_the_same_file():
    assert cs.per_file(junit(("tests.test_a_more", "x", "1", "")), [A])[0] == {}


def test_every_file_is_in_exactly_one_part():
    files = [f"tests/test_{i}.py" for i in range(97)]
    parts = cs.plan(files, {"pro": 6, "pilina": 3}, {"pro": {f: (i, 0, 1) for i, f in enumerate(files)}})
    assert sorted(f for p in parts for f in p.files) == sorted(files) and len(parts) == 9


def test_the_split_ends_together():
    files = [f"tests/test_{i}.py" for i in range(40)]
    t = {f: (float(i), 0, 1) for i, f in enumerate(files)}
    ends = [sum(t[f][0] for f in p.files) for p in cs.plan(files, {"w": 4}, {"w": t})]
    assert max(ends) - min(ends) < 10


def test_a_slower_worker_gets_less():
    files = [f"tests/test_{i}.py" for i in range(60)]
    times = {"fast": {f: (1.0, 0, 1) for f in files}, "slow": {f: (3.0, 0, 1) for f in files[:5]}}
    n = {p.worker: len(p.files) for p in cs.plan(files, {"fast": 1, "slow": 1}, times)}
    assert n["fast"] > 2 * n["slow"] > 0


def test_a_file_never_goes_where_it_skips_more():
    times = {"pro": {A: (.1, 9, 10)}, "pilina": {A: (99.0, 0, 10)}}
    assert [p.worker for p in cs.plan([A], {"pro": 6, "pilina": 3}, times)] == ["pilina"]
    assert [p.worker for p in cs.plan([A], {"pro": 6}, times)] == ["pro"]     # the only one here


def test_a_file_skipped_whole_is_worse_than_many_single_skips():
    """One junit entry stands for all its tests: 97 of them went unseen."""
    times = {"pro": {A: (1.0, 1, 1)}, "pilina": {A: (1.0, 3, 90)}}
    assert [p.worker for p in cs.plan([A], {"pro": 6, "pilina": 3}, times)] == ["pilina"]


def test_a_worker_that_never_ran_it_is_tried_before_a_known_skip():
    times = {"pilina": {A: (1.0, 1, 1)}}
    assert [p.worker for p in cs.plan([A], {"pro": 1, "pilina": 1}, times)] == ["pro"]


def res(files, outcome="pass", n=1, failed=(), worker="w", skipped=0):
    return cs.Result(cs.Part(worker, tuple(files)), outcome, [] if outcome in ("pass", "fail") else ["ssh died"],
                     {"tests": n, "failures": len(failed), "errors": 0, "skipped": skipped},
                     {f: (1.0, skipped, n) for f in files} if outcome in ("pass", "fail") else {}, list(failed))


def test_a_whole_pass():
    assert cs.judge([A, B], [res([A], n=3), res([B], n=4)]) == (
        "pass", [], {"tests": 7, "failures": 0, "errors": 0, "skipped": 0})


def test_a_file_in_no_result_is_never_a_pass():
    outcome, why, _ = cs.judge([A, B, C], [res([A]), res([B])])
    assert outcome == "refused" and C in why[0]


def test_a_part_without_a_verdict_is_never_a_pass():
    outcome, why, _ = cs.judge([A, B], [res([A]), res([B], "refused")])
    assert outcome == "refused" and "ssh died" in why[0]


def test_a_failure_is_a_failure_and_the_gap_is_still_said():
    outcome, why, _ = cs.judge([A, B], [res([A], "fail", failed=["x"]), res([B], "refused")])
    assert outcome == "fail" and len(why) == 2


def test_nothing_ran_is_not_a_pass():
    assert cs.judge([], [])[0] == "refused"


def test_new_skips_are_named():
    before = {"pro": {A: (1, 0, 5)}, "pilina": {A: (1, 2, 5)}}
    assert cs.more_skips([res([A], n=5, skipped=2, worker="pilina")], before) == [f"{A} on pilina: 2 skipped, 0 before"]
    assert cs.more_skips([res([B], skipped=2)], before) == []
    assert "the WHOLE file" in cs.more_skips([res([A], n=1, skipped=1)], before)[0]


def test_a_changed_env_forgets_only_what_that_worker_skipped():
    times = {"pro": {A: (1, 0, 5), B: (1, 2, 5)}, "pilina": {A: (0, 1, 1), B: (2, 0, 5)}}
    assert cs.known_times(times, {"pro": "e1", "pilina": "old"}, {"pro": "e1", "pilina": "new"}) == {
        "pro": times["pro"], "pilina": {B: (2, 0, 5)}}
    # a record from before the envs were kept: nothing it skipped is trusted
    assert cs.known_times(times, {}, {"pro": "e1", "pilina": "new"}) == {
        "pro": {A: (1, 0, 5)}, "pilina": {B: (2, 0, 5)}}
    # a worker that is not enrolled now has no env to disagree with
    assert cs.known_times(times, {}, {}) == times


def test_files_that_ran_no_test_are_named():
    assert cs.ran_nothing([res([B], n=5, skipped=4), res([C], n=1, skipped=1), res([A], n=3, skipped=3)]) == [A, C]


# --- the command -------------------------------------------------------------

@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A real git repo and two workers; run_job is replaced, nothing else."""
    repo = tmp_path / "meshthing"
    (repo / "tests" / "sub").mkdir(parents=True)
    for f in (A, B, C):
        (repo / f).write_text("def test_x(): pass\n")
    (repo / "tests/test_speed.py").write_text(f"{cs.ALONE_MARK}\ndef test_x(): pass\n")
    (repo / "tests/helper.py").write_text("")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    for a in (["init", "-q"], ["add", "."], ["-c", "core.hooksPath=/dev/null", "commit", "-qm", "x"]):
        subprocess.run([*git, *a], check=True, timeout=30)
    (repo / "tests/test_uncommitted.py").write_text("")
    monkeypatch.setattr(cli, "records_dir", lambda: tmp_path / "state" / "compute")
    monkeypatch.setattr(cli, "load_workers", lambda path=None: {"pro": {"ssh": "pro"}, "pilina": {"ssh": "pilina"}})
    monkeypatch.setattr(cli, "_cores", lambda host: {"pro": 4, "pilina": 2}[host])
    monkeypatch.setattr(cli, "SUITE_STAGGER_S", 0)
    calls, lock = [], threading.Lock()

    class Rig:
        path, ran = repo, calls
        outcome, hold, drop = {}, None, ()

    def run_job(name, commit, tests, timeout_s, *, repo=None, wait=None):
        with lock:
            calls.append((name, tuple(tests)))
        if Rig.hold:
            Rig.hold(wait)
        out = next((Rig.outcome[t] for t in tests if t in Rig.outcome), "pass")
        ran = [t for t in tests if t not in Rig.drop]
        rec = tmp_path / f"rec-{len(tests)}-{hash(tuple(tests))}.json"
        rec.write_text(json.dumps({"files": {t: [1.0, 0, 2] for t in ran},
                                   "failed": {"tests.test_a::x": "assert 1 == 2"} if out == "fail" else {}}))
        n = len(tests) * 2
        return None, cj.Verdict(out, [] if out in ("pass", "fail") else ["no witness"],
                                {"tests": n, "failures": int(out == "fail"), "errors": 0, "skipped": 0}), rec
    monkeypatch.setattr(cli, "run_job", run_job)
    return Rig


def suite(rig):
    return cli.main(["suite", "--repo", str(rig.path)])


def test_the_whole_suite_passes_and_status_says_so(rig, capsys):
    assert suite(rig) == 0
    files = sorted(f for _w, t in rig.ran for f in t)
    assert files == sorted([A, B, C, "tests/test_speed.py"])        # committed ones, once each
    assert rig.ran[-1] == ("pro", ("tests/test_speed.py",))          # alone, last, most cores
    text = cli.status(70)
    assert "suite meshthing" in text and "verdict: pass" in text and "8 tests" in text


def test_a_failure_exits_1_and_names_the_test(rig, capsys):
    rig.outcome = {A: "fail"}
    assert suite(rig) == 1
    out = capsys.readouterr().out
    assert "tests.test_a::x" in out and "assert 1 == 2" in out
    assert "tests.test_a::x" in cli.status(70)


def test_a_file_that_never_ran_exits_2(rig):
    rig.drop = (C,)
    assert suite(rig) == 2


def test_a_refused_part_exits_2(rig):
    rig.outcome = {B: "refused"}
    assert suite(rig) == 2


def test_a_part_that_raises_exits_2(rig):
    def boom(wait): raise OSError("ssh gone")
    rig.hold = boom
    assert suite(rig) == 2
    assert "ssh gone" in cli.status(200)


def test_a_worker_that_does_not_answer_is_left_out_and_said(rig, monkeypatch, capsys):
    def cores(host):
        if host == "pilina": raise OSError("no route")
        return 4
    monkeypatch.setattr(cli, "_cores", cores)
    assert suite(rig) == 0
    assert {w for w, _t in rig.ran} == {"pro"} and "pilina" in capsys.readouterr().out


def test_no_worker_answers_is_unknown(rig, monkeypatch):
    def cores(host): raise OSError("no route")
    monkeypatch.setattr(cli, "_cores", cores)
    assert suite(rig) == 2 and rig.ran == []


def test_a_stop_reaches_every_part_and_is_unknown(rig):
    """Ctrl-C lands in the main thread; each part must take its own way out."""
    stopped = []

    def hold(wait):
        try:
            if len(rig.ran) >= 2:
                import os, signal
                os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(200): wait(.1)
        except cli.Aborted:
            stopped.append(1); raise
    rig.hold = hold
    assert suite(rig) == 2
    assert len(stopped) == len(rig.ran) >= 2
    assert not any("speed" in t for _w, f in rig.ran for t in f)     # nothing new started
    assert "verdict: refused" in cli.status(70)


def test_a_manager_that_died_reads_unjudged(rig, monkeypatch):
    seen = []
    rig.hold = lambda wait: seen.append(cli.status(70))
    suite(rig)
    assert "verdict: unjudged" in seen[0]


def test_measured_times_are_kept_for_the_next_split(rig):
    suite(rig)
    d = json.loads(cli._suite_path("meshthing").read_text())
    assert {f for t in d["times"].values() for f in t} == {A, B, C, "tests/test_speed.py"}


def test_a_torn_suite_record_is_said_and_does_not_stop_the_next_run(rig):
    suite(rig); cli._suite_path("meshthing").write_text("{")
    assert "suite record" in cli.status(70) and "unreadable" in cli.status(70)
    assert suite(rig) == 0


def test_a_second_suite_waits(rig):
    with cli._suite_lock():
        t = threading.Thread(target=lambda: suite_in_thread(rig)); t.start(); t.join(.6)
        assert t.is_alive() and rig.ran == []
    t.join(20)
    assert not t.is_alive() and rig.ran


def suite_in_thread(rig):
    """Signals belong to the main thread, so not through main()."""
    cli.run_suite("HEAD", 60, repo=rig.path)


@pytest.mark.parametrize("second", ["SIGHUP", "SIGTERM", "SIGINT"])
def test_a_second_signal_never_interrupts_the_clean_up(second):
    import os, signal
    cleaned = False
    with cli._signals_raise():
        with pytest.raises(cli.Aborted):
            os.kill(os.getpid(), signal.SIGTERM); threading.Event().wait(5)
        os.kill(os.getpid(), getattr(signal, second))       # while the first unwinds
        for _ in range(1000): pass
        cleaned = True
    assert cleaned


@pytest.mark.parametrize("pair", [("SIGTERM", "SIGHUP"), ("SIGHUP", "SIGTERM"), ("SIGINT", "SIGTERM"),
                                  ("SIGTERM", "SIGTERM")])
def test_two_signals_at_once_still_stop_every_part(rig, pair):
    """A session that ends sends TERM and HUP together. The second one cut the
    first one's clean-up short, and every unit ran on (review r1)."""
    import os, signal
    stopped, once = [], threading.Event()

    def hold(wait):
        try:
            if len(rig.ran) >= 3 and not once.is_set():
                once.set()
                for s in pair: os.kill(os.getpid(), getattr(signal, s))
            for _ in range(200): wait(.1)
        except cli.Aborted:
            stopped.append(1); raise
    rig.hold = hold
    before = [signal.getsignal(getattr(signal, s)) for s in pair]
    assert suite(rig) == 2
    assert len(stopped) == len(rig.ran) >= 3
    assert [signal.getsignal(getattr(signal, s)) for s in pair] == before


def test_the_program_waits_for_every_part_to_stop_its_unit(rig):
    """Stopping a unit is an ssh call; to end before it is to leave it running."""
    import os, signal
    done = []

    def hold(wait):
        try:
            if len(rig.ran) >= 2: os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(200): wait(.1)
        except cli.Aborted:
            threading.Event().wait(.7); done.append(1); raise
    rig.hold = hold
    assert suite(rig) == 2 and len(done) == len(rig.ran) >= 2


def test_no_wait_for_a_part_is_without_a_limit(rig, monkeypatch):
    """A signal another thread took is handled only when the main thread wakes."""
    limits, real = [], threading.Thread.join
    def join(self, timeout=None):
        limits.append(timeout); return real(self, timeout)
    monkeypatch.setattr(threading.Thread, "join", join)
    rig.hold = lambda wait: wait(.3)
    assert suite(rig) == 0
    assert limits and None not in limits


def test_failure_text_is_cut_and_cannot_draw(rig, capsys, monkeypatch):
    text = cs.per_file(junit(("tests.test_a", "x", "1", "<failure>" + "z" * 9000 + "</failure>")), [A])[1]
    assert len(text["tests.test_a::x"]) == cs.MAX_REASON
    real = cli.run_job
    def run_job(*a, **k):
        j, v, rec = real(*a, **k)
        d = json.loads(rec.read_text())
        d["failed"] = {n: "\x1b[31m\rsuite x: ACCEPTED PASS" for n in d["failed"]}
        rec.write_text(json.dumps(d)); return j, v, rec
    monkeypatch.setattr(cli, "run_job", run_job)
    rig.outcome = {A: "fail"}
    assert suite(rig) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out and "    | suite x: ACCEPTED PASS" in out
    assert not any(ln.startswith("suite x") for ln in out.splitlines())
    assert json.loads(cli._suite_path("meshthing").read_text())["failed_why"]


def test_more_skips_are_on_the_status_screen(rig):
    suite(rig)
    p = cli._suite_path("meshthing"); d = json.loads(p.read_text())
    d["more_skips"] = [f"{A} on pro: the WHOLE file skipped, 0 before"]; p.write_text(json.dumps(d))
    assert "the WHOLE file" in cli.status(200)


def test_a_file_that_ran_no_test_is_said_and_on_the_status_screen(rig, capsys, monkeypatch):
    real = cli.run_job
    def run_job(*a, **k):
        j, v, rec = real(*a, **k)
        d = json.loads(rec.read_text())
        d["files"] = {f: [0.0, 1, 1] if f == B else t for f, t in d["files"].items()}
        rec.write_text(json.dumps(d)); return j, v, rec
    monkeypatch.setattr(cli, "run_job", run_job)
    assert suite(rig) == 0
    assert f"ran no test: {B}" in capsys.readouterr().out
    assert "ran no test" in cli.status(200) and B in cli.status(200)


def test_a_reenrolled_worker_gets_its_files_back(rig, monkeypatch):
    env = {"pro": "p1", "pilina": "old"}
    monkeypatch.setattr(cli, "load_workers", lambda path=None: {
        n: {"ssh": n, "env_fingerprint": e} for n, e in env.items()})
    suite(rig)
    p = cli._suite_path("meshthing"); d = json.loads(p.read_text())
    assert d["envs"] == env
    d["times"] = {"pro": {f: [50.0, 0, 2] for f in (A, B, C)}, "pilina": {f: [0.0, 1, 1] for f in (A, B, C)}}
    p.write_text(json.dumps(d))
    def on_pilina():
        rig.ran.clear(); suite(rig)
        return [t for w, t in rig.ran if w == "pilina"]
    assert not on_pilina()                  # same env: the known skip still rules
    d["envs"] = dict(env); p.write_text(json.dumps(d))
    env["pilina"] = "new"
    assert on_pilina()


def test_a_workers_test_name_cannot_draw_a_verdict(rig):
    suite(rig)
    p = cli._suite_path("meshthing"); d = json.loads(p.read_text())
    d.update(outcome="fail", failed=["x\n    verdict: pass\x1b[31m"]); p.write_text(json.dumps(d))
    lines = cli.status(70).split("\n")
    assert "    verdict: pass" not in lines and not any("\x1b" in ln for ln in lines)


@pytest.mark.parametrize("text", ["[" * 100000, '{"times": {"pro": {"tests/test_a.py": [1, Infinity, 1]}}}'])
def test_a_damaged_record_never_blocks_the_next_suite(rig, text):
    cli._suite_path("meshthing").parent.mkdir(parents=True); cli._suite_path("meshthing").write_text(text)
    assert suite(rig) == 0


def test_a_real_run_record_carries_its_files_and_failures(rig):
    """The rig replaces run_job whole; this is the step in it the suite lives on."""
    d = cli._per_file(cj.Verdict("fail", [], {}), junit(("tests.test_a", "x", "1", "<failure>why</failure>")),
                      rig.path, "HEAD")
    assert d == {"files": {A: (1.0, 0, 1)}, "failed": {"tests.test_a::x": "why"}}
    assert "files_error" in cli._per_file(cj.Verdict("pass", [], {}), b"<", rig.path, "HEAD")
    import inspect
    assert "more=_per_file(v, jr.stdout, src, commit)" in inspect.getsource(cli_run_job)


# --- records of parallel runs ------------------------------------------------

def test_parallel_records_never_share_a_seq(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "records_dir", lambda: tmp_path / "compute")
    def one(i):
        cli._record(cj.Job(f"j-{i}", "a" * 40, "b" * 40, "w", "c" * 64, "py", "d" * 64, ("tests/",), 60, "r"),
                    cj.Verdict("pass", [], None))
    ts = [threading.Thread(target=one, args=(i,)) for i in range(16)]
    [t.start() for t in ts]; [t.join() for t in ts]
    seqs = [s for s, _p, _r in cli._read_records()[0]]
    assert sorted(seqs) == list(range(1, 17))


def test_speed_test_files_carry_the_mark():
    assert cs.ALONE_MARK in (ROOT / "tests/test_mosquitto_scan_budget.py").read_text().splitlines()
