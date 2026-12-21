#!/usr/bin/env bash
# honest_status.sh — operator-owned verification gate.
#
# Re-checks the dev + fleet state from EXTERNAL ground truth so you never
# have to trust an AI summary. Born 2026-06-15 from the "AI is convincing me
# things are good and that's not true" concern: the AI asserts green; THIS
# re-derives it from systems the AI (and the local harness) can't fabricate —
# GitHub CI, git SHAs over ssh, the live HTTP API, real test/lint exit codes.
#
# Two tiers, kept distinct so `exit 0` stays meaningful:
#   VERIFICATION — CI, fleet SHA, full suite, lint, live-honesty, watchdog
#     WEDGE. A FAIL here means the code/deploy I claimed is not green.
#   FLEET WARNINGS — watchdog DEGRADED signals. Real conditions, surfaced
#     LOUD, but not necessarily this code's fault (e.g. a remote node
#     flapping); they do not by themselves fail the verification verdict.
#
# Cardinal rule (honest_failure_modes #2): UNKNOWN (box unreachable, gh not
# authenticated, endpoint absent) is NEVER counted as PASS — unobservable is
# not healthy. A WARN is never hidden — it is printed and counted in the
# summary, so `exit 0` never means "nothing is wrong", only "code+deploy
# verified; read the warnings".
#
#   exit 0 = all verification PASSED, nothing UNKNOWN (warnings surfaced)
#   exit 1 = a verification check FAILED (incl. a watchdog WEDGE) — not green
#   exit 2 = no failures but something couldn't be verified — NOT green
#   --strict promotes WARNINGS to failures (exit 1) for "nothing may be wrong"
#
# Usage:
#   bash scripts/honest_status.sh             # full (runs the local suite, ~3 min)
#   bash scripts/honest_status.sh --quick     # skip the local suite (UNKNOWN for it)
#   bash scripts/honest_status.sh --strict    # fleet warnings also fail the gate
#   HONEST_BOXES="moc moc1" bash scripts/honest_status.sh   # override fleet list
set -u

REPO="${MESHFORGE_REPO:-/opt/meshforge}"

# Fleet box list — DERIVED from the same `fleet_hosts` SSOT that fleet_pull.sh
# and fleet_dup_collector read, never a second hardcode.
#
# It WAS a second hardcode ("moc moc1 moc2 moc3 moc5") and it drifted exactly
# as honest_failure_modes #5 predicts (two consumers of one artifact, two
# independent constants): fleet_hosts grew to 8 boxes while this list stayed at
# 5, so the gate printed "fleet SHA drift PASS 5/5" — which READS as whole-fleet
# coverage — while moc4, kiai and meshanchor-server were never checked at all,
# and the manager box checked no box but its own repo (2026-07-28).
#
# Self is appended: the manager runs a watchdog and a map too, and fleet_hosts
# deliberately omits it (there is no ssh to self), so it was unrepresented in
# every fleet leg. Provenance is PRINTED below — a narrowed list must never be
# able to masquerade as the whole fleet again.
SELF="$(hostname 2>/dev/null || echo localhost)"
# Resolution comes from the ONE sourceable resolver that fleet_pull.sh also
# uses — including the per-repo `fleet_hosts.<repo-basename>` tier. This WAS a
# hand-copy of fleet_pull.sh's chain held identical by a comment, and the two
# copies already disagreed (HOME defaulting, comment parsing) — the exact
# two-consumers-two-constants drift the box list exists to end, one tier up
# (honest_failure_modes #5; 2026-07-28 review). A missing lib falls through to
# the SELF-ONLY branch below, which is loud and never eligible for fleet PASS.
_HS_CODEPATHS="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)/lib/code_paths.sh"
[ -r "$_HS_CODEPATHS" ] || { echo "honest_status: missing $_HS_CODEPATHS" >&2; exit 3; }
. "$_HS_CODEPATHS"
_HS_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)/lib/fleet_hosts.sh"
_hs_resolved=0
# r8 review #3/#4: the rc says WHICH absence this is. Unset first, so a
# parent's exported FLEET_HOSTS_* can never speak for a resolve that did
# not run here.
unset FLEET_HOSTS_FILE FLEET_HOSTS_LIST FLEET_HOSTS_ERROR FLEET_HOSTS_WHY
_hs_rrc="not run"
if [ -f "$_HS_LIB" ]; then
  . "$_HS_LIB"   # sourced always: the twin leg uses it too
  # HONEST_BOXES overrides the list: don't resolve (one python start saved,
  # and no refusal line on stderr about a list this run does not use — r10).
  if [ -z "${HONEST_BOXES:-}" ]; then
    _hs_rrc=0; fleet_hosts_resolve "$REPO" || _hs_rrc=$?
    [ "$_hs_rrc" = 0 ] && _hs_resolved=1
  fi
fi
if [ -n "${HONEST_BOXES:-}" ]; then
  BOXES="$HONEST_BOXES"; BOXES_SRC="HONEST_BOXES override"; FLEET_SSOT=1
elif [ "$_hs_resolved" = 1 ]; then
  _hf="$FLEET_HOSTS_FILE"
  _hs_listed="$(printf '%s\n' "$FLEET_HOSTS_LIST" | tr '\n' ' ' | tr -s ' ' | sed 's/^ *//; s/ *$//')"
  BOXES="$(printf '%s %s' "$_hs_listed" "$SELF" | tr -s ' ' | sed 's/^ *//; s/ *$//')"
  if [ -z "$_hs_listed" ]; then
    # The file EXISTS but lists nobody (empty, or every line commented out).
    # Treating that as a found SSOT left BOXES = self while the fleet legs
    # stayed eligible for PASS — the same "one box reported as whole-fleet
    # coverage" defect as the SELF-ONLY path, entered through a different
    # door. fleet_pull.sh:66 already refuses this case out loud ("refusing
    # the silent no-op"); the gate that VERIFIES a deploy must not be laxer
    # than the tool that PERFORMS it (2026-07-28 review residual).
    BOXES_SRC="$_hf has no hosts listed — fleet legs cover 1 box (self)"
    FLEET_SSOT=0
  else
    BOXES_SRC="$_hf + self"; FLEET_SSOT=1
  fi
else
  # No SSOT reachable. Check what we CAN (self) and say so — inventing a fleet
  # list here is how the 5-box lie happened. Narrow is fine; narrow that reads
  # as complete is not.
  #
  # FLEET_SSOT=0 is what makes that last sentence ENFORCED rather than merely
  # printed: the fleet legs below refuse to emit PASS in this state. Printing
  # the provenance told the truth in a line the exit code ignored — and every
  # box that is not the manager lands here, because fleet_hosts is authored on
  # the manager and mirrored nowhere (verified 2026-07-28: moc/moc1/moc3 have
  # no such file). The gate was self-certifying on 8 of 9 boxes.
  if [ -n "${FLEET_HOSTS_ERROR:-}" ]; then
    # r7f F6: the list EXISTS (or cannot be checked) — "not found" would send
    # the operator to create a file that is already there.
    BOXES="$SELF"; BOXES_SRC="SELF ONLY — $FLEET_HOSTS_ERROR; fleet legs cover 1 box"
  elif [ "$_hs_rrc" = 1 ]; then
    # r8 review #3: the resolver's own words (a set override pointing
    # nowhere, or which tiers it checked), not a guess.
    BOXES="$SELF"; BOXES_SRC="SELF ONLY — ${FLEET_HOSTS_WHY:-no fleet_hosts found}; fleet legs cover 1 box"
  else
    # r8 review #4: the resolver never answered (lib missing / rc $_hs_rrc).
    BOXES="$SELF"; BOXES_SRC="SELF ONLY — the fleet_hosts resolver did not run ($_HS_LIB, rc $_hs_rrc) — fleet unknown; fleet legs cover 1 box"
  fi
  FLEET_SSOT=0
fi

# Dedup, order-preserving. Self is appended unconditionally above, so a
# fleet_hosts that already lists this box counted it TWICE — inflating btotal
# and checking the same box twice in the conf_rate leg (drilled 2026-07-28:
# "<self>:0.000 <self>:0.000", "3/3" for two boxes). The manager's file
# omits self by convention, but that is a comment header, not a guarantee, and
# it describes the MANAGER's file only. Applied to every source, so a host
# listed twice in the SSOT is also one box: a count the gate prints as coverage
# must never be inflatable by a duplicate line.
BOXES="$(printf '%s\n' $BOXES | awk 'NF && !seen[$0]++' | tr '\n' ' ' | sed 's/ *$//')"
# Declared posture (2026-09-01, DORMANT arc): a box the operator switched OFF
# on purpose is neither drifted nor unreachable — it is reported as
# `<box>:dormant`, taken out of the fleet legs' denominators, and never lets
# a leg read PASS about it. Absent/broken declaration = every box checked.
_HP_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)/lib/fleet_posture.sh"
if [ -f "$_HP_LIB" ]; then . "$_HP_LIB"; fleet_posture_read "$REPO"; fi
if ! command -v fleet_posture_is_silent >/dev/null 2>&1; then
  # The lib did not source (absent, unreadable, broken). Every call site wraps
  # the predicate in `2>/dev/null`, which turned rc 127 into "not dormant" for
  # every box SILENTLY (finding 24, 2026-09-09). Same safe default — watch
  # everything — but declared once, out loud, in the posture note below.
  fleet_posture_is_silent() { return 1; }
  FLEET_POSTURE_STATUS="posture-lib-missing"
fi
# ONE reader for the note (scripts/lib/fleet_posture.sh) so this script and any
# other consumer cannot disagree about what a posture "in effect" means -- and
# so the empty-but-declared case is testable without running this whole script.
if command -v fleet_posture_summary >/dev/null 2>&1; then
  _hp_note="$(fleet_posture_summary)"
else
  _hp_note="; POSTURE FILE NOT USABLE (${FLEET_POSTURE_STATUS:-reader-missing}) — every box checked"
fi

# Peers = every box that is NOT this one. The SHA-drift leg must use this, not
# BOXES: it compares a box's `rev-parse HEAD` against $HEADFULL, which this
# script derived from THIS box's repo, so for self the comparison is a
# tautology that cannot fail. Counting it padded both sides of the ratio with a
# guaranteed match ("9/9" where 8 boxes were real evidence), and on the
# SELF-ONLY path it WAS the whole leg — "fleet SHA drift PASS 1/1", a green
# verdict from zero external evidence (2026-07-28 review).
#
# Self stays in BOXES for the watchdog and conf_rate legs: those read real
# local state that no other box reports, and the manager was genuinely
# unrepresented there before. Vacuous is not the same as redundant.
PEERS="$(printf '%s\n' $BOXES | grep -vxF "$SELF" | tr '\n' ' ' | sed 's/ *$//')"

# Run a command on a box: locally when it IS this box (there is no ssh to
# self), over ssh otherwise. Callers pass ONE command string, as before.
run_on() {
  _rb="$1"; shift
  if [ "$_rb" = "$SELF" ]; then bash -c "$*" 2>/dev/null
  else $SSH "$_rb" "$*" 2>/dev/null; fi
}
# Watchdog state path — overridable (HONEST_WD_PATH) ONLY so the gate's own
# severity logic can be exercised end-to-end against fixtures; production is
# the default. Never point this at production fixtures.
WD_PATH="${HONEST_WD_PATH:-/var/lib/meshforge/watchdog.json}"
RUN_TESTS=1
STRICT=0
for arg in "$@"; do
  case "$arg" in
    --quick)  RUN_TESTS=0 ;;
    --strict) STRICT=1 ;;
  esac
done

SSH="ssh -o ConnectTimeout=8 -o BatchMode=yes"

# Per-run scratch dir. These were FIXED names (/tmp/.hs_pytest, .hs_lint,
# .hs_ci.json) — honest_failure_modes #8, "fixed tmp names are a collision,
# not a convention". Two honest_status runs overlapping (a cron run and a
# manual one, or the suite leg running a test that itself drives this script)
# interleaved their writes into one file, and the torn result made the suite
# leg report FAIL on an exit-0 run: a false NOT-GREEN from the gate whose
# whole job is to not lie about green. Observed 2026-07-28.
HS_TMP="$(mktemp -d -t honest_status.XXXXXX)"
# EXIT cleans up. INT/TERM clean up AND EXIT — never resume.
#
# A handler that only cleans lets bash RESUME the script with the scratch dir
# already deleted, so every later leg reads its log as missing and reports
# FAIL. Measured 2026-09-07: an interrupted run printed
#   full suite  UNKNOWN  log .../pytest.log unreadable — cannot classify
#   lint        FAIL     exit 1 —          (a direct lint run was exit 0)
# and closed with "proven not-green" on a green tree. That is the SECOND route
# into the false-NOT-GREEN above: 07-28 came through fixed tmp NAMES, this one
# through the interrupt handler. An interrupted check knows nothing, so the
# only honest answer is UNKNOWN (2) — never a FAIL it did not observe.
trap 'rm -rf "$HS_TMP"' EXIT
# A running suite launcher is TERM'd too: it stops the mf-suite unit, which
# otherwise outlives this gate and REFUSES every later launch (12-14 review).
trap '[ -n "${_hs_rs_pid:-}" ] && kill -TERM "$_hs_rs_pid" 2>/dev/null && wait "$_hs_rs_pid" 2>/dev/null; rm -rf "$HS_TMP"; printf "\nUNKNOWN: interrupted — scratch state removed, refusing to classify\n" >&2; exit 2' INT TERM HUP

# Consumer-of-record interpreter (calibrated_claims rule 7; ported from the
# MA twin 2026-07-19, where bare python3 had no pytest at all and the suite
# leg read a false shape): the services' ExecStart prefers $REPO/venv/bin/
# python when present, so the suite/lint legs must test THAT interpreter —
# its dependency set is the one the fleet actually runs. Falls back to
# system python3 (venv-less boxes). Gate-local JSON parsing stays python3.
PY="python3"
[ -x "$REPO/venv/bin/python" ] && PY="$REPO/venv/bin/python"
pass=0; fail=0; unknown=0; warns=0
ok()    { printf '  %-22s \033[32mPASS\033[0m    %s\n' "$1" "$2"; pass=$((pass+1)); }
bad()   { printf '  %-22s \033[31mFAIL\033[0m    %s\n' "$1" "$2"; fail=$((fail+1)); }
unk()   { printf '  %-22s \033[33mUNKNOWN\033[0m %s\n' "$1" "$2"; unknown=$((unknown+1)); }
warnf() { printf '  %-22s \033[33mWARN\033[0m    %s\n' "$1" "$2"; warns=$((warns+1)); }
# DISCLOSURE — a fact worth seeing that is NOT a verdict. Touches no counter and
# cannot move the exit code, on purpose: in a lab that exists to test/break/build,
# running-behind is the NORMAL state, so alarming on it would cry wolf every
# deploy and get tuned out. The failure mode is not HAVING drift, it is not being
# able to SEE it. Same treatment `accepted_blind_spots` gets in fleet_truth:
# surfaced as its own line, never averaged into a healthy-looking summary
# (honest_failure_modes #5).
disc()  { printf '  %-22s \033[36mNOTE\033[0m    %s\n' "$1" "$2"; }

