#!/usr/bin/env bash
# Behavior test for honest_status.sh's SUITE leg.
#
# 2026-12-14: the leg no longer runs pytest itself — it runs
# `scripts/run_suite.sh --wait` (operator 12-14: "route honest_status through
# run_suite.sh"). Its own pytest kept a ~1.1 GB basetemp in /tmp (a RAM tmpfs)
# after every run, raced any other suite on the box, and could not see a
# mid-run tree edit. The launcher owns all three now; this gate's job shrinks
# to mapping the launcher's verdict honestly:
#   exit 0 + PASS  -> PASS        exit 1 + FAIL -> FAIL
#   exit 2 UNKNOWN, 3 refused, 5 VOID, anything else, or an exit code that
#   disagrees with the verdict word -> UNKNOWN (never a pass).
# pytest's own output classification (the 2026-07-28 lost-exit-code flap,
# INTERNALERROR, no-summary) is pinned where it now lives:
# tests/test_pytest_verdict.sh + tests/test_run_suite.py.
#
# Drives the REAL script with a stub launcher (HS_RUN_SUITE) whose verdict
# line, exit code and log are set independently. A real launcher here would
# start a systemd unit — never from inside the suite.
set -u
# Pin ambient state (2026-09-07): a caller that exported an override — a full
# honest_status run under HONEST_BOXES drives this very suite — made the
# SSOT cases here fail, and an exported marker path was overwritten mid-suite.
unset HONEST_BOXES MESHFORGE_FLEET_HOSTS FLEET_HOSTS HONEST_VERDICT_PATH HONEST_VERDICT_HISTORY HONEST_WD_PATH HONEST_WD_STALE_S
unset MF_PYTEST_PY MF_REPO_ROOT
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../scripts/honest_status.sh"
REAL_PYTHON3="$(command -v python3)"; export REAL_PYTHON3
fails=0

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
SB="$TMP/bin"; mkdir -p "$SB"

# Fake repo — the real one's venv/bin/python is absolute and would route
# around any PATH stub (see test_honest_status_preserve.sh).
FAKE_REPO="$TMP/repo"; mkdir -p "$FAKE_REPO/tests" "$FAKE_REPO/scripts"
printf 'import sys\nsys.exit(0)\n' > "$FAKE_REPO/scripts/lint.py"

# A python3 that would betray a direct pytest call: the leg must not run one.
cat > "$SB/python3" <<'EOF'
#!/usr/bin/env bash
for a in "$@"; do
  if [ "$a" = "pytest" ]; then echo "__DIRECT_PYTEST__" >> "$FAKE_DIRECT"; echo "9 passed in 1.00s"; exit 0; fi
done
exec "$REAL_PYTHON3" "$@"
EOF
for c in gh ssh curl; do printf '#!/usr/bin/env bash\nexit 1\n' > "$SB/$c"; done

# The stub launcher: the same stdout/stderr/exit shape as run_suite.sh --wait.
RS="$TMP/run_suite.sh"
cat > "$RS" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" > "$FAKE_RS_REC.args"
printf 'MF_REPO_ROOT=%s\nMF_PYTEST_PY=%s\n' "${MF_REPO_ROOT:-}" "${MF_PYTEST_PY:-}" > "$FAKE_RS_REC.env"
if [ "${FAKE_RS_RC}" = 3 ]; then
  echo "run_suite: REFUSED — a suite is running (holds /x/.run.lock)" >&2; exit 3
