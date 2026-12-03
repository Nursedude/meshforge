"""The nightly fleet backup: installed on every box, memory-capped, staged on disk.

Operator 2026-12-03: "install the backup timer fleet-wide - we also need to
purge old backups - we need a limit on mem - keep it low - these are just
rpi's". Until then only the SoT box ran meshforge-backup (a hand install); a
survey that read `systemctl show` defaults of a NOT-FOUND unit reported the
whole fleet as backing up nightly.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "templates" / "systemd"
INSTALLER = REPO / "scripts" / "install_backup_timer.sh"
SERVICE = (TEMPLATES / "meshforge-backup.service").read_text()


def _directive(name):
    m = re.search(rf"^{name}=(.+)$", SERVICE, re.M)
    assert m, f"{name}= missing from meshforge-backup.service"
    return m.group(1).strip()


def _mb(v):
    m = re.fullmatch(r"(\d+)([KMG])", v)
    assert m, v
    return int(m.group(1)) * {"K": 1 / 1024, "M": 1, "G": 1024}[m.group(2)]


def test_the_unit_is_memory_capped_low():
    """Measured 12-02: MemoryPeak 35 MB with staging on tmpfs. The cap stays
    low (a 512 MB-class Pi), above the measured peak, with a soft limit first."""
    high, hard = _mb(_directive("MemoryHigh")), _mb(_directive("MemoryMax"))
    assert 35 < high <= hard <= 128
    assert _directive("MemorySwapMax") == "0"


def test_the_unit_is_low_priority_housekeeping():
    assert _directive("Nice") == "19"
    assert _directive("IOSchedulingClass") == "idle"
    assert _directive("ExecStart") == "/opt/meshforge/scripts/fleet_backup.sh --push --quiet"


def test_staging_is_on_disk_not_the_tmp_tmpfs():
    env = _directive("Environment")
    assert env.startswith("MF_BACKUP_STAGING=") and not env.endswith("=/tmp")
    src = (REPO / "scripts" / "fleet_backup.sh").read_text()
    assert 'mktemp -d "/tmp/meshforge-backup' not in src
    assert 'staging_root="${MF_BACKUP_STAGING:-/var/tmp}"' in src
    # a killed run's plaintext staging never outlives a day on a persistent disk
    assert "-name 'meshforge-backup-??????' -mmin +1440" in src


def test_every_role_runs_the_backup():
    roles = yaml.safe_load((REPO / "docs" / "fleet_roles.yaml").read_text())["roles"]
    missing = [r for r, spec in roles.items()
               if (spec.get("services") or {}).get("meshforge-backup.timer") != "enabled"]
    assert missing == []


def test_update_sh_runs_the_one_installer():
    src = (REPO / "scripts" / "update.sh").read_text()
    assert 'bash "$INSTALL_DIR/scripts/install_backup_timer.sh"' in src


# ── the installer, against a scratch unit dir and a stub systemctl ──────────

@pytest.fixture
def box(tmp_path):
    units = tmp_path / "etc-systemd-system"
    units.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    calls = tmp_path / "calls"
    sc = bin_ / "systemctl"
    sc.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{calls}"\n'
        'if [[ "$1" == is-active ]]; then echo "${STUB_ACTIVE:-active}"; '
        '[[ "${STUB_ACTIVE:-active}" == active ]]; exit; fi\n'
        'if [[ "$1" == enable && -n "${STUB_ENABLE_FAIL:-}" ]]; then exit 1; fi\n'
        "exit 0\n")
    sc.chmod(0o755)

    def run(**env):
        return subprocess.run(
            ["bash", str(INSTALLER)], capture_output=True, text=True, timeout=30,
            env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
                 "MF_SYSTEMD_DIR": str(units), **env})
    return units, calls, run


def test_first_install_copies_reloads_and_arms(box):
    units, calls, run = box
    r = run()
    assert r.returncode == 0, r.stderr
    for u in ("meshforge-backup.service", "meshforge-backup.timer"):
        assert (units / u).read_bytes() == (TEMPLATES / u).read_bytes()
    log = calls.read_text().splitlines()
    assert "daemon-reload" in log and "enable --now meshforge-backup.timer" in log
    assert "installed/updated" in r.stdout


def test_a_rerun_is_a_no_op_that_still_checks_the_timer(box):
    units, calls, run = box
    assert run().returncode == 0
    calls.write_text("")
    r = run()
    assert r.returncode == 0 and "units current" in r.stdout
    log = calls.read_text().splitlines()
    assert "daemon-reload" not in log and "is-active meshforge-backup.timer" in log


def test_a_changed_template_is_rewritten(box):
    units, calls, run = box
    assert run().returncode == 0
    (units / "meshforge-backup.service").write_text("old\n")
    r = run()
    assert r.returncode == 0 and "installed/updated" in r.stdout
    assert (units / "meshforge-backup.service").read_bytes() == \
        (TEMPLATES / "meshforge-backup.service").read_bytes()


@pytest.mark.parametrize("env,word", [({"STUB_ACTIVE": "inactive"}, "not active"),
                                      ({"STUB_ENABLE_FAIL": "1"}, "cannot enable")])
def test_a_timer_that_is_not_armed_is_a_failure_said(box, env, word):
    _, _, run = box
    r = run(**env)
    assert r.returncode == 1 and word in r.stderr


def test_a_missing_template_fails_before_touching_anything(box, tmp_path):
    units, calls, run = box
    empty = tmp_path / "no-templates"
    empty.mkdir()
    r = run(MF_TEMPLATES_DIR=str(empty))
    assert r.returncode == 1 and "template missing" in r.stderr
    assert list(units.iterdir()) == [] and not calls.exists()
