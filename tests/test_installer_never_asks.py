"""The installers never stop for a question nobody can see, and never delete first.

Upgrade drill 52423964044 (2026-12-28): install_noc.sh wrote meshtasticd's
config.yaml, then installed the package with its output hidden; dpkg asked
keep-or-replace, found no stdin, and left the package half configured. Later
reinstall.sh removed MeshForge and only then found that apt could not run.
"""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts/lib/install_common.sh"


def bash(script, path):
    return subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, timeout=30,
                          env={"PATH": f"{path}:/usr/bin:/bin", "HOME": str(path)})


def stub(folder, name, body):
    p = folder / name
    p.write_text("#!/bin/bash\n" + body)
    p.chmod(0o755)


def test_a_package_question_is_answered_with_keep(tmp_path):
    stub(tmp_path, "apt-get", 'echo "front=$DEBIAN_FRONTEND args=$*"; exit 7\n')
    r = bash(f'. "{LIB}"; if mf_apt_install meshtasticd; then echo ok; else echo "rc=$?"; fi', tmp_path)
    assert "front=noninteractive args=install -y -q" in r.stdout, r.stdout + r.stderr
    assert "--force-confdef" in r.stdout and "--force-confold" in r.stdout
    assert "rc=7" in r.stdout                       # a failure is still a failure


def test_a_preview_still_installs_nothing(tmp_path):
    stub(tmp_path, "apt-get", f'touch "{tmp_path}/ran"\n')
    r = bash(f'. "{LIB}"; mf_dry_run_enable; mf_apt_install meshtasticd', tmp_path)
    assert "[dry-run] would:" in r.stdout and not (tmp_path / "ran").exists(), r.stdout + r.stderr


@pytest.mark.parametrize("name", ["install.sh", "scripts/install_noc.sh", "scripts/reinstall.sh"])
def test_no_installer_hides_what_apt_says(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    hidden = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
              and re.search(r"apt(-get)?\b.*\binstall\b.*>\s*/dev/null", ln)]
    assert hidden == []


@pytest.mark.parametrize("state, rc, goes_on", [
    ("ii |bash", 0, True), ("hi |meshtasticd", 0, True), ("rc |old", 0, True), ("un |never", 0, True),
    ("iW |man-db", 0, True), ("it |libc-bin", 0, True),        # triggers: apt still runs
    ("iF |meshtasticd", 1, False), ("iU |x", 1, False), ("iH |x", 1, False), ("iiR|x", 1, False),
    (None, 1, False)])                             # could not look = not started either
def test_reinstall_looks_before_it_removes(tmp_path, state, rc, goes_on):
    text = (ROOT / "scripts/reinstall.sh").read_text(encoding="utf-8")
    start, end = text.index("# The install below needs apt."), text.index("# Confirmation\n")
    assert end < text.index('rm -rf "$INSTALL_DIR"') and end < text.index("systemctl stop")
    stub(tmp_path, "dpkg-query", f"echo '{state}'\n" if state else "exit 2\n")
    r = bash("RED=; NC=; SKIP_INSTALL=false\n" + text[start:end] + "\necho WENT-ON", tmp_path)
    assert r.returncode == rc and ("WENT-ON" in r.stdout) == goes_on, r.stdout + r.stderr
    if not goes_on:
        assert "Nothing was removed" in r.stdout
        assert ("--configure -a" in r.stdout and state.split("|")[1] in r.stdout) if state else True


NOC = (ROOT / "scripts/install_noc.sh").read_text(encoding="utf-8")
ENSURE = NOC[NOC.index("ensure_meshtastic_cli() {"):NOC.index("no_meshtasticd_unit() {")]


@pytest.mark.parametrize("have, pip_rc, said, ran", [
    ("path", 0, "already installed", False), ("pipx", 0, "already installed", False),
    (None, 0, "command installed", True), (None, 1, "could not be installed", True)])
def test_a_radio_meshtasticd_runs_gets_the_meshtastic_command_too(tmp_path, have, pip_rc, said, ran):
    home, tools = tmp_path / "home", tmp_path / "tools"
    (home / ".local/bin").mkdir(parents=True)
    tools.mkdir()
    (tools / "cut").symlink_to("/usr/bin/cut")          # nothing else of this box is on the PATH
    if have:
        stub(tools if have == "path" else home / ".local/bin", "meshtastic", "")
    stub(tools, "getent", f"echo 'ham:x:1:1::{home}:/bin/sh'\n")
    r = subprocess.run(
        ["/bin/bash", "-e", "-c", "GREEN=; NC=; YELLOW=; PIP_ARGS=--x; resolve_operator_user() { echo ham; }\n"
         f"mf_pip_install() {{ echo \"PIP $*\"; return {pip_rc}; }}\n{ENSURE}\nensure_meshtastic_cli; echo WENT-ON"],
        capture_output=True, text=True, timeout=30, env={"PATH": str(tools), "HOME": str(tmp_path)})
    assert said in r.stdout and "WENT-ON" in r.stdout, r.stdout + r.stderr
    assert ("PIP python3 --x" in r.stdout) == ran


def test_the_native_install_asks_for_it():
    native = NOC[NOC.index("# Only configure SPI if native binary is installed"):NOC.index("# ── Step 1: Check SPI bus")]
    assert "ensure_meshtastic_cli" in native


def test_a_preview_does_not_say_the_command_was_installed(tmp_path):
    r = subprocess.run(
        ["/bin/bash", "-e", "-c", "GREEN=; NC=; YELLOW=; DRY_RUN=true; resolve_operator_user() { echo nobody-here; }\n"
         f"getent() {{ :; }}; cut() {{ :; }}\nmf_pip_install() {{ echo PIP; }}\nmf_dry_note() {{ echo \"would: $*\"; }}\n{ENSURE}\nensure_meshtastic_cli"],
        capture_output=True, text=True, timeout=30, env={"PATH": str(tmp_path), "HOME": str(tmp_path)})
    assert r.returncode == 0 and "would: install the meshtastic command" in r.stdout, r.stdout + r.stderr
    assert "PIP" not in r.stdout and "command installed" not in r.stdout
