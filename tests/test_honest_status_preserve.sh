#!/usr/bin/env bash
# Behavior test for the honest_status.sh suite-failure preservation (2026-07-11,
# MeshAnchor GH #144 follow-up, ported to MeshForge for parity). Drives the REAL
# script with a fake `python3` that injects a pytest failure, and asserts:
#   1. the failing run's log is preserved to a durable (non-/tmp) path,
#   2. the failing test id is surfaced in the output line,
#   3. a subsequent GREEN run does NOT clobber the preserved failure log.
# Fleet legs are neutralised (dummy box + ssh/curl/gh stubs → UNKNOWN, offline).
set -u
# Pin ambient state (2026-09-07): a caller that exported an override — a full
# honest_status run under HONEST_BOXES drives this very suite — made the
# SSOT cases here fail, and an exported marker path was overwritten mid-suite.
unset HONEST_BOXES MESHFORGE_FLEET_HOSTS FLEET_HOSTS HONEST_VERDICT_PATH HONEST_VERDICT_HISTORY HONEST_WD_PATH HONEST_WD_STALE_S
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../scripts/honest_status.sh"
STATE_SUBDIR="meshforge"
REAL_PYTHON3="$(command -v python3)"; export REAL_PYTHON3
fails=0

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
SB="$TMP/bin"; mkdir -p "$SB"
# 2026-12-14: the suite leg runs scripts/run_suite.sh --wait, not pytest. The
# stub launcher below writes a fake pytest log and classifies it with the REAL
# pytest_verdict.sh (as run_suite's inner does), so the failing id that reaches
# the output line still comes from the real classifier, not from this stub.
REAL_VERDICT="$HERE/../scripts/pytest_verdict.sh"; export REAL_VERDICT
cat > "$TMP/run_suite.sh" <<'EOF'
#!/usr/bin/env bash
d="$FAKE_RS_STATE/$$"; mkdir -p "$d"
if [ "${FAKE_PYTEST_FAIL:-1}" = "1" ]; then
  { echo "FAILED tests/test_fake_flake.py::test_timing_race - AssertionError: injected"
    echo "1 failed, 42 passed in 3.00s"; } > "$d/log"; prc=1
else
  echo "43 passed in 3.00s" > "$d/log"; prc=0
fi
v="$("$REAL_VERDICT" --log "$d/log" --rc "$prc")"; vrc=$?
echo "run_suite: id=$$  verdict: $d/verdict  log: $d/log" >&2
printf '%s %s\n' "$(printf '%s' "$v" | cut -f1)" "$(printf '%s' "$v" | cut -f2-)"
exit "$vrc"
EOF
chmod +x "$TMP/run_suite.sh"
export FAKE_RS_STATE="$TMP/state"
# offline stubs so the fleet/CI legs report UNKNOWN fast (no network/ssh).
for c in gh ssh curl; do printf '#!/usr/bin/env bash\nexit 1\n' > "$SB/$c"; done
chmod +x "$SB"/*

FAKE_HOME="$TMP/home"; mkdir -p "$FAKE_HOME"
logf="$FAKE_HOME/.local/state/$STATE_SUBDIR/hs_failures/last_failure.log"

# A FAKE repo, not the real one (2026-07-28). honest_status resolves its
# interpreter to "$REPO/venv/bin/python" when that exists (49c0b703, the
# consumer-of-record port) — an ABSOLUTE path, which routes straight around
# this harness's PATH stub. From that commit until now the fake pytest was
# never invoked, so 4 of the 5 assertions below could not pass and this file
# was a dead test. It went unnoticed because nothing ran it: it is a .sh and
# pytest only collects test_*.py (now wired up by test_honest_status_shell.py).
FAKE_REPO="$TMP/repo"; mkdir -p "$FAKE_REPO/tests" "$FAKE_REPO/scripts"
printf 'import sys\nsys.exit(0)\n' > "$FAKE_REPO/scripts/lint.py"

run() {  # $1 = FAKE_PYTEST_FAIL
  PATH="$SB:$PATH" HOME="$FAKE_HOME" XDG_STATE_HOME="" HONEST_BOXES="hs-test-dummy" \
    MESHFORGE_REPO="$FAKE_REPO" HS_RUN_SUITE="$TMP/run_suite.sh" \
    FAKE_PYTEST_FAIL="$1" bash "$SCRIPT" 2>&1
}

check() { if [ -n "$2" ]; then echo "PASS: $1"; else echo "FAIL: $1"; fails=1; fi; }

out_fail="$(run 1)"
check "persistent failure log written (not /tmp)" "$([ -f "$logf" ] && echo ok)"
check "preserved log holds the FAILED traceback" "$(grep -q 'test_timing_race' "$logf" 2>/dev/null && echo ok)"
check "output line surfaces the failing test id" "$(echo "$out_fail" | grep -q 'test_timing_race' && echo ok)"

before="$(cat "$logf" 2>/dev/null)"
out_ok="$(run 0)"
after="$(cat "$logf" 2>/dev/null)"
check "green run leaves the failure log intact" "$([ -f "$logf" ] && [ "$before" = "$after" ] && echo ok)"
check "green run reports the suite as passing" "$(echo "$out_ok" | grep -Eq 'full suite.*(exit 0|passed)' && echo ok)"

# ── the harness must prove it STUBBED — the failure mode is silence ──────
# This file already uses a FAKE_REPO precisely because honest_status prefers
# $REPO/venv/bin/python, an ABSOLUTE path that routes around the PATH stub
# (49c0b703: 4 of 5 assertions could not pass, and nobody noticed for weeks
# because nothing ran this file). The MA twin still had that defect on
# 2026-07-29 — found running THREE real nested pytest suites instead of the
# fixture. A harness whose stub can be bypassed must SAY so, not go quiet.
check "the stub launcher was actually invoked (stub not bypassed)" \
  "$(ls "$FAKE_RS_STATE" 2>/dev/null | grep -q . && echo ok)"

echo "---"
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; else echo "FAILED"; exit 1; fi
