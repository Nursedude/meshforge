#!/usr/bin/env python3
"""COMPUTE-1 phase 1 — run a test job on a radio-less worker; accept the
result ONLY for its tree + env (operator 2026-12-06).

  compute_job.py status                       workers + last verdict each
  compute_job.py enroll NAME --ssh HOST --python REL --root REL
  compute_job.py run NAME [--repo PATH] [--commit REV] [--timeout S] [TEST ...]
  compute_job.py suite [--repo PATH] [--commit REV] [--timeout S]

enroll copies the agent to the worker and records the interpreter + env
fingerprint the worker MEASURES (in pytest's own env). A job is judged
against that record: a venv that changed since enroll is REFUSED until the
operator re-enrolls — a result counts only for the env it was asked for.
run measures the env first: a changed one is refused before the job starts.
enroll refuses a worker without systemd linger (the job unit would die with
the ssh session that started it).

--repo runs a sister repo's tests (MeshAnchor: --repo /opt/meshanchor) on the
same workers; its name is on the record and in status.

run streams a git bundle of COMMIT over ssh (a real checkout, never an
archive), starts the agent as a transient user unit (nice 19, ionice idle,
SIGINT on stop), waits with a deadline, fetches witness + junit, and judges
them with ``utils.compute_job.verify``. Once the unit is started, ANY way
out (deadline, ssh stall, Ctrl-C, crash) stops the unit, writes a refused
record and prunes the worker's old job dirs.

suite runs EVERY test file the commit holds, split over all workers that
answer, by the times measured on them before; then the files that measure
speed, alone. Each part is a ``run`` with its own record. It passes only when
every part passed and every file is in a result. One suite at a time: a second
one waits.

Exit (run, suite): 0 ACCEPTED PASS · 1 ACCEPTED FAIL · 2 REFUSED / UNKNOWN (no
witness, transport failure, deadline, ANY unexpected error) — UNKNOWN is
never a pass and never a fail. Worker paths are HOME-RELATIVE on the
worker. The witness proves consistency, not honesty (see utils.compute_job).
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

try:
    from utils import compute_job as cj  # noqa: E402
    from utils import compute_suite as cs  # noqa: E402
    from utils import compute_worker_agent as agent  # noqa: E402
    from utils.paths import get_real_user_home  # noqa: E402
except Exception as _imp:  # noqa: BLE001 — a broken tree is UNKNOWN (2),
    # never a traceback's exit 1, which reads as ACCEPTED FAIL (r2 N2)
    try:
        if sys.stderr is not None:
            print(f"UNKNOWN — import failed: {type(_imp).__name__}: {_imp}",
                  file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001
        pass
    os._exit(2)   # no exit-time flush can turn this into 120 (r5 N5)

SSH_TIMEOUT_S = 60
POLL_S = 15
DEADLINE_SLACK_S = 600
#: more than one suite's parts on a worker, or a part that ends would prune one
#: that still runs (review r1)
KEEP_REMOTE_JOBS = 40
KEEP_LOCAL_RECORDS = 50
DEFAULT_TIMEOUT_S = 3600
SUITE_STAGGER_S = 3     # starting all parts at once overloads ssh on the worker
# an ssh_config alias or hostname — never anything ssh could parse as an option
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")


def config_path() -> Path:
    return get_real_user_home() / ".config" / "meshforge" / "compute_workers.json"


def records_dir() -> Path:
    return get_real_user_home() / ".local" / "state" / "meshforge" / "compute"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _absent_for_real(path: Path) -> None:
    """Raise unless ``path`` is absent because NOTHING is there. A dangling
    or looping symlink, or a non-directory, at the path or any ancestor
    means the file is unreachable — reading that as "no workers" or "no job
    judged yet" is the absence-as-evidence defect (Fable r3 N7, r4 N2)."""
    for p in (path, *path.parents):
        if p.is_symlink() and not p.exists():
            raise ValueError(f"{p}: symlink that resolves to nothing")
        if p != path and p.exists() and not p.is_dir():
            raise NotADirectoryError(f"{p}: not a directory")


def load_workers(path=None) -> dict:
    path = path or config_path()
    if not path.exists():
        _absent_for_real(path)   # else unreachable, never "no workers"
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level is not an object")
    workers = data.get("workers")
    if not isinstance(workers, dict):
        raise ValueError(f"{path}: 'workers' is not an object")
    return workers


def save_workers(workers: dict, path=None) -> None:
    _write_atomic(path or config_path(),
                  json.dumps({"workers": workers}, indent=2, sort_keys=True))


def check_host(host) -> str:
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        raise ValueError(f"ssh host {host!r} is not a plain host/alias")
    return host


def _ssh_argv(host: str, remote: str):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--",
            check_host(host), remote]


def ssh(host: str, remote: str, *, data: bytes = None, timeout=SSH_TIMEOUT_S):
    # r6 N4: never the manager's stdin (a `while read` loop would be drained)
    io = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(_ssh_argv(host, remote), capture_output=True,
                          timeout=timeout, **io)


