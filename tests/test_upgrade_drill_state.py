"""The upgrade drill's judge: every promise can fail, and blindness is never a pass."""
import copy
import importlib.util
import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("upgrade_drill_state", ROOT / "scripts/upgrade_drill_state.py")
u = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(u)
WORKFLOW = (ROOT / ".github/workflows/upgrade_drill.yml").read_text(encoding="utf-8")
NEW, OLD = "b" * 40, "a" * 40

BEFORE = {
    "head": OLD, "identities": {"/etc/reticulum/storage/transport_identity": "1"},
    "configs": {"/etc/reticulum/config": "2"},
    "users": {"rnsd": "ham", "meshforge-map": "ham", "meshforge-gateway": ""},
    "radio_user": "", "pids": {"rnsd": "10", "meshforge-map": "11", "meshforge-gateway": "12"},
    "active": {"rnsd": "active", "meshforge-map": "active", "meshforge-gateway": "active"},
    "rns_system": "1.3.8 1.0", "rns_venv": "1.3.8 1.0", "backup_timer": "absent",
    "ram_log_config": False, "run_bytes": 2**30,
}
AFTER = {**copy.deepcopy(BEFORE), "head": NEW, "backup_timer": "enabled",
         "ram_log_config": True, "rns_venv": "1.3.9 1.0"}


def verdicts(before, twice):
    return {name: v for name, v, _ in u.judge(before, twice, OLD, NEW)}


def test_a_good_upgrade_holds_every_promise():
    assert set(verdicts(BEFORE, AFTER).values()) == {"HOLDS"}


@pytest.mark.parametrize("change, row, want", [
    (dict(head=OLD), "the new code is on the box", "BROKEN"),
    (dict(head=None), "the new code is on the box", "UNKNOWN"),
    (dict(identities={}), "identities are kept", "BROKEN"),
    (dict(identities={"/etc/reticulum/storage/transport_identity": "9"}), "identities are kept", "BROKEN"),
    (dict(identities={"/etc/reticulum/storage/transport_identity": None}), "identities are kept", "UNKNOWN"),
    (dict(configs={"/etc/reticulum/config": "9"}), "the user's config files are kept", "BROKEN"),
    (dict(users={**BEFORE["users"], "rnsd": "root"}), "each service keeps its account", "BROKEN"),
    (dict(users={**BEFORE["users"], "rnsd": None}), "each service keeps its account", "UNKNOWN"),
    (dict(radio_user="meshtasticd"), "each service keeps its account", "BROKEN"),
    (dict(active={**BEFORE["active"], "meshforge-map": "failed"}),
     "services running before are running after", "BROKEN"),
    (dict(pids={**BEFORE["pids"], "rnsd": "99"}),
     "the updater does not restart map, gateway or rnsd", "BROKEN"),
    (dict(rns_system="1.3.9 1.0"), "the Reticulum rnsd runs is not changed", "BROKEN"),
    (dict(rns_system=None), "the Reticulum rnsd runs is not changed", "UNKNOWN"),
    (dict(backup_timer="disabled"), "the nightly backup is on", "BROKEN"),
    (dict(ram_log_config=None), "the log is in memory only where /run has room", "UNKNOWN"),
    (dict(ram_log_config=False), "the log is in memory only where /run has room", "BROKEN"),
    (dict(run_bytes=2**28), "the log is in memory only where /run has room", "BROKEN"),
])
def test_each_promise_can_fail(change, row, want):
    got = verdicts(BEFORE, {**AFTER, **change})
    assert got.pop(row) == want
    assert set(got.values()) == {"HOLDS"}


@pytest.mark.parametrize("key, row", [("identities", "identities are kept"),
                                      ("configs", "the user's config files are kept")])
def test_nothing_there_before_is_unknown_not_a_pass(key, row):
    assert verdicts({**BEFORE, key: {}}, AFTER)[row] == "UNKNOWN"


def test_no_service_running_before_is_unknown():
    before = {**BEFORE, "active": dict.fromkeys(BEFORE["active"], "inactive")}
    assert verdicts(before, AFTER)["services running before are running after"] == "UNKNOWN"


@pytest.mark.parametrize("before", [
    {**BEFORE, "head": "c" * 40}, {**BEFORE, "head": None},
    {**BEFORE, "active": {**BEFORE["active"], "meshforge-gateway": "activating"}}])
