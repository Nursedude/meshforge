"""utils.db_integrity — fleet SQLite quick_check, tri-state (2026-12-20).

Why: the SQLite WAL-reset race (Debian #1158465; fleet lib 3.46.1 unfixed)
and two measured multi-writer DBs (messages.db, delivery_counters.db —
~/.cache/mf-dbsurvey/survey_2026-12-20.md). A DB nobody checks is UNKNOWN,
not healthy. Tri-state per DB: ok / damaged / unobservable (honest_failure_modes
#1, #2) — a check that could not run must never read as ok, and a lock or
permission error must never read as corruption.
"""
import os
import sqlite3

import pytest

from utils import db_integrity as dbi


@pytest.fixture(autouse=True)
def _no_real_declaration(monkeypatch):
    """In-process --summary runs must not read this machine's deployment.json
    or load provision_role (Fable r5 #3). Declaration behaviour is pinned in
    tests/test_db_integrity_scope.py."""
    monkeypatch.setattr(dbi, "db_writer_declaration", lambda *a, **k: (None, None))


def _make_wal_db(path, rows=2000):
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(x INTEGER, pad TEXT)")
    c.executemany("INSERT INTO t VALUES(?, ?)", [(i, "p" * 64) for i in range(rows)])
    c.commit()
    c.close()
    return path


def test_healthy_wal_db_reads_ok(tmp_path):
    db = _make_wal_db(tmp_path / "good.db")
    r = dbi.check_db(db)
    assert r.state == "ok"
    assert r.path == str(db)


def _corrupt(path, page=3):
    """Checkpoint to the main file, then overwrite one interior page."""
    c = sqlite3.connect(str(path))
    c.execute("PRAGMA journal_mode=DELETE")
    c.close()
    with open(path, "r+b") as f:
        f.seek(4096 * (page - 1))
        f.write(b"\xa5" * 4096)


def test_corrupt_page_reads_damaged_not_an_exception(tmp_path):
    db = _make_wal_db(tmp_path / "bad.db")
    _corrupt(db)
    r = dbi.check_db(db)
    assert r.state == "damaged"
    assert r.detail  # says WHAT SQLite said, never a bare word


def test_not_a_database_reads_damaged(tmp_path):
    # A file whose SQLite header was destroyed: SQLITE_NOTADB is corruption
    # of a DB of record, not "can't look".
    db = _make_wal_db(tmp_path / "messages.db")   # a DB of record (db_inventory)
    _corrupt(db, page=1)
    assert dbi.check_db(db).state == "damaged"


def test_locked_db_reads_unobservable_never_damaged(tmp_path):
    # Rollback-journal DB with an EXCLUSIVE writer: the reader gets SQLITE_BUSY,
    # an OperationalError — which SUBCLASSES DatabaseError. Must not be "damaged".
    db = tmp_path / "locked.db"
    w = sqlite3.connect(str(db), isolation_level=None)
    w.execute("CREATE TABLE t(x)")
    w.execute("BEGIN EXCLUSIVE")
    w.execute("INSERT INTO t VALUES(1)")
    try:
        r = dbi.check_db(db, timeout_s=0.2)
    finally:
        w.execute("ROLLBACK")
        w.close()
    assert r.state == "unobservable"
    assert "BUSY" in r.detail or "LOCKED" in r.detail


def test_foreign_owner_is_refused_and_nothing_is_created(tmp_path):
    # Measured 12-20: a mode=ro open of a WAL DB with no -wal/-shm CREATES
    # them, owned by the checker. A root checker would leave root-owned files
    # beside the operator's DB and break its writer — so: refuse, untouched.
    db = _make_wal_db(tmp_path / "theirs.db")
    before = sorted(os.listdir(tmp_path))
    r = dbi.check_db(db, checker_uid=os.stat(db).st_uid + 1)
    assert r.state == "unobservable"
    assert "owner" in r.detail
    assert sorted(os.listdir(tmp_path)) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores mode bits")
