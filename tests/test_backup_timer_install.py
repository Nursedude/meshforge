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
        'if [[ "$1" == show ]]; then echo "${STUB_NEED_RELOAD:-no}"; exit 0; fi\n'
        'if [[ "$1" == daemon-reload && -n "${STUB_RELOAD_FAIL:-}" ]]; then exit 1; fi\n'
        # active only once something enabled it (a realistic default: a box
        # that never armed the timer does not have it running), unless forced
        'if [[ "$1" == is-active ]]; then st="${STUB_ACTIVE:-}"; '
        f'if [[ -z "$st" ]]; then grep -q "^enable --now" "{calls}" && st=active || st=inactive; fi; '
        'echo "$st"; [[ "$st" == active ]]; exit; fi\n'
        'if [[ "$1" == enable && -n "${STUB_ENABLE_FAIL:-}" ]]; then exit 1; fi\n'
        "exit 0\n")
    sc.chmod(0o755)

    state = tmp_path / "state"
    cg = tmp_path / "cgroup"
    cg.mkdir()
    (cg / "cgroup.controllers").write_text("cpuset cpu io memory pids\n")

    def run(**env):
        return subprocess.run(
            ["bash", str(INSTALLER)], capture_output=True, text=True, timeout=30,
            env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
                 "MF_SYSTEMD_DIR": str(units), "MF_INSTALL_DIR_OK": "1",
                 "MF_STATE_DIR": str(state), "MF_CGROUP_ROOT": str(cg),
                 "MF_ARM_DECISION": "arm:role-enabled", **env})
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



# ── Fable r2: a durable ARMED marker; masks untouched; the cap measured ──────

@pytest.mark.parametrize("unit", ["meshforge-backup.timer", "meshforge-backup.service"])
def test_a_real_mask_is_never_written_over_or_armed(box, unit):
    """r2: a mask of an /etc unit is a symlink to /dev/null; cmp+mv replaced it."""
    units, calls, run = box
    (units / unit).symlink_to("/dev/null")
    r = run(STUB_ENABLED="enabled")
    assert r.returncode == 0 and "MASKED" in r.stdout
    assert os.readlink(units / unit) == "/dev/null"
    assert not calls.exists() or "enable" not in calls.read_text()


def test_a_failed_first_arm_is_retried_not_left_as_is(box, tmp_path):
    """r2: once a unit file existed, a failed arm read as a deliberate disarm
    forever (rc 0 'LEFT AS IS', the box never backed up)."""
    units, calls, run = box
    assert run(STUB_ENABLE_FAIL="1").returncode == 1
    assert not (tmp_path / "state" / "backup-timer.armed").exists()
    calls.write_text("")
    r = run()
    assert r.returncode == 0 and "active" in r.stdout and "LEFT AS IS" not in r.stdout
    assert "enable --now meshforge-backup.timer" in calls.read_text()
    assert (tmp_path / "state" / "backup-timer.armed").exists()


def test_a_box_with_only_an_old_service_unit_gets_armed(box):
    units, calls, run = box
    (units / "meshforge-backup.service").write_text("old hand copy\n")
    r = run()
    assert r.returncode == 0 and "enable --now meshforge-backup.timer" in calls.read_text()


def test_a_pending_daemon_reload_is_retried_without_a_file_change(box):
    units, calls, run = box
    assert run().returncode == 0
    calls.write_text("")
    assert run(STUB_ENABLED="enabled", STUB_NEED_RELOAD="yes").returncode == 0
    assert "daemon-reload" in calls.read_text().splitlines()


def test_a_failed_daemon_reload_is_a_failure(box):
    _, _, run = box
    r = run(STUB_RELOAD_FAIL="1")
    assert r.returncode == 1 and "daemon-reload" in r.stderr