def _h(rel: str) -> str:
    """A validated home-relative worker path, as a remote shell word."""
    if not cj.valid_rel_path(rel):
        raise ValueError(f"worker path {rel!r} is not a plain home-relative path")
    return '"$HOME"/' + shlex.quote(rel)


def _check(r, what):
    if r.returncode != 0:
        raise RuntimeError(f"{what}: rc {r.returncode}: "
                           f"{r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout


# --- the ONE exit seam (r4 N3 → r5 I1 → r6 I1: the same KIND three times —
# something AFTER the code was chosen changed it). The code is decided once;
# streams are flushed best-effort; os._exit ends the process, so no
# exit-time flush, atexit or None stream can run after the decision.

def _say(msg: str, err: bool = False) -> None:
    """Print that never changes an outcome or a live stream. A closed fd is a
    None stream → skipped, never redirected to the other fd (r6 N3); an
    encoding the text cannot use → escaped, never blanked (r6 N2)."""
    stream = sys.stderr if err else sys.stdout
    if stream is None:
        return
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        try:
            print(msg.encode("ascii", "backslashreplace").decode("ascii"),
                  file=stream, flush=True)
        except Exception:  # noqa: BLE001 — output never decides anything
            pass
    except Exception:  # noqa: BLE001 — a dead stream (OSError, ValueError)
        pass


def _exit_with(rc: int) -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            if s is not None:
                s.flush()
        except BaseException:  # noqa: BLE001 — nothing here may change rc
            pass
    os._exit(rc)


def _entry(argv=None) -> int:
    """main() under the seam: argparse's SystemExit (help 0, usage 2) and
    ANY escape become a code here, never a traceback's 1."""
    try:
        return main(argv)
    except SystemExit as e:
        return e.code if e.code in (0, 2) else 2
    except BaseException:  # noqa: BLE001 — UNKNOWN, never ACCEPTED FAIL
        return 2

#: the agent's fingerprint child runs `python -P` (3.11+)
MIN_PYTHON = (3, 11)


def _put(host, rel, data: bytes):
    _check(ssh(host, f"cat > {_h(rel)}", data=data), f"upload {rel}")


def _measure_env(host, python, agent_rel) -> dict:
    """What the worker's env IS now, by the agent copy at ``agent_rel``."""
    fp = json.loads(_check(ssh(host, f"{_h(python)} -I {_h(agent_rel)}"
                               " fingerprint", timeout=180), "fingerprint"))
    if not isinstance(fp, dict):
        raise ValueError("fingerprint answer is not an object")
    return fp


def _env_changed(job, fp) -> list:
    """Reasons the measured env is not the enrolled one; [] = the same. Asked
    BEFORE the run: ``cj.verify`` still judges the env the run itself saw."""
    why = [f"{label} on {job.worker} is "
           f"{repr(fp[key])[:80]}, enrolled {want!r}"
           for key, label, want in (
               ("interpreter", "interpreter", job.interpreter),
               ("env_fingerprint", "env", job.env_fingerprint))
           if fp[key] != want]
    return why and [*why, "nothing was run; if the change was meant, enroll "
                    "the worker again"]


def enroll(name, host, python, root) -> dict:
    check_host(host)
    for label, v in (("python", python), ("root", root)):
        if not cj.valid_rel_path(v):
            raise ValueError(f"{label} {v!r} must be home-relative")
    if not cj.valid_name(name):
        raise ValueError(f"worker name {name!r}")
    linger = _check(ssh(host, 'loginctl show-user "$USER" -p Linger --value'),
                    "linger check").decode().strip()
    if linger != "yes":
        raise RuntimeError(f"Linger={linger or '?'} on {host}: a job unit would "
                           "stop when the ssh session that started it closes "
                           "(`sudo loginctl enable-linger <user>` on the worker)")
    _check(ssh(host, f"mkdir -p {_h(root)}"), "mkdir root")
    _put(host, f"{root}/{agent.AGENT_NAME}", Path(agent.__file__).read_bytes())
    fp = _measure_env(host, python, f"{root}/{agent.AGENT_NAME}")
    try:
        ver = tuple(int(x) for x in fp["interpreter"].split()[1].split(".")[:2])
    except (KeyError, IndexError, ValueError, AttributeError):
        ver = ()
    if ver < MIN_PYTHON:
        raise RuntimeError(f"worker interpreter {fp.get('interpreter')!r}: the "
                           "agent needs Python 3.11+ (`python -P`)")
    if fp.get("agent_sha256") != agent.self_sha256():
        raise RuntimeError("worker's agent copy differs from ours")
    entry = {"ssh": host, "python": python, "root": root,
             "interpreter": fp["interpreter"],
             "env_fingerprint": fp["env_fingerprint"],
             "enrolled_at": int(time.time())}
    workers = load_workers()
    workers[name] = entry
    save_workers(workers)
    return entry


def _repo_root(path) -> Path:
    """The checkout ``--repo`` names. Its ROOT exactly: from a subdirectory
    git answers for the parent, and the job would be about another repo than
    the one the record names."""
    root = Path(path).resolve()
    r = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise ValueError(f"--repo {root}: {r.stderr.strip()[:200]}")
    if Path(r.stdout.strip()).resolve() != root:
        raise ValueError(f"--repo {root} is inside {r.stdout.strip()}, "
                         "not a checkout root")
    return root


def _rev(rev: str, repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "--verify", rev], cwd=repo,
                          check=True, capture_output=True, text=True,
                          timeout=30).stdout.strip()


