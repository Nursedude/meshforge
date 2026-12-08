"""No test may EXEC the meshtastic CLI — the fence below the 83 call sites.

2026-12-07 22:11 HST: a reviewer's probe test drove the TUI's
``_restart_meshtasticd`` with "Re-apply saved settings?" answered yes. That
path calls the REAL ``core.meshtastic_cli.get_cli()`` and ran
``meshtastic --host localhost:4403 --set mqtt.*`` against the manager box's
live radio: its MQTT server became ``m`` and the box uplinked nothing for ~8 h.
``utils.tx_guard`` refuses only TRANSMITTING flags (by design — production
config writes must keep working), and the socket tripwire in conftest cannot
see a CHILD process. CI never saw it: no meshtastic CLI is installed there.

⚠️ Every plant is a FAKE ``meshtastic`` in tmp that only writes a marker.
The red run on the unfenced tree must never reach the radio (memory:
a refusal test never execs the real thing by path).
"""

import os
import stat
import subprocess
import sys
from unittest.mock import patch

import pytest

from tests import radio_exec_fence as fence

# Read at IMPORT = collection time (r1: a session fixture left collection unfenced).
_FENCED_AT_COLLECTION = getattr(subprocess.Popen._execute_child,
                                "_mf_radio_exec_fence", False)
from utils.tx_guard import TransmitBlocked


