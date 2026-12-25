"""ONE in-app apt install path (deferred task apt-install-copies-consolidate).

`utils.apt_packages.apt_install` (10-30) carries the fixes a fresh box needs:
a 600 s budget (a timeout SIGKILLs sudo mid-dpkg and leaves the lock held),
sudo only when not root, and ONE `apt-get update` + retry on "Unable to locate
package" (a fresh image's empty index). Seven older copies kept their own
60-300 s timeouts and no retry — pipx's 60 s one could kill dpkg mid-unpack.
honest_failure_modes #5: a fixed mechanism with copies drifts.

These tests drive the call sites (behaviour) and keep a structural guard so a
NEW copy fails here instead of drifting again.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SRC / "launcher_tui"))
sys.path.insert(0, os.path.dirname(__file__))

from utils import apt_packages  # noqa: E402


# --- the shared installer takes the multi-package installs it now owns ----

def test_several_packages_install_in_one_apt_call(monkeypatch):
    seen = []
    def run(argv, **k):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, _ = apt_packages.apt_install("mosquitto", "mosquitto-clients")
    assert ok is True
    assert len(seen) == 1
    assert seen[0][seen[0].index("apt-get"):][:3] == ["apt-get", "install", "-y"]
    assert seen[0][-2:] == ["mosquitto", "mosquitto-clients"]


def test_no_package_is_a_programming_error():
    with pytest.raises(ValueError):
        apt_packages.apt_install()


def test_every_name_is_validated_not_just_the_first():
    with pytest.raises(ValueError):
        apt_packages.apt_install("mosquitto", "-y")


def test_unable_to_locate_retry_keeps_every_package(monkeypatch):
    calls = []
    def run(argv, **k):
        calls.append(argv)
        if argv[-1] == "update":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        n = sum(1 for c in calls if "install" in c)
        rc, err = (100, "E: Unable to locate package whiptail") if n == 1 else (0, "")
        return SimpleNamespace(returncode=rc, stdout="", stderr=err)
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, _ = apt_packages.apt_install("whiptail", "dialog")
    assert ok is True
    assert calls[-1][-2:] == ["whiptail", "dialog"] and "install" in calls[-1]


# --- call sites delegate (behaviour) ---------------------------------------

def _no_raw_apt(argv, **k):
    if "apt-get" in list(argv):
        raise AssertionError(f"raw apt-get ran beside the shared installer: {argv}")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_mosquitto_install_goes_through_the_shared_installer():
    from handler_test_utils import make_handler_context
    from handlers.service_menu import ServiceMenuHandler
    h = ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = MagicMock()
    fake = MagicMock(return_value=(True, "ok"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("subprocess.run", _no_raw_apt), \
         patch("handlers.service_menu.clear_screen"):
        assert h._install_mosquitto() is True
    fake.assert_called_once_with("mosquitto", "mosquitto-clients")


def test_mosquitto_install_failure_is_false_and_says_why(capsys):
    from handler_test_utils import make_handler_context
    from handlers.service_menu import ServiceMenuHandler
    h = ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = MagicMock()
    fake = MagicMock(return_value=(False, "E: dpkg was interrupted"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("subprocess.run", _no_raw_apt), \
         patch("handlers.service_menu.clear_screen"):
        assert h._install_mosquitto() is False
    assert "dpkg was interrupted" in capsys.readouterr().out


def test_pipx_bootstrap_goes_through_the_shared_installer():
    from handler_test_utils import make_handler_context
    from handlers.radio_menu import RadioMenuHandler
    h = RadioMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = MagicMock()
    fake = MagicMock(return_value=(False, "E: Could not get lock"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("handlers.radio_menu.shutil.which", return_value=None), \
         patch("subprocess.run", _no_raw_apt), \
         patch("handlers.radio_menu.clear_screen"):
        h._install_meshtastic_cli()
    fake.assert_called_once_with("pipx")


def test_pip_bootstrap_apt_step_goes_through_the_shared_installer():
    from utils import pip_install
    fake = MagicMock(return_value=(True, ""))
    with patch("utils.apt_packages.apt_install", fake), \
         patch.object(pip_install, "_pip_works", return_value=None), \
         patch("subprocess.run", _no_raw_apt), \
         patch.object(pip_install.os, "geteuid", return_value=0), \
         patch.object(pip_install.shutil, "which", return_value="/usr/bin/apt-get"):
        pip_install.ensure_pip("python3")
    fake.assert_called_once()
    assert fake.call_args.args == ("python3-pip",)
    assert fake.call_args.kwargs.get("timeout", apt_packages.DEFAULT_TIMEOUT_S) >= 600


def test_orchestrator_routes_an_apt_install_command_through_the_shared_installer():
    from core import orchestrator as orch_mod
    o = orch_mod.ServiceOrchestrator.__new__(orch_mod.ServiceOrchestrator)
    o.SERVICES = {"mosquitto": orch_mod.ServiceConfig(
        name="mosquitto", systemd_name="mosquitto", required=True,
        install_command=["apt-get", "install", "-y", "mosquitto"])}
    o.is_installed = lambda name: False
    fake = MagicMock(return_value=(False, "E: nope"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("subprocess.run", _no_raw_apt):
        assert o.install_missing() is False
    fake.assert_called_once_with("mosquitto")


def test_broker_menu_install_goes_through_the_shared_installer():
    from handler_test_utils import make_handler_context
    from handlers.broker import BrokerHandler
    h = BrokerHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    h.ctx.dialog.yesno.return_value = True
    fake = MagicMock(return_value=(False, "E: Sub-process /usr/bin/dpkg returned an error code (1)"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("handlers.broker.os.geteuid", return_value=0), \
         patch("subprocess.run", _no_raw_apt):
        h._install_mosquitto()
    fake.assert_called_once_with("mosquitto", "mosquitto-clients")
    title, text = h.ctx.dialog.msgbox.call_args.args[:2]
    assert title == "Install Failed" and "dpkg returned an error" in text


def test_orchestrator_unpassable_install_command_is_said_not_a_crash():
    from core import orchestrator as orch_mod
    o = orch_mod.ServiceOrchestrator.__new__(orch_mod.ServiceOrchestrator)
    o.SERVICES = {"m": orch_mod.ServiceConfig(
        name="m", systemd_name="m", required=True,
        install_command=["apt-get", "install", "-y", "pkg:arm64"])}
    o.is_installed = lambda name: False
    with patch("subprocess.run", _no_raw_apt):
        assert o.install_missing() is False


def test_no_dialog_bootstrap_offers_the_install_to_a_non_root_operator(capsys):
    import main as tui_main
    launcher = tui_main.MeshForgeLauncher.__new__(tui_main.MeshForgeLauncher)
    fake = MagicMock(return_value=(False, "sudo: a password is required"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch.object(tui_main.sys.stdin, "isatty", return_value=True), \
         patch.object(tui_main.shutil, "which", return_value="/usr/bin/apt-get"), \
         patch.object(tui_main.os, "geteuid", return_value=1000), \
         patch("builtins.input", return_value="y"):
        assert launcher._run_basic_launcher() is False
    fake.assert_called_once_with("whiptail", "dialog")
    out = capsys.readouterr().out
    assert "a password is required" in out and "Re-run with sudo" not in out


def _make(handler_cls):
    from handler_test_utils import make_handler_context
    h = handler_cls()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = MagicMock()
    return h


def _repo_add_apt(update_rc):
    """subprocess fake for the meshtasticd repo-add steps: nothing real runs."""
    calls = []
    def run(argv, **k):
        argv = list(argv)
        calls.append(argv)
        if "apt-get" in argv and "install" in argv:
            raise AssertionError(f"raw apt-get install beside the shared installer: {argv}")
        if argv[:1] == ["which"] or argv[:1] == ["curl"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if argv[-1:] == ["update"]:
            return SimpleNamespace(returncode=update_rc, stdout="",
                                   stderr="E: The repository is not signed." if update_rc else "")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return calls, run


@pytest.mark.parametrize("update_rc", [0, 100])
def test_native_meshtasticd_install_goes_through_the_shared_installer(update_rc):
    from handlers.service_menu import ServiceMenuHandler
    h = _make(ServiceMenuHandler)
    h.ctx.dialog = MagicMock()
    fake = MagicMock(return_value=(False, "E: Unable to locate package meshtasticd"))
    calls, run = _repo_add_apt(update_rc)
    with patch("utils.apt_packages.apt_install", fake), patch("subprocess.run", run):
        h._install_native_meshtasticd()
    fake.assert_called_once_with("meshtasticd")
    # the repo was just added: its index load still runs BEFORE the install
    assert any(c[-1:] == ["update"] for c in calls)
    title, text = h.ctx.dialog.msgbox.call_args.args[:2]
    assert title == "Error" and "Unable to locate package meshtasticd" in text
    assert ("apt-get update reported a problem" in text) == bool(update_rc)


def test_lora_cli_setup_installs_pipx_through_the_shared_installer():
    from config import lora
    cfg = lora.LoRaConfigurator.__new__(lora.LoRaConfigurator)
    cfg._find_meshtastic_cli = lambda: None
    fake = MagicMock(return_value=(False, "E: Could not get lock /var/lib/dpkg/lock-frontend"))
    con = MagicMock()
    with patch("utils.apt_packages.apt_install", fake), \
         patch.object(lora, "Confirm", SimpleNamespace(ask=lambda *a, **k: True)), \
         patch.object(lora, "console", con), \
         patch("shutil.which", return_value=None), \
         patch("subprocess.run", _no_raw_apt):
        assert cfg._ensure_meshtastic_cli() is False
    fake.assert_called_once_with("pipx")
    printed = " ".join(str(c.args[0]) for c in con.print.call_args_list if c.args)
    assert "Could not get lock" in printed


def test_pipx_failure_shows_apt_output_and_stops(capsys):
    from handlers.radio_menu import RadioMenuHandler
    h = _make(RadioMenuHandler)
    ran = []
    def run(argv, **k):
        ran.append(list(argv))
        return _no_raw_apt(argv, **k)
    fake = MagicMock(return_value=(False, "E: Could not get lock /var/lib/dpkg/lock-frontend"))
    with patch("utils.apt_packages.apt_install", fake), \
         patch("handlers.radio_menu.shutil.which", return_value=None), \
         patch("subprocess.run", run), \
         patch("handlers.radio_menu.clear_screen"):
        h._install_meshtastic_cli()
    out = capsys.readouterr().out
    assert "Could not get lock" in out
    assert not any("pipx" in c for c in ran), f"continued after a failed pipx install: {ran}"


def test_orchestrator_never_runs_an_unroutable_apt_command_raw():
    from core import orchestrator as orch_mod
    o = orch_mod.ServiceOrchestrator.__new__(orch_mod.ServiceOrchestrator)
    o.SERVICES = {"m": orch_mod.ServiceConfig(
        name="m", systemd_name="m", required=True,
        install_command=["sudo", "apt-get", "install", "-y", "mosquitto"])}
    o.is_installed = lambda name: False
    fake = MagicMock()
    with patch("utils.apt_packages.apt_install", fake), \
         patch("subprocess.run", _no_raw_apt):
        assert o.install_missing() is False
    fake.assert_not_called()


@pytest.mark.parametrize("module, cls, method", [
    ("radio_menu", "RadioMenuHandler", "_install_meshtastic_cli"),
])
def test_an_operator_who_cannot_read_root_gets_past_the_path_step(module, cls, method, capsys):
    """Path('/root/.local/bin').is_dir() RAISES for a non-root operator."""
    import importlib
    h = _make(getattr(importlib.import_module(f"handlers.{module}"), cls))
    h.ctx.dialog = MagicMock()
    ran, real = [], os.stat

    def stat(p, *a, **k):
        if str(p).startswith("/root"):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **k)
    with patch("os.stat", stat), \
         patch("shutil.which", return_value="/usr/bin/pipx"), \
         patch.object(h, "_is_nomadnet_installed", return_value=False, create=True), \
         patch.dict(os.environ, {"SUDO_USER": ""}), \
         patch("subprocess.run", lambda argv, **k: ran.append(list(argv)) or SimpleNamespace(
             returncode=1, stdout="", stderr="")):
        getattr(h, method)()
    assert any(c[:2] == ["pipx", "install"] for c in ran), ran


# --- structural guard: no NEW copy -----------------------------------------
#
# Scope (said, not implied): argv LIST/TUPLE literals in src/ in which an
# apt-family binary (by basename: apt, apt-get, aptitude — any prefix such as
# sudo/env/a full path) is followed, after option tokens only, by 'install'.
# NOT matched (Fable r2 nit 2, recorded): shell STRINGS (os.system, a string
# runner, 'apt-get install x'.split()) — prose names the command too often;
# argv built by CONCATENATION or from a variable binary. The one known string
# copy is the unimported installer/dependencies.py (recorded residual).

import os.path as _osp  # noqa: E402

from core.orchestrator import routable_apt_packages  # noqa: E402

_APT_BINARIES = ("apt", "apt-get", "aptitude")
#: the hold-aware upgrade of an INSTALLED meshtasticd is its own mechanism
_ONLY_UPGRADE_HOME = "updates/meshtasticd_apt.py"


def _apt_install_literals(tree):
    """List/tuple literals holding an apt-family binary, then options, then 'install'."""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        vals = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
        for i, v in enumerate(vals):
            if isinstance(v, str) and _osp.basename(v) in _APT_BINARIES:
                rest = vals[i + 1:]
                while rest and isinstance(rest[0], str) and rest[0].startswith("-"):
                    rest = rest[1:]
                if rest and rest[0] == "install":
                    yield node, vals
                    break


def _service_config_install_commands(tree):
    """ids of literals that are ServiceConfig(install_command=...) values."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "ServiceConfig":
            out |= {id(kw.value) for kw in node.keywords if kw.arg == "install_command"}
    return out


