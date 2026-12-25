"""fleet_backup/fleet_restore must carry the meshtasticd node state the DAEMON uses.

Born 2026-12-03 from the first content-level restore drill (RESTORE-1). The
archive's peer copies were byte-identical everywhere and ``fleet_restore.sh
--dry-run`` exited 0 listing "+ the Meshtastic NODE identity" -- and on
the manager box that identity was a January tree the daemon no longer reads.
meshtasticd keeps its state under ``--fsdir``/``-d``, else
``$HOME/.portduino/default`` of the user it RUNS AS. The writer captured only
``/var/lib/meshtasticd/.portduino`` (the packaged user's home); the six boxes
that run it as ROOT write ``/root/.portduino``. Three archives held a stale
identity and two held none, while the preview said yes.

The fix asks the unit which root is live through the SAME resolver the radio
tx-power pane uses (``utils.radio_txpower_truth``), captures every known tree,
and calls the archive complete only when the LIVE root was captured with a
proto in it -- so a stale tree can never stand in for the live one.

These tests run the REAL functions (sourced / extracted) against a scratch
root through the ``MF_STATE_ROOT`` / ``MF_RESTORE_ROOT`` /
``MF_MESHTASTICD_LIVE`` seams: nothing here reads or writes the live /root or
/var/lib, and nothing runs fleet_backup/fleet_restore against a real store.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from utils import meshtasticd_state as state  # noqa: E402
from utils import radio_txpower_truth as rt  # noqa: E402
from utils.observation import Failed, Seen, Unobservable  # noqa: E402

FLEET_BACKUP = REPO / "scripts" / "fleet_backup.sh"
FLEET_RESTORE = REPO / "scripts" / "fleet_restore.sh"
STATE_ROOT_SCRIPT = REPO / "scripts" / "meshtasticd_state_root.py"

VARLIB = "var/lib/meshtasticd/.portduino"
ROOTT = "root/.portduino"
LIVE_ROOT = "SEEN /root/.portduino/default running"
LIVE_VAR = "SEEN /var/lib/meshtasticd/.portduino/default running"


def _tree(base: Path, rel: str, tag: str) -> None:
    prefs = base / rel / "default" / "prefs"
    prefs.mkdir(parents=True, exist_ok=True)
    for name in ("config.proto", "device.proto", "nodes.proto"):
        (prefs / name).write_bytes(f"{tag}:{name}".encode())


def _backup(tmp_path, live):
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    (tmp_path / "live").mkdir(exist_ok=True)
    (tmp_path / "live" / "root").mkdir(exist_ok=True)
    drv = tmp_path / "b.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'n=$(backup_meshtasticd_state "$T/staging")\necho "N=$n"\n')
    env = {**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path),
           "MF_STATE_ROOT": str(tmp_path / "live"),
           "MF_MESHTASTICD_LIVE": live,
           "IDENTITY_GAP_FLAG": str(tmp_path / "gap")}
    r = subprocess.run(["bash", str(drv)], env=env, capture_output=True,
                       text=True, timeout=60)
    gap = (tmp_path / "gap").read_text() if (tmp_path / "gap").exists() else ""
    return r, staging, gap


def _files(base: Path) -> dict:
    return {str(p.relative_to(base)): p.read_bytes()
            for p in sorted(base.rglob("*")) if p.is_file()}


def _state(staging: Path) -> dict:
    f = staging / "meshtasticd_state.txt"
    if not f.exists():
        return {}
    return dict(ln.split("=", 1) for ln in f.read_text().splitlines())


def _record(staging: Path) -> str:
    """The live root, newline-terminated, iff the writer's verdict is COMPLETE."""
    st = _state(staging)
    return st["live"] + "\n" if st.get("verdict") == "complete" else ""


# ── the shared resolver (utils.radio_txpower_truth) ─────────────────────────