def _fake(dirpath, name="meshtastic"):
    """An executable that only proves it ran, by writing a marker."""
    marker = dirpath / f"{name}.ran"
    exe = dirpath / name
    exe.write_text(f"#!/bin/sh\necho \"$@\" > '{marker}'\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, marker


def _refused(argv, marker, **kw):
    before = len(fence.refused())
    with pytest.raises(TransmitBlocked):
        subprocess.run(argv, capture_output=True, timeout=10, **kw)
    assert not marker.exists(), "the meshtastic plant RAN — fence missing"
    new = fence.refused()[before:]
    assert new and new[-1]["kind"] == "cli_exec_fence"
    return new[-1]


def test_absolute_path_config_write_is_refused(tmp_path):
    exe, marker = _fake(tmp_path)
    rec = _refused([str(exe), "--host", "localhost", "--set", "mqtt.address", "m"],
                   marker)
    assert "--set" in rec["detail"]


@pytest.mark.parametrize("prefix", [
    ["timeout", "5"],
    ["timeout", "-s", "INT", "5"],
    ["env", "A=1"],
    ["nice", "-n", "5"],
], ids=["timeout", "timeout-signal", "env", "nice"])
def test_wrapped_exec_is_refused(tmp_path, prefix):
    exe, marker = _fake(tmp_path)
    _refused(prefix + [str(exe), "--info"], marker)


def test_bare_name_on_path_is_refused(tmp_path):
    exe, marker = _fake(tmp_path)
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    _refused(["meshtastic", "--info"], marker, env=env)


def test_python_dash_m_meshtastic_is_refused(tmp_path):
    pkg = tmp_path / "meshtastic"
    pkg.mkdir()
    marker = tmp_path / "pkg.ran"
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    _refused([sys.executable, "-m", "meshtastic", "--set", "x", "y"], marker, env=env)


def test_executable_kwarg_is_refused(tmp_path):
    exe, marker = _fake(tmp_path)
    _refused(["anything", "--info"], marker, executable=str(exe))


@pytest.mark.parametrize("name", ["meshtasticd", "meshtastic-flasher", "not_meshtastic"])
def test_neighbouring_names_still_run(tmp_path, name):
    """Narrowness control: only the CLI program itself is fenced."""
    exe, marker = _fake(tmp_path, name)
    subprocess.run([str(exe), "--info"], capture_output=True, timeout=10, check=True)
    assert marker.exists()


def test_meshtastic_as_an_argument_still_runs(tmp_path):
    """`grep meshtastic`, `pip show meshtastic`: the word is data, not the program."""
    exe, marker = _fake(tmp_path, "tool")
    subprocess.run([str(exe), "show", "meshtastic"], capture_output=True,
                   timeout=10, check=True)
    assert marker.exists()


def test_the_incident_path_tui_reapply_is_refused(tmp_path, monkeypatch):
    """END of the 12-07 path: TUI restart → "Re-apply?" yes → get_cli() →
    apply_saved_config → `meshtastic --set mqtt.address m`. Discovery is
    pointed at the fake, so the unfenced tree writes a marker, not the radio."""
    monkeypatch.syspath_prepend(os.path.dirname(__file__))
    from handler_test_utils import make_handler_context
    from handlers.meshtasticd_config import MeshtasticdConfigHandler
    import core.meshtastic_cli as mcli
    from utils import device_config_store as dcs

    exe, marker = _fake(tmp_path)
    store = tmp_path / "cfg" / "device_config.yaml"
    store.parent.mkdir()
    store.write_text("mqtt:\n  address: m\n")
    monkeypatch.setattr(mcli, "_default_cli", None)
    monkeypatch.setattr(mcli, "find_meshtastic_cli", lambda: str(exe))
    h = MeshtasticdConfigHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog._yesno_returns = [True, True]
    before = len(fence.refused())
    with patch("utils.device_config_store._get_config_path", return_value=store), \
            patch("utils.device_config_store._fix_file_ownership"), \
            patch("handlers.meshtasticd_config.apply_config_and_restart",
                  return_value=(True, "ok")), \
            patch("utils.device_config_store.time.sleep"):
        with pytest.raises(TransmitBlocked):
            h._restart_meshtasticd()
    assert not marker.exists(), "the TUI re-apply reached the meshtastic program"
    assert any(r["kind"] == "cli_exec_fence"
               for r in fence.refused()[before:])


@pytest.mark.parametrize("args,shell,want", [
    ("meshtastic --info", True, True),
    ("timeout 5 /x/meshtastic --set a b", True, True),
    (["bash", "-c", "meshtastic --info"], False, True),
    (["bash", "-c", "meshtastic --info"], True, False),   # sh runs bare `bash`
    (["sudo", "-u", "pi", "meshtastic", "--info"], False, True),
    (["systemd-run", "--user", "-p", "X=1", "meshtastic"], False, True),
    (["python3", "-I", "-m", "meshtastic.__main__"], False, True),
    (["python3", "script.py", "-m", "meshtastic"], False, False),
    (["pgrep", "-f", "meshtastic"], False, False),
    (["systemctl", "status", "meshtasticd"], False, False),
    ("echo meshtastic", True, False),
], ids=lambda v: str(v)[:30])
def test_predicate_spellings(args, shell, want):
    """Predicate only — nothing is executed."""
    assert fence.is_meshtastic_exec(args, shell=shell) is want


# ---- r1 (code-review medium) folds: each red on the pre-fold fence ----------

def test_fence_is_up_during_collection():
    assert _FENCED_AT_COLLECTION is True


def test_bash_dash_c_list_without_shell_is_refused(tmp_path):
    exe, marker = _fake(tmp_path)
    _refused(["bash", "-c", f"{exe} --set mqtt.address m"], marker)


@pytest.mark.parametrize("cmd", [
    "cd {d} && {exe} --info",
    "FOO=1 {exe} --info",
    "echo x | {exe} --info",
    "true; {exe} --info",
], ids=["and", "assign", "pipe", "semicolon"])
def test_shell_string_segments_are_refused(tmp_path, cmd):
    exe, marker = _fake(tmp_path)
    _refused(cmd.format(d=tmp_path, exe=exe), marker, shell=True)


def test_shell_true_list_form_is_refused(tmp_path):
    exe, marker = _fake(tmp_path)
    _refused([f"{exe} --info"], marker, shell=True)


def test_python_value_option_before_dash_m_is_refused(tmp_path):
    pkg = tmp_path / "meshtastic"
    pkg.mkdir()
    marker = tmp_path / "pkg.ran"
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    _refused([sys.executable, "-W", "ignore", "-m", "meshtastic", "--info"],
             marker, env=env)


def test_unlisted_wrapper_with_absolute_path_is_refused(tmp_path):
    """The path scan: a wrapper this file does not know still cannot hide it."""
    exe, marker = _fake(tmp_path)
    _refused(["flock", str(tmp_path / "lk"), str(exe), "--info"], marker)


@pytest.mark.parametrize("argv", [
    ["sudo", "--user", "pi", "meshtastic", "--info"],
    ["systemd-run", "--uid", "1000", "--working-directory", "/", "meshtastic"],
    ["env", "-S", "meshtastic --info"],
], ids=["sudo-long", "systemd-run-long", "env-S"])
def test_wrapper_long_options_predicate(argv):
    """Predicate only — sudo is PATH-fenced anyway; never executed."""
    assert fence.is_meshtastic_exec(argv) is True


def test_executable_decides_not_argv0():
    """r1 nit: Popen runs `executable`; argv[0] is only a display name."""
    assert fence.is_meshtastic_exec(["meshtastic", "--info"],
                                    executable="/usr/bin/true") is False
