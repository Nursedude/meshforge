"""RESTORE-1 — the restore drill must be able to FAIL, and must never write a store.

Every leg gets a planted bad copy (a guard that never failed is not evidence):
a corrupted peer copy, a missing one, a changed live key, a gap archive, a
pre-record archive, an unreachable box, a stale archive. The fleet is faked
as per-box homes under tmp_path; the REAL fleet_restore.sh dry-run runs
(non-root) on the pulled copy. A store snapshot taken before and after every
drill pins READ-ONLY.
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from utils import restore_drill as rd
from utils import restore_drill_offsite as off

_REAL_SH = rd.Transport.sh          # captured BEFORE the no-network guard patches it
from utils.restore_drill import FAIL, PASS, UNKNOWN, WARN

NOW = time.mktime(time.strptime("20261207080000", "%Y%m%d%H%M%S"))
STAMP = "20261207-030000"
KEY_A = bytes(range(64))
KEY_B = bytes(range(1, 65))

COMPLETE = "live=/root/.portduino/default\nstate=running\nverdict=complete\nreason=\n"
GAP = "live=/root/.portduino/default\nstate=running\nverdict=gap\nreason=unreadable\n"


class FakeTransport(rd.Transport):
    """Per-box homes under tmp_path; absolute live paths under <box>/_root."""

    def __init__(self, base: Path, this: str, boxes, down=(), answers_as=None, mtd=None):
        super().__init__(this, {b: f"{b}.test" for b in boxes})
        self.base, self.down = base, set(down)
        self.answers_as = answers_as or {}
        self.mtd = mtd or {}          # box -> the state-root resolver's answer

    def home(self, box):
        return self.base / box

    def sh(self, box, script):
        if box in self.down:
            return 255, ""
        if script == rd.MTD_ROOT_CMD:   # never the REAL resolver on this box (ambient state)
            ans = self.mtd.get(box, "SEEN /root/.portduino/default running")
            if ans == "UNREACHABLE":
                return 255, ""
            return 0, ans + "\n"
        root = self.home(box) / "_root"
        for top in ("/root/", "/etc/", "/var/lib/"):
            script = script.replace(f" {top}", f" {root}{top}")
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home(box)), "SUDO": "", "LC_ALL": "C"}
        me = self.answers_as.get(box, box)
        script = f"hostname() {{ echo {me}; }}\n" + script
        if script == rd.MTD_ROOT_CMD + "#down":
            return 255, ""
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                           text=True, errors="replace", timeout=60)
        return r.returncode, r.stdout

    def fetch(self, box, rel, dest):
        if box in self.down:
            return False
        try:
            shutil.copyfile(self.home(box) / rel, dest)
            return True
        except OSError:
            return False


def _archive_bytes(box, record=COMPLETE, rns=KEY_A, proto=b"cfg", reticulum=True,
                   stamp=STAMP):
    top = f"{box}-{stamp}"
    m = {f"{top}/manifest.json": json.dumps({"hostname": box, "timestamp": stamp,
                                             "files": []}).encode(),
         f"{top}/etc/meshtasticd/config.yaml": b"x\n",
         f"{top}/root/.portduino/default/prefs/config.proto": proto,
         f"{top}/root/.portduino/default/prefs/device.proto": b"dev",
         f"{top}/home/claude/projects/x/identity_notes.md": b"not a key" * 20}
    if reticulum:
        m[f"{top}/etc/reticulum/config"] = b"[reticulum]\n"
        if rns is not None:
            m[f"{top}/etc/reticulum/storage/transport_identity"] = rns
    if record is not None:
        m[f"{top}/meshtasticd_state.txt"] = record.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in m.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _store(home: Path, box: str, data: bytes, stamp=STAMP, latest=True):
    d = home / rd.STORE_REL / box
    d.mkdir(parents=True, exist_ok=True)
    name = f"{box}-{stamp}.tar.gz"
    (d / name).write_bytes(data)
    if latest:
        link = d / "latest.tar.gz"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(name)
    return name


def _live(home: Path, rns=KEY_A, proto=b"cfg"):
    r = home / "_root"
    (r / "etc/reticulum/storage").mkdir(parents=True, exist_ok=True)
    if rns is not None:
        (r / "etc/reticulum/storage/transport_identity").write_bytes(rns)
    p = r / "root/.portduino/default/prefs"
    p.mkdir(parents=True, exist_ok=True)
    (p / "config.proto").write_bytes(proto)
    (p / "device.proto").write_bytes(b"dev")


@pytest.fixture(autouse=True)
def _never_exec_the_real_drill(tmp_path_factory, monkeypatch):
    """A TUI test that misses its mock must run a STUB, never the real drill
    (12-03: a test mocked subprocess.run after the runner moved to Popen, and
    executed a real fleet-wide drill that rewrote the recorded result)."""
    import sys
    sys.path.insert(0, str(Path(rd.REPO) / "src" / "launcher_tui"))
    from handlers import fleet_backup as h
    stub = tmp_path_factory.mktemp("stub") / "restore_drill.py"
    stub.write_text("import sys\nprint('STUB DRILL')\nsys.exit(99)\n")
    monkeypatch.setattr(h, "_DRILL_SCRIPT", stub)
    monkeypatch.setattr(rd, "RESULT_REL", "never-the-real-result/restore_drill.json")
    scratch = tmp_path_factory.mktemp("drill-scratch")
    monkeypatch.setenv("MF_DRILL_SCRATCH", str(scratch))   # sweep + scratch never touch /run/user
    # NO test may reach the real fleet (r6: a helper probed 10 production boxes)
    from utils import fleet_hosts

    def _no_net(*a, **k):
        raise AssertionError("a test tried to reach the REAL fleet over ssh")
    monkeypatch.setattr(rd, "_probe_hostname", _no_net)
    monkeypatch.setattr(rd.Transport, "sh", _no_net)
    monkeypatch.setattr(rd.Transport, "fetch", _no_net)
    monkeypatch.setattr(fleet_hosts, "resolve_fleet_hosts", lambda *a, **k: [])
    monkeypatch.setattr(rd, "_crontab_lines", lambda: [])   # never the REAL crontab (ambient)


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Two boxes, each the other's backup target, all healthy."""
    base = tmp_path / "boxes"
    for b in ("alpha", "bravo"):
        (base / b).mkdir(parents=True)
        _live(base / b)
    for b, t in (("alpha", "bravo"), ("bravo", "alpha")):
        data = _archive_bytes(b)
        _store(base / b, b, data)
        _store(base / t, b, data)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("MF_DRILL_SCRATCH", str(scratch))
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    return base, scratch


def _snapshot(base: Path):
    out = {}
    for p in sorted(base.rglob("*")):
        if p.is_symlink():
            out[str(p)] = ("link", os.readlink(p))
        elif p.is_file():
            st = p.stat()
            out[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_mode)
    return out


def _drill(base, scratch, box="bravo", down=(), answers_as=None):
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], down=down, answers_as=answers_as)
    s = scratch / f"s-{box}"
    s.mkdir(exist_ok=True)
    before = _snapshot(base)
    checks = rd.drill_box(box, ["alpha" if box == "bravo" else "bravo"], tp, s, NOW)
    assert _snapshot(base) == before, "the drill WROTE to a box/store"
    return checks


def _v(checks, leg=None):
    return rd.overall(c.verdict for c in checks if leg is None or c.leg == leg)


def _details(checks):
    return " | ".join(f"{c.verdict} {c.leg}: {c.detail}" for c in checks)


# ── L4 per box ──────────────────────────────────────────────────────────────

@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_healthy_box_passes_every_l4_leg(fleet):
    base, scratch = fleet
    c = _drill(base, scratch)
    assert _v(c) == PASS, _details(c)
    assert {x.leg for x in c} == {"L4 age", "L4 copies", "L4 dryrun", "L4 content"}
    assert "1 RNS identity + 2 meshtasticd proto(s) == live" in _details(c)


def test_corrupted_peer_copy_fails(fleet):
    base, scratch = fleet
    p = base / "alpha" / rd.STORE_REL / "bravo" / f"bravo-{STAMP}.tar.gz"
    p.write_bytes(p.read_bytes()[:-10] + b"0123456789")
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == FAIL and "differs" in _details(c)


def test_missing_peer_copy_fails(fleet):
    base, scratch = fleet
    (base / "alpha" / rd.STORE_REL / "bravo" / f"bravo-{STAMP}.tar.gz").unlink()
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == FAIL and "target alpha holds no restorable copy" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_changed_live_identity_fails(fleet):
    base, scratch = fleet
    _live(base / "bravo", rns=KEY_B)
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == FAIL and "DIFFERENT key" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_gap_archive_fails_the_dry_run(fleet):
    base, scratch = fleet
    data = _archive_bytes("bravo", record=GAP)
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    c = _drill(base, scratch)
    assert _v(c, "L4 dryrun") == FAIL and "rc 3" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_pre_record_archive_is_unknown_never_pass(fleet):
    base, scratch = fleet
    data = _archive_bytes("bravo", record=None)
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    c = _drill(base, scratch)
    assert _v(c, "L4 dryrun") == UNKNOWN
    assert _v(c) == UNKNOWN


def test_unreachable_box_is_unknown(fleet):
    base, scratch = fleet
    c = _drill(base, scratch, down=("bravo",))
    assert _v(c) == UNKNOWN and "unreachable" in _details(c)


def test_unreachable_target_is_unknown_and_not_drilled(fleet):
    base, scratch = fleet
    c = _drill(base, scratch, down=("alpha",))
    assert _v(c, "L4 copies") == UNKNOWN
    assert _v(c, "L4 dryrun") == UNKNOWN and "no target holds a usable copy" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_changed_meshtasticd_proto_is_a_warning_not_a_failure(fleet):
    base, scratch = fleet
    _live(base / "bravo", proto=b"edited-since")
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == WARN and "changed since the backup" in _details(c)
    assert _v(c) == WARN


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_rns_state_without_an_identity_fails_when_the_box_has_one(fleet):
    base, scratch = fleet
    data = _archive_bytes("bravo", rns=None)
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == FAIL and "but the archive does not — a restore loses that key" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_rns_config_without_identity_on_a_box_with_none_passes(fleet):
    """A lab box 12-03: rnsd never ran — no identity to lose, not a FAIL."""
    base, scratch = fleet
    data = _archive_bytes("bravo", rns=None)
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    (base / "bravo" / "_root/etc/reticulum/storage/transport_identity").unlink()
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == PASS and "the archive does not" not in _details(c)


def test_stale_archive_fails_and_future_one_is_unknown(fleet):
    base, scratch = fleet
    for stamp, want in (("20261101-030000", FAIL), ("20271207-030000", UNKNOWN)):
        data = _archive_bytes("bravo", stamp=stamp)
        _store(base / "bravo", "bravo", data, stamp=stamp)
        _store(base / "alpha", "bravo", data, stamp=stamp)
        c = _drill(base, scratch)
        assert _v(c, "L4 age") == want, _details(c)


def test_no_latest_link_fails(fleet):
    base, scratch = fleet
    (base / "bravo" / rd.STORE_REL / "bravo" / "latest.tar.gz").unlink()
    c = _drill(base, scratch)
    assert _v(c) == FAIL and "no complete local archive" in _details(c)


def test_box_with_no_targets_fails(fleet):
    base, scratch = fleet
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    c = rd.drill_box("bravo", [], tp, scratch, NOW)
    assert _v(c, "L4 copies") == FAIL and "no off-box backup targets" in _details(c)


def test_pulled_copy_is_removed_from_scratch(fleet):
    base, scratch = fleet
    _drill(base, scratch)
    assert list((scratch / "s-bravo").iterdir()) == []