HEAD=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "?")
HEADFULL=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo "?")
echo "honest_status — $REPO @ $HEAD  ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
echo "  fleet legs cover $(echo $BOXES | wc -w) box(es) — source: $BOXES_SRC"
echo

# 1. CI conclusion for the EXACT current HEAD (external, harness-immune).
#
# TWO sources, on purpose. `gh run list` is cheap, but it is a WINDOWED view of
# the Actions runs API, and that view transiently LAGS /commits/<sha>/check-runs
# in the minute after a run finishes — observed twice on 2026-09-03, on two
# different SHAs whose CI was complete and green both times. This leg used to
# read "absent from the listing" as "no CI run exists", so the check of record
# reported UNKNOWN over green work. That is the detector-defect class from its
# other side: a gate that cries UNKNOWN on healthy work gets tuned out, and then
# a REAL unknown has nowhere to stand out.
#
# So absence in the listing is never a verdict. It ESCALATES to the
# authoritative per-SHA endpoint, and only "absent from BOTH" is no-run-found.
#
# The states stay separate (honest_failure_modes #1 — a degraded value must not
# overlap the healthy domain): query-failed, unparseable, absent-from-both,
# still-running, and a real conclusion each say their own thing. "The query
# broke" must NEVER render as "you haven't pushed yet" — that reading sends you
# to look at your git remote instead of your credentials.
_ci_nwo() {   # owner/repo from the origin remote; ssh and https forms both
  local u
  u=$(git -C "$REPO" config --get remote.origin.url 2>/dev/null) || return 1
  [ -n "$u" ] || return 1
  u=${u%.git}
  printf '%s\n' "$u" | awk -F'[/:]' 'NF>1 {print $(NF-1)"/"$NF}'
}

# The CI workflow's `name:` in .github/workflows/ci.yml — pinned equal by
# tests/test_honest_status_ci_workflow_name.py (two consumers, one constant).
# BOTH sources below judge ONLY this workflow's run (2026-11-25: a manual
# stranger-drill run on the same sha was reported as "CI success"; review r1:
# the old /check-runs fallback mixed EVERY workflow's jobs — the same false
# green one hop later, and a scheduled drill could turn a green head red).
CI_WORKFLOW_NAME="CI"

# The per-SHA view, NOT windowed: /actions/runs?head_sha=<sha>, filtered to
# the CI workflow by name (one rule with the listing). Echoes exactly one state:
#   HIT success <n> | HIT failure <names> | PENDING <names> | NONE | FAIL <why>
_ci_check_runs() {
  local nwo
  nwo=$(_ci_nwo) || { echo "FAIL cannot-resolve-owner/repo-from-origin"; return 0; }
  if ! gh api "repos/$nwo/actions/runs?head_sha=$HEADFULL&per_page=100" \
        >"$HS_TMP/ci_cr.json" 2>"$HS_TMP/ci_cr.err"; then
    echo "FAIL $(head -c 120 "$HS_TMP/ci_cr.err" | tr '\n' ' ')"; return 0
  fi
  HS_CR="$HS_TMP/ci_cr.json" HS_CI_WORKFLOW="$CI_WORKFLOW_NAME" python3 - <<'PY'
import json, os
try:
    d = json.load(open(os.environ["HS_CR"]))
except Exception as e:
    print(f"FAIL unparseable-runs:{type(e).__name__}"); raise SystemExit
wf = os.environ["HS_CI_WORKFLOW"]
runs = [r for r in (d.get("workflow_runs") or []) if r.get("name") == wf]
if not runs:
    print("NONE"); raise SystemExit          # another workflow's run is not CI
# the NEWEST CI run for this sha decides (a re-trigger supersedes the old one)
r = max(runs, key=lambda x: (x.get("run_number") or 0, x.get("id") or 0))
if r.get("status") != "completed":
    print(f"PENDING {wf}#{r.get('id', '?')}"); raise SystemExit
c = r.get("conclusion")
print(f"HIT success {r.get('id', '?')}" if c == "success"
      else f"HIT failure {wf}#{r.get('id', '?')}={c}")
PY
}

if ! command -v gh >/dev/null 2>&1; then
  unk "CI($HEAD)" "gh not installed — cannot verify CI externally"
elif ! gh run list --branch main --workflow "$CI_WORKFLOW_NAME" --limit 30 \
        --json headSha,conclusion,status,databaseId,workflowName \
        >"$HS_TMP/ci.json" 2>"$HS_TMP/ci.err"; then
  unk "CI($HEAD)" "'gh run list' FAILED (auth/network — NOT evidence of no run): $(head -c 120 "$HS_TMP/ci.err" | tr '\n' ' ')"
else
  read -r TAG ST CC RID < <(HEADFULL="$HEADFULL" HS_CI_JSON="$HS_TMP/ci.json" \
      HS_CI_WORKFLOW="$CI_WORKFLOW_NAME" python3 - <<'PY'
import json, os
sha = os.environ["HEADFULL"]
wf = os.environ["HS_CI_WORKFLOW"]
try:
    runs = json.load(open(os.environ["HS_CI_JSON"]))
except Exception:
    print("PARSEFAIL - - -"); raise SystemExit
for r in runs:
    # ONLY the CI workflow's run judges CI (2026-11-25: a manual drill run on
    # the same sha, listed first, was reported as "CI success"). A run with no
    # workflowName is not assumed to be CI.
    if r.get("headSha") == sha and r.get("workflowName") == wf:
        print("HIT", r.get("status") or "-", r.get("conclusion") or "-",
              r.get("databaseId") or "-")
        break
else:
    print("NOMATCH - - -")
PY
)
  case "${TAG:-PARSEFAIL}" in
    HIT)
      if [ "$ST" != "completed" ]; then unk "CI($HEAD)" "run $RID still $ST"
      elif [ "$CC" = "success" ]; then ok "CI($HEAD)" "run $RID success"
      else bad "CI($HEAD)" "run $RID conclusion=$CC"; fi ;;
    PARSEFAIL)
      unk "CI($HEAD)" "'gh run list' returned unparseable JSON — the QUERY broke; this is not evidence about the run" ;;
    *)
      # Absent from the windowed listing. Ask the authoritative endpoint before
      # calling it absent at all (the 2026-09-03 lag).
      CR=$(_ci_check_runs)
      case "$CR" in
        "HIT success"*) ok  "CI($HEAD)" "run ${CR#HIT success } success (per-sha runs; listing lagged)" ;;
        "HIT failure"*) bad "CI($HEAD)" "per-sha CI run failing: ${CR#HIT failure }" ;;
        PENDING*)       unk "CI($HEAD)" "per-sha CI run still running: ${CR#PENDING }" ;;
        NONE)           unk "CI($HEAD)" "no $CI_WORKFLOW_NAME run in BOTH the runs listing and the per-sha runs for this SHA (pushed yet?)" ;;
        FAIL*)          unk "CI($HEAD)" "not in runs listing; per-sha runs fallback FAILED (query, not verdict): ${CR#FAIL }" ;;
        *)              unk "CI($HEAD)" "not in runs listing; per-sha runs fallback returned an unrecognised state: $CR" ;;
      esac ;;
  esac
fi

# 2. Fleet SHA drift — each box's HEAD vs this repo's HEAD (external).
#
# ONE measurement for BOTH repos' fleets (finding 13, 2026-09-09): the twin
# leg below was a hand-copy of this loop that lacked the declared-posture
# exclusion, the no-repo denominator subtraction and the HSUP liveness token,
# so a dormant sister-repo box read `unreach` → UNKNOWN for the whole declared
# window and the check of record could not exit 0. Two consumers of one
# mechanism share it or they drift (honest_failure_modes #5).
#
# Compare FULL 40-char SHAs — abbreviation length varies per box (a 7-char
# local abbrev vs an 8-char remote one is the SAME commit, not drift).
#
# The liveness token separates two states an empty answer used to conflate
# (2026-07-28, widening the list to the whole fleet): a box that is DOWN
# (UNKNOWN — cannot confirm it converged) and a box that is UP but has no
# repo at $repo (a MeshAnchor-only box, say). The latter cannot drift, so
# counting it against the denominator would make the gate permanently
# UNKNOWN; it is reported and excluded, never silently dropped.
#
# "No repo" is proven by the .git path, NOT by empty git output (2026-07-28
# review): a box that carries the repo but whose git errors (dubious
# ownership over ssh, git not installed, corrupt .git) also prints nothing,
# and counting it norepo silently dropped it from the denominator — a PASS
# that never verified that box, the same conflation class one door over.
# A repo-present git failure stays in the denominator as unverified.
#
# Posture is asked BEFORE the round-trip (finding 24): a box the operator
# switched off is not sshed at all — it used to pay the ConnectTimeout and
# then be discarded.
#
# AUDIT-RECORD LAG (2026-09-29 — the docs-drift loop). Every deploy's touch row
# is a commit to .claude/audits/ pushed AFTER the deploy it records, so the
# fleet sat one commit behind and this leg FAILED until the next code deploy:
# recording a deploy un-converged it, and "fleet one docs commit behind BY
# CHOICE" became a standing FAIL the operator had to read past (handoffs
# 09-29 06:40, 08:10, 09:30, 22:30). A box is converged-with-a-NOTE when BOTH
# hold, proven from THIS repo's history:
#   * its sha is an ANCESTOR of HEAD (behind, never ahead or diverged), and
#   * every path changed in box..HEAD matches HS_AUDIT_RECORD_GLOBS.
# ALLOWLIST, not "docs": the offline oracle reads docs/*.md and
# .claude/{foundations,rules,research}/*.md as its corpus, and agent sessions
# on a box read CLAUDE.md and its @-includes — those are INPUTS, not records.
# tests/test_honest_status_inert_paths.py pins this list apart from the
# oracle's default_roots(). Unknown sha / git error / empty diff → drift.
HS_AUDIT_RECORD_GLOBS='.claude/audits/*.md'
sha_behind_by_audit_records_only() {  # $1=repo $2=box-sha $3=headfull → 0 when proven
  local f files g hit
  git -C "$1" cat-file -e "$2^{commit}" 2>/dev/null || return 1
  git -C "$1" merge-base --is-ancestor "$2" "$3" 2>/dev/null || return 1
  files=$(git -C "$1" diff --name-only "$2" "$3" 2>/dev/null) || return 1
  [ -n "$files" ] || return 1
  while IFS= read -r f; do
    hit=0
    for g in $HS_AUDIT_RECORD_GLOBS; do
      # shellcheck disable=SC2254  # $g is a glob by design
      case "$f" in $g) hit=1 ;; esac
    done
    [ "$hit" = 1 ] || return 1
  done <<<"$files"
  return 0
}
sha_drift_measure() {  # $1=repo $2=headfull $3..=hosts → SD_* variables
  local repo="$1" headfull="$2" b raw up s lag; shift 2
  SD_matched=0; SD_reached=0; SD_total=0; SD_norepo=0; SD_dormant=0; SD_desc=""; SD_auditonly=0; SD_auditmax=0
  for b in "$@"; do
    SD_total=$((SD_total+1))
    if fleet_posture_is_silent "$b" 2>/dev/null; then SD_dormant=$((SD_dormant+1)); SD_desc="$SD_desc $b:dormant"; continue; fi
    raw=$(run_on "$b" "echo HSUP; if [ -e $repo/.git ]; then git -C $repo rev-parse HEAD 2>/dev/null || echo HSGITERR; else echo HSNOREPO; fi")
    up=$(printf '%s\n' "$raw" | sed -n '1p')
    s=$(printf '%s\n' "$raw" | sed -n '2p')
    if [ "$up" != "HSUP" ]; then SD_desc="$SD_desc $b:unreach"; continue; fi
    case "$s" in
      HSNOREPO) SD_norepo=$((SD_norepo+1)); SD_desc="$SD_desc $b:no-repo"; continue ;;
      HSGITERR|"") SD_desc="$SD_desc $b:git-error(repo present)"; continue ;;
    esac
    SD_reached=$((SD_reached+1))
    if [ "$s" = "$headfull" ]; then SD_matched=$((SD_matched+1))
    elif sha_behind_by_audit_records_only "$repo" "$s" "$headfull"; then
      SD_matched=$((SD_matched+1)); SD_auditonly=$((SD_auditonly+1))
      lag=$(git -C "$repo" rev-list --count "$s..$headfull" 2>/dev/null) || lag='?'
      case "$lag" in ''|*[!0-9]*) SD_auditmax='?' ;; *) [ "$SD_auditmax" = '?' ] || [ "$lag" -le "$SD_auditmax" ] || SD_auditmax=$lag ;; esac
      SD_desc="$SD_desc $b:audit-records-behind($lag)"
    else SD_desc="$SD_desc $b:${s:0:7}"; fi
  done
  SD_drifted=$((SD_reached - SD_matched))
  SD_expect=$((SD_total - SD_norepo - SD_dormant))
}
sha_drift_verdict() {  # $1=label $2=head-display $3=repo $4=fail-hint (may be "")
  if [ "$SD_drifted" -gt 0 ]; then bad "$1" "$SD_matched/$SD_expect @ $2;$SD_desc$4"
  elif [ "$SD_reached" -lt "$SD_expect" ]; then unk "$1" "$SD_matched/$SD_reached reachable of $SD_expect @ $2;$SD_desc"
  elif [ "$SD_reached" = 0 ]; then unk "$1" "no box carried $3;$SD_desc"
  # A box behind HEAD by audit records only is converged on code but is NOT
  # at HEAD — "N/N @ <HEAD>" named a sha no box had, and was read as "something
  # pulled the fleet" (2026-10-20). Say behind, not at. The count is BOXES;
  # the commit lag is its own number (round 6: "10 behind it" read as commits).
  elif [ "$SD_auditonly" -gt 0 ]; then
    ok "$1" "$SD_matched/$SD_expect code-converged with $2 — $SD_auditonly box(es) behind it by audit records only, up to $SD_auditmax commit(s) (no deploy owed)${SD_desc:+;$SD_desc}"
  else ok "$1" "$SD_matched/$SD_expect @ $2${SD_desc:+;$SD_desc}"; fi
}
sha_drift_measure "$REPO" "$HEADFULL" $PEERS
SD_desc="$_hp_note$SD_desc"
if [ -z "$PEERS" ]; then
  # Nothing external to compare against. Self is excluded by construction, so
  # there is no evidence here at all — not "converged", UNKNOWN.
  unk "fleet SHA drift" "no peer box to compare against — self cannot drift from itself ($BOXES_SRC)"
