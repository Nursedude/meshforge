"""Run tests/test_pytest_tmp_prune.sh under pytest (2026-12-12).

The prune's 140+ shell checks were never run by CI or the full suite — only
by hand — so a regression (e.g. the session-layout blindness found 12-12:
tmpfs at 86% while the cron said "OK — pruned 0") could land green. This
wrapper makes CI and every full suite run them. The shell suite sandboxes
itself (mktemp -d, HOME/CRON_VERDICT_LOG/CLAUDE_TMP_BASE inside it).
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).with_name("test_pytest_tmp_prune.sh")

# ONE budget for both caps (honest_failure_modes #5). CI runs every test
# under --timeout=30; this 206-check shell suite takes ~21 s here and crossed
# 30 s on a CI runner (run 49169803398, a7c37198) after the 12-13 husk +
# not-judged checks — a HEALTHY suite failed as a hang. The marker beats the
# CLI flag (as tests/test_honest_status_shell.py does); the subprocess
# timeout stays the real hang guard, inside it.
_SUITE_BUDGET_S = 120


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.timeout(_SUITE_BUDGET_S + 30)
def test_pytest_tmp_prune_shell_suite_passes():
    env = {**os.environ, "PY": sys.executable}   # review 12-12: not bare python3
    r = subprocess.run(["bash", str(SUITE)], capture_output=True, text=True, env=env,
                       timeout=_SUITE_BUDGET_S)
    fails = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    assert r.returncode == 0 and "ALL PASS" in r.stdout, (
        f"rc={r.returncode}; failing checks: {fails[:20]}; "
        f"stderr tail: {r.stderr[-500:]}")