# ── the remote snippets are read-only by construction ──────────────────────

@pytest.mark.parametrize("script", [
    rd.MTD_ROOT_CMD,
    rd._latest_script("bravo"),
    rd._copy_sha_script("bravo", "bravo-x.tar.gz"),
    rd.live_hash_script(["/etc/reticulum/storage/transport_identity", "~/.reticulum/x"]),
])
def test_remote_snippets_never_write(script):
    import re
    s = script.replace("2>&1", "").replace("2>/dev/null", "")
    assert ">" not in s
    assert not re.search(r"\b(rm|mv|ln|cp|tee|mkdir|chmod|chown|touch|dd|install)\b", s)


def test_live_hash_script_reports_missing_and_unreadable_in_order(tmp_path):
    (tmp_path / "ok").write_bytes(b"k")
    (tmp_path / "locked").write_bytes(b"k")
    (tmp_path / "locked").chmod(0)
    paths = ["~/ok", "~/missing", "~/locked"]
    try:
        r = subprocess.run(["bash", "-c", rd.live_hash_script(paths)], capture_output=True,
                           text=True, timeout=30,
                           env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SUDO": ""})
    finally:
        (tmp_path / "locked").chmod(0o600)
    got = rd.parse_live_hashes(paths, r.stdout)
    assert got["~/ok"] == ("OK", hashlib.sha256(b"k").hexdigest())
    assert got["~/missing"][0] == "MISSING"
    if os.geteuid() != 0:
        assert got["~/locked"][0] == "UNREADABLE"


def test_short_reply_is_noreply_not_ok():
    got = rd.parse_live_hashes(["a", "b"], "OK " + "0" * 64 + "\n")
    assert got["b"] == ("NOREPLY", "")


# ── pure verdict logic ──────────────────────────────────────────────────────

def test_overall_precedence_and_empty_is_unknown():
    assert rd.overall([]) == UNKNOWN
    assert rd.overall([PASS, WARN]) == WARN
    assert rd.overall([PASS, UNKNOWN, WARN]) == UNKNOWN
    assert rd.overall([UNKNOWN, FAIL]) == FAIL
    assert [rd.exit_code(v) for v in (PASS, WARN, FAIL, UNKNOWN)] == [0, 0, 1, 2]


def test_check_refuses_an_unknown_verdict():
    with pytest.raises(ValueError):
        rd.Check("L1", "x", "OK", "d")


@pytest.mark.parametrize("member,live", [
    ("home/reticulum/storage/transport_identity", "~/.reticulum/storage/transport_identity"),
    ("home/config/meshforge/gateway_identity", "~/.config/meshforge/gateway_identity"),
    ("etc/reticulum/storage/transport_identity", "/etc/reticulum/storage/transport_identity"),
    ("root/.portduino/default/prefs/config.proto", "/root/.portduino/default/prefs/config.proto"),
    ("home/scripts/x_identity", None),
    ("etc/../x", None),
])
def test_archive_live_path(member, live):
    assert rd.archive_live_path(member) == live


def test_mtd_protos_only_from_the_recorded_live_root(tmp_path):
    data = _archive_bytes("b")
    p = tmp_path / "a.tar.gz"
    p.write_bytes(data)
    ids = rd.scan_archive(p)
    assert set(ids.mtd) == {"/root/.portduino/default/prefs/config.proto",
                            "/root/.portduino/default/prefs/device.proto"}
    assert set(ids.rns) == {"/etc/reticulum/storage/transport_identity"}
    p.write_bytes(_archive_bytes("b", record=None))
    assert rd.scan_archive(p).mtd == {}


# ── the one reader every surface uses ──────────────────────────────────────

def _result(checks, finished=NOW):
    return rd.DrillResult(finished - 60, finished, "alpha", checks)


def test_read_last_drill_absent_says_never_run(tmp_path):
    last = rd.read_last_drill(tmp_path, NOW)
    assert last.state == "absent" and "fleet manager" in last.line() and "NEVER" not in last.line()


def test_read_last_drill_round_trip_and_age(tmp_path):
    rd.write_result(_result([rd.Check("L4 copies", "b", FAIL, "x MISSING")]), tmp_path)
    last = rd.read_last_drill(tmp_path, NOW + 3 * 86400)
    assert (last.state, last.verdict, last.stale) == ("ok", FAIL, False)
    assert "FAIL 3 d ago" in last.line() and last.worst == ["FAIL L4 copies b: x MISSING"]


def test_read_last_drill_stale_and_future(tmp_path):
    rd.write_result(_result([rd.Check("L1", "a", PASS, "ok")]), tmp_path)
    assert rd.read_last_drill(tmp_path, NOW + 41 * 86400).stale
    fut = rd.read_last_drill(tmp_path, NOW - 3600)
    assert fut.stale and fut.age_s is None and "UNKNOWN" in fut.line()


def test_hand_edited_verdict_is_unread(tmp_path):
    p = rd.write_result(_result([rd.Check("L1", "a", FAIL, "bad")]), tmp_path)
    d = json.loads(p.read_text())
    d["verdict"] = PASS
    p.write_text(json.dumps(d))
    assert rd.read_last_drill(tmp_path, NOW).state == "unread"


def test_empty_result_reads_unknown(tmp_path):
    rd.write_result(_result([]), tmp_path)
    assert rd.read_last_drill(tmp_path, NOW).verdict == UNKNOWN


# ── scratch: tmpfs or refuse; always removed ───────────────────────────────

def test_scratch_refuses_disk(monkeypatch, tmp_path):
    monkeypatch.delenv("MF_DRILL_SCRATCH", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(rd, "_fstype", lambda p: "ext4")
    with pytest.raises(RuntimeError, match="tmpfs"):
        rd.private_scratch()


def test_run_drill_removes_scratch_and_drills_every_box(fleet, monkeypatch):
    base, scratch = fleet
    cfg = {"this_host": "alpha", "peers": {
        "alpha": {"ip": "alpha.test", "backup_targets": ["bravo"]},
        "bravo": {"ip": "bravo.test", "backup_targets": ["alpha"]}}}
    (base / "alpha" / ".config/meshforge").mkdir(parents=True)
    (base / "alpha" / rd.FLEET_JSON_REL).write_text(json.dumps(cfg))
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    res = rd.run_drill(base / "alpha", NOW, offsite=False, transport=tp)
    assert {c.box for c in res.checks} == {"alpha", "bravo"}
    assert list(scratch.iterdir()) == []


def test_unusable_fleet_json_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("MF_DRILL_SCRATCH", str(tmp_path))
    res = rd.run_drill(tmp_path, NOW)
    assert res.verdict == UNKNOWN and "fleet.json unusable" in res.checks[0].detail


# ── L1 memory (local bare repo stands in for GitHub) ───────────────────────

def _git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, timeout=60,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def memrepo(tmp_path):
    bare = tmp_path / "remote.git"
    _git("init", "--quiet", "--bare", "-b", "main", str(bare))
    mem = tmp_path / "mem"
    _git("init", "--quiet", "-b", "main", str(mem))
    (mem / "a.md").write_text("alpha\n")
    (mem / "b.md").write_text("bravo\n")
    _git("add", ".", cwd=mem)
    _git("commit", "--quiet", "-m", "c1", cwd=mem)
    _git("remote", "add", "origin", str(bare), cwd=mem)
    _git("push", "--quiet", "origin", "main", cwd=mem)
    s = tmp_path / "s"
    s.mkdir()
    return mem, s


def test_l1_pushed_and_equal_passes(memrepo):
    mem, s = memrepo
    c, clone = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == PASS and clone is not None, _details(c)


def test_l1_file_differing_without_a_later_edit_fails(memrepo, monkeypatch):
    """Content differs, yet nothing changed it here since the push (neither
    mtime nor ctime): the off-site copy is not what is on disk."""
    mem, s = memrepo
    (mem / "a.md").write_text("tampered\n")
    monkeypatch.setattr(off, "_changed_at", lambda f: 1_000_000_000.0)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == FAIL and "a.md" in _details(c)


def test_l1_edit_after_push_passes(memrepo):
    mem, s = memrepo
    (mem / "a.md").write_text("newer\n")
    os.utime(mem / "a.md", (time.time() + 60,) * 2)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == PASS and "1 edited after the push" in _details(c)


def test_l1_unpushed_commits_warn_then_fail_when_old(memrepo):
    mem, s = memrepo
    (mem / "c.md").write_text("c\n")
    _git("add", ".", cwd=mem)
    _git("commit", "--quiet", "-m", "c2", cwd=mem)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == WARN
    shutil.rmtree(s)
    s.mkdir()
    c, _ = off.drill_memory(mem, s, "alpha", time.time() + 2 * 86400)
    assert _v(c) == FAIL


def test_l1_no_origin_fails(tmp_path):
    mem = tmp_path / "m"
    _git("init", "--quiet", str(mem))
    c, clone = off.drill_memory(mem, tmp_path, "alpha", time.time())
    assert _v(c) == FAIL and clone is None


def test_l1_unreachable_origin_is_unknown(tmp_path):
    mem = tmp_path / "m"
    _git("init", "--quiet", str(mem))
    _git("remote", "add", "origin", str(tmp_path / "nope.git"), cwd=mem)
    c, _ = off.drill_memory(mem, tmp_path, "alpha", time.time())
    assert _v(c) == UNKNOWN


# ── L3 vault (real age, if installed) ──────────────────────────────────────

def _vault(tmp_path, tamper_plain=False):
    age = shutil.which("age")
    keygen = shutil.which("age-keygen")
    if not (age and keygen):
        pytest.skip("age not installed")
    key = tmp_path / "k.txt"
    subprocess.run([keygen, "-o", str(key)], check=True, capture_output=True, timeout=30)
    recip = subprocess.run([keygen, "-y", str(key)], check=True, capture_output=True,
                           text=True, timeout=30).stdout.strip()
    src = tmp_path / "src"
    _git("init", "--quiet", "-b", "main", str(src))
    (src / "c").write_text("cfg\n")
    _git("add", ".", cwd=src)
    _git("commit", "--quiet", "-m", "cap", cwd=src)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True,
                          text=True, timeout=30).stdout.strip()
    bundle = tmp_path / "b.bundle"
    _git("bundle", "create", "--quiet", str(bundle), "--all", cwd=src)
    vault_src = tmp_path / "vsrc"
    _git("init", "--quiet", "-b", "main", str(vault_src))
    ct = vault_src / rd.VAULT_BUNDLE
    subprocess.run([age, "-r", recip, "-o", str(ct), str(bundle)], check=True, timeout=30)
    plain_sha = rd.sha256_file(bundle) if not tamper_plain else "0" * 64
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (vault_src / "MANIFEST.txt").write_text(
        f"# m\ncreated_utc: {created}\nsource_head: {head}\n"
        f"bundle_sha256_plaintext: {plain_sha}\nbundle_sha256_ciphertext: {rd.sha256_file(ct)}\n")
    _git("add", ".", cwd=vault_src)
    _git("commit", "--quiet", "-m", "v", cwd=vault_src)
    bare = tmp_path / "vault.git"
    _git("clone", "--quiet", "--bare", str(vault_src), str(bare))
    vault = tmp_path / "vault"
    _git("clone", "--quiet", str(bare), str(vault))
    s = tmp_path / "s"
    s.mkdir()
    return vault, key, s


def test_l3_good_vault_passes(tmp_path):
    vault, key, s = _vault(tmp_path)
    c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == PASS, _details(c)
    assert not (s / "fleet-configs.bundle").exists()


def test_l3_plaintext_mismatch_fails(tmp_path):
    vault, key, s = _vault(tmp_path, tamper_plain=True)
    c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == FAIL and "plaintext" in _details(c)


def test_l3_no_key_is_unknown(tmp_path):
    vault, key, s = _vault(tmp_path)
    c = off.drill_vault(vault, tmp_path / "nokey", s, "alpha", time.time())
    assert _v(c) == UNKNOWN and "SEC-POS" in _details(c)


def test_l3_stale_vault_fails(tmp_path):
    vault, key, s = _vault(tmp_path)
    c = off.drill_vault(vault, key, s, "alpha", time.time() + 60 * 86400)
    assert _v(c, "L3 vault") == FAIL and "old" in _details(c)


# ── L2 identity (real gpg, if installed) ───────────────────────────────────

def _identity_repo(tmp_path, plant_seal_mismatch=False):
    gpg = shutil.which("gpg")
    if not gpg:
        pytest.skip("gpg not installed")
    keys = tmp_path / "live"
    keys.mkdir()
    (keys / "transport_identity").write_bytes(KEY_A)
    (keys / "gateway_identity").write_bytes(KEY_B)
    tgz = tmp_path / "ids.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        for f in sorted(keys.iterdir()):
            tf.add(f, arcname=str(f).lstrip("/"))
    pw = tmp_path / "pw"
    pw.write_text("drill-pass\n")
    gh = tmp_path / "gh"
    gh.mkdir(mode=0o700)
    mem = tmp_path / "mem"
    out = mem / "identity_backup"
    out.mkdir(parents=True)
    blob = out / rd.IDENTITY_BACKUP_BLOB
    subprocess.run([gpg, "--homedir", str(gh), "--batch", "--quiet", "--pinentry-mode", "loopback",
                    "--passphrase-file", str(pw), "--symmetric", "-o", str(blob), str(tgz)],
                   check=True, timeout=60, capture_output=True)
    for extra in (["--kill", "gpg-agent"], ["--remove-socketdir"]):
        subprocess.run(["gpgconf", "--homedir", str(gh), *extra], capture_output=True, timeout=30)
    lines = ["# seal", "host alpha", f"blob {rd.sha256_file(blob)}"]
    for f in sorted(keys.iterdir()):
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        if plant_seal_mismatch and f.name == "gateway_identity":
            sha = "0" * 64
        lines.append(f"{sha}  {f}")
    (out / "MANIFEST.sha256").write_text("\n".join(lines) + "\n")
    bare = tmp_path / "remote.git"
    _git("init", "--quiet", "--bare", "-b", "main", str(bare))
    _git("init", "--quiet", "-b", "main", str(mem))
    _git("add", ".", cwd=mem)
    _git("commit", "--quiet", "-m", "ib", cwd=mem)
    _git("remote", "add", "origin", str(bare), cwd=mem)
    _git("push", "--quiet", "origin", "main", cwd=mem)
    s = tmp_path / "s"
    s.mkdir()
    return mem, s, pw, keys


def _local_live(paths):
    out = {}
    for p in paths:
        try:
            out[p] = ("OK", hashlib.sha256(Path(p).read_bytes()).hexdigest())
        except FileNotFoundError:
            out[p] = ("MISSING", "")
    return out


def _l2(tmp_path, **kw):
    mem, s, pw, keys = _identity_repo(tmp_path, **kw)
    l1, clone = off.drill_memory(mem, s, "alpha", time.time())
    assert clone is not None, _details(l1)
    return off.drill_identity(clone, s, "alpha", pw, _local_live), keys, s


def test_l2_blob_decrypts_to_the_seal_and_seal_equals_live(tmp_path):
    c, _, s = _l2(tmp_path)
    assert _v(c) == PASS, _details(c)
    assert "(2/2)" in _details(c)


def test_l2_seal_that_does_not_match_the_blob_fails(tmp_path):
    c, _, _ = _l2(tmp_path, plant_seal_mismatch=True)
    assert _v(c) == FAIL and "blob != seal" in _details(c)


def test_l2_live_key_changed_since_the_seal_fails(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    (keys / "gateway_identity").write_bytes(KEY_A)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert _v(c) == FAIL and "OLD key" in _details(c)


def test_l2_wrong_passphrase_fails(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    pw.write_text("wrong\n")
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert _v(c) == FAIL


def test_l2_no_passphrase_is_unknown(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", tmp_path / "none", _local_live)
    assert _v(c) == UNKNOWN and "SEC-POS" in _details(c)


# ── round 2: the rebuild path (--pull-from takes the TARGET's latest) ──────

def test_address_answering_as_another_box_fails(fleet):
    base, scratch = fleet
    c = _drill(base, scratch, answers_as={"alpha": "charlie"})
    assert _v(c, "L4 copies") == FAIL and "answered as 'charlie'" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_newer_local_only_archive_warns_and_drills_the_peer_copy(fleet):
    """Manager box 12-03: a manual local run moved the box's latest; peers still
    restore the older nightly. That is a WARN with the gap, and the dry-run
    must drill what --pull-from would fetch: the PEER's latest."""
    base, scratch = fleet
    newer = "20261207-070000"
    _store(base / "bravo", "bravo", _archive_bytes("bravo", record=GAP, stamp=newer), stamp=newer)
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == WARN and "4.0 h newer, NOT pushed" in _details(c)
    assert _v(c, "L4 dryrun") == PASS and f"bravo-{STAMP}.tar.gz from alpha" in _details(c)


def test_peer_restore_point_too_old_fails(fleet):
    base, scratch = fleet
    old = "20261101-030000"
    _store(base / "alpha", "bravo", _archive_bytes("bravo", stamp=old), stamp=old)
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == FAIL and "alpha restores bravo-20261101" in _details(c)


def test_peer_older_copy_with_different_bytes_than_the_box_fails(fleet):
    base, scratch = fleet
    older = "20261206-030000"
    _store(base / "bravo", "bravo", _archive_bytes("bravo", stamp=older), stamp=older, latest=False)
    _store(base / "alpha", "bravo", _archive_bytes("bravo", stamp=older, proto=b"x"), stamp=older)
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == FAIL and "differs from the box's copy" in _details(c)


def test_resolve_addrs_prefers_an_alias_that_answers_as_the_box():
    hosts = {"natted": "natted", "short": "long-name", "dead": None}
    got = rd.resolve_addrs({"natted": "10.0.0.9", "long-name": "ln.x", "rawip": "192.0.2.4",
                            "manager": "m.x"}, "manager", ["natted", "short", "dead"],
                           hosts.get)
    assert got == {"natted": "natted", "long-name": "short", "rawip": "192.0.2.4"}


def test_transport_never_auto_accepts_host_keys():
    assert "StrictHostKeyChecking=accept-new" not in rd.SSH_OPTS
    assert "StrictHostKeyChecking=no" not in rd.SSH_OPTS


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir search bits")
def test_file_under_an_unsearchable_dir_is_unreadable_never_missing(tmp_path):
    """The /root case: the user cannot tell absent from hidden — never MISSING."""
    d = tmp_path / "rootish"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "key").write_bytes(b"k")
    d.chmod(0)
    paths = ["~/rootish/sub/key", "~/rootish/sub/nokey", "~/.reticulum/storage/x"]
    try:
        r = subprocess.run(["bash", "-c", rd.live_hash_script(paths)], capture_output=True,
                           text=True, timeout=30,
                           env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SUDO": ""})
    finally:
        d.chmod(0o755)
    got = rd.parse_live_hashes(paths, r.stdout)
    assert got["~/rootish/sub/key"][0] == "UNREADABLE"
    assert got["~/rootish/sub/nokey"][0] == "UNREADABLE"
    assert got["~/.reticulum/storage/x"][0] == "MISSING"      # ~ itself is searchable


# ── the TUI surface (Fleet Backup → Restore Drill) ─────────────────────────

def _tui():
    import sys
    from types import SimpleNamespace
    sys.path.insert(0, str(Path(rd.REPO) / "src" / "launcher_tui"))
    from handlers import fleet_backup as h
    shown = []
    handler = object.__new__(h.FleetBackupHandler)
    handler.ctx = SimpleNamespace(dialog=SimpleNamespace(
        yesno=lambda t, m, **k: shown.append(("yesno", t, m)) or False,
        infobox=lambda t, m: shown.append(("info", t, m)),
        textbox=lambda t, m, **k: shown.append(("text", t, m))))
    return h, handler, shown


@pytest.mark.parametrize("last,label", [
    (rd.LastDrill("absent", scheduled=False), rd.NO_RESULT_HERE),
    (rd.LastDrill("unread"), "result UNREADABLE"),
    (rd.LastDrill("ok", FAIL, 3 * 86400), "FAIL 3 d ago"),
    (rd.LastDrill("ok", PASS, 50 * 86400, stale=True), "PASS 50 d ago — STALE"),
    (rd.LastDrill("ok", PASS, None, stale=True), "PASS, age UNKNOWN"),
])
def test_menu_label_says_verdict_and_age(last, label):
    h, _, _ = _tui()
    assert h._drill_label(last) == label


def test_menu_offers_the_drill_and_dispatch_wires_it():
    src = (Path(rd.REPO) / "src/launcher_tui/handlers/fleet_backup.py").read_text()
    assert '("drill", f"Restore Drill' in src
    assert '"drill": ("Restore Drill", self._restore_drill)' in src


def test_declining_shows_the_last_result_and_runs_nothing(tmp_path):
    from unittest import mock
    h, handler, shown = _tui()
    rd.write_result(_result([rd.Check("L4 dryrun", "moc", FAIL, "rc 3")]), tmp_path)
    with mock.patch.object(h, "read_last_drill", lambda: rd.read_last_drill(tmp_path, NOW)), \
         mock.patch.object(h.subprocess, "Popen") as run:
        handler._restore_drill()
    run.assert_not_called()
    assert shown[0][0] == "yesno" and "restore drill: FAIL" in shown[0][2]
    assert "L4 dryrun moc: rc 3" in shown[0][2]


@pytest.mark.parametrize("rc,title", [(0, "UNKNOWN (no result recorded; rc 0)"),
                                      (1, "UNKNOWN (no result recorded; rc 1)")])
def test_running_without_a_fresh_record_is_unknown_whatever_the_rc(rc, title):
    """r3 F9: sudo errors and tracebacks exit 1 too — the title comes from the RECORD."""
    from types import SimpleNamespace
    from unittest import mock
    h, handler, shown = _tui()
    handler.ctx.dialog.yesno = lambda *a, **k: True
    with mock.patch.object(h, "read_last_drill", lambda: rd.LastDrill("absent")), \
         mock.patch.object(h, "_run_drill_bounded", return_value=("the drill's words", rc)) as run:
        handler._restore_drill()
    run.assert_called_once()
    assert shown[-1] == ("text", f"Restore Drill — {title}", "the drill's words")


def test_bounded_runner_returns_output_and_rc():
    h, _, _ = _tui()
    assert h._run_drill_bounded(["bash", "-c", "echo hi; exit 3"]) == ("hi\n", 3)


def test_bounded_runner_sends_term_first_on_timeout(tmp_path, monkeypatch):
    """TERM is what lets the drill remove its tmpfs scratch (r2)."""
    h, _, _ = _tui()
    monkeypatch.setattr(h, "_DRILL_TIMEOUT_S", 1)
    mark = tmp_path / "got-term"
    script = f"trap 'touch {mark}; exit 7' TERM; sleep 30 >/dev/null 2>&1 & wait"
    with pytest.raises(subprocess.TimeoutExpired):
        h._run_drill_bounded(["bash", "-c", script])
    assert mark.exists()


def test_the_guard_stub_is_what_an_unmocked_tui_run_executes():
    h, handler, shown = _tui()
    handler.ctx.dialog.yesno = lambda *a, **k: True
    from unittest import mock
    with mock.patch.object(h, "read_last_drill", lambda: rd.LastDrill("absent")):
        handler._restore_drill()
    assert shown[-1][2].strip() == "STUB DRILL" and "rc 99" in shown[-1][1]


# ── review r1 folds ─────────────────────────────────────────────────────────

def test_tui_under_sudo_runs_the_drill_as_the_real_user(monkeypatch):
    h, _, _ = _tui()
    monkeypatch.setattr(h.os if hasattr(h, "os") else os, "geteuid", lambda: 0)
    import pwd
    from types import SimpleNamespace
    monkeypatch.setattr(h, "get_real_username", lambda: "operator")
    monkeypatch.setattr(pwd, "getpwnam", lambda n: SimpleNamespace(pw_uid=1000))
    argv = h._drill_argv()
    assert argv[:5] == ["sudo", "-u", "operator", "-H", "--"]


def test_tui_as_root_with_no_operator_refuses_and_runs_nothing(monkeypatch):
    from unittest import mock
    h, handler, shown = _tui()
    handler.ctx.dialog.yesno = lambda *a, **k: True
    handler.ctx.dialog.msgbox = lambda t, m: shown.append(("msg", t, m))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(h, "get_real_username", lambda: "root")
    with mock.patch.object(h, "read_last_drill", lambda: rd.LastDrill("absent")), \
         mock.patch.object(h.subprocess, "Popen") as run:
        handler._restore_drill()
    run.assert_not_called()
    assert shown[-1][1] == "Restore Drill — not run"


def test_a_crashing_leg_is_unknown_not_a_crash(fleet, monkeypatch):
    base, scratch = fleet
    cfg = {"this_host": "alpha", "peers": {"alpha": {"ip": "a", "backup_targets": ["bravo"]}}}
    (base / "alpha" / ".config/meshforge").mkdir(parents=True)
    (base / "alpha" / rd.FLEET_JSON_REL).write_text(json.dumps(cfg))

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("git", 120)
    monkeypatch.setattr(rd, "drill_box", boom)
    monkeypatch.setattr(off, "drill_memory", boom)
    res = rd.run_drill(base / "alpha", NOW, transport=FakeTransport(base, "alpha", ["alpha"]))
    assert res.verdict == UNKNOWN
    assert any("the drill itself failed here: TimeoutExpired" in c.detail for c in res.checks)
    assert {c.leg for c in res.checks} >= {"L1 memory", "L2 identity", "L3 vault", "L4 copies"}


def test_main_maps_an_unforeseen_crash_to_exit_2(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(rd, "run_drill", lambda *a, **k: (_ for _ in ()).throw(KeyError("x")))
    assert rd.main([]) == 2
    # recorded as UNKNOWN: a crash must not leave the previous PASS standing (r2)
    last = rd.read_last_drill(tmp_path)
    assert last.state == "ok" and last.verdict == UNKNOWN
    assert "the drill crashed: KeyError" in last.worst[0]


@pytest.mark.parametrize("argv,recorded", [([], True), (["--no-offsite"], False),
                                           (["--box", "b"], False)])
def test_only_a_full_run_is_recorded(tmp_path, monkeypatch, argv, recorded):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(rd, "run_drill",
                        lambda *a, **k: _result([rd.Check("L4 copies", "b", PASS, "ok")]))
    assert rd.main(argv) == 0
    assert (tmp_path / rd.RESULT_REL).exists() == recorded


def test_peer_address_is_names_first_like_fleet_backup():
    assert rd.peer_address({"name": "n", "ip": "192.0.2.1"}) == "n"
    assert rd.peer_address({"ip": "192.0.2.1"}) == "192.0.2.1"
    assert rd.peer_address({}) == ""
    src = (Path(rd.REPO) / "scripts/fleet_backup.sh").read_text()
    assert "peers[t].get('name') or peers[t].get('ip', '')" in src   # the writer's rule


@pytest.mark.parametrize("check", [{"verdict": "FAIL"}, "not-a-dict", {"verdict": "FAIL", "leg": 1}])
def test_malformed_check_entries_read_unread_never_crash(tmp_path, check):
    p = tmp_path / rd.RESULT_REL
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"verdict": FAIL, "finished": NOW, "checks": [check]}))
    last = rd.read_last_drill(tmp_path, NOW)
    assert last.state in ("unread", "ok")
    last.line()


def test_missing_keys_in_a_check_read_unread(tmp_path):
    p = tmp_path / rd.RESULT_REL
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"verdict": FAIL, "finished": NOW, "checks": [{"verdict": "FAIL"}]}))
    assert rd.read_last_drill(tmp_path, NOW).state == "unread"