class TestDescribeStateRoot:
    ROOT = Seen(Path("/root/.portduino/default"))

    @pytest.mark.parametrize("running,state", [
        (Seen(True), "running"), (Seen(False), "stopped"), (Unobservable("?"), "unknown")])
    def test_seen_carries_the_run_state(self, running, state):
        assert rt.describe_state_root(Seen("loaded"), self.ROOT, running) \
            == (0, f"SEEN /root/.portduino/default {state}")

    @pytest.mark.parametrize("load", ["not-found", "masked"])
    def test_absent_is_decided_by_loadstate_only(self, load):
        """An absent unit has an empty ExecStart, which prefs_path_from would
        resolve to /root as if a root-run daemon existed."""
        assert rt.describe_state_root(Seen(load), self.ROOT, Seen(True)) == (3, "ABSENT")

    @pytest.mark.parametrize("load,root", [
        (Seen("bad-setting"), Seen(Path("/root/.portduino/default"))),
        (Unobservable("no systemctl"), Seen(Path("/root/.portduino/default"))),
        (Seen("loaded"), Unobservable("User= does not resolve")),
        (Seen("loaded"), Failed("boom")),
        (Seen("loaded"), Seen(Path("/root/.portduino/../mt"))),
        (Seen("loaded"), Seen(Path("/srv/my mt"))),
        (Seen("loaded"), Seen(Path("/root/.portduino/*"))),
        (Seen("loaded"), Seen(Path("relative/x"))),
    ])
    def test_everything_else_is_unobservable(self, load, root):
        rc, line = rt.describe_state_root(load, root, Seen(True))
        assert rc == 2 and line.startswith("UNOBSERVABLE ")

    def test_unit_state_root_is_the_prefs_resolver_minus_prefs(self, monkeypatch):
        monkeypatch.setattr(state, "_systemctl_show", lambda prop: Seen("{ argv[]=x ; }"))
        monkeypatch.setattr(state, "_unit_prefs_path",
                            lambda: Seen(Path("/srv/mt/prefs/config.proto")))
        assert rt.unit_state_root() == Seen(Path("/srv/mt"))
        monkeypatch.setattr(state, "_unit_prefs_path", lambda: Unobservable("x"))
        assert rt.unit_state_root() == Unobservable("x")

    def test_empty_execstart_is_unobservable_not_root(self, monkeypatch):
        monkeypatch.setattr(state, "_systemctl_show", lambda prop: Seen(""))
        assert isinstance(rt.unit_state_root(), Unobservable)

    def test_script_prints_one_tagged_line(self):
        """The shell's only contract with the resolver: one line, tagged, rc
        matching the tag. Read-only on this box (systemctl show)."""
        r = subprocess.run([sys.executable, "-B", str(STATE_ROOT_SCRIPT)],
                           capture_output=True, text=True, timeout=30)
        lines = r.stdout.splitlines()
        assert len(lines) == 1, r.stdout + r.stderr
        tag = lines[0].split(" ", 1)[0]
        assert {"SEEN": 0, "ABSENT": 3, "UNOBSERVABLE": 2}[tag] == r.returncode
        if tag == "SEEN":
            assert lines[0].rsplit(" ", 1)[1] in ("running", "stopped", "unknown")

    def test_script_import_failure_is_unobservable_never_absent(self, tmp_path):
        """A resolver that cannot load must not read as 'no meshtasticd here'."""
        (tmp_path / "scripts").mkdir()
        lone = tmp_path / "scripts" / STATE_ROOT_SCRIPT.name
        lone.write_text(STATE_ROOT_SCRIPT.read_text())
        r = subprocess.run([sys.executable, "-I", "-B", str(lone)],
                           capture_output=True, text=True, timeout=30, cwd=tmp_path)
        assert r.returncode == 2 and r.stdout.startswith("UNOBSERVABLE resolver unimportable")


# ── writer ──────────────────────────────────────────────────────────────────

def test_root_run_daemon_state_is_captured(tmp_path):
    """The manager-box / moc / moc3 shape: only /root/.portduino holds the node."""
    _tree(tmp_path / "live", ROOTT, "live")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert r.returncode == 0, r.stderr
    assert "N=1" in r.stdout
    assert _files(staging / ROOTT) == _files(tmp_path / "live" / ROOTT)
    assert gap == ""
    assert _record(staging) == "/root/.portduino/default\n"


def test_both_trees_captured_each_at_its_own_path(tmp_path):
    """moc1/moc5 shape: a stale /var/lib tree beside the live /root one."""
    _tree(tmp_path / "live", ROOTT, "live")
    _tree(tmp_path / "live", VARLIB, "stale")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert r.returncode == 0, r.stderr
    assert "N=2" in r.stdout
    assert _files(staging / ROOTT) == _files(tmp_path / "live" / ROOTT)
    assert _files(staging / VARLIB) == _files(tmp_path / "live" / VARLIB)
    assert gap == ""


def test_packaged_user_tree_still_captured(tmp_path):
    """moc2/moc4/lehua: User=meshtasticd, home /var/lib/meshtasticd."""
    _tree(tmp_path / "live", VARLIB, "live")
    r, staging, gap = _backup(tmp_path, LIVE_VAR)
    assert r.returncode == 0, r.stderr
    assert "N=1" in r.stdout
    assert _files(staging / VARLIB) == _files(tmp_path / "live" / VARLIB)
    assert not (staging / ROOTT).exists()
    assert gap == ""


def test_a_stale_tree_never_stands_in_for_the_missing_live_one(tmp_path):
    """Review r1: n>=1 from the stale /var/lib tree hid the missing /root one."""
    _tree(tmp_path / "live", VARLIB, "stale")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert r.returncode == 0, r.stderr
    assert "N=1" in r.stdout
    assert "meshtasticd-node-identity" in gap
    assert "/root/.portduino/default" in r.stderr
    assert "was not captured (/root/.portduino/ absent)" in r.stderr
    assert _record(staging) == ""


@pytest.mark.parametrize("live", [
    "SEEN /srv/mt running",              # --fsdir / -d outside both trees
    "SEEN /home/pi/.portduino/default running",  # User=pi
    "SEEN /root/.portduinoX/default running",    # a prefix, not a subdir
])
def test_live_root_outside_the_captured_trees_is_loud(tmp_path, live):
    _tree(tmp_path / "live", ROOTT, "x")
    _tree(tmp_path / "live", VARLIB, "x")
    r, _, gap = _backup(tmp_path, live)
    assert r.returncode == 0, r.stderr
    assert "meshtasticd-node-identity" in gap
    assert live.split(" ")[1] in r.stderr


def test_kiai_fsdir_inside_varlib_is_complete(tmp_path):
    _tree(tmp_path / "live", VARLIB, "live")
    _tree(tmp_path / "live", ROOTT, "stale")
    r, staging, gap = _backup(tmp_path, LIVE_VAR)
    assert gap == "" and "N=2" in r.stdout
    assert _record(staging) == "/var/lib/meshtasticd/.portduino/default\n"


def test_live_root_without_protos_is_a_gap(tmp_path):
    (tmp_path / "live" / ROOTT / "default").mkdir(parents=True)
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert "N=1" in r.stdout
    assert "meshtasticd-node-identity" in gap and "no non-empty prefs" in r.stderr
    assert _record(staging) == ""


