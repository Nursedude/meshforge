#!/usr/bin/env python3
"""Upgrade drill: photograph a box before and after an update, then judge.

Used by .github/workflows/upgrade_drill.yml on a THROWAWAY box: an old release
is installed, `update.sh` is run twice, and a state is taken each time. The
release notes make promises about an upgrade; each row here is one of them.
Standard library only: it is copied into a box that still runs the old release.

    upgrade_drill_state.py take <home> > before.json          (as root; read-only)
    upgrade_drill_state.py judge before.json once.json twice.json <old sha> <new sha> update|reinstall

judge exits 0 every row HOLDS / 1 a row is BROKEN / 2 a row is UNKNOWN.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = "/opt/meshforge"
SERVICES = ("rnsd", "meshforge-map", "meshforge-gateway")
RAM_LOG_MIN = 640 * 1024 * 1024      # update.sh: the log moves to memory from here up
RNS_VERSION = "import importlib.metadata as m; print(m.version('rns'), m.version('lxmf'))"


def run(*cmd):
    """Output, or None when it could not be read (never an empty 'fine')."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def present(path):
    """True, False, or None when it could not be looked at."""
    try:
        Path(path).stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def take(home):
    home = Path(home)
    ids = [Path("/etc/reticulum/storage/transport_identity"),
           home / ".reticulum/storage/transport_identity",
           home / ".nomadnetwork/storage/identity",
           *sorted((home / ".config/meshforge").glob("**/*identity*"))]
    configs = [Path("/etc/reticulum/config"), Path("/etc/meshtasticd/config.yaml"),
               home / ".config/meshforge/gateway.json", home / ".nomadnetwork/config",
               Path("/etc/mosquitto/conf.d/meshforge.conf"), Path("/etc/udev/rules.d/99-meshtastic.rules")]
    st = os.statvfs("/run")
    timer = subprocess.run(["systemctl", "is-enabled", "meshforge-backup.timer"],
                           capture_output=True, text=True, timeout=30)
    return {
        "head": run("git", "-c", f"safe.directory={REPO}", "-C", REPO, "rev-parse", "HEAD"),
        "identities": {str(p): digest(p) for p in ids if present(p) is not False},
        "configs": {str(p): digest(p) for p in configs if present(p) is not False},
        "users": {s: run("systemctl", "show", "-p", "User", "--value", s) for s in SERVICES},
        "radio_user": run("systemctl", "show", "-p", "User", "--value", "meshtasticd"),
        "pids": {s: run("systemctl", "show", "-p", "MainPID", "--value", s) for s in SERVICES},
        "active": {s: run("systemctl", "show", "-p", "ActiveState", "--value", s) for s in SERVICES},
        "rns_system": run("/usr/bin/python3", "-c", RNS_VERSION),
        "rns_venv": run(f"{REPO}/venv/bin/python", "-c", RNS_VERSION),
        "backup_timer": timer.stdout.strip() or "absent",
        "ram_log_config": present("/etc/systemd/journald.conf.d/96-meshforge-journal-volatile.conf"),
        "run_bytes": st.f_blocks * st.f_frsize,
    }


HOLDS, BROKEN, UNKNOWN = "HOLDS", "BROKEN", "UNKNOWN"


def _same(before, after, what):
    """Everything that was there is still there, unchanged."""
    if not before:
        return UNKNOWN, f"no {what} on the box before the update: nothing was tested"
    gone = [k for k in before if k not in after]
    changed = [k for k in before if k in after and before[k] != after[k]]
    blind = [k for k in before if before[k] is None or after.get(k, "") is None]
    if gone or [k for k in changed if k not in blind]:
        return BROKEN, "; ".join([f"gone: {k}" for k in gone] +
                                 [f"changed: {k}" for k in changed if k not in blind])
    if blind:
        return UNKNOWN, "could not read: " + ", ".join(blind)
    return HOLDS, "unchanged: " + ", ".join(before)      # named: a file not there was not tested