def test_source_head_must_match_a_full_head_exactly():
    h40 = "a" * 40
    heads = f"{h40} refs/heads/main\n"
    assert off.head_in_bundle(h40, heads)
    assert not off.head_in_bundle("", heads)
    assert not off.head_in_bundle("aaaaaaa", heads)
    assert not off.head_in_bundle("b" * 40, heads)
    # a full-length id inside a LONGER hash / a ref name is not that head
    assert not off.head_in_bundle(h40, f"{'a' * 64} refs/heads/main\n")
    assert not off.head_in_bundle(h40, f"{'c' * 40} refs/heads/{h40}\n")


def test_archived_protos_outside_the_boxs_live_root_warn(tmp_path):
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", record=None))      # protos under /root/.portduino
    ids = rd.scan_archive(p)
    assert ids.mtd_uncompared == 2 and len(ids.mtd_all) == 2
    out = rd.compare_identities(ids, {}, ("SEEN", "/var/lib/meshtasticd/.portduino/default"))
    assert (WARN, "2 meshtasticd identity proto(s) archived outside the live root "
                  "/var/lib/meshtasticd/.portduino/default — not what the box runs") in out


def test_pre_record_archive_is_compared_at_the_live_root(tmp_path):
    """No record, but the box SAYS where it runs from: compare there (r4)."""
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", record=None, proto=b"cfg"))
    ids = rd.scan_archive(p)
    sha = lambda b: ("OK", hashlib.sha256(b).hexdigest())  # noqa: E731
    live = {"/root/.portduino/default/prefs/config.proto": sha(b"cfg"),
            "/root/.portduino/default/prefs/device.proto": sha(b"dev"),
            "/etc/reticulum/storage/transport_identity": sha(KEY_A),
            "~/.reticulum/storage/transport_identity": ("MISSING", ""),
            "~/.config/meshforge/gateway_identity": ("MISSING", "")}
    out = rd.compare_identities(ids, live, ("SEEN", "/root/.portduino/default"))
    assert out == [(PASS, "1 RNS identity + 2 meshtasticd proto(s) == live")]