@pytest.mark.parametrize("live", ["UNOBSERVABLE User='ghost' does not resolve", "", "garbage"])
def test_unresolvable_live_root_is_a_gap_even_with_trees(tmp_path, live):
    _tree(tmp_path / "live", ROOTT, "x")
    _tree(tmp_path / "live", VARLIB, "x")
    r, _, gap = _backup(tmp_path, live)
    assert r.returncode == 0, r.stderr
    assert "N=2" in r.stdout
    assert "meshtasticd-node-identity" in gap
    assert "cannot tell which state root" in r.stderr


def test_box_without_meshtasticd_is_silent(tmp_path):
    """meshforge-lab / meshanchor-server: no unit, no tree -> nothing to say."""
    r, staging, gap = _backup(tmp_path, "ABSENT")
    assert r.returncode == 0, r.stderr
    assert "N=0" in r.stdout
    assert gap == ""
    assert r.stderr == ""
    assert _state(staging) == {"live": "ABSENT", "state": "unknown", "verdict": "no-unit",
                               "reason": "no meshtasticd unit on this box"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 dirs")
def test_unsearchable_parent_is_unreadable_not_absent(tmp_path):
    """Review r1: /root is mode 700, so a non-root run cannot see the tree at
    all -- `[[ -d ]]` said 'absent' and the gap went unflagged."""
    _tree(tmp_path / "live", ROOTT, "live")
    _tree(tmp_path / "live", VARLIB, "stale")
    parent = tmp_path / "live" / "root"
    parent.chmod(0o600)
    try:
        r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    finally:
        parent.chmod(0o700)
    assert "N=1" in r.stdout
    assert "UNREADABLE" in r.stderr and "/root/.portduino" in r.stderr
    assert "meshtasticd-node-identity" in gap
    assert not (staging / ROOTT).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 files")
def test_partial_copy_leaves_no_tree_and_names_the_reason(tmp_path):
    _tree(tmp_path / "live", ROOTT, "live")
    bad = tmp_path / "live" / ROOTT / "default" / "prefs" / "device.proto"
    bad.chmod(0)
    try:
        r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    finally:
        bad.chmod(0o600)
    assert r.returncode == 0, r.stderr
    assert "N=0" in r.stdout
    assert not (staging / ROOTT).exists()
    assert "meshtasticd-node-identity" in gap
    assert "copy FAILED: " in r.stderr and "ermission denied" in r.stderr


def test_absent_unit_with_a_failed_tree_is_still_a_gap(tmp_path):
    _tree(tmp_path / "live", VARLIB, "x")
    (tmp_path / "staging" / "var" / "lib").mkdir(parents=True)
    (tmp_path / "staging" / "var" / "lib" / "meshtasticd").write_text("blocks mkdir")
    r, _, gap = _backup(tmp_path, "ABSENT")
    assert "N=0" in r.stdout
    assert "meshtasticd-node-identity" in gap


def test_writer_calls_the_function_and_the_shared_resolver():
    body = FLEET_BACKUP.read_text()
    assert 'backed_up=$((backed_up + $(backup_meshtasticd_state "$staging")))' in body
    assert 'cp -a /var/lib/meshtasticd/.portduino' not in body
    assert "meshtasticd_state_root.py" in body
    assert "fsdir[= ]" not in body   # no second, weaker parser of the unit


# ── reader ──────────────────────────────────────────────────────────────────

_RESTORE_FNS = ("_mtd_record() {", "_mtd_live_root() {", "_mtd_proto_ok() {",
                "_mtd_live_has_identity() {",
                "_mtd_tree_has_identity() {", "_mtd_any_identity() {",
                "_mtd_archive_problem() {", "_mtd_archive_unknown() {",
                "_mtd_tree_label() {", "mtd_preview() {",
                "_restore_mtd_tree() {", "restore_meshtasticd_state() {")


def _restore_fns() -> str:
    src = FLEET_RESTORE.read_text()
    out = []
    for name in _RESTORE_FNS:
        a = src.index(name)
        out.append(src[a:src.index("\n}\n", a) + 3])
    return "".join(out)


def _restore(tmp_path, call="restore_meshtasticd_state"):
    drv = tmp_path / "r.sh"
    drv.write_text("set -euo pipefail\nGREEN=; YELLOW=; NC=\nRESTORED=0\n"
                   "ETC_RESTORE_FAILED=0\n" + _restore_fns() +
                   f'{call}\necho "R=$RESTORED F=$ETC_RESTORE_FAILED"\n')
    return subprocess.run(["bash", str(drv)], capture_output=True, text=True,
                          timeout=30, env={**os.environ,
                          "EXTRACT_DIR": str(tmp_path / "x"),
                          "MF_RESTORE_ROOT": str(tmp_path / "root")})


def _live_record(tmp_path, p, verdict="complete", reason=""):
    (tmp_path / "x").mkdir(exist_ok=True)
    (tmp_path / "x" / "meshtasticd_state.txt").write_text(
        f"live={p}\nstate=running\nverdict={verdict}\nreason={reason}\n")


def test_restore_puts_each_tree_back_and_labels_the_live_one(tmp_path):
    _tree(tmp_path / "x", ROOTT, "live")
    _tree(tmp_path / "x", VARLIB, "stale")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "R=2 F=0" in r.stdout
    assert _files(tmp_path / "root" / ROOTT) == _files(tmp_path / "x" / ROOTT)
    assert _files(tmp_path / "root" / VARLIB) == _files(tmp_path / "x" / VARLIB)
    proto = tmp_path / "root" / ROOTT / "default" / "prefs" / "device.proto"
    assert proto.stat().st_mode & 0o777 == 0o600
    lines = r.stdout.splitlines()
    rootline = next(ln for ln in lines if ln.strip().startswith("+ /root/"))
    varline = next(ln for ln in lines if ln.strip().startswith("+ /var/lib/"))
    assert "NODE IDENTITY" in rootline
    assert "NOT the live identity" in varline


@pytest.mark.parametrize("rel", [ROOTT, VARLIB])
def test_restore_replaces_a_fresh_daemon_tree_never_nests_or_merges(tmp_path, rel):
    """The 2026-09-12 moc5 shape: the postinst started meshtasticd, which
    minted a FRESH identity before the restore ran. ``cp -a SRC DST`` onto it
    nested the archive at DST/.portduino; copying INTO it would merge and keep
    any fresh-only file. The fresh tree is moved aside, never deleted."""
    _tree(tmp_path / "x", rel, "archived")
    _tree(tmp_path / "root", rel, "fresh")
    extra = tmp_path / "root" / rel / "default" / "prefs" / "fresh_only.proto"
    extra.write_bytes(b"fresh")
    r = _restore(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _files(tmp_path / "root" / rel) == _files(tmp_path / "x" / rel)
    aside = [p for p in (tmp_path / "root" / rel).parent.iterdir()
             if p.name.startswith(".portduino.pre-restore-")]
    assert len(aside) == 1 and (aside[0] / "default/prefs/fresh_only.proto").exists()
    assert "previous tree kept at /" in r.stdout


def test_restore_failure_is_counted_and_continues(tmp_path):
    _tree(tmp_path / "x", ROOTT, "live")
    _tree(tmp_path / "x", VARLIB, "live")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "root").write_text("a FILE where the dir goes")
    r = _restore(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "R=1 F=1" in r.stdout
    assert "/root/.portduino" in r.stdout and "NOT restored" in r.stdout


def test_old_archive_says_unknown_not_identity(tmp_path):
    """Every archive before 2026-12-03: one /var/lib tree, no live record."""
    _tree(tmp_path / "x", VARLIB, "stale")
    r = _restore(tmp_path)
    assert "R=1 F=0" in r.stdout
    assert "UNKNOWN" in r.stdout and "NODE IDENTITY" not in r.stdout


def test_recorded_live_root_missing_from_archive_is_counted(tmp_path):
    _tree(tmp_path / "x", VARLIB, "stale")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path)
    assert "R=1 F=1" in r.stdout
    assert "NEW node" in r.stdout


@pytest.mark.parametrize("bad", ["/root/.portduino/../x", "relative/path", "/a b"])
def test_malformed_live_record_is_never_called_an_identity(tmp_path, bad):
    _tree(tmp_path / "x", ROOTT, "x")
    _live_record(tmp_path, bad)
    r = _restore(tmp_path)
    assert "NODE IDENTITY" not in r.stdout and "F=1" in r.stdout


def test_preview_uses_the_same_labels(tmp_path):
    _tree(tmp_path / "x", ROOTT, "live")
    _tree(tmp_path / "x", VARLIB, "stale")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path, call="mtd_preview")
    assert "R=0 F=0" in r.stdout                       # preview changes nothing
    assert not (tmp_path / "root").exists()
    assert "NODE IDENTITY" in r.stdout and "NOT the live identity" in r.stdout


