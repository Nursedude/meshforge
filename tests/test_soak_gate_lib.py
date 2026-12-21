"""fleet_sync's REL-1 soak gate (12-21: operator "try to avoid gaps").

The lib is exercised against a stub reader so each verdict code is planted,
and fleet_sync's wiring is pinned: the gate runs before any code moves, is
skipped only by --memory-only (no code deploy), and an override is SAID.
"""
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts" / "lib" / "soak_gate.sh"
SYNC = REPO / "scripts" / "fleet_sync.sh"


def _fake_repo(tmp_path, rc):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True, timeout=30)
    # a REAL remote: the gate fetches origin main before judging (review r2 F2)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True, timeout=30)
    argv = tmp_path / "argv.txt"
    (repo / "scripts" / "soak_rows_check.py").write_text(
        "import sys\n"
        f"open({str(argv)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        f"print('stub verdict line')\nsys.exit({rc})\n", encoding="utf-8")
    # review r1 F3: the RESOLVED list (fleet_hosts.sh's FLEET_HOSTS_LIST),
    # never a second parser of the file
    hosts = ["boxa", "boxb"]
    return repo, hosts, argv


def _gate(repo, hosts):
    return subprocess.run(
        ["bash", "-c", f'. "{LIB}"; soak_gate_check "$@"', "_", str(repo), *hosts],
        capture_output=True, text=True, timeout=60)


def test_pass_allows_and_says_the_verdict(tmp_path):
    repo, hosts, argv = _fake_repo(tmp_path, 0)
    r = _gate(repo, hosts)
    assert r.returncode == 0 and "soak gate: PASS" in r.stdout and "stub verdict" in r.stdout
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True, timeout=30).stdout.strip()
    sent = argv.read_text()
    assert f"--before-deploy {head}" in sent
    assert sent.endswith("--hosts boxa boxb")


@pytest.mark.parametrize("rc,word", [(1, "REFUSED"), (2, "UNKNOWN is never a pass"),
                                     (7, "did not run")])
def test_fail_unknown_or_crash_refuses_and_names_the_override(tmp_path, rc, word):
    repo, hosts, _ = _fake_repo(tmp_path, rc)
    r = _gate(repo, hosts)
    assert r.returncode == 1
    assert word in r.stderr and "--allow-soak-gap" in r.stderr


def test_an_unreadable_head_refuses(tmp_path):
    r = _gate(tmp_path / "not-a-repo", ["boxa"])
    assert r.returncode == 1 and "HEAD" in r.stderr


def test_r1_f3_this_box_is_dropped_like_honest_status_peers(tmp_path):
    repo, _, argv = _fake_repo(tmp_path, 0)
    me = subprocess.run(["hostname"], capture_output=True, text=True,
                        timeout=10).stdout.strip()
    assert _gate(repo, ["boxa", me, "boxb"]).returncode == 0
    assert argv.read_text().endswith("--hosts boxa boxb")


def test_r1_f4_head_not_origin_main_refuses(tmp_path):
    """The fleet pulls origin/main: a gate on an unpushed local HEAD judged
    a sha that was not the one deployed."""
    repo, hosts, _ = _fake_repo(tmp_path, 0)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "unpushed"], check=True, timeout=30)
    r = _gate(repo, hosts)
    assert r.returncode == 1 and "origin/main" in r.stderr


def test_fleet_sync_passes_the_resolved_host_list():
    text = SYNC.read_text(encoding="utf-8")
    assert 'soak_gate_check "/opt/meshforge" $FLEET_HOSTS_LIST' in text


def test_fleet_sync_runs_the_gate_before_any_code_moves():
    text = SYNC.read_text(encoding="utf-8")
    assert "lib/soak_gate.sh" in text
    gate = text.index("soak_gate_check")
    # before the memory commit/mirror and the host loop
    assert gate < text.index("while IFS= read -r raw_line")
    assert gate < text.index("commit_memory_repo \"")


def test_fleet_sync_documents_and_says_the_override():
    out = subprocess.run(["bash", str(SYNC), "--help"], capture_output=True,
                         text=True, timeout=30).stdout
    assert "--allow-soak-gap" in out
    text = SYNC.read_text(encoding="utf-8")
    assert "OVERRIDDEN" in text


def test_memory_only_skips_the_gate_and_says_so():
    text = SYNC.read_text(encoding="utf-8")
    block = text[text.index("soak_gate_check") - 600:text.index("soak_gate_check") + 300]
    assert "MEMORY_ONLY" in block and "skipped" in block


# ── review r2 (Fable, 12-21) ──