else
  sha_drift_verdict "fleet SHA drift" "$HEAD" "$REPO" ""
fi

# 1b. REL-1 soak rows (operator 2026-12-06 "yes build the gate"): every fleet
# deploy since an OPEN ledger's t0 has a row — 13 went unwritten 12-04→12-06
# because the rule had no reader. Logic + tests: scripts/soak_rows_check.py.
timeout 120 "$PY" "$REPO/scripts/soak_rows_check.py" --repo "$REPO" --hosts $PEERS \
  >"$HS_TMP/soak_rows.out" 2>"$HS_TMP/soak_rows.err"; sr_rc=$?
sr_note="$(tail -n 1 "$HS_TMP/soak_rows.out")"     # the verdict line: stdout only
[ -n "$sr_note" ] || sr_note="$(tail -n 1 "$HS_TMP/soak_rows.err")"
case $sr_rc in
  0) ok  "soak rows" "$sr_note" ;;
  1) bad "soak rows" "$sr_note — write the rows: .claude/plans/rel1_*_soak.md" ;;
  *) unk "soak rows" "${sr_note:-no output} (rc $sr_rc)" ;;
esac

# 2a. TWIN fleet SHA drift — the SISTER repo's own boxes (2026-09-09).
#
# WHY THIS LEG EXISTS. The leg above is scoped to $REPO (MeshForge), so
# MeshAnchor's fleet was outside the check of record entirely. On 2026-09-09
# FOUR MeshAnchor pushes landed with the deploy never run — meshanchor-server sat
# four commits behind for hours while this gate printed "fleet SHA drift PASS
# 9/9". That 9/9 was TRUE and about the wrong repo, which is this file's own
# recurring defect class read back at it.
#
# It surfaced only by ACCIDENT: parity_drift on that box went indeterminate
# because a byte-locked test file was absent there. Had that file not been
# byte-locked hours earlier, the drift could have sat indefinitely with every
# leg green. The tooling was never the gap — `fleet_pull.sh /opt/meshanchor` and
# fleet_hosts.meshanchor have both existed since 2026-07-16. Nothing CALLED
# them, and nothing could SEE that.
#
# Documentation was not the fix and had already been tried: the instruction
# ("push the sister repo from the dev box, PULL on its own fleet box") was in the operator's
# memory, injected at session start, read, and missed four times that day.
#
# ⚠️ THE HOST LIST MUST BE THE PER-REPO ONE. fleet_hosts_resolve falls back to
# the GENERIC fleet_hosts, and for this repo that means comparing 9 boxes when
# the sister repo lives on 1 — exactly the "every MA deploy reads 6 NOT
# converged" wolf-cry fixed on 2026-07-16. If the per-repo list did not win the
# resolution, this leg reports UNKNOWN rather than judging against the wrong
# denominator. Wrong-denominator is not a verdict.
#
# ABSENT is not a verdict either: on 8 of 10 boxes the sister repo is absent BY
# DESIGN, so a run from there emits a NOTE that touches no counter — never
# UNKNOWN, which would make the gate un-greenable where the twin does not live.
TWIN_REPO="${HONEST_TWIN_REPO:-/opt/meshanchor}"
if [ ! -e "$TWIN_REPO/.git" ]; then
  disc "twin fleet SHA" "$TWIN_REPO not on this box — sister repo absent by design here"
elif ! TWIN_HEADFULL=$(git -C "$TWIN_REPO" rev-parse HEAD 2>/dev/null); then
  unk "twin fleet SHA" "$TWIN_REPO present but git could not read HEAD — unobservable, not converged"
else
  # Subshell so the resolver cannot leak FLEET_HOSTS_* into later legs.
  _twin_out=$(
    if [ -r "$_HS_LIB" ]; then
      . "$_HS_LIB"
      unset MESHFORGE_FLEET_HOSTS FLEET_HOSTS
      if fleet_hosts_resolve "$TWIN_REPO" 2>/dev/null; then
        printf '%s\n' "FILE=$FLEET_HOSTS_FILE"
        printf '%s\n' "$FLEET_HOSTS_LIST" | sed 's/^/HOST=/'
      else
        # A REFUSED list must not read "no list resolved"; rc 1 carries the
        # resolver's own WHY.
        printf '%s\n' "ERR=${FLEET_HOSTS_ERROR:-}"
        printf '%s\n' "WHY=${FLEET_HOSTS_WHY:-}"
      fi
    else
      # r8 review #2 (r9): the resolver never ran — not a statement about
      # the sister repo's list.
      printf '%s\n' "ERR=fleet_hosts resolver $_HS_LIB is not readable - the twin list was never checked"
    fi
  )
  _twin_file=$(printf '%s\n' "$_twin_out" | sed -n 's/^FILE=//p')
  _twin_rb=$(basename "$TWIN_REPO")
  _twin_err=$(printf '%s\n' "$_twin_out" | sed -n 's/^ERR=//p')
  if [ -z "$_twin_file" ] && [ -n "$_twin_err" ]; then
    unk "twin fleet SHA" "$_twin_err — cannot tell where the sister repo is deployed"
  elif [ -z "$_twin_file" ]; then
    _twin_why=$(printf '%s\n' "$_twin_out" | sed -n 's/^WHY=//p')
    unk "twin fleet SHA" "${_twin_why:-no host list resolved for $TWIN_REPO} — cannot tell where the sister repo is deployed"
  elif [ "$(basename "$_twin_file")" != "fleet_hosts.$_twin_rb" ]; then
    unk "twin fleet SHA" "resolved the GENERIC $(basename "$_twin_file") for $_twin_rb — refusing to judge the sister repo against the wrong denominator (create fleet_hosts.$_twin_rb)"
  else
    # The SAME measurement as leg 2 — posture exclusion, liveness token,
    # no-repo denominator — never a second loop (finding 13).
    _twin_hosts=$(printf '%s\n' "$_twin_out" | sed -n 's/^HOST=//p' | tr '\n' ' ')
    sha_drift_measure "$TWIN_REPO" "$TWIN_HEADFULL" $_twin_hosts
    if [ "$SD_total" -eq 0 ]; then
      unk "twin fleet SHA" "$(basename "$_twin_file") yielded zero hosts — a list that names nobody is not 'all converged'"
    else
      sha_drift_verdict "twin fleet SHA" "${TWIN_HEADFULL:0:8} ($_twin_rb)" "$TWIN_REPO" " — deploy: scripts/fleet_pull.sh $TWIN_REPO"
    fi
  fi
fi