def test_preview_warns_when_the_live_root_is_not_in_the_archive(tmp_path):
    _tree(tmp_path / "x", VARLIB, "stale")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path, call="mtd_preview")
    assert "NEW node" in r.stdout


def test_reader_wiring():
    src = FLEET_RESTORE.read_text()
    assert "\nrestore_meshtasticd_state\n" in src
    preview = src[:src.index("# Dry run exits here")]
    assert "\nmtd_preview\n" in preview
    assert preview.index("mtd_preview() {") < preview.index("\nmtd_preview\n")
    # the restore leg runs BEFORE services start (the postinst race)
    assert src.index("\nrestore_meshtasticd_state\n") < src.index("systemctl daemon-reload")
    assert "/etc and/or the Meshtastic node identity" in src


# ── round-2 (Fable) folds ───────────────────────────────────────────────────

@pytest.mark.parametrize("link_at", ["tree", "default"])
def test_a_symlinked_state_tree_is_refused_not_archived_as_a_link(tmp_path, link_at):
    """Fable r2 HIGH: cp -a copied the LINK, the proto check followed it back
    to the live disk, and an archive holding zero protos was called complete."""
    _tree(tmp_path / "elsewhere", "pd", "live")
    live = tmp_path / "live"
    (live / "root").mkdir(parents=True)
    if link_at == "tree":
        (live / ROOTT).symlink_to(tmp_path / "elsewhere" / "pd")
    else:
        (live / ROOTT).mkdir()
        (live / ROOTT / "default").symlink_to(tmp_path / "elsewhere" / "pd" / "default")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert r.returncode == 0, r.stderr
    assert "meshtasticd-node-identity" in gap
    assert "symbolic link" in r.stderr
    assert _record(staging) == ""
    assert not (staging / ROOTT).exists() and not (staging / ROOTT).is_symlink()


def test_stopped_daemon_with_no_tree_is_not_a_gap(tmp_path):
    """Fable r2: installed + stopped + never ran = no identity on disk to lose."""
    r, staging, gap = _backup(tmp_path, "SEEN /root/.portduino/default stopped")
    assert gap == "" and "N=0" in r.stdout
    assert "stopped" in r.stderr and "no node state on disk" in r.stderr
    assert _record(staging) == ""


@pytest.mark.parametrize("state", ["running", "unknown"])
def test_running_or_unknown_daemon_with_no_tree_is_a_gap(tmp_path, state):
    r, _, gap = _backup(tmp_path, f"SEEN /root/.portduino/default {state}")
    assert "meshtasticd-node-identity" in gap