def _new_job_id(commit: str) -> str:
    """Wall clock for the reader, random suffix for uniqueness: two runs in
    one second never share a temp ref, a unit name or a job dir."""
    return (f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{commit[:12]}"
            f"-{os.urandom(3).hex()}")


def _read_records():
    """(records in WRITE order, unreadable count). Order is the record's own
    ``seq`` — never the wall-clock job id (RTC-less boxes step backward)."""
    d = records_dir()
    good, bad = [], 0
    try:
        # listdir, not glob: glob SWALLOWS a permission error or a regular
        # file in the way, and every row would read "no job judged yet"
        # (Fable r3 P4). Only a truly absent dir means "no records".
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        _absent_for_real(d)
        names = []
    for p in (d / n for n in names if n.endswith(".json")):
        try:
            # a FIFO or device named *.json would block read_text forever
            # and freeze the pane to its timeout (Fable r4 N8)
            if not stat.S_ISREG(p.lstat().st_mode):
                raise ValueError("not a regular file")
            rec = json.loads(p.read_text())
            seq = rec.get("seq")
            # bool IS an int in Python — `seq: true` is not a sequence number
            if not isinstance(seq, int) or isinstance(seq, bool):
                raise ValueError("no seq")
            good.append((seq, p, rec))
        except (ValueError, OSError, AttributeError, RecursionError):
            # RecursionError: one pathologically nested file is counted,
            # never a crash that hides every worker (Fable r2 N4)
            bad += 1
    good.sort(key=lambda t: t[0])
    return good, bad


@contextlib.contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="ascii") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _record(job: cj.Job, verdict: cj.Verdict, note: str = "", more=None) -> Path:
    """One writer at a time: two parallel runs once took the same ``seq``."""
    with _locked(records_dir() / ".lock"):
        return _record_locked(job, verdict, note, more or {})


def _record_locked(job, verdict, note, more) -> Path:
    recs, _ = _read_records()
    seq = (recs[-1][0] + 1) if recs else 1
    p = records_dir() / f"{job.job_id}.json"
    _write_atomic(p, json.dumps({
        **more, "seq": seq, "job": job.to_dict(), "outcome": verdict.outcome,
        "reasons": verdict.reasons, "counts": verdict.counts, "note": note,
        "judged_at": int(time.time())}, sort_keys=True))
    # r4 N4: prune OTHERS only, counted after the write — a verdict never
    # unlinks itself. Fable r6: never a worker's NEWEST record either — a
    # busy worker pruning a quiet one's last verdict made it read "no job
    # judged yet". The oldest UNPROTECTED records go first; KEEP_LOCAL_RECORDS
    # remain (more only if there are more workers than that).
    recs = _read_records()[0]
    newest = {}
    for _s, old, r in recs:
        try:
            newest[r["job"]["worker"]] = old
        except (KeyError, TypeError):
            pass
    keep = set(newest.values())
    others = [old for _, old, _r in recs if old != p and old not in keep]
    for old in others[:max(0, len(recs) - KEEP_LOCAL_RECORDS)]:
        old.unlink(missing_ok=True)
    return p


def _test_files(src: Path, commit: str) -> list:
    out = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", commit, "tests/"],
                         cwd=src, check=True, capture_output=True, timeout=30).stdout
    return [f for f in out.decode("utf-8", "replace").split("\0") if cs.is_test_file(f)]


def _per_file(v, junit, src, commit) -> dict:
    """For the record: what each file did and which tests failed. Never costs a
    verdict; without it the suite calls the part's files missing."""
    if not v.accepted:
        return {}
    try:
        files, failed = cs.per_file(junit, _test_files(src, commit))
        return {"files": files, "failed": failed}
    except Exception as e:  # noqa: BLE001
        return {"files_error": f"{type(e).__name__}: {e}"[:200]}


def _unit_state(host, unit) -> str:
    try:
        r = ssh(host, "systemctl --user show -p ActiveState --value "
                      f"{shlex.quote(unit)}")
    except (subprocess.TimeoutExpired, OSError):
        return "unreachable"
    return r.stdout.decode().strip() if r.returncode == 0 else "unreachable"


def _stop_unit(host, unit) -> str:
    try:
        r = ssh(host, f"systemctl --user kill -s INT {shlex.quote(unit)}")
        return "SIGINT sent" if r.returncode == 0 else f"SIGINT rc {r.returncode}"
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"SIGINT not sent ({type(e).__name__}) — unit may still run"


