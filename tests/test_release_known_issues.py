"""REL-1 known-issues list (operator 2026-12-01, docs/compatibility.md step 3).

A release ships commit X as it ran on the fleet; its changelog lists every
later `fix:` that rewrote SHIPPED lines X already had. These tests build a
throwaway git repo where each kind of commit appears once and pin which ones
the list names — and that a git failure is UNKNOWN (exit 2), never an empty
"no known issues".
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "release_known_issues.py"


def _load():
    spec = importlib.util.spec_from_file_location("release_known_issues", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def git_env(monkeypatch, tmp_path):
    # pin ambient git state: no operator ~/.gitconfig, hooks or identity
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@localhost"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@localhost")):
        monkeypatch.setenv(k, v)
    return tmp_path


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, timeout=30).stdout.strip()


def _commit(repo, files, msg):
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(git_env):
    r = git_env / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    x = _commit(r, {"src/a.py": "one\nbug\nthree\n", "docs/x.md": "old doc\n"},
                "feat: base")
    shas = {"x": x}
    shas["feat"] = _commit(r, {"src/b.py": "new\nlater bug\n"}, "feat: b")
    shas["in_x"] = _commit(r, {"src/a.py": "one\nfixed\nthree\n"},
                           "fix(a): the bug X shipped")
    shas["post_x"] = _commit(r, {"src/b.py": "new\nlater fixed\n"},
                             "fix(b): a bug X never had")
    shas["docs"] = _commit(r, {"docs/x.md": "new doc\n"}, "fix(docs): wording")
    shas["add"] = _commit(r, {"src/a.py": "one\nfixed\nthree\nguard\n"},
                          "fix(a): add a missing guard")
    shas["refactor"] = _commit(r, {"src/a.py": "ONE\nfixed\nthree\nguard\n"},
                               "refactor(a): rename")
    # r1 finding 1: adds a guard in X's code AND rewrites a post-X line --
    # blame says "after X", the guard is unplaceable -> judge by hand, never dropped
    shas["mixed"] = _commit(r, {"src/a.py": "ONE\nfixed\nthree\nguard\nguard2\n",
                                "src/b.py": "new\nlater fixed again\n"},
                            "fix(a): guard X's code, touch b")
    # r1 finding 3: a security: commit is a fix
    shas["security"] = _commit(r, {"src/a.py": "ONE\nfixed\nTHREE\nguard\nguard2\n"},
                               "security(a): the check X shipped")
    # r1 finding 7: a path with a space is read whole
    shas["space"] = _commit(r, {"web/my page.html": "<p>ok</p>\n"}, "feat: page")
    shas["space_fix"] = _commit(r, {"web/my page.html": "<p>fixed</p>\n"},
                                "fix(web): a page bug X never had")
    return r, shas


def test_names_only_fixes_that_rewrite_shipped_lines_x_had(repo):
    mod = _load()
    r, s = repo
    rows = mod.known_issues(r, s["x"], "HEAD")
    by_sha = {row["sha"]: row["kind"] for row in rows}
    assert by_sha == {s["in_x"]: "in_x", s["add"]: "additions",
                      s["mixed"]: "additions", s["security"]: "in_x"}


def test_space_path_is_read_not_skipped(repo, monkeypatch):
    mod = _load()
    r, s = repo
    seen = []
    real = mod.parse_diff
    monkeypatch.setattr(mod, "parse_diff", lambda d: (seen.append(d), real(d))[1])
    mod.known_issues(r, s["space"], "HEAD")
    assert any("my page.html" in d for d in seen)


def test_header_uses_resolved_shas_not_typed_refs(repo, capsys):
    mod = _load()
    r, s = repo
    assert mod.main(["--repo", str(r), "HEAD~4"]) == 0
    head = capsys.readouterr().out.splitlines()[0]
    assert "HEAD" not in head and s["security"][:8] not in head
    assert _git(r, "rev-parse", "HEAD")[:8] in head


def test_merge_base_timeout_is_unknown_exit_2(repo, monkeypatch, capsys):
    mod = _load()
    r, s = repo
    real = subprocess.run

    def run(cmd, *a, **k):
        if "merge-base" in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return real(cmd, *a, **k)
    monkeypatch.setattr(mod.subprocess, "run", run)
    assert mod.main(["--repo", str(r), s["x"]]) == 2
    assert "UNKNOWN" in capsys.readouterr().err


def test_cli_prints_markdown_and_exit_0(repo, capsys):
    mod = _load()
    r, s = repo
    rc = mod.main(["--repo", str(r), s["x"]])
    out = capsys.readouterr().out
    assert rc == 0
    assert s["in_x"][:8] in out and "fix(a): the bug X shipped" in out
    assert s["post_x"][:8] not in out and s["docs"][:8] not in out


def test_unknown_x_is_exit_2_never_an_empty_list(repo, capsys):
    mod = _load()
    r, _ = repo
    rc = mod.main(["--repo", str(r), "deadbeefdeadbeef"])
    out = capsys.readouterr()
    assert rc == 2
    assert "UNKNOWN" in out.err
    assert "no known issues" not in out.out.lower()


def test_removed_ranges_parse_unified_zero_hunks():
    mod = _load()
    diff = ("diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
            "@@ -2 +2 @@\n-bug\n+fixed\n@@ -7,3 +7,0 @@\n-x\n-y\n-z\n"
            "@@ -9,0 +10,2 @@\n+n\n+m\n"
            "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n"
            "@@ -0,0 +1 @@\n+hi\n")
    assert mod.removed_ranges(diff) == {"src/a.py": [(2, 1), (7, 3)]}
    assert mod.parse_diff(diff)[1] == 3  # +2 at line 10, +1 in new.py


def test_removed_line_reading_dash_dash_is_content_not_a_header():
    # r1 finding 2: `-- old index` removed shows as `--- old index`
    diff = ("diff --git a/src/q.py b/src/q.py\n--- a/src/q.py\n+++ b/src/q.py\n"
            "@@ -3 +2,0 @@\n--- old index\n@@ -9 +8 @@\n-bug\n+fixed\n")
    removed, added, _hunked, new_side = _load().parse_diff(diff)
    assert removed == {"src/q.py": [(3, 1), (9, 1)]}
    assert added == 0  # the second hunk is a rewrite, placed by blame
    assert new_side == {"src/q.py": [(8, 1)]}  # the fix's own line, traced to UNTIL


def test_every_script_the_installers_name_ships():
    # r1 finding 4, r2 finding 1, r3 I2 -- the SAME kind three rounds running,
    # so the seam is a denylist: every tracked path ships unless it is
    # tests/docs/harness/Markdown. Pinned against the real tree: nothing an
    # installer, unit or script references can fall outside it.
    mod = _load()
    for must in ("scripts/lib/install_common.sh", "scripts/lib/pycache_prefix.sh",
                 "scripts/configure_lora.sh", "scripts/lib/update_reexec.sh",
                 "scripts/meshtasticd_mudp_guard.sh", "scripts/meshforge-map.service",
                 "contrib/systemd/meshforge-gateway.service.in",
                 "scripts/hs_skew_attr.awk", "scripts/lib/conf_rate_verdict.py"):
        assert mod.ships(must), must
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True,
                             text=True, timeout=30, check=True).stdout.split("\0")
    shipped_dirs = {p.split("/")[0] for p in tracked if p and mod.ships(p)}
    assert {"src", "scripts", "templates", "web", "contrib", "configs"} <= shipped_dirs
    assert not shipped_dirs & {"tests", ".claude", ".github", ".githooks", "evals"}
    # r4 N1: docs/ ships its runtime-read data and the TUI-rendered how-tos only
    shipped_docs = {p for p in tracked if p.startswith("docs/") and mod.ships(p)}
    assert {"docs/fleet_roles.yaml", "docs/fleet_presets.yaml"} <= shipped_docs
    assert not {p for p in shipped_docs if p.endswith(".md") and not p.startswith("docs/howto/")}


def _scenario(git_env, name):
    r = git_env / name
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    return r


def test_sourced_helper_fix_is_listed(git_env):
    mod = _load()
    r = _scenario(git_env, "helper")
    x = _commit(r, {"install.sh": '. "$D/scripts/lib/helper.sh"\n',
                    "scripts/lib/helper.sh": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"scripts/lib/helper.sh": "a\nfixed\n"}, "fix(install): helper X shipped")
    assert [(row["sha"], row["kind"]) for row in mod.known_issues(r, x)] == [(fix, "in_x")]


def test_reverted_fix_is_still_open_never_fixed_on_main(git_env, capsys):
    # r2 finding 2
    mod = _load()
    r = _scenario(git_env, "revert")
    x = _commit(r, {"src/a.py": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a\nfixed\n"}, "fix(a): the bug")
    _git(r, "revert", "--no-edit", fix)
    rev = _git(r, "rev-parse", "HEAD")
    assert mod.main(["--repo", str(r), x]) == 0
    out = capsys.readouterr().out
    assert "STILL OPEN?" in out and fix[:8] in out
    assert f"fixed on `main` in `{fix[:8]}`" not in out
    assert rev  # the revert itself only rewrites the fix's post-X line: not listed


@pytest.mark.parametrize("message", [
    # live miss 12-01: b38c55bc's body names a SHORT sha
    'Revert "fix(a): the bug"\n\nThis reverts commit {s8}. Review r2.',
    # r3 I1: 3 of 5 real reverts carry no "This reverts commit" at all
    "revert(a): back to the base\n\nReverts {s8}.",
    "revert(mqtt): F8 series backed out",
    "fix(a): REVERT the bug fix, it broke b",
])
def test_any_revert_wording_is_seen_from_content(git_env, message):
    mod = _load()
    r = _scenario(git_env, "revert_words")
    x = _commit(r, {"src/a.py": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a\nfixed\n"}, "fix(a): the bug")
    (r / "src/a.py").write_text("a\nbug\n")
    _git(r, "commit", "-q", "-am", message.format(s8=fix[:8]))
    rows = mod.known_issues(r, x)
    assert [(row["sha"], row["on_main"]) for row in rows if row["kind"] == "in_x"] == [(fix, "gone")]


def test_fix_moved_by_a_later_refactor_reads_check_never_fixed(git_env):
    # r5 I1: the reverse walk follows NO moves (a twin line elsewhere faked
    # survival), so a later true move reads as lost -- "check", the safe side
    mod = _load()
    r = _scenario(git_env, "fix_then_split")
    body = "".join(f"def f{i}():\n    return {i} * {i} + {i}\n" for i in range(8))
    g_bug = "def g(packet):\n    return packet.decode_the_payload_without_checking_length()\n"
    g_fix = ("def g(packet):\n    if packet is None or len(packet.raw_bytes_from_radio) < 4:\n"
             "        return None\n    return packet.decode_the_payload_after_checking_length()\n")
    x = _commit(r, {"src/big.py": body + g_bug}, "feat: base")
    fix = _commit(r, {"src/big.py": body + g_fix}, "fix(g): bug")
    _commit(r, {"src/big.py": body, "src/g.py": g_fix}, "refactor: split big.py (MF025)")
    assert [(row["sha"], row["on_main"]) for row in mod.known_issues(r, x)
            if row["kind"] == "in_x"] == [(fix, "gone")]


def test_backed_out_fix_that_also_moved_code_reads_gone(git_env):
    # r3 live: 6bb4bd16 moved ~400 lines into a new file AND fixed; the
    # backout restored the old file, so the MOVED lines still exist -- only
    # the lines the fix authored decide
    mod = _load()
    r = _scenario(git_env, "move_and_fix")
    moved = "".join(f"def helper_{i}(value):\n    return value * {i} + len(str(value))\n"
                    for i in range(10))
    x = _commit(r, {"src/ui.py": moved + "def save():\n    return write_password_in_clear()\n"},
                "feat: base")
    fix = _commit(r, {"src/ui.py": "from cfg import *\n",
                      "src/cfg.py": moved + "def save():\n    return write_only_the_changed_fields()\n"},
                  "fix(ui): state model, screens send changes")
    _commit(r, {"src/ui.py": moved + "def save():\n    return write_password_in_clear()\n",
                "src/cfg.py": ""}, "revert(ui): back out the state model")
    assert [(row["sha"], row["on_main"]) for row in mod.known_issues(r, x)
            if row["kind"] == "in_x"] == [(fix, "gone")]


def test_revert_of_revert_reads_gone_the_documented_safe_side(git_env):
    mod = _load()
    r = _scenario(git_env, "rr")
    x = _commit(r, {"src/a.py": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a\nfixed\n"}, "fix(a): the bug")
    _git(r, "revert", "--no-edit", fix)
    _git(r, "revert", "--no-edit", "HEAD")
    assert [(row["sha"], row["on_main"]) for row in mod.known_issues(r, x)
            if row["kind"] == "in_x"] == [(fix, "gone")]


def test_fix_still_in_place_reports_the_count_never_a_verdict(git_env, capsys):
    # r6: rows carry only the measurement -- the word "fixed" is never printed
    mod = _load()
    r = _scenario(git_env, "inplace")
    x = _commit(r, {"src/a.py": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a\nfixed\n"}, "fix(a): the bug")
    _commit(r, {"src/b.py": "b\n"}, "feat: later")
    assert mod.main(["--repo", str(r), x]) == 0
    out = capsys.readouterr().out
    assert f"fix on `main`: `{fix[:8]}`" in out and "1 of its 1 lines remain" in out
    assert "fixed on" not in out and "STILL OPEN" not in out and "check" not in out.split("-->")[-1]


@pytest.mark.parametrize("cfg", ["diff.noprefix=true", "diff.srcPrefix=old/",
                                 "diff.external=/bin/true", "diff.mnemonicPrefix=true"])
def test_ambient_diff_config_cannot_empty_the_list(git_env, monkeypatch, cfg):
    # r2 finding 3
    mod = _load()
    r = _scenario(git_env, "ambient")
    x = _commit(r, {"src/a.py": "a\nbug\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a\nfixed\n"}, "fix(a): the bug")
    key, val = cfg.split("=", 1)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", key)
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", val)
    assert [(row["sha"], row["kind"]) for row in mod.known_issues(r, x)] == [(fix, "in_x")]


def test_shipped_change_without_a_text_hunk_is_judged_by_hand(git_env):
    # r2 finding 4: mode-only, binary, empty new file
    mod = _load()
    r = _scenario(git_env, "nohunk")
    x = _commit(r, {"scripts/meshforge-launcher.sh": "echo\n",
                    "assets/icon.png": "\x00\x01bin\x00"}, "feat: base")
    (r / "scripts/meshforge-launcher.sh").chmod(0o755)
    _git(r, "add", "scripts/meshforge-launcher.sh")
    _git(r, "commit", "-q", "-m", "fix(launcher): executable")
    mode = _git(r, "rev-parse", "HEAD")
    binfix = _commit(r, {"assets/icon.png": "\x00\x02bin\x00"}, "fix(ui): icon")
    empty = _commit(r, {"src/pkg/__init__.py": ""}, "fix(pkg): missing package")
    kinds = {row["sha"]: row["kind"] for row in mod.known_issues(r, x)}
    assert kinds == {mode: "additions", binfix: "additions", empty: "additions"}


@pytest.mark.parametrize("move", ["split", "reindent"])
def test_x_line_moved_by_a_refactor_still_blames_to_x(git_env, move):
    # r2 finding 5 (MF025 splits files): -w -M -C -C follows the line
    mod = _load()
    r = _scenario(git_env, "moved_" + move)
    body = "".join(f"def f{i}():\n    return {i} * {i} + {i}\n" for i in range(8))
    x = _commit(r, {"src/big.py": body + "def g():\n    return the_bug_value\n"}, "feat: base")
    if move == "split":
        _commit(r, {"src/big.py": body, "src/g.py": "def g():\n    return the_bug_value\n"},
                "refactor: split big.py (MF025)")
        fix = _commit(r, {"src/g.py": "def g():\n    return fixed_value\n"}, "fix(g): the bug")
    else:
        _commit(r, {"src/big.py": body + "def g():\n        return the_bug_value\n"},
                "refactor: reindent")
        fix = _commit(r, {"src/big.py": body + "def g():\n        return fixed_value\n"},
                      "fix(g): the bug")
    assert [(row["sha"], row["kind"]) for row in mod.known_issues(r, x)] == [(fix, "in_x")]


def test_until_not_after_x_is_unknown(git_env, capsys):
    # r2 finding 6
    mod = _load()
    r = _scenario(git_env, "until")
    a = _commit(r, {"src/a.py": "a\n"}, "feat: a")
    b = _commit(r, {"src/a.py": "b\n"}, "fix(a): b")
    _git(r, "checkout", "-q", "-b", "side", a)
    side = _commit(r, {"src/c.py": "c\n"}, "feat: side")
    _git(r, "checkout", "-q", "main")
    for args in ([b, "--until", a], [b, "--until", b], [side, "--until", b]):
        assert mod.main(["--repo", str(r), *args]) == 2, args
        assert "UNKNOWN" in capsys.readouterr().err


@pytest.mark.parametrize("subj,is_fix", [
    ("fix: a", True), ("Fix: a", True), ("fix : a", True), ("fix(a)!: a", True),
    ("bugfix(a): a", True), ("hotfix: a", True), ("security(web): a", True),
    ("fixes the thing", False), ("feat: fix later", False),
    ('Revert "fix(a): a"', False), ("revert(mqtt): back out F8", False),
    ("reverting is hard", False),
])
def test_fix_subjects(subj, is_fix):
    assert bool(_load().FIX_SUBJECT_RE.match(subj)) is is_fix


@pytest.mark.parametrize("path,ships", [
    ("src/utils/x.py", True), ("templates/systemd/a.service", True),
    ("scripts/install_noc.sh", True), ("requirements/core.txt", True),
    ("web/node_map.html", True), ("tests/test_x.py", False),
    ("scripts/update.sh", True), ("org.meshforge.app.desktop", True),
    ("rns_config_utils.py", True), ("assets/icon.svg", True),
    ("docs/x.md", False), (".claude/ROADMAP.md", False), ("scripts/lint.py", True),
    ("docs/fleet_roles.yaml", True), ("docs/howto/mqtt.md", True), ("docs/meshforge.1", True),
    ("scripts/lib/install_common.sh", True), ("contrib/systemd/x.service.in", True),
    ("README.md", False), ("src/README.md", False), ("evals/x.json", False),
])
def test_shipped_paths(path, ships):
    assert _load().ships(path) is ships


def _in_x(rows):
    return [(row["sha"], row["on_main"], row["kept"], row["authored"])
            for row in rows if row["kind"] == "in_x"]


def test_a_surviving_blank_line_is_not_survival(git_env, capsys):
    # r4 I1: 0349c49c read "fixed on main" with 61/62 lines gone -- the one
    # survivor was a BLANK line, which -w matches anywhere
    mod = _load()
    r = _scenario(git_env, "blank")
    x = _commit(r, {"src/a.py": "def f():\n    return broken_call()\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "def f():\n\n    guard_against_none()\n"
                                  "    return fixed_call()\n"}, "fix(a): the bug")
    _commit(r, {"src/a.py": "def f():\n\n    return broken_call()\n"}, "chore: back it out")
    assert _in_x(mod.known_issues(r, x)) == [(fix, "gone", 0, 2)]
    assert mod.main(["--repo", str(r), x]) == 0
    out = capsys.readouterr().out
    assert "STILL OPEN? none of the 2 lines" in out and "fixed on `main`" not in out


def test_partial_survival_says_the_count_never_fixed(git_env, capsys):
    # r4 I1 synthetic C: the guard was backed out, the import kept
    mod = _load()
    r = _scenario(git_env, "partial")
    x = _commit(r, {"src/a.py": "def f(v):\n    return v.payload\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "import logging_helpers\ndef f(v):\n"
                                  "    if v is None:\n        return None\n    return v.payload\n"},
                  "fix(a): guard None")
    _commit(r, {"src/a.py": "import logging_helpers\ndef f(v):\n    return v.payload\n"},
            "chore: drop the guard")
    # pure insertions -> judge by hand; the row still carries the count
    rows = {row["sha"]: row for row in mod.known_issues(r, x)}
    assert (rows[fix]["kind"], rows[fix]["on_main"]) == ("additions", "partial")
    assert (rows[fix]["kept"], rows[fix]["authored"]) == (1, 3)
    assert mod.main(["--repo", str(r), x]) == 0
    assert "[1/3 remain check]" in capsys.readouterr().out


def test_untraceable_fix_never_reads_fixed(git_env, capsys):
    # r4 N3: a deletion-only fix, later put back
    mod = _load()
    r = _scenario(git_env, "deletion")
    x = _commit(r, {"src/a.py": "a = 1\ndangerous_default_call()\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a = 1\n"}, "fix(a): drop the dangerous call")
    _commit(r, {"src/a.py": "a = 1\ndangerous_default_call()\n"}, "chore: put it back")
    assert _in_x(mod.known_issues(r, x)) == [(fix, "untraceable", 0, 0)]
    assert mod.main(["--repo", str(r), x]) == 0
    out = capsys.readouterr().out
    assert "has no lines of its own to trace" in out and "fixed on `main`" not in out
    assert "(it deletes, moves, re-indents, or changes only short tokens)" in out  # r8 pin


def test_revert_touching_shipped_code_is_judged_by_hand(git_env, capsys):
    # r4 N2: X inside a revert window -- the revert may undo X's defect
    mod = _load()
    r = _scenario(git_env, "revwin")
    _commit(r, {"src/a.py": "a\n"}, "feat: base")
    bad = _commit(r, {"src/a.py": "a\nbad_feature_call()\n"}, "feat(a): not clean")
    _git(r, "revert", "--no-edit", bad)
    rev_sha = _git(r, "rev-parse", "HEAD")
    rows = mod.known_issues(r, bad)
    assert [(row["sha"], row["kind"]) for row in rows] == [(rev_sha, "revert")]
    assert mod.main(["--repo", str(r), bad]) == 0
    assert f"<!--   {rev_sha[:8]}" in capsys.readouterr().out


def test_blame_text_reads_content_after_the_line_number():
    mod = _load()
    out = ("^0123456789abcdef0123456789abcdef0123456 1) def f():\n"
           "0123456789abcdef0123456789abcdef01234567 src/a b.py 12)     return x\n")
    assert mod._blame_text(out) == ["def f():", "    return x"]
    assert [mod.substantive(t) for t in ("", "    ", "}", "  fi", "return x")] == \
        [False, False, False, False, True]


def test_more_than_half_remaining_reports_the_count_without_check(git_env, capsys):
    mod = _load()
    r = _scenario(git_env, "mostly")
    x = _commit(r, {"src/a.py": "def f(v):\n    return v.payload_bytes\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "def f(v):\n    check_length(v)\n    log_receipt(v)\n"
                                  "    return v.payload_checked\n"}, "fix(a): check length")
    _commit(r, {"src/a.py": "def f(v):\n    check_length(v)\n    log_receipt(v)\n"
                            "    return v.payload_checked_and_logged\n"}, "feat(a): later work")
    assert _in_x(mod.known_issues(r, x)) == [(fix, "mostly", 2, 3)]
    assert mod.main(["--repo", str(r), x]) == 0
    out = capsys.readouterr().out
    assert f"fix on `main`: `{fix[:8]}`" in out and "2 of its 3 lines remain" in out
    assert "fixed on" not in out


def test_a_twin_line_elsewhere_is_not_survival(git_env):
    # r5 I1 (syn A): the fix's guard already has a twin in gg(); f() is then
    # restored byte-for-byte to X -- the fix is gone, never "fixed"
    mod = _load()
    r = _scenario(git_env, "twin")
    guard = "    if not isinstance(value_from_radio, (bytes, bytearray)):\n        raise TypeError_payload\n"
    gg = "def gg(value_from_radio):\n    return value_from_radio\n"
    f_bug = "def f(value_from_radio):\n    return value_from_radio.unsigned_decode()\n"
    f_fix = "def f(value_from_radio):\n" + guard + "    return value_from_radio.signed_decode()\n"
    x = _commit(r, {"src/a.py": f_bug + gg}, "feat: base")
    fix = _commit(r, {"src/a.py": f_fix + gg}, "fix(a): guard and sign")
    gg_g = "def gg(value_from_radio):\n" + guard + "    return value_from_radio\n"
    _commit(r, {"src/a.py": f_fix + gg_g}, "feat(a): same guard at the twin")
    _commit(r, {"src/a.py": f_bug + gg_g}, "chore: back the fix out")
    assert _in_x(mod.known_issues(r, x)) == [(fix, "gone", 0, 3)]


def test_unicode_line_separator_and_non_utf8_never_break_the_run(git_env):
    # r5 N3/N4: U+2028 inside a line, and Latin-1 bytes, are content
    mod = _load()
    r = _scenario(git_env, "bytes")
    x = _commit(r, {"src/a.py": "a = 1\nbroken_call()\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a = 1\nfixed_call()  # note more\n"}, "fix(a): call")
    (r / "src/b.cfg").write_bytes(b"name = caf\xe9\n")
    _git(r, "add", "src/b.cfg")
    _git(r, "commit", "-q", "-m", "feat: cfg")
    (r / "src/b.cfg").write_bytes(b"name = caf\xe9 fixed_value\n")
    _git(r, "commit", "-q", "-am", "fix(b): cfg")
    assert mod.main(["--repo", str(r), x]) == 0
    assert [row[0] for row in _in_x(mod.known_issues(r, x))] == [fix]


def test_a_copied_guard_the_fix_added_counts_as_its_own(git_env):
    # r6 (t3 case a): forward -M/-C blamed a guard copied from first() to X,
    # dropped it from N, and its later removal never showed -> "fixed" 2/2
    mod = _load()
    r = _scenario(git_env, "copied_guard")
    guard = ("    if packet_from_radio is None:\n        raise ValueError_no_packet\n"
             "    if len(packet_from_radio.payload_bytes) < 4:\n"
             "        raise ValueError_short_packet\n")
    first = "def first(packet_from_radio):\n" + guard + "    return packet_from_radio.decode_one()\n"
    x = _commit(r, {"src/a.py": first + "def second(packet_from_radio):\n"
                                 "    return packet_from_radio.unchecked_decode()\n"}, "feat: base")
    fixed_second = ("def second(packet_from_radio):\n    # same guard as first()\n" + guard
                    + "    return packet_from_radio.decode_two()\n")
    fix = _commit(r, {"src/a.py": first + fixed_second}, "fix(a): guard second()")
    _commit(r, {"src/a.py": first + "def second(packet_from_radio):\n    # same guard as first()\n"
                             "    return packet_from_radio.decode_two()\n"}, "refactor(a): drop it")
    [(sha, status, kept, authored)] = _in_x(mod.known_issues(r, x))
    assert (sha, kept, authored) == (fix, 2, 6)
    assert status == "partial"


def test_a_lone_cr_inside_a_line_is_content(git_env):
    # r6 nit: text=True turned "x\rtail" into two lines -> UNKNOWN exit 2
    mod = _load()
    r = _scenario(git_env, "cr")
    x = _commit(r, {"src/a.py": "a = 1\nbroken_call()\n"}, "feat: base")
    fix = _commit(r, {"src/a.py": "a = 1\nfixed_call()  # x\rtail_part = 2\n"}, "fix(a): call")
    assert mod.main(["--repo", str(r), x]) == 0
    assert [row[0] for row in _in_x(mod.known_issues(r, x))] == [fix]


def test_a_short_in_file_move_reads_as_remaining_the_documented_limit(git_env):
    # r7: a block hopping over fewer lines than its own length aligns as the
    # block that STAYED -- "k of N remain" measures the fix's text, never
    # "still guards the same code". Pinned so a change to it is deliberate.
    mod = _load()
    r = _scenario(git_env, "short_move")
    tail = "def b(packet_from_radio):\n    return packet_from_radio.other_decode()\n"
    x = _commit(r, {"src/a.py": "def a(packet_from_radio):\n"
                                "    return packet_from_radio.raw_decode()\n" + tail}, "feat: base")
    guard = ("    if packet_from_radio is None:\n        raise ValueError_no_packet_here\n"
             "    log_the_guarded_packet(packet_from_radio)\n")
    fix = _commit(r, {"src/a.py": "def a(packet_from_radio):\n" + guard
                                  + "    return packet_from_radio.checked_decode()\n" + tail},
                  "fix(a): guard")
    _commit(r, {"src/a.py": "def a(packet_from_radio):\n    return packet_from_radio.checked_decode()\n"
                            "def b(packet_from_radio):\n" + guard
                            + "    return packet_from_radio.other_decode()\n"},
            "refactor: the guard belongs in b()")
    [(sha, status, kept, authored)] = _in_x(mod.known_issues(r, x))
    assert (sha, authored) == (fix, 4)
    assert kept >= 3, "a short move reads as remaining (documented); if this fails the limit moved"


def test_a_whole_file_rename_after_the_fix_reads_as_remaining(git_env):
    # r9: git blame follows a whole-file rename by default (no -M needed) in
    # both walks; the fix's text survives the rename, so it reads remaining
    mod = _load()
    r = _scenario(git_env, "rename")
    x = _commit(r, {"src/a.py": "def f(packet_from_radio):\n    return packet_from_radio.raw()\n"},
                "feat: base")
    fix = _commit(r, {"src/a.py": "def f(packet_from_radio):\n    if packet_from_radio is None:\n"
                                  "        raise ValueError_no_packet\n"
                                  "    return packet_from_radio.checked()\n"}, "fix(a): guard")
    _git(r, "mv", "src/a.py", "src/b.py")
    _git(r, "commit", "-q", "-m", "refactor: rename")
    assert _in_x(mod.known_issues(r, x)) == [(fix, "in_place", 3, 3)]
