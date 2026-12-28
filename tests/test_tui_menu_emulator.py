"""The menu emulator must catch a broken menu, and its fence must hold."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts"))

import tui_menu_emulator as emu  # noqa: E402


def _in_fork(fn):
    pid, fd = emu._child(fn)
    with os.fdopen(fd, "rb") as f:
        raw = f.read()
    os.waitpid(pid, 0)
    return json.loads(raw)


@pytest.mark.parametrize("rules, hole", [
    (None, []),
    ("_SENDS", ["connect", "send", "sendmsg", "bind", "local socket", "look up a name"]),
    ("_CHANGES", ["remove a file", "remove by folder handle", "rename a file",
                  "change permissions", "cut a file", "make a link", "remove a tree",
                  "make a folder"]),
    ("_STARTS", ["fork", "posix_spawn"]),
])
def test_fence_holds_and_a_hole_is_noticed(tmp_path, monkeypatch, rules, hole):
    monkeypatch.setattr(emu, "REPO", tmp_path / "outside")
    (tmp_path / "outside").mkdir()
    (tmp_path / "scratch").mkdir()
    if rules == "_STARTS":       # emptying it would let exec replace the child
        monkeypatch.setattr(emu, rules, emu._STARTS - {"os.fork", "os.posix_spawn"})
    elif rules:
        monkeypatch.setattr(emu, rules, set())
    r = _in_fork(lambda: {"leaks": emu.prove_fence(str(tmp_path / "scratch"))})
    assert r == {"leaks": hole}


class _Registry:
    """One menu action whose behaviour the test supplies."""
    def __init__(self, act):
        self.act = act

    def dispatch(self, _section, _tag):
        self.act(self.ctx)
        return True


def _walk(act, tmp_path, script=(), rc=0):
    from launcher_ctx import make_ctx
    ctx, reg = make_ctx(), _Registry(act)
    reg.ctx = ctx
    return _in_fork(lambda: emu.run_path(reg, ctx, "s", "t", list(script), str(tmp_path), rc))


@pytest.fixture(autouse=True)
def _ctx_factory(monkeypatch):
    monkeypatch.syspath_prepend(str(_REPO / "src"))
    monkeypatch.syspath_prepend(str(_REPO / "src" / "launcher_tui"))

    def make_ctx():
        from handler_protocol import TUIContext
        return TUIContext(dialog=None)
    monkeypatch.setitem(sys.modules, "launcher_ctx", SimpleNamespace(make_ctx=make_ctx))


def _menu(ctx, rows=("a", "b")):
    return ctx.dialog.menu("M", "pick", [(r, r) for r in rows])


def test_a_good_menu_is_clean_and_every_row_is_queued(tmp_path):
    r = _walk(lambda ctx: _menu(ctx), tmp_path)
    assert emu.judge(r) == [] and r["end"] == "returned"
    assert [s[-1][1] for s in emu.next_scripts([], r["asked"], set())] == ["a", "b"]


def _crash(ctx):
    ctx.safe_call("X", lambda: {}["missing"])


def _polite(ctx):
    ctx.dialog.msgbox("Error", "Query failed: 'tuple' object has no attribute 'title'")


def _polite_index(ctx):
    try:
        [][1]
    except Exception as e:
        ctx.dialog.msgbox("Error", str(e))


def _polite_print(_ctx):
    try:
        {}["snr"]
    except Exception as e:
        print(f"Error: {e}")


def _forever(ctx):
    while True:
        _menu(ctx)


@pytest.mark.parametrize("act, says", [
    (_crash, "KeyError"),
    (_polite, "has no attribute"),
    (_polite_index, "IndexError"),
    (_polite_print, "KeyError"),
    (_forever, "no exit"),
    (lambda ctx: ctx.notify_unwired("b", "Here"), "No handler owns"),
    (lambda ctx: ctx.dialog.msgbox("T", None), "TypeError"),
    (lambda ctx: sys.exit(3), "SystemExit"),
])
def test_a_broken_menu_is_reported(tmp_path, act, says):
    assert says in " ".join(emu.judge(_walk(act, tmp_path)))


def test_commands_are_recorded_and_never_run(tmp_path):
    mark = tmp_path / "ran"

    def act(_ctx):
        p = subprocess.run(["touch", str(mark)], capture_output=True, text=True, timeout=5)
        assert (p.returncode, p.stdout) == (1, "")
    r = _walk(act, tmp_path, rc=1)
    assert emu.judge(r) == [] and not mark.exists()
    assert ["command", f"touch {mark}"] in r["effects"]


def test_a_refusal_by_the_fence_is_not_blamed_on_the_screen(tmp_path):
    r = _walk(lambda ctx: ctx.safe_call("X", lambda: open(_REPO / "never", "w")), tmp_path)
    assert emu.judge(r) == [] and r["effects"][0][0] == "write"
    assert not (_REPO / "never").exists()


def test_a_live_screen_is_left_with_ctrl_c(tmp_path):
    import time

    def act(_ctx):
        while True:
            time.sleep(1)
    assert _walk(act, tmp_path)["end"] == "ctrl-c"


def test_a_long_wait_runs_to_its_end_at_once(tmp_path):
    import threading
    import time

    def act(ctx):
        t0 = time.monotonic()
        while time.monotonic() - t0 < 30:
            time.sleep(1)
        threading.Event().wait(600)
        ctx.dialog.msgbox("Done", "after the wait")
        {}["the end was reached"]
    r = _walk(act, tmp_path)
    assert "the end was reached" in " ".join(emu.judge(r))


def test_a_path_cut_short_is_neither_clean_nor_failed(tmp_path, monkeypatch, capsys):
    import signal
    monkeypatch.setattr(emu, "CTRL_C_AFTER_S", 1.0)
    r = _walk(lambda _ctx: (os.kill, signal.raise_signal(signal.SIGINT)), tmp_path)
    assert r["end"].startswith("cut short")
    r.update(section="s", tag="t", script=[], seconds=1)
    args = SimpleNamespace(json=None, effects=False, commands="ok", box="empty", only="s")
    assert emu.report([r], 0, [("s", "t")], [], args, 1) == 2
    assert "0 came back clean" in capsys.readouterr().out


def test_an_answer_is_never_given_to_another_screen(tmp_path):
    r = _walk(lambda ctx: _menu(ctx), tmp_path, script=[["elsewhere:1 Other", "a"]])
    assert r["end"].startswith("diverged") and emu.judge(r) == []


@pytest.mark.parametrize("message, optional", [
    ("No module named 'some_library'", True),
    ("No module named 'some_library.part'", True),
    ("No module named 'utils.gone'", False),
    ("No module named 'handlers.gone'", False),
    ("No module named 'service_check'", False),
    ("No module named 'rns_bridge'", False),
    ("cannot import name 'x' from 'utils.paths'", False),
])
def test_only_a_missing_outside_library_is_excused(message, optional):
    r = {"end": "returned", "unwired": [], "bug_text": [],
         "swallowed": [], "errors": [["ImportError", message, "x:1", False]]}
    assert (emu.judge(r) == []) is optional


# ---------------------------------------------------------------- the gate

_SECTIONS = ("about", "configuration", "dashboard", "extensions", "fleet", "main",
             "maps_viz", "mesh_networks", "meshtasticd", "rf_sdr", "rns", "system")


def test_every_section_is_in_the_gate():
    r = subprocess.run([sys.executable, str(_REPO / "scripts" / "tui_leaf_walk.py"), "--list"],
                       capture_output=True, text=True, timeout=30)
    import re
    found = set(re.findall(r"^  (\w+)/\S", r.stdout, re.M))
    assert found == set(_SECTIONS)


@pytest.mark.skipif(os.geteuid() == 0, reason="the emulator refuses to run as root")
@pytest.mark.timeout(300)      # CI caps a test at 30 s; one section can take 50
@pytest.mark.parametrize("box", ["empty", "lived-in"])
@pytest.mark.parametrize("section", _SECTIONS)
def test_every_menu_item_comes_back_clean(section, box):
    r = subprocess.run([sys.executable, str(_REPO / "scripts" / "tui_menu_emulator.py"),
                        "--only", section, "--budget", "200", "--box", box],
                       capture_output=True, text=True, timeout=280)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1500:]
