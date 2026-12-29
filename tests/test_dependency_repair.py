"""Configuration > Software Updates must really repair what the screens send people there for.

Eight RNS screens and four package screens say "reinstall ... (Settings >
Updates)". Until 2026-12-26 the update action returned at "Up To Date" before
any dependency step, so following the screen did nothing (UPD-RNS).

No test here runs pip or an RNS command: every probe is a stub.
"""
import ast
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from handlers.updates import UpdatesHandler
from utils import dependency_repair as dr
from utils.pip_install import PipResult

GOOD = PipResult(True, stdout="1.0\n", returncode=0, detail="importable", verified=True)
GONE = PipResult(False, returncode=1, stderr="Traceback\nModuleNotFoundError: No module named 'x'",
                 detail="x NOT importable: Traceback\nModuleNotFoundError: No module named 'x'")
SLOW = PipResult(False, returncode=None, detail="import x timed out")


class Box:
    """A box whose missing modules and commands are named, and which `pip` mends."""

    def __init__(self, missing=(), slow=(), no_tools=False, rns_version=None,
                 pip_works=True, venv=True, profile_rns=None, plugin=False,
                 command_version=None, venv_tools=False):
        self.missing, self.slow = set(missing), set(slow)
        self.tools = not no_tools
        self.rns_version = rns_version or dr.pinned_rns_version()
        self.pip_works, self.venv = pip_works, venv
        self.profile_rns, self.plugin = profile_rns, plugin
        self.command_version = command_version or self.rns_version
        self.venv_tools = venv_tools
        self.calls = []

    def check_import(self, module, *, python="python3", **kw):
        if module in self.slow:
            return SLOW
        if module in self.missing or (module, str(python)) in self.missing:
            return GONE
        if module == "RNS":
            return PipResult(True, stdout=self.rns_version + "\n", returncode=0)
        return GOOD

    def tool_fault(self, folder=None):
        if self.tools if folder is None else self.venv_tools:
            return "", self.command_version
        return "the rnstatus command is not installed", ""

    def place(self, folder):
        self.calls.append(("place", str(folder)))
        self.tools = True
        return GOOD

    def install_rns(self, **kw):
        self.calls.append(("rns", kw))
        if not self.pip_works:
            return PipResult(False, detail="pip install failed: no route to host")
        self.missing -= {"RNS", "LXMF"}
        self.tools = True
        return GOOD

    def pip_install(self, packages, **kw):
        self.calls.append((tuple(packages), kw))
        if not self.pip_works:
            return PipResult(False, detail="pip install failed: no route to host")
        if kw.get("requirements_file"):
            self.missing -= {"LXMF", "RNS", ("RNS", str(kw["python"]))}
        for p in packages:
            mod = dr.MODULES[dr.requirement_name(p)]
            self.missing -= {mod, (mod, str(kw.get("python")))}
        return GOOD

    def __enter__(self):
        profile = None
        if self.profile_rns is not None:
            profile = MagicMock(feature_flags={"rns": self.profile_rns}, display_name="Monitor")
        self._p = [
            patch.object(dr, "check_import", self.check_import),
            patch.object(dr, "_rns_command_fault", self.tool_fault),
            patch.object(dr, "_clear_dead_links", lambda: None),
            patch.object(dr, "_place_commands", self.place),
            patch.object(dr, "_only_for_the_operator", lambda m: ""),
            patch.object(dr, "install_pinned_rns", self.install_rns),
            patch.object(dr, "pip_install", self.pip_install),
            patch.object(dr, "resolve_target_python",
                         lambda *a: "/x/venv/bin/python" if self.venv else "python3"),
            patch.object(dr, "load_profile", lambda: profile),
            patch.object(dr, "_rnsd_uses_meshtastic", lambda: self.plugin),
        ]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def _state(parts):
    return {p.name: p.state for p in parts}


def _not_ok(parts):
    return {k: v for k, v in _state(parts).items() if v != dr.OK}


# ── what is missing ──────────────────────────────────────────────────