def test_nodes_proto_alone_is_not_an_identity(tmp_path):
    prefs = tmp_path / "live" / ROOTT / "default" / "prefs"
    prefs.mkdir(parents=True)
    (prefs / "nodes.proto").write_bytes(b"db")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert "meshtasticd-node-identity" in gap
    assert "device.proto or config.proto" in r.stderr
    assert _record(staging) == ""


@pytest.mark.parametrize("only", ["device.proto", "config.proto"])
def test_either_identity_proto_suffices(tmp_path, only):
    prefs = tmp_path / "live" / ROOTT / "default" / "prefs"
    prefs.mkdir(parents=True)
    (prefs / only).write_bytes(b"id")
    r, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert gap == "" and _record(staging) == "/root/.portduino/default\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches mode-600 dirs")
def test_absent_unit_with_unsearchable_root_is_not_a_gap(tmp_path):
    """Fable r2: a manual non-root run on a radio-less box flagged a gap."""
    parent = tmp_path / "live" / "root"
    parent.mkdir(parents=True)
    parent.chmod(0o600)
    try:
        r, _, gap = _backup(tmp_path, "ABSENT")
    finally:
        parent.chmod(0o700)
    assert gap == ""


def test_real_resolver_is_wired_when_no_seam_is_set(tmp_path):
    """Fable r2: every writer test set MF_MESHTASTICD_LIVE, so a typo'd
    resolver path survived. Here the seam is UNSET and a stub python3 on PATH
    answers only if it was handed the real script."""
    _tree(tmp_path / "live", ROOTT, "live")
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "python3").write_text(
        '#!/bin/bash\n[[ "$1" == "-B" && -f "$2" && "$(basename "$2")" == '
        '"meshtasticd_state_root.py" ]] && echo "SEEN /root/.portduino/default running"\n')
    (stub / "python3").chmod(0o755)
    staging = tmp_path / "staging"
    staging.mkdir()
    drv = tmp_path / "b.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\nunset MF_MESHTASTICD_LIVE\n'
                   'n=$(backup_meshtasticd_state "$T/staging")\necho "N=$n"\n')
    env = {k: v for k, v in os.environ.items() if k != "MF_MESHTASTICD_LIVE"}
    env.update({"FB": str(FLEET_BACKUP), "T": str(tmp_path),
                "MF_STATE_ROOT": str(tmp_path / "live"),
                "IDENTITY_GAP_FLAG": str(tmp_path / "gap"),
                "PATH": f"{stub}:{os.environ['PATH']}"})
    r = subprocess.run(["bash", str(drv)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert _record(staging) == "/root/.portduino/default\n"
    assert not (tmp_path / "gap").exists() or (tmp_path / "gap").read_text() == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 files")
def test_restore_copy_failure_puts_the_previous_tree_back(tmp_path):
    _tree(tmp_path / "x", ROOTT, "archived")
    (tmp_path / "x" / ROOTT / "default" / "prefs" / "device.proto").chmod(0)
    _tree(tmp_path / "root", ROOTT, "fresh")
    try:
        r = _restore(tmp_path)
    finally:
        (tmp_path / "x" / ROOTT / "default" / "prefs" / "device.proto").chmod(0o600)
    assert r.returncode == 0, r.stderr
    assert "F=1" in r.stdout and "NOT restored (cp failed)" in r.stdout
    got = (tmp_path / "root" / ROOTT / "default" / "prefs" / "config.proto").read_bytes()
    assert got == b"fresh:config.proto"


def test_restore_moves_a_dangling_symlink_aside(tmp_path):
    _tree(tmp_path / "x", ROOTT, "archived")
    (tmp_path / "root" / "root").mkdir(parents=True)
    (tmp_path / "root" / ROOTT).symlink_to(tmp_path / "gone")
    r = _restore(tmp_path)
    assert "R=1 F=0" in r.stdout
    assert not (tmp_path / "root" / ROOTT).is_symlink()
    assert _files(tmp_path / "root" / ROOTT) == _files(tmp_path / "x" / ROOTT)


def test_restored_tree_is_private(tmp_path):
    _tree(tmp_path / "x", ROOTT, "archived")
    (tmp_path / "x" / ROOTT).chmod(0o755)
    r = _restore(tmp_path)
    assert "R=1" in r.stdout
    assert (tmp_path / "root" / ROOTT).stat().st_mode & 0o777 == 0o700


def test_old_archive_without_any_state_is_counted_and_previewed(tmp_path):
    """Fable r2 nit: the preview warned 'NEW node' while the restore stayed
    silent and the final banner read clean (moc / moc3 archives today)."""
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    p = _restore(tmp_path, call="mtd_preview")
    assert "NO Meshtastic node identity" in p.stdout and "F=0" in p.stdout
    r = _restore(tmp_path)
    assert "NO Meshtastic node identity" in r.stdout and "R=0 F=1" in r.stdout


def test_record_beside_an_empty_live_dir_is_not_called_an_identity(tmp_path):
    (tmp_path / "x" / ROOTT / "default").mkdir(parents=True)
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path)
    assert "NODE IDENTITY" not in r.stdout
    assert "NO usable identity" in r.stdout and "F=1" in r.stdout


def test_radio_less_archive_restores_silently(tmp_path):
    (tmp_path / "x").mkdir()
    r = _restore(tmp_path)
    assert r.stdout.strip() == "R=0 F=0"


def test_identity_check_refuses_a_staged_path_resolving_outside_staging(tmp_path):
    """Defence in depth behind the symlink refusal: the completeness check
    itself never follows a staged link back onto the live disk."""
    _tree(tmp_path / "outside", "pd", "live")
    staging = tmp_path / "staging"
    (staging / "root" / ".portduino").mkdir(parents=True)
    (staging / "root" / ".portduino" / "default").symlink_to(tmp_path / "outside" / "pd" / "default")
    drv = tmp_path / "c.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'if _mtd_has_identity "$T/staging/root/.portduino/default/prefs" "$T/staging"; '
                   'then echo YES; else echo NO; fi\n')
    r = subprocess.run(["bash", str(drv)], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path)})
    assert r.stdout.strip() == "NO", r.stderr


