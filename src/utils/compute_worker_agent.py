#!/usr/bin/env python3
"""COMPUTE-1 worker agent — runs ONE job on a worker box and writes a witness.

Standard library ONLY: the manager copies this file into the job directory
and runs it with the worker's enrolled interpreter (``python -I``), so the
interpreter that fingerprints the environment is the one that runs pytest.

Job directory layout (the manager writes the first three):
  job.json      the manager's Job (commit, tree, test args, timeout, ...)
  job.bundle    a git bundle holding the commit — a real CHECKOUT is made
                from it (phase 0: an archive without .git failed 11 tests)
  agent.py      this file
  junit.xml     written by pytest
  witness.json  written here, atomically, LAST — its presence = the run ended

The witness is the worker's STATEMENT. It proves consistency with the job,
never honesty: a worker that fabricates every field consistently is caught
only by a re-run elsewhere (a later phase). The manager re-parses junit.xml
with ``parse_junit`` below — one parser for both sides.

Subcommands:
  run --jobdir DIR   check out, run pytest, write the witness; exit 0 when a
                     witness was written (pytest's own rc is IN the witness),
                     exit 3 when the job could not be run (no witness)
  fingerprint        print {"interpreter", "env_fingerprint"} as JSON (enroll)
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

WITNESS_SCHEMA = 1
JOB_NAME = "job.json"
BUNDLE_NAME = "job.bundle"
AGENT_NAME = "agent.py"
JUNIT_NAME = "junit.xml"
WITNESS_NAME = "witness.json"
REPO_DIR = "repo"
HOME_DIR = "home"
_COUNT_KEYS = ("tests", "failures", "errors", "skipped")
_GIT_TIMEOUT_S = 300


def parse_junit(data):
    """Sum pytest junit counts; raise ValueError on anything not a junit."""
    if not data:
        raise ValueError("junit empty")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"junit unparseable: {e}") from None
    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = root.findall("testsuite")
    else:
        raise ValueError(f"junit root is <{root.tag}>")
    if not suites:
        raise ValueError("junit has no <testsuite>")
    total = dict.fromkeys(_COUNT_KEYS, 0)
    for s in suites:
        for k in _COUNT_KEYS:
            raw = s.get(k, "0")
            if not raw.isdigit():
                raise ValueError(f"junit {k}={raw!r} is not a count")
            total[k] += int(raw)
    return total


def self_sha256():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def env_fingerprint():
    """The interpreter + every installed distribution, as ONE hash."""
    from importlib import metadata
    interp = (f"{sys.implementation.name} "
              f"{'.'.join(map(str, sys.version_info[:3]))} "
              f"{platform.machine()}")
    # name==version alone misses a same-version rebuild (fork vs upstream):
    # each dist's RECORD (its file hashes) rides along (r2 N3)
    dists = sorted({
        f"{(d.metadata['Name'] or '').lower()}=={d.version} "
        f"{hashlib.sha256((d.read_text('RECORD') or '').encode()).hexdigest()}"
        for d in metadata.distributions()})
    blob = "\n".join([interp, *dists, site_fingerprint(sys.path)]).encode()
    return {"interpreter": interp,
            "env_fingerprint": hashlib.sha256(blob).hexdigest()}


#: the ONLY ambient variable a job inherits (r2: a denylist let
#: PYTEST_ADDOPTS change what ran under an unchanged fingerprint)
_ENV_ALLOW = ("USER",)
#: values the job runs under, PINNED — never the worker's (r3: ambient TZ
#: flipped a verdict under one fingerprint; ssh-session vs user-manager env
#: differ between enroll and run). They ride in this file → agent_sha256.
PINNED_PATH = "/usr/local/bin:/usr/bin:/bin"
_PINNED = {"PATH": PINNED_PATH, "TZ": "UTC", "LANG": "C.UTF-8",
           "LC_ALL": "C.UTF-8"}


def child_env(home):
    """The env pytest (and git) run under: pinned values plus an isolated HOME
    (no user site, no live config — the reviewer-isolation rule) and git
    blind to the worker's own config (r2: autocrlf rewrote a checkout that
    still read clean)."""
    env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}
    env.update(_PINNED, HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1")
    # r4: the ENROLLED interpreter's dir leads PATH (= venv activation), so a
    # test shelling out to `python3` runs what the fingerprint covers
    env["PATH"] = f"{Path(sys.executable).parent}:{PINNED_PATH}"
    return env


def site_fingerprint(paths):
    """Every ``.pth`` file (name + content) on the given path entries — code
    that runs at startup without being a distribution (r2 N3)."""
    h = hashlib.sha256()
    for entry in paths:
        p = Path(entry)
        if not p.is_dir():
            continue
        for pth in sorted(p.glob("*.pth")):
            try:
                h.update(f"{pth}\n".encode() + pth.read_bytes() + b"\n")
            except OSError:
                h.update(f"{pth} UNREADABLE\n".encode())
    return h.hexdigest()


def measured_fingerprint(home, cwd):
    """Fingerprint measured in a CHILD with pytest's exact interpreter + env —
    never in-process: ``-I`` here hides the user site pytest would see."""
    # -P: the agent's own dir is NOT on the child's sys.path (r3 N5 — pytest
    # never sees it, so a .pth beside the agent must not count)
    out = subprocess.run([sys.executable, "-P", str(Path(__file__).resolve()),
                          "_fingerprint_here"], env=child_env(home), cwd=cwd,
                         check=True, capture_output=True, text=True,
                         timeout=120).stdout
    fp = json.loads(out)
    return {"interpreter": fp["interpreter"],
            "env_fingerprint": fp["env_fingerprint"]}


def _git(repo, env, *args):
    """git under the job's isolated env, hooks off: the checkout is a fact of
    the bundle, never of the worker's git config."""
    return subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args],
                          cwd=repo, env=env, check=True, capture_output=True,
                          text=True, timeout=_GIT_TIMEOUT_S).stdout.strip()