def test_a_whole_box_has_nothing_to_repair():
    with Box():
        assert _not_ok(dr.survey()) == {}


@pytest.mark.parametrize("kw", [dict(missing={"RNS"}), dict(no_tools=True)])
def test_rns_is_missing_without_its_module_or_its_commands(kw):
    with Box(**kw):
        assert _not_ok(dr.survey()) == {dr.RNS: dr.MISSING}


def test_a_check_that_timed_out_is_unknown_and_is_never_installed():
    with Box(slow={"folium", "RNS"}) as box:
        parts = dr.survey()
        assert _not_ok(parts) == {dr.RNS: dr.UNKNOWN, "folium": dr.UNKNOWN}
        dr.repair(parts)
        assert box.calls == []


def test_a_box_without_rns_by_role_stays_silent():
    with Box(missing={"RNS", "LXMF"}, no_tools=True, profile_rns=False) as box:
        parts = dr.survey()
        assert _not_ok(parts) == {dr.RNS: dr.OFF}
        dr.repair(parts)
        assert box.calls == []


def test_an_unfinished_check_is_silent_too_on_a_box_without_rns_by_role():
    with Box(slow={"RNS"}, profile_rns=False):
        assert _not_ok(dr.survey()) == {dr.RNS: dr.OFF}


def test_the_role_does_not_hide_a_working_rns():
    with Box(profile_rns=False):
        assert _state(dr.survey())[dr.RNS] == dr.OK


def test_every_requirement_a_user_gets_has_a_module_to_check():
    names = {dr.requirement_name(s) for s in dr.requirement_specs()}
    assert names == set(dr.MODULES)
    assert {"folium", "websockets", "qrcode", "meshtastic", "rich"} <= names
    assert not names & {"rns", "lxmf", "pytest"}


def test_an_unreadable_requirements_file_is_not_a_whole_box(tmp_path):
    with Box(), patch.object(dr, "REQUIREMENTS", tmp_path / "gone.txt"):
        assert dr.UNKNOWN in _state(dr.survey()).values()


# ── the repair ───────────────────────────────────────────────────────

def test_repair_installs_only_what_is_missing_and_rns_first():
    with Box(missing={"RNS", "LXMF", "folium"}, no_tools=True) as box:
        done = dr.repair(dr.survey())
        assert [c[0] for c in box.calls] == ["rns", ("folium>=0.20.0",)]
        assert box.calls[1][1]["python"] == "/x/venv/bin/python"
        assert {p.name: p.state for p in done} == {dr.RNS: dr.OK, "folium": dr.OK}


def test_meshtastic_lands_on_the_reviewed_floor_not_the_newest():
    with Box(missing={"meshtastic"}) as box:
        dr.repair(dr.survey())
        assert box.calls[0][0][0].startswith("meshtastic==")


def test_rnsd_gets_its_own_meshtastic_when_its_plugin_is_installed():
    with Box(missing={("meshtastic", "python3")}, plugin=True) as box:
        done = dr.repair(dr.survey())
        assert box.calls[0][1]["python"] == "python3" and box.calls[0][1]["sudo"]
        assert [p.state for p in done] == [dr.OK]


def test_a_failed_install_is_a_failure_with_its_reason():
    with Box(missing={"folium"}, pip_works=False):
        done = dr.repair(dr.survey())
        assert done[0].state == dr.MISSING and "no route to host" in done[0].detail


def test_pip_saying_yes_is_not_enough_it_must_import():
    with Box(missing={"folium"}) as box:
        with patch.object(dr, "pip_install", lambda p, **k: box.calls.append((tuple(p), k)) or GOOD):
            done = dr.repair(dr.survey())
        assert done[0].state == dr.MISSING
        # one forced second try, of that package alone
        assert len(box.calls) == 2
        assert box.calls[1][1]["extra_args"] == ["--force-reinstall", "--no-deps"]