# 2b. Running code vs DEPLOYED code — DISCLOSURE, never a verdict.
#
# The SHA-drift leg above compares each box's git HEAD ON DISK. That is not the
# code any long-lived process is EXECUTING: `fleet_pull` is restart-free by
# design, so a box can read "converged" while its map/watchdog still run code
# from days ago. On 2026-08-09 the gate printed `fleet SHA drift PASS 8/8`
# while three unit classes fleet-wide were behind — true, and not the question
# anyone was actually asking.
#
# `server_class_skew` (fleet_truth) is the #79 detector for this class, but it
# is a PROXY: it infers "my code is older" from a peer reporting a signal class
# this server does not know, so it only fires when the newer code ADDS a class
# name. Most deploys change behavior without adding one. This leg measures the
# thing directly instead — unit start time vs the deployed HEAD's commit time.
#
# Units are ENUMERATED from what is installed and ACTIVE, never a hardcoded
# list: a unit added tomorrow is covered the day it ships (closed-enum hazard,
# honest_failure_modes #7), and a unit that is INACTIVE BY DESIGN is never
# judged at all — moc3 runs no map on purpose, and calling that "stale" would
# be the same lie as alarming on an accepted blind spot.
#
# 2026-08-09 review corrections, all four measured live:
#   * meshanchor-* units are judged against the MESHANCHOR repo's HEAD
#     (/opt/meshanchor), never MeshForge's — the old single-HT compare read
#     any MA unit restarted before the latest MF commit as falsely 'behind'.
#
# 2026-08-11: the SAME defect, in the THIRD repo the 08-09 pass did not look
# for. `meshforge-maps` runs /opt/meshforge-maps/venv/bin/python -m src.main —
# its own repo, which fleet_pull.sh does not even touch. But the dispatch knew
# only two repos and matched on the unit-NAME prefix, so `meshforge-maps*` fell
# through `*)` to MeshForge's HEAD and was judged against a repo it does not
# run. MeshForge commits constantly, so those units read "behind" forever no
# matter what their own repo did: on 2026-08-11 it reported maps(4d) for three
# units whose repo had had ZERO commits since they started — the units began
# FOUR MINUTES after their HEAD. A fix applied to one instance is not applied
# to the class (the same lesson the mini rollup sibling taught the same day):
# when a dispatch grows a special case, grep for every OTHER value that needs
# one. Display prefix is mm: so the operator can see WHICH repo is judging it.
#   * BOTH systemd scopes are enumerated. User-scope units (the #82 nomadnet
#     class) were invisible while the clean text claimed "every ACTIVE unit";
#     a box whose user manager is unreachable now DISCLOSES that blindness
#     instead of folding it into clean (honest_failure_modes #2).
#   * A non-numeric ActiveEnterTimestamp used to error inside a suppressed
#     `[ -lt ]` and silently count as CURRENT; it is now unknown.
#   * The display keeps a repo prefix (mf:/ma:) — stripping it meant the
#     operator could not tell which repo's unit was being judged.
#
# Three outcomes are kept DISTINCT, because collapsing them is this project's
# signature defect: `behind` (measured), `unknown` (active but no start time /
# no git — NOT "current"), and units simply absent (not counted).
#
# 2026-08-12: behind-on-CODE is separated from behind-on-PROSE. The compare was
# unit-start vs HEAD's commit time, unconditionally — so every documentation
# commit marked every active unit "behind" until it was restarted. Measured
# that day: three doc-only commits (.claude/, evals/, scripts/) put all nine
# watchdogs on the list, they were restarted to clear it, and the next docs:
# commit would have refilled it. A note that is near-permanently non-empty
# carries no signal, which is this file's own standing-noise defect wearing a
# NOTE's clothing.
#
# ⚠️ It LABELS, it does not FILTER. Nothing is dropped from the count, because
# no path class is provably inert for every unit: mini-dudeai's offline_oracle
# indexes `.claude/foundations|rules|research/*.md` AND `docs/*.md` as its
# corpus (default_roots()), so a "docs-only" commit can genuinely make a
# resident mini stale. Filtering those out would have been a real blindness
# sold as noise reduction. Both buckets print; only the HEADLINE changes.
#
# CODE = src/ + requirements/ + requirements.txt + templates/ + scripts/ —
# what a resident unit can load (modules, the dep floor, unit files, and
# script-hosted daemons). Two corrections from the same-day review
# (2026-08-12), both in the QUIETER direction the fail-safe below exists to
# forbid:
#   * scripts/ was excluded on the premise "exec'd fresh per invocation, no
#     resident unit can be stale on one" — false on both repos:
#     nomadnet-silence-watch-user.service is a Type=simple resident daemon
#     whose ExecStart IS src/monitoring/nomadnet_silence_watch.py, and MeshAnchor
#     keeps its systemd unit files under scripts/ (meshanchor-daemon.service
#     et al). A code-stale resident watcher read "behind on prose only".
#   * git pathspec `requirements` matches only the DIRECTORY;
#     meshforge-maps pins its deps in a top-level requirements.txt (it has
#     no requirements/ dir), so its dep-floor bumps never moved the
#     code-head. `requirements.txt` is listed explicitly.
# The prose bucket is therefore docs/, .claude/, evals/ — the corpora only
# mini's oracle loads, never a resident interpreter.
#
# FAIL-SAFE, and this is the load-bearing line: if the code-head cannot be
# resolved for a repo (git error, path never touched, unreadable), it falls
# back to HEAD — i.e. exactly the pre-2026-08-12 behaviour, everything counted
# as code-behind. An unresolvable code-head must NEVER quietly move units into
# the benign bucket (honest_failure_modes #1: the degraded value must not
# overlap the healthy domain).
skew_desc=""; skew_behind=0; skew_unknown=0; skew_boxes=0; skew_udark=0
skew_prose=0; skew_prose_desc=""
skew_noattr=0; skew_noattr_desc=""
skew_clock=0; skew_clock_desc=""
skew_wall=0; skew_wall_desc=""
# The attribution program is a real file so it can be unit-tested directly
# (tests/test_honest_status_skew_attr.sh); ship it base64 so no quoting of an
# awk program has to survive this remote command string.
HS_HERE="$(cd "$(dirname "$0")" && pwd)"
HS_ATTR_F="$HS_HERE/hs_skew_attr.awk"
[ -r "$HS_ATTR_F" ] || { echo "honest_status: missing $HS_ATTR_F" >&2; exit 3; }
HS_ATTR_B64=$(base64 -w0 < "$HS_ATTR_F" 2>/dev/null || base64 < "$HS_ATTR_F" | tr -d "\n")
# The box's monotonic clock reader is lib/code_paths.sh mf_mono_now, SHIPPED
# (declare -f), never a second copy in this string — one reader (hfm #5).
HS_MONO_B64=$(declare -f mf_mono_now | base64 -w0 2>/dev/null || declare -f mf_mono_now | base64 | tr -d "\n")
# 2c's helper (running SUBSTRATE — see the block after this loop). The watched
# distributions come from the fork-pin SSOT, never a second hardcode (hfm #5):
# a dist pinned tomorrow is watched tomorrow. Unparseable SSOT => the helper
# prints `SU * no-watched-dists` => UNKNOWN, never a quiet clean.
HS_SUB_F="$HS_HERE/hs_substrate_skew.py"
[ -r "$HS_SUB_F" ] || { echo "honest_status: missing $HS_SUB_F" >&2; exit 3; }
HS_SUB_B64=$(base64 -w0 < "$HS_SUB_F" 2>/dev/null || base64 < "$HS_SUB_F" | tr -d "\n")
HS_SUB_WANT=$(awk '$1=="#" && $2=="MF-FORK-PIN" && $3 ~ /^[A-Za-z0-9._-]+$/ {printf "%s ", $3}' "$REPO/requirements/rns.txt" 2>/dev/null)
sub_behind=0; sub_unknown=0; sub_desc=""; sub_sb_recs=""; sub_unk_desc=""; sub_boxes=0; sub_none=""; sub_checked=0; sub_unjudged=0
for b in $BOXES; do
  # A declared-dormant box is not asked (finding 24): this leg had no posture
  # check at all, so it paid a ConnectTimeout per switched-off box.
  fleet_posture_is_silent "$b" 2>/dev/null && continue
  raw=$(run_on "$b" "echo HSUP
# Newest commit touching CODE the repo's resident units load. Empty (git
# error / paths never touched) FALLS BACK to that repo's HEAD below, so an
# unresolvable code-head can never demote a unit into the prose bucket.
# The pathspec is interpolated from lib/code_paths.sh so this remote probe and
# fleet_sync cannot drift again; scripts/ and templates/ are deliberately NOT
# in it (a daemon loads neither) — see that file for the exclusion rationale.
hs_codehead() { git -C \"\$1\" log -1 --format=%ct -- $MF_DAEMON_CODE_PATHS 2>/dev/null; }
if [ -e $REPO/.git ]; then
  HTMF=\$(git -C $REPO show -s --format=%ct HEAD 2>/dev/null); [ -n \"\$HTMF\" ] || HTMF=SKIP
  HTMA=\$(git -C /opt/meshanchor show -s --format=%ct HEAD 2>/dev/null); [ -n \"\$HTMA\" ] || HTMA=SKIP
  HTMM=\$(git -C /opt/meshforge-maps show -s --format=%ct HEAD 2>/dev/null); [ -n \"\$HTMM\" ] || HTMM=SKIP
  HCMF=\$(hs_codehead $REPO); [ -n \"\$HCMF\" ] || HCMF=\$HTMF
  HCMA=\$(hs_codehead /opt/meshanchor); [ -n \"\$HCMA\" ] || HCMA=\$HTMA
  HCMM=\$(hs_codehead /opt/meshforge-maps); [ -n \"\$HCMM\" ] || HCMM=\$HTMM
  # This box\'s OWN wall clock, so the MANAGER can decide whether the skew
  # verdict is datable at all. See the CLOCK block on the manager side.
  # ONE clock read feeds both BOXNOW and the attributor: with the box\'s
  # monotonic now + total suspend (lib/code_paths.sh mf_mono_now, shipped) and
  # each unit\'s ActiveEnterTimestampMonotonic it dates starts step-immune
  # (kiai 2026-10-27, see hs_skew_attr.awk). Unreadable => W per dated unit.
  eval \"\$(printf %s '$HS_MONO_B64' | base64 -d)\"
  HSNOW=\$(date +%s); read -r HSMONO HSSUSP <<HSMONOEOF
\$(mf_mono_now)
HSMONOEOF
  echo BOXNOW \$HSNOW
  AWKF=\$(mktemp); printf %s '$HS_ATTR_B64' | base64 -d > \"\$AWKF\"
  HSV=\"-v HTMF=\$HTMF -v HCMF=\$HCMF -v HTMA=\$HTMA -v HCMA=\$HCMA -v HTMM=\$HTMM -v HCMM=\$HCMM -v BOXNOW=\$HSNOW -v BOXUP=\$HSMONO -v BOXSUSP=\$HSSUSP -v MONOSLACK=$MF_MONO_SLACK_S\"
  # ATTRIBUTION BY LOADED CODE, NEVER BY UNIT NAME. Enumerate EVERY active
  # service in both scopes; hs_skew_attr.awk drops the ones whose process
  # loads no repo code and judges the rest against the repo they actually
  # load. See that file's header for the audit this replaced.
  XRD=/run/user/\$(id -u)
  if XDG_RUNTIME_DIR=\$XRD systemctl --user list-units --no-pager >/dev/null 2>&1; then USOK=1; else USOK=0; echo USCOPEDARK; fi
  SU=\$(systemctl list-units --type=service --state=active --no-legend --no-pager 2>/dev/null | awk '{print \$1}')
  [ -n \"\$SU\" ] && systemctl show -p Id -p ExecStart -p Environment -p WorkingDirectory -p ActiveEnterTimestamp -p ActiveEnterTimestampMonotonic --timestamp=unix \$SU 2>/dev/null | awk \$HSV -f \"\$AWKF\"
  if [ \"\$USOK\" = 1 ]; then
    UU=\$(XDG_RUNTIME_DIR=\$XRD systemctl --user list-units --type=service --state=active --no-legend --no-pager 2>/dev/null | awk '{print \$1}')
    [ -n \"\$UU\" ] && XDG_RUNTIME_DIR=\$XRD systemctl --user show -p Id -p ExecStart -p Environment -p WorkingDirectory -p ActiveEnterTimestamp -p ActiveEnterTimestampMonotonic --timestamp=unix \$UU 2>/dev/null | awk \$HSV -f \"\$AWKF\"
  fi
  rm -f \"\$AWKF\"
  # 2c running SUBSTRATE: same unit enumeration, judged by the process's own
  # interpreter. Paired PER RECORD (RS=): systemctl prints MainPID BEFORE Id,
  # so a line-wise pairing labelled every PID with the PREVIOUS unit's name
  # (first live run: rnsd read as polkit). root (sudo -n) is needed to probe another uid's process;
  # without it those rows come back SU (unknown), never silently clean.
  SKF=\$(mktemp); printf %s '$HS_SUB_B64' | base64 -d > \"\$SKF\"
  { [ -n \"\$SU\" ] && systemctl show -p Id -p MainPID \$SU 2>/dev/null | awk -v s=system -v RS= '{i=\"\"; p=\"\"; n=split(\$0,L,\"\\n\"); for(k=1;k<=n;k++){if(L[k]~/^Id=/)i=substr(L[k],4); if(L[k]~/^MainPID=/)p=substr(L[k],9)} if(i!=\"\"&&p!=\"\")print s, i, p}'
    [ \"\$USOK\" = 1 ] && [ -n \"\$UU\" ] && XDG_RUNTIME_DIR=\$XRD systemctl --user show -p Id -p MainPID \$UU 2>/dev/null | awk -v s=user -v RS= '{i=\"\"; p=\"\"; n=split(\$0,L,\"\\n\"); for(k=1;k<=n;k++){if(L[k]~/^Id=/)i=substr(L[k],4); if(L[k]~/^MainPID=/)p=substr(L[k],9)} if(i!=\"\"&&p!=\"\")print s, i, p}'; } > \"\$SKF.in\"
  echo HSSUB
  if sudo -n true 2>/dev/null; then sudo -n timeout 150 python3 \"\$SKF\" $HS_SUB_WANT < \"\$SKF.in\"; else timeout 150 python3 \"\$SKF\" $HS_SUB_WANT < \"\$SKF.in\"; fi || echo \"SU * helper-rc\$?\"
  rm -f \"\$SKF\" \"\$SKF.in\"
else echo HSNOREPO; fi")
  [ "$(printf '%s\n' "$raw" | sed -n '1p')" = "HSUP" ] || continue
  body=$(printf '%s\n' "$raw" | sed -n '2,$p')
  printf '%s\n' "$body" | grep -q HSNOREPO && continue
  skew_boxes=$((skew_boxes+1))
  if printf '%s\n' "$body" | grep -q '^HSSUB$'; then
    sub_boxes=$((sub_boxes+1))
    _sb=$(printf '%s\n' "$body" | awk '$1=="SB"{print $2}' | sort -u | wc -l)
    _su=$(printf '%s\n' "$body" | awk '$1=="SU"{print $2}' | sort -u | wc -l)
    _sc=$(printf '%s\n' "$body" | awk '$1=="SB"||$1=="SC"{print $2}' | sort -u | wc -l)
    _sx=$(printf '%s\n' "$body" | awk '$1=="SX"{print $2}' | sort -u | wc -l)
    sub_behind=$((sub_behind+_sb)); sub_unknown=$((sub_unknown+_su)); sub_checked=$((sub_checked+_sc)); sub_unjudged=$((sub_unjudged+_sx))
    # One entry per unit: dist list + basis. `entry` = its own entry point
    # needs the dist (fact); `repo` = repo code that MAY import it (labelled).
    # Raw SB records, box-prefixed: hs_substrate_skew.py --summarize builds the
    # per-unit desc AND the cure from them (the cure depends on WHICH unit is
    # behind — only a behind rnsd owes the #69 order; 2026-10-16).
    [ "$_sb" -gt 0 ] && sub_sb_recs="$sub_sb_recs$(printf '%s\n' "$body" | awk -v b="$b" '$1=="SB"{print b, $0}')
"
    [ "$_su" -gt 0 ] && sub_unk_desc="$sub_unk_desc $b:$(printf '%s\n' "$body" | awk '$1=="SU"{u=$2; sub(/\.service$/,"",u); printf "%s[%s],", u, $3}' | sed 's/,$//')"
    [ "$_sb" = 0 ] && [ "$_su" = 0 ] && [ "$_sc" = 0 ] && [ "$_sx" = 0 ] && sub_none="$sub_none $b"
  fi
  printf '%s\n' "$body" | grep -q '^USCOPEDARK' && skew_udark=$((skew_udark+1))
  nb=$(printf '%s\n' "$body" | grep -c '^B ' || true)
  nu=$(printf '%s\n' "$body" | grep -c '^U ' || true)
  np=$(printf '%s\n' "$body" | grep -c '^P ' || true)
  nn=$(printf '%s\n' "$body" | grep -c '^N ' || true)
  skew_noattr=$((skew_noattr+nn))
  # W = monotonic dating was asked for and impossible on this box, so its units
  # were dated on the forgeable wall stamp (hs_skew_attr.awk, 2026-10-27).
  nw=$(printf '%s\n' "$body" | grep -c '^W ' || true)
  # CLOCK (2026-09-18; updated 2026-10-27). `B` means "this unit started
  # BEFORE its repo\'s newest code commit" -- a comparison between the
  # COMMIT\'s wall clock and the BOX\'s wall clock. Since 2026-10-27 the start
  # is BOXNOW minus the unit\'s monotonic age, so a clock step AFTER the unit
  # started no longer contaminates it (kiai\'s "29d"); what remains is the
  # box\'s clock NOW, which is exactly what the BOXNOW check below asks.
  # Units still dated on the raw wall stamp say so via W (wall_note).
  # The original 2026-09-18 reasoning, about the wall-clock comparison: It says something only while those two agree,
  # and on this fleet they do not: RTC-less Pis, fake-hwclock restoring a
  # stale time at boot, NTP unreachable through a WAN outage. moc4 ran ~8
  # days behind for days. Every attributed unit on such a box prints
  # `B ... 8d`, and that 8 IS THE CLOCK SKEW wearing the name of deploy lag
  # -- a confident, specific, wrong number on the check of record.
  #
  # This leg can do what fleet_sync\'s decider cannot: it runs on the MANAGER,
  # so it has a SECOND clock to compare against. One BOXNOW line per box
  # catches skew in EITHER direction -- a box BEHIND (units falsely `behind`)
  # and a box AHEAD (units falsely `current`: the false-GREEN direction, which
  # the commit-date tell in lib/code_paths.sh mf_clock_trust cannot see at
  # all, because on the box there is only one clock to ask).
  #
  # The tolerance is THE shared constant (MF_CLOCK_TOL_S, sourced from
  # lib/code_paths.sh above), never a second hardcode -- two consumers of one
  # artifact WILL drift, which is why that lib exists (hfm #5).
  #
  # Untrusted => those units go to the EXISTING unknown bucket, never to
  # `behind` and never to `current`. UNKNOWN is not a pass here either.
  # WARNING: if the MANAGER is the stale one, every box reads skewed and
  # everything goes unknown. That is correct -- nothing can be dated -- and
  # it is loud, which beats a fleet of confident wrong numbers.
  # ⚠️ MEASURED BIAS (live drill 2026-09-18, MF_CLOCK_TOL_S=0): _mgrnow is taken
  # AFTER the ssh returns while BOXNOW was stamped DURING it, so the delta
  # carries this probe's own round-trip as a systematic NEGATIVE offset --
  # all 9 boxes read -1s/-2s on a fleet whose clocks are fine. Irrelevant at
  # the shipped 300s bar (~150x margin) and NOT worth "fixing": taking
  # _mgrnow before the ssh only flips the sign, and a midpoint is
  # over-engineering for 2s against 300s. Recorded so the next person running
  # that drill reads nine boxes at -1s as latency, not as a fleet-wide clock
  # fault -- an instrument reporting its own duration as the subject's state.
  box_clock_delta=""
  boxnow="$(printf '%s\n' "$body" | awk '$1=="BOXNOW"{print $2; exit}')"
  case "${boxnow:-}" in
    ""|*[!0-9]*)
      # ABSENT IS NOT AGREEMENT. Control only reaches here after the payload
      # ran (a box that did not answer HSUP was skipped far above), so a
      # missing or unparseable BOXNOW means `date` itself failed on that box
      # -- which is a broken clock, the very thing being asked about. Letting
      # it fall through to the numeric comparison would read as "the clocks
      # agree": the degraded value overlapping the healthy domain (hfm #1),
      # committed inside the fix for that same trap.
      box_clock_delta="clock unreadable" ;;
    *)
      _mgrnow="$(date +%s)"
      _d=$(( boxnow - _mgrnow )); _ad="${_d#-}"
      if [ "$_ad" -gt "$MF_CLOCK_TOL_S" ]; then box_clock_delta="${_d}s"; fi ;;
  esac
  if [ -n "$box_clock_delta" ]; then
    skew_clock=$((skew_clock+1))
    skew_clock_desc="$skew_clock_desc $b(${box_clock_delta})"
    # nb is RECLASSIFIED, never dropped. Dropping it would shrink coverage
    # silently -- the exact failure this leg exists to end.
    skew_unknown=$((skew_unknown+nu+nb))
  else
    skew_behind=$((skew_behind+nb)); skew_unknown=$((skew_unknown+nu))
  fi
  skew_prose=$((skew_prose+np))
  # W only on a box whose clock is trusted: on a disagreeing one every dated
  # unit is already UNKNOWN (clock_note), and a wall-dated "age" for it would
  # contradict that (review 2026-10-27).
  if [ "$nw" -gt 0 ] && [ -z "$box_clock_delta" ]; then
    skew_wall=$((skew_wall+nw)); skew_wall_desc="$skew_wall_desc $b($nw)"
  fi
  # ONE formatter for both buckets — two awk copies would drift the display
  # the first time a fourth repo prefix lands (honest_failure_modes #5).
  # The repo tag now comes from field 2 (the repo the unit's process ACTUALLY
  # LOADS, resolved by hs_skew_attr.awk) instead of the unit's name prefix —
  # so meshanchor.service reads ma: and nomadnet-silence-watch reads mf:,
  # neither of which the name-prefix display could express (2026-09-02).
  _skew_units() {  # $1 = marker letter
    printf '%s\n' "$body" | awk -v m="$1" '$1==m{sub(/\.service$/,"",$3); if ($2=="/opt/meshforge-maps") { t="mm:"; sub(/^meshforge-maps/,"maps",$3) } else if ($2=="/opt/meshanchor") { t="ma:"; sub(/^meshanchor-/,"",$3) } else { t="mf:"; sub(/^meshforge-/,"",$3) } printf "%s%s(%sd),", t, $3, $4}' | sed 's/,$//'
  }
  if [ "$nb" -gt 0 ] && [ -z "$box_clock_delta" ]; then
    skew_desc="$skew_desc $b:$(_skew_units B)"
  fi
  [ "$np" -gt 0 ] && skew_prose_desc="$skew_prose_desc $b:$(_skew_units P)"
  # N records are shaped "N <unit> <interp>", not "<marker> <repo> <unit> <days>"
  # — there IS no repo, which is the whole point — so they need their own
  # formatter rather than a fourth branch inside _skew_units.
  _noattr_units() {
    printf '%s\n' "$body" | awk '$1=="N"{sub(/\.service$/,"",$2); printf "%s,", $2}' | sed 's/,$//'
  }
  [ "$nn" -gt 0 ] && skew_noattr_desc="$skew_noattr_desc $b:$(_noattr_units)"
done
udark_note=""
[ "$skew_udark" -gt 0 ] && udark_note=" ; user scope unobservable on $skew_udark box(es) — those units are NOT covered"
# The prose bucket rides on EVERY outcome line below, including the clean one:
# "no unit is behind on code" while six are behind on a corpus mini indexes is
# a true sentence that must not be printed alone.
prose_note=""
[ "$skew_prose" -gt 0 ] && prose_note=" ; $skew_prose behind on NON-code only (docs/.claude/evals/scripts/templates — not loaded by a resident daemon, but still real for mini's oracle corpus and for cron-invoked tooling)${skew_prose_desc}"
# Coverage disclosure, and it rides every outcome line for the same reason the
# prose bucket does: "every active unit is current" is only true of the units
# the leg can SEE. A venv interpreter that resolved to no repo may have that
# repo editable-installed into it, in which case the unit loads repo code the
# leg cannot attribute. Expected to be 0 on this fleet — it exists so the class
# announces itself rather than silently shrinking coverage.
clock_note=""
[ "$skew_clock" -gt 0 ] && clock_note=" ; $skew_clock box(es) report a clock disagreeing with this one by more than ${MF_CLOCK_TOL_S}s${skew_clock_desc} — their units are UNKNOWN, not current and not behind (a commit date and a process start are two different clocks); fix the clock (timedatectl status) before reading their skew"
wall_note=""
[ "$skew_wall" -gt 0 ] && wall_note=" ; $skew_wall unit(s) dated on the WALL-CLOCK start stamp (no monotonic read on${skew_wall_desc}) — a clock stepped since boot makes those ages wrong in either direction"
noattr_note=""
[ "$skew_noattr" -gt 0 ] && noattr_note=" ; $skew_noattr unit(s) run a venv interpreter resolving to NO repo — an editable install there would be INVISIBLE to this leg${skew_noattr_desc}"
if [ "$skew_boxes" = 0 ]; then
  disc "running-code skew" "no box answered with a repo — not measured"
elif [ "$skew_behind" = 0 ] && [ "$skew_unknown" = 0 ]; then
  disc "running-code skew" "$skew_boxes box(es): every ACTIVE mf/ma unit (system+user scope) started at/after its own repo's newest CODE commit${clock_note}${wall_note}${prose_note}${noattr_note}${udark_note}"
else
  # ${var:+...} expands whenever the var is NON-EMPTY, and "0" is non-empty —
  # so the naive form printed "; 0 unknown(no start time)" on every clean run.
  # Caught by drilling the branches with synthetic counts, not by reading.
  unk_note=""
  [ "$skew_unknown" -gt 0 ] && unk_note=" ; $skew_unknown unknown(no start time / no repo for the unit — NOT 'current')"
  disc "running-code skew" "$skew_behind unit(s) behind their repo's newest CODE commit across $skew_boxes box(es)${skew_desc}${unk_note}${clock_note}${wall_note}${prose_note}${noattr_note}${udark_note} — disclosure, not a fault; they load it at next restart"
fi

# 2c. Running SUBSTRATE vs installed substrate (2026-10-02).
#
# 2b judges only processes that load REPO code, so it can never see the pinned
# RNS/LXMF fork RUNNING: rnsd, lxmd and nomadnet load no repo code and were
# "untracked" by construction. After the 10-01 in-place fork rolls, 8 of 9
# rnsd (and lxmd on moc + moc1) ran pre-roll code for a day while 2b printed
# "every ACTIVE mf/ma unit ... started at/after its own repo's newest CODE
# commit" — true, and not the question. The check lived only as prose in a
# memory file and was re-run by hand. scripts/hs_substrate_skew.py asks each
# live python process's OWN interpreter, as its own uid with its own env, where
# `import RNS` would resolve, and compares that copy's install time to the
# process start (same box clock, so the 2b clock reclassification is moot).
#
# WARN, not NOTE — the deliberate difference from 2b: repo-code lag is the
# normal state between deploys and every deploy restarts it. NOTHING restarts
# the substrate (no timer, no deploy step, #69 makes it operator-present), so
# behind here means the new fork's STARTUP has never run on that box and will
# first run at the next power loss, on every box at once. WARN keeps exit 0
# reachable (a pending, operator-gated restart is not a red build) while making
# "fleet on mf.N" impossible to read as running mf.N.
# Notes built explicitly: ${n:+..} expands for "0" (see the 2b unk_note).
sub_unk_note=""; [ "$sub_unknown" -gt 0 ] && sub_unk_note=" ; $sub_unknown unit(s) UNOBSERVED (not current):$sub_unk_desc"
sub_none_note=""; [ -n "$sub_none" ] && sub_none_note=" ; no watched dist resolvable on:$sub_none"
# SX = a python process that CAN import a watched dist but neither its entry
# point nor its repo declares it: not judged, never silent (review A3).
sub_unjudged_note=""; [ "$sub_unjudged" -gt 0 ] && sub_unjudged_note=" ; $sub_unjudged unit(s) could import it but were not judged (no entry/repo evidence)"
if [ "$sub_boxes" = 0 ]; then
  unk "running substrate" "no box returned a substrate probe — not measured"
elif [ "$sub_behind" -gt 0 ]; then
  sub_sum=$(printf '%s' "$sub_sb_recs" | python3 "$HS_SUB_F" --summarize 2>/dev/null)
  sub_desc=$(printf '%s\n' "$sub_sum" | sed -n 's/^DESC//p')
  sub_cure=$(printf '%s\n' "$sub_sum" | sed -n 's/^CURE //p')
  # A summarizer that failed must not read as "no cure needed".
  [ -n "$sub_desc" ] || sub_desc=" (unit list UNAVAILABLE — summarize failed)"
  [ -n "$sub_cure" ] || sub_cure="cure UNAVAILABLE — summarize failed; restart only the units named in the SB records"
  warnf "running substrate" "$sub_behind unit(s) RUN an older ${HS_SUB_WANT% } copy than is INSTALLED (process started before the install):${sub_desc} — (dist,basis): entry = its own entry point needs it, script = its script file imports something that needs it, repo = repo code that may import it; ${sub_cure}${sub_unk_note}${sub_none_note}${sub_unjudged_note}"
elif [ "$sub_checked" = 0 ]; then
  # Boxes answered and NOTHING was judged: that is not "all current". A
  # resolution bug (review A1/A2) lands exactly here, so it must not PASS.
  unk "running substrate" "$sub_boxes box(es) answered but 0 units were judged — not measured${sub_unk_note}${sub_none_note}${sub_unjudged_note}"
elif [ "$sub_unknown" -gt 0 ]; then
  unk "running substrate" "$sub_checked unit(s) current${sub_unk_note}${sub_none_note}${sub_unjudged_note}"
else
  ok "running substrate" "$sub_checked unit(s) on $sub_boxes box(es) run the ${HS_SUB_WANT% } copy that is installed${sub_none_note}${sub_unjudged_note}"
fi

# 3. Full local suite — through the ONE launcher (2026-12-14).
#
# `scripts/run_suite.sh --wait` runs it (operator 12-14: "route honest_status
# through run_suite.sh"). This leg used to run its own pytest, which (a) kept a
# ~1.1 GB basetemp in /tmp — a RAM tmpfs — after every run (68% full after the
# 76fdbd75 gate), (b) raced any other suite on the box (the launcher could only
# REFUSE around it), and (c) could not see a mid-run tree edit, so a run that
# straddled an edit certified no committable tree. The launcher owns all three:
# a private TMPDIR removed on any exit, one suite at a time, a start/end tree
# fingerprint (VOID). Its verdict comes from the same shared classifier this
# leg used (pytest_verdict.sh via mf_pytest_checked — the 2026-07-28 lost-exit-
# code flap is handled THERE, pinned by test_pytest_verdict.sh).
#
# Mapping — PASS needs the exit code AND the verdict word to agree:
#   0 + PASS -> PASS    1 + FAIL -> FAIL
#   2 UNKNOWN, 3 refused, 5 VOID, any other exit, a missing launcher, or a
#   code/word disagreement -> UNKNOWN. Never a pass; a VOID or a refusal is
#   "not observed", not "proven bad".
# The launcher is a SIBLING OF THIS SCRIPT (the harness, not the tree under
# test: $REPO is overridable and the suite drives this gate against a fake
# repo); HS_RUN_SUITE is the test seam. The suite runs on $REPO with this
# gate's interpreter $PY (MF_PYTEST_PY) — the consumer-of-record venv above.
_hs_preserve() {  # keep the log of any non-green run (NOT /tmp: RTC-less Pis
                  # clear it on reboot). Overwrite on non-green ONLY, so a
                  # later green run cannot clobber the evidence.
  [ -s "$HS_TMP/pytest.log" ] || return 0
  _hs_fdir="${XDG_STATE_HOME:-$HOME/.local/state}/meshforge/hs_failures"
  mkdir -p "$_hs_fdir" 2>/dev/null \
    && cp "$HS_TMP/pytest.log" "$_hs_fdir/last_failure.log" 2>/dev/null \
    && printf ' — saved %s/last_failure.log' "$_hs_fdir"
}
if [ "$RUN_TESTS" = 1 ]; then
  _hs_rs="${HS_RUN_SUITE:-$(dirname "$0")/run_suite.sh}"
  if [ ! -x "$_hs_rs" ]; then
    unk "full suite" "$_hs_rs missing or not executable — suite NOT run (no fallback: the launcher is the one way)"
  else
    # Background + wait: a trapped signal interrupts `wait` at once (a
    # foreground child defers the trap until the whole suite ends).
    MF_REPO_ROOT="$REPO" MF_PYTEST_PY="$PY" "$_hs_rs" --wait \
      >"$HS_TMP/suite.out" 2>"$HS_TMP/suite.err" &
    _hs_rs_pid=$!
    wait "$_hs_rs_pid"; rc=$?
    _hs_rs_pid=""
    _hs_line="$(head -n 1 "$HS_TMP/suite.out")"
    _hs_class="${_hs_line%% *}"
    _hs_why="${_hs_line#"$_hs_class"}"; _hs_why="${_hs_why# }"
    # The launcher names its log on stderr ("run_suite: id=<id>  verdict: …
    # log: <path>"; format pinned in test_run_suite.py). Copied into HS_TMP so
    # _hs_preserve keeps it beyond the launcher's own state dir.
    _hs_log="$(sed -n 's/^run_suite: id=.*  log: //p' "$HS_TMP/suite.err" | tail -n 1)"
    [ -n "$_hs_log" ] && cp "$_hs_log" "$HS_TMP/pytest.log" 2>/dev/null
    _hs_where="${_hs_log:+ — log $_hs_log}"
    case "$rc:$_hs_class" in
      0:PASS) ok  "full suite" "$_hs_why (run_suite)" ;;
      1:FAIL) bad "full suite" "$_hs_why$(_hs_preserve)$_hs_where" ;;
      3:*)    unk "full suite" "$(grep -A2 'REFUSED' "$HS_TMP/suite.err" | sed 's/^run_suite: //' | tr '\n' ' ' | cut -c1-240)— suite NOT run" ;;
      5:VOID) unk "full suite" "VOID — $_hs_why$_hs_where" ;;
      *)      unk "full suite" "run_suite exit $rc: ${_hs_line:-no verdict line} — not a verdict$(_hs_preserve)$_hs_where" ;;
    esac
  fi
else
  unk "full suite" "skipped (--quick) — not verified"
fi

# 4. Lint — real exit code.
"$PY" "$REPO/scripts/lint.py" --all >$HS_TMP/lint.log 2>&1; rc=$?
if [ "$rc" = 0 ]; then ok "lint" "exit 0"
else bad "lint" "exit $rc — $(grep -E '\[E\]' $HS_TMP/lint.log | tail -1)"; fi

# 5. Live honesty assert — no displayed confirmation_rate may exceed 1.0
#    (the exact #74 false-green: a rate that read 1.64 = ">164% confirmed").
viol=""; checked=0; det=""; cr_unreach=0; cr_blind=0
for b in $BOXES; do
  # Liveness token, as the SHA leg has had since 2026-07-28: an empty answer
  # used to mean "no map served here" AND "the box did not answer", and the
  # leg printed PASS over a fleet with an unreachable box silently dropped
  # (§3 drill 2026-09-07). Down is UNKNOWN; up-with-no-map is nothing to check.
  if fleet_posture_is_silent "$b" 2>/dev/null; then det="$det $b:dormant"; continue; fi
  # The snapshot leg (2026-11-07): a gateway-ONLY box (moc3: no map by design)
  # answers :5000 with nothing, but its gateway publishes the same
  # confirmation_rate to delivery_snapshot.json. Until this the leg skipped it
  # as "no map served here" and printed "N checked" with the one gateway-only
  # box silently missing — the 08-09 sibling-branch tell (the watchdog probe
  # learned this fallback; this leg never did). The box's OWN clock rides along
  # so freshness is judged on the writer's clock, not ours.
  # `curl -f` (r2 F1): a 5xx body — the map's own JSON error envelope — is not
  # a rate. Without -f it shadowed the snapshot and read `none` → PASS, while
  # the watchdog (HTTPError → file fallback) read the snapshot: two consumers,
  # two verdicts on one box. Now a failing map falls through like it does there.
  raw=$(run_on "$b" "echo HSUP; curl -sf --max-time 8 http://localhost:5000/api/gateway/delivery 2>/dev/null; echo; echo HSSNAP; date +%s; cat ~/.local/share/meshforge/delivery_snapshot.json 2>/dev/null; echo; echo HSEND")
  [ "$(printf '%s\n' "$raw" | sed -n '1p')" = "HSUP" ] || { cr_unreach=$((cr_unreach+1)); det="$det $b:unreach"; continue; }
  # r3 F10: a session that died AFTER the liveness token (a wedged :5000 holds
  # it the whole --max-time) left every later section empty and read `box:-`
  # → PASS. The box must reach the END marker, or it did not answer.
  printf '%s\n' "$raw" | grep -qx HSEND || { cr_unreach=$((cr_unreach+1)); det="$det $b:truncated"; continue; }
  raw=$(printf '%s\n' "$raw" | sed '/^HSEND$/,$d')
  j=$(printf '%s\n' "$raw" | sed -n '2,/^HSSNAP$/p' | sed '/^HSSNAP$/d' | sed '/^[[:space:]]*$/d')
  if [ -n "$j" ]; then
    src="api"; sfx=""
    v=$(printf '%s' "$j" | python3 "$HS_HERE/lib/conf_rate_verdict.py" api 2>&1 | tail -1)
  else
    snap=$(printf '%s\n' "$raw" | sed -n '/^HSSNAP$/,$p' | sed '1d')
    snap_now=$(printf '%s\n' "$snap" | sed -n '1p')
    snap_body=$(printf '%s\n' "$snap" | sed -n '2,$p')
    # Up, no map answered AND no gateway snapshot: nothing to check here —
    # but NAMED, never dropped. A non-numeric clock line beside an empty body
    # is a snapshot whose `date` line went missing (r2 F6), not an absence.
    # The snapshot path follows the ssh user's ~: run this gate as the
    # operator (the gateway's own user), not under sudo.
    if [ -z "$snap_body" ] && { [ -z "$snap_now" ] || [[ "$snap_now" =~ ^[0-9]+$ ]]; }; then
      det="$det $b:-"; continue
    fi
    src="snapshot"; sfx="(snapshot)"
    v=$(printf '%s' "$snap_body" | HS_SNAP_NOW="$snap_now" \
        python3 "$HS_HERE/lib/conf_rate_verdict.py" snapshot 2>&1 | tail -1)
  fi
  # ONE verdict for both sources (r2: the two inline judges disagreed on the
  # same value and the API one fail-OPENED). Freshness rules come from
  # judge_gateway_state(), the watchdog's own (honest_failure_modes #5).
  case "$v" in
    OK:*)    checked=$((checked+1)); det="$det $b:${v#OK:}$sfx" ;;
    NONE)    checked=$((checked+1)); det="$det $b:none$sfx" ;;
    VIOL:*)  checked=$((checked+1)); det="$det $b:VIOL=${v#VIOL:}$sfx"; viol="$viol$b:VIOL=${v#VIOL:}$sfx " ;;
    BLIND:*) cr_blind=$((cr_blind+1)); det="$det $b:${v#BLIND:}" ;;
    *)       # the verdict program printed no token: OUR instrument, unobservable
             cr_blind=$((cr_blind+1)); det="$det $b:$src-verdict-no-token($(printf '%s' "$v" | tr -s ' \t\n' ' ' | cut -c1-80))" ;;
  esac
done
if [ -n "$viol" ]; then bad "live conf_rate<=1.0" "$viol"
elif [ "$cr_unreach" -gt 0 ]; then unk "live conf_rate<=1.0" "$checked checked, $cr_unreach box(es) unreachable — not a fleet-wide assertion;$det"
elif [ "$cr_blind" -gt 0 ]; then unk "live conf_rate<=1.0" "$checked checked, $cr_blind box(es) whose rate could not testify (stale/broken source or verdict failed) — not a fleet-wide assertion;$det"
elif [ "$checked" = 0 ]; then unk "live conf_rate<=1.0" "no box served /api/gateway/delivery or a fresh gateway snapshot;$det"
elif [ "$FLEET_SSOT" = 0 ]; then
  # A violation found here is still real (the bad branch above stands), but
  # "no violation" over one box is not the fleet-wide assertion this leg names.
  unk "live conf_rate<=1.0" "$checked checked, THIS box only — no fleet_hosts SSOT, fleet unverified;$det"
else ok "live conf_rate<=1.0" "$checked checked;$det"; fi

# 6. Watchdog — classify by severity. A WEDGE is real breakage (FAIL); a
#    DEGRADED signal is a surfaced concern (WARN), loud but not necessarily
#    this code's fault. Unreachable box = UNKNOWN (can't confirm clean).
#    Verdict = worst present, ordered FAIL(wedge) > UNKNOWN(unreach) >
#    WARN(degraded) > PASS — a signal is never hidden behind a green line.
# Watchdog freshness threshold. The watchdog tick is 30s (DEFAULT_TICK_S); >10
# ticks with no fresh write means the loop wedged and its last (possibly
# 0-signal) snapshot is STALE — which would otherwise read as "clean" here: the
# §3c "active != doing the job" false-green, for the watchdog daemon ITSELF. A
# watchdog self-probe can't catch a wedged loop (a stuck loop never runs the
# probe), so this EXTERNAL gate is the non-circular check. Disabled (0) in
# fixture mode (HONEST_WD_PATH set), where fixtures carry a static ts, unless
# HONEST_WD_STALE_S is set explicitly to exercise the stale path.
if [ -n "${HONEST_WD_STALE_S:-}" ]; then WD_STALE_S="$HONEST_WD_STALE_S"
elif [ -n "${HONEST_WD_PATH:-}" ]; then WD_STALE_S=0
else WD_STALE_S=300; fi

wedge_t=0; deg_t=0; held_t=0; fnd_t=0; clean=0; unreach=0; nowd=0; wdfault=0; wddormant=0; sigdesc=""
wdmissing=0; nowdunk=0
btotal=$(echo $BOXES | wc -w)
# DECLARED watchdog state per box, resolved ONCE (one python call, not one per
# box). Until 2026-09-10 this leg inferred an absent watchdog from
# LoadState=not-found alone and dropped the box from the denominator — so
# lehua, whose role DECLARES `meshforge-watchdog: absent` with a written
# rationale, and a box that had simply LOST its watchdog read identically, and
# the benign reading won. A box losing its watchdog made the fleet look
# CLEANER: wdtotal shrank while clean/wdtotal stayed green.
# Unresolvable stays `unknown` and is NEVER collapsed into absent.
# HONEST_WD_DECL overrides the resolved table with a fixture — ONLY so this
# gate's own tests can drive the three branches below. Without it the
# `declared enabled but missing` branch could never be exercised, and a branch
# that has never fired is not evidence that it works.
if [ -n "${HONEST_WD_DECL:-}" ]; then
  WD_DECL="$HONEST_WD_DECL"
else
  # Inside HS_TMP so the EXIT/INT/TERM traps above already remove it. A bare
  # mktemp here leaked one file per run, and this gate runs from cron; a fixed
  # /tmp name would be worse still — shared fixed tmp names are the 07-28 route
  # into a false NOT-GREEN this file's own header warns about.
  WD_DECL="$HS_TMP/wd_declared.tsv"
  timeout 60 python3 "$REPO/scripts/role_declared_services.py" \
    --service meshforge-watchdog $BOXES >"$WD_DECL" 2>/dev/null || : >"$WD_DECL"
fi
wd_declared() {  # $1=box -> enabled|disabled|absent|unknown
  awk -v b="$1" -F'\t' '$1==b{print $2; f=1; exit} END{if(!f) print "unknown"}' "$WD_DECL"
}
for b in $BOXES; do
  # Fetch the box's OWN clock alongside its watchdog.json in ONE round-trip, so
  # the freshness age is computed same-clock — never this box's clock vs that
  # box's ts (cross-machine wall-clock is forgeable: honest_failure #6). The
  # unit ACTIVE state and LOAD state ride the SAME round-trip (2026-07-28) to
  # split what an empty answer used to conflate — see below. Each field is
  # forced to exactly one line so the positional parse cannot shear.
  # Posture first — a declared-dormant box is not sshed (finding 24).
  if fleet_posture_is_silent "$b" 2>/dev/null; then wddormant=$((wddormant+1)); sigdesc="$sigdesc $b:dormant"; continue; fi
  raw=$(run_on "$b" "date +%s 2>/dev/null; { systemctl is-active meshforge-watchdog.service 2>/dev/null || echo absent; } | head -1; { systemctl show meshforge-watchdog.service -p LoadState --value 2>/dev/null || echo unknown; } | head -1; echo '---WDSEP---'; cat $WD_PATH 2>/dev/null")
  rnow=$(printf '%s\n' "$raw" | sed -n '1p')
  wunit=$(printf '%s\n' "$raw" | sed -n '2p')
  wload=$(printf '%s\n' "$raw" | sed -n '3p')
  w=$(printf '%s\n' "$raw" | awk 'f{print} /^---WDSEP---$/{f=1}')
  # FOUR states, not one (widening the list to the whole fleet exposed the
  # conflation; the fourth split off 2026-07-28 review): the box is DOWN; the
  # box is up with NO watchdog unit installed (LoadState=not-found — a
  # MeshAnchor-only box, a legitimately-absent organ, excluded from the
  # denominator, never counted as blindness); the unit is INSTALLED but not
  # running (failed/crashlooping/stopped — a FAULT: the #82 class,
  # NRestarts=7842 undetected 10 days, read GREEN here because anything
  # non-"active" was excused as absent); or the watchdog is ACTIVE yet wrote
  # no state, which stays UNKNOWN-loud (honest_failure_modes #2). Only
  # LoadState distinguishes absent from broken — is-active prints "inactive"
  # for both a missing unit and a dead one.
  if [ -z "$rnow" ]; then unreach=$((unreach+1)); sigdesc="$sigdesc $b:unreach"; continue; fi
  if [ "$wload" = "loaded" ] && [ "$wunit" != "active" ]; then
    wdfault=$((wdfault+1)); sigdesc="$sigdesc $b:WATCHDOG-UNIT-$wunit"; continue
  fi
  if [ -z "$w" ] && [ "$wunit" != "active" ]; then
    # THREE outcomes, not one. Observed-absent is only half the fact; the other
    # half is whether the role DECLARED it absent. Collapsing them is how a
    # lost watchdog hid inside a legitimate exclusion.
    case "$(wd_declared "$b")" in
      absent|disabled)
        # Absent BY DESIGN. Excluded from the denominator, and labelled so the
        # next reader does not mistake it for a fault the way one did on
        # 2026-09-10 — the label is the fix as much as the branch is.
        nowd=$((nowd+1)); sigdesc="$sigdesc $b:no-watchdog(declared-absent,by-design)"; continue ;;
      enabled)
        # The role says this box RUNS a watchdog and no unit is installed.
        # That is provisioning drift — a fault, not an absent organ.
        wdmissing=$((wdmissing+1)); sigdesc="$sigdesc $b:WATCHDOG-MISSING(role declares enabled)"; continue ;;
      *)
        # No resolvable declaration. Treated exactly as before — excluded from
        # the denominator, the leg claims NOTHING about this box — but LABELLED
        # so the blind spot is visible instead of implied.
        #
        # Deliberately NOT escalated to a gate-level UNKNOWN. Role stamps are a
        # re-derived CACHE, and utils.fleet_naming's tri-state contract says the
        # safe reading of unknown is "keep watching", not "go red": a new or
        # unstamped box would otherwise turn the whole gate UNKNOWN over
        # something no operator can act on. The actionable half of this class —
        # declared ENABLED but missing — is caught by the branch above.
        nowdunk=$((nowdunk+1)); sigdesc="$sigdesc $b:no-watchdog($wunit,declaration-unknown)"; continue ;;
    esac
  fi
  if [ -z "$w" ]; then
    unreach=$((unreach+1)); sigdesc="$sigdesc $b:ACTIVE-but-no-state"; continue
  fi
  p=$(printf '%s' "$w" | python3 -c 'import sys,json
try: d=json.load(sys.stdin)
except Exception: print("PARSE"); sys.exit()
s=d.get("signals",[])
# A signal carrying extra.unobserved_hold is LAST-KNOWN, not observed this
# tick (watchdog_tracker re-emits it so silence cannot read as recovery).
# Reporting it as "degraded" alongside live observations is the exact
# conflation this gate exists to prevent -- unobservable is UNKNOWN, not
# proven-bad. moc5 2026-07-27 held kernel_reboot_pending for 347 ticks
# after the condition was cured, because its probe was masked by the
# units OWN ProtectKernelModules=yes and could never see again.
# NOTE: no apostrophes below -- this whole block lives inside python3 -c
# single quotes, and one contraction ends the shell string (caught by
# bash -n 2026-07-27).
def _held(x):
    e=x.get("extra") or {}
    return bool(isinstance(e,dict) and e.get("unobserved_hold"))
live=[x for x in s if not _held(x)]
held=[x for x in s if _held(x)]
wg=sum(1 for x in live if x.get("severity")=="wedge")
dg=len(live)-wg
hd=len(held)
ts=d.get("ts")
tsf=("%.3f"%ts) if isinstance(ts,(int,float)) else "NOTS"
def _fmt(xs,suf=""):
    return ",".join("%s(%s%s)"%(x.get("class","?"),x.get("severity","?"),suf) for x in xs)
# 2026-12-19: an OBSERVE-ONLY class never builds a Signal; when it SAW its
# fault it notes the coverage disposition finding (decision (d)). Reading
# Signals alone, this gate said fully verified green while two radios read 0
# nodes online for 7 days. Only dict cells with disp == finding count.
cov=d.get("coverage")
fnd=sorted(k for k,v in (cov.items() if isinstance(cov,dict) else []) if isinstance(v,dict) and v.get("disp")=="finding")
cl=",".join(z for z in (_fmt(live), _fmt(held,",held-blind"), ",".join("%s(finding)"%k for k in fnd)) if z)
print("%d %d %d %d %s %s"%(wg,dg,hd,len(fnd),tsf,cl))' 2>/dev/null)
  # Unreadable/garbage watchdog.json is UNKNOWN, never "clean" — a file I
  # can't parse must not read as healthy (the exact false-green this tool
  # exists to prevent; caught by the classifier drill 2026-06-15).
  if [ -z "$p" ] || [ "$p" = "PARSE" ]; then
    unreach=$((unreach+1)); sigdesc="$sigdesc $b:unparseable"; continue
  fi
  wg=$(printf '%s' "$p" | awk "{print \$1}"); dg=$(printf '%s' "$p" | awk "{print \$2}")
  hd=$(printf '%s' "$p" | awk "{print \$3}"); fn=$(printf '%s' "$p" | awk "{print \$4}")
  ts=$(printf '%s' "$p" | awk "{print \$5}"); cl=$(printf '%s' "$p" | cut -d" " -f6-)
  # Freshness gate: a valid-but-stale snapshot (wedged loop) is NOT clean.
  # Same UNKNOWN tier as unparseable — old signals are not current truth.
  # A snapshot with NO usable ts cannot prove its age either: it read
  # "1/1 clean" under the stale gate (§3 drill 2026-09-07) — the absent value
  # landing in the healthy domain (honest_failure_modes #1).
  if [ "$WD_STALE_S" -gt 0 ]; then
    if [ "$ts" = "NOTS" ]; then
      unreach=$((unreach+1)); sigdesc="$sigdesc $b:no-ts(age unobservable)"; continue
    fi
    # The age was `awk "BEGIN{printf ..., $rnow - $ts}"` and an EMPTY result
    # silently SKIPPED the stale gate (finding 14a): a .bashrc echo landing in
    # the box's `date +%s` line made a days-old snapshot read clean. Both
    # operands are validated as integers; anything else is its own UNKNOWN
    # state, never a fresh-looking number.
    case "$rnow" in ''|*[!0-9]*)
      unreach=$((unreach+1)); sigdesc="$sigdesc $b:clock-unreadable('${rnow:0:24}')"; continue ;;
    esac
    tsi=${ts%.*}
    case "$tsi" in ''|*[!0-9]*)
      unreach=$((unreach+1)); sigdesc="$sigdesc $b:ts-unreadable('${ts:0:24}')"; continue ;;
    esac
    age=$((rnow - tsi))
    # A snapshot stamped in the box's own FUTURE is a stepped clock (RTC-less
    # Pi; honest_failure_modes #6) and cannot prove its age. 60s of grace: the
    # `date` runs BEFORE the `cat` in the same round-trip, so a tick landing
    # between them legitimately reads a second or two "young".
    if [ "$age" -lt -60 ]; then
      unreach=$((unreach+1)); sigdesc="$sigdesc $b:future-stamped(${age#-}s — clock stepped)"; continue
    fi
    if [ "$age" -gt "$WD_STALE_S" ]; then
      unreach=$((unreach+1)); sigdesc="$sigdesc $b:stale(${age}s)"; continue
    fi
  fi
  held_t=$((held_t+${hd:-0}))
  if [ "${wg:-0}" = 0 ] && [ "${dg:-0}" = 0 ] && [ "${hd:-0}" = 0 ] && [ "${fn:-0}" = 0 ]; then clean=$((clean+1))
  else sigdesc="$sigdesc $b:[$cl]"; wedge_t=$((wedge_t+wg)); deg_t=$((deg_t+dg)); fnd_t=$((fnd_t+${fn:-0})); fi