def _prune_remote(host, root) -> str:
    try:
        r = ssh(host, f"ls -1 {_h(root + '/jobs')}")
        if r.returncode != 0:
            return f"prune: ls rc {r.returncode}"
        names = sorted(n for n in r.stdout.decode().split() if cj.valid_name(n))
        for n in names[:-KEEP_REMOTE_JOBS]:
            ssh(host, f"rm -rf -- {_h(root + '/jobs/' + n)}")
        return ""
    except Exception as e:  # noqa: BLE001 — housekeeping never discards a
        # verdict (r4 N5: non-UTF-8 `ls` raised out of `finally`)
        return f"prune failed ({type(e).__name__})"


#: a fetched file that does not exist — from our OWN probe, never from cat's
#: localized stderr (r3 N4); ssh's failure is 255, a read error anything else
_ABSENT_RC = 3


def _fetch(host, rel):
    p = _h(rel)
    return ssh(host, f"test -e {p} || exit {_ABSENT_RC}; cat {p}")


class Aborted(BaseException):
    """SIGHUP/SIGTERM turned into an exception, so the abort path runs."""


@contextlib.contextmanager
def _signals_raise():
    """r3 I2: a closed terminal (HUP) or a stopped wrapper unit (TERM) takes
    the same path as Ctrl-C: stop the unit, record the refusal. Only the FIRST
    signal raises: a second one (a session that ends sends TERM and HUP
    together) would cut that clean-up short and leave the units running."""
    stopping = []

    def _raise(signum, _frame):
        if stopping:
            return
        stopping.append(signum)
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise Aborted(signal.Signals(signum).name)

    sigs = [signal.SIGTERM]
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        sigs.append(signal.SIGINT)
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        sigs.append(signal.SIGHUP)   # r4 N2: `nohup` means survive a HUP
    old = {s: signal.signal(s, _raise) for s in sigs}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def run_job(name, commit_rev, tests, timeout_s, *, repo=None,
            wait=threading.Event().wait):
    workers = load_workers()
    if name not in workers:
        raise ValueError(f"worker {name!r} is not enrolled "
                         f"({', '.join(workers) or 'no workers configured'})")
    w = workers[name]
    host = check_host(w.get("ssh"))
    root = w.get("root")
    src = REPO if repo is None else _repo_root(repo)
    commit = _rev(f"{commit_rev}^{{commit}}", src)
    job = cj.Job(job_id=_new_job_id(commit),
                 commit=commit, tree=_rev(f"{commit}^{{tree}}", src), worker=name,
                 env_fingerprint=w.get("env_fingerprint"),
                 interpreter=w.get("interpreter"),
                 agent_sha256=agent.self_sha256(),
                 test_args=tuple(tests or ("tests/",)),
                 timeout_s=timeout_s, repo=src.name).validate()
    jobrel = f"{root}/jobs/{job.job_id}"
    _h(jobrel), _h(w.get("python"))          # validate before anything leaves
    unit = f"mf-compute-{job.job_id}"
    started, outcome = False, None
    try:
        _check(ssh(host, f"mkdir -p {_h(jobrel)}"), "mkdir jobdir")
        _put(host, f"{jobrel}/{agent.AGENT_NAME}",
             Path(agent.__file__).read_bytes())
        changed = _env_changed(job, _measure_env(
            host, w["python"], f"{jobrel}/{agent.AGENT_NAME}"))
        if changed:
            v = cj.Verdict("refused", changed)
            outcome = (v, "env")
            return job, v, _record(job, v, "env")
        cj.stream_bundle(
            src, commit,
            _ssh_argv(host, f"cat > {_h(jobrel + '/' + agent.BUNDLE_NAME)}"),
            job_tag=job.job_id)
        _put(host, f"{jobrel}/{agent.JOB_NAME}",
             json.dumps(job.to_dict()).encode())
        # r2 I4 / r3 I2 (same kind twice → the SEAM): from the moment the
        # start call is SENT the unit may exist. (1) a write-ahead "unjudged"
        # record survives any manager death (SIGKILL, power) and status SAYS
        # it; (2) RuntimeMaxSec bounds the unit ON THE WORKER, whatever
        # becomes of the manager; (3) every exit we CAN see sends the stop.
        _record(job, cj.Verdict("unjudged", [
            "unit started; no verdict written after (manager stopped before "
            "judging?)"]), "write-ahead")
        started = True
        _check(ssh(host, "systemd-run --user --collect --quiet "
                         f"--unit {shlex.quote(unit)} -p KillSignal=SIGINT "
                         f"-p RuntimeMaxSec={timeout_s + DEADLINE_SLACK_S} "
                         "-p WorkingDirectory=~ nice -n 19 ionice -c 3 "
                         f"{_h(w['python'])} -I "
                         f"{_h(jobrel + '/' + agent.AGENT_NAME)} "
                         f"run --jobdir {_h(jobrel)}"), "start unit")
        _say(f"started {unit} on {name} ({host}) for {src.name} {commit[:12]}")
        deadline = time.monotonic() + timeout_s + DEADLINE_SLACK_S
        state = "active"
        while time.monotonic() < deadline:
            wait(POLL_S)
            state = _unit_state(host, unit)
            if state in ("inactive", "failed"):
                break
        else:
            v = cj.Verdict("refused", [f"deadline passed, unit last {state!r}; "
                                       f"{_stop_unit(host, unit)}"])
            outcome = (v, "deadline")
            return job, v, _record(job, v, "deadline")
        wr = _fetch(host, jobrel + '/' + agent.WITNESS_NAME)
        jr = _fetch(host, jobrel + '/' + agent.JUNIT_NAME)
        why = []
        if wr.returncode == _ABSENT_RC:
            why.append("no witness (the agent could not run the job; unit "
                       f"ended {state!r})")
        elif wr.returncode != 0:
            why.append(f"witness fetch failed (transport/read rc "
                       f"{wr.returncode}) — the run's outcome is unobserved")
        if jr.returncode not in (0, _ABSENT_RC):
            why.append(f"junit fetch failed (transport/read rc "
                       f"{jr.returncode}) — the run's outcome is unobserved")
        if why:
            v = cj.Verdict("refused", why)
            outcome = (v, "fetch")
            return job, v, _record(job, v, "fetch")
        try:
            witness = json.loads(wr.stdout)
        except ValueError:
            witness = None
        v = cj.verify(job, witness, jr.stdout if jr.returncode == 0 else None)
        outcome = (v, "")
        return job, v, _record(job, v, more=_per_file(v, jr.stdout, src, commit))
    except BaseException as e:
        if outcome is None:
            stop = (f"unit state unknown; {_stop_unit(host, unit)}" if started
                    else "unit never started")
            v = cj.Verdict("refused", [f"aborted: {type(e).__name__}: {e}"[:300],
                                       stop])
            _record(job, v, "aborted")
        raise
    finally:
        _prune_remote(host, root)