def test_unreadable_file_reads_unobservable(tmp_path):
    db = _make_wal_db(tmp_path / "noperm.db")
    os.chmod(db, 0)
    try:
        r = dbi.check_db(db)
    finally:
        os.chmod(db, 0o644)
    assert r.state == "unobservable"


def test_check_past_its_deadline_reads_unobservable(tmp_path):
    db = _make_wal_db(tmp_path / "slow.db", rows=20000)
    r = dbi.check_db(db, timeout_s=0)
    assert r.state == "unobservable"
    assert "timeout" in r.detail


def test_path_with_uri_metacharacters_checks_the_right_file(tmp_path):
    # `file:<path>?mode=ro` — an unquoted '#'/'?'/'%' truncates the path, drops
    # `mode=ro` with it, and SQLite CREATES an empty sibling DB whose
    # quick_check is "ok" (measured 12-20: a false OK + a stray file). So the
    # REAL file here is corrupt — only checking the right file can say damaged.
    d = tmp_path / "a#b?c%20d"
    d.mkdir()
    db = _make_wal_db(d / "x.db")
    _corrupt(db)
    before = sorted(os.listdir(tmp_path))
    assert dbi.check_db(db).state == "damaged"
    assert sorted(os.listdir(tmp_path)) == before


# ── seam 2: discovery + the CLI contract honest_status consumes ─────────────

import json


def _tree(tmp_path):
    cfg = tmp_path / "cfg"
    (cfg / "mesh_bridge_queues").mkdir(parents=True)
    _make_wal_db(cfg / "messages.db")
    _make_wal_db(cfg / "mesh_bridge_queues" / "p2s.db")   # un-inventoried: still found
    _make_wal_db(cfg / "store.sqlite3")
    (cfg / "node_cache.json").write_text("{}")
    w = sqlite3.connect(str(cfg / "messages.db"))          # live writer: -wal/-shm present
    w.execute("INSERT INTO t VALUES(1, 'x')")
    w.commit()
    return cfg, w


def test_discover_finds_nested_and_uninventoried_dbs_not_sidecars(tmp_path):
    cfg, w = _tree(tmp_path)
    try:
        dbs, blind, copies = dbi.discover([cfg, tmp_path / "absent"])
        found = sorted(os.path.relpath(p, cfg) for p in dbs)
    finally:
        w.close()
    assert found == ["mesh_bridge_queues/p2s.db", "messages.db", "store.sqlite3"]
    assert blind == [] and copies == []   # a missing ROOT is not blindness


def test_cli_summary_all_ok_exit_0(tmp_path, capsys):
    cfg, w = _tree(tmp_path)
    try:
        rc = dbi.main(["--summary", "--root", str(cfg)])
    finally:
        w.close()
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0
    assert out["checked"] == 3 and out["ok"] == 3
    assert out["damaged"] == [] and out["unobservable"] == []