def test_box_identity_at_a_root_the_archive_lacks_fails(tmp_path):
    """r4: `verdict=no-unit` (or any record) cannot vouch for the box."""
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", record="live=ABSENT\nverdict=no-unit\n"))
    ids = rd.scan_archive(p)
    live = {"/var/lib/meshtasticd/.portduino/default/prefs/config.proto": ("OK", "a" * 64),
            "/var/lib/meshtasticd/.portduino/default/prefs/device.proto": ("MISSING", "")}
    out = rd.compare_identities(ids, live, ("SEEN", "/var/lib/meshtasticd/.portduino/default"))
    assert any(v == FAIL and "a restore brings a NEW node" in d for v, d in out)


def test_gateway_identity_the_box_holds_must_be_archived(tmp_path):
    """r4: the writer promises gateway_identity; a box key the archive lacks FAILs."""
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b"))
    ids = rd.scan_archive(p)
    live = {"~/.config/meshforge/gateway_identity": ("OK", "b" * 64)}
    out = rd.compare_identities(ids, live, ("ABSENT", None))
    assert (FAIL, "the box HAS ~/.config/meshforge/gateway_identity but the archive does not — "
                  "a restore loses that key") in out


def test_promised_identities_are_what_fleet_backup_copies():
    src = (Path(rd.REPO) / "scripts/fleet_backup.sh").read_text()
    assert "/etc/reticulum/storage/transport_identity" in src
    assert '"$mf_config/gateway_identity"' in src
    for live in rd.RNS_STD_IDENTITIES:
        assert any(live.startswith(l) for _, l in rd.ARCHIVE_TO_LIVE), live


def test_hollow_archive_on_a_box_with_a_node_identity_fails(fleet):
    """r4: manifest only; the box runs meshtasticd with an identity."""
    base, scratch = fleet
    top = f"bravo-{STAMP}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(f"{top}/manifest.json")
        ti.size = 2
        tf.addfile(ti, io.BytesIO(b"{}"))
    _store(base / "bravo", "bravo", buf.getvalue())
    _store(base / "alpha", "bravo", buf.getvalue())
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == FAIL and "NEW node" in _details(c)


def test_a_planted_archive_name_is_never_fetched(fleet):
    """r4 F1: a peer's latest may only be <box>-YYYYMMDD-HHMMSS[-gap].tar.gz."""
    base, scratch = fleet
    d = base / "alpha" / rd.STORE_REL / "bravo"
    evil = "bravo-x'+str(1)+'.tar.gz"
    (d / evil).write_bytes(b"x")
    (d / "latest.tar.gz").unlink()
    (d / "latest.tar.gz").symlink_to(evil)
    c = _drill(base, scratch)
    assert _v(c, "L4 copies") == FAIL and "not a bravo archive name" in _details(c)


# ── Fable r2: pin the invariants that survived planted faults ──────────────

def _fleet3(tmp_path, monkeypatch):
    """bravo backed up to alpha AND charlie."""
    base = tmp_path / "boxes3"
    for b in ("alpha", "bravo", "charlie"):
        (base / b).mkdir(parents=True)
        _live(base / b)
    data = _archive_bytes("bravo")
    for b in ("bravo", "alpha", "charlie"):
        _store(base / b, "bravo", data)
    s = tmp_path / "s3"
    s.mkdir()
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    return base, s


def test_one_unreachable_target_of_two_is_unknown_never_pass(tmp_path, monkeypatch):
    base, s = _fleet3(tmp_path, monkeypatch)
    tp = FakeTransport(base, "alpha", ["alpha", "bravo", "charlie"], down=("charlie",))
    c = rd.drill_box("bravo", ["alpha", "charlie"], tp, s, NOW)
    assert _v(c, "L4 copies") == UNKNOWN
    assert "== on all" not in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-0 files")
@pytest.mark.parametrize("rel", ["_root/etc/reticulum/storage/transport_identity",
                                 "_root/root/.portduino/default/prefs/config.proto"])
def test_an_unreadable_live_identity_is_unknown(fleet, rel):
    base, scratch = fleet
    f = base / "bravo" / rel
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "u"
    s.mkdir()
    f.chmod(0)
    try:
        c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)   # no snapshot: it would read the 0-mode file
    finally:
        f.chmod(0o600)
    assert _v(c, "L4 content") == UNKNOWN and "unreadable" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_archive_without_any_reticulum_fails_when_the_box_has_a_key(fleet):
    """Fable r2 case A: no etc/home reticulum in the archive at all."""
    base, scratch = fleet
    data = _archive_bytes("bravo", reticulum=False)
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == FAIL
    assert "/etc/reticulum/storage/transport_identity but the archive does not" in _details(c)


