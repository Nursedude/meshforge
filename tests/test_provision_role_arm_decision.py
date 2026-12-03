"""provision_role.py --arm-decision: ONE verdict an installer may act on.

Timer reviews r4/r5 (2026-12-03): the backup installer re-interpreted
--print-unit-state's tokens, then treated a failed query as "no role" — both
armed a timer the operator had waived. The decision now lives here, built on
the same functions plan() uses, and ALWAYS answers.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "provision_role.py"
UNIT = "meshforge-backup.timer"


def _ask(tmp_path, deployment=None, roles=None, unit=UNIT):
    home = tmp_path / "home"
    (home / ".config" / "meshforge").mkdir(parents=True, exist_ok=True)
    if deployment is not None:
        (home / ".config" / "meshforge" / "deployment.json").write_text(json.dumps(deployment))
    args = ["python3", str(SCRIPT), "--arm-decision", unit]
    if roles is not None:
        rf = tmp_path / "roles.yaml"
        rf.write_text(yaml.safe_dump(roles))
        args[2:2] = ["--roles-file", str(rf)]
    env = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "LOGNAME")}
    env.update({"HOME": str(home), "LOGNAME": "", "PYTHONDONTWRITEBYTECODE": "1"})
    r = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env, cwd=REPO)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip().splitlines()[-1]


def _roles(**services_by_role):
    """The live roles file with UNIT dropped from EVERY role (roles inherit —
    a parent still enabling it would mask the case under test), then the
    given per-role services merged in."""
    base = yaml.safe_load((REPO / "docs" / "fleet_roles.yaml").read_text())
    for spec in base["roles"].values():
        (spec.get("services") or {}).pop(UNIT, None)
    for role, services in services_by_role.items():
        base["roles"][role].setdefault("services", {}).update(services)
    return base


def test_the_live_roles_file_arms_every_meshforge_role(tmp_path):
    roles = yaml.safe_load((REPO / "docs" / "fleet_roles.yaml").read_text())["roles"]
    for role, spec in roles.items():
        want = "arm:external-role" if spec.get("provisioned_by") else "arm:role-enabled"
        assert _ask(tmp_path, {"role": role}) == want, role


@pytest.mark.parametrize("state", ["disabled", "absent"])
def test_a_role_that_says_off_keeps_it_off(tmp_path, state):
    assert _ask(tmp_path, {"role": "collector"}, _roles(collector={UNIT: state})) == f"keep-off:{state}"


def test_a_role_silent_on_the_unit_is_not_role_enabled(tmp_path):
    """r5 mutant P7: silent and enabled must stay distinct verdicts."""
    assert _ask(tmp_path, {"role": "collector"}, _roles(collector={})) == "arm:role-silent"


def test_user_timers_are_not_read_as_services(tmp_path):
    """r5 mutant P5: a user_timers entry is not this system unit's state."""
    roles = _roles(collector={})
    roles["roles"]["collector"]["user_timers"] = {UNIT: "absent"}
    assert _ask(tmp_path, {"role": "collector"}, roles) == "arm:role-silent"


@pytest.mark.parametrize("bad", ["off", False, "Disabled", "masked"])
def test_an_out_of_vocabulary_role_value_refuses(tmp_path, bad):
    """r5: YAML `off` is False; it read as role-silent and armed."""
    assert _ask(tmp_path, {"role": "collector"}, _roles(collector={UNIT: bad})) == \
        "refuse:role-value-invalid"


@pytest.mark.parametrize("ov,want", [
    ({"state": "disabled", "reason": "x"}, "keep-off:waived:disabled"),
    ({"state": "absent", "reason": "x"}, "keep-off:waived:absent"),
    ({"state": "enabled", "reason": "x"}, "arm:waived-enabled"),
    ({"state": "disabled"}, "refuse:override-not-honored"),
    ({"state": "disabled", "reason": "  "}, "refuse:override-not-honored"),
    ({"state": "off", "reason": "x"}, "refuse:override-not-honored"),
    ({"state": ["disabled"], "reason": "x"}, "refuse:override-not-honored"),
    ({"state": "disabled", "reason": 5}, "refuse:override-not-honored"),
    (None, "refuse:override-not-honored"),
])
def test_override_shapes(tmp_path, ov, want):
    assert _ask(tmp_path, {"role": "collector", "service_overrides": {UNIT: ov}}) == want


def test_a_waiver_on_the_service_names_the_wrong_unit(tmp_path):
    got = _ask(tmp_path, {"role": "collector", "service_overrides": {
        "meshforge-backup.service": {"state": "disabled", "reason": "x"}}})
    assert got.startswith("refuse:override-names-meshforge-backup.service")


def test_no_role_still_answers(tmp_path):
    assert _ask(tmp_path, {}) == "arm:no-role"
    assert _ask(tmp_path, {"service_overrides": {UNIT: {"state": "disabled", "reason": "x"}}}) \
        == "keep-off:waived:disabled"


def test_unreadable_inputs_still_answer(tmp_path):
    home = tmp_path / "home" / ".config" / "meshforge"
    home.mkdir(parents=True)
    (home / "deployment.json").write_text("{torn,")
    assert _ask(tmp_path) == "refuse:deployment-unreadable"
    assert _ask(tmp_path, {"role": "colector"}) == "refuse:unknown-role-colector"
    assert _ask(tmp_path, {"role": "collector", "service_overrides": []}) == \
        "refuse:service-overrides-not-a-map"


def test_a_non_string_reason_no_longer_crashes_plan_either():
    import sys
    for _p in (REPO / "scripts", REPO / "src"):
        if str(_p) not in sys.path:
            sys.path.insert(0, str(_p))
    import provision_role as mod
    for ov in ({"state": "disabled", "reason": 5}, {"state": "disabled", "reason": ["x"]},
               {"state": ["disabled"], "reason": "x"}):
        assert mod._honored_override_state(ov) is None