def test_an_old_release_that_was_not_fully_running_is_never_a_pass(before):
    assert verdicts(before, AFTER)["the old release was installed and running"] == "UNKNOWN"


def test_the_table_names_each_thing_it_compared():
    rows = {name: seen for name, _, seen in u.judge(BEFORE, AFTER, OLD, NEW)}
    assert rows["the user's config files are kept"] == "unchanged: /etc/reticulum/config"


def test_a_file_it_may_not_look_at_is_not_absent(monkeypatch):
    monkeypatch.setattr(u.Path, "stat", lambda self, **k: (_ for _ in ()).throw(PermissionError()))
    assert u.present("/x") is None


def test_it_names_what_only_the_second_run_did():
    once = {**BEFORE, "head": NEW, "pids": {}}
    assert u.second_run_needed(once, AFTER) == ["backup_timer", "ram_log_config", "rns_venv"]


@pytest.mark.parametrize("twice, rc", [(AFTER, 0), ({**AFTER, "head": OLD}, 1), ({**AFTER, "head": None}, 2), (None, 2)])
def test_exit_code(tmp_path, capsys, twice, rc):
    paths = []
    for i, state in enumerate((BEFORE, AFTER, twice)):
        p = tmp_path / f"{i}.json"
        p.write_text(json.dumps(state) if state else "")
        paths.append(str(p))
    assert u.main(["judge", *paths, OLD, NEW, "update"]) == rc


def test_the_ram_log_line_is_update_shs_own():
    text = (ROOT / "scripts/update.sh").read_text(encoding="utf-8")
    assert int(re.search(r"^JD_RAM_MIN_RUN_MIB=(\d+)$", text, re.M).group(1)) * 2**20 == u.RAM_LOG_MIN


def test_a_reinstall_is_not_judged_on_update_shs_own_promises():
    after = {**AFTER, "backup_timer": "absent", "pids": dict.fromkeys(BEFORE["pids"], "77")}
    rows = u.judge(BEFORE, after, OLD, NEW, "reinstall")
    assert {v for _, v, _ in rows} == {"HOLDS"} and len(rows) == 7
    lost = {**after, "active": {**BEFORE["active"], "meshforge-gateway": "inactive"}}
    assert "BROKEN" in {v for _, v, _ in u.judge(BEFORE, lost, OLD, NEW, "reinstall")}


GATE = WORKFLOW[WORKFLOW.index('          if [ "${BASE_RC:-unset}"'):WORKFLOW.index("      - name: Keep the evidence")]
PASS = {"STAMP_RC": "10", "BASE_RC": "0", "UPGRADE": "0", "WANT": "0", "JUDGE_RC": "0", "PROBE_RC": "0"}


@pytest.mark.parametrize("change, rc", [
    ({}, 0), ({"BASE_RC": "1"}, 1), ({"UPGRADE": "1"}, 1), ({"JUDGE_RC": "1"}, 1),
    ({"JUDGE_RC": "2"}, 1), ({"PROBE_RC": "1"}, 1), ({"STAMP_RC": "0"}, 1), ({"STAMP_RC": "2"}, 1),
    *(({k: None}, 1) for k in PASS)])
def test_the_workflows_own_verdict(change, rc):
    """The real shell lines of the Verdict step; None = the step that sets it never ran."""
    env = {k: v for k, v in {**PASS, **change}.items() if v is not None}
    r = subprocess.run(["bash", "-e", "-c", textwrap.dedent(GATE)], env={"PATH": "/usr/bin:/bin", **env},
                       capture_output=True, text=True, timeout=20)
    assert r.returncode == rc, r.stdout + r.stderr


def test_a_repaired_bridge_does_not_count():
    end = WORKFLOW[WORKFLOW.index("- name: The END"):WORKFLOW.index("- name: Verdict")]
    assert end.count("PROBE_RC=$(probe") == 1      # the second probe never sets the verdict


def test_every_step_is_valid_shell():
    yaml = pytest.importorskip("yaml")
    steps = [s["run"] for s in yaml.safe_load(WORKFLOW)["jobs"]["drill"]["steps"] if "run" in s]
    assert len(steps) == 5
    for run in steps:
        r = subprocess.run(["bash", "-n"], input=run, capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, r.stderr
