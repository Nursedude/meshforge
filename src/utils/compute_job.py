"""COMPUTE-1 phase 1 — the manager's half: a job, and the judge of a witness.

A worker's result counts ONLY for its tree + env (operator 2026-12-06). The
manager states what it asks (``Job``: commit, tree, worker, the worker's
ENROLLED interpreter + env fingerprint, the agent it sent, test args); the
worker answers with a witness (``utils.compute_worker_agent``); ``verify``
accepts only when every field matches the ask AND the witness agrees with
itself and with the junit the manager fetched and re-parsed itself.

Three outcomes, never two: ``pass`` / ``fail`` (accepted) or ``refused``
(the suite result is UNKNOWN — a refusal is never read as either).

What this does NOT prove: that the worker is honest. A worker that
fabricates a consistent witness + junit passes ``verify``; catching that is a
spot-check re-run elsewhere (a later phase). Named, not hidden.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from utils.compute_worker_agent import WITNESS_SCHEMA, parse_junit

__all__ = ["Job", "Verdict", "verify", "parse_junit", "write_bundle",
           "stream_bundle", "WITNESS_SCHEMA", "valid_name", "valid_rel_path"]

_REL_PATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


def valid_name(s: str) -> bool:
    return bool(_NAME.fullmatch(s or ""))


def valid_rel_path(s: str) -> bool:
    """A home-relative worker path: plain segments, no '..', no leading '/'."""
    return bool(_REL_PATH.fullmatch(s or "")) and ".." not in s.split("/")

_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA64 = re.compile(r"^[0-9a-f]{64}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# a test selector under tests/: path segments + optional ::node ids
_TEST_ARG = re.compile(r"^tests(/[A-Za-z0-9_.-]+)*/?(::[A-Za-z0-9_\[\].-]+)*$")
MAX_TIMEOUT_S = 4 * 3600
_GIT_TIMEOUT_S = 300
_ACCEPTED_RC = {0: "pass", 1: "fail"}  # pytest: 0 all passed, 1 tests failed


@dataclass(frozen=True)
class Job:
    job_id: str
    commit: str
    tree: str
    worker: str
    env_fingerprint: str
    interpreter: str
    agent_sha256: str
    test_args: Tuple[str, ...]
    timeout_s: int
    repo: str               # which repo's tests: a verdict is about ONE repo

    def validate(self) -> "Job":
        if not _NAME.fullmatch(self.job_id or ""):
            raise ValueError(f"job_id {self.job_id!r}")
        if not _NAME.fullmatch(self.worker or ""):
            raise ValueError(f"worker {self.worker!r}")
        if not _NAME.fullmatch(self.repo or ""):
            raise ValueError(f"repo {self.repo!r}")
        for f in ("commit", "tree"):
            if not _SHA40.fullmatch(getattr(self, f) or ""):
                raise ValueError(f"{f} is not a full sha")
        for f in ("env_fingerprint", "agent_sha256"):
            if not _SHA64.fullmatch(getattr(self, f) or ""):
                raise ValueError(f"{f} is not a sha256")
        if not self.interpreter:
            raise ValueError("interpreter empty")
        if not self.test_args:
            raise ValueError("no test args")
        for a in self.test_args:
            if not _TEST_ARG.fullmatch(a) or ".." in a.split("::")[0].split("/"):
                raise ValueError(f"test arg {a!r} is not a selector under tests/")
        if (not isinstance(self.timeout_s, int) or isinstance(self.timeout_s, bool)
                or not 0 < self.timeout_s <= MAX_TIMEOUT_S):
            raise ValueError(f"timeout_s {self.timeout_s!r}")
        return self

    def to_dict(self) -> dict:
        d = asdict(self)
        d["test_args"] = list(self.test_args)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        d = dict(d)
        d["test_args"] = tuple(d["test_args"])
        return cls(**d)


#: The closed outcome vocabulary — the writer (Verdict) and every reader of a
#: verdict record share THIS constant (honest_failure_modes #5/#7).
ACCEPTED_OUTCOMES = ("pass", "fail")
OUTCOMES = ACCEPTED_OUTCOMES + ("refused", "unjudged")

#: Widest line `compute_job.py status` prints. Its consumer is the TUI's
#: whiptail textbox (backend.textbox: at least 78 columns; ~74 of text inside
#: the frame) — a longer line WRAPS there, and a wrap is how a worker's text
#: once drew a forged row (Fable r3). Kept under the frame with margin.
STATUS_WIDTH = 70
#: The widths `status --width` honours. The TUI pane refuses below the
#: minimum instead of drawing; both sides read THIS (honest_failure_modes #5).
MIN_STATUS_WIDTH, MAX_STATUS_WIDTH = 40, 400


@dataclass
class Verdict:
    # "pass" | "fail" (accepted) · "refused" · "unjudged" (write-ahead: the
    # unit was started and no verdict was written after — manager died)
    outcome: str
    reasons: List[str] = field(default_factory=list)
    counts: Optional[dict] = None

    @property
    def accepted(self) -> bool:
        return self.outcome in ACCEPTED_OUTCOMES

    def line(self) -> str:
        if not self.accepted:
            return (f"{self.outcome.upper()} — suite result UNKNOWN: "
                    + "; ".join(self.reasons))
        c = self.counts or {}
        return (f"ACCEPTED {self.outcome.upper()} — {c.get('tests')} tests, "
                f"{c.get('failures')} failed, {c.get('errors')} errors, "
                f"{c.get('skipped')} skipped")


_WITNESS_FIELDS = ("schema", "job_id", "commit", "tree", "dirty",
                   "interpreter", "env_fingerprint", "agent_sha256", "rc",
                   "junit_sha256", "junit")


def verify(job: Job, witness, junit: Optional[bytes]) -> Verdict:
    """Accept only a witness that matches ``job`` and agrees with ``junit``
    (the bytes the MANAGER fetched — re-parsed here, never trusted)."""
    if not isinstance(witness, dict):
        return Verdict("refused", ["witness is not an object"])
    missing = [f for f in _WITNESS_FIELDS if f not in witness]
    if missing:
        return Verdict("refused", [f"witness lacks {', '.join(missing)}"])
    extra = sorted(set(witness) - set(_WITNESS_FIELDS))
    why: List[str] = []
    if extra:
        why.append(f"witness has unknown field(s) {', '.join(map(str, extra))}")
    if type(witness["schema"]) is not int or witness["schema"] != WITNESS_SCHEMA:
        why.append(f"schema {witness['schema']!r} != {WITNESS_SCHEMA}")
    for f, label in (("job_id", "job id"), ("commit", "commit"),
                     ("tree", "tree"), ("interpreter", "interpreter"),
                     ("env_fingerprint", "env"),
                     ("agent_sha256", "agent")):
        if witness[f] != getattr(job, f):
            why.append(f"{label} differs from the job (wrong {label})")
    if witness["dirty"] is not False:
        why.append("checkout was not clean")
    rc = witness["rc"]
    if not isinstance(rc, int) or isinstance(rc, bool):
        why.append(f"rc {rc!r} is not an exit code")
    elif rc not in _ACCEPTED_RC:
        why.append(f"pytest rc {rc} is not a completed run (0/1)")
    counts = None
    if not junit:
        why.append("junit missing")
    else:
        if hashlib.sha256(junit).hexdigest() != witness["junit_sha256"]:
            why.append("junit bytes differ from the witnessed hash")
        try:
            counts = parse_junit(junit)
        except ValueError as e:
            why.append(str(e))
    if counts is not None:
        wj = witness["junit"]
        if (not isinstance(wj, dict) or set(wj) != set(counts)
                or any(type(wj[k]) is not int for k in counts) or wj != counts):
            why.append("witnessed counts differ from the junit")
        bad = counts["failures"] + counts["errors"]
        # each part is bounded by `tests`; their SUM is not (Fable r3 measured
        # a case failing in call AND erroring in teardown = ONE testcase
        # carrying both — failures+errors > tests on an honest run)
        # pytest's invariant (Fable r4, 31 real shapes): a case is skipped
        # OR ran; a ran case may carry a failure AND an error
        if counts["skipped"] + max(counts["failures"], counts["errors"]) \
                > counts["tests"]:
            why.append("junit counts are impossible (skipped + max(failures, "
                       "errors) exceeds tests)")
        if counts["tests"] - counts["skipped"] <= 0:
            why.append("no test executed (zero tests, or every test skipped)")
        if rc == 0 and bad:
            why.append(f"rc 0 but junit has {bad} failures/errors")
        if rc == 1 and not bad:
            why.append("rc 1 but junit has no failures/errors")
    if why:
        return Verdict("refused", why, counts)
    return Verdict(_ACCEPTED_RC[rc], [], counts)


@contextlib.contextmanager
def _temp_ref(repo: Path, commit: str, job_tag: str):
    """``git bundle`` refuses a bare sha: point a ``refs/compute/`` ref at
    it for the bundle's lifetime, and always remove it."""
    if not _SHA40.fullmatch(commit) or not _NAME.fullmatch(job_tag):
        raise ValueError("bundle needs a full sha and a plain tag")
    ref = f"refs/compute/{job_tag}"

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True,
                       capture_output=True, timeout=_GIT_TIMEOUT_S)

    git("update-ref", ref, commit)
    try:
        yield ref
    finally:
        # check=False: a failed cleanup must never mask the real error (r1);
        # a leftover ref is harmless and visible in `git for-each-ref`
        subprocess.run(["git", "update-ref", "-d", ref], cwd=repo,
                       capture_output=True, timeout=_GIT_TIMEOUT_S)