def test_the_memory_cap_is_measured_and_said(box, tmp_path):
    """r2: Pi firmware passes cgroup_disable=memory — MemoryMax is a silent
    no-op without cgroup_enable=memory (3 fleet boxes, measured 12-03)."""
    _, _, run = box
    assert "memory cap ENFORCED" in run().stdout
    (tmp_path / "cgroup" / "cgroup.controllers").write_text("cpuset cpu io pids\n")
    r = run(STUB_ENABLED="enabled")
    assert r.returncode == 0 and "memory cap NOT ENFORCED" in r.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="the root check cannot fail as root")
def test_without_the_seam_it_needs_root(tmp_path):
    r = subprocess.run(["bash", str(INSTALLER)], capture_output=True, text=True, timeout=30,
                       env={k: v for k, v in os.environ.items() if not k.startswith("MF_")})
    assert r.returncode == 2 and "needs root" in r.stderr


def test_a_root_run_hands_the_store_to_the_real_user():
    """r2: the unit (bare root, no SUDO_USER) created a ROOT-owned store and
    peers pushing in as the real user then failed as unreachable."""
    src = (REPO / "scripts" / "fleet_backup.sh").read_text()
    assert 'if [[ $EUID -eq 0 && -n "${REAL_USER:-}" && "$REAL_USER" != "root" ]]; then' in src
    assert 'chown "$SUDO_USER:$SUDO_USER" "$BACKUP_BASE"' not in src



# ── Fable r3: the role SSOT decides; every exit says the cap; empty = masked ──

@pytest.mark.parametrize("decision", ["keep-off:disabled", "keep-off:absent",
                                      "keep-off:waived:disabled", "keep-off:waived:absent"])
def test_a_keep_off_verdict_never_arms(box, decision):
    units, calls, run = box
    r = run(MF_ARM_DECISION=decision)
    assert r.returncode == 0 and "not armed" in r.stdout and "memory cap" in r.stdout
    assert list(units.iterdir()) == []
    assert not any(ln.startswith("enable") for ln in calls.read_text().splitlines())


def test_keep_off_while_the_timer_is_live_is_a_conflict_said(box):
    """r4: 'NOT armed here' was printed while the timer was enabled + active."""
    _, _, run = box
    assert run().returncode == 0
    r = run(MF_ARM_DECISION="keep-off:waived:disabled", STUB_ENABLED="enabled")
    assert r.returncode == 1 and "CONFLICT" in r.stderr and "memory cap" in r.stderr


def test_an_unhonored_override_refuses(box):
    units, _, run = box
    r = run(MF_ARM_DECISION="refuse:override-not-honored")
    assert r.returncode == 1 and "override-not-honored" in r.stderr
    assert list(units.iterdir()) == []


@pytest.mark.parametrize("decision,note", [
    ("arm:role-enabled", None), ("arm:role-silent", None),
    ("arm:waived-enabled", "waiver"), ("arm:external-role", "external role"),
    ("arm:no-role", "no role assigned")])
def test_every_arm_verdict_arms_and_notes_the_unusual(box, decision, note):
    _, calls, run = box
    r = run(MF_ARM_DECISION=decision)
    assert r.returncode == 0 and "enable --now meshforge-backup.timer" in calls.read_text()
    if note:
        assert note in r.stdout
    else:
        assert "default applied" not in r.stdout and "waiver" not in r.stdout


@pytest.mark.parametrize("env", [{"STUB_ENABLE_FAIL": "1"}, {"STUB_ACTIVE": "inactive"},
                                 {"STUB_RELOAD_FAIL": "1"}])
def test_every_failure_says_the_cap(box, env):
    """r4 nit: exit-1 paths left an enabled, uncapped timer without saying so."""
    _, _, run = box
    r = run(**env)
    assert r.returncode == 1 and "memory cap" in r.stderr


def test_an_empty_unit_file_is_a_mask(box):
    """r3: systemd reads a zero-byte unit as masked; it was overwritten + armed."""
    units, calls, run = box
    (units / "meshforge-backup.timer").write_text("")
    r = run()
    assert r.returncode == 0 and "MASKED" in r.stdout and "memory cap" in r.stdout
    assert (units / "meshforge-backup.timer").read_text() == ""