def test_old_archive_with_an_empty_state_tree_is_counted(tmp_path):
    """moc's archive of 2026-12-03 05:50: a /var/lib tree with no proto at all
    (the daemon runs as root) and no live record. It must not read as fine."""
    (tmp_path / "x" / VARLIB / "default").mkdir(parents=True)
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    p = _restore(tmp_path, call="mtd_preview")
    assert "NO identity proto" in p.stdout and "NEW node" in p.stdout
    r = _restore(tmp_path)
    assert "R=1 F=1" in r.stdout


# ── round-3 (Fable) folds: ONE record carries the writer's decision ─────────

def _writer_then_reader(tmp_path, live, trees=(), call="restore_meshtasticd_state"):
    """Writer staging fed straight to the reader — the seam both sides share."""
    for rel, tag in trees:
        _tree(tmp_path / "live", rel, tag)
    w, staging, gap = _backup(tmp_path, live)
    assert w.returncode == 0, w.stderr
    (tmp_path / "x").symlink_to(staging)
    return gap, _restore(tmp_path, call=call)


@pytest.mark.parametrize("live", [
    "SEEN /srv/mt running",                   # outside both trees
    "SEEN /root/.portduino/default running",  # live tree absent
    "UNOBSERVABLE x",
    "",
])
def test_a_gap_archive_never_restores_clean(tmp_path, live):
    """Fable r3 F1: every gap path left no record, so the reader called a
    stale-tree archive 'predates 2026-12-03' and restored it with F=0."""
    gap, r = _writer_then_reader(tmp_path, live, trees=[(VARLIB, "stale")])
    assert "meshtasticd-node-identity" in gap
    assert "F=1" in r.stdout and "INCOMPLETE" in r.stdout
    assert "NODE IDENTITY" not in r.stdout


def test_a_complete_archive_restores_clean_end_to_end(tmp_path):
    gap, r = _writer_then_reader(tmp_path, LIVE_ROOT,
                                 trees=[(ROOTT, "live"), (VARLIB, "stale")])
    assert gap == ""
    assert "R=2 F=0" in r.stdout and "NODE IDENTITY" in r.stdout
    assert "NOT the live identity" in r.stdout


def test_no_state_verdict_restores_clean_and_labels_the_stale_tree(tmp_path):
    gap, r = _writer_then_reader(tmp_path, "SEEN /root/.portduino/default stopped",
                                 trees=[(VARLIB, "stale")])
    assert gap == ""
    assert "R=1 F=0" in r.stdout and "NOT the live identity" in r.stdout


def test_unknown_run_state_with_a_captured_identity_is_complete(tmp_path):
    _tree(tmp_path / "live", ROOTT, "live")
    _, staging, gap = _backup(tmp_path, "SEEN /root/.portduino/default unknown")
    assert gap == "" and _state(staging)["verdict"] == "complete"


def test_zero_byte_identity_proto_is_a_gap_on_both_sides(tmp_path):
    """Fable r3 F3: a truncated device.proto (SD stall, power loss) counted."""
    prefs = tmp_path / "live" / ROOTT / "default" / "prefs"
    prefs.mkdir(parents=True)
    (prefs / "device.proto").write_bytes(b"")
    (prefs / "nodes.proto").write_bytes(b"db")
    _, staging, gap = _backup(tmp_path, LIVE_ROOT)
    assert "meshtasticd-node-identity" in gap
    p = tmp_path / "x" / ROOTT / "default" / "prefs"
    p.mkdir(parents=True)
    (p / "device.proto").write_bytes(b"")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path)
    assert "F=1" in r.stdout and "NODE IDENTITY" not in r.stdout


@pytest.mark.parametrize("verdict", ["", "bogus"])
def test_malformed_verdict_is_counted(tmp_path, verdict):
    _tree(tmp_path / "x", ROOTT, "x")
    _live_record(tmp_path, "/root/.portduino/default", verdict=verdict)
    r = _restore(tmp_path)
    assert "malformed" in r.stdout and "F=1" in r.stdout


def test_reason_cannot_forge_a_key(tmp_path):
    _tree(tmp_path / "live", VARLIB, "stale")
    _, staging, _ = _backup(tmp_path, "UNOBSERVABLE a\nverdict=complete")
    assert _state(staging)["verdict"] == "gap"
    assert len((staging / "meshtasticd_state.txt").read_text().splitlines()) == 4


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 dirs")
@pytest.mark.parametrize("which", ["tree", "parent"])
def test_stopped_daemon_with_an_unreadable_tree_is_still_a_gap(tmp_path, which):
    """'stopped' only excuses a tree OBSERVED absent, never an unseen one."""
    _tree(tmp_path / "live", ROOTT, "live")
    target = tmp_path / "live" / (ROOTT if which == "tree" else "root")
    target.chmod(0o600 if which == "parent" else 0)
    try:
        _, _, gap = _backup(tmp_path, "SEEN /root/.portduino/default stopped")
    finally:
        target.chmod(0o700)
    assert "meshtasticd-node-identity" in gap


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 dirs")
def test_absent_unit_with_an_unreadable_existing_tree_is_a_gap(tmp_path):
    _tree(tmp_path / "live", ROOTT, "x")
    (tmp_path / "live" / ROOTT).chmod(0)
    try:
        _, staging, gap = _backup(tmp_path, "ABSENT")
    finally:
        (tmp_path / "live" / ROOTT).chmod(0o700)
    assert "meshtasticd-node-identity" in gap
    assert _state(staging)["verdict"] == "gap"