# --- the whole suite ---------------------------------------------------------

def _suite_path(repo: str) -> Path:
    return records_dir().parent / "compute_suite" / f"{repo}.json"


def _suite_lock():
    return _locked(records_dir().parent / "compute_suite" / ".lock")


def _cores(host) -> int:
    r = ssh(host, "nproc")
    _check(r, "nproc")
    return int(r.stdout)


def _load_suite(repo) -> dict:
    """The last suite's record, with the times it measured; ValueError if torn."""
    try:
        d = json.loads(_suite_path(repo).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, RecursionError) as e:
        raise ValueError(f"suite record: {type(e).__name__}") from None
    try:
        d["times"] = {w: {f: (float(t[0]), int(t[1]), int(t[2])) for f, t in fs.items()}
                      for w, fs in d["times"].items()}
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as e:
        raise ValueError(f"suite record: {type(e).__name__}") from None
    return d


def _run_part(part, commit, src, timeout_s, stop):
    """One part, through the same run_job as a run by hand. ``wait`` is where a
    stop reaches it: run_job then stops the unit and records the refusal."""
    def wait(seconds):
        if stop.wait(seconds):
            raise Aborted("the suite was stopped")
    try:
        wait(0)
        _job, v, rec = run_job(part.worker, commit, list(part.files), timeout_s,
                               repo=src, wait=wait)
        d = json.loads(rec.read_text())
        why = list(v.reasons) + ([d["files_error"]] if "files_error" in d else [])
        res = cs.Result(part, v.outcome, why, v.counts,
                        {f: tuple(t) for f, t in d.get("files", {}).items()},
                        list(d.get("failed", {})), d.get("failed", {}))
        _say(f"  {part.worker}, {len(part.files)} files: {v.line()}")
    except (Exception, Aborted) as e:  # noqa: BLE001 — a part that broke is a
        # part without a verdict, never a traceback in a thread nobody reads
        res = cs.Result(part, "refused", [f"{type(e).__name__}: {e}"[:300]], None, {}, [])
        _say(f"  {part.worker}, {len(part.files)} files: no verdict: {res.reasons[0]}")
    return res


def _run_parts(parts, commit, src, timeout_s, stop, results) -> None:
    """All at once, each in its thread. On a stop: tell every part, then wait
    for all, so no unit is left running on a worker."""
    threads = []
    try:
        for p in parts:
            t = threading.Thread(target=lambda p=p: results.append(
                _run_part(p, commit, src, timeout_s, stop)))
            threads.append(t)       # first: a stop inside start() must still find it
            t.start()
            stop.wait(SUITE_STAGGER_S)
        for t in threads:
            # never without a limit: Python runs a signal's handler in THIS
            # thread, and a stop another thread took would wait for the part
            while t.is_alive():
                t.join(0.5)
    except BaseException:
        stop.set()
        _say("stopping: telling every worker to stop its part")
        for t in threads:
            while t.is_alive():         # one never started has nothing to stop
                t.join(0.5)
        raise