done
# Order is deliberate: proven-bad outranks unobservable outranks WARN. A held
# signal is last-known evidence from a BLIND observer — UNKNOWN by this
# project's tiering — and UNKNOWN outranks WARN (finding 12, 2026-09-09):
# `deg_t` used to be judged before `held_t`, so a held-blind box beside any
# other box's live degraded signal yielded WARN / exit 0, while the held
# signal ALONE yielded UNKNOWN / exit 2. Adding a fault made the gate greener.
# A held signal never reaches WARN/FAIL on its own; a live degraded signal
# rides along in the UNKNOWN line so it is not hidden either.
# Declared-absent and declaration-unknown both leave the denominator: neither
# can be judged clean. A box whose role declares the watchdog ENABLED stays IN
# (wdmissing), because a missing-but-required watchdog is a fault to report,
# not a box to quietly stop counting.
wdtotal=$((btotal - nowd - nowdunk - wddormant))
if [ "$wedge_t" -gt 0 ]; then bad "watchdog (wedge)" "$wedge_t WEDGE + $deg_t degraded across fleet:$sigdesc"
elif [ "$wdfault" -gt 0 ]; then bad "watchdog (unit down)" "$wdfault box(es) with the watchdog unit installed but not running — a dead watchdog is a fault, not an absent organ:$sigdesc"
elif [ "$wdmissing" -gt 0 ]; then bad "watchdog (missing)" "$wdmissing box(es) whose ROLE declares meshforge-watchdog enabled but no unit is installed — provisioning drift, not an absent organ:$sigdesc"
elif [ "$unreach" -gt 0 ]; then unk "watchdog signals" "$clean/$wdtotal clean, $unreach unreachable/stale:$sigdesc"
elif [ "$held_t" -gt 0 ]; then unk "watchdog signals" "$held_t held-blind (last-known, observer cannot see) beside $deg_t live degraded, 0 wedge:$sigdesc"
elif [ "$deg_t" -gt 0 ]; then warnf "watchdog (degraded)" "$deg_t degraded$( [ "$fnd_t" -gt 0 ] && printf ' + %s observe-only finding(s) (seen, not paged)' "$fnd_t"), 0 wedge:$sigdesc"
# An observe-only FINDING (no Signal by design) is a WARN like a degraded
# signal — a seen fault, never "clean"; not a FAIL (paging waits for an
# unforgeable source, operator 12-18). --strict promotes it like any WARN.
elif [ "$fnd_t" -gt 0 ]; then warnf "watchdog (finding)" "$fnd_t observe-only finding(s) (seen, not paged), 0 degraded, 0 wedge:$sigdesc"
elif [ "$wdtotal" = 0 ]; then unk "watchdog signals" "no box ran a watchdog:$sigdesc"
elif [ "$FLEET_SSOT" = 0 ]; then
  # Clean on the one box we could enumerate. A real signal here still outranks
  # this (the branches above run first) — but silence across a fleet we cannot
  # even list is unobservable, and unobservable is never a pass.
  unk "watchdog signals" "$clean/$wdtotal clean on THIS box only — no fleet_hosts SSOT, fleet not observed${sigdesc:+;$sigdesc}"