def test_lxmf_alone_is_added_beside_the_pinned_rns():
    with Box(missing={"LXMF"}) as box:
        done = dr.repair(dr.survey())
        (_, kw), = box.calls
        assert kw["python"] == "python3"
        assert not kw.get("ignore_installed") and kw["retry_on_conflict"] is False
        assert done[0].state == dr.OK


def test_the_venv_install_gets_its_commands_placed_not_a_second_rns():
    """install.sh's default: Reticulum lives in the venv, on nobody's PATH."""
    for version in (None, "1.2.0"):
        with Box(no_tools=True, venv_tools=True, rns_version=version) as box:
            done = dr.repair(dr.survey())
            assert box.calls == [("place", "/x/venv/bin")]
            assert [p.state for p in done] == [dr.OK]


def test_lxmf_goes_where_the_venvs_reticulum_is():
    with Box(missing={"LXMF", ("RNS", "python3")}) as box:
        dr.repair(dr.survey())
        assert box.calls[0][1]["python"] == "/x/venv/bin/python"


@pytest.mark.parametrize("kw", [
    dict(missing={"LXMF"}, rns_version="1.2.0"),
    dict(no_tools=True, rns_version="1.2.0"),
    dict(missing={"RNS"}, command_version="1.2.0")])
def test_a_working_rns_at_another_version_is_never_replaced(kw):
    with Box(**kw) as box:
        parts = dr.survey()
        assert _not_ok(parts) == {dr.RNS: dr.BLOCKED}
        dr.repair(parts)
        assert box.calls == []


# ── the command probe ────────────────────────────────────────────────

def test_a_script_left_behind_without_its_package_is_a_fault(tmp_path):
    for name in ("rnsd", "rnstatus"):
        f = tmp_path / name
        f.write_text("#!/bin/sh\necho \"ModuleNotFoundError: No module named 'RNS'\" >&2\nexit 1\n")
        f.chmod(0o755)
    with patch.object(dr.shutil, "which", lambda n: str(tmp_path / n)):
        assert "ModuleNotFoundError" in dr._rns_command_fault()[0]
    with patch.object(dr.shutil, "which", lambda n: None):
        assert "rnsd" in dr._rns_command_fault()[0]


def test_a_command_that_does_not_answer_is_unknown(tmp_path):
    with patch.object(dr.shutil, "which", lambda n: "/x/" + n), \
            patch.object(dr.subprocess, "run",
                         side_effect=dr.subprocess.TimeoutExpired("rnstatus", 30)):
        assert dr._rns_command_fault()[0] is None


def test_the_commands_of_one_folder_and_their_version(tmp_path):
    for name in ("rnsd", "rnstatus"):
        f = tmp_path / name
        f.write_text("#!/bin/sh\necho rnstatus 1.2.3\n")
        f.chmod(0o755)
    assert dr._rns_command_fault(tmp_path) == ("", "1.2.3")
    assert dr._venv_commands(str(tmp_path / "python")) == tmp_path
    assert dr._venv_commands("python3") is None


def test_commands_are_placed_as_files_never_over_one_that_runs(tmp_path):
    src, dst = tmp_path / "venv", tmp_path / "bin"
    src.mkdir(), dst.mkdir()
    works, broken = "#!/bin/sh\nexit 0\n", "#!/no/such/python\n"

    def put(path, text):
        path.write_text(text)
        path.chmod(0o755)

    for name in ("rnsd", "rnstatus", "rnpath", "rnprobe"):
        put(src / name, "#!/bin/sh\necho venv\n")
    put(dst / "rnpath", works)
    put(dst / "rnprobe", broken)
    (dst / "rnsd").symlink_to(tmp_path / "gone")
    with patch.object(dr, "COMMAND_DIR", dst):
        assert dr._place_commands(src).ok
    assert (dst / "rnpath").read_text() == works
    for name in ("rnsd", "rnstatus", "rnprobe"):
        assert "venv" in (dst / name).read_text() and not (dst / name).is_symlink()
        assert os.access(dst / name, os.X_OK)
    assert not (tmp_path / "gone").exists()
    assert sorted(p.name for p in dst.iterdir()) == ["rnpath", "rnprobe", "rnsd", "rnstatus"]
    with patch.object(dr, "COMMAND_DIR", tmp_path / "no-such-folder"):
        assert not dr._place_commands(src).ok