def run_suite(commit_rev, timeout_s, *, repo=None) -> int:
    src = REPO if repo is None else _repo_root(repo)
    commit = _rev(f"{commit_rev}^{{commit}}", src)
    files = _test_files(src, commit)
    if not files:
        raise ValueError(f"no test files in {src.name} {commit[:12]}")
    r = subprocess.run(["git", "grep", "-l", "-z", "-e", f"^{cs.ALONE_MARK}$", commit, "--", "tests/"],
                       cwd=src, capture_output=True, timeout=30)
    if r.returncode not in (0, 1):          # 1 = no such line anywhere
        raise ValueError(f"git grep rc {r.returncode}")
    alone = sorted({f.partition(":")[2] for f in r.stdout.decode().split("\0")} & set(files))
    _say("waiting for any other suite to end" if _busy() else f"suite {src.name} {commit[:12]}")
    with _suite_lock():
        room, cores, envs = {}, {}, {}
        for name, w in sorted(load_workers().items()):
            try:
                cores[name] = _cores(check_host(w.get("ssh")))
                room[name] = cs.slots(cores[name])
                envs[name] = w.get("env_fingerprint", "")
            except Exception as e:  # noqa: BLE001 — said, and the others do the work
                _say(f"  {name} left out: {type(e).__name__}: {str(e)[:200]}")
        if not room:
            raise ValueError("no enrolled worker answered")
        try:
            last = _load_suite(src.name)
            then = last.get("envs")
            times = cs.known_times(last.get("times", {}), then if isinstance(then, dict) else {}, envs)
        except ValueError as e:
            _say(f"  the measured times are gone ({e}): this split is a guess")
            times, then = {}, {}
        started = time.monotonic()
        # a worker left out today keeps the env its times came from
        rec = {"repo": src.name, "commit": commit, "times": times,
               "envs": {**(then if isinstance(then, dict) else {}), **envs}}

        def save(outcome, why, counts=None, failed=(), skips=(), nothing=()):
            _write_atomic(_suite_path(src.name), json.dumps({
                **rec, "outcome": outcome, "reasons": why, "counts": counts,
                "failed": list(failed)[:cs.MAX_FAILED_NAMES],
                "failed_why": dict(failed) if failed else {}, "more_skips": list(skips)[:20],
                "ran_nothing": list(nothing)[:50],
                "took_s": round(time.monotonic() - started), "judged_at": int(time.time())}))
        save("unjudged", ["running now, or it died before a verdict"])
        stop, results = threading.Event(), []
        parts = cs.plan([f for f in files if f not in alone], room, times) if len(alone) < len(files) else []
        _say(f"  {len(files)} test files in {len(parts)} parts on {', '.join(room)}"
             + (f"; then {len(alone)} alone" if alone else ""))
        try:
            _run_parts(parts, commit, src, timeout_s, stop, results)
            if alone:
                best = max(cores, key=lambda n: (cores[n], n))
                _run_parts([cs.Part(best, tuple(alone))], commit, src, timeout_s, stop, results)
        except BaseException as e:
            save("refused", [f"stopped: {type(e).__name__}: {e}"[:300]])
            raise
        outcome, why, counts = cs.judge(files, results)
        skips, nothing = cs.more_skips(results, times), cs.ran_nothing(results)
        failed = {n: t for x in results for n, t in x.texts.items()}
        new = {w: dict(t) for w, t in times.items()}
        for x in results:
            new.setdefault(x.part.worker, {}).update(x.files)
        rec["times"] = {w: {f: t for f, t in fs.items() if f in set(files)} for w, fs in new.items()}
        save(outcome, why, counts, failed, skips, nothing)
    v = cj.Verdict(outcome, why, counts)
    for n, text in failed.items():
        _say(f"  FAILED {_safe(n)}")
        for ln in text.splitlines()[-12:]:
            _say(f"    | {_safe(ln)}")
    for n in skips:
        _say(f"  more skipped than before: {_safe(n)}")
    for n in nothing:
        _say(f"  ran no test: {_safe(n)}")
    if outcome == "fail":
        for n in why:
            _say(f"  also UNKNOWN: {_safe(n)}")
    _say(f"suite {src.name} {commit[:12]}: {v.line()} ({round(time.monotonic() - started)} s)")
    return {"pass": 0, "fail": 1}.get(outcome, 2)