else ok "watchdog signals" "$clean/$wdtotal clean, 0 signals${sigdesc:+;$sigdesc}"; fi

# --- dependency findings -----------------------------------------------------
# Reads the two dependency checks' artifacts. Added 2026-09-05 because both were
# WRITERS WITH NO READER: dep_advisory_check.py shipped 09-04 and dep_range_check.py
# 09-05, each dutifully writing a finding file that nothing consumed — no mini
# rule, no probe, no gate leg. A finding only a human who remembers to `cat` it
# will ever see is the half-wired detector shape (honest_failure_modes #4), and
# it is how the cryptography pin stayed invisible for six months in the first
# place. One leg, both artifacts.
#
# The two answer DIFFERENT halves and neither substitutes for the other:
#   ~/.meshforge-dep-ADVISORY      — what the fleet has INSTALLED (the stock)
#   ~/.meshforge-dep-RANGE-FINDING — what the manifests DECLARE (the inflow)
#
# Findings are a WARN, not a FAIL, for the same reason the watchdog leg is: they
# are a real fleet condition, not evidence this repo's code is broken. --strict
# promotes them. But a MISSING or STALE status file is UNKNOWN, never a pass —
# "no finding file" and "the check has not run in days" look identical on disk,
# and collapsing them would let a dead timer read as safety. Both timers are
# daily, so 48h is two missed windows.
dep_stale_h=48
dep_note=""; dep_state="ok"
for pair in "advisories:.meshforge-dep-advisories:.meshforge-dep-ADVISORY:installed" \
            "ranges:.meshforge-dep-ranges:.meshforge-dep-RANGE-FINDING:declared"; do
  IFS=: read -r dlabel dstatus dfind dwhat <<<"$pair"
  spath="$HOME/$dstatus"; fpath="$HOME/$dfind"
  if [ ! -f "$spath" ]; then
    dep_note="$dep_note ${dwhat}:never-ran"; dep_state="unk"; continue
  fi
  # `stat … || echo 0` was the epoch-0 sentinel persistent_issues names
  # (finding 14b): an unreadable status file read as 56 years STALE — a true
  # UNKNOWN wearing a stale number. Tri-state: unreadable is its own state,
  # a future mtime is a stepped clock (honest_failure_modes #6), never fresh.
  if ! _dep_mt=$(stat -c %Y "$spath" 2>/dev/null) || [ -z "$_dep_mt" ]; then
    dep_note="$dep_note ${dwhat}:mtime-unreadable"; dep_state="unk"; continue
  fi
  age_h=$(( ( $(date +%s) - _dep_mt ) / 3600 ))
  if [ "$age_h" -lt 0 ]; then
    dep_note="$dep_note ${dwhat}:FUTURE-STAMPED(${age_h#-}h — clock stepped)"; dep_state="unk"; continue
  fi
  if [ "$age_h" -gt "$dep_stale_h" ]; then
    dep_note="$dep_note ${dwhat}:STALE(${age_h}h)"; dep_state="unk"; continue
  fi
  # The installed-stock record must SAY it is a fleet run. 2026-09-06: a
  # `--host X` spot-check overwrote the ten-box file twice in one session and
  # this leg reported 4, then 7 findings while the fleet number was 22. The
  # script now writes narrow runs to `.scoped` siblings and stamps the
  # canonical pair `# scope: fleet`; a file without the stamp is a narrow view,
  # an older script, or a hand copy — none of which is the fleet's answer.
  if [ "$dwhat" = installed ] && ! grep -q '^# scope: fleet' "$spath" 2>/dev/null; then
    dep_note="$dep_note ${dwhat}:NOT-A-FLEET-RUN(no scope stamp)"; dep_state="unk"; continue
  fi
  # A status file whose body opens with UNKNOWN (gh unauthenticated, host list
  # unreadable) is a run that never looked; the finding file beside it is a
  # leftover from the last run that did, not this one's verdict.
  if grep -v '^#' "$spath" 2>/dev/null | head -1 | grep -q '^UNKNOWN'; then
    dep_note="$dep_note ${dwhat}:$(grep -v '^#' "$spath" | head -1 | cut -c1-60)"; dep_state="unk"; continue
  fi
  # A run that LOOKED but could not see PART of the fleet lists its blind
  # spots in the header (`# boxes observed: N/M  UNKNOWN: …` — a box
  # unreachable, a package query timed out, the manager unable to read the
  # security archive). This leg used to read only the first body line and
  # the finding file, so a partial view read as a clean bill (operator
  # decision 2026-11-04, dep-advisory review r5 #1). Partial blindness is
  # UNKNOWN and outranks a finding, as a missing half does above.
  _dep_blind=$(grep -m1 '^# boxes observed:.*UNKNOWN:' "$spath" 2>/dev/null \
               | sed 's/.*UNKNOWN:[[:space:]]*//' | tr -d '\r' \
               | sed -E 's/[[:space:]]*,[[:space:]]*/, /g; s/[[:space:]]+$//')
  # ^ normalised ONCE, here (r7d): the note, the cut and the clock pointer
  # below all parse this one string. The writer (dep_advisory_check.py) joins
  # with ", " and \n today; a CR left in would overwrite the verdict on the
  # operator's terminal, and two parsers of one header disagree on its count.
  # An unjudgeable update-stamp (`<host>/apt-update-stamp`) KEEPS the run
  # UNKNOWN (operator, r7 #8). The running-code skew leg above already
  # MEASURED every answering box's clock against this manager
  # (`skew_clock_desc`: " host(delta) …"); when a stamp-blind host is in it,
  # say so ONCE, listing the hosts — no second detector, and no second copy
  # of the clock remedy (that lives in the skew leg's clock_note, hfm #5).
  # It is CO-OCCURRENCE, never a cause (r7b review): the token also means "old
  # reporter, no stamp field"; the delta may be `clock unreadable` or AHEAD;
  # and the clock is read NOW while the stamp was judged at sweep time.
  # Built from the FULL list, before the cut below. Silence is NOT "clock
  # fine": the skew leg sees only boxes that answered with a repo, under its
  # own host list.
  _dep_clk=""
  IFS=',' read -ra _dep_toks <<<"$_dep_blind"   # no word-split, no glob
  for _dep_tok in "${_dep_toks[@]}"; do
    _dep_tok="${_dep_tok#"${_dep_tok%%[![:space:]]*}"}"   # trim both ends
    _dep_tok="${_dep_tok%"${_dep_tok##*[![:space:]]}"}"   # ([:space:] has CR)
    case "$_dep_tok" in */apt-update-stamp) ;; *) continue ;; esac
    _dep_h="${_dep_tok%/apt-update-stamp}"
    case "${_dep_clk} " in *" ${_dep_h}("*) continue ;; esac   # once per host
    case "${skew_clock_desc:-} " in
      *" ${_dep_h}("*)
        _dep_d="${skew_clock_desc#*" ${_dep_h}("}"; _dep_d="${_dep_d%%)*}"
        _dep_clk="${_dep_clk} ${_dep_h}(${_dep_d})" ;;
    esac
  done
  [ -n "$_dep_clk" ] && _dep_clk="; stamp-blind box(es) whose clock disagrees with, or could not be read by, this manager NOW:${_dep_clk} (box minus manager, negative = box behind; running-code skew leg; read this run, not when the stamp was judged)"
  # A long list is cut for the one-line note — but the cut is SAID, with the
  # entry count, and any `manager:` entry (the sweep's own blindness, a
  # different class from a box's, appended LAST so first to be cut) is
  # always named (r6 #8). Matched by prefix, so no token is duplicated here.
  # Packed by WHOLE entry (r7 #7/#6b): a character cut printed a single
  # over-80 first entry mid-path (a pipx site-packages path is ~85) and
  # dropped an entry ending exactly at col 80. An entry too long alone keeps
  # its identity, `host/pkg@…`; `manager:` entries go only in "incl.".
  if [ "${#_dep_blind}" -gt 80 ]; then
    IFS=',' read -ra _dep_all <<<"$_dep_blind"   # normalised ", " above
    _dep_total=${#_dep_all[@]}; _dep_mgr=""; _dep_short=""; _dep_full=""
    for _dep_tok in "${_dep_all[@]}"; do   # no break: the manager entry is LAST
      _dep_tok="${_dep_tok# }"
      case "$_dep_tok" in manager:*) _dep_mgr="${_dep_mgr:+$_dep_mgr }$_dep_tok"; continue ;; esac
      [ -n "$_dep_full" ] && continue
      if [ "${#_dep_tok}" -gt 80 ]; then
        case "$_dep_tok" in *@*) _dep_tok="${_dep_tok%%@*}@…" ;; *) _dep_tok="${_dep_tok:0:77}…" ;; esac
      fi
      _dep_try="${_dep_short:+$_dep_short, }$_dep_tok"
      if [ "${#_dep_try}" -gt 80 ] && [ -n "$_dep_short" ]; then _dep_full=1; continue; fi
      _dep_short="$_dep_try"
    done
    # "…" only when a box entry was actually LEFT OUT (r7e #3): an overflow
    # made only by the manager entry omits nothing, and "…" would say it did.
    _dep_blind="${_dep_short}${_dep_full:+ …} (${_dep_total} total${_dep_mgr:+; incl. ${_dep_mgr}})"
  fi
  if [ -n "$_dep_blind" ]; then
    # Still say what the run DID see (r6 #7) — but from the header's
    # `# findings this run: N`, never the finding file: a partial run with no
    # findings KEEPS the previous file, so counting it reports last run's.
    _dep_n=$(sed -n 's/^# findings this run: \([0-9][0-9]*\).*/\1/p' "$spath" 2>/dev/null | head -1)
    if [ -n "$_dep_n" ]; then
      _dep_seen="${_dep_n} finding(s) among the boxes seen"
    else
      _dep_seen="findings uncounted — status file predates the count line"
    fi
    dep_note="$dep_note ${dwhat}:PARTIAL-VIEW(unknown: ${_dep_blind}; ${_dep_seen}${_dep_clk})"; dep_state="unk"; continue
  fi
  if [ -f "$fpath" ]; then
    # `grep -c … || echo 0` yielded the TWO-line value $'0\n0' on a file with
    # no findings (grep -c prints its 0 AND exits 1), and any finding file at
    # all flipped the leg to WARN (finding 14c). Count non-blank,
    # non-comment lines; an unreadable file is UNKNOWN; zero findings is OK.
    n=$(grep -cvE '^[[:space:]]*(#|$)' "$fpath" 2>/dev/null); _grc=$?
    if [ "$_grc" -gt 1 ] || [ -z "$n" ]; then
      dep_note="$dep_note ${dwhat}:finding-file-unreadable"; dep_state="unk"; continue
    fi
    if [ "$n" -gt 0 ]; then
      dep_note="$dep_note ${dwhat}:${n}_finding(s)"
      [ "$dep_state" != "unk" ] && dep_state="warn"
    else
      dep_note="$dep_note ${dwhat}:clean(${age_h}h, finding file empty)"
    fi
  else
    dep_note="$dep_note ${dwhat}:clean(${age_h}h)"
  fi