def test_completeness_is_judged_on_the_staged_copy_not_the_live_disk(tmp_path):
    """Pins the call site: live protos are present, the STAGED copy loses
    them (a stub cp), so the archive must be a gap."""
    _tree(tmp_path / "live", ROOTT, "live")
    staging = tmp_path / "staging"
    staging.mkdir()
    drv = tmp_path / "b.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'cp() { command cp "$@"; find "$T/staging" -name "*.proto" -delete; }\n'
                   'n=$(backup_meshtasticd_state "$T/staging")\necho "N=$n"\n')
    env = {**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path),
           "MF_STATE_ROOT": str(tmp_path / "live"), "MF_MESHTASTICD_LIVE": LIVE_ROOT,
           "IDENTITY_GAP_FLAG": str(tmp_path / "gap")}
    r = subprocess.run(["bash", str(drv)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "meshtasticd-node-identity" in (tmp_path / "gap").read_text()


def test_identity_check_refuses_a_symlinked_proto_inside_staging(tmp_path):
    prefs = tmp_path / "staging" / ROOTT / "default" / "prefs"
    prefs.mkdir(parents=True)
    (prefs / "nodes.proto").write_bytes(b"db")
    (prefs / "device.proto").symlink_to(prefs / "nodes.proto")
    drv = tmp_path / "c.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'if _mtd_has_identity "$T/staging/root/.portduino/default/prefs" "$T/staging"; '
                   'then echo YES; else echo NO; fi\n')
    r = subprocess.run(["bash", str(drv)], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path)})
    assert r.stdout.strip() == "NO", r.stderr


def test_old_archive_with_only_a_root_tree_identity_is_fine(tmp_path):
    """Kills '_mtd_any_identity checks only /var/lib'."""
    _tree(tmp_path / "x", ROOTT, "id")
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    r = _restore(tmp_path)
    assert "R=1 F=0" in r.stdout


def test_old_archive_with_only_a_node_db_is_not_an_identity(tmp_path):
    """Kills '_mtd_tree_has_identity accepts any *.proto'."""
    p = tmp_path / "x" / VARLIB / "default" / "prefs"
    p.mkdir(parents=True)
    (p / "nodes.proto").write_bytes(b"db")
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    r = _restore(tmp_path)
    assert "F=1" in r.stdout and "NO identity proto" in r.stdout


def test_old_archive_symlinked_proto_is_not_an_identity(tmp_path):
    p = tmp_path / "x" / ROOTT / "default" / "prefs"
    p.mkdir(parents=True)
    (p / "nodes.proto").write_bytes(b"db")
    (p / "device.proto").symlink_to(p / "nodes.proto")
    _live_record(tmp_path, "/root/.portduino/default")
    r = _restore(tmp_path)
    assert "F=1" in r.stdout and "NODE IDENTITY" not in r.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir write bits")
def test_restore_counts_a_failed_move_aside_and_keeps_the_fresh_tree(tmp_path):
    _tree(tmp_path / "x", ROOTT, "archived")
    _tree(tmp_path / "root", ROOTT, "fresh")
    parent = tmp_path / "root" / "root"
    parent.chmod(0o555)
    try:
        r = _restore(tmp_path)
    finally:
        parent.chmod(0o755)
    assert "F=1" in r.stdout and "could not move the existing one aside" in r.stdout
    got = (tmp_path / "root" / ROOTT / "default" / "prefs" / "device.proto").read_bytes()
    assert got == b"fresh:device.proto"


def test_dry_run_exits_3_when_the_identity_cannot_come_back():
    """Fable r3 F2: the drill that found this gap was a dry-run at exit 0."""
    src = FLEET_RESTORE.read_text()
    block = src[src.index("# Dry run exits here"):src.index("# Confirmation")]
    assert 'if [[ -n "$(_mtd_archive_problem)" ]]; then' in block
    assert block.index("        exit 3\n") < block.index("    exit 0\nfi")


# ── the run-state half of the resolver ──────────────────────────────────────

@pytest.mark.parametrize("state,expected", [
    ("AVAILABLE", Seen(True)), ("DEGRADED", Seen(True)),
    ("NOT_RUNNING", Seen(False)), ("FAILED", Seen(False)),
])
def test_unit_running_maps_service_states(monkeypatch, state, expected):
    from utils import service_check as sc
    monkeypatch.setattr(sc, "check_service",
                        lambda unit: type("S", (), {"state": sc.ServiceState[state]})())
    assert rt.unit_running() == expected


@pytest.mark.parametrize("state", ["UNKNOWN", "NOT_INSTALLED"])
def test_unit_running_blind_is_never_stopped(monkeypatch, state):
    """'stopped' excuses a missing tree; a blind state must not."""
    from utils import service_check as sc
    monkeypatch.setattr(sc, "check_service",
                        lambda unit: type("S", (), {"state": sc.ServiceState[state]})())
    assert isinstance(rt.unit_running(), Unobservable)