def test_pulled_copy_that_arrives_corrupt_is_unknown(fleet):
    base, scratch = fleet

    class Corrupting(FakeTransport):
        def fetch(self, box, rel, dest):
            ok = super().fetch(box, rel, dest)
            b = bytearray(dest.read_bytes())
            b[len(b) // 2] ^= 0xFF                 # flip a byte that is surely not already that
            dest.write_bytes(bytes(b))
            return ok
    tp = Corrupting(base, "alpha", ["alpha", "bravo"])
    s = scratch / "c"
    s.mkdir()
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == UNKNOWN and "intact" in _details(c)


def test_restore_dry_run_gets_the_private_scratch_as_tmpdir(fleet, tmp_path):
    base, scratch = fleet
    seen = tmp_path / "tmpdir-seen"
    fake = tmp_path / "fake_restore.sh"
    fake.write_text(f'echo "$TMPDIR" > {seen}\nexit 0\n')
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "t"
    s.mkdir()
    rd.drill_box("bravo", ["alpha"], tp, s, NOW, restore_script=fake)
    assert seen.read_text().strip() == str(s)


def test_unreadable_archive_fails(fleet):
    base, scratch = fleet
    junk = b"not a tarball at all" * 10
    _store(base / "bravo", "bravo", junk)
    _store(base / "alpha", "bravo", junk)
    c = _drill(base, scratch)
    assert _v(c, "L4 dryrun") == FAIL and _v(c, "L4 content") == FAIL
    assert "contents not compared" in _details(c)


def test_live_hash_never_prompts_for_a_password():
    assert 'S="${SUDO-sudo -n}"' in rd.live_hash_script(["/x"])


def test_box_listing_itself_or_duplicates_is_said(fleet):
    base, scratch = fleet
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "self"
    s.mkdir()
    c = rd.drill_box("bravo", ["bravo"], tp, s, NOW)
    assert _v(c, "L4 copies") == FAIL and "lists ITSELF" in _details(c)
    c = rd.drill_box("bravo", ["alpha", "alpha"], tp, s, NOW)
    assert "duplicate backup targets" in _details(c) and "== on all 1 target(s)" in _details(c)


def test_target_newer_than_the_box_latest_is_worded_as_such(fleet):
    base, scratch = fleet
    newer = "20261207-070000"
    _store(base / "alpha", "bravo", _archive_bytes("bravo", stamp=newer), stamp=newer)
    c = _drill(base, scratch)
    assert "NEWER than the box's own latest" in _details(c) and "-4.0 h" not in _details(c)


def test_hard_linked_identity_member_is_compared(tmp_path):
    top = "b-20261207-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(f"{top}/etc/reticulum/storage/other_identity")
        ti.size = 64
        tf.addfile(ti, io.BytesIO(KEY_B))
        ln = tarfile.TarInfo(f"{top}/etc/reticulum/storage/transport_identity")
        ln.type = tarfile.LNKTYPE
        ln.linkname = f"{top}/etc/reticulum/storage/other_identity"
        tf.addfile(ln)
    p = tmp_path / "h.tar.gz"
    p.write_bytes(buf.getvalue())
    ids = rd.scan_archive(p)
    assert ids.rns["/etc/reticulum/storage/transport_identity"] == hashlib.sha256(KEY_B).hexdigest()


@pytest.mark.parametrize("checks,finished", [
    ([{"leg": "L1", "box": "a", "verdict": "FAILED", "detail": "x"}], NOW),
    ([{"leg": "L1", "box": "a", "verdict": "PASS", "detail": "x"}], float("nan")),
])
def test_unknown_verdicts_and_nan_stamps_read_unread(tmp_path, checks, finished):
    p = tmp_path / rd.RESULT_REL
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"verdict": PASS, "finished": finished, "checks": checks}))
    assert rd.read_last_drill(tmp_path, NOW).state == "unread"


def test_malformed_fleet_peer_is_a_fail_not_dropped(tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / ".config/meshforge").mkdir(parents=True)
    (home / rd.FLEET_JSON_REL).write_text(json.dumps({"this_host": "a", "peers": {
        "a": {"ip": "a", "backup_targets": []}, "b": "oops", "c": {"ip": "c", "backup_targets": "x"}}}))
    res = rd.run_drill(home, NOW, offsite=False, transport=FakeTransport(tmp_path, "a", ["a"]))
    bad = {c.box for c in res.checks if "malformed" in c.detail}
    assert bad == {"b", "c"} and res.verdict == FAIL


# ── main(): root, lock, result write, stale status, flock, sweep, TERM ─────

