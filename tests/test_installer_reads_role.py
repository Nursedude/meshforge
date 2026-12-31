"""INST-1: install_noc.sh does what the box's role says.

It started the map server and installed mosquitto on a lab box whose role says
both are absent, and never installed the watchdog a role asks for. The answer
comes from the real provision_role.py and docs/fleet_roles.yaml.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts/lib/install_common.sh"
INSTALLER = REPO / "scripts/install_noc.sh"


def _bash(script, home, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "LOGNAME")}
    env.update(HOME=str(home), MF_SCRIPT_DIR=str(REPO / "scripts"), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(["bash", "-e", "-c", script, "x", *args], env=env, text=True,
                          capture_output=True, timeout=30)


def _verdict(home, unit, role=""):
    dep = home / ".config/meshforge/deployment.json"
    r = _bash(f'. "{LIB}"; MF_ROLE="{role}"; MF_DEPLOYMENT_JSON="{dep}"; mf_role_verdict {unit}', home)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _deploy(home, text):
    p = home / ".config/meshforge/deployment.json"
    p.parent.mkdir(parents=True)
    p.write_text(text)


@pytest.mark.parametrize("role,unit,want", [
    ("lab", "meshforge-map", "keep-off:absent"),
    ("lab", "mosquitto", "keep-off:absent"),
    ("lab", "meshforge-watchdog", "arm:role-enabled"),
    ("gateway-only", "meshforge-map", "keep-off:disabled"),
    ("primary", "meshforge-map", "arm:role-enabled"),
])
def test_the_role_decides_from_the_file_or_the_option(tmp_path, role, unit, want):
    assert _verdict(tmp_path, unit, role=role) == want       # --role, nothing written yet
    _deploy(tmp_path, json.dumps({"role": role}))
    assert _verdict(tmp_path, unit) == want


def test_a_new_user_without_a_role_gets_what_they_got_before(tmp_path):
    """No file = no question asked: a broken python must not cost them the map."""
    r = _bash(f'. "{LIB}"; MF_ROLE=""; MF_DEPLOYMENT_JSON=/nonexistent; '
              'python3() { echo broken; return 1; }; mf_role_verdict meshforge-map', tmp_path)
    assert r.stdout.strip() == "arm:no-role"


@pytest.mark.parametrize("text", ["{torn", '{"role": "no-such-role"}'])
def test_an_unreadable_role_is_never_a_yes(tmp_path, text):
    _deploy(tmp_path, text)
    assert _verdict(tmp_path, "meshforge-map").startswith("refuse:")


def test_a_role_tool_that_dies_is_never_a_yes(tmp_path):
    _deploy(tmp_path, '{"role": "primary"}')
    dep = tmp_path / ".config/meshforge/deployment.json"
    r = _bash(f'. "{LIB}"; MF_ROLE=""; MF_DEPLOYMENT_JSON="{dep}"; '
              'timeout() { return 1; }; mf_role_verdict meshforge-map', tmp_path)
    assert r.stdout.strip().startswith("refuse:")


def _role_block():
    text = INSTALLER.read_text()
    return re.search(r"(?ms)^# >>> role$.*?^# <<< role$", text).group(0)


def _run_block(home, role=""):
    script = (f'. "{LIB}"; RED= GREEN= YELLOW= CYAN= BOLD= NC=; DRY_RUN=true; ROLE="{role}"; '
              'INSTALL_MESHTASTICD=true; INSTALL_RNS=true; '
              f'resolve_operator_user() {{ id -un; }}; getent() {{ echo "u:x:1:1::{home}:/bin/sh"; }}\n'
              + _role_block() +
              '\necho "MT=$INSTALL_MESHTASTICD RNS=$INSTALL_RNS MQ=$WANT_MOSQUITTO '
              'MAP=$MAP_VERDICT WD=$WANT_WATCHDOG"')
    return _bash(script, home)


@pytest.mark.parametrize("role,want", [
    ("", "MT=true RNS=true MQ=true MAP=arm:no-role WD=false"),
    ("lab", "MT=false RNS=false MQ=false MAP=keep-off:absent WD=true"),
    ("field-node", "MT=true RNS=false MQ=false MAP=keep-off:absent WD=false"),
    ("full-gateway", "MT=true RNS=true MQ=true MAP=arm:role-enabled WD=true"),
])
def test_what_the_installer_will_do(tmp_path, role, want):
    r = _run_block(tmp_path, role)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines()[-1] == want


def test_an_override_that_says_off_is_left_out_too(tmp_path):
    """It printed "rnsd stays off" and then enabled and started rnsd."""
    off = {"state": "disabled", "reason": "test"}
    _deploy(tmp_path, json.dumps({"role": "full-gateway", "service_overrides": {
        "rnsd": off, "mosquitto": off, "meshtasticd": off}}))
    last = _run_block(tmp_path).stdout.strip().splitlines()[-1]
    assert last.startswith("MT=false RNS=false MQ=false"), last


@pytest.mark.parametrize("on", [True, False])
def test_the_steps_obey_the_decision(tmp_path, on):
    """The real apt, watchdog and map steps of the installer, with stubs."""
    text = INSTALLER.read_text()
    apt = re.search(r"(?ms)^if mf_apt_install \\\n.*?^fi$", text).group(0)
    dog = re.search(r"(?ms)^if \$WANT_WATCHDOG; then\n    mf_write_stdin.*?^echo", text).group(0)
    start = re.search(r"(?ms)^# Enable and start MeshForge Map Server.*?^# Offer", text).group(0)
    flag, verdict = ("true", "arm:role-enabled") if on else ("false", "keep-off:absent")
    stubs = ('mf_apt_install() { echo "APT $*"; }; mf_write_stdin() { echo "WRITE $1"; }; '
             'sleep() { :; }; systemctl() { [[ $1 != is-active ]] && echo "CTL $*"; }; '
             f'WANT_MOSQUITTO={flag}; WANT_WATCHDOG={flag}; MAP_VERDICT={verdict}; '
             'REAL_INSTALL_DIR=/x; RED= GREEN= YELLOW= CYAN= NC=\n')
    r = _bash(stubs + apt + "\n" + dog + "\n" + start, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "sqlite3" in r.stdout and ("mosquitto" in r.stdout) is on
    assert ("WRITE /etc/systemd/system/meshforge-watchdog.service" in r.stdout) is on
    assert ("CTL enable --now meshforge-watchdog.service" in r.stdout) is on
    assert ("CTL start meshforge-map" in r.stdout) is on


def test_a_role_it_cannot_read_stops_before_anything_is_installed(tmp_path):
    _deploy(tmp_path, "{torn")
    r = _run_block(tmp_path)
    assert r.returncode == 1 and "deployment.json" in r.stderr
    text = INSTALLER.read_text()
    assert text.index("# <<< role") < text.index("\napt-get update -qq")


def test_a_wrong_role_name_is_refused_with_the_list():
    r = subprocess.run(["bash", str(INSTALLER), "--dry-run", "--role", "watchdog"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "full-gateway" in r.stderr