def write_bundle(repo: Path, commit: str, out: Path, *, job_tag: str) -> None:
    """Bundle ``commit`` (full history) into the file ``out``."""
    with _temp_ref(repo, commit, job_tag) as ref:
        subprocess.run(["git", "bundle", "create", "--quiet", str(out), ref],
                       cwd=repo, check=True, capture_output=True,
                       timeout=_GIT_TIMEOUT_S)


def stream_bundle(repo: Path, commit: str, sink: List[str], *, job_tag: str,
                  timeout_s: int = _GIT_TIMEOUT_S) -> None:
    """Pipe the bundle straight into ``sink`` (an ssh argv) — nothing is
    written on the manager's card. Raises if either side fails."""
    with _temp_ref(repo, commit, job_tag) as ref, \
            tempfile.TemporaryFile() as git_err:
        src = subprocess.Popen(["git", "bundle", "create", "--quiet", "-", ref],
                               cwd=repo, stdout=subprocess.PIPE,
                               stderr=git_err)
        try:
            dst = subprocess.run(sink, stdin=src.stdout, capture_output=True,
                                 timeout=timeout_s)
        except BaseException:
            src.kill()           # the sink is gone: never wait out git (r1)
            src.wait(timeout=10)
            raise
        finally:
            if src.stdout:
                src.stdout.close()
        try:
            src_rc = src.wait(timeout=30)
        except subprocess.TimeoutExpired:
            src.kill()
            src_rc = src.wait(timeout=10)
        if src_rc != 0 or dst.returncode != 0:
            git_err.seek(0)
            raise RuntimeError(
                f"bundle transfer failed (git rc {src_rc}: "
                f"{git_err.read(300).decode(errors='replace').strip()}; "
                f"sink rc {dst.returncode}: "
                f"{dst.stderr.decode(errors='replace').strip()[:200]})")