def test_a_marker_that_cannot_be_written_is_a_failure(box, tmp_path):
    """r3 mutant m07: a swallowed marker write would make a later disarm
    indistinguishable from never-armed."""
    _, _, run = box
    (tmp_path / "state").write_text("a file where the dir should be")
    r = run()
    assert r.returncode == 1 and "cannot record" in r.stderr


def test_left_as_is_still_says_the_cap(box, tmp_path):
    """r3 mutant m12."""
    _, _, run = box
    assert run(STUB_ENABLED="enabled").returncode == 0
    r = run(STUB_ENABLED="disabled")
    assert "LEFT AS IS" in r.stdout and "memory cap" in r.stdout


def test_an_armed_timer_is_still_verified_active(box):
    """r3 mutant m24: once armed, a timer that is not active is a failure."""
    _, _, run = box
    assert run(STUB_ENABLED="enabled").returncode == 0
    r = run(STUB_ENABLED="enabled", STUB_ACTIVE="inactive")
    assert r.returncode == 1 and "not active" in r.stderr


def test_the_checkout_check_compares_resolved_paths(tmp_path):
    """r3 mutant m18: a symlinked /opt/meshforge must be accepted."""
    src = INSTALLER.read_text()
    assert '"$(readlink -f /opt/meshforge 2>/dev/null)"' in src



# ── r4: the REAL query (no seam) — provision_role decides ─────────────────────

def _home(tmp_path, deployment):
    import json
    h = tmp_path / "opshome"
    (h / ".config" / "meshforge").mkdir(parents=True, exist_ok=True)
    if deployment is not None:
        (h / ".config" / "meshforge" / "deployment.json").write_text(json.dumps(deployment))
    return h


def _real(box, tmp_path, deployment):
    units, calls, run = box
    h = _home(tmp_path, deployment)
    env = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "LOGNAME")}
    env.update({"HOME": str(h), "LOGNAME": ""})
    r = subprocess.run(
        ["bash", str(INSTALLER)], capture_output=True, text=True, timeout=60,
        env={**env, "PATH": f"{tmp_path / 'bin'}:{env['PATH']}",
             "MF_SYSTEMD_DIR": str(units), "MF_INSTALL_DIR_OK": "1",
             "MF_STATE_DIR": str(tmp_path / "state"), "MF_CGROUP_ROOT": str(tmp_path / "cgroup")})
    return r, units, calls


def test_real_query_a_meshforge_role_arms(box, tmp_path):
    r, _, calls = _real(box, tmp_path, {"role": "collector"})
    assert r.returncode == 0, r.stderr
    assert "enable --now meshforge-backup.timer" in calls.read_text()
    assert "default applied" not in r.stdout


def test_real_query_a_reasoned_waiver_keeps_it_off(box, tmp_path):
    r, units, _ = _real(box, tmp_path, {"role": "collector", "service_overrides": {
        "meshforge-backup.timer": {"state": "disabled", "reason": "tiny SD card"}}})
    assert r.returncode == 0 and "not armed" in r.stdout and "waived:disabled" in r.stdout
    assert list(units.iterdir()) == []


@pytest.mark.parametrize("ov", [{"state": "disabled"}, {"state": "off", "reason": "x"}])
def test_real_query_an_unhonored_override_refuses(box, tmp_path, ov):
    """r4: it printed the ROLE's line and armed with no word."""
    r, units, _ = _real(box, tmp_path, {"role": "collector",
                                        "service_overrides": {"meshforge-backup.timer": ov}})
    assert r.returncode == 1 and "override-not-honored" in r.stderr
    assert list(units.iterdir()) == []