def judge(before, twice, old_sha, target, path="update"):
    rows = []

    def row(name, verdict):
        rows.append((name, *verdict))

    down = [s for s in SERVICES if before["active"].get(s) != "active"]
    row("the old release was installed and running",
        (UNKNOWN, f"HEAD {str(before['head'])[:8]}, wanted {old_sha[:8]}") if before["head"] != old_sha else
        (UNKNOWN, "not running before: " + ", ".join(down)) if down else (HOLDS, old_sha[:8]))
    head = twice["head"]
    row("the new code is on the box",
        (UNKNOWN, "HEAD not readable") if not head else
        (HOLDS, head[:8]) if head == target and before["head"] != target else
        (BROKEN, f"HEAD {head[:8]}, wanted {target[:8]}, before {str(before['head'])[:8]}"))
    row("identities are kept", _same(before["identities"], twice["identities"], "identity"))
    row("the user's config files are kept", _same(before["configs"], twice["configs"], "config file"))
    # an empty User= is root, and is a reading; a unit that is not installed has none either
    installed = {s: u for s, u in before["users"].items() if before["active"].get(s) == "active"}
    row("each service keeps its account", _same(
        {**installed, "meshtasticd": before["radio_user"]},
        {**twice["users"], "meshtasticd": twice["radio_user"]}, "service"))
    row("services running before are running after",
        _same({s: before["active"][s] for s in installed}, twice["active"], "running service"))
    old, new = before["rns_system"], twice["rns_system"]
    row("the Reticulum rnsd runs is not changed",
        (UNKNOWN, "version not readable") if not old or not new else
        (HOLDS, new) if old == new else (BROKEN, f"{old} -> {new}"))
    if path != "update":
        return rows                       # the rest is promised for update.sh only
    row("the updater does not restart map, gateway or rnsd",
        _same({s: before["pids"][s] for s in installed}, twice["pids"], "running service"))
    row("the nightly backup is on",
        (HOLDS, "enabled") if twice["backup_timer"] == "enabled" else (BROKEN, twice["backup_timer"]))
    want = twice["run_bytes"] >= RAM_LOG_MIN
    row("the log is in memory only where /run has room",
        (UNKNOWN if twice["ram_log_config"] is None else HOLDS if twice["ram_log_config"] == want else BROKEN,
         f"/run {twice['run_bytes'] // 2**20} MiB, in memory: {twice['ram_log_config']}"))
    return rows


def second_run_needed(once, twice):
    """What only the SECOND update.sh did (an old updater runs its old text once)."""
    return sorted(k for k in twice if k not in ("pids", "run_bytes") and once.get(k) != twice[k])


def main(argv):
    if len(argv) == 2 and argv[0] == "take":
        print(json.dumps(take(argv[1]), indent=1, sort_keys=True))
        return 0
    if len(argv) != 7 or argv[0] != "judge" or argv[6] not in ("update", "reinstall"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        states = [json.loads(Path(p).read_text(encoding="utf-8")) for p in argv[1:4]]
        rows = judge(states[0], states[2], *argv[4:7])
    except (OSError, ValueError, KeyError) as e:
        print(f"UNKNOWN: a state could not be read: {type(e).__name__}: {e}")
        return 2
    print("| promise | verdict | seen |\n|---|---|---|")
    for name, verdict, seen in rows:
        print(f"| {name} | **{verdict}** | {seen} |")
    late = second_run_needed(states[1], states[2])
    if argv[6] == "update":
        print("\nChanged only by the second `update.sh`: " + (", ".join(late) or "nothing"))
    print(f"Reticulum in MeshForge's venv: {states[0]['rns_venv']} -> {states[2]['rns_venv']}")
    verdicts = {r[1] for r in rows}
    return 1 if BROKEN in verdicts else 2 if UNKNOWN in verdicts else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