def _busy() -> bool:
    """Is a suite running now? Only to say so; the lock decides."""
    try:
        with open(records_dir().parent / "compute_suite" / ".lock", encoding="ascii") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _suite_lines(width: int) -> list:
    """The last whole suite of each repo, for status and the app."""
    d = records_dir().parent / "compute_suite"
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    except FileNotFoundError:
        _absent_for_real(d)
        return []
    lines = []
    for n in names:
        try:
            if not stat.S_ISREG((d / n).lstat().st_mode):
                raise ValueError("not a regular file")
            rec = json.loads((d / n).read_text())
            if rec["outcome"] not in cj.OUTCOMES:
                raise ValueError("outcome")
            rows = [f"  suite {_safe(rec['repo'])}", f"    verdict: {rec['outcome']}"]
            c = rec.get("counts")
            if isinstance(c, dict):
                rows += _field("counts", f"{c.get('tests')} tests, {c.get('failures')} failed, "
                               f"{c.get('errors')} errors, {c.get('skipped')} skipped", width, 2)
            for f in rec["failed"][:10]:
                rows += _field("failed", f, width, 3)
            if len(rec["failed"]) > 10:
                rows.append(f"    ! {len(rec['failed']) - 10} more failed")
            for f in rec.get("more_skips", [])[:5]:
                rows += _field("more skipped", f, width, 3)
            for f in rec.get("ran_nothing", [])[:5]:
                rows += _field("ran no test", f, width, 3)
            if len(rec.get("ran_nothing", [])) > 5:
                rows.append(f"    ! {len(rec['ran_nothing']) - 5} more ran no test")
            if rec["reasons"]:
                rows += _field("why", _why(rec), width, 4)
            rows += _field("commit", f"{str(rec['commit'])[:12]} - "
                           + time.strftime("%Y-%m-%d %H:%M", time.localtime(rec["judged_at"]))
                           + f", {rec['took_s']} s", width)
            lines += rows
        except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError,
                RecursionError):
            lines += ["! suite record unreadable:", *_field(None, n, width, 2)]
    return lines


def _safe(value) -> str:
    """THE one escape for every field status prints. Records carry WORKER
    text (a witness key name lands raw in a refusal reason) and the worker is
    the party the verdict distrusts. Pinned against the REAL consumer, the
    whiptail textbox (Fable r3): it turns a literal backslash-n into a line
    break and word-wraps on spaces. So only printable ASCII minus backslash
    passes; any whitespace becomes ONE space; everything else prints as
    <U+XXXX>. Worker text can then never break, start or indent a line."""
    out = []
    for ch in str(value):
        if " " <= ch <= "~" and ch != "\\":
            out.append(ch)
        elif ch.isspace():
            out.append(" ")
        else:
            out.append(f"<U+{ord(ch):04X}>")
    return re.sub(" {2,}", " ", "".join(out)).strip()


def _clip(line: str, w: int) -> str:
    return line if len(line) <= w else line[:w - 3] + "..."


def _field(label, text, width: int, max_lines: int = 1) -> list:
    """A labelled field, hard-wrapped HERE so the textbox never wraps it.
    Every line starts with THIS function's prefix (label or the "|"
    continuation), so a wrapped chunk of worker text can never begin a drawn
    line, and so can never pass for a row or a verdict line."""
    # cut the RAW text first: escaping only grows it, so this bounds the
    # work one huge worker string can cost every status call (Fable r5)
    text = _safe(str(text)[:width * max_lines])
    # ASCII markers only: under a C/POSIX locale whiptail draws non-ASCII
    # as byte garbage (Fable r5).
    cont = "    | "
    first = f"    {label}: " if label else cont
    out, prefix = [], first
    while text and len(out) < max_lines:
        room = width - len(prefix)
        out.append(prefix + text[:room])
        text, prefix = text[room:], cont
    if text:
        out[-1] = out[-1][:-3] + "..."
    return out or [first.rstrip()]


def status(width: int = cj.STATUS_WIDTH) -> str:
    """Every line starts with a fixed prefix of THIS function and is at most
    ``width`` wide — the CALLER's screen width, never a guess (Fable r4: a
    narrower box re-wraps a fixed width); a verdict line holds only the
    closed vocabulary."""
    if not cj.MIN_STATUS_WIDTH <= width <= cj.MAX_STATUS_WIDTH:
        raise ValueError(f"width {width} outside "
                         f"{cj.MIN_STATUS_WIDTH}..{cj.MAX_STATUS_WIDTH}")
    workers = load_workers()
    recs, bad = _read_records()
    last, orphans = {}, 0
    for _seq, _p, rec in recs:
        try:
            # every field the lines below read is checked HERE, so one
            # malformed record is counted, never a KeyError for all (r1 N2);
            # an outcome outside the closed vocabulary is unreadable (F2 N7b)
            job = rec["job"]
            if not (isinstance(job["job_id"], str)
                    and rec["outcome"] in cj.OUTCOMES):
                raise TypeError("job_id/outcome")
            if job["worker"] not in workers:
                orphans += 1    # said, never silently dropped
                continue
            last[job["worker"]] = rec
        except (KeyError, TypeError):
            bad += 1
    # Fixed lines are written to survive the minimum width whole (Fable r6):
    # every one of them is <= cj.MIN_STATUS_WIDTH.
    if workers:
        lines = [f"compute: {len(workers)} worker(s)"]
    else:
        cfg = config_path()
        lines = ["compute: no workers configured",
                 "! every job runs on this box",
                 "    config "
                 f"({'lists none' if cfg.exists() else 'no such file'}):",
                 *_field(None, cfg, width, 4),
                 "    enroll: compute_job.py enroll NAME",
                 "    | --ssh HOST --python REL --root REL"]
    if bad:
        lines += [f"! {bad} unreadable record(s) not counted",
                  "! a row may hide a newer verdict"]
    if orphans:
        lines.append(f"! {orphans} record(s) for workers not enrolled")
    for n, w in sorted(workers.items(), key=lambda kv: str(kv[0])):
        lines.append(f"  {_safe(n) or '(blank name)'}")
        if not isinstance(w, dict):
            lines.append("    ! config entry is not an object")
            lines += _field("config", config_path(), width, 3)
            continue
        d = last.get(n)
        lines.append(f"    verdict: {d['outcome']}" if d
                     else "    verdict: none - no job judged yet")
        if d:
            lines += _detail(d, width)
            lines += _field("repo", d["job"].get("repo") or "(not recorded)",
                            width)
            lines += _field("job", d["job"]["job_id"], width)
            lines += _env_drift(d["job"], w, width)
        lines += _field("ssh", f"{w.get('ssh')} - env "
                        f"{str(w.get('env_fingerprint'))[:12]}", width)
        lines += _field("python", w.get("interpreter"), width, 2)
    lines += _suite_lines(width)
    return "\n".join(_clip(ln, width) for ln in lines)