@pytest.mark.parametrize("running,word", [(True, "running"), (False, "stopped")])
def test_script_asks_loadstate_and_the_real_run_state(monkeypatch, capsys, running, word):
    import importlib.util
    asked = []

    def show(prop):
        asked.append(prop)
        return Seen("loaded")
    monkeypatch.setattr(rt, "_systemctl_show", show)
    monkeypatch.setattr(rt, "unit_state_root", lambda: Seen(Path("/root/.portduino/default")))
    monkeypatch.setattr(rt, "unit_running", lambda: Seen(running))
    spec = importlib.util.spec_from_file_location("mtd_sr", STATE_ROOT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main() == 0
    assert capsys.readouterr().out.strip() == f"SEEN /root/.portduino/default {word}"
    assert asked == ["LoadState"]


def test_old_archive_zero_byte_proto_is_not_an_identity(tmp_path):
    p = tmp_path / "x" / VARLIB / "default" / "prefs"
    p.mkdir(parents=True)
    (p / "device.proto").write_bytes(b"")
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    r = _restore(tmp_path)
    assert "F=1" in r.stdout and "NO identity proto" in r.stdout


# ── round-4 (Fable) folds ───────────────────────────────────────────────────

def test_radio_less_box_with_etc_meshtasticd_restores_clean(tmp_path):
    """Fable r4 F1 (meshanchor-server): no unit, but /etc/meshtasticd is in
    the archive. A silent writer let the reader call it identity-less."""
    (tmp_path / "staging" / "etc" / "meshtasticd").mkdir(parents=True)
    gap, r = _writer_then_reader(tmp_path, "ABSENT")
    assert gap == ""
    assert "R=0 F=0" in r.stdout and "NEW node" not in r.stdout and "UNKNOWN" not in r.stdout


def test_no_unit_archive_labels_a_leftover_tree(tmp_path):
    (tmp_path / "staging" / "etc" / "meshtasticd").mkdir(parents=True)
    gap, r = _writer_then_reader(tmp_path, "ABSENT", trees=[(VARLIB, "old")])
    assert gap == "" and "R=1 F=0" in r.stdout
    assert "NO meshtasticd unit at backup time" in r.stdout


def test_recordless_archive_with_an_identity_is_unknown_not_a_pass(tmp_path):
    """Fable r4: the 05:51 manager-box archive (stale /var/lib tree, no record)
    still dry-ran clean. UNKNOWN is never a pass: warned, dry-run exit 2."""
    _tree(tmp_path / "x", VARLIB, "maybe-stale")
    (tmp_path / "x" / "etc" / "meshtasticd").mkdir(parents=True)
    p = _restore(tmp_path, call="mtd_preview")
    assert "UNKNOWN" in p.stdout and "take a fresh backup" in p.stdout
    r = _restore(tmp_path)
    assert "R=1 F=0" in r.stdout and "take a fresh backup" in r.stdout


def test_recordless_archive_without_meshtasticd_config_is_quiet(tmp_path):
    _tree(tmp_path / "x", VARLIB, "x")
    (tmp_path / "x" / "etc" / "reticulum").mkdir(parents=True)
    r = _restore(tmp_path)
    assert "take a fresh backup" not in r.stdout


def test_dry_run_exits_2_on_unknown():
    src = FLEET_RESTORE.read_text()
    block = src[src.index("# Dry run exits here"):src.index("# Confirmation")]
    assert 'if [[ -n "$(_mtd_archive_unknown)" ]]; then' in block
    assert block.index("        exit 3\n") < block.index("        exit 2\n") < block.index("    exit 0\nfi")


def test_live_value_cannot_forge_a_key(tmp_path):
    _tree(tmp_path / "live", ROOTT, "live")
    _, staging, _ = _backup(tmp_path, "SEEN /srv/x\nverdict=complete running")
    assert len((staging / "meshtasticd_state.txt").read_text().splitlines()) == 4
    assert _state(staging)["verdict"] != "complete"


def test_symlinked_config_proto_is_refused_on_both_sides(tmp_path):
    prefs = tmp_path / "staging" / ROOTT / "default" / "prefs"
    prefs.mkdir(parents=True)
    (prefs / "nodes.proto").write_bytes(b"db")
    (prefs / "config.proto").symlink_to(prefs / "nodes.proto")
    drv = tmp_path / "c.sh"
    drv.write_text('set -euo pipefail\nsource "$FB"\n'
                   'if _mtd_has_identity "$T/staging/root/.portduino/default/prefs" "$T/staging"; '
                   'then echo YES; else echo NO; fi\n')
    r = subprocess.run(["bash", str(drv)], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "FB": str(FLEET_BACKUP), "T": str(tmp_path)})
    assert r.stdout.strip() == "NO", r.stderr
    x = tmp_path / "x" / ROOTT / "default" / "prefs"
    x.mkdir(parents=True)
    (x / "nodes.proto").write_bytes(b"db")
    (x / "config.proto").symlink_to(x / "nodes.proto")
    _live_record(tmp_path, "/root/.portduino/default")
    assert "F=1" in _restore(tmp_path).stdout


def test_dotdot_live_record_is_not_trusted(tmp_path):
    _tree(tmp_path / "x", ROOTT, "x")
    _live_record(tmp_path, "/root/.portduino/default/../default")
    r = _restore(tmp_path)
    assert "NODE IDENTITY" not in r.stdout and "F=1" in r.stdout


def test_symlinked_state_record_is_ignored(tmp_path):
    _tree(tmp_path / "x", ROOTT, "x")
    real = tmp_path / "elsewhere.txt"
    real.write_text("live=/root/.portduino/default\nstate=running\nverdict=complete\nreason=\n")
    (tmp_path / "x" / "meshtasticd_state.txt").symlink_to(real)
    r = _restore(tmp_path)
    assert "NODE IDENTITY" not in r.stdout and "F=1" in r.stdout
