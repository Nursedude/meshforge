"""utils.db_integrity — SCOPE: which dirs a box checks, and which zero-DB
boxes are by design (2026-12-20, structural-noise slice).

Measured before code: meshanchor-server's "0 DBs verified" was not noise —
13 MeshAnchor DBs (node_history.db 132 MB, a measured multi-writer) sat
under ~/.config|.local/share|.cache/meshanchor, outside the walk. lehua
(role field-node, no MeshForge daemon) holds no DB by design. The lab's
venv ``lib64 -> lib`` symlink points INSIDE a walked root, so it hides
nothing. Roots come from the ONE declaration (fleet_roles.yaml
foundation.data_roots, hfm #5); a zero-DB box is excused only by a role
that declares no MeshForge DB writer — never by an absent declaration.
"""
import json
import sys
import os
from pathlib import Path

import pytest

from utils import db_integrity as dbi
from utils import fleet_foundation as ff

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[1]
HOME = Path("/home/op")


def _catalog():
    return yaml.safe_load((REPO / "docs" / "fleet_roles.yaml").read_text())


def _expand(entries, home):
    return tuple(home / e[2:] if e.startswith("~/") else Path(e) for e in entries)


# ── roots: one declaration ───────────────────────────────────────────────────

def test_foundation_helpers_are_the_yaml_declaration():
    roots = _catalog()["foundation"]["data_roots"]
    assert ff.meshforge_data_roots(HOME) == _expand(roots["meshforge"], HOME)
    assert ff.meshanchor_data_roots(HOME) == _expand(roots["meshanchor"], HOME)


def test_default_roots_cover_both_apps_declared_data_roots(monkeypatch, tmp_path):
    monkeypatch.setattr("utils.paths.get_real_user_home", lambda: tmp_path)
    monkeypatch.delenv("MESHFORGE_MESSAGE_QUEUE_DB", raising=False)
    got = [Path(r) for r in dbi.default_roots()]
    for r in ff.meshforge_data_roots(tmp_path) + ff.meshanchor_data_roots(tmp_path):
        assert r in got
    assert len(got) == len(set(got))


def _scratch_roots(monkeypatch, tmp_path):
    """Home AND the absolute /opt/meshanchor root redirected into tmp_path, so
    a test's verdict never depends on what this machine has there (Fable r4 #2)."""
    real = ff.meshanchor_data_roots
    monkeypatch.setattr("utils.paths.get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr("utils.fleet_foundation.meshanchor_data_roots",
                        lambda home=None: tuple(tmp_path / "opt-meshanchor" if p == Path("/opt/meshanchor")
                                                else p for p in real(home)))
    monkeypatch.delenv("MESHFORGE_MESSAGE_QUEUE_DB", raising=False)
    roots = [Path(r) for r in dbi.default_roots()]
    assert all(str(r).startswith(str(tmp_path)) for r in roots), roots


def test_a_meshanchor_db_is_discovered(monkeypatch, tmp_path):
    _scratch_roots(monkeypatch, tmp_path)
    d = tmp_path / ".local" / "share" / "meshanchor"
    d.mkdir(parents=True)
    _db(d / "node_history.db")
    dbs, _, _ = dbi.discover(dbi.default_roots())
    assert str(d / "node_history.db") in dbs


# ── symlinks: alias inside a walked root hides nothing ───────────────────────

def _db(path):
    import sqlite3
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE t(x)")
    c.commit()
    c.close()


def test_symlink_whose_target_is_inside_the_same_root_is_not_blind(tmp_path):
    root = tmp_path / "root"
    (root / "venv" / "lib").mkdir(parents=True)
    _db(root / "venv" / "lib" / "x.db")
    os.symlink("lib", root / "venv" / "lib64")              # the lab's shape
    os.symlink(root / "venv" / "lib" / "x.db", root / "alias.db")
    dbs, blind, _ = dbi.discover([root])
    assert blind == []
    assert dbs == [str(root / "venv" / "lib" / "x.db")]


