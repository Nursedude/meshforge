"""scripts/drill_end.py: the drills judge the map and the logs (DRILL-END)."""
import importlib.util
from pathlib import Path

import pytest

from src.utils.map_source_reasons import SOURCE_REASON_STATE

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("drill_end", ROOT / "scripts" / "drill_end.py")
de = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(de)
PAGE = "<title>Network Map - MeshForge</title>"


def _legs(radio, mqtt, **more):
    d = {k: {"reason_if_zero": r, "attempted": n, "yielded": n}
         for k, (r, n) in {"meshtasticd": radio, "mqtt": mqtt, **more}.items()}
    return {"source_diagnostics": d}


@pytest.mark.parametrize("radio,mqtt,want", [
    (("ok", 242), ("unreachable", 0), de.OK),                      # moc4, 2026-12-30
    (("deferred_to_gateway", 0), ("ok", 32), de.OK),               # moc, a gateway
    (("deferred_to_gateway", 0), ("unreachable", 0), de.BLIND),
    (("stale_cached", 9), ("unreachable", 0), de.BLIND),           # held, not heard
    (("deferred_to_gateway", 0), ("no_data", 0), de.QUIET),        # a new gateway
    (("auth_failed", 9), ("unreachable", 0), de.BAD),              # a word nobody knows
    ((None, 0), ("unreachable", 0), de.BAD),                       # no reason given
])
def test_only_this_boxs_own_mesh_counts(radio, mqtt, want):
    public = {"meshcore_public": ("ok", 80940)}                    # never enough
    assert de.judge_map(PAGE, _legs(radio, mqtt, **public))[0] == want


@pytest.mark.parametrize("page,props", [("<title>nginx</title>", _legs(("ok", 5), ("ok", 5))),
                                        (PAGE, None), (PAGE, {}), (PAGE, {"source_diagnostics": {}})])
def test_a_wrong_page_or_no_diagnosis_is_bad(page, props):
    assert de.judge_map(page, props)[0] == de.BAD


def test_every_reason_the_map_knows_is_placed():
    says_fine = {r for r, state in SOURCE_REASON_STATE.items() if state == "ok"}
    assert de.SAYS_FINE == says_fine
    assert de.SAYS_BLIND == set(SOURCE_REASON_STATE) - says_fine


def test_an_old_picture_is_not_a_working_map():
    assert de.judge_map(PAGE, _legs(("ok", 5), ("ok", 5)), 901, 900)[0] == de.BAD


def test_a_map_that_does_not_answer_is_bad(monkeypatch):
    monkeypatch.setattr(de, "URL", "http://127.0.0.1:9")
    assert de.main(["map", "0"]) == de.BAD


@pytest.mark.parametrize("rows,want", [
    ([("a", "started\n")], de.OK), ([], de.UNKNOWN), ([("a", "x"), ("b", None)], de.UNKNOWN),
    ([("a", "x"), ("b", " \n")], de.BAD), ([("a", None), ("b", "")], de.BAD),
    ([("a", "x\nTraceback (most recent call last):\n")], de.BAD),
    ([("a", "Traceback (most recent call last):\nBrokenPipeError: [Errno 32]\n")], de.OK),
    ([("a", "Traceback (most recent call last):\n" * 2 + "BrokenPipeError: [Errno 32]\n")], de.BAD),
    ([("a", "Traceback (most recent call last):\nKeyError: 1\nBrokenPipeError: [Errno 32]\n")], de.BAD),
])
def test_a_running_service_without_a_readable_log_is_not_fine(rows, want):
    assert de.judge_logs(rows)[0] == want


def test_a_fault_from_before_this_start_is_not_its_own():
    """moc, 2026-12-30: rnsd's file held Tracebacks from August, rnsd ran since 12-14."""
    at = de.time.mktime((2026, 12, 14, 20, 59, 55, 0, 0, -1))
    old = "[2026-08-15 12:21:20] [Error] Traceback (most recent call last):\n"
    assert de.since(old, at) == ""
    assert de.since(old + "[2026-12-14 20:59:55] [Notice] up\nmore\n", at) == "[2026-12-14 20:59:55] [Notice] up\nmore\n"
    assert de.since(f"{int(at) - 9}: old\n{int(at)}: new\n", at) == f"{int(at)}: new\n"


@pytest.mark.parametrize("name", ["stranger_drill.yml", "upgrade_drill.yml"])
def test_both_drills_look_at_what_the_user_gets(name):
    """Each shell step parses; the END checks and their planted faults are all there."""
    import subprocess
    import yaml
    steps = [s for j in yaml.safe_load((ROOT / ".github/workflows" / name).read_text())["jobs"].values()
             for s in j["steps"] if "run" in s]
    for s in steps:
        script = de.re.sub(r"\$\{\{.*?\}\}", "X", s["run"])
        r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, (s["name"], r.stderr)
    text = "\n".join(s["run"] for s in steps)
    for need in ("scripts/drill_sim_radio.sh", "scripts/drill_end.py", '"map 180" end_map.log', "logs end_logs.log",
                 "end_map_no_radio.log", "end_map_stopped.log", "end_logs_silent.log", "scripts/validate_nomadnet_reply.py"):
        assert need in text, need


@pytest.mark.parametrize("gateway, given, want", [
    ("yes", "", "--force-native"), ("yes", "--role noc", "--role noc --force-native"),
    ("yes", "--force-native", "--force-native"), ("", "", ""), ("", "--role noc", "--role noc")])
def test_a_gateway_drill_always_installs_the_real_radio_program(tmp_path, gateway, given, want):
    """The install step as it runs: a gateway drill without --force-native can only fail."""
    import subprocess
    import yaml
    steps = yaml.safe_load((ROOT / ".github/workflows/stranger_drill.yml").read_text())["jobs"]["drill"]["steps"]
    step, = [s for s in steps if "scripts/install_noc.sh" in s.get("run", "")]
    inputs = {"installer_args": given, "gateway": gateway}
    fill = lambda t: de.re.sub(r"\$\{\{ inputs\.(\w+) \}\}", lambda m: inputs[m[1]], t)  # noqa: E731
    (tmp_path / "docker").write_text('#!/bin/sh\nfor a; do last=$a; done\necho "RAN $last"\n')
    (tmp_path / "docker").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "GITHUB_ENV": str(tmp_path / "env"),
           **{k: fill(v) for k, v in step.get("env", {}).items()}}
    subprocess.run(["bash", "-e", "-c", fill(step["run"])], cwd=tmp_path, env=env, check=True,
                   capture_output=True, timeout=30)
    ran = (tmp_path / "install.log").read_text()
    assert ran.split("install_noc.sh", 1)[1].split("</dev/null")[0].split() == want.split()


def test_the_drill_radio_reads_its_config_and_never_runs_on_a_real_box():
    """With -s meshtasticd reads no config: no web server, so no reply could go out."""
    sh = (ROOT / "scripts/drill_sim_radio.sh").read_text()
    assert sh.index("start -h ") < sh.index("start -s") and "Module: sim" in sh
    assert sh.index("[ -f /.dockerenv ]") < sh.index("systemctl stop")