def test_main_refuses_root(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(rd, "run_drill", lambda *a, **k: pytest.fail("ran as root"))
    assert rd.main([]) == 2


def test_main_unwritable_lock_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    (tmp_path / rd.LOCK_REL).mkdir(parents=True)          # a directory where the lock goes
    assert rd.main([]) == 2


def test_main_unwritable_result_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(rd, "run_drill",
                        lambda *a, **k: _result([rd.Check("L4 copies", "b", PASS, "ok")]))
    (tmp_path / rd.RESULT_REL).mkdir(parents=True)        # a directory where the result goes
    assert rd.main([]) == 2


def test_main_status_of_a_stale_result_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    rd.write_result(_result([rd.Check("L1", "a", PASS, "ok")], finished=time.time() - 50 * 86400),
                    tmp_path)
    assert rd.main(["--status"]) == 2
    rd.write_result(_result([rd.Check("L1", "a", PASS, "ok")], finished=time.time()), tmp_path)
    assert rd.main(["--status"]) == 0


def test_main_held_lock_is_not_a_result(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(rd, "run_drill", lambda *a, **k: pytest.fail("ran under a held lock"))
    lp = tmp_path / rd.LOCK_REL
    lp.parent.mkdir(parents=True)
    with open(lp, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert rd.main([]) == 75


def test_main_sweeps_a_killed_runs_scratch(tmp_path, monkeypatch):
    sd = tmp_path / "scr"
    leftover = sd / (rd.SCRATCH_PREFIX + "old")
    leftover.mkdir(parents=True)
    (leftover / "plaintext").write_bytes(b"k")
    monkeypatch.setenv("MF_DRILL_SCRATCH", str(sd))
    monkeypatch.setattr(rd, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(rd, "run_drill",
                        lambda *a, **k: _result([rd.Check("L4 copies", "b", PASS, "ok")]))
    rd.main(["--no-offsite"])
    assert not leftover.exists()


def test_sigterm_mid_drill_removes_the_scratch(tmp_path):
    """Fable r2: TERM left a pulled archive in tmpfs (finally alone does not run)."""
    sd = tmp_path / "scr"
    sd.mkdir()
    mark = tmp_path / "in-drill"
    helper = tmp_path / "h.py"
    helper.write_text(f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(Path(rd.REPO) / 'src')!r})
from utils import restore_drill as rd
home = Path({str(tmp_path)!r}) / "home"
(home / ".config/meshforge").mkdir(parents=True)
(home / rd.FLEET_JSON_REL).write_text('{{"this_host": "a", "peers": {{"a": {{"ip": "a", "backup_targets": ["b"]}}}}}}')
rd.get_real_user_home = lambda: home
rd._probe_hostname = lambda a: None                 # never the real fleet (r6)
import utils.fleet_hosts as fh
fh.resolve_fleet_hosts = lambda *a, **k: []
def slow(box, targets, tp, scratch, now, **k):
    (scratch / "pulled.tar.gz").write_bytes(b"secret")
    Path({str(mark)!r}).write_text(str(scratch))
    time.sleep(60)
    return []
rd.drill_box = slow
sys.exit(rd.main(["--no-offsite"]))
""")
    fakebin = tmp_path / "nonet"
    fakebin.mkdir()
    dialed = tmp_path / "DIALED"
    for tool in ("ssh", "scp"):
        f = fakebin / tool
        f.write_text(f"#!/bin/sh\ntouch {dialed}\nexit 255\n")
        f.chmod(0o755)
    env = {**os.environ, "MF_DRILL_SCRATCH": str(sd),
           "PATH": f"{fakebin}:{os.environ['PATH']}"}
    p = subprocess.Popen([sys_executable(), str(helper)], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if mark.exists():
                break
            time.sleep(0.05)
        assert mark.exists(), "helper never reached the drill"
        p.terminate()
        rc = p.wait(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == 128 + 15
    assert list(sd.iterdir()) == []
    assert not dialed.exists(), "the helper dialed out over ssh"


def sys_executable():
    import sys
    return sys.executable


# ── L1/L2/L3 legs that survived planted faults ─────────────────────────────

def test_l1_dead_writer_fails_even_with_equal_heads(memrepo):
    """Fable r2: heads equal + edits/new files never pushed for 400 days read PASS."""
    mem, s = memrepo
    (mem / "a.md").write_text("edited, never pushed\n")
    (mem / "new.md").write_text("never committed\n")
    c, _ = off.drill_memory(mem, s, "alpha", time.time() + 400 * 86400)
    assert _v(c) == FAIL and "is the memory sync cron running" in _details(c)


def test_l1_recent_pending_change_is_fine(memrepo):
    mem, s = memrepo
    (mem / "new.md").write_text("fresh\n")
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == PASS and "1 change(s) not yet off-site" in _details(c)


def test_l1_offsite_head_not_in_local_history_fails(memrepo):
    mem, s = memrepo
    _git("commit", "--quiet", "--amend", "-m", "rewritten", cwd=mem)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == FAIL and "not in local history" in _details(c)


def test_l2_unreadable_live_keys_are_unknown(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", pw, lambda paths: {p: ("UNREADABLE", "") for p in paths})
    assert _v(c) == UNKNOWN and "unreadable" in _details(c)


def test_l2_blob_not_the_sealed_one_fails(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    blob = mem / "identity_backup" / rd.IDENTITY_BACKUP_BLOB
    blob.write_bytes(blob.read_bytes() + b"x")
    _git("commit", "--quiet", "-am", "swap", cwd=mem)
    _git("push", "--quiet", "origin", "main", cwd=mem)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert _v(c) == FAIL and "'stale'" in _details(c)


def test_l3_ciphertext_not_the_manifests_fails(tmp_path):
    vault, key, s = _vault(tmp_path)
    m = vault / "MANIFEST.txt"
    txt = m.read_text().splitlines()
    m.write_text("\n".join(ln if not ln.startswith("bundle_sha256_ciphertext")
                           else "bundle_sha256_ciphertext: " + "0" * 64 for ln in txt) + "\n")
    _git("commit", "--quiet", "-am", "t", cwd=vault)
    _git("push", "--quiet", "origin", "HEAD", cwd=vault)
    c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == FAIL and "ciphertext" in _details(c)


def test_l3_bundle_that_does_not_verify_fails(tmp_path, monkeypatch):
    vault, key, s = _vault(tmp_path)
    real = off._git

    def fake(args, *a, **k):
        r = real(args, *a, **k)
        if list(args[:2]) == ["bundle", "verify"]:
            return subprocess.CompletedProcess(r.args, 1, b"", b"lacks prerequisite")
        return r
    monkeypatch.setattr(off, "_git", fake)
    c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == FAIL and "bundle verify rc 1" in _details(c)


def test_the_cron_line_is_one_constant_harness_audit_compares_exactly():
    """Writer (--cron-line) and reader (harness_audit 8b) share ONE constant (r4)."""
    r = subprocess.run([__import__("sys").executable, str(Path(rd.REPO) / "scripts/restore_drill.py"),
                        "--cron-line"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == rd.CRON_LINE
    audit = (Path(rd.REPO) / "scripts/harness_audit.sh").read_text()
    assert '"$REPO/scripts/restore_drill.py" --cron-line' in audit
    assert 'grep -Fxq -- "$want"' in audit
    assert rd.CRON_LINE.startswith("0 8 7 * * /opt/meshforge/scripts/restore_drill.py ")
    assert rd.CRON_LINE.endswith("cron_verdict.sh restore_drill $?")
    for flag in ("--status", "--box", "--no-offsite", "MF_DRILL_SCRATCH", "||"):
        assert flag not in rd.CRON_LINE



# ── Fable r3 folds ──────────────────────────────────────────────────────────

def test_l1_copied_in_file_with_an_old_mtime_is_not_ancient(memrepo):
    """r3 F6: `cp -p` keeps an old mtime; ctime says it arrived NOW."""
    mem, s = memrepo
    (mem / "copied.md").write_text("x\n")
    os.utime(mem / "copied.md", (time.time() - 30 * 86400,) * 2)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == PASS, _details(c)


def test_l1_lag_is_the_oldest_unpushed_commit_not_the_offsite_head(memrepo):
    """r3 F5: a quiet repo (head 5 d old) + a commit seconds ago is not 5 d of lag."""
    mem, s = memrepo
    (mem / "c.md").write_text("c\n")
    _git("add", ".", cwd=mem)
    _git("commit", "--quiet", "-m", "c2", cwd=mem)
    c, _ = off.drill_memory(mem, s, "alpha", time.time() + 60)
    assert _v(c) == WARN and "1 unpushed local commit(s); the oldest" in _details(c)
    assert " h old" in _details(c)


def test_age_wording_uses_hours_below_two_days():
    v, d = rd.age_verdict(13 * 3600, 12 * 3600, "x")
    assert v == FAIL and d == "x is 13.0 h old (bound 12.0 h)"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir write bits")
def test_read_only_dirs_in_scratch_are_removed(tmp_path):
    """r3 F2: a 0555 dir from an archive left plaintext behind ignore_errors."""
    d = tmp_path / (rd.SCRATCH_PREFIX + "x")
    ro = d / "etc/reticulum/storage"
    ro.mkdir(parents=True)
    (ro / "transport_identity").write_bytes(KEY_A)
    ro.chmod(0o555)
    (d / "etc").chmod(0o555)
    assert rd.remove_tree(d) and not d.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_dry_run_of_an_archive_with_a_read_only_dir_is_clean(tmp_path):
    """r3 F2: the EXIT trap's rm failed under set -e -> rc 1 + extraction left behind."""
    top = "ro-20261207-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {f"{top}/manifest.json": b'{"hostname":"ro"}',
                           f"{top}/etc/reticulum/storage/transport_identity": KEY_A}.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        di = tarfile.TarInfo(f"{top}/etc/reticulum/storage")
        di.type, di.mode = tarfile.DIRTYPE, 0o555
        tf.addfile(di)
    arc = tmp_path / f"{top}.tar.gz"
    arc.write_bytes(buf.getvalue())
    tmp = tmp_path / "t"
    tmp.mkdir()
    r = subprocess.run(["bash", str(Path(rd.REPO) / "scripts/fleet_restore.sh"), str(arc), "--dry-run"],
                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp),
                            "LC_ALL": "C"}, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert list(tmp.iterdir()) == []


def test_null_this_host_is_unknown_and_render_never_raises(tmp_path):
    home = tmp_path / "h"
    (home / ".config/meshforge").mkdir(parents=True)
    (home / rd.FLEET_JSON_REL).write_text(json.dumps({"this_host": None, "peers": {"a": {}}}))
    res = rd.run_drill(home, NOW, offsite=False)
    assert res.verdict == UNKNOWN
    rd.render(res)
    rd.render(rd.DrillResult(0, 1, None, [rd.Check("L1", None, PASS, None)]))


def test_finish_records_unknown_when_render_breaks(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "render", lambda res: (_ for _ in ()).throw(TypeError("x")))
    rc = rd.finish(_result([rd.Check("L1", "a", PASS, "ok")]), tmp_path, True)
    assert rc == 2 and rd.read_last_drill(tmp_path).verdict == UNKNOWN


def test_protos_outside_the_recorded_root_are_counted_not_dropped(tmp_path):
    rec = "live=/var/lib/meshtasticd/.portduino/default\nstate=running\nverdict=no-unit\n"
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", record=rec))
    ids = rd.scan_archive(p)
    assert ids.mtd == {} and ids.mtd_uncompared == 2


@pytest.mark.parametrize("exc,word", [(subprocess.TimeoutExpired("age", 1), "did not finish")])
def test_l3_age_hang_is_unknown(tmp_path, monkeypatch, exc, word):
    vault, key, s = _vault(tmp_path)
    real = subprocess.run

    def fake(argv, *a, **k):
        if argv and argv[0] == "age":
            raise exc
        return real(argv, *a, **k)
    monkeypatch.setattr(rd.subprocess, "run", fake)
    c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == UNKNOWN and word in _details(c)


def test_restore_script_env_is_only_what_the_drill_names(fleet, tmp_path, monkeypatch):
    """r3 F8 (m29): caller env must never steer the restore script."""
    base, scratch = fleet
    for k in ("SUDO_USER", "MESHFORGE_TARGET_USER", "MF_RESTORE_ROOT"):
        monkeypatch.setenv(k, "steer")
    dump = tmp_path / "env.txt"
    fake = tmp_path / "fake_restore.sh"
    fake.write_text(f"env > {dump}\nexit 0\n")
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "e"
    s.mkdir()
    rd.drill_box("bravo", ["alpha"], tp, s, NOW, restore_script=fake)
    keys = {ln.split("=", 1)[0] for ln in dump.read_text().splitlines()}
    assert not keys & {"SUDO_USER", "MESHFORGE_TARGET_USER", "MF_RESTORE_ROOT"}


def test_tui_runner_starts_a_new_session_so_sudo_relays_term():
    """r3 F1: sudo drops a signal sent from its own process group."""
    h, _, _ = _tui()
    import inspect
    assert "start_new_session=True" in inspect.getsource(h._run_drill_bounded)


def test_tui_title_comes_from_a_fresh_record(tmp_path):
    h, _, _ = _tui()
    t0 = time.time()
    rd.write_result(_result([rd.Check("L1", "a", FAIL, "x")], finished=time.time()), tmp_path)
    assert h._title_from_record(rd.read_last_drill(tmp_path), t0 - 1, 1) == "Restore Drill — FAIL"
    old = rd.read_last_drill(tmp_path, time.time() + 3600)
    assert "no result recorded" in h._title_from_record(old, t0 + 3000, 0)


def test_tui_unknown_user_is_refused(monkeypatch):
    h, _, _ = _tui()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(h, "get_real_username", lambda: "unknown-no-such-user-xyz")
    assert h._drill_argv() is None


def test_l1_old_quiet_head_plus_a_fresh_commit_is_not_lag(tmp_path):
    """r3 F5 pinned for real: the pushed head is 5 d old, the unpushed commit is new."""
    old = time.time() - 5 * 86400
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_AUTHOR_DATE": f"@{int(old)} +0000", "GIT_COMMITTER_DATE": f"@{int(old)} +0000"}
    bare = tmp_path / "r.git"
    _git("init", "--quiet", "--bare", "-b", "main", str(bare))
    mem = tmp_path / "m"
    _git("init", "--quiet", "-b", "main", str(mem))
    (mem / "a.md").write_text("a\n")
    subprocess.run(["git", "add", "."], cwd=mem, check=True, env=env, timeout=30)
    subprocess.run(["git", "commit", "--quiet", "-m", "old"], cwd=mem, check=True, env=env, timeout=30)
    _git("remote", "add", "origin", str(bare), cwd=mem)
    _git("push", "--quiet", "origin", "main", cwd=mem)
    (mem / "b.md").write_text("b\n")
    _git("add", ".", cwd=mem)
    _git("commit", "--quiet", "-m", "new", cwd=mem)
    s = tmp_path / "s"
    s.mkdir()
    c, _ = off.drill_memory(mem, s, "alpha", time.time() + 60)
    assert _v(c) == WARN, _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir bits")
def test_unlistable_dir_in_scratch_is_removed(tmp_path):
    d = tmp_path / (rd.SCRATCH_PREFIX + "y")
    sealed = d / "a" / "sealed"
    sealed.mkdir(parents=True)
    (sealed / "k").write_bytes(KEY_A)
    sealed.chmod(0)
    assert rd.remove_tree(d) and not d.exists()


# ── Fable r4 folds ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("rc,verdict", [(0, PASS), (3, FAIL), (4, FAIL), (2, UNKNOWN), (5, UNKNOWN),
                                        (1, UNKNOWN), (-9, UNKNOWN), (127, UNKNOWN)])
def test_only_archive_verdicts_fail_the_archive(rc, verdict):
    """r4 F4 (4th of the kind): OOM -9, a missing script 127, mktemp's rc 1 are
    the DRILL's failures — UNKNOWN, never 'the restore refused this archive'."""
    assert rd.dryrun_verdict(rc)[0] == verdict


def test_a_hung_gpg_is_killed_at_the_deadline_and_unknown(tmp_path, monkeypatch):
    mem, s, pw, keys = _identity_repo(tmp_path)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    g = fakebin / "gpg"
    g.write_text("#!/bin/sh\nexec sleep 30\n")
    g.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}:{os.environ['PATH']}")
    monkeypatch.setattr(rd, "CMD_TIMEOUT_S", 1)
    t0 = time.monotonic()
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert time.monotonic() - t0 < 15
    assert _v(c) == UNKNOWN and "did not finish" in _details(c)


def test_a_zero_key_seal_fails(tmp_path):
    mem, s, pw, keys = _identity_repo(tmp_path)
    seal = mem / "identity_backup" / "MANIFEST.sha256"
    seal.write_text("\n".join(ln for ln in seal.read_text().splitlines()
                              if ln.startswith(("#", "host ", "blob "))) + "\n")
    _git("commit", "--quiet", "-am", "zero", cwd=mem)
    _git("push", "--quiet", "origin", "main", cwd=mem)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert _v(c) == FAIL and "ZERO keys" in _details(c)


def test_gpg_socketdir_is_removed_after_decrypt():
    import inspect
    assert '"--remove-socketdir"' in inspect.getsource(off.drill_identity)


@pytest.mark.parametrize("rc,verdict", [(2, FAIL), (128, UNKNOWN)])
def test_git_origin_read_failure_is_unknown_only_no_remote_fails(tmp_path, monkeypatch, rc, verdict):
    mem = tmp_path / "m"
    _git("init", "--quiet", str(mem))
    real = off._git

    def fake(args, *a, **k):
        if list(args[:2]) == ["remote", "get-url"]:
            return subprocess.CompletedProcess(args, rc, b"", b"")
        return real(args, *a, **k)
    monkeypatch.setattr(off, "_git", fake)
    c, _ = off.drill_memory(mem, tmp_path, "alpha", time.time())
    assert _v(c) == verdict


