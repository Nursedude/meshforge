#!/usr/bin/env python3
"""COMPUTE-1 phase 1 — run a test job on a radio-less worker; accept the
result ONLY for its tree + env (operator 2026-12-06).

  compute_job.py status                       workers + last verdict each
  compute_job.py enroll NAME --ssh HOST --python REL --root REL
  compute_job.py run NAME [--commit REV] [--timeout S] [TEST ...]

enroll copies the agent to the worker and records the interpreter + env
fingerprint the worker MEASURES (in pytest's own env). A job is judged
against that record: a venv that changed since enroll is REFUSED until the
operator re-enrolls — a result counts only for the env it was asked for.
enroll refuses a worker without systemd linger (the job unit would die with
the ssh session that started it).

run streams a git bundle of COMMIT over ssh (a real checkout, never an
archive), starts the agent as a transient user unit (nice 19, ionice idle,
SIGINT on stop), waits with a deadline, fetches witness + junit, and judges
them with ``utils.compute_job.verify``. Once the unit is started, ANY way
out (deadline, ssh stall, Ctrl-C, crash) stops the unit, writes a refused
record and prunes the worker's old job dirs.

Exit (run): 0 ACCEPTED PASS · 1 ACCEPTED FAIL · 2 REFUSED / UNKNOWN (no
witness, transport failure, deadline, ANY unexpected error) — UNKNOWN is
never a pass and never a fail. Worker paths are HOME-RELATIVE on the
worker. The witness proves consistency, not honesty (see utils.compute_job).
"""
import argparse
import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

try:
    from utils import compute_job as cj  # noqa: E402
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
KEEP_REMOTE_JOBS = 10
KEEP_LOCAL_RECORDS = 50
DEFAULT_TIMEOUT_S = 3600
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


def load_workers(path=None) -> dict:
    path = path or config_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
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
    out = _check(ssh(host, f"{_h(python)} -I {_h(root + '/' + agent.AGENT_NAME)}"
                     " fingerprint", timeout=180), "fingerprint")
    fp = json.loads(out)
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


def _rev(rev: str) -> str:
    return subprocess.run(["git", "rev-parse", "--verify", rev], cwd=REPO,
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
    for p in (d.glob("*.json") if d.exists() else ()):
        try:
            rec = json.loads(p.read_text())
            if not isinstance(rec.get("seq"), int):
                raise ValueError("no seq")
            good.append((rec["seq"], p, rec))
        except (ValueError, OSError, AttributeError):
            bad += 1
    good.sort(key=lambda t: t[0])
    return good, bad


def _record(job: cj.Job, verdict: cj.Verdict, note: str = "") -> Path:
    recs, _ = _read_records()
    seq = (recs[-1][0] + 1) if recs else 1
    p = records_dir() / f"{job.job_id}.json"
    _write_atomic(p, json.dumps({
        "seq": seq, "job": job.to_dict(), "outcome": verdict.outcome,
        "reasons": verdict.reasons, "counts": verdict.counts, "note": note,
        "judged_at": int(time.time())}, sort_keys=True))
    # r4 N4: prune OTHERS only, counted after the write — a verdict never
    # unlinks itself, and exactly KEEP_LOCAL_RECORDS remain
    others = [old for _, old, _r in _read_records()[0] if old != p]
    for old in others[:max(0, len(others) + 1 - KEEP_LOCAL_RECORDS)]:
        old.unlink(missing_ok=True)
    return p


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
    the same path as Ctrl-C: stop the unit, record the refusal."""
    def _raise(signum, _frame):
        raise Aborted(signal.Signals(signum).name)

    sigs = [signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        sigs.append(signal.SIGHUP)   # r4 N2: `nohup` means survive a HUP
    old = {s: signal.signal(s, _raise) for s in sigs}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def run_job(name, commit_rev, tests, timeout_s, *, wait=threading.Event().wait):
    workers = load_workers()
    if name not in workers:
        raise ValueError(f"worker {name!r} is not enrolled "
                         f"({', '.join(workers) or 'no workers configured'})")
    w = workers[name]
    host = check_host(w.get("ssh"))
    root = w.get("root")
    commit = _rev(f"{commit_rev}^{{commit}}")
    job = cj.Job(job_id=_new_job_id(commit),
                 commit=commit, tree=_rev(f"{commit}^{{tree}}"), worker=name,
                 env_fingerprint=w.get("env_fingerprint"),
                 interpreter=w.get("interpreter"),
                 agent_sha256=agent.self_sha256(),
                 test_args=tuple(tests or ("tests/",)),
                 timeout_s=timeout_s).validate()
    jobrel = f"{root}/jobs/{job.job_id}"
    _h(jobrel), _h(w.get("python"))          # validate before anything leaves
    unit = f"mf-compute-{job.job_id}"
    started, outcome = False, None
    try:
        _check(ssh(host, f"mkdir -p {_h(jobrel)}"), "mkdir jobdir")
        cj.stream_bundle(
            REPO, commit,
            _ssh_argv(host, f"cat > {_h(jobrel + '/' + agent.BUNDLE_NAME)}"),
            job_tag=job.job_id)
        _put(host, f"{jobrel}/{agent.AGENT_NAME}",
             Path(agent.__file__).read_bytes())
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
        _say(f"started {unit} on {name} ({host}) for {commit[:12]}")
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
        return job, v, _record(job, v)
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


def status() -> str:
    workers = load_workers()
    if not workers:
        return ("compute: no workers configured — every job runs on this box "
                f"(enroll one: {Path(__file__).name} enroll NAME --ssh HOST "
                "--python REL --root REL)")
    recs, bad = _read_records()
    last = {}
    for _seq, _p, rec in recs:
        try:
            last[rec["job"]["worker"]] = rec
        except (KeyError, TypeError):
            bad += 1
    head = f"compute: {len(workers)} worker(s)"
    if bad:
        head += f" · ⚠ {bad} unreadable record(s) not counted"
    lines = [head]
    for n, w in sorted(workers.items()):
        d = last.get(n)
        tail = (f"last job {d['job']['job_id']} → {d['outcome']}"
                if d else "no job judged yet")
        lines.append(f"  {n} ({w.get('ssh')}) · {w.get('interpreter')} · env "
                     f"{str(w.get('env_fingerprint'))[:12]} · {tail}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    e = sub.add_parser("enroll")
    e.add_argument("name")
    e.add_argument("--ssh", required=True)
    e.add_argument("--python", required=True)
    e.add_argument("--root", required=True)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--commit", default="HEAD")
    r.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    r.add_argument("tests", nargs="*")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            _say(status())
            return 0
        if a.cmd == "enroll":
            ent = enroll(a.name, a.ssh, a.python, a.root)
            _say(f"enrolled {a.name}: {ent['interpreter']} · env "
                  f"{ent['env_fingerprint'][:12]}")
            return 0
        with _signals_raise():
            job, v, rec = run_job(a.name, a.commit, a.tests, a.timeout)
        _say(f"{job.job_id} on {job.worker}: {v.line()} (record {rec})")
        return {"pass": 0, "fail": 1}.get(v.outcome, 2)
    except (Exception, Aborted, KeyboardInterrupt) as ex:  # noqa: BLE001 —
        # ANY error or stop is UNKNOWN (2), never a traceback's exit 1, which
        # would read as ACCEPTED FAIL (r1)
        _say(f"UNKNOWN — {type(ex).__name__}: {ex}", err=True)
        return 2


if __name__ == "__main__":
    _exit_with(_entry())
