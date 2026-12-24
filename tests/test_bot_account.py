"""The mesh bot gets its own account, and keeps its radio (SEC-3, 12-24)."""
import configparser
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "src" / "launcher_tui")]

from handlers import extensions as ext  # noqa: E402
from utils import bot_account as ba  # noqa: E402

# The shape of the fork's modules/settings.py (meshforge branch, 3db5cef).
SETTINGS = """\
if config.sections() == []:
    config['interface'] = {'type': 'serial', 'port': "/dev/ttyACM0"}
    config['general'] = {'motd': MOTD}
    config.write(open(config_file, 'w'))

if 'sentry' not in config:
    config['sentry'] = {'SentryEnabled': 'False', 'SentryRadius': '100'}
    config.write(open(config_file, 'w'))

if 'location' not in config:
    config['location'] = {'enabled': 'True', 'lat': '48.50',}
    config.write(open(config_file, 'w'))

if 'location' not in config:
    config['location'] = {'locations_db': 'data/locations.db'}
    config.write(open(config_file, 'w'))
"""
FULL = "[general]\nmotd = hi\n[sentry]\nSentryEnabled = True\n[location]\nlat = 1\n"


def _config(folder, text):
    p = folder / "config.ini"
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake box: a bot folder, a unit dir, and a record of every command."""
    bot, units = tmp_path / "bot", tmp_path / "units"
    (bot / "modules").mkdir(parents=True)
    (bot / "modules" / "settings.py").write_text(SETTINGS)
    (bot / "launch.sh").write_text("#!/bin/bash\n")
    units.mkdir()
    ran = []
    monkeypatch.setattr(ba, "_run", lambda cmd, timeout=60: ran.append(cmd))
    monkeypatch.setattr(ba, "_group_exists", lambda g: True)
    monkeypatch.setattr(ba, "_config_owner", lambda c, operator: operator)

    def nobody(name):
        raise KeyError(name)
    monkeypatch.setattr(ba.pwd, "getpwnam", nobody)
    b = SimpleNamespace(bot=bot, units=units, ran=ran)
    b.apply = lambda: ba.apply(str(bot), "mesh_bot", "ham", str(units))
    b.dropin = ba.dropin_path("mesh_bot", str(units))
    return b


# ------------------------------------------------------------------ radios

@pytest.mark.parametrize("text, groups", [
    ("[interface]\ntype = tcp\nhostname = localhost\n", []),
    ("[interface]\ntype = serial\n", ["dialout"]),
    ("[interface]\ntype = BLE\n", ["bluetooth"]),
    ("[interface]\nport = /dev/ttyACM0\n", ["dialout"]),       # bot default
    ("[interface]\ntype = tcp\n[interface2]\nenabled = False\ntype = serial\n", []),
    ("[interface]\ntype = tcp\n[interface2]\nenabled = True\ntype = serial\n",
     ["dialout"]),
    ("[interface]\ntype = tcp\n[general]\nmotd = 100% mesh\n", []),
])
def test_the_radio_decides_the_groups(tmp_path, monkeypatch, text, groups):
    monkeypatch.setattr(ba, "_group_exists", lambda g: True)
    assert ba.radio_groups(_config(tmp_path, text)) == groups


def test_an_unreadable_config_is_an_error_never_no_groups(tmp_path):
    with pytest.raises(ba.BotAccountError):
        ba.radio_groups(tmp_path / "config.ini")
    with pytest.raises(ba.BotAccountError):
        ba.radio_groups(_config(tmp_path, "not an ini file"))


def test_a_missing_group_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "_group_exists", lambda g: False)
    with pytest.raises(ba.BotAccountError, match="dialout"):
        ba.radio_groups(_config(tmp_path, "[interface]\ntype = serial\n"))


def test_dropin_locks_the_bot_down_and_leaves_its_two_folders():
    text = ba.dropin_text("/opt/bot", ["dialout"])
    for line in ("User=meshbot", "Group=meshbot", "NoNewPrivileges=yes",
                 "ProtectSystem=strict", "ProtectHome=yes",
                 "ReadWritePaths=/opt/bot/data /opt/bot/logs",
                 "SupplementaryGroups=dialout"):
        assert line in text.splitlines()
    assert "SupplementaryGroups" not in ba.dropin_text("/opt/bot", [])


# ---------------------------------------------- the config the bot can't fix

def test_missing_sections_are_added_with_the_bots_own_defaults(box):
    p = _config(box.bot, "# my note\n[interface]\ntype = tcp\n[general]\n"
                         "[sentry]\nSentryEnabled = True\n")
    assert ba.fill_config(str(box.bot)) == ["location"]
    text = p.read_text()
    assert text.startswith("# my note\n[interface]\ntype = tcp\n[general]\n")
    cfg = configparser.ConfigParser()
    cfg.read_string(text)
    assert cfg["location"]["lat"] == "48.50"          # the first default wins
    assert cfg["sentry"]["SentryEnabled"] == "True"   # the operator's stays
    assert ba.fill_config(str(box.bot)) == []         # and only once


def test_no_config_starts_from_the_template(box):
    (box.bot / "config.template").write_text("[interface]\ntype = tcp\n" + FULL)
    assert "config.template" in ba.fill_config(str(box.bot), create=True)[0]
    assert (box.bot / "config.ini").read_text().startswith("[interface]")


def test_a_section_with_no_readable_default_is_named(box):
    (box.bot / "modules" / "settings.py").write_text(
        "if 'newthing' not in config:\n    config['newthing'] = build()\n")
    _config(box.bot, "[interface]\ntype = tcp\n[general]\nmotd = hi\n")
    with pytest.raises(ba.BotAccountError, match="newthing"):
        ba.fill_config(str(box.bot))


def test_a_linked_config_is_refused(box, tmp_path):
    real = tmp_path / "elsewhere.ini"
    real.write_text("[interface]\n")
    (box.bot / "config.ini").symlink_to(real)
    with pytest.raises(ba.BotAccountError, match="link"):
        box.apply()
    assert box.ran == []


@pytest.mark.skipif(not Path("/opt/meshing-around/modules/settings.py").exists(),
                    reason="no bot installed here")
def test_the_installed_bots_own_sections_are_understood(box):
    real = Path("/opt/meshing-around/modules/settings.py").read_text()
    (box.bot / "modules" / "settings.py").write_text(real)
    _config(box.bot, "[interface]\ntype = tcp\n[general]\nmotd = hi\n")
    added = ba.fill_config(str(box.bot))
    assert {"sentry", "bbs", "games", "messagingSettings"} <= set(added)


# ------------------------------------------------------------- the account

def test_apply_sets_who_owns_what(box):
    _config(box.bot, "[interface]\ntype = serial\n" + FULL)
    box.apply()
    assert box.ran[0][0] == "useradd" and "/usr/sbin/nologin" in box.ran[0]
    assert ["chown", "-hR", "meshbot:meshbot", f"{box.bot}/data"] in box.ran
    assert ["chown", "-hR", "meshbot:meshbot", f"{box.bot}/logs"] in box.ran
    assert ["chown", "-h", "ham:meshbot", f"{box.bot}/config.ini"] in box.ran
    assert ["chmod", "640", f"{box.bot}/config.ini"] in box.ran
    code = next(c for c in box.ran if c[:3] == ["chown", "-hR", "root:root"])
    assert f"{box.bot}/launch.sh" in code and f"{box.bot}/modules" in code
    assert next(c for c in box.ran if c[:3] == ["chmod", "-R", "go-w"])
    # ReadWritePaths on a missing folder stops the unit from starting at all.
    assert (box.bot / "data").is_dir() and (box.bot / "logs").is_dir()
    assert "SupplementaryGroups=dialout" in box.dropin.read_text()


def test_a_live_bots_folders_never_pass_through_root(box):
    """Update runs this while the bot is writing."""
    _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    for d in ("data", "logs"):
        (box.bot / d).mkdir()
    ba.set_ownership(str(box.bot), "ham")
    for cmd in box.ran:
        if "root:root" in cmd or "go-w" in cmd:
            assert not {f"{box.bot}/{n}" for n in
                        ("data", "logs", "config.ini")} & set(cmd)
            assert not ("-hR" in cmd or "-R" in cmd) or str(box.bot) not in cmd


def test_a_refusal_changes_nothing(box):
    with pytest.raises(ba.BotAccountError):           # no config, no template
        box.apply()
    assert box.ran == [] and not list(box.units.iterdir())


def test_a_failure_half_way_is_put_back_exactly(box, monkeypatch):
    p = _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    p.chmod(0o600)

    def run(cmd, timeout=60):
        box.ran.append(cmd)
        if cmd[:2] == ["systemctl", "daemon-reload"] and box.ran.count(cmd) == 1:
            raise ba.BotAccountError("daemon-reload failed")
        if cmd[0] == "chmod" and cmd[1] == "640":
            os.chmod(cmd[2], 0o640)
    monkeypatch.setattr(ba, "_run", run)
    with pytest.raises(ba.BotAccountError, match="daemon-reload"):
        box.apply()
    me = f"{os.getuid()}:{os.getgid()}"
    assert not box.dropin.exists()
    assert ["chown", me, "--", str(box.bot)] in box.ran
    assert ["chown", "-hR", me, "--", f"{box.bot}/launch.sh"] in box.ran
    assert p.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("shell, sudoers, ok", [
    ("/usr/sbin/nologin", [], True),
    ("/bin/bash", [], False), ("", [], False),          # "" = /bin/sh
    ("/usr/sbin/nologin", ["meshbot"], False),
])
def test_an_existing_account_must_be_what_we_say_it_is(
        monkeypatch, shell, sudoers, ok):
    monkeypatch.setattr(ba.pwd, "getpwnam", lambda n: SimpleNamespace(
        pw_shell=shell, pw_uid=1001))
    monkeypatch.setattr(ba.grp, "getgrnam",
                        lambda n: SimpleNamespace(gr_mem=sudoers))
    monkeypatch.setattr(ba, "_run", lambda *a, **k: pytest.fail("ran"))
    if ok:
        ba.ensure_account("/opt/bot")
    else:
        with pytest.raises(ba.BotAccountError, match="meshbot"):
            ba.ensure_account("/opt/bot")


def test_changing_the_radio_type_changes_the_groups(box):
    _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    ref = lambda: ba.refresh(str(box.bot), "mesh_bot", str(box.units))  # noqa: E731
    assert ref() is False
    assert not list(box.units.iterdir())          # never moved: left alone
    box.apply()
    assert ref() is False
    _config(box.bot, "[interface]\ntype = serial\n" + FULL)
    assert ref() is True
    assert "dialout" in box.dropin.read_text()


def test_a_hand_edit_that_locks_the_bot_out_is_named(box, monkeypatch):
    p = _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    ask = lambda: ba.problem(str(box.bot), "mesh_bot", str(box.units))  # noqa: E731
    assert ask() is None                               # never moved
    box.apply()
    monkeypatch.setattr(ba.grp, "getgrnam",
                        lambda n: SimpleNamespace(gr_gid=os.getgid()))
    p.chmod(0o640)
    assert ask() is None
    _config(box.bot, "[interface]\ntype = serial\n" + FULL)
    assert "radio type" in ask()
    p.chmod(0o600)                                     # an editor replaced it
    assert "cannot read config.ini" in ask()


@pytest.mark.parametrize("out, rc, dropin, want", [
    ("LoadState=loaded\nUser=meshbot\n", 0, True, ("meshbot", True)),
    ("LoadState=loaded\nUser=meshbot\n", 0, False, ("meshbot", False)),
    ("LoadState=loaded\nUser=ham\n", 0, False, ("ham", False)),
    ("LoadState=loaded\nUser=\n", 0, False, ("root", False)),
    ("LoadState=not-found\nUser=\n", 0, False, (None, None)),
    ("", 1, True, (None, None)),
])
def test_runs_as(monkeypatch, tmp_path, out, rc, dropin, want):
    if dropin:
        path = ba.dropin_path("mesh_bot", str(tmp_path))
        path.parent.mkdir()
        path.write_text("x")
    monkeypatch.setattr(ba.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=out, stderr="", returncode=rc))
    assert ba.runs_as("mesh_bot", str(tmp_path)) == want


# ------------------------------------------------------------ the TUI

class _Dialog:
    def __init__(self):
        self.said, self.menus, self.picks = [], [], []

    def msgbox(self, title, text, **_k):
        self.said.append(f"{title}: {text}")

    def yesno(self, title, text, **_k):
        self.said.append(f"{title}? {text}")
        return True

    def infobox(self, *_a, **_k):
        pass

    def menu(self, title, subtitle, choices, **_k):
        self.menus.append((subtitle, [t for t, _d in choices]))
        return self.picks.pop(0) if self.picks else None


@pytest.fixture
def tui(tmp_path, monkeypatch):
    h = ext.ExtensionsHandler()
    h.ctx = SimpleNamespace(dialog=_Dialog())
    tmpl = tmp_path / "mesh_bot.service"
    tmpl.write_text("[Service]\nUser=__USER__\nWorkingDirectory=__BOT_DIR__\n")
    h.units, h.bot = tmp_path / "units", tmp_path / "bot"
    h.units.mkdir()
    h.bot.mkdir()
    monkeypatch.setattr(h, "_MA_SERVICE_TEMPLATE", str(tmpl))
    monkeypatch.setattr(h, "_MA_UPSTREAM_DIR", str(h.bot))
    monkeypatch.setattr(h, "_MA_EXT_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(h, "_MA_UNIT_DIR", str(h.units))
    monkeypatch.setattr(ext.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "ham")
    h.calls, h.applied, h.restored = [], [], []
    h.before = ba.Before({}, None, None)

    def run(cmd, **_k):
        h.calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ext.subprocess, "run", run)
    monkeypatch.setattr(ba, "apply",
                        lambda *a: h.applied.append(a) or h.before)
    monkeypatch.setattr(ba, "restore", lambda *a: h.restored.append(a))
    monkeypatch.setattr(ba, "runs_as", lambda *a: ("ham", False))
    monkeypatch.setattr(h, "_ma_user_exists", lambda u: u == "ham")
    monkeypatch.setattr(h, "_ma_is_running", lambda: True)
    monkeypatch.setattr(h, "_ma_settled_running", lambda: True)
    h.unit = h.units / "mesh_bot.service"
    h.verbs = lambda: [c[1] for c in h.calls if c[0] == "systemctl"]
    h.told = lambda text: any(text in s for s in h.ctx.dialog.said)
    return h


def test_a_new_install_never_runs_as_the_operator(tui):
    tui._ma_install_service(interactive=False)
    unit = tui.unit.read_text()
    assert "User=meshbot" in unit and "ham" not in unit
    assert tui.applied == [(str(tui.bot), "mesh_bot", "ham", str(tui.units))]


def test_a_failed_setup_starts_nothing_and_says_so(tui, monkeypatch):
    def boom(*_a):
        raise ba.BotAccountError("useradd failed: disk full")
    monkeypatch.setattr(ba, "apply", boom)
    tui._ma_install_service(interactive=False)
    assert not {"enable", "start"} & set(tui.verbs())
    assert not tui.unit.exists() and tui.told("disk full")


def test_fixing_an_old_install_does_not_move_it_unasked(tui):
    tui.unit.write_text("[Service]\nUser=ham\n")
    tui._ma_install_service()
    assert tui.applied == [] and "User=ham" in tui.unit.read_text()
    assert tui.told("Secure the Bot")


@pytest.mark.parametrize("state", [("meshbot", True), ("gone", False)])
def test_fixing_a_moved_or_orphaned_install_uses_the_own_account(
        tui, monkeypatch, state):
    tui.unit.write_text("[Service]\nUser=x\n")
    monkeypatch.setattr(ba, "runs_as", lambda *a: state)
    tui._ma_install_service()
    assert tui.applied and "User=meshbot" in tui.unit.read_text()



def test_the_menu_shows_the_account_and_offers_the_move(tui, monkeypatch):
    tui.unit.write_text("[Service]\nUser=ham\n")
    moved = []
    monkeypatch.setattr(tui, "_ma_own_account", lambda: moved.append(1))
    tui.ctx.dialog.picks = ["own"]
    tui._meshing_around_menu()
    subtitle, tags = tui.ctx.dialog.menus[0]
    assert "runs as ham" in subtitle and "own" in tags and moved == [1]
    monkeypatch.setattr(ba, "runs_as", lambda *a: ("meshbot", True))
    tui._meshing_around_menu()
    assert "own" not in tui.ctx.dialog.menus[-1][1]
    monkeypatch.setattr(ba, "runs_as", lambda *a: (None, None))
    tui._meshing_around_menu()
    assert "UNKNOWN" in tui.ctx.dialog.menus[-1][0]


def test_moving_a_running_bot_stops_it_first_and_starts_it_after(tui):
    tui.unit.write_text("[Service]\nUser=ham\n")
    tui._ma_own_account()
    assert tui.verbs() == ["stop", "start"] and tui.applied
    # The unit file itself is the user's; only the drop-in is ours.
    assert tui.unit.read_text() == "[Service]\nUser=ham\n"


def test_moving_a_stopped_bot_leaves_it_stopped(tui, monkeypatch):
    monkeypatch.setattr(tui, "_ma_is_running", lambda: False)
    tui._ma_own_account()
    assert tui.applied and "start" not in tui.verbs()
    assert tui.told("not running")


def test_a_bot_that_does_not_come_back_is_put_back(tui, monkeypatch):
    monkeypatch.setattr(tui, "_ma_settled_running", lambda: False)
    tui._ma_own_account()
    assert tui.restored == [(tui.before, str(tui.bot), "mesh_bot",
                             str(tui.units))]
    assert tui.verbs() == ["stop", "start", "stop", "start"]
    assert tui.told("old setup is in place")


def test_a_refused_move_restores_nothing_and_starts_the_bot_again(
        tui, monkeypatch):
    def boom(*_a):
        raise ba.BotAccountError("cannot read config.ini")
    monkeypatch.setattr(ba, "apply", boom)
    tui._ma_own_account()
    assert tui.restored == [] and tui.verbs() == ["stop", "start"]
    assert tui.told("cannot read config.ini")


def test_a_failed_undo_is_said(tui, monkeypatch):
    monkeypatch.setattr(tui, "_ma_settled_running", lambda: False)

    def boom(*_a):
        raise ba.BotAccountError("disk full")
    monkeypatch.setattr(ba, "restore", boom)
    tui._ma_own_account()
    assert tui.told("ALSO failed") and not tui.told("in place")


def test_viewer_mode_refuses_before_touching_anything(tui, monkeypatch):
    monkeypatch.setattr(ext.os, "geteuid", lambda: 1000)
    tui._ma_own_account()
    assert tui.calls == [] and tui.applied == []


@pytest.mark.parametrize("first, second, up", [
    ("ActiveState=active\nNRestarts=3\nMainPID=7\n",) * 2 + (True,),
    ("ActiveState=active\nNRestarts=0\nMainPID=7\n",
     "ActiveState=active\nNRestarts=1\nMainPID=9\n", False),
    ("ActiveState=active\nNRestarts=0\nMainPID=7\n",
     "ActiveState=activating\nNRestarts=0\nMainPID=0\n", False),
    ("", "", False),
])
def test_settled_means_the_same_process_15_s_later(
        monkeypatch, first, second, up):
    h, out = ext.ExtensionsHandler(), [first, second]
    monkeypatch.setattr(ext.threading, "Event",
                        lambda: SimpleNamespace(wait=lambda s: None))
    monkeypatch.setattr(ext.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=out.pop(0), returncode=0, stderr=""))
    assert h._ma_settled_running() is up


def test_save_start_and_restart_match_the_radio(tui, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ba, "refresh", lambda *a: seen.append(a))
    monkeypatch.setattr(tui, "_ma_is_running", lambda: False)
    tui._ma_save_config(configparser.ConfigParser(), tmp_path / "config.ini")
    for verb in ("start", "restart", "stop"):
        tui._ma_service_action(verb)
    assert seen == [(str(tui.bot), "mesh_bot", str(tui.units))] * 3


def test_update_gives_new_files_back_and_fills_the_config(tui, monkeypatch):
    seen = []
    monkeypatch.setattr(ba, "set_ownership", lambda *a: seen.append("own"))
    monkeypatch.setattr(ba, "refresh", lambda *a: seen.append("refresh"))
    monkeypatch.setattr(tui, "_ma_is_running", lambda: False)
    tui._ma_update()
    assert seen == []                                  # never moved
    path = ba.dropin_path("mesh_bot", str(tui.units))
    path.parent.mkdir()
    path.write_text("x")
    tui._ma_update()
    assert seen == ["own", "refresh"]


def test_other_comments_in_the_drop_in_are_not_a_radio_problem(box, monkeypatch):
    """The first box was moved by hand; its drop-in has its own comments."""
    _config(box.bot, "[interface]\ntype = tcp\n" + FULL).chmod(0o640)
    monkeypatch.setattr(ba.grp, "getgrnam",
                        lambda n: SimpleNamespace(gr_gid=os.getgid()))
    box.dropin.parent.mkdir()
    box.dropin.write_text("# by hand\n[Service]\nUser=meshbot\n")
    assert ba.problem(str(box.bot), "mesh_bot", str(box.units)) is None


# ------------------------------------------------- second review, 12-24

@pytest.mark.parametrize("unit, dropin, moves, runs", [
    ("[Service]\nUser=ham\nbroken", False, False, "User=ham"),
    ("[Service]\nUser=ham\nbroken", True, True, "User=meshbot"),
])
def test_a_unit_systemd_cannot_load_is_repaired_from_its_file(
        tui, monkeypatch, unit, dropin, moves, runs):
    tui.unit.write_text(unit)
    if dropin:
        path = ba.dropin_path("mesh_bot", str(tui.units))
        path.parent.mkdir()
        path.write_text("x")
    monkeypatch.setattr(ba, "runs_as", lambda *a: (None, None))
    tui._ma_install_service()
    assert bool(tui.applied) is moves and runs in tui.unit.read_text()


def test_fixing_upstreams_own_meshbot_does_not_move_it(tui, monkeypatch):
    tui.unit.write_text("[Service]\nUser=meshbot\n")
    monkeypatch.setattr(ba, "runs_as", lambda *a: ("meshbot", False))
    monkeypatch.setattr(tui, "_ma_user_exists", lambda u: True)
    tui._ma_install_service()
    assert tui.applied == [] and tui.told("Secure the Bot")


def test_a_fresh_install_over_a_leftover_unit_gets_its_own_account(tui):
    tui.unit.write_text("[Service]\nUser=ham\n")
    assert tui._ma_install_service(interactive=False, fresh=True) is True
    assert tui.applied and "User=meshbot" in tui.unit.read_text()


def test_a_refused_service_is_not_followed_by_installed(tui, monkeypatch):
    monkeypatch.setattr(tui, "_ma_install_service",
                        lambda interactive, fresh: False)
    tui._ma_install()
    assert not any(s.startswith("Installed:") for s in tui.ctx.dialog.said)



def test_a_config_without_an_interface_is_refused(box):
    p = _config(box.bot, FULL)
    with pytest.raises(ba.BotAccountError, match="interface"):
        ba.fill_config(str(box.bot))
    assert p.read_text() == FULL


def test_bot_code_we_cannot_read_is_not_nothing_missing(box):
    (box.bot / "modules" / "settings.py").write_text(
        SETTINGS.replace("if 'sentry' not", 'if "sentry" not'))
    _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    with pytest.raises(ba.BotAccountError, match="does not understand"):
        ba.fill_config(str(box.bot))


def test_a_linked_data_folder_is_refused(box, tmp_path):
    _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    (tmp_path / "far").mkdir()
    (box.bot / "data").symlink_to(tmp_path / "far")
    with pytest.raises(ba.BotAccountError, match="link"):
        box.apply()
    assert box.ran == []


def test_added_config_sections_are_named(tui):
    tui.before = tui.before._replace(added=("sentry", "bbs"))
    tui._ma_own_account()
    assert tui.told("sentry, bbs")


# -------------------------------------------------- third review, 12-24

@pytest.mark.parametrize("text", ["", " \n\n"])
def test_a_blank_config_starts_from_the_template_and_says_so(box, text):
    (box.bot / "config.template").write_text("[interface]\ntype = tcp\n" + FULL)
    p = _config(box.bot, text)
    assert "config.template" in box.apply().added[0]
    assert "[interface]" in p.read_text()


@pytest.mark.parametrize("text", ["# my notes\n", "[DEFAULT]\nport = COM3\n"])
def test_a_config_with_the_operators_words_is_never_replaced(box, text):
    (box.bot / "config.template").write_text("[interface]\ntype = tcp\n" + FULL)
    p = _config(box.bot, text)
    with pytest.raises(ba.BotAccountError, match="interface"):
        box.apply()
    assert p.read_text() == text and box.ran == []


def test_a_start_never_swaps_in_the_templates_radio(box):
    p = _config(box.bot, "[interface]\ntype = tcp\n" + FULL)
    box.apply()
    (box.bot / "config.template").write_text("[interface]\ntype = serial\n" + FULL)
    p.write_text("")                          # a save that died half way
    with pytest.raises(ba.BotAccountError):
        ba.refresh(str(box.bot), "mesh_bot", str(box.units))
    assert p.read_text() == "" and "dialout" not in box.dropin.read_text()
    p.unlink()
    with pytest.raises(ba.BotAccountError):
        ba.refresh(str(box.bot), "mesh_bot", str(box.units))
    assert not p.exists()


@pytest.mark.parametrize("error", [
    ext.subprocess.CalledProcessError(1, "systemctl"),
    ext.subprocess.TimeoutExpired("systemctl", 10)])
def test_a_failed_service_step_is_not_success(tui, monkeypatch, error):
    def run(cmd, **_k):
        raise error
    monkeypatch.setattr(ext.subprocess, "run", run)
    assert tui._ma_install_service(interactive=False, fresh=True) is False


def test_the_menu_looks_where_the_service_is_written(tui):
    """The worker caught this: the menu read a fixed path, so its tests
    passed only on a box that happens to have a bot."""
    tui._meshing_around_menu()
    subtitle, tags = tui.ctx.dialog.menus[0]
    assert "service not configured" in subtitle and "svc_install" in tags