def test_a_reticulum_whose_scripts_are_gone_is_put_back_where_it_lives():
    with Box(no_tools=True, missing={("RNS", "python3")}) as box:
        done = dr.repair(dr.survey())
        assert box.calls[0][1]["python"] == "/x/venv/bin/python"
        assert box.calls[1] == ("place", "/x/venv/bin") and done[0].state == dr.OK


def test_a_venv_that_cannot_see_system_packages_gets_its_own():
    app = "/x/venv/bin/python"
    with Box(missing={("RNS", app)}) as box:          # the system one works
        done = dr.repair(dr.survey())
        assert [c[1].get("python") for c in box.calls] == [app]
        assert done[0].state == dr.OK
    with Box(missing={("RNS", app), "RNS"}, no_tools=True) as box:   # none at all
        done = dr.repair(dr.survey())
        assert box.calls[0][0] == "rns" and box.calls[1][1]["python"] == app
        assert done[0].state == dr.OK


def test_lxmf_never_moves_a_system_reticulum_of_another_version():
    real = Box.check_import

    def two_versions(self, module, *, python="python3", **kw):
        if module == "RNS" and python == "python3":
            return PipResult(True, stdout="1.2.0\n", returncode=0)
        return real(self, module, python=python, **kw)

    with patch.object(Box, "check_import", two_versions), Box(missing={"LXMF"}) as box:
        dr.repair(dr.survey())
        assert box.calls[0][1]["python"] == "/x/venv/bin/python"


def test_a_repair_that_changed_nothing_does_not_repeat_its_promise():
    with Box(no_tools=True, venv_tools=True):
        with patch.object(dr, "_place_commands", lambda f: GOOD):
            done = dr.repair(dr.survey())
        assert done[0].state == dr.MISSING and "did not fix this" in done[0].detail


def test_dead_links_are_gone_before_reticulum_is_installed(tmp_path):
    (tmp_path / "rnsd").symlink_to(tmp_path / "gone" / "rnsd")
    (tmp_path / "rncp").write_text("mine")
    with patch.object(dr, "COMMAND_DIR", tmp_path):
        dr._clear_dead_links()
    assert [p.name for p in tmp_path.iterdir()] == ["rncp"]


def test_a_command_whose_python_is_gone_is_a_fault_not_unknown(tmp_path):
    """A system upgrade removed the old python: these users need the repair."""
    for name in ("rnsd", "rnstatus"):
        (tmp_path / name).write_text("#!/no/such/python3.9\n")
        (tmp_path / name).chmod(0o755)
    assert "does not run" in dr._rns_command_fault(tmp_path)[0]


def test_a_copy_only_the_operator_can_load_is_named(tmp_path):
    (tmp_path / ".local/lib/python3.13/site-packages/qrcode").mkdir(parents=True)
    with patch.object(dr, "get_real_user_home", lambda: tmp_path):
        assert "your own user only" in dr._only_for_the_operator("qrcode")
        assert dr._only_for_the_operator("folium") == ""


# ── Configuration > Software Updates ─────────────────────────────────

def _handler(yes=True):
    h = UpdatesHandler.__new__(UpdatesHandler)
    h.ctx = MagicMock()
    h.ctx.dialog.yesno = MagicMock(return_value=yes)
    return h


def _git(**kw):
    from updates.meshforge_git import MeshForgeGitState
    d = dict(is_git_repo=True, repo_dir="/x", head="a" * 40, remote_head="a" * 40, behind=0,
             ahead=0, dirty=False, update_available=False, fetch_ok=True)
    d.update(kw)
    return patch("handlers.updates.get_meshforge_git_state", return_value=MeshForgeGitState(**d))