def _env_drift(job, worker, width: int) -> list:
    """A verdict counts only for the env it was judged under. When the
    worker was re-enrolled since, the row's verdict is about an env that is
    no longer there — say so, never pair it silently with the new one
    (Fable r6). Compared on the fingerprint the JOB carried."""
    judged = job.get("env_fingerprint") if isinstance(job, dict) else None
    if not isinstance(judged, str) or not judged:
        return ["    ! judged env not recorded"]
    if judged == worker.get("env_fingerprint"):
        return []
    return ["    ! judged under another env:",
            *_field(None, f"{judged[:12]} (enrolled now: "
                    f"{str(worker.get('env_fingerprint'))[:12]})", width, 2)]


def _detail(rec, width: int) -> list:
    """Lines under the verdict. An ACCEPTED fail carries no reasons by design
    (verify() builds it with []) — its detail is what failed, from the counts
    (r1 N1). A refusal or unjudged job carries the judge's reasons."""
    outcome = rec["outcome"]
    if outcome == "pass":
        return []
    if outcome == "fail":
        c = rec.get("counts")
        if not isinstance(c, dict):
            return ["    counts: (not recorded)"]
        return _field("counts", f"{c.get('tests')} tests, {c.get('failures')} "
                      f"failed, {c.get('errors')} errors, {c.get('skipped')} "
                      "skipped", width, 2)
    return _field("why", _why(rec), width, 4)


def _why(rec, limit=400) -> str:
    """The judge's reasons as raw text: a bare 'refused' sends the operator
    out of the app to learn why (MF018). Cut BEFORE escaping, so one huge
    worker-sent key costs bounded work (Fable r3 N8)."""
    reasons = rec.get("reasons")
    if not isinstance(reasons, list) or not reasons:
        return "(no reason recorded)"
    return "; ".join(str(r)[:limit] for r in reasons[:20])[:limit]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--width", type=int, default=cj.STATUS_WIDTH)
    e = sub.add_parser("enroll")
    e.add_argument("name")
    e.add_argument("--ssh", required=True)
    e.add_argument("--python", required=True)
    e.add_argument("--root", required=True)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--repo", help="checkout to test (default: this one)")
    r.add_argument("--commit", default="HEAD")
    r.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    r.add_argument("tests", nargs="*")
    u = sub.add_parser("suite")
    u.add_argument("--repo", help="checkout to test (default: this one)")
    u.add_argument("--commit", default="HEAD")
    u.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            _say(status(a.width))
            return 0
        if a.cmd == "enroll":
            ent = enroll(a.name, a.ssh, a.python, a.root)
            _say(f"enrolled {a.name}: {ent['interpreter']} · env "
                  f"{ent['env_fingerprint'][:12]}")
            return 0
        if a.cmd == "suite":
            with _signals_raise():
                return run_suite(a.commit, a.timeout, repo=a.repo)
        with _signals_raise():
            job, v, rec = run_job(a.name, a.commit, a.tests, a.timeout,
                                  repo=a.repo)
        _say(f"{job.repo} {job.job_id} on {job.worker}: {v.line()} (record {rec})")
        return {"pass": 0, "fail": 1}.get(v.outcome, 2)
    except (Exception, Aborted, KeyboardInterrupt) as ex:  # noqa: BLE001 —
        # ANY error or stop is UNKNOWN (2), never a traceback's exit 1, which
        # would read as ACCEPTED FAIL (r1)
        _say(f"UNKNOWN — {type(ex).__name__}: {ex}", err=True)
        return 2


if __name__ == "__main__":
    _exit_with(_entry())