def test_symlink_whose_target_is_inside_another_walked_root_is_not_blind(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    (b / "sub").mkdir(parents=True)
    _db(b / "sub" / "y.db")
    os.symlink(b / "sub", a / "link")
    dbs, blind, _ = dbi.discover([a, b])
    assert blind == []
    assert dbs == [str(b / "sub" / "y.db")]


def test_symlink_pointing_outside_every_root_is_still_blind(tmp_path):
    root, out = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    out.mkdir()
    _db(out / "z.db")
    os.symlink(out, root / "escape")
    os.symlink(out / "z.db", root / "escape.db")
    _, blind, _ = dbi.discover([root])
    assert sorted(os.path.basename(b.path) for b in blind) == ["escape", "escape.db"]


def test_symlink_to_a_root_that_is_itself_a_symlink_is_still_blind(tmp_path):
    real, a = tmp_path / "real", tmp_path / "a"
    real.mkdir()
    a.mkdir()
    _db(real / "q.db")
    linkroot = tmp_path / "linkroot"
    os.symlink(real, linkroot)                 # a symlinked ROOT is not walked
    os.symlink(real, a / "into")
    _, blind, _ = dbi.discover([a, linkroot])
    names = sorted(os.path.basename(b.path) for b in blind)
    assert "into" in names and "linkroot" in names


def test_symlink_into_a_pruned_copy_dir_is_still_blind(tmp_path):
    root = tmp_path / "root"
    (root / "queue.db.d").mkdir(parents=True)  # pruned, blind (Fable r5 #4)
    os.symlink(root / "queue.db.d", root / "alias")
    _, blind, _ = dbi.discover([root])
    assert "alias" in [os.path.basename(b.path) for b in blind]


# ── declared role ────────────────────────────────────────────────────────────

def _decl(role, overrides=None, status="declared"):
    return dbi.db_writer_declaration(lambda: (status, role, overrides or {}))


_HONORED = {"state": "enabled", "reason": "operator 2026-12-20 test"}


def test_declaration_uses_the_effective_rule_with_overrides():
    # Fable r4 #1: the excuse is the EFFECTIVE declaration (role + honored
    # service_overrides via provision_role.effective_unit_state), not the role.
    assert _decl("field-node") == ("field-node", True)
    assert _decl("field-node", {"meshforge-map": _HONORED}) == ("field-node", False)
    # disabled is PRESENT (installed, its DBs may exist) — never the same as absent
    assert _decl("field-node", {"meshforge-map": {"state": "disabled", "reason": "t"}}) == ("field-node", False)
    assert _decl("field-node", {"meshforge-map": {"state": "enabled"}}) == ("field-node", None)
    assert _decl("lab")[1] is False
    assert _decl(None, status="undeclared") == (None, None)
    assert _decl(None, status="unreadable") == (None, None)
    assert _decl("no-such-role") == (None, None)


def test_declaration_never_raises():
    def boom():
        raise RecursionError("nested")
    assert dbi.db_writer_declaration(boom) == (None, None)


def test_summary_carries_role_and_writer_declaration():
    s = dbi.summarize([], 0.0, role="field-node", no_db_writer=True)
    assert s["role"] == "field-node" and s["no_db_writer"] is True
    s = dbi.summarize([], 0.0)
    assert s["role"] is None and s["no_db_writer"] is None


def _line(box, rc=0, checked=3, ok=3, unobs=(), role=None, ndw=None, with_ndw=True):
    s = {"v": 3, "checked": checked, "ok": ok, "damaged": [],
         "unobservable": [{"path": p, "detail": "SQLITE_BUSY"} for p in unobs],
         "copies_not_checked": [],
         "elapsed_s": 0.1, "role": role}
    if with_ndw:
        s["no_db_writer"] = ndw
    return f"{box}\t{rc}\t{json.dumps(s)}"


def test_judge_zero_dbs_with_no_db_writer_is_labelled_not_blind():
    v, d = dbi.judge([_line("moc"), _line("lehua", rc=2, checked=0, ok=0, role="field-node", ndw=True)])
    assert v == "PASS"
    assert "3 DB(s) on 1 box(es)" in d
    assert "lehua:field-node" in d


@pytest.mark.parametrize("ndw,with_ndw", [(None, True), (None, False), (False, True),
                                          (1, True), ("true", True), ([True], True)])
def test_judge_zero_dbs_without_a_true_no_db_writer_still_warns(ndw, with_ndw):
    v, d = dbi.judge([_line("moc"), _line("x", rc=2, checked=0, ok=0, role="field-node",
                                          ndw=ndw, with_ndw=with_ndw)])
    assert v == "WARN"
    assert "x(0 DBs verified)" in d


def test_judge_no_db_writer_does_not_excuse_an_unobservable_db():
    v, d = dbi.judge([_line("moc"), _line("lehua", rc=2, checked=1, ok=0, unobs=["~/a.db"],
                                          role="field-node", ndw=True)])
    assert v == "WARN"
    assert "lehua:~/a.db" in d


def test_judge_only_excused_boxes_is_unknown_never_pass():
    v, _ = dbi.judge([_line("lehua", rc=2, checked=0, ok=0, role="field-node", ndw=True)])
    assert v == "UNKNOWN"


# ── Fable r1 folds (2026-12-20) ──────────────────────────────────────────────

def test_judge_zero_db_role_with_a_backup_copy_is_not_excused():
    # r1 #1: a copy is evidence a DB existed on a "no DB by design" box.
    s = {"v": 3, "checked": 0, "ok": 0, "damaged": [], "unobservable": [],
         "copies_not_checked": ["~/.local/share/meshforge/messages.db.bak-2026"],
         "elapsed_s": 0.1, "role": "field-node", "no_db_writer": True}
    v, d = dbi.judge([_line("moc"), f"lehua\t2\t{json.dumps(s)}"])
    assert v == "WARN"
    assert "lehua(0 DBs verified)" in d


def test_every_role_that_resolves_no_db_writer_runs_no_meshanchor_either():
    # r1 #2: MeshAnchor roots are in scope; the allowlist (NON_DB_WRITER_UNITS) covers both apps.
    roles = _catalog()["roles"]
    excused = [n for n in roles if _decl(n)[1] is True]
    assert excused == ["field-node"], excused          # the one by-design zero-DB role
    for name in excused:
        assert roles[name].get("repo") == "meshforge", name
        assert roles[name]["services"].get("meshanchor-daemon", "absent") == "absent", name


def test_alias_whose_target_root_vanishes_mid_scan_turns_blind(tmp_path, monkeypatch):
    # r1 #3: the alias is a promise; re-checked after the walk.
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    (b / "sub").mkdir(parents=True)
    _db(b / "sub" / "y.db")
    os.symlink(b / "sub", a / "link")
    real_walk = os.walk

    def walk(top, *args, **kw):
        # After a's walk aliased the link, before b is walked.
        yield from real_walk(top, *args, **kw)
        if str(top) == str(a) and b.exists():
            os.rename(b, tmp_path / "b-moved")

    monkeypatch.setattr(dbi.os, "walk", walk)
    dbs, blind, _ = dbi.discover([a, b])
    assert dbs == []
    assert [os.path.basename(x.path) for x in blind] == ["link"]


# ── Fable r2 folds (2026-12-20) ──────────────────────────────────────────────

@pytest.mark.parametrize("copies", ["absent", None, 0, "", {}, False])
def test_judge_excuse_needs_copies_to_be_an_empty_list(copies):
    s = {"v": 3, "checked": 0, "ok": 0, "damaged": [], "unobservable": [],
         "elapsed_s": 0.1, "role": "field-node", "no_db_writer": True}
    if copies != "absent":
        s["copies_not_checked"] = copies
    v, _ = dbi.judge([_line("moc"), f"lehua\t2\t{json.dumps(s)}"])
    assert v == "WARN"


def test_judge_norepo_box_is_named_blind_never_pass():
    v, d = dbi.judge([_line("moc"), "x\t255\tNOREPO"])
    assert v == "WARN"
    assert "x(no MeshForge checkout" in d


def test_symlinked_root_pointing_at_a_db_inside_a_walked_root_is_an_alias(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    _db(root / "mq.db")
    os.symlink(root / "mq.db", tmp_path / "mqlink.db")
    dbs, blind, _ = dbi.discover([root, tmp_path / "mqlink.db"])
    assert dbs == [str(root / "mq.db")] and blind == []


# ── Fable r3 folds (2026-12-20) ──────────────────────────────────────────────

def _home(monkeypatch, tmp_path, role_json):
    """A scratch box: home, declaration file and every root inside tmp_path —
    the real /opt/meshanchor is never walked (Fable r4 #2)."""
    _scratch_roots(monkeypatch, tmp_path)
    dep = tmp_path / ".config" / "meshforge" / "deployment.json"
    dep.parent.mkdir(parents=True, exist_ok=True)
    dep.write_text(role_json)
    monkeypatch.setattr("utils.watchdog_probe_core.deployment_declaration_path",
                        lambda _user: str(dep))
    return dep.parent


def test_a_pathological_deployment_json_cannot_cost_a_found_fail(monkeypatch, tmp_path, capsys):
    # r3 #1: RecursionError from the declaration read discarded a damage finding.
    d = _home(monkeypatch, tmp_path, "[" * 200000)
    (d / "messages.db").write_bytes(b"\x07" * 8192)      # NOTADB on a DB of record
    assert dbi.db_writer_declaration() == (None, None)
    assert dbi.main(["--summary"]) == dbi.RC_DAMAGED
    s = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert s["damaged"] and s["role"] is None and s["no_db_writer"] is None


@pytest.mark.parametrize("decl,excused", [
    ({"role": "field-node"}, True),
    ({"role": "field-node", "service_overrides": {"meshforge-map": _HONORED}}, False),
    ({"role": "lab"}, False),
    ({}, False),
])
def test_cli_summary_to_judge_end_to_end(monkeypatch, tmp_path, capsys, decl, excused):
    # r3 m18 + r4 #1: main() -> summary -> judge, through the REAL reader.
    _home(monkeypatch, tmp_path, json.dumps(decl))
    rc = dbi.main(["--summary"])
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert rc == dbi.RC_BLIND
    v, d = dbi.judge([_line("moc"), f"lehua\t{rc}\t{out}"])
    assert (v, "lehua:field-node" in d) == (("PASS", True) if excused else ("WARN", False))


@pytest.mark.parametrize("rc", [0, 1, 255])
def test_judge_excuse_needs_the_blind_exit_code(rc):
    # r3 m5: a clean-looking zero summary with any other rc is not excused.
    v, _ = dbi.judge([_line("moc"), _line("lehua", rc=rc, checked=0, ok=0,
                                          role="field-node", ndw=True)])
    assert v == "WARN"


def test_judge_previous_summary_version_is_blind_even_when_clean():
    # r4 #3: a box still on v2 (push != deploy) checked MeshForge dirs only.
    s = json.loads(_line("moc").split("\t", 2)[2])
    s["v"] = dbi.SUMMARY_VERSION - 1
    v, d = dbi.judge([_line("kiai"), f"moc\t0\t{json.dumps(s)}"])
    assert v == "WARN" and "moc(summary version" in d


def test_judge_norepo_with_the_damage_exit_code_still_fails():
    # r3 m10: rc 10 is damage named, whatever the field says.
    assert dbi.judge([_line("moc"), "x\t10\tNOREPO"])[0] == "FAIL"


def test_symlinked_root_into_a_walked_root_is_an_alias(tmp_path):
    # r3 m11
    root = tmp_path / "r"
    (root / "sub").mkdir(parents=True)
    _db(root / "sub" / "s.db")
    os.symlink(root / "sub", tmp_path / "rootlink")
    dbs, blind, _ = dbi.discover([root, tmp_path / "rootlink"])
    assert dbs == [str(root / "sub" / "s.db")] and blind == []


def test_db_named_link_to_a_non_db_file_is_blind(tmp_path):
    # r3 #2: the DB-name rule on alias targets.
    root = tmp_path / "r"
    root.mkdir()
    (root / "data.bin").write_bytes(b"x")
    os.symlink(root / "data.bin", root / "messages.db")
    dbs, blind, _ = dbi.discover([root])
    assert dbs == [] and [os.path.basename(b.path) for b in blind] == ["messages.db"]


def test_db_link_into_a_pruned_copy_dir_is_blind(tmp_path):
    root = tmp_path / "r"
    (root / "queue.db.d").mkdir(parents=True)
    _db(root / "queue.db.d" / "live.db")
    os.symlink(root / "queue.db.d" / "live.db", root / "a.db")
    _, blind, _ = dbi.discover([root])
    assert "a.db" in [os.path.basename(b.path) for b in blind]


def test_db_alias_whose_target_vanishes_mid_scan_turns_blind(tmp_path, monkeypatch):
    # r3 #2: the DB half of the post-walk re-check.
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _db(b / "y.db")
    os.symlink(b / "y.db", a / "link.db")
    real_walk = os.walk

    def walk(top, *args, **kw):
        yield from real_walk(top, *args, **kw)
        if str(top) == str(a) and b.exists():
            os.rename(b, tmp_path / "b-moved")

    monkeypatch.setattr(dbi.os, "walk", walk)
    dbs, blind, _ = dbi.discover([a, b])
    assert dbs == [] and [os.path.basename(x.path) for x in blind] == ["link.db"]


# ── Fable r5 folds (2026-12-20) ──────────────────────────────────────────────

def test_missing_pyyaml_cannot_cost_a_found_fail(monkeypatch, tmp_path, capsys):
    # r5 #1: provision_role sys.exit(2)s at import without PyYAML.
    d = _home(monkeypatch, tmp_path, json.dumps({"role": "field-node"}))
    (d / "messages.db").write_bytes(b"\x07" * 8192)
    monkeypatch.setitem(sys.modules, "yaml", None)
    monkeypatch.delitem(sys.modules, "provision_role", raising=False)
    assert dbi.db_writer_declaration() == (None, None)
    assert dbi.main(["--summary"]) == dbi.RC_DAMAGED
    s = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert s["damaged"] and s["no_db_writer"] is None


def test_declaration_from_another_home_than_the_scan_excuses_nothing(monkeypatch, tmp_path):
    # r5 #2: username-derived and HOME-derived paths disagreed -> wrong excuse.
    _home(monkeypatch, tmp_path / "scanned", json.dumps({"role": "lab"}))
    other = tmp_path / "other" / ".config" / "meshforge" / "deployment.json"
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps({"role": "field-node"}))
    monkeypatch.setattr("utils.watchdog_probe_core.deployment_declaration_path",
                        lambda _user: str(other))
    assert dbi.db_writer_declaration() == (None, None)


def test_declaration_in_the_scanned_home_is_read(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path, json.dumps({"role": "field-node"}))
    assert dbi.db_writer_declaration() == ("field-node", True)


# ── Fable r6 folds (2026-12-20) ──────────────────────────────────────────────

@pytest.mark.parametrize("unit", ["meshanchor-daemon", "meshforge-collector", "rnsd",
                                  "some-future-unit"])
@pytest.mark.parametrize("state", ["enabled", "disabled"])
def test_any_unit_outside_the_allowlist_cancels_the_excuse(unit, state):
    # r6 #2: a writer LIST named MeshForge units only; an allowlist defaults a
    # new unit to "may write".
    assert _decl("field-node", {unit: {"state": state, "reason": "t"}}) == ("field-node", False)


def test_allowlisted_units_alone_keep_the_excuse():
    ok = {u: {"state": "enabled", "reason": "t"} for u in sorted(dbi.NON_DB_WRITER_UNITS)}
    assert _decl("field-node", ok) == ("field-node", True)


def test_an_unhonored_override_on_any_unit_excuses_nothing():
    assert _decl("field-node", {"some-future-unit": {"state": "enabled"}}) == ("field-node", None)


def test_a_vacuous_or_foreign_role_excuses_nothing():
    # caught by the catalog pin while folding r6: `bot` (services {}, repo
    # meshing-around) passed an allowlist vacuously.
    assert _decl("bot") == ("bot", None)