def test_cli_summary_damaged_exit_10_names_the_db(tmp_path, capsys):
    cfg, w = _tree(tmp_path)
    w.close()
    _corrupt(cfg / "mesh_bridge_queues" / "p2s.db")
    rc = dbi.main(["--summary", "--root", str(cfg)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 10   # not 1: that is also a Python traceback
    assert [d["path"].endswith("p2s.db") for d in out["damaged"]] == [True]
    assert out["ok"] == 2


def test_cli_summary_no_dbs_at_all_is_not_ok(tmp_path, capsys):
    # Zero DBs found where DBs are the point = the walker is blind, not healthy.
    rc = dbi.main(["--summary", "--root", str(tmp_path / "nothing")])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["checked"] == 0
    assert rc == 2


# ── seam 3: judge — the fleet verdict honest_status prints ───────────────────

def _line(box, rc=0, checked=3, ok=3, damaged=(), unobs=()):
    s = {"v": 3, "checked": checked, "ok": ok,
         "damaged": [{"path": p, "detail": "malformed"} for p in damaged],
         "unobservable": [{"path": p, "detail": "SQLITE_BUSY: locked"} for p in unobs],
         "elapsed_s": 0.4}
    return f"{box}\t{rc}\t{json.dumps(s)}"


def test_judge_all_boxes_ok_is_pass_with_counts():
    v, detail = dbi.judge([_line("moc"), _line("moc3", checked=2, ok=2)])
    assert v == "PASS"
    assert "5 DB(s) on 2 box(es)" in detail


def test_judge_any_damage_is_fail_and_names_box_and_db():
    v, detail = dbi.judge([_line("moc"), _line("moc3", rc=1, ok=2, damaged=["~/.config/meshforge/messages.db"])])
    assert v == "FAIL"
    assert "moc3:~/.config/meshforge/messages.db" in detail


def test_judge_damage_outranks_blindness():
    v, _ = dbi.judge(["kiai\t255\t", _line("moc", rc=1, ok=2, damaged=["~/x.db"])])
    assert v == "FAIL"


def test_judge_unobservable_db_is_warn_never_pass():
    v, detail = dbi.judge([_line("moc", rc=2, ok=2, unobs=["~/.config/meshforge/analytics.db"])])
    assert v == "WARN"
    assert "moc:~/.config/meshforge/analytics.db" in detail


def test_judge_unreachable_or_unparseable_box_is_warn_and_named():
    v, detail = dbi.judge([_line("moc"), "kiai\t255\t", "lehua\t1\tNo module named utils.db_integrity"])
    assert v == "WARN"
    assert "kiai" in detail and "lehua" in detail


def test_judge_box_with_zero_dbs_is_warn():
    v, detail = dbi.judge([_line("moc"), _line("moc5", rc=2, checked=0, ok=0)])
    assert v == "WARN"
    assert "moc5" in detail


def test_judge_nothing_checked_anywhere_is_unknown():
    assert dbi.judge(["kiai\t255\t", "lehua\t255\t"])[0] == "UNKNOWN"
    assert dbi.judge([])[0] == "UNKNOWN"


def test_judge_summary_that_disagrees_with_its_rc_is_not_trusted():
    # rc 0 but the JSON names damage (or the reverse): a torn/forged line.
    # Damage named ANYWHERE wins; a clean JSON with rc!=0 is not a PASS.
    assert dbi.judge([_line("moc", rc=0, ok=2, damaged=["~/x.db"])])[0] == "FAIL"
    v, detail = dbi.judge([_line("moc3"), _line("moc", rc=1)])
    assert v == "WARN" and "moc(rc=1" in detail
    # ...and when it is the ONLY box, nothing trustworthy was checked at all.
    assert dbi.judge([_line("moc", rc=1)])[0] == "UNKNOWN"


# ── r1 fold (Fable r1 NOT CLEAN, 2026-12-20) ────────────────────────────────

def test_stale_page_index_mismatch_reads_damaged(tmp_path):
    # Fable r1 #1: the WAL-reset race leaves an OLD copy of a page. quick_check
    # does not cross-check index vs table, so 2 of 4 stale variants read a
    # false "ok" (integrity_check: "row N missing from index ix"). Every stale
    # variant here must read damaged.
    p = tmp_path / "h.db"
    c = sqlite3.connect(str(p))
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, k INTEGER, pad TEXT)")
    c.execute("CREATE INDEX ix ON t(k)")
    c.executemany("INSERT INTO t VALUES(?,?,?)", [(i, i, "p" * 40) for i in range(5000)])
    c.commit()
    c.close()
    old = p.read_bytes()
    c = sqlite3.connect(str(p))
    c.execute("UPDATE t SET k=k+1000000 WHERE id BETWEEN 2000 AND 2010")
    c.commit()
    c.close()
    new = p.read_bytes()
    ps = 4096
    changed = [i for i in range(1, len(new) // ps) if old[i*ps:(i+1)*ps] != new[i*ps:(i+1)*ps]]
    assert len(changed) >= 2
    states = {}
    for pg in changed:
        q = tmp_path / f"stale{pg}.db"
        b = bytearray(new)
        b[pg*ps:(pg+1)*ps] = old[pg*ps:(pg+1)*ps]
        q.write_bytes(bytes(b))
        states[pg + 1] = dbi.check_db(q).state
    assert set(states.values()) == {"damaged"}, states


def test_header_gone_on_a_non_inventory_name_is_unobservable_not_damaged(tmp_path):
    # Fable r1 #9: a dbm/shelve-style `foo.db` is not SQLite at all; NOTADB on
    # a name db_inventory does not own must not FAIL the gate forever.
    db = _make_wal_db(tmp_path / "somebody_elses.db")
    _corrupt(db, page=1)
    r = dbi.check_db(db)
    assert r.state == "unobservable" and "header" in r.detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores mode bits")
def test_unreadable_subdir_is_named_blind_never_a_clean_pass(tmp_path, capsys):
    # Fable r1 #2: os.walk without onerror dropped the dir -> {"ok": 1} rc 0.
    _make_wal_db(tmp_path / "good.db")
    sub = tmp_path / "locked"
    sub.mkdir()
    bad = _make_wal_db(sub / "messages.db")
    _corrupt(bad)
    os.chmod(sub, 0)
    try:
        rc = dbi.main(["--summary", "--root", str(tmp_path)])
    finally:
        os.chmod(sub, 0o755)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 2
    assert any(u["path"].endswith("locked") for u in out["unobservable"])


def test_symlinked_db_and_dir_are_named_blind(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    _make_wal_db(real / "x.db")
    root = tmp_path / "root"
    root.mkdir()
    _make_wal_db(root / "good.db")
    os.symlink(real / "x.db", root / "link.db")
    os.symlink(real, root / "linkdir")
    dbs, blind, _ = dbi.discover([root])
    assert [os.path.basename(p) for p in dbs] == ["good.db"]
    assert sorted(os.path.basename(b.path) for b in blind) == ["link.db", "linkdir"]
    assert {b.state for b in blind} == {"unobservable"}


def test_zero_byte_db_is_never_ok(tmp_path):
    # Fable r1 #3: messages.db truncated to 0 bytes read "ok".
    db = tmp_path / "messages.db"
    db.write_bytes(b"")
    assert dbi.check_db(db).state == "unobservable"


def test_non_utf8_filename_does_not_crash_the_scan(tmp_path, capsys):
    # Fable r1 #4: quote() raised UnicodeEncodeError, escaped every except,
    # the box lost its summary and a real `damaged` there degraded to WARN.
    good = _make_wal_db(tmp_path / "good.db")
    weird = os.path.join(os.fsencode(str(tmp_path)), b"bad\xff.db")
    with open(good, "rb") as f, open(weird, "wb") as g:
        g.write(f.read())
    rc = dbi.main(["--summary", "--root", str(tmp_path)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["checked"] == 2 and rc in (0, 2)


def test_backup_and_quarantine_copies_are_listed_not_opened(tmp_path, capsys):
    # Fable r1 #9: copies were integrity-checked (sidecars written beside them)
    # and a quarantined-because-corrupt copy would FAIL the gate forever.
    _make_wal_db(tmp_path / "messages.db")
    q = _make_wal_db(tmp_path / "messages.db.quarantined-2026-09-25")
    _corrupt(q)
    before = sorted(os.listdir(tmp_path))
    rc = dbi.main(["--summary", "--root", str(tmp_path)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and out["checked"] == 1
    assert [os.path.basename(c) for c in out["copies_not_checked"]] == ["messages.db.quarantined-2026-09-25"]
    assert not any(n.startswith("messages.db.quarantined") and n.endswith(("-wal", "-shm"))
                   for n in set(os.listdir(tmp_path)) - set(before))


def test_judge_all_unobservable_is_unknown_and_never_claims_ok():
    # Fable r1 #5: WARN "2 DB(s) ... ok" when ZERO were verified.
    v, detail = dbi.judge([_line("moc", rc=2, checked=2, ok=0, unobs=["~/a.db", "~/b.db"])])
    assert v == "UNKNOWN"
    assert "2 DB(s)" not in detail


def test_judge_counts_verified_dbs_not_checked():
    v, detail = dbi.judge([_line("moc", rc=2, checked=3, ok=2, unobs=["~/a.db"])])
    assert v == "WARN" and "2 DB(s) verified ok" in detail


@pytest.mark.parametrize("bad", [
    {"checked": 3, "ok": 0},          # ok disagrees with checked
    {"checked": -4, "ok": -4},
    {"checked": True, "ok": True},
    {"damaged": ["x"]},               # entries must be {path: str}
])
def test_judge_inconsistent_summary_is_blind_never_pass(bad):
    s = {"v": 3, "checked": 3, "ok": 3, "damaged": [], "unobservable": []}
    s.update(bad)
    v, _ = dbi.judge([f"moc\t0\t{json.dumps(s)}"])
    assert v != "PASS"


def test_judge_duplicate_box_counts_once():
    v, detail = dbi.judge([_line("moc"), _line("moc")])
    assert "3 DB(s)" in detail and "duplicate" in detail and v == "WARN"


def test_judge_one_malformed_line_cannot_mask_another_boxs_damage():
    # Fable r1 #7: AttributeError/RecursionError on one line -> the leg read
    # UNKNOWN "judge did not answer" instead of FAIL.
    deep = "[" * 100000 + "]" * 100000
    v, detail = dbi.judge([
        _line("moc", rc=10, ok=2, damaged=["~/.config/meshforge/messages.db"]),
        'kiai\t0\t{"v":1,"checked":1,"ok":0,"damaged":["x"],"unobservable":[]}',
        f"lehua\t0\t{deep}",
    ])
    assert v == "FAIL" and "moc:~/.config/meshforge/messages.db" in detail
    assert "kiai" in detail and "lehua" in detail


# ── r2 fold (Fable r2 NOT CLEAN — three kinds seen twice -> one seam each) ──

import subprocess
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


@pytest.mark.parametrize("size", [1, 2, 50, 99])
def test_tiny_file_is_never_ok_and_is_damage_on_a_db_of_record(tmp_path, size):
    # r1 #3 then r2 #3 (same kind): SQLite reads a 1-byte file as an empty DB.
    # ONE rule: below the 100-byte header nothing can be a healthy DB.
    rec = tmp_path / "messages.db"
    rec.write_bytes(b"x" * size)
    other = tmp_path / "other.db"
    other.write_bytes(b"x" * size)
    assert dbi.check_db(rec).state == "damaged"
    assert dbi.check_db(other).state == "unobservable"


def _strict_env():
    # STRICT stdio pinned explicitly: under a C/C.UTF-8 locale Python already
    # uses surrogateescape, so a locale-dependent test passed on the crashing
    # code (observed 12-20). en_US.UTF-8 = strict = the fleet's real locale.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
    env.update(PYTHONIOENCODING="utf-8:strict", PYTHONPATH=_SRC)
    return env


def _judge_cli(stdin_bytes):
    env = _strict_env()
    p = subprocess.run([sys.executable, "-m", "utils.db_integrity", "--judge"],
                       input=stdin_bytes, capture_output=True, env=env, timeout=60)
    return p.returncode, p.stdout


def test_judge_cli_survives_a_non_utf8_path_and_still_fails_on_damage(tmp_path):
    # r1 #4 then r2 #2 (same kind): the scan survived the name, the judge's
    # print did not -> a real FAIL read UNKNOWN "judge did not answer".
    good = _make_wal_db(tmp_path / "good.db")
    weird = os.path.join(os.fsencode(str(tmp_path)), b"bad\xff.db")
    with open(good, "rb") as f, open(weird, "wb") as g:
        g.write(f.read())
    _corrupt(weird.decode("utf-8", "surrogateescape"))
    env = _strict_env()
    summ = subprocess.run([sys.executable, "-m", "utils.db_integrity", "--summary",
                           "--root", str(tmp_path)], capture_output=True, env=env, timeout=60)
    assert summ.returncode == 10, summ.stderr
    line = b"moc\t10\t" + summ.stdout.strip().splitlines()[-1] + b"\n" \
        + b"kiai\t0\t{\"v\":2,\"note\":\"\xff raw\"}\n"
    rc, out = _judge_cli(line)
    assert rc == 1 and out.startswith(b"FAIL\t"), out


def test_human_mode_survives_a_non_utf8_name(tmp_path):
    good = _make_wal_db(tmp_path / "good.db")
    weird = os.path.join(os.fsencode(str(tmp_path)), b"bad\xff.db")
    with open(good, "rb") as f, open(weird, "wb") as g:
        g.write(f.read())
    env = _strict_env()
    p = subprocess.run([sys.executable, "-m", "utils.db_integrity", "--root", str(tmp_path)],
                       capture_output=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr


def test_symlinked_root_is_named_blind_and_a_file_root_is_always_checked(tmp_path):
    # r1 #2 then r2 #4 (same kind): a symlinked data DIR given as a root was
    # dropped silently; a file root without a .db suffix too.
    real = tmp_path / "real_data"
    real.mkdir()
    _make_wal_db(real / "a.db")
    os.symlink(real, tmp_path / "linkroot")
    other = tmp_path / "other"
    other.mkdir()
    _make_wal_db(other / "b.db")
    q = _make_wal_db(tmp_path / "queue.dat")
    dbs, blind, _ = dbi.discover([tmp_path / "linkroot", other, q])
    assert sorted(os.path.basename(p) for p in dbs) == ["b.db", "queue.dat"]
    assert [os.path.basename(b.path) for b in blind] == ["linkroot"]


def test_judge_damage_on_a_duplicate_line_still_fails():
    v, _ = dbi.judge([_line("moc"), _line("moc", rc=10, ok=2, damaged=["~/x.db"])])
    assert v == "FAIL"


def test_judge_unknown_summary_version_is_blind():
    s = {"v": 99, "checked": 3, "ok": 3, "damaged": [], "unobservable": []}
    assert dbi.judge([f"moc\t0\t{json.dumps(s)}"])[0] != "PASS"


# ── r3 fold — the discovery kind a THIRD time: one lstat classifier ─────────

@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores mode bits")
def test_db_that_cannot_be_statted_is_named_blind(tmp_path):
    # Fable r3 #1: isfile()/islink() return False on ANY stat error, so a *.db
    # in a listable-but-unsearchable dir (or EIO on a dying SD) vanished and
    # the leg read PASS with a DB never looked at.
    _make_wal_db(tmp_path / "good.db")
    sub = tmp_path / "q"
    sub.mkdir()
    _make_wal_db(sub / "p2s.db")
    os.chmod(sub, 0o600)          # r-- : names listable, entries not stat-able
    try:
        dbs, blind, _ = dbi.discover([tmp_path])
    finally:
        os.chmod(sub, 0o755)
    assert [os.path.basename(p) for p in dbs] == ["good.db"]
    assert [os.path.basename(b.path) for b in blind] == ["p2s.db"]
    assert "stat" in blind[0].detail


def test_non_regular_file_named_like_a_db_is_named_blind(tmp_path):
    os.mkfifo(tmp_path / "pipe.db")
    dbs, blind, _ = dbi.discover([tmp_path])
    assert dbs == []
    assert [(os.path.basename(b.path), b.state) for b in blind] == [("pipe.db", "unobservable")]


def test_symlinked_root_spelled_with_dot_is_still_not_followed(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    _make_wal_db(real / "in.db")
    os.symlink(real, tmp_path / "lnk")
    for spelling in ("lnk", "lnk/", "lnk/."):
        dbs, blind, _ = dbi.discover([str(tmp_path) + os.sep + spelling])   # NOT pathlib: it eats "/."
        assert dbs == [] and len(blind) == 1, spelling


@pytest.mark.parametrize("summary", [
    {"v": 3, "checked": 2, "ok": 2, "damaged": [{"path": "~/p.db"}], "unobservable": []},  # inconsistent
    {"v": 1, "checked": 2, "ok": 1, "damaged": [{"path": "~/p.db"}], "unobservable": []},  # old version
])
def test_damage_named_in_a_rejected_summary_still_fails(summary):
    # Fable r3 #3: a box on an older SUMMARY_VERSION (push != deploy) or with
    # an inconsistent count named damage, and it was demoted to blindness.
    v, detail = dbi.judge([_line("moc3"), f"moc\t10\t{json.dumps(summary)}"])
    assert v == "FAIL" and "moc:~/p.db" in detail


# ── r4 fold — the two single decision points, bypassed ──────────────────────

def test_a_name_that_still_ends_like_a_db_is_a_db_not_a_copy(tmp_path):
    # Fable r4 #1: `_is_copy` was a substring test run first, so a LIVE
    # `nodes.db.sqlite` / `a.db.v2.db` was "a copy", never checked, and PASSed.
    for n in ("nodes.db.sqlite", "a.db.v2.db", "store.sqlite.db", "UPPER.DB", "live.db"):
        _make_wal_db(tmp_path / n)
    _make_wal_db(tmp_path / "messages.db.bak")
    dbs, blind, copies = dbi.discover([tmp_path])
    assert sorted(os.path.basename(p) for p in dbs) == \
        ["UPPER.DB", "a.db.v2.db", "live.db", "nodes.db.sqlite", "store.sqlite.db"]
    assert [os.path.basename(c) for c in copies] == ["messages.db.bak"]
    assert blind == []


def test_a_dir_named_like_a_copy_is_not_walked(tmp_path):
    # r4: not walked (never opens a quarantined DB). r5 #4 superseded the
    # "listed as a copy" half: such a dir reads BLIND, never a quiet copy.
    q = tmp_path / "messages.db.quarantined-1"
    q.mkdir()
    _make_wal_db(q / "messages.db")
    dbs, blind, copies = dbi.discover([tmp_path])
    assert dbs == [] and copies == []
    assert [os.path.basename(b.path) for b in blind] == ["messages.db.quarantined-1"]


@pytest.mark.parametrize("sep", ["\f", "\v", "\x1c", "\u2028", "\r"])
def test_a_control_byte_cannot_split_damage_off_a_summary(sep):
    # Fable r4 #2: splitlines()[-1] split on \f\v\x1c\u2028 (read -r does not)
    # and kept only the CLEAN tail -> PASS over named damage.
    dmg = json.dumps({"v": 3, "checked": 4, "ok": 3, "unobservable": [],
                      "damaged": [{"path": "~/m.db", "detail": "malformed"}]})
    cln = json.dumps({"v": 3, "checked": 4, "ok": 4, "damaged": [], "unobservable": []})
    # The box that found damage exits 10 -> FAIL however its stdout is torn.
    v, detail = dbi.judge([_line("moc3"), f"moc\t10\t{dmg}{sep}{cln}"])
    assert v == "FAIL" and "moc:" in detail
    # Even with a lying rc 0, two documents in one field are blind — never PASS.
    v0, _ = dbi.judge([_line("moc3"), f"moc\t0\t{dmg}{sep}{cln}"])
    assert v0 in ("WARN", "UNKNOWN")


@pytest.mark.parametrize("summary", ["", '{"v":3,"checked":4,"ok":3,"damag',
                                     json.dumps({"v": 3, "checked": 4, "ok": 4,
                                                 "damaged": [], "unobservable": []}),
                                     json.dumps({"v": 3, "checked": 4, "ok": 3, "damaged": [],
                                                 "unobservable": [{"path": "~/u.db"}]})])
def test_the_boxs_own_damage_exit_code_fails_even_when_its_summary_is_lost(summary):
    # Fable r4 #3: rc=10 (chosen to be unambiguous) with no/torn/contradicting
    # summary read WARN — the box SAID damage and the gate exited 0.
    v, detail = dbi.judge([_line("moc3"), f"moc\t10\t{summary}"])
    assert v == "FAIL" and "moc:" in detail


def test_one_malformed_damage_entry_does_not_drop_the_well_formed_one():
    s = {"v": 3, "checked": 4, "ok": 2, "unobservable": [],
         "damaged": [{"path": "~/m.db", "detail": "malformed"}, {"path": None}]}
    v, detail = dbi.judge([_line("moc3"), f"moc\t10\t{json.dumps(s)}"])
    assert v == "FAIL" and "moc:~/m.db" in detail


def test_an_empty_root_is_refused_not_the_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_wal_db(tmp_path / "cwd.db")
    dbs, blind, _ = dbi.discover([""])
    assert dbs == [] and len(blind) == 1 and "empty root" in blind[0].detail


# ── r5 fold ─────────────────────────────────────────────────────────────────

def test_the_file_opened_is_the_file_statted_through_symlink_dotdot(tmp_path):
    # Fable r5 #1: os.stat(p) followed the kernel (`lex/link/..` = outer/),
    # the URI used lexical abspath (= lex/) -> it checked a DIFFERENT file:
    # false ok, and the owner guard judged one file while another was opened.
    outer = tmp_path / "outer"
    (outer / "deep").mkdir(parents=True)
    lex = tmp_path / "lex"
    lex.mkdir()
    os.symlink(outer / "deep", lex / "link")
    bad = _make_wal_db(outer / "x.db")
    _corrupt(bad)
    _make_wal_db(lex / "x.db")                    # healthy decoy at the lexical path
    tricky = str(lex) + "/link/../x.db"
    assert dbi.check_db(tricky).state == "damaged"
    results, _ = dbi.scan([str(lex) + "/link/.."])
    assert [r.state for r in results] != ["ok"]


def test_a_copy_named_dir_is_blind_not_a_quiet_copy(tmp_path):
    # Fable r5 #4: `queue.db.d/` is a plausible LIVE dir; pruning it as a
    # "copy" hid its DBs behind a count on a PASS. Not walked, but BLIND.
    d = tmp_path / "queue.db.d"
    d.mkdir()
    _make_wal_db(d / "p2s.db")
    _make_wal_db(tmp_path / "good.db")
    dbs, blind, copies = dbi.discover([tmp_path])
    assert [os.path.basename(p) for p in dbs] == ["good.db"]
    assert [os.path.basename(b.path) for b in blind] == ["queue.db.d"] and copies == []


@pytest.mark.parametrize("damaged", [["~/m.db"], [{"path": None}], {"path": "~/m.db"}])
def test_a_nonempty_damaged_field_of_any_shape_fails(damaged):
    # Fable r5 #6: with rc lost (0/255), a skewed-schema damaged list read WARN.
    s = {"v": 3, "checked": 4, "ok": 3, "damaged": damaged, "unobservable": []}
    v, detail = dbi.judge([_line("moc3"), f"moc\t0\t{json.dumps(s)}"])
    assert v == "FAIL" and "moc:" in detail


# ── r6 CLEAN pins (test-only; Fable r6 mutation survivors) ──────────────────

def test_check_is_read_only_bytes_and_journal_mode_untouched(tmp_path):
    # Fable r6 mutant `?mode=ro` -> `?mode=rw` survived all 67 tests: an rw
    # open runs connect_tuned's journal_mode=WAL and WRITES every DB checked.
    db = tmp_path / "rollback.db"
    c = sqlite3.connect(str(db))
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("CREATE TABLE t(x)")
    c.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(500)])
    c.commit()
    c.close()
    before = db.read_bytes()
    assert dbi.check_db(db).state == "ok"
    assert db.read_bytes() == before
    assert sorted(os.listdir(tmp_path)) == ["rollback.db"]   # stayed rollback: no -wal/-shm
    c = sqlite3.connect(str(db))
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        c.close()


def test_resolved_path_that_is_not_the_statted_inode_is_not_opened(tmp_path, monkeypatch):
    # Fable r6 mutant "remove the r5 inode guard" survived: the guard had no
    # failing test. realpath pointing at ANOTHER (healthy) file must refuse.
    target = _make_wal_db(tmp_path / "x.db")
    _corrupt(target)
    decoy = _make_wal_db(tmp_path / "decoy.db")
    real_realpath = os.path.realpath
    monkeypatch.setattr(dbi.os.path, "realpath",
                        lambda p, *a, **k: str(decoy) if str(p) == str(target) else real_realpath(p, *a, **k))
    r = dbi.check_db(target)
    assert r.state == "unobservable" and "different file" in r.detail
