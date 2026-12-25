"""System > Radio Off Root: it asks, runs the tool in its own unit, says how it ended.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO / "src", REPO / "src" / "launcher_tui", REPO / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from utils import radio_account as ra  # noqa: E402

CAN = "node !0badf00d: can run as meshtasticd\n  data: /root/x -> /var/y"


@pytest.fixture
def screen(tmp_path, monkeypatch):
    from handler_test_utils import make_handler_context
    from handlers import radio_account as mod
    h = mod.RadioAccountHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = d = MagicMock()
    d.yesno.return_value = True
    s = SimpleNamespace(mod=mod, h=h, d=d, ran=[], answers={"check": (0, CAN), "apply": (0, "node !0badf00d runs as meshtasticd"),
                                                            "undo": (0, "node !0badf00d runs as root again")})

    def run(argv, **k):
        assert k["timeout"] and k["start_new_session"] and k["stdin"] == subprocess.DEVNULL
        assert k["stdout"] == subprocess.PIPE and k["stderr"] == subprocess.STDOUT  # reasons
        assert argv[argv.index(ra.__file__) - 1] == "-B"    # root leaves no files in the checkout
        s.ran.append(argv)
        how = s.answers[next(a for a in argv if a in s.answers)]
        if isinstance(how, BaseException):
            raise how
        return SimpleNamespace(returncode=how[0], stdout=how[1])
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ra, "BACKUPS", tmp_path)
    return s


def _pick(s, *choices):
    s.d.menu.side_effect = list(choices) + ["back"]
    s.h.execute("radio_account")


def test_without_admin_it_only_says_so(screen, monkeypatch):
    monkeypatch.setattr(screen.mod.os, "geteuid", lambda: 1000)
    screen.h.execute("radio_account")
    assert "Admin mode" in screen.d.msgbox.call_args.args[1]
    screen.d.menu.assert_not_called()
    assert screen.ran == []


def test_check_changes_nothing_and_shows_the_tools_words(screen):
    _pick(screen, "check")
    (argv,) = screen.ran
    assert argv[0] == sys.executable and argv[2:] == [ra.__file__, "check"]
    title, text = screen.d.textbox.call_args.args
    assert title == "Check" and "Nothing was changed" in text and CAN in text
    screen.d.yesno.assert_not_called()


@pytest.mark.parametrize("how, title, words", [
    ((2, "Nothing changed: why"), "Check", "why"), ((1, "Traceback"), "Check did not finish", "Traceback"),
    (subprocess.TimeoutExpired("x", 1), "Check did not finish", "No answer")])
def test_a_check_that_says_no_is_not_a_yes(screen, how, title, words):
    screen.answers["check"] = how
    _pick(screen, "check")
    said = screen.d.textbox.call_args.args
    assert said[0] == title and words in said[1] and "can switch" not in said[1]


def test_switch_asks_then_runs_in_a_unit_of_its_own(screen):
    _pick(screen, "switch")
    check, work = screen.ran
    assert "check" in check
    assert work[0] == "systemd-run" and "--wait" in work and "--pipe" in work and "--collect" in work
    assert f"--unit={screen.mod.TOOL_UNIT}" in work and work[-2:] == [ra.__file__, "apply"]
    ask = screen.d.yesno.call_args
    assert "node !0badf00d" in ask.args[1] and "data:" not in ask.args[1]
    assert ask.kwargs["default_no"] is True
    assert screen.d.textbox.call_args.args == ("Done", "node !0badf00d runs as meshtasticd")


def test_a_no_runs_nothing(screen):
    screen.d.yesno.return_value = False
    _pick(screen, "switch")
    assert len(screen.ran) == 1 and "check" in screen.ran[0]


@pytest.mark.parametrize("rc", [1, 2, 127])
def test_a_box_that_cannot_switch_is_not_asked(screen, rc):
    screen.answers["check"] = (rc, "Nothing changed: it already runs as meshtasticd")
    _pick(screen, "switch")
    screen.d.yesno.assert_not_called()
    assert len(screen.ran) == 1
    assert screen.d.textbox.call_args.args == ("Not switched", screen.answers["check"][1])


@pytest.mark.parametrize("how, title, words", [
    ((1, "FAILED: x"), "FAILED", "FAILED: x"), ((2, "Nothing changed: why"), "Nothing changed", "why"),
    ((0, ""), "UNKNOWN", "did not finish"), ((0, "node x: backing up"), "UNKNOWN", "did not finish"),
    ((1, "Traceback"), "UNKNOWN", "Traceback"), ((2, "No such file"), "UNKNOWN", "No such file"),
    ((1, "Failed to start transient service unit: already loaded"), "Not started", "already"),
    ((-9, ""), "UNKNOWN", "did not finish"), ((203, "exec"), "UNKNOWN", "did not finish"),
    (subprocess.TimeoutExpired("x", 1), "UNKNOWN", "still working"),
    (KeyboardInterrupt(), "UNKNOWN", "still working"),
    (OSError("no systemd-run"), "UNKNOWN", "could not be started")])
def test_only_exit_0_is_done(screen, how, title, words):
    screen.answers["apply"] = how
    _pick(screen, "switch")
    said = screen.d.textbox.call_args.args
    assert said[0] == title and words in said[1]


def _backup(tmp_path, stamp, whole=True):
    keep = tmp_path / f"meshtasticd-own-user-{stamp}"
    keep.mkdir()
    if whole:
        (keep / "record.json").write_text("{}")
    return keep


def test_put_back_offers_the_newest_first_and_hands_over_the_folder(screen, tmp_path):
    old, new = _backup(tmp_path, "20261225T100000-a"), _backup(tmp_path, "20261225T110000-b")
    _backup(tmp_path, "20261225T120000-c", whole=False)
    (tmp_path / "meshtasticd-before-x").mkdir()
    _pick(screen, "undo", "2")
    assert [t for _, t in screen.d.menu.call_args_list[1].args[2]] == [new.name, old.name, "Back"]
    assert screen.ran[0][0] == "systemd-run" and screen.ran[0][-2:] == ["undo", str(old)]
    assert old.name in screen.d.yesno.call_args.args[1]


def test_put_back_without_a_backup_or_a_yes_runs_nothing(screen, tmp_path):
    _pick(screen, "undo")
    assert "nothing to put back" in screen.d.msgbox.call_args.args[1]
    _backup(tmp_path, "20261225T100000-a")
    _pick(screen, "undo", "back")
    screen.d.yesno.return_value = False
    _pick(screen, "undo", "1")
    assert screen.ran == []


def test_it_sits_right_under_the_security_check():
    from handlers import get_all_handlers
    h, = [c for c in get_all_handlers() if c.__name__ == "RadioAccountHandler"]
    assert h.menu_section == "system" and h().menu_items()[0][0] == "radio_account"
    main = (REPO / "src" / "launcher_tui" / "main.py").read_text()
    assert '"security_check", "radio_account"' in main