def test_finish_records_before_printing_and_survives_an_ascii_stdout(tmp_path):
    """r4 F5: the fallback print itself raised under a non-UTF-8 stdout, leaving
    the previous PASS on disk."""
    rd.write_result(_result([rd.Check("L1", "a", PASS, "ok")]), tmp_path)
    helper = tmp_path / "f.py"
    helper.write_text(f"""
import sys
sys.path.insert(0, {str(Path(rd.REPO) / 'src')!r})
from pathlib import Path
from utils import restore_drill as rd
rd.RESULT_REL = {rd.RESULT_REL!r}      # the same (guard-patched) path the parent reads
res = rd.DrillResult(0, 1, "alpha", [rd.Check("L4 copies", "b", rd.FAIL, "x — MISSING é")])
sys.exit(rd.finish(res, Path({str(tmp_path)!r}), True))
""")
    r = subprocess.run([sys_executable(), str(helper)], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"})
    assert r.returncode == 1, r.stderr
    assert rd.read_last_drill(tmp_path).verdict == FAIL


def test_worst_lists_fail_first_and_says_what_was_cut(tmp_path):
    checks = [rd.Check("L4 dryrun", f"u{i}", UNKNOWN, "u") for i in range(5)] + \
             [rd.Check("L4 dryrun", f"f{i}", FAIL, "f") for i in range(3)]
    rd.write_result(_result(checks), tmp_path)
    w = rd.read_last_drill(tmp_path, NOW).worst
    assert [x.split()[0] for x in w[:5]] == ["FAIL"] * 3 + ["UNKNOWN"] * 2
    assert w[5].startswith("(+3 more")


def test_cli_refuses_abbreviated_flags():
    with pytest.raises(SystemExit):
        rd.main(["--no-off"])


def test_l1_lag_uses_the_oldest_unpushed_commit(memrepo, monkeypatch):
    mem, s = memrepo
    for n, age in (("c.md", 20 * 3600), ("d.md", 60)):
        (mem / n).write_text(n)
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
               "GIT_COMMITTER_DATE": f"@{int(time.time() - age)} +0000"}
        subprocess.run(["git", "add", "."], cwd=mem, check=True, env=env, timeout=30)
        subprocess.run(["git", "commit", "--quiet", "-m", n], cwd=mem, check=True, env=env, timeout=30)
    c, _ = off.drill_memory(mem, s, "alpha", time.time())
    assert _v(c) == FAIL and "2 unpushed local commit(s); the oldest is 20.0 h old" in _details(c)


def test_remove_tree_reports_what_it_could_not_remove(tmp_path, monkeypatch):
    d = tmp_path / "x"
    d.mkdir()
    monkeypatch.setattr(rd.shutil, "rmtree", lambda *a, **k: None)
    assert rd.remove_tree(d) is False


def test_unremovable_scratch_is_said(fleet, monkeypatch):
    base, scratch = fleet
    cfg = {"this_host": "alpha", "peers": {"alpha": {"ip": "a", "backup_targets": ["bravo"]}}}
    (base / "alpha" / ".config/meshforge").mkdir(parents=True)
    (base / "alpha" / rd.FLEET_JSON_REL).write_text(json.dumps(cfg))
    monkeypatch.setattr(rd, "remove_tree", lambda d: False)
    res = rd.run_drill(base / "alpha", NOW, offsite=False,
                       transport=FakeTransport(base, "alpha", ["alpha", "bravo"]))
    assert any("could NOT be removed" in c.detail and c.verdict == UNKNOWN for c in res.checks)


@pytest.mark.parametrize("this", [None, "", "  ", 5])
def test_this_host_must_be_a_name(tmp_path, this):
    home = tmp_path / "h"
    (home / ".config/meshforge").mkdir(parents=True)
    (home / rd.FLEET_JSON_REL).write_text(json.dumps({"this_host": this, "peers": {"a": {}}}))
    with pytest.raises(ValueError):
        rd.load_fleet(home)


def test_an_empty_archived_proto_is_said_as_such(tmp_path):
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", proto=b""))
    ids = rd.scan_archive(p)
    live = {"/root/.portduino/default/prefs/config.proto": ("OK", "c" * 64),
            "/root/.portduino/default/prefs/device.proto": ("OK", hashlib.sha256(b"dev").hexdigest())}
    out = rd.compare_identities(ids, live, ("SEEN", "/root/.portduino/default"))
    assert (FAIL, "/root/.portduino/default/prefs/config.proto: the ARCHIVED copy is EMPTY "
                  "(a truncated write?)") in out



# ── Fable r5 folds ──────────────────────────────────────────────────────────

def test_mtd_root_cmd_writes_no_pyc():
    assert rd.MTD_ROOT_CMD.startswith("python3 -B ")


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
@pytest.mark.parametrize("drop", ["config.proto", "device.proto"])
def test_a_proto_the_box_holds_but_the_archive_lacks_fails(fleet, drop):
    """r5 F1: writer + dry-run accept EITHER proto; a half identity read PASS."""
    base, scratch = fleet
    top = f"bravo-{STAMP}"
    full = _archive_bytes("bravo")
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(full), mode="r:gz") as src, \
         tarfile.open(fileobj=buf, mode="w:gz") as dst:
        for m in src:
            if m.name == f"{top}/root/.portduino/default/prefs/{drop}":
                continue
            dst.addfile(m, src.extractfile(m) if m.isreg() else None)
    _store(base / "bravo", "bravo", buf.getvalue())
    _store(base / "alpha", "bravo", buf.getvalue())
    c = _drill(base, scratch)
    assert _v(c, "L4 dryrun") == PASS                     # the dry-run alone is fooled
    assert _v(c, "L4 content") == FAIL and "PARTIAL node identity" in _details(c)


@pytest.mark.parametrize("leg", ["gpg", "age"])
def test_a_decryptor_that_cannot_start_is_unknown(tmp_path, monkeypatch, leg):
    """r5 F2: ENOMEM/EACCES at launch is the drill's failure, not the backup's."""
    import errno
    if leg == "gpg":
        mem, s, pw, keys = _identity_repo(tmp_path)
        _, clone = off.drill_memory(mem, s, "alpha", time.time())

        real_popen = subprocess.Popen

        def boom(argv, *a, **k):
            if argv and argv[0] == "gpg":
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return real_popen(argv, *a, **k)
        monkeypatch.setattr(rd.subprocess, "Popen", boom)
        c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    else:
        vault, key, s = _vault(tmp_path)
        real = subprocess.run

        def fake(argv, *a, **k):
            if argv and argv[0] == "age":
                raise OSError(errno.ENOMEM, "Cannot allocate memory")
            return real(argv, *a, **k)
        monkeypatch.setattr(rd.subprocess, "run", fake)
        c = off.drill_vault(vault, key, s, "alpha", time.time())
    assert _v(c) == UNKNOWN and "could not be started" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_dry_run_incomplete_on_a_box_with_no_meshtasticd_is_not_a_fail(tmp_path, monkeypatch):
    """r5 F3 (meshanchor-server 12-03): a pre-record archive with a leftover
    etc/meshtasticd and no protos dry-runs rc 3, but the box runs NO meshtasticd."""
    base = tmp_path / "b"
    for b in ("alpha", "bravo"):
        (base / b).mkdir(parents=True)
        _live(base / b)
    top = f"bravo-{STAMP}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {f"{top}/manifest.json": b'{"hostname":"bravo"}',
                           f"{top}/etc/meshtasticd/config.d/x.yaml": b"x",
                           f"{top}/etc/reticulum/storage/transport_identity": KEY_A}.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    for b in ("bravo", "alpha"):
        _store(base / b, "bravo", buf.getvalue())
    s = tmp_path / "s"
    s.mkdir()
    shutil.rmtree(base / "bravo" / "_root" / "root")   # NO state tree on this box (measured)
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], mtd={"bravo": "ABSENT"})
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == WARN and "holds no state tree (both measured)" in _details(c)
    # ...while a box that DOES run meshtasticd keeps the FAIL
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == FAIL


def test_a_hung_gpg_whose_stream_ends_cleanly_is_still_unknown(tmp_path, monkeypatch):
    """r5 N4 (M9): the deadline kill can end the tar read WITHOUT an error;
    only the killed flag tells the truth."""
    mem, s, pw, keys = _identity_repo(tmp_path)
    _, clone = off.drill_memory(mem, s, "alpha", time.time())
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    g = fakebin / "gpg"
    real_gpg = shutil.which("gpg")
    # decrypts fully, then hangs holding stdout open
    g.write_text(f'#!/bin/sh\n"{real_gpg}" "$@"\nexec sleep 30\n')
    g.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}:{os.environ['PATH']}")
    monkeypatch.setattr(rd, "CMD_TIMEOUT_S", 3)
    c = off.drill_identity(clone, s, "alpha", pw, _local_live)
    assert _v(c) == UNKNOWN and "did not finish" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="root")
def test_status_and_root_refusal_survive_an_ascii_stdout(tmp_path):
    helper = tmp_path / "s.py"
    helper.write_text(f"""
import sys, os
sys.path.insert(0, {str(Path(rd.REPO) / 'src')!r})
from pathlib import Path
from utils import restore_drill as rd
rd.get_real_user_home = lambda: Path({str(tmp_path)!r})
rc1 = rd.main(["--status"])
os.geteuid = lambda: 0
rc2 = rd.main([])
sys.exit(rc1 * 10 + rc2)
""")
    r = subprocess.run([sys_executable(), str(helper)], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"})
    assert r.returncode == 22, r.stderr



# ── Fable r6 folds ──────────────────────────────────────────────────────────

def test_the_guard_refuses_real_network_in_tests():
    with pytest.raises(AssertionError, match="REAL fleet"):
        rd.Transport("a", {"b": "b"}).sh("b", "true")


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
@pytest.mark.parametrize("corrupt", ["zlib", "fwd_hardlink"])
def test_a_scan_crash_keeps_the_boxs_other_checks(fleet, corrupt):
    """r6 F1: zlib.error / a forward hard link escaped scan_archive and guarded()
    replaced the box's FAIL with one UNKNOWN."""
    base, scratch = fleet
    if corrupt == "zlib":
        data = bytearray(_archive_bytes("bravo"))
        data[len(data) // 2] ^= 0xFF
        data[len(data) // 2 + 1] ^= 0xFF
        data = bytes(data)
    else:
        top = f"bravo-{STAMP}"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            ln = tarfile.TarInfo(f"{top}/etc/reticulum/storage/x_identity")
            ln.type, ln.linkname = tarfile.LNKTYPE, f"{top}/later"
            tf.addfile(ln)
            for name, payload in {f"{top}/later": KEY_A, f"{top}/meshtasticd_state.txt": GAP.encode()}.items():
                ti = tarfile.TarInfo(name)
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
        data = buf.getvalue()
    _store(base / "bravo", "bravo", data)
    _store(base / "alpha", "bravo", data)
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "z"
    s.mkdir()
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    legs = {x.leg for x in c}
    assert {"L4 age", "L4 copies", "L4 dryrun", "L4 content"} <= legs, _details(c)
    assert _v(c) == FAIL, _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_writer_gap_record_on_a_unitless_box_with_a_tree_stays_fail(tmp_path, monkeypatch):
    """r6 F3: fleet_backup records `live=ABSENT verdict=gap` for a unit-less box
    whose tree failed to copy; the ABSENT downgrade must not swallow it."""
    base = tmp_path / "b"
    for b in ("alpha", "bravo"):
        (base / b).mkdir(parents=True)
        _live(base / b)                       # bravo HAS /root/.portduino protos
    data = _archive_bytes("bravo", record="live=ABSENT\nverdict=gap\nreason=could not be captured\n")
    for b in ("bravo", "alpha"):
        _store(base / b, "bravo", data)
    s = tmp_path / "s"
    s.mkdir()
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], mtd={"bravo": "ABSENT"})
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == FAIL, _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_pre_record_rc3_on_a_unitless_box_WITH_a_tree_stays_fail(tmp_path, monkeypatch):
    base = tmp_path / "b"
    for b in ("alpha", "bravo"):
        (base / b).mkdir(parents=True)
        _live(base / b)
    top = f"bravo-{STAMP}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload in {f"{top}/manifest.json": b"{}", f"{top}/etc/meshtasticd/c.yaml": b"x",
                              f"{top}/etc/reticulum/storage/transport_identity": KEY_A}.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
    for b in ("bravo", "alpha"):
        _store(base / b, "bravo", buf.getvalue())
    s = tmp_path / "s"
    s.mkdir()
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], mtd={"bravo": "ABSENT"})
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == FAIL, _details(c)       # a tree on disk = something to lose


