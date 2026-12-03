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
    # best-effort/7, not idle: idle IO can starve on a busy SD card (review r1)
    assert _directive("IOSchedulingClass") == "best-effort"
    assert _directive("IOSchedulingPriority") == "7"
    assert _directive("ExecStart") == "/opt/meshforge/scripts/fleet_backup.sh --push --quiet"


def test_staging_is_on_disk_not_the_tmp_tmpfs():
    env = _directive("Environment")
    assert env.startswith("MF_BACKUP_STAGING=") and not env.endswith("=/tmp")
    src = (REPO / "scripts" / "fleet_backup.sh").read_text()
    assert 'mktemp -d "/tmp/meshforge-backup' not in src
    assert 'staging_root="${MF_BACKUP_STAGING:-/var/tmp}"' in src
    # a killed run's plaintext staging never outlives a day on a persistent disk
    assert "-name 'meshforge-backup-??????' -mmin +1440" in src


def test_every_meshforge_role_runs_the_backup_and_external_roles_keep_theirs():
    """Review r1: `bot` (meshing-around) and `meshanchor-noc` (meshanchor) are
    provisioned by their own repos — a key in their map claims a converger
    that never runs there."""
    roles = yaml.safe_load((REPO / "docs" / "fleet_roles.yaml").read_text())["roles"]
    ours = {r: s for r, s in roles.items() if not s.get("provisioned_by")}
    external = {r: s for r, s in roles.items() if s.get("provisioned_by")}
    assert ours and external
    assert [r for r, spec in ours.items()
            if (spec.get("services") or {}).get("meshforge-backup.timer") != "enabled"] == []
    assert [r for r, spec in external.items()
            if "meshforge-backup.timer" in (spec.get("services") or {})] == []


def test_update_sh_runs_the_one_installer():
    src = (REPO / "scripts" / "update.sh").read_text()
    assert 'bash "$INSTALL_DIR/scripts/install_backup_timer.sh"' in src
    # a no-op install never claims units changed (review r1)
    assert '[[ "$ib_out" == *"installed/updated"* ]] && SVC_UPDATED=true' in src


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
        'if [[ "$1" == is-enabled ]]; then echo "${STUB_ENABLED:-disabled}"; exit 0; fi\n'
        'if [[ "$1" == is-active ]]; then echo "${STUB_ACTIVE:-active}"; '
        '[[ "${STUB_ACTIVE:-active}" == active ]]; exit; fi\n'
        'if [[ "$1" == enable && -n "${STUB_ENABLE_FAIL:-}" ]]; then exit 1; fi\n'
        "exit 0\n")
    sc.chmod(0o755)

    def run(**env):
        return subprocess.run(
            ["bash", str(INSTALLER)], capture_output=True, text=True, timeout=30,
            env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
                 "MF_SYSTEMD_DIR": str(units), "MF_INSTALL_DIR_OK": "1", **env})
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
    r = run(STUB_ENABLED="enabled")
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



# ── review r1 ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("state", ["disabled", "masked"])
def test_a_timer_disabled_on_purpose_is_never_re_armed(box, state):
    """r1: update.sh re-enabled it on every run — a deploy changed WHICH
    services run. Units are still kept current; the timer is left, and said."""
    units, calls, run = box
    assert run(STUB_ENABLED="enabled").returncode == 0      # first install, armed
    calls.write_text("")
    (units / "meshforge-backup.service").write_text("old\n")
    r = run(STUB_ENABLED=state)
    assert r.returncode == 0, r.stderr
    assert "LEFT AS IS" in r.stdout and state in r.stdout
    log = calls.read_text().splitlines()
    assert not any(ln.startswith("enable") for ln in log)
    assert (units / "meshforge-backup.service").read_bytes() == \
        (TEMPLATES / "meshforge-backup.service").read_bytes()


def test_a_first_install_arms_even_though_the_timer_reads_disabled(box):
    units, calls, run = box
    r = run(STUB_ENABLED="disabled")
    assert r.returncode == 0 and "enable --now meshforge-backup.timer" in calls.read_text()


def test_one_missing_template_writes_nothing(box, tmp_path):
    """r1: the service was rewritten before the missing timer was noticed."""
    units, calls, run = box
    half = tmp_path / "half"
    half.mkdir()
    (half / "meshforge-backup.service").write_bytes((TEMPLATES / "meshforge-backup.service").read_bytes())
    r = run(MF_TEMPLATES_DIR=str(half))
    assert r.returncode == 1 and "template missing" in r.stderr
    assert list(units.iterdir()) == []


def test_a_checkout_outside_opt_meshforge_is_refused(tmp_path):
    """r1: the unit runs /opt/meshforge/...; elsewhere it would 'install' a
    unit that fails at 03:00."""
    other = tmp_path / "meshforge" / "scripts"
    other.mkdir(parents=True)
    (other / "install_backup_timer.sh").write_bytes(INSTALLER.read_bytes())
    r = subprocess.run(["bash", str(other / "install_backup_timer.sh")], capture_output=True,
                       text=True, timeout=30,
                       env={**os.environ, "MF_SYSTEMD_DIR": str(tmp_path)})
    assert r.returncode == 3 and "REFUSED" in r.stderr