def _write_atomic(path, payload):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(payload)
    os.replace(tmp, path)


def run(jobdir):
    jobdir = Path(jobdir).resolve()
    job = json.loads((jobdir / JOB_NAME).read_text())
    repo = jobdir / REPO_DIR
    if repo.exists():
        shutil.rmtree(repo)
    witness_path = jobdir / WITNESS_NAME
    if witness_path.exists():
        witness_path.unlink()
    junit_path = jobdir / JUNIT_NAME
    if junit_path.exists():
        junit_path.unlink()
    repo.mkdir()
    home = jobdir / HOME_DIR
    home.mkdir(exist_ok=True)
    env = child_env(home)
    try:
        # init + fetch, not clone: the bundle's one ref lives under
        # refs/compute/ (a clone fetches refs/heads/* only)
        _git(repo, env, "init", "--quiet")
        _git(repo, env, "fetch", "--quiet", str(jobdir / BUNDLE_NAME),
             "+refs/compute/*:refs/compute/*")
        _git(repo, env, "-c", "advice.detachedHead=false", "checkout",
             "--quiet", "--detach", job["commit"])
        commit = _git(repo, env, "rev-parse", "HEAD")
        if commit != job["commit"]:
            print(f"bundle checkout is {commit}, job asked {job['commit']}",
                  file=sys.stderr)
            return 3
        tree = _git(repo, env, "rev-parse", "HEAD^{tree}")
        dirty = bool(_git(repo, env, "status", "--porcelain"))
        fingerprint = measured_fingerprint(home, repo)
        cmd = [sys.executable, "-m", "pytest", *job["test_args"], "-q",
               "-p", "no:cacheprovider", f"--junitxml={junit_path}"]
        try:
            rc = subprocess.run(cmd, cwd=repo, env=env,
                                timeout=job["timeout_s"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        junit_bytes = junit_path.read_bytes() if junit_path.exists() else b""
        try:
            counts = parse_junit(junit_bytes)
        except ValueError:
            counts = None
        witness = {
            "schema": WITNESS_SCHEMA, "job_id": job["job_id"],
            "commit": commit, "tree": tree, "dirty": dirty,
            **fingerprint, "agent_sha256": self_sha256(), "rc": rc,
            "junit_sha256": (hashlib.sha256(junit_bytes).hexdigest()
                             if junit_bytes else None),
            "junit": counts,
        }
        _write_atomic(witness_path, json.dumps(witness, sort_keys=True))
        return 0
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        bundle = jobdir / BUNDLE_NAME
        if bundle.exists():
            bundle.unlink()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--jobdir", required=True)
    sub.add_parser("fingerprint")
    sub.add_parser("_fingerprint_here")
    a = ap.parse_args(argv)
    if a.cmd == "_fingerprint_here":
        print(json.dumps(env_fingerprint()))
        return 0
    if a.cmd == "fingerprint":
        import tempfile
        with tempfile.TemporaryDirectory(prefix="mf-compute-fp-") as d:
            fp = measured_fingerprint(Path(d), Path(d))
        print(json.dumps({**fp, "agent_sha256": self_sha256()}))
        return 0
    try:
        return run(a.jobdir)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"job not run: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