def test_two_top_dirs_fail(tmp_path):
    p = tmp_path / "a.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for top in ("decoy-1", "real-2"):
            ti = tarfile.TarInfo(f"{top}/manifest.json")
            ti.size = 2
            tf.addfile(ti, io.BytesIO(b"{}"))
    p.write_bytes(buf.getvalue())
    assert rd.scan_archive(p).top_dirs == ["decoy-1", "real-2"]


def test_an_oversize_member_is_skipped_and_said(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "MAX_MEMBER_BYTES", 10)
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b", proto=b"x" * 50))
    ids = rd.scan_archive(p)
    assert any("over the 10 cap" in x for x in ids.skipped)


def test_a_sudo_warning_does_not_hide_the_hash(tmp_path):
    (tmp_path / "locked").write_bytes(b"k")
    (tmp_path / "locked").chmod(0)
    fake = tmp_path / "fakesudo"
    fake.write_text('#!/bin/sh\necho "sudo: unable to resolve host x" >&2\nshift\n'
                    f'cat {tmp_path / "locked"}.copy | sha256sum | sed "s|-|$2|"\n')
    (tmp_path / "locked.copy").write_bytes(b"k")
    fake.chmod(0o755)
    try:
        r = subprocess.run(["bash", "-c", rd.live_hash_script(["~/locked"])], capture_output=True,
                           text=True, timeout=30,
                           env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SUDO": f"{fake} -n"})
    finally:
        (tmp_path / "locked").chmod(0o600)
    if os.geteuid() != 0:
        assert rd.parse_live_hashes(["~/locked"], r.stdout)["~/locked"] == \
            ("OK", hashlib.sha256(b"k").hexdigest()), r.stdout


def test_tui_title_needs_a_record_finished_after_the_run_started(tmp_path):
    h, _, _ = _tui()
    rd.write_result(_result([rd.Check("L1", "a", PASS, "x")], finished=time.time() - 2), tmp_path)
    last = rd.read_last_drill(tmp_path)
    assert "no result recorded" in h._title_from_record(last, time.time() - 1, 75)
    assert h._title_from_record(last, time.time() - 10, 0) == "Restore Drill — PASS"


def test_an_empty_live_proto_is_not_an_identity_to_lose(tmp_path):
    p = tmp_path / "a.tar.gz"
    p.write_bytes(_archive_bytes("b"))
    ids = rd.scan_archive(p)
    ids.mtd_all.pop("/root/.portduino/default/prefs/config.proto")
    live = {"/root/.portduino/default/prefs/config.proto": ("OK", rd.EMPTY_SHA),
            "/root/.portduino/default/prefs/device.proto": ("OK", hashlib.sha256(b"dev").hexdigest())}
    out = rd.compare_identities(ids, live, ("SEEN", "/root/.portduino/default"))
    assert not any(v == FAIL for v, _ in out), out


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_any_scan_exception_keeps_the_boxs_checks(fleet, monkeypatch):
    base, scratch = fleet
    monkeypatch.setattr(rd, "scan_archive", lambda p: (_ for _ in ()).throw(ValueError("odd")))
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"])
    s = scratch / "v"
    s.mkdir()
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert {"L4 age", "L4 copies", "L4 dryrun", "L4 content"} <= {x.leg for x in c}
    assert "the scan failed (ValueError)" in _details(c) and _v(c, "L4 content") == UNKNOWN


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_drill_fails_an_archive_with_two_top_dirs(fleet):
    base, scratch = fleet
    good = _archive_bytes("bravo")
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(good), mode="r:gz") as src, \
         tarfile.open(fileobj=buf, mode="w:gz") as dst:
        d = tarfile.TarInfo("decoy-dir/meshtasticd_state.txt")
        payload = b"live=ABSENT\nverdict=no-unit\n"
        d.size = len(payload)
        dst.addfile(d, io.BytesIO(payload))
        for m in src:
            dst.addfile(m, src.extractfile(m) if m.isreg() else None)
    _store(base / "bravo", "bravo", buf.getvalue())
    _store(base / "alpha", "bravo", buf.getvalue())
    c = _drill(base, scratch)
    assert _v(c, "L4 content") == FAIL and "2 top-level dirs" in _details(c)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_writer_gap_record_stays_fail_even_with_no_tree_now(tmp_path, monkeypatch):
    """The ABSENT downgrade is ONLY for a record-LESS archive's guess: a writer
    that recorded `gap` judged the archive itself (r6)."""
    base = tmp_path / "b"
    for b in ("alpha", "bravo"):
        (base / b).mkdir(parents=True)
        _live(base / b)
    shutil.rmtree(base / "bravo" / "_root" / "root")
    data = _archive_bytes("bravo", record="live=ABSENT\nverdict=gap\nreason=x\n")
    for b in ("bravo", "alpha"):
        _store(base / b, "bravo", data)
    s = tmp_path / "s"
    s.mkdir()
    monkeypatch.setattr(rd, "get_real_user_home", lambda: base / "alpha")
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], mtd={"bravo": "ABSENT"})
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 dryrun") == FAIL, _details(c)



def test_writers_deliberate_extra_tree_is_not_a_standing_warn(tmp_path):
    """Live run 8 (moc5): a post-fix archive holds BOTH trees by design."""
    top = "b-20261207-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {f"{top}/meshtasticd_state.txt": COMPLETE.encode(),
                           f"{top}/root/.portduino/default/prefs/config.proto": b"cfg",
                           f"{top}/root/.portduino/default/prefs/device.proto": b"dev",
                           f"{top}/var/lib/meshtasticd/.portduino/default/prefs/device.proto": b"old"}.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    p = tmp_path / "a.tar.gz"
    p.write_bytes(buf.getvalue())
    ids = rd.scan_archive(p)
    sha = lambda b: ("OK", hashlib.sha256(b).hexdigest())  # noqa: E731
    live = {"/root/.portduino/default/prefs/config.proto": sha(b"cfg"),
            "/root/.portduino/default/prefs/device.proto": sha(b"dev")}
    out = rd.compare_identities(ids, live, ("SEEN", "/root/.portduino/default"))
    assert not any("outside the live root" in d for _, d in out), out
    # ...but a record naming ANOTHER root keeps it said
    out = rd.compare_identities(ids, live, ("SEEN", "/var/lib/meshtasticd/.portduino/default"))
    assert any("outside the live root" in d for _, d in out)



# ── Fable r7 folds ──────────────────────────────────────────────────────────

def _ids(tmp_path, record=None, protos=None):
    top = "b-20261207-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        members = {f"{top}/manifest.json": b"{}"}
        if record is not None:
            members[f"{top}/meshtasticd_state.txt"] = record.encode()
        for rel, data in (protos or {}).items():
            members[f"{top}/{rel}"] = data
        for name, data in members.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    p = tmp_path / "a.tar.gz"
    p.write_bytes(buf.getvalue())
    return rd.scan_archive(p)


_H = lambda b: ("OK", hashlib.sha256(b).hexdigest())  # noqa: E731
ROOT_P = "/root/.portduino/default/prefs"
VAR_P = "/var/lib/meshtasticd/.portduino/default/prefs"


@pytest.mark.parametrize("record", [None, "live=ABSENT\nverdict=no-unit\n"])
def test_unitless_box_with_a_tree_the_archive_lacks_fails(tmp_path, record):
    """r7 F1: the drill hashed the tree on disk, then said 'holds no identity'."""
    ids = _ids(tmp_path, record=record)
    live = {f"{ROOT_P}/config.proto": _H(b"cfg"), f"{ROOT_P}/device.proto": _H(b"dev"),
            f"{VAR_P}/config.proto": ("MISSING", ""), f"{VAR_P}/device.proto": ("MISSING", "")}
    out = rd.compare_identities(ids, live, ("ABSENT", None))
    assert any(v == FAIL and "has NO meshtasticd unit but holds a state tree" in d for v, d in out), out
    assert not any("holds no identity" in d for _, d in out)


def test_unitless_box_with_a_tree_the_archive_holds_passes(tmp_path):
    ids = _ids(tmp_path, protos={"root/.portduino/default/prefs/config.proto": b"cfg",
                                 "root/.portduino/default/prefs/device.proto": b"dev"})
    live = {f"{ROOT_P}/config.proto": _H(b"cfg"), f"{ROOT_P}/device.proto": _H(b"dev"),
            f"{VAR_P}/config.proto": ("MISSING", ""), f"{VAR_P}/device.proto": ("MISSING", "")}
    out = rd.compare_identities(ids, live, ("ABSENT", None))
    assert out[-1] == (PASS, "0 RNS identities + 2 meshtasticd proto(s) == live"), out


def test_running_root_with_no_identity_now_but_archived_one_is_said(tmp_path):
    """r7 F6: not 'the box holds no identity this archive must carry'."""
    ids = _ids(tmp_path, protos={"root/.portduino/default/prefs/config.proto": b"cfg"})
    live = {f"{ROOT_P}/config.proto": ("MISSING", ""), f"{ROOT_P}/device.proto": ("MISSING", "")}
    out = rd.compare_identities(ids, live, ("SEEN", "/root/.portduino/default"))
    assert any(v == WARN and "with none there now" in d for v, d in out), out


def test_non_utf8_bytes_from_a_box_never_raise():
    """r7 F2: a non-UTF-8 byte (record reason=, a link target) collapsed a box."""
    tp = rd.Transport("here", {})
    rc, out = _REAL_SH(tp, "here", "printf 'ok \\377\\n'")
    assert rc == 0 and out.startswith("ok ")


def test_the_dry_run_group_is_killed_on_timeout(tmp_path):
    """r7 F3: killing only bash left its tar extracting into the scratch."""
    pidf = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        rd.run_group(["bash", "-c", f"sleep 30 & echo $! > {pidf}; wait"],
                     {"PATH": os.environ["PATH"]}, 1)
    pid = int(pidf.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("the dry-run's child outlived the timeout")


def test_details_never_carry_raw_control_characters():
    """r7 F4: archive strings forged a line / sent ESC to the terminal."""
    c = rd.Check("L4 content", "b\x1b", PASS, "live=/x\x1b[2J\nPASS    L4 content  forged")
    assert "\x1b" not in c.detail + c.box and "\n" not in c.detail


def test_a_forward_hard_link_is_reported_not_dropped(tmp_path):
    """r7 F5 (M13)."""
    top = "b-20261207-030000"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ln = tarfile.TarInfo(f"{top}/etc/reticulum/storage/x_identity")
        ln.type, ln.linkname = tarfile.LNKTYPE, f"{top}/later"
        tf.addfile(ln)
        ti = tarfile.TarInfo(f"{top}/later")
        ti.size = 64
        tf.addfile(ti, io.BytesIO(KEY_A))
    p = tmp_path / "h.tar.gz"
    p.write_bytes(buf.getvalue())
    assert any("hard link to a later member" in x for x in rd.scan_archive(p).skipped)


@pytest.mark.skipif(os.geteuid() == 0, reason="drills the NON-root dry-run")
def test_a_box_that_will_not_answer_the_root_question_is_unknown(fleet):
    """r7 F5 (M12): rc 255 on the resolver must never read as ABSENT."""
    base, scratch = fleet
    tp = FakeTransport(base, "alpha", ["alpha", "bravo"], mtd={"bravo": "UNREACHABLE"})
    s = scratch / "u"
    s.mkdir()
    c = rd.drill_box("bravo", ["alpha"], tp, s, NOW)
    assert _v(c, "L4 content") == UNKNOWN and "could not ask the box" in _details(c)