def _said(h):
    return "\n".join(" ".join(map(str, c.args)) for c in
                     h.ctx.dialog.msgbox.call_args_list + h.ctx.dialog.yesno.call_args_list)


@pytest.mark.parametrize("git", [
    {}, dict(dirty=True), dict(ahead=1), dict(fetch_ok=False), dict(is_git_repo=False)])
def test_update_meshforge_offers_the_repair_however_git_ends(git):
    with Box(missing={"RNS", "LXMF"}, no_tools=True) as box, _git(**git):
        h = _handler()
        h._update_meshforge()
        assert [c[0] for c in box.calls] == ["rns"]
        said = _said(h)
        assert "rnsd" in said and "Restart this TUI" in said


def test_up_to_date_on_a_whole_box_asks_nothing():
    with Box(), _git():
        h = _handler()
        h._update_meshforge()
        h.ctx.dialog.yesno.assert_not_called()
        assert h.ctx.dialog.msgbox.call_count == 1


def test_saying_no_changes_nothing():
    with Box(missing={"folium"}) as box:
        _handler(yes=False)._repair_dependencies()
        assert box.calls == []


def test_the_menu_row_repairs_and_a_whole_box_is_told_so():
    with Box(missing={"folium"}) as box:
        h = _handler()
        h.ctx.dialog.menu.side_effect = ["repair", "back"]
        h.ctx.safe_call = lambda label, fn: fn()
        h._updates_menu()
        assert [c[0] for c in box.calls] == [("folium>=0.20.0",)]
        h2 = _handler()
        h2._repair_dependencies()
        assert "Nothing" in _said(h2)


def test_a_failed_repair_is_not_reported_as_done():
    with Box(missing={"folium"}, pip_works=False):
        h = _handler()
        h._repair_dependencies()
        titles = [c.args[0] for c in h.ctx.dialog.msgbox.call_args_list]
        assert titles == ["Repair Incomplete"] and "no route to host" in _said(h)
        assert "Restart this TUI" not in _said(h)


def test_the_screen_never_restarts_rnsd():
    with Box(missing={"RNS"}), \
            patch("handlers.updates._apply_config_and_restart") as restart:
        _handler()._repair_dependencies()
        restart.assert_not_called()


# ── the menu path the screens name ───────────────────────────────────

_WRONG_SETTINGS = re.compile(
    # there is no menu called just "Settings"; the last one is Meshtastic's phone app
    r"(?<!MeshForge )(?<!RNS )Settings\s*(?:>|→|->)(?!\s*Module Configuration)")


def _wrong_paths(source):
    """Lines of the strings in `source` that name it. Parsed, so a path split over
    two literals, or around an f-string value, is still one string."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if _WRONG_SETTINGS.search(text):
            bad.append(node.lineno)
    return sorted(set(bad))


def test_no_screen_names_a_settings_menu_that_does_not_exist():
    """2026-12-28: 20 texts sent people to "Settings > ...", which is no menu."""
    src = Path(__file__).resolve().parent.parent / "src"
    bad = {str(p.relative_to(src)): n for p in sorted(src.rglob("*.py"))
           if (n := _wrong_paths(p.read_text(encoding="utf-8")))}
    assert bad == {}


@pytest.mark.parametrize("source", [
    'x = "see Settings > Updates"', 'x = ("choose it in Settings > "\n     "Meshtastic Connection")',
    'x = f"{a} Settings > "\\\n    f"Updates"', 'x = "TUI Settings → Updates"'])
def test_the_menu_check_sees_a_planted_wrong_path(source):
    assert _wrong_paths(source)


def test_the_menus_named_instead_do_exist():
    from handlers.settings import SettingsHandler
    main = (Path(__file__).resolve().parent.parent / "src/launcher_tui/main.py").read_text(encoding="utf-8")
    assert '"5", "Configuration ' in main
    for handler, label in ((UpdatesHandler, "Software Updates "), (SettingsHandler, "MeshForge Settings ")):
        assert handler.menu_section == "configuration"
        assert handler.__new__(handler).menu_items()[0][1].startswith(label)