done
case "$dep_state" in
  unk)  unk   "dependency findings" "could not confirm both halves —$dep_note (a check that stopped running is not a clean bill)" ;;
  warn) warnf "dependency findings" "$dep_note — see ~/.meshforge-dep-ADVISORY / ~/.meshforge-dep-RANGE-FINDING" ;;
  *)    ok    "dependency findings" "$dep_note" ;;
esac

# --- db integrity ------------------------------------------------------------
# PRAGMA integrity_check, read-only, as the operator, over every SQLite file under
# each box's MeshForge AND MeshAnchor data dirs (fleet_roles.yaml foundation.data_roots; 2026-12-20). Why: the SQLite WAL-reset race
# (Debian #1158465, fleet lib unfixed) + two measured multi-writer DBs; nothing
# checked. ALL logic lives in utils.db_integrity (--summary per box, --judge
# here) so it is testable; this block only fans out. Boxes run in PARALLEL
# (one box's slow DB must not serialise the gate). A box with no MeshForge
# checkout cannot run the checker: its NOREPO line goes to the judge = WARN (a
# tooling boundary with DBs in scope, never by design — Fable r2 #1; no box
# has that shape as of 12-20, meshanchor-server carries a checkout).
_dbi_dir="$HS_TMP/dbi"; mkdir -p "$_dbi_dir"; _dbi_note=""; _dbi_pids=""
# A LOCAL bound per box (Fable r1 #8): the remote `timeout 150` cannot stop an
# ssh that connected and then stalled, and a bare `wait` also waited on every
# unrelated child of this script. Same self/ssh dispatch as run_on, plus the
# bound (run_on is a function; `timeout` can only wrap a command).
_DBI_BOX_TIMEOUT="${HS_DBI_BOX_TIMEOUT:-180}"
_dbi_run() {  # $1=box $2=command
  if [ "$1" = "$SELF" ]; then timeout -k 10 "$_DBI_BOX_TIMEOUT" bash -c "$2" 2>/dev/null
  else timeout -k 10 "$_DBI_BOX_TIMEOUT" $SSH "$1" "$2" 2>/dev/null; fi
}
for b in $BOXES; do
  if fleet_posture_is_silent "$b" 2>/dev/null; then _dbi_note="$_dbi_note $b:dormant"; continue; fi
  # Straight to the file, never `$(…)`: a descendant that keeps stdout open
  # after the bounded command exits held a command substitution past every
  # timeout (Fable r5 #7); a file write does not wait for it.
  ( _dbi_run "$b" "if [ -d $REPO/src/utils ]; then cd $REPO && PYTHONPATH=src timeout -k 10 150 nice -n 19 ionice -c3 python3 -m utils.db_integrity --summary --timeout 30 --budget 120; echo \"DBIRC=\$?\"; else echo NOREPO; fi" > "$_dbi_dir/$b.out" ) &
  _dbi_pids="$_dbi_pids $!"