fi
d="$FAKE_RS_STATE/20261214-000000-1"; mkdir -p "$d"
printf '%b' "${FAKE_RS_LOG:-}" > "$d/log"
echo "run_suite: id=20261214-000000-1  verdict: $d/verdict  log: $d/log" >&2
[ -n "${FAKE_RS_OUT:-}" ] && echo "$FAKE_RS_OUT"
exit "$FAKE_RS_RC"
EOF
chmod +x "$SB"/* "$RS"

FAKE_HOME="$TMP/home"; mkdir -p "$FAKE_HOME"
export FAKE_DIRECT="$TMP/direct" FAKE_RS_REC="$TMP/rs" FAKE_RS_STATE="$TMP/state"

run() {  # $1 = launcher rc, $2 = verdict line, $3 = log body
  PATH="$SB:$PATH" HOME="$FAKE_HOME" XDG_STATE_HOME="" HONEST_BOXES="hs-dummy" \
    MESHFORGE_REPO="$FAKE_REPO" HS_RUN_SUITE="${HS_RUN_SUITE_OVERRIDE:-$RS}" \
    FAKE_RS_RC="$1" FAKE_RS_OUT="$2" FAKE_RS_LOG="${3:-}" \
    bash "$SCRIPT" 2>&1 | grep "full suite"
}

check() { if [ -n "$2" ]; then echo "PASS: $1"; else echo "FAIL: $1"; fails=1; fi; }
# Match the VERDICT COLUMN (colour code + word), never a word in the reason.
is() { printf '%s' "$1" | grep -q "full suite.*$2"; }
PASSC="$(printf '\033')\[32mPASS"; FAILC="$(printf '\033')\[31mFAIL"; UNKC="$(printf '\033')\[33mUNKNOWN"

# ── the green path, and it goes THROUGH the launcher ──────────────────────
out="$(run 0 'PASS 35610 passed, 0 FAILED/ERROR')"
check "launcher PASS (exit 0) => PASS" "$(is "$out" "$PASSC" && echo ok)"
check "  ...and the launcher's reason is quoted" "$(echo "$out" | grep -q '35610 passed' && echo ok)"
check "  ...and pytest was NOT run directly by the gate" "$([ ! -e "$FAKE_DIRECT" ] && echo ok)"
check "  ...launched with --wait" "$(grep -q -- '--wait' "$FAKE_RS_REC.args" && echo ok)"
check "  ...on the gate's REPO (MF_REPO_ROOT)" "$(grep -qx "MF_REPO_ROOT=$FAKE_REPO" "$FAKE_RS_REC.env" && echo ok)"
check "  ...with the gate's interpreter (MF_PYTEST_PY)" "$(grep -qx 'MF_PYTEST_PY=python3' "$FAKE_RS_REC.env" && echo ok)"

# ── proven bad ────────────────────────────────────────────────────────────
out="$(run 1 'FAIL 1 failed, 10 passed' 'FAILED tests/t.py::test_x - boom\n')"
check "launcher FAIL (exit 1) => FAIL" "$(is "$out" "$FAILC" && echo ok)"

# ── every not-a-verdict is UNKNOWN ────────────────────────────────────────
out="$(run 2 'UNKNOWN interrupted (SIGINT/SIGTERM or RuntimeMaxSec) — not a verdict')"
check "launcher UNKNOWN (exit 2) => UNKNOWN" "$(is "$out" "$UNKC" && echo ok)"
out="$(run 5 'VOID the tree changed during the run — re-run')"
check "launcher VOID (exit 5) => UNKNOWN, not FAIL" "$(is "$out" "$UNKC" && echo ok)"
check "  ...and says VOID" "$(echo "$out" | grep -q 'VOID' && echo ok)"
out="$(run 3 '')"
check "launcher refused (exit 3) => UNKNOWN" "$(is "$out" "$UNKC" && echo ok)"
check "  ...naming why it was refused" "$(echo "$out" | grep -q 'REFUSED' && echo ok)"
out="$(run 0 '')"
check "exit 0 with NO verdict line => UNKNOWN, not PASS" "$(is "$out" "$UNKC" && echo ok)"
out="$(run 0 'FAIL 1 failed')"
check "exit 0 beside a FAIL verdict (disagreement) => not PASS" "$(is "$out" "$PASSC" || echo ok)"
out="$(run 1 'PASS 10 passed')"
check "exit 1 beside a PASS verdict (disagreement) => not PASS" "$(is "$out" "$PASSC" || echo ok)"
out="$(run 7 'PASS 10 passed')"
check "an exit code outside the contract => UNKNOWN" "$(is "$out" "$UNKC" && echo ok)"

# ── a missing launcher is blindness, never green ──────────────────────────
out="$(HS_RUN_SUITE_OVERRIDE=/nonexistent/run_suite.sh run 0 'PASS 9 passed')"
check "a missing launcher reads UNKNOWN" "$(is "$out" "$UNKC" && echo ok)"
check "  ...and says the suite did not run" "$(echo "$out" | grep -q 'run_suite.sh' && echo ok)"
check "  ...and the gate did not fall back to its own pytest" "$([ ! -e "$FAKE_DIRECT" ] && echo ok)"

# ── non-green runs preserve the launcher's log for forensics ─────────────
logf="$FAKE_HOME/.local/state/meshforge/hs_failures/last_failure.log"
rm -f "$logf"
run 1 'FAIL 1 failed' 'FAILED tests/t.py::test_preserved - boom\n' >/dev/null
check "a FAIL run preserves the launcher's pytest log" \
  "$(grep -q 'test_preserved' "$logf" 2>/dev/null && echo ok)"
run 0 'PASS 9 passed' '9 passed\n' >/dev/null
check "  ...and a later green run does not clobber it" \
  "$(grep -q 'test_preserved' "$logf" 2>/dev/null && echo ok)"

echo "---"
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; else echo "FAILED"; exit 1; fi