def _offenders(rel, tree):
    data = _service_config_install_commands(tree)
    found = []
    for node, vals in _apt_install_literals(tree):
        if id(node) in data and None not in vals and routable_apt_packages(vals) is not None:
            continue  # DATA the orchestrator routes to apt_install exactly
        if rel == _ONLY_UPGRADE_HOME and "--only-upgrade" in vals:
            continue
        found.append(f"{rel}:{node.lineno}")
    return found


def test_no_module_builds_its_own_apt_install():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        offenders += _offenders(rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel))
    assert offenders == [], (
        "apt install built outside utils/apt_packages.apt_install "
        f"(600 s budget, sudo when not root, noninteractive, update+retry): {offenders}")


@pytest.mark.parametrize("planted", [
    "subprocess.run(['apt-get', 'install', '-y', 'x'], timeout=60)",
    "cmd = ('sudo', 'apt-get', 'install', 'x')",
    "subprocess.run(['apt', 'install', '-y', 'x'], timeout=120)",
    "subprocess.run(['sudo', 'apt', 'install', '-y', 'pipx'])",
    # Fable r2 nit 2 false negatives
    "subprocess.run(['apt-get', '-y', 'install', 'x'])",
    "subprocess.run(['apt-get', '-qq', 'install', 'x'])",
    "subprocess.run(['/usr/bin/apt-get', 'install', 'x'])",
    "subprocess.run(['aptitude', 'install', 'x'])",
    # exemptions are narrow: wrong file, wrong call, unroutable data
    "subprocess.run(['apt-get', 'install', '--only-upgrade', 'x'])",
    "run(install_command=['apt-get', 'install', 'x'])",
    "ServiceConfig(name='m', install_command=['sudo', 'apt-get', 'install', '-y', 'm'])",
    "ServiceConfig(name='m', install_command=['apt-get', 'install', '-t', 'bookworm-backports', 'm'])",
])
def test_the_guard_sees_a_planted_copy(planted):
    assert _offenders("utils/planted.py", ast.parse(planted))


@pytest.mark.parametrize("rel, code", [
    ("core/orchestrator.py", "ServiceConfig(name='m', install_command=['apt-get', 'install', '-y', 'mosquitto'])"),
    (_ONLY_UPGRADE_HOME, "cmd = ['apt-get', 'install', '--only-upgrade', '-y', 'meshtasticd']"),
    ("utils/x.py", "print('run: apt-get install whiptail')"),
])
def test_the_guard_passes_the_named_exemptions(rel, code):
    assert _offenders(rel, ast.parse(code)) == []