def test_real_query_no_role_arms_by_the_default_and_says_so(box, tmp_path):
    r, _, calls = _real(box, tmp_path, {})
    assert r.returncode == 0 and "no role assigned" in r.stdout
    assert "enable --now meshforge-backup.timer" in calls.read_text()


def test_real_query_an_external_role_is_noted(box, tmp_path):
    r, _, _ = _real(box, tmp_path, {"role": "meshanchor-noc"})
    assert r.returncode == 0 and "external role" in r.stdout


def test_a_bare_root_query_finds_the_operators_home():
    """r4: under root without SUDO_USER provision_role read /root."""
    src = INSTALLER.read_text()
    assert "awk -F: '$3 >= 1000 && $3 < 60000 {print $1; exit}'" in src
    assert 'SUDO_USER="$q_user" PYTHONDONTWRITEBYTECODE=1' in src



# ── Fable r5: the decision FAILS CLOSED ──────────────────────────────────────

@pytest.mark.parametrize("decision", ["", "garbage", "query-failed:rc1: Traceback"])
def test_anything_but_an_explicit_arm_verdict_never_arms(box, decision):
    """r5: a failed query read as 'no role' and ARMED over a valid waiver."""
    units, _, run = box
    r = run(MF_ARM_DECISION=decision)
    assert r.returncode == 1 and "NOT armed" in r.stderr and "memory cap" in r.stderr
    assert list(units.iterdir()) == []


def test_a_failing_query_process_never_arms(box, tmp_path):
    units, calls, _ = box
    stub = tmp_path / "bin" / "python3"
    stub.write_text("#!/bin/bash\necho 'ModuleNotFoundError: yaml' >&2\nexit 1\n")
    stub.chmod(0o755)
    r, units, _ = _real(box, tmp_path, {"role": "collector"})
    assert r.returncode == 1 and "NOT armed" in r.stderr and "yaml" in r.stderr
    assert list(units.iterdir()) == []


@pytest.mark.parametrize("deployment", [
    "{broken",                                                    # torn JSON
    {"role": "colector", "service_overrides": {}},                # unknown role
    {"role": "collector", "service_overrides": []},               # not a map
    {"role": "collector", "service_overrides": {"meshforge-backup.service":
        {"state": "disabled", "reason": "x"}}},                   # sibling unit
    {"role": "collector", "service_overrides": {"meshforge-backup.timer":
        {"state": "disabled", "reason": ["tiny SD"]}}},           # non-str reason
    {"role": "collector", "service_overrides": {"meshforge-backup.timer":
        {"state": "disabled", "reason": 5}}},
    {"role": "collector", "service_overrides": {"meshforge-backup.timer": None}},
])
def test_real_query_every_unreadable_or_odd_input_refuses(box, tmp_path, deployment):
    """r5: each of these armed (crash -> exit 1 -> 'no role' -> arm, or absorbed)."""
    if isinstance(deployment, str):
        h = _home(tmp_path, None)
        (h / ".config" / "meshforge" / "deployment.json").write_text(deployment)
        r, units, _ = _real(box, tmp_path, None)
    else:
        r, units, _ = _real(box, tmp_path, deployment)
    assert r.returncode == 1, r.stdout
    assert "refuses to vouch" in r.stderr and list(units.iterdir()) == []


@pytest.mark.parametrize("enabled,active", [("enabled-runtime", "active"), ("alias", "inactive"),
                                            ("static", "inactive"), ("disabled", "active")])
def test_any_live_timer_under_keep_off_is_a_conflict(box, enabled, active):
    """r5: only the literal 'enabled' was caught."""
    _, _, run = box
    r = run(MF_ARM_DECISION="keep-off:waived:disabled", STUB_ENABLED=enabled, STUB_ACTIVE=active)
    assert r.returncode == 1 and "CONFLICT" in r.stderr


def test_sudo_user_root_counts_as_unset():
    src = INSTALLER.read_text()
    assert '[[ "$q_user" == "root" ]] && q_user=""' in src