done
for _dbi_p in $_dbi_pids; do wait "$_dbi_p"; done
: > "$_dbi_dir/lines"
for b in $BOXES; do
  fleet_posture_is_silent "$b" 2>/dev/null && continue
  # A missing .out is that box's blindness, never a skip: the judge sees it.
  _dbi_rc=$(sed -n 's/^DBIRC=\([0-9]*\)$/\1/p' "$_dbi_dir/$b.out" 2>/dev/null | tail -1)
  # EVERY output line goes to the judge as its own line for this box — never
  # `tail -1` (Fable r3 #4: a damaged summary followed by stray stdout was
  # discarded). The judge's duplicate rule makes >1 line blind, and its ONE
  # named-damage point still FAILs on damage in ANY of them.
  _dbi_any=0
  while IFS= read -r _dbi_l; do
    case "$_dbi_l" in DBIRC=*|"") continue ;; esac
    printf '%s\t%s\t%s\n' "$b" "${_dbi_rc:-255}" "$_dbi_l" >> "$_dbi_dir/lines"; _dbi_any=1
  done 2>/dev/null < "$_dbi_dir/$b.out"
  [ "$_dbi_any" = 1 ] || printf '%s\t%s\t\n' "$b" "${_dbi_rc:-255}" >> "$_dbi_dir/lines"
done
_dbi_j=$(PYTHONPATH="$REPO/src" timeout 30 python3 -m utils.db_integrity --judge < "$_dbi_dir/lines" 2>/dev/null)
_dbi_v="${_dbi_j%%	*}"; _dbi_d="${_dbi_j#*	}"
[ -n "$_dbi_j" ] || _dbi_d="judge did not answer — nothing classified"
_dbi_d="${_dbi_d}${_dbi_note:+ ·$_dbi_note}"
# Without a fleet list only FAIL keeps its own printer: WARN exits 0, so a
# blind DB on the one box we can see would read GREENER than that box clean
# (UNKNOWN) — the "adding a fault made the gate greener" class (Fable r2 #1).
case "$_dbi_v" in
  FAIL) bad "db integrity" "$_dbi_d" ;;
  WARN|PASS)
    if [ "$FLEET_SSOT" = 0 ]; then unk "db integrity" "THIS box only — no fleet_hosts SSOT, fleet not observed: $_dbi_d"
    elif [ "$_dbi_v" = WARN ]; then warnf "db integrity" "$_dbi_d"
    else ok "db integrity" "$_dbi_d"; fi ;;
  *) unk "db integrity" "$_dbi_d" ;;
esac

echo
total_checks=$((pass+fail+unknown+warns))
SUM="$pass/$total_checks PASS"
[ "$warns"   -gt 0 ] && SUM="$SUM, $warns WARN"
[ "$unknown" -gt 0 ] && SUM="$SUM, $unknown UNKNOWN"
[ "$fail"    -gt 0 ] && SUM="$SUM, $fail FAIL"

if [ "$fail" -gt 0 ]; then
  verdict_rc=1; verdict_msg="$SUM  (proven not-green)"
elif [ "$STRICT" = 1 ] && [ "$warns" -gt 0 ]; then
  verdict_rc=1; verdict_msg="$SUM  (--strict: warnings treated as failures — not clean)"
elif [ "$unknown" -gt 0 ]; then
  verdict_rc=2; verdict_msg="$SUM  (could not fully verify — NOT green)"
elif [ "$warns" -gt 0 ]; then
  verdict_rc=0; verdict_msg="$SUM  (code+deploy verified; $warns fleet warning(s) surfaced above — read them)"
else
  verdict_rc=0; verdict_msg="$SUM  (fully verified green)"
fi
echo "--> $verdict_msg"

# Durable verdict marker — the unfabricatable record the calibration claim-gate
# and ledger read: "honest_status ran for THIS HEAD at THIS time with THIS
# verdict." User-writable + env-overridable (tests point HONEST_VERDICT_PATH at a
# tmp path). Best-effort by design: a marker-write failure must NEVER change the
# verdict the operator just saw — but it leaves a stderr witness
# (honest_failure_modes #9), never a silent swallow. A missing/old marker simply
# reads as "this HEAD is unverified" downstream, which is the safe direction.
#
# Path, shape and tree predicate come from mini_dudeai.calibration_ledger —
# the ONE contract the claim-gate and warm-start read (finding 11/18,
# 2026-09-09). The path was typed here as ${HOME:-/tmp}/… while both readers
# used expanduser('~'): under an unset HOME the writer and its readers
# diverged. The marker dict was hand-typed here AND in calibration_reverify.sh,
# and the reverify copy lacked the flags this one had. The package is resolved
# beside THIS script (like fleet_posture.sh), never via $REPO: the suite drives
# this gate against a FAKE repo with no src/.
#
# Scope fingerprint (§3 drill 2026-09-07): a run narrowed by HONEST_BOXES (or
# with no fleet SSOT) wrote a marker indistinguishable from a fleet run.
# claim_gate refuses a marker carrying scope_narrowed or dirty_tree; the tree
# flag is computed by the shared predicate (untracked counts; git failure =
# dirty, the refusing direction).
# Fable r2 F8 / r3 F-B (12-21): a hosts-file override — MESHFORGE_FLEET_HOSTS
# or its legacy alias FLEET_HOSTS (lib/fleet_hosts.sh honours both) — is a
# narrowed scope too: a one-box file read as fleet-wide, and a FULL exit 0
# under it would count as soak evidence. Normal runs set neither.
HV_NARROW=0; { [ -n "${HONEST_BOXES:-}" ] || [ -n "${MESHFORGE_FLEET_HOSTS:-}" ] \
  || [ -n "${FLEET_HOSTS:-}" ] || [ "$FLEET_SSOT" = 0 ]; } && HV_NARROW=1
HS_SRC="$(cd "$HS_HERE/../src" 2>/dev/null && pwd)"
VERDICT_PATH="$(PYTHONPATH="$HS_SRC" python3 - <<'PY' 2>/dev/null
from mini_dudeai.calibration_ledger import verdict_marker_path
print(verdict_marker_path())
PY
)"
if [ -z "$VERDICT_PATH" ]; then
  echo "honest_status: WARN — could not resolve the verdict marker path (mini_dudeai" \
       "unimportable from $HS_SRC); no marker and no per-SHA history record written —" \
       "claim-gate and the soak gate will treat this HEAD as unverified" >&2
else
  # Fix 2 (12-21): the SAME marker is also appended to the per-SHA history
  # (calibration_ledger.verdict_history_path) — the soak gate's own-record
  # evidence. ONE builder, two INDEPENDENT writes (Fable r2 F5: a marker
  # failure used to skip the history silently): rc 10 + (1 marker | 2 history).
  HV_PY_RC=0
  HV_RC="$verdict_rc" HV_MSG="$verdict_msg" HV_HEAD="$HEADFULL" \
     HV_FULL="$RUN_TESTS" HV_STRICT="$STRICT" HV_PATH="$VERDICT_PATH" \
     HV_NARROW="$HV_NARROW" HV_BOXES="$BOXES" HV_REPO="$REPO" \
     PYTHONPATH="$HS_SRC" python3 - <<'PY' 2>/dev/null || HV_PY_RC=$?
import os
import sys
from mini_dudeai import calibration_ledger as cl
env = os.environ
m = cl.build_marker(
    env.get("HV_HEAD", ""), int(env.get("HV_RC", "2") or 2),
    instrument="honest_status", summary=env.get("HV_MSG", ""),
    ran_full_suite=env.get("HV_FULL") == "1",
    scope_narrowed=env.get("HV_NARROW") == "1",
    dirty_tree=cl.tree_is_dirty(env["HV_REPO"]),
    strict=env.get("HV_STRICT") == "1", boxes=env.get("HV_BOXES", ""))
bad = 0
try:
    cl.write_marker(env["HV_PATH"], m)
except OSError:
    bad |= 1
if cl.append_verdict_history(cl.verdict_history_path(), m) is not None:
    bad |= 2
sys.exit(10 + bad if bad else 0)
PY
  case "$HV_PY_RC" in
    0) ;;
    11|13) echo "honest_status: WARN — could not write verdict marker $VERDICT_PATH" \
                "(claim-gate will treat this HEAD as unverified)" >&2 ;;&
    12|13) echo "honest_status: WARN — the per-SHA history append failed" \
                "(the soak gate will not see this run's own record)" >&2 ;;
    11) ;;
    *) echo "honest_status: WARN — the verdict writer failed (rc $HV_PY_RC) before" \
            "reporting: the marker and the per-SHA history record may NOT have been" \
            "written — treat this HEAD as unverified" >&2 ;;
  esac
fi

exit "$verdict_rc"
