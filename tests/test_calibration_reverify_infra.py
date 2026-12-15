"""calibration_reverify.sh must never mint a verdict from a run that proved nothing.

Adversarial review 2026-07-31, finding 1: a suite step that did not RUN (the
classifier missing / not executable) fell through the tri-state to
``code_exit=1`` — and ``rederive_and_persist`` flipped every open claim on
HEAD to **broke** from a run that verified nothing.

2026-12-14: the suite now runs through ``scripts/run_suite.sh --wait`` (the
one launcher — private TMPDIR, one suite at a time, mid-run edit = VOID); the
classifier lives inside it (pinned by tests/test_run_suite.py). The same
invariant now reads against the LAUNCHER's contract: refused (3) or not run
(126/127/…) → exit 3, no verdict; UNKNOWN (2), VOID (5) or a code/word
disagreement → claims stay open; only 0+PASS holds and 1+FAIL breaks.

These drive the real script end-to-end against a sandbox repo with a STUB
launcher (``CR_RUN_SUITE``) — a real one would start a systemd unit, and the
outer suite holds the run lock anyway. The ledger is confined via
``CALIBRATION_LEDGER_PATH``.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "calibration_reverify.sh"

STUB = """#!/usr/bin/env bash
printf 'MF_REPO_ROOT=%s\\nMF_PYTEST_PY=%s\\nARGS=%s\\n' "${MF_REPO_ROOT:-}" "${MF_PYTEST_PY:-}" "$*" > "$FAKE_RS_REC"
[ "$FAKE_RS_RC" = 3 ] && { echo "run_suite: REFUSED — a suite is running" >&2; exit 3; }
[ "${FAKE_RS_NO_ID:-}" = 1 ] || echo "run_suite: id=t1  verdict: /x/t1/verdict  log: /x/t1/log" >&2
[ -n "${FAKE_RS_OUT:-}" ] && echo "$FAKE_RS_OUT"
exit "$FAKE_RS_RC"
"""


def _make_sandbox_repo(tmp):
    """A minimal repo the script can fully traverse: git HEAD, a stub lint,
    and a stub launcher OUTSIDE the repo (so the tree stays clean)."""
    repo = Path(tmp) / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "tests" / "test_trivial.py").write_text("def test_ok():\n    assert True\n")
    (repo / "scripts" / "lint.py").write_text("print('stub lint ok')\n")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "commit", "-qm", "seed"]):
        subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True,
                       timeout=30)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=30,
                          check=True).stdout.strip()
    stub = Path(tmp) / "run_suite.sh"
    stub.write_text(STUB)
    stub.chmod(0o755)
    return repo, head


def _seed_ledger(tmp, head):
    """One open VERIFIED claim on the sandbox HEAD — the thing at stake."""
    ledger = Path(tmp) / "ledger.jsonl"
    ledger.write_text(json.dumps({
        "kind": "claim", "id": "cafe00000001", "ts": 1.0,
        "session_id": None, "model_id": None, "source": "manual",
        "claim_class": "completion", "claim_text": "seed claim",
        "evidence": "seeded for test", "head_full": head, "status": "open",
    }) + "\n")
    return ledger


def _run(repo, ledger, rc, out, launcher=None, no_id=False):
    tmp = repo.parent
    env = dict(
        os.environ,
        MESHFORGE_REPO=str(repo),
        CALIBRATION_LEDGER_PATH=str(ledger),
        # The heredoc inserts <sandbox>/src on sys.path, which has no
        # mini_dudeai — point python at the real package explicitly.
        PYTHONPATH=str(REPO_ROOT / "src"),
        # Pin the interpreter to the one RUNNING this suite (run 30670815668:
        # a pytest-less system python on a CI runner minted a false broke).
        MESHFORGE_PYTHON=sys.executable,
        CR_RUN_SUITE=str(launcher or tmp / "run_suite.sh"),
        FAKE_RS_RC=str(rc), FAKE_RS_OUT=out, FAKE_RS_REC=str(tmp / "rs.rec"),
        FAKE_RS_NO_ID="1" if no_id else "",
        # the UNKNOWN-run counter lives here, never in the real state dir
        CR_STATE_DIR=str(tmp / "state"),
    )
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True,
                          text=True, timeout=300)


def _verdicts(ledger):
    return [json.loads(line) for line in ledger.read_text().splitlines()
            if json.loads(line).get("kind") == "verdict"]


class _Sandbox(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = self._td.name
        self.repo, self.head = _make_sandbox_repo(self.tmp)
        self.ledger = _seed_ledger(self.tmp, self.head)

    def tearDown(self):
        self._td.cleanup()


class TestANonRunWritesNoVerdict(_Sandbox):
    """A launcher that did not run the suite is an infra failure (exit 3),
    never a code verdict."""

    def test_missing_launcher_exits_3_and_flips_nothing(self):
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed",
                 launcher=Path(self.tmp) / "nope.sh")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("did not run", r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])

    def test_non_executable_launcher_exits_3_and_flips_nothing(self):
        os.chmod(Path(self.tmp) / "run_suite.sh", stat.S_IRUSR | stat.S_IWUSR)
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])

    def test_a_refused_launch_exits_3_and_flips_nothing(self):
        r = _run(self.repo, self.ledger, 3, "")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("REFUSED", r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])

    def test_a_killed_launcher_exits_3_and_flips_nothing(self):
        r = _run(self.repo, self.ledger, 137, "")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])


class TestALauncherThatRanNothingIsADeadJob(_Sandbox):
    """Fable review 12-14 (reproduced): run_suite's systemd-run-failed exit is
    2 with no `run_suite: id=` line, and a launcher syntax error is 2 with no
    output — both read as "ran, UNKNOWN" and the job exited 0, so cron_verdict
    recorded OK over a job that never ran a suite. No unit named, or no
    verdict word → exit 3, no verdict."""

    def _assert_dead(self, rc, out, no_id):
        r = _run(self.repo, self.ledger, rc, out, no_id=no_id)
        self.assertEqual(r.returncode, 3, (rc, out, r.stderr, r.stdout))
        self.assertEqual(_verdicts(self.ledger), [])

    def test_systemd_run_failed(self):
        self._assert_dead(2, "UNKNOWN systemd-run failed (rc 1)", True)

    def test_silent_rc2(self):
        self._assert_dead(2, "", True)

    def test_rc1_with_no_verdict_word(self):
        self._assert_dead(1, "", False)

    def test_rc0_with_no_verdict_word(self):
        self._assert_dead(0, "", False)

    def test_a_pass_word_without_a_named_unit_is_not_a_run(self):
        self._assert_dead(0, "PASS 1 passed", True)


class TestNotAVerdictLeavesClaimsOpen(_Sandbox):
    """UNKNOWN, VOID, and a code/word disagreement ran but proved nothing about
    HEAD: the job completes (exit 0) and mints NO held/broke."""

    def _assert_open(self, rc, out):
        r = _run(self.repo, self.ledger, rc, out)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(_verdicts(self.ledger), [], (rc, out, self.ledger.read_text()))

    def test_unknown(self):
        self._assert_open(2, "UNKNOWN interrupted — not a verdict")

    def test_void(self):
        self._assert_open(5, "VOID the tree changed during the run")

    def test_exit_0_beside_fail_word(self):
        self._assert_open(0, "FAIL 1 failed")


    def test_exit_1_beside_pass_word(self):
        self._assert_open(1, "PASS 1 passed")


class TestDirtyTreeMintsNoVerdict(_Sandbox):
    """Finding 11 (2026-09-09): an untracked file → no verdict, claim open."""

    def test_untracked_file_leaves_the_claim_open(self):
        (self.repo / "tests" / "test_uncommitted.py").write_text("def test_x():\n    assert True\n")
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("dirty", r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])


class TestVerdictsStillFlow(_Sandbox):
    """The guard must not break the job it guards."""

    def test_green_run_holds_the_claim_via_reverify_instrument(self):
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        vs = _verdicts(self.ledger)
        self.assertEqual(len(vs), 1, self.ledger.read_text())
        self.assertEqual(vs[0]["outcome"], "held")
        self.assertIn("calibration_reverify", vs[0]["detail"])
        self.assertIn("suite=PASS", vs[0]["detail"])

    def test_red_run_breaks_the_claim(self):
        r = _run(self.repo, self.ledger, 1, "FAIL 1 failed")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        vs = _verdicts(self.ledger)
        self.assertEqual([v["outcome"] for v in vs], ["broke"], self.ledger.read_text())

    def test_the_launcher_runs_this_repo_with_this_interpreter(self):
        _run(self.repo, self.ledger, 0, "PASS 1 passed")
        rec = (Path(self.tmp) / "rs.rec").read_text().splitlines()
        self.assertIn(f"MF_REPO_ROOT={self.repo}", rec)
        self.assertIn(f"MF_PYTEST_PY={sys.executable}", rec)
        self.assertIn("ARGS=--wait", rec)


class TestAnUnknownRunIsNotSilentForever(_Sandbox):
    """Operator 12-14: an OOM kill stays UNKNOWN for the code claim — so a
    suite that is UNKNOWN EVERY night must not read OK forever. One UNKNOWN
    is exit 0 (alarm on a run, not an event); the 2nd in a row is exit 4
    (cron_verdict FAIL(4)) naming the cause; a real verdict resets the run."""

    OOM = "UNKNOWN OOM-killed under the unit's MemoryMax (oom_kill 0→1; pytest exit 1) — not a verdict about the code"

    def _counter(self):
        f = Path(self.tmp) / "state" / "calibration_reverify_unknown_run"
        return f.read_text().strip() if f.exists() else None

    def test_one_unknown_is_quiet_two_in_a_row_fail(self):
        r1 = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self._counter(), "1")
        self.assertIn("no-verdict run 1/2", r1.stderr)
        r2 = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r2.returncode, 4, r2.stderr)
        self.assertIn("OOM-killed", r2.stderr)
        self.assertIn("2 no-verdict nights in a row", r2.stderr)
        self.assertEqual(_verdicts(self.ledger), [], "an UNKNOWN run minted a verdict")

    def test_void_counts_toward_the_run(self):
        _run(self.repo, self.ledger, 5, "VOID the tree changed during the run")
        r = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r.returncode, 4, r.stderr)

    def test_a_real_verdict_resets_the_run(self):
        _run(self.repo, self.ledger, 2, self.OOM)
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._counter(), "0")
        r = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._counter(), "1")

    def test_a_garbage_counter_restarts_the_run_never_invents_one(self):
        st = Path(self.tmp) / "state"
        st.mkdir()
        (st / "calibration_reverify_unknown_run").write_text("not-a-number\n")
        r = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._counter(), "1")

    def test_a_dirty_morning_counts_never_resets(self):
        # Fable 12-14 (reproduced): UNKNOWN, dirty+PASS, UNKNOWN read 0,0,0
        # with the counter 1,0,1 — a dirty morning hid the run.
        _run(self.repo, self.ledger, 2, self.OOM)
        (self.repo / "tests" / "test_uncommitted.py").write_text("def test_x():\n    pass\n")
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("tree dirty", r.stderr)
        self.assertEqual(_verdicts(self.ledger), [])

    def test_two_dirty_mornings_page(self):
        (self.repo / "tests" / "test_uncommitted.py").write_text("def test_x():\n    pass\n")
        self.assertEqual(_run(self.repo, self.ledger, 0, "PASS 1 passed").returncode, 0)
        self.assertEqual(_run(self.repo, self.ledger, 0, "PASS 1 passed").returncode, 4)

    def test_an_unwritable_counter_fails_at_once_on_a_no_verdict_night(self):
        # reproduced: rc 0,0,0,0 with "run 1/2" every night — silent forever
        st = Path(self.tmp) / "state"
        st.write_text("a FILE where the state DIR should be\n")
        r = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("unwritable", r.stderr)

    def test_an_unwritable_counter_on_a_verdict_night_is_still_a_verdict(self):
        st = Path(self.tmp) / "state"
        st.write_text("x\n")
        r = _run(self.repo, self.ledger, 0, "PASS 1 passed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([v["outcome"] for v in _verdicts(self.ledger)], ["held"])

    def test_a_leading_zero_counter_is_base_ten(self):
        st = Path(self.tmp) / "state"
        st.mkdir()
        (st / "calibration_reverify_unknown_run").write_text("08\n")
        r = _run(self.repo, self.ledger, 2, self.OOM)
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertEqual(self._counter(), "9")

    def test_a_not_run_does_not_touch_the_run(self):
        # exit 3 (nothing ran) is its own FAIL already; it neither extends nor resets
        _run(self.repo, self.ledger, 2, self.OOM)
        r = _run(self.repo, self.ledger, 3, "")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(self._counter(), "1")


if __name__ == "__main__":
    unittest.main()