def test_r2_f2_a_stale_origin_main_is_fetched_before_judging(tmp_path):
    """Boxes pull the REAL remote; a stale local origin/main judged a sha that
    was not the one deployed."""
    repo, hosts, _ = _fake_repo(tmp_path, 0)
    bare = tmp_path / "remote.git"
    assert _gate(repo, hosts).returncode == 0                  # in step: passes
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(other), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "merged on the remote"],
                   check=True, timeout=30)
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "HEAD:main"], check=True, timeout=30)
    r = _gate(repo, hosts)                                     # local ref is now stale
    assert r.returncode == 1 and "origin/main" in r.stderr


def test_r2_f2_an_unreachable_remote_refuses(tmp_path):
    repo, hosts, _ = _fake_repo(tmp_path, 0)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", str(tmp_path / "gone.git")],
                   check=True, timeout=30)
    r = _gate(repo, hosts)
    assert r.returncode == 1 and "fetch" in r.stderr


PULL_SH = REPO / "scripts" / "fleet_pull.sh"


def test_r2_f3_fleet_pull_runs_the_gate_before_any_box_moves():
    text = PULL_SH.read_text(encoding="utf-8")
    assert "lib/soak_gate.sh" in text and "--allow-soak-gap" in text
    gate = text.index("soak_gate_check")
    assert gate < text.index('for h in "${HOSTS[@]}"')
    assert "OVERRIDDEN" in text


# ── review r3 (Fable, 12-21): the movers' refusal is pinned by BEHAVIOUR ──
# The wiring tests above pin text positions only: neutering `exit 2` under
# the gate in BOTH movers left the suite green. Run each mover, truncated
# right after its gate block (before any side effect), against a stub reader.

MARK = "REACHED_DEPLOY"


def _truncated_mover(tmp_path, mover, repo):
    """A copy of the mover cut after its gate block + a marker; lib/ is
    symlinked to the real libs (fleet_hosts.sh resolves through readlink -f)."""
    text = (REPO / "scripts" / mover).read_text(encoding="utf-8")
    gate = text.index("soak_gate_check \"")
    end = text.index("\nfi\n", gate) + len("\nfi\n")
    body = text[:end].replace('soak_gate_check "/opt/meshforge"', f'soak_gate_check "{repo}"')
    d = tmp_path / "movers" / "scripts"
    (d / "lib").mkdir(parents=True)
    for lib in (REPO / "scripts" / "lib").iterdir():
        (d / "lib" / lib.name).symlink_to(lib)
    path = d / mover
    path.write_text(body + f"\necho {MARK}\nexit 0\n", encoding="utf-8")
    return path


def _run_mover(tmp_path, mover, rc, *args):
    repo, _, _ = _fake_repo(tmp_path, rc)
    hosts = tmp_path / "hosts"
    hosts.write_text("boxa\nboxb\n", encoding="utf-8")
    path = _truncated_mover(tmp_path, mover, repo)
    argv = [str(repo) if a == "{repo}" else a for a in args]
    return subprocess.run(["bash", str(path), *argv], capture_output=True, text=True,
                          timeout=120, env={**__import__("os").environ,
                                            "MESHFORGE_FLEET_HOSTS": str(hosts)})


@pytest.mark.parametrize("mover,args", [("fleet_sync.sh", ()), ("fleet_pull.sh", ("{repo}",))])
@pytest.mark.parametrize("rc", [1, 2])
def test_r3_a_refusing_reader_stops_the_mover_before_any_box_moves(tmp_path, mover, args, rc):
    r = _run_mover(tmp_path, mover, rc, *args)
    assert r.returncode == 2 and MARK not in r.stdout, (r.stdout, r.stderr)
    assert "soak gate: REFUSED" in r.stderr


@pytest.mark.parametrize("mover,args", [("fleet_sync.sh", ()), ("fleet_pull.sh", ("{repo}",))])
def test_r3_a_passing_reader_lets_the_mover_proceed(tmp_path, mover, args):
    r = _run_mover(tmp_path, mover, 0, *args)
    assert r.returncode == 0 and MARK in r.stdout, (r.stdout, r.stderr)


@pytest.mark.parametrize("mover,args", [
    ("fleet_sync.sh", ("--allow-soak-gap",)),
    ("fleet_pull.sh", ("--allow-soak-gap", "{repo}")),
    ("fleet_pull.sh", ("{repo}", "--allow-soak-gap"))])
def test_r3_the_override_proceeds_and_is_said(tmp_path, mover, args):
    r = _run_mover(tmp_path, mover, 1, *args)
    assert r.returncode == 0 and MARK in r.stdout and "OVERRIDDEN" in r.stderr


def test_r3_n4_a_reader_that_could_not_start_is_not_called_unknown(tmp_path):
    repo, hosts, _ = _fake_repo(tmp_path, 0)
    (repo / "scripts" / "soak_rows_check.py").unlink()
    r = _gate(repo, hosts)
    assert r.returncode == 1 and "did not run" in r.stderr


def test_r3_n3_the_unknown_argument_usage_names_the_override():
    r = subprocess.run(["bash", str(SYNC), "--bogus"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "--allow-soak-gap" in r.stderr
