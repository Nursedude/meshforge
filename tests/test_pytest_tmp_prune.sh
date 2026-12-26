#!/usr/bin/env bash
# Behavior test for scripts/pytest_tmp_prune.sh (2026-07-28).
#
# The property that matters most is the SAFETY one: a run dir whose .lock is
# younger than pytest's LOCK_TIMEOUT may belong to a pytest running right now,
# and deleting it would corrupt a live run. Everything else is bookkeeping.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../scripts/pytest_tmp_prune.sh"
fails=0

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
VERDICTS="$TMP/verdicts.log"
# Every invocation below must prune a FIXTURE, never the live session scratch
# under /tmp/claude-<uid> — exported so no call site can forget it.
export CLAUDE_TMP_BASE="$TMP/claude-none"
# ...and never the real /var/tmp.
export SCRATCH_DISK_BASE="$TMP/disk-none"

mkrun() {  # $1 = number, $2 = optional lock age in seconds
  d="$BASE/pytest-$1"; mkdir -p "$d/some_test0"
  echo "payload" > "$d/some_test0/f"
  if [ -n "${2:-}" ]; then
    touch "$d/.lock"; touch -d "@$(( $(date +%s) - $2 ))" "$d/.lock"
  fi
}

run() {
  PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" \
    CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" \
    HOME="$TMP" bash "$SCRIPT" 2>&1
}

check() { if [ -n "$2" ]; then echo "PASS: $1"; else echo "FAIL: $1"; fails=1; fi; }

STUB="$TMP/stubbin"; mkdir -p "$STUB"
run_pgrep() {  # $1 = exit code the stub pgrep should return ("" = real pgrep)
  if [ -n "$1" ]; then printf '#!/usr/bin/env bash\nexit %s\n' "$1" > "$STUB/pgrep"
                       chmod +x "$STUB/pgrep"; _p="$STUB:$PATH"
  else rm -f "$STUB/pgrep"; _p="$PATH"; fi
  PATH="$_p" PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" \
    CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" HOME="$TMP" \
    bash "$SCRIPT" 2>&1
}

# PY = the interpreter the caller runs pytest under (the pytest wrapper passes
# sys.executable): bare python3 may lack _pytest on a venv box (review 12-12).

# pytest's OWN lock window, asked of pytest — every age below is expressed
# relative to this, so no test re-hardcodes it either.
WANT_LOCK="$("${PY:-python3}" - <<'PY' 2>/dev/null
from _pytest.pathlib import LOCK_TIMEOUT
print(int(LOCK_TIMEOUT))
PY
)"

# ── keeps the newest 3, prunes the rest ──────────────────────────────────
BASE="$TMP/a"; mkdir -p "$BASE"
for n in 1 2 3 4 5 6 7; do mkrun $n; done
out="$(run)"
left="$(ls -d "$BASE"/pytest-[0-9]* | sed 's/.*pytest-//' | sort -n | tr '\n' ' ')"
check "keeps the newest 3 by RUN NUMBER (got: $left)" \
  "$([ "$left" = "5 6 7 " ] && echo ok)"
check "reports what it pruned" "$(echo "$out" | grep -q 'pruned 4 of 7' && echo ok)"

# ── SAFETY: a fresh lock means a live run — never delete it ──────────────
BASE="$TMP/b"; mkdir -p "$BASE"
for n in 1 2 3 4 5 6; do mkrun $n; done
mkrun 1 60          # re-stamp #1 with a 60-second-old lock
out="$(run_pgrep 0)"   # stub: a pytest IS running — the condition these two
                       # assertions NAME but never used to establish
check "a dir with a FRESH lock survives (live pytest)" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"
check "and the skip is stated, not silent" \
  "$(echo "$out" | grep -q 'skipped (lock' && echo ok)"

# ── a STALE lock is not a live run — prune it ────────────────────────────
BASE="$TMP/c"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 $((WANT_LOCK + 3600))   # past LOCK_TIMEOUT — was 99999, which is
                                # INSIDE the real 3-day window and only read as
                                # "far older" against the wrong 3h constant
run >/dev/null
check "a dir with a STALE lock is pruned" \
  "$([ -d "$BASE/pytest-1" ] && echo '' || echo ok)"

# ── nothing to do is OK, not an error ────────────────────────────────────
BASE="$TMP/missing"
out="$(run)"; rc=$?
check "absent tree exits 0 and says nothing-to-do" \
  "$([ "$rc" = 0 ] && echo "$out" | grep -q 'nothing to do' && echo ok)"

BASE="$TMP/d"; mkdir -p "$BASE"; for n in 1 2; do mkrun $n; done
out="$(run)"
check "fewer dirs than KEEP prunes nothing, reports OK" \
  "$(echo "$out" | grep -q 'OK.*pruned 0 of 2' && echo ok)"

# ── the lock window is PINNED to pytest's, drift caught HERE ─────────────
#
# The safety property above is only as good as the number it compares against.
# That number WAS an independent hardcode of pytest's own LOCK_TIMEOUT
# (honest_failure_modes #5: two consumers of one constant WILL drift) — and a
# THIRD copy of it lived in the display text as the literal "<3h", which lies
# outright the moment the window is overridden. If upstream raises LOCK_TIMEOUT
# the pruner starts deleting live runs' temp dirs, which is exactly the flaky
# suite the script's own header says is worse than the memory it reclaims.
#
# This pin — asking pytest ITSELF for the constant — is the ONE drift guard
# (2026-07-28 review): a second, runtime python3+_pytest derivation on every
# cron run guarded the same constant a third time, asked bare python3 rather
# than the venv consumer-of-record, and cost an interpreter spawn per run on
# every box for an answer that changes ~never.
HAVE_FB="$(grep -oE 'LOCK_PINNED_S=[0-9]+' "$SCRIPT" | head -1 | cut -d= -f2)"
check "pinned lock window matches pytest's own LOCK_TIMEOUT (${WANT_LOCK:-?})" \
  "$([ -n "$WANT_LOCK" ] && [ "$HAVE_FB" = "$WANT_LOCK" ] && echo ok)"

BASE="$TMP/e"; mkdir -p "$BASE"
for n in 1 2 3 4 5 6; do mkrun $n; done
mkrun 1 30          # fresh lock -> skipped, so the window gets reported
out="$(run_pgrep 0)"   # skip requires a LIVE pytest now, not just a fresh lock
check "the window it actually used is the pinned one" \
  "$(echo "$out" | grep -qE "lock < *${HAVE_FB}s" && echo ok)"

export PYTEST_TMP_LOCK_AGE_S=60
out="$(run_pgrep 0)"
unset PYTEST_TMP_LOCK_AGE_S
check "the skip message states the REAL window, not a hardcoded 3h" \
  "$(echo "$out" | grep -qE 'lock < *60s' && echo ok)"
check "and the stale '<3h' literal is gone" \
  "$(echo "$out" | grep -q '<3h' && echo '' || echo ok)"

# ── the LIVENESS gate: a lock only protects a LIVE run ───────────────────
#
# WHY (measured 2026-07-29, right after correcting LOCK_TIMEOUT to its true 3
# days): the manager held 15 run dirs / 1.9 GB of tmpfs and the pruner freed
# ZERO — 12 locks were younger than the window and NO pytest was running. Every
# one was STRANDED, left by an interpreter whose atexit never completed, the
# same shutdown unreliability that produces the exit-status flap. On this fleet
# stranded locks are the NORM, so a lock-age-only guard refuses to prune for
# three days while tmpfs fills. The correct constant made the tool ineffective.
#
# The real safety property was never "the lock is fresh" — it is "a pytest is
# using this directory RIGHT NOW". Gate on that. Unobservable liveness must
# resolve to SKIP, never to prune (honest_failure_modes #2): "I could not tell"
# is not "nothing is running".
# 1. fresh lock + NO pytest alive => the lock is stranded => PRUNE.
#    Driven by a STUB pgrep reporting "no match" (rc 1). It must be a stub:
#    when this harness runs under the pytest wrapper there IS a live pytest —
#    the suite itself — so a real-pgrep version of this case would assert the
#    opposite of the truth depending on how it was invoked. (It did, exactly
#    once, before this comment existed.)
BASE="$TMP/live1"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 60           # 60s-old lock — far inside the 3-day window
out="$(run_pgrep 1)"
check "fresh lock + no live pytest => pruned (lock was stranded)" \
  "$([ -d "$BASE/pytest-1" ] && echo '' || echo ok)"
check "stranded locks are reported, not silently reclaimed" \
  "$(echo "$out" | grep -q 'stranded' && echo ok)"

# 1b. THE SELF-MATCH TRAP, tested on the PATTERN itself rather than through the
#     pruner's behaviour — so it holds no matter what is running on the box.
#     This script's own path ends in "pytest_tmp_prune.sh"; a naive
#     `pgrep -f pytest` matches that substring, so the pruner would see ITSELF,
#     conclude a pytest is running, and skip forever. The pattern is read OUT
#     of the script so the two cannot drift.
PAT="$(grep -o "pgrep -u .* -f '[^']*'" "$SCRIPT" | sed "s/.*-f '//; s/'$//")"
check "liveness pattern was extracted from the script" "$([ -n "$PAT" ] && echo ok)"
check "pattern does NOT match the pruner's OWN cmdline (the self-match trap)" \
  "$(printf '%s' "/bin/bash $SCRIPT" | grep -Eq "$PAT" && echo '' || echo ok)"
check "pattern does NOT match a sibling like pytest_tmp_prune.sh alone" \
  "$(printf '%s' "pytest_tmp_prune.sh" | grep -Eq "$PAT" && echo '' || echo ok)"
check "pattern DOES match a real pytest invocation" \
  "$(printf '%s' "/usr/bin/pytest tests/ -q" | grep -Eq "$PAT" && echo ok)"
check "pattern DOES match 'python3 -m pytest'" \
  "$(printf '%s' "/usr/bin/python3 -m pytest tests/ -q" | grep -Eq "$PAT" && echo ok)"

# 2. fresh lock + a pytest IS alive => skip. The safety property, preserved.
BASE="$TMP/live2"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 60
out="$(run_pgrep 0)"          # stub pgrep: match found => pytest running
check "fresh lock + live pytest => SKIPPED (never delete a live run)" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"
check "and the skip is stated" \
  "$(echo "$out" | grep -q 'skipped' && echo ok)"

# 3. liveness UNDETERMINABLE (pgrep errors) => skip, never prune.
BASE="$TMP/live3"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 60
out="$(run_pgrep 2)"          # pgrep rc>1 = error, not "no match"
check "liveness unobservable => SKIPPED (unobservable is not 'nothing runs')" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"

# 4. an OLD lock is pruned even while a pytest runs — it cannot be that run's,
#    and this is the pre-existing behaviour the liveness gate must not weaken.
BASE="$TMP/live4"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 $((WANT_LOCK + 3600))
run_pgrep 0 >/dev/null
check "stale lock still pruned even with a live pytest" \
  "$([ -d "$BASE/pytest-1" ] && echo '' || echo ok)"

# 5–7. PER-LOCK owner liveness (2026-11-20). pytest writes its OWN pid into
# .lock (_pytest/pathlib.py create_cleanup_lock). A killed run (SIGTERM /
# SIGKILL / pytest-timeout's thread method) never removes it, and the old rule
# — "ANY pytest running => skip EVERY fresh lock" — gave the prune no window on
# a test-heavy box: 2026-11-20 00:11 freed 1,367 MB in one burst (CONCERN),
# 06:11 skipped 71 while 93 locks named DEAD pids. Now a fresh lock whose pid
# is well-formed and NOT alive is stranded => pruned even while others run.
# Anything else (live pid, empty, garbage) is KEPT — unknown is never "dead".
mklockpid() {  # $1 = run number, $2 = lock content (written verbatim)
  mkrun "$1" 60; printf '%s' "$2" > "$BASE/pytest-$1/.lock"
  touch -d "@$(( $(date +%s) - 60 ))" "$BASE/pytest-$1/.lock"
}
sleep 0 & DEADPID=$!; wait "$DEADPID" 2>/dev/null
[ -d "/proc/$DEADPID" ] && DEADPID=""          # reused already: case can't be built
sleep 30 & LIVEPID=$!

BASE="$TMP/live5"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
if [ -n "$DEADPID" ]; then
  mklockpid 1 "$DEADPID"
  out="$(run_pgrep 0)"        # a pytest IS running — but not THIS lock's owner
  check "fresh lock, owner pid DEAD, other pytest live => PRUNED (stranded)" \
    "$([ -d "$BASE/pytest-1" ] && echo '' || echo ok)"
  check "and the dead-owner reclaim is stated" \
    "$(echo "$out" | grep -q 'owner pid dead' && echo ok)"
  # Fable review 2026-11-20: the reclaim was ALSO counted as "stranded (… no
  # live pytest …)" — a falsehood on a run where a pytest WAS live, and 2N.
  check "dead-owner reclaim is counted ONCE, under its own words" \
    "$(echo "$out" | grep -q '1 stranded though a pytest may be running' && echo ok)"
  check "and never claims 'no live pytest' while one runs" \
    "$(echo "$out" | grep -q 'no live pytest' && echo '' || echo ok)"
else
  check "dead-pid fixture could be built (pid reused instantly)" ""
fi

BASE="$TMP/live6"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mklockpid 1 "$LIVEPID"
out="$(run_pgrep 0)"
check "fresh lock, owner pid ALIVE => SKIPPED (its run may be live)" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"
kill "$LIVEPID" 2>/dev/null; wait "$LIVEPID" 2>/dev/null

# 7. content we cannot read as ONE positive pid => keep (never infer "dead").
for content in "" "abc" "0" "-5" "12 34" "1e3" "$(printf '42\n43')" "12345678901"; do
  BASE="$TMP/live7-$RANDOM"; mkdir -p "$BASE"
  for n in 1 2 3 4 5; do mkrun $n; done
  mklockpid 1 "$content"
  run_pgrep 0 >/dev/null
  check "fresh lock with unparseable owner '$(printf '%s' "$content" | tr '\n' '|')' + live pytest => KEPT" \
    "$([ -d "$BASE/pytest-1" ] && echo ok)"
done

# 7b. bytes the shell would silently DROP before the digit test sees them
#     (NUL; a trailing newline) — the file must be exactly the digits read.
if [ -n "$DEADPID" ]; then
  for shape in nul-inside nul-after newline-after; do
    BASE="$TMP/live7b-$shape"; mkdir -p "$BASE"
    for n in 1 2 3 4 5; do mkrun $n; done
    mkrun 1 60
    case "$shape" in
      nul-inside)    printf '%s\0%s' "${DEADPID:0:1}" "${DEADPID:1}" > "$BASE/pytest-1/.lock" ;;
      nul-after)     printf '%s\0\0' "$DEADPID" > "$BASE/pytest-1/.lock" ;;
      newline-after) printf '%s\n' "$DEADPID" > "$BASE/pytest-1/.lock" ;;
    esac
    touch -d "@$(( $(date +%s) - 60 ))" "$BASE/pytest-1/.lock"
    run_pgrep 0 >/dev/null
    check "lock '$shape' (not exactly the digits) + live pytest => KEPT" \
      "$([ -d "$BASE/pytest-1" ] && echo ok)"
  done
fi

# ── a SPOKEN fail exits 0 — the crontab || guard is for dying UNSPOKEN ───
#
# The documented idiom appends `|| cron_verdict.sh ... FAIL wrapper_crashed`.
# Exiting 1 after WRITING the informative FAIL verdict made that guard fire
# too, appending a second, FALSE verdict — and the newest line is what #78
# and the operator read first, so real triage ("N could NOT be removed") was
# masked by "the wrapper crashed" when it ran fine (2026-07-28 review).
# root can delete anything, so the undeletable-dir fixture only works unprivileged.
if [ "$(id -u)" != 0 ]; then
  BASE="$TMP/spoken"; mkdir -p "$BASE"
  for n in 1 2 3 4 5; do mkrun $n; done
  chmod 555 "$BASE/pytest-1/some_test0"   # blocks unlinking the file inside
  out="$(run_pgrep 1)"; rc=$?
  chmod 755 "$BASE/pytest-1/some_test0"   # let the EXIT-trap cleanup succeed
  check "undeletable dir => the informative FAIL verdict is spoken" \
    "$(echo "$out" | grep -q 'could NOT be removed' && echo ok)"
  check "spoken FAIL exits 0, so the || guard cannot overwrite it" \
    "$([ "$rc" = 0 ] && echo ok)"
  check "newest verdict line stays the informative FAIL, never wrapper_crashed" \
    "$(grep 'pytest_tmp_prune' "$VERDICTS" | tail -1 | grep -q 'could NOT be removed' && echo ok)"

  # …but when the verdict CANNOT be recorded, exit 1 so the guard speaks:
  # wrapper_crashed is then the closest available truth, not a lie over a
  # better verdict.
  BASE="$TMP/unspoken"; mkdir -p "$BASE"
  for n in 1 2 3 4 5; do mkrun $n; done
  chmod 555 "$BASE/pytest-1/some_test0"
  PYTEST_TMP_BASE="$BASE" CRON_VERDICT_BIN="$TMP/no-such-verdict-bin" \
    HOME="$TMP" bash "$SCRIPT" >/dev/null 2>&1; rc=$?
  chmod 755 "$BASE/pytest-1/some_test0"
  check "FAIL with no verdict sink exits 1 (the || guard becomes the witness)" \
    "$([ "$rc" = 1 ] && echo ok)"
fi

# ── Claude session scratch: idle session dirs are RAM too (2026-10-13) ───
#
# /tmp/claude-<uid>/<project>/<session-uuid>/ is never cleaned up; on the
# manager 49 of them held 642 MB of tmpfs while user.slice paged
# memory_cap_engaged. A dir is pruned only when NOTHING inside it changed for
# the idle window, and only when its name is a session UUID — the shared
# pycache tree beside them is not ours to delete.
CB="$TMP/claude"; CLAUDE_TMP_BASE="$CB"
OLD_S="11111111-2222-3333-4444-555555555555"
LIVE_S="66666666-7777-8888-9999-aaaaaaaaaaaa"
mkdir -p "$CB/-opt-meshforge/$OLD_S/scratchpad" "$CB/-opt-meshforge/$LIVE_S/scratchpad" \
         "$CB/pycache/opt"
echo x > "$CB/-opt-meshforge/$OLD_S/scratchpad/f"
echo x > "$CB/-opt-meshforge/$LIVE_S/scratchpad/old"
echo x > "$CB/-opt-meshforge/$LIVE_S/scratchpad/new"
echo x > "$CB/pycache/opt/m.pyc"
three_days_ago="@$(( $(date +%s) - 3*86400 ))"
find "$CB" -exec touch -h -d "$three_days_ago" {} +
touch "$CB/-opt-meshforge/$LIVE_S/scratchpad/new"   # one fresh file = in use
BASE="$TMP/no-pytest-tree"                            # pytest leg has nothing
out="$(run_pgrep 1)"
check "idle session scratch dir is pruned" \
  "$([ -d "$CB/-opt-meshforge/$OLD_S" ] && echo '' || echo ok)"
check "a session dir with ANY fresh file is kept" \
  "$([ -d "$CB/-opt-meshforge/$LIVE_S" ] && echo ok)"
check "non-session dirs (pycache) are never touched" \
  "$([ -f "$CB/pycache/opt/m.pyc" ] && echo ok)"
check "the scratch leg runs even when there is no pytest tree" \
  "$(echo "$out" | grep -q 'claude scratch: pruned 1 of 2' && echo ok)"

# ── a scratch dir that cannot be removed NAMES itself (2026-10-18) ───────
#
# Measured on the manager: a reviewer session ran a drill under sudo with HOME
# in its scratchpad, leaving root-owned dirs the user cron can never delete.
# The verdict said "1 could NOT be removed, 1 could NOT be removed" — the
# count twice, and neither which dir nor why — so triage meant re-deriving
# both by hand. A failure must name the stuck path, its owner, and the command
# that clears it. (Root ownership can't be fixtured unprivileged; a 555 dir
# takes the same code path: the first non-writable dir left behind.)
if [ "$(id -u)" != 0 ]; then
  STUCK_S="bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
  mkdir -p "$CB/-opt-meshforge/$STUCK_S/scratchpad/ro"
  echo x > "$CB/-opt-meshforge/$STUCK_S/scratchpad/ro/f"
  chmod 555 "$CB/-opt-meshforge/$STUCK_S/scratchpad/ro"
  find "$CB/-opt-meshforge/$STUCK_S" -exec touch -h -d "$three_days_ago" {} +
  BASE="$TMP/stuck-tree"; mkdir -p "$BASE"; mkrun 1   # full path: both legs speak
  out="$(run_pgrep 1)"
  chmod 755 "$CB/-opt-meshforge/$STUCK_S/scratchpad/ro"   # let EXIT cleanup work
  check "an unremovable scratch dir is a FAIL" \
    "$(echo "$out" | grep -q 'FAIL' && echo ok)"
  check "the failure count is said ONCE, not once per leg" \
    "$([ "$(echo "$out" | grep -o 'could NOT be removed' | wc -l)" = 1 ] && echo ok)"
  check "the FAIL names the stuck path" \
    "$(echo "$out" | grep -q "$STUCK_S/scratchpad/ro" && echo ok)"
  check "the FAIL names its owner and the command that clears it" \
    "$(echo "$out" | grep -q "owner $(id -un)" && echo "$out" | grep -q 'chmod -R u+rwx' && echo ok)"
fi
CLAUDE_TMP_BASE="$TMP/claude-none"

# ── a failed removal must not READ AS LIVE on the next run (2026-11-03) ──
#
# Measured on the manager: rm -rf on a stuck session dir deletes everything it
# CAN, which bumps the parent dirs' mtimes. The idle check counted dir mtimes,
# so the pruner's OWN failed attempt read as "a live session wrote here": the
# next run skipped the dir and said OK, and the FAIL returned 2 days later — a
# flap that reads as self-healing. Controls: a stuck tree with a fresh FILE is
# still live, and a fresh EMPTY session dir (no blocker) is still kept.
if [ "$(id -u)" != 0 ]; then
  CB="$TMP/claude-flap"; CLAUDE_TMP_BASE="$CB"
  FLAP_S="12121212-3434-5656-7878-909090909090"
  LIVEST_S="abababab-cdcd-efef-0101-232323232323"
  EMPTY_S="45454545-6767-8989-0a0a-bcbcbcbcbcbc"
  for s in "$FLAP_S" "$LIVEST_S"; do
    mkdir -p "$CB/-p/$s/scratchpad/drill/ro" "$CB/-p/$s/scratchpad/other"
    echo x > "$CB/-p/$s/scratchpad/drill/ro/f"
    echo x > "$CB/-p/$s/scratchpad/other/g"
    chmod 555 "$CB/-p/$s/scratchpad/drill/ro"
  done
  mkdir -p "$CB/-p/$EMPTY_S/scratchpad"
  find "$CB" -exec touch -h -d "$three_days_ago" {} +
  touch -h "$CB/-p/$EMPTY_S/scratchpad" "$CB/-p/$EMPTY_S"   # brand-new, no files yet
  echo y > "$CB/-p/$LIVEST_S/scratchpad/other/fresh"        # live: a fresh FILE
  BASE="$TMP/no-pytest-tree"
  out1="$(run_pgrep 1)"
  out2="$(run_pgrep 1)"                                      # the run that flapped
  chmod 755 "$CB/-p/$FLAP_S/scratchpad/drill/ro" "$CB/-p/$LIVEST_S/scratchpad/drill/ro"
  check "flap: first run on a stuck idle dir is a FAIL" \
    "$(echo "$out1" | grep -q 'FAIL' && echo ok)"
  check "flap: the NEXT run still FAILs (its own failed rm is not 'live')" \
    "$(echo "$out2" | grep -q 'FAIL' && echo "$out2" | grep -q "$FLAP_S" && echo ok)"
  check "flap control: a stuck tree with a fresh FILE is kept (live)" \
    "$([ -f "$CB/-p/$LIVEST_S/scratchpad/other/fresh" ] && echo ok)"
  check "flap control: a fresh EMPTY session dir is kept" \
    "$([ -d "$CB/-p/$EMPTY_S/scratchpad" ] && echo ok)"
  CLAUDE_TMP_BASE="$TMP/claude-none"
fi

# ── the named cure must actually CLEAR the blocker (review F4, 2026-10-18) ─
#
# chmod -R u+w cannot descend a 000/111 dir (what permission tests leave), and
# a writable-but-unreadable (300) dir blocks rm without being "non-writable".
# Run the printed cure literally and require the dir to be gone.
if [ "$(id -u)" != 0 ]; then
  for mode in 000 111 300; do
    BASE="$TMP/cure$mode"; mkdir -p "$BASE"
    for n in 1 2 3 4 5; do mkrun $n; done
    chmod "$mode" "$BASE/pytest-1/some_test0"
    out="$(run_pgrep 1)"
    check "mode $mode blocker is named (not 'no non-writable dir found')" \
      "$(echo "$out" | grep -q 'pytest-1/some_test0 (owner' && echo ok)"
    cure="$(echo "$out" | grep -m1 -o 'clear: chmod.*' | sed "s/^clear: //; s/;.*//")"
    [ -n "$cure" ] && bash -c "$cure" >/dev/null 2>&1
    check "mode $mode: the printed cure removes the run dir" \
      "$([ -d "$BASE/pytest-1" ] && echo '' || echo ok)"
    [ -d "$BASE/pytest-1/some_test0" ] && chmod 755 "$BASE/pytest-1/some_test0"
  done
fi

# ── full-tree EXPORTS inside a LIVE session are RAM too (2026-11-16) ──────
#
# Measured on the manager: the session pass keeps a dir while ANY file in it is
# fresh (correct — a live session writes there), so review/mutant/replay
# exports — full copies of the repo, ~60 MB each — accumulated INSIDE sessions
# younger than the idle window: 9 in one session + 14 in four 1-2-day-old ones,
# ~1.6 GB of tmpfs; user.slice hit 8.51/8.59 GB and paged the operator. An
# export is a scratchpad child holding a repo tree (src/launcher_tui); it goes
# when nothing inside changed for CLAUDE_TMP_EXPORT_IDLE_H. Controls: a FRESH
# export, an old non-tree dir (a drill/notes dir), and an old loose draft all
# stay — drafts are not regenerable.
# The export leg also judges CTIME, which touch cannot backdate (Fable r2 12-12):
# these sections shift the pruner's "now" +25 h instead (CLAUDE_TMP_NOW_S).
SHIFT_NOW=$(( $(date +%s) + 25*3600 ))
CB="$TMP/claude-exports"; CLAUDE_TMP_BASE="$CB"
EX_S="13131313-2424-3535-4646-575757575757"
SP="$CB/-opt-meshforge/$EX_S/scratchpad"
mkdir -p "$SP/review_old/tree/src/launcher_tui" "$SP/mut_old/src/launcher_tui" \
         "$SP/review_fresh/tree/src/launcher_tui" "$SP/notes_old/sub" "$SP/drv"
echo x > "$SP/review_old/tree/src/launcher_tui/main.py"
echo x > "$SP/mut_old/src/launcher_tui/main.py"
echo x > "$SP/review_fresh/tree/src/launcher_tui/main.py"
echo x > "$SP/notes_old/sub/finding.md"
echo x > "$SP/draft.md"
two_days_ago="@$(( $(date +%s) - 30*3600 ))"
find "$CB" -exec touch -h -d "$two_days_ago" {} +
touch -d "@$SHIFT_NOW" "$SP/review_fresh/tree/src/launcher_tui/main.py"   # fresh at the shifted now
echo y > "$SP/drv/live.py"                               # the session itself is LIVE
BASE="$TMP/no-pytest-tree"
out="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"   # ctime cannot be backdated: shift now +25 h
check "exports: an old tree export inside a live session is pruned" \
  "$([ -d "$SP/review_old" ] && echo '' || echo ok)"
check "exports: an old export with src/ at its top level is pruned too" \
  "$([ -d "$SP/mut_old" ] && echo '' || echo ok)"
check "exports: a FRESH tree export is kept" \
  "$([ -f "$SP/review_fresh/tree/src/launcher_tui/main.py" ] && echo ok)"
check "exports: an old NON-tree dir (notes, drills) is kept" \
  "$([ -f "$SP/notes_old/sub/finding.md" ] && echo ok)"
check "exports: an old loose draft is kept (not regenerable)" \
  "$([ -f "$SP/draft.md" ] && echo ok)"
check "exports: the live session itself is kept" \
  "$([ -f "$SP/drv/live.py" ] && echo ok)"
check "exports: the verdict SAYS what it pruned" \
  "$(echo "$out" | grep -q 'tree exports: pruned 2' && echo ok)"
CLAUDE_TMP_BASE="$TMP/claude-none"


# ── the CURRENT session layout: /tmp/claude-<uid>/s/<numeric-id>/ (2026-12-12) ─
#
# Measured on the manager 12-12: Claude Code now keeps session scratch at
# s/<12-digit id>/scratchpad, not <project>/<uuid>/. The UUID-only name test
# skipped every one, so BOTH legs were blind: 811 MB of finished review exports
# in a live session + two other sessions (430 + 276 MB, idle 15 h+) sat in
# tmpfs at 86% while the cron said "OK — pruned 0". Controls: a digit dir NOT
# under s/ and a non-digit dir under s/ are not sessions — never touched.
CB="$TMP/claude-slayout"; CLAUDE_TMP_BASE="$CB"
S_OLD="$CB/s/111111111111"; S_LIVE="$CB/s/222222222222"
mkdir -p "$S_OLD/scratchpad" "$S_LIVE/scratchpad/rev_old/tree/src/launcher_tui" \
         "$S_LIVE/scratchpad/drv" "$CB/-p/333333333333/scratchpad" "$CB/s/notasession/x"
echo x > "$S_OLD/scratchpad/f"
echo x > "$S_LIVE/scratchpad/rev_old/tree/src/launcher_tui/main.py"
echo x > "$S_LIVE/scratchpad/draft.md"
echo x > "$CB/-p/333333333333/scratchpad/f"
echo x > "$CB/s/notasession/x/f"
three_days_ago="@$(( $(date +%s) - 3*86400 ))"
find "$CB" -exec touch -h -d "$three_days_ago" {} +
echo y > "$S_LIVE/scratchpad/drv/live.py"                # this session is LIVE
BASE="$TMP/no-pytest-tree"
out="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"   # ctime cannot be backdated: shift now +25 h
check "s-layout: an idle s/<id> session dir is pruned" \
  "$([ -d "$S_OLD" ] && echo '' || echo ok)"
check "s-layout: an idle export inside a LIVE s/<id> session is pruned" \
  "$([ -d "$S_LIVE/scratchpad/rev_old" ] && echo '' || echo ok)"
check "s-layout: the live s/<id> session and its draft are kept" \
  "$([ -f "$S_LIVE/scratchpad/drv/live.py" ] && [ -f "$S_LIVE/scratchpad/draft.md" ] && echo ok)"
check "s-layout: a digit dir NOT under s/ is not a session (kept)" \
  "$([ -f "$CB/-p/333333333333/scratchpad/f" ] && echo ok)"
check "s-layout: a non-digit dir under s/ is not a session (kept)" \
  "$([ -f "$CB/s/notasession/x/f" ] && echo ok)"
check "s-layout: the verdict counts the s/<id> sessions it saw" \
  "$(echo "$out" | grep -q 'claude scratch: pruned 1 of 2' && echo ok)"
CLAUDE_TMP_BASE="$TMP/claude-none"

# ── s-layout SAFETY: what the newly-armed export leg must never take (2026-12-12 review) ─
#
# The s/<id> layout armed the tree-export leg on real scratchpads for the first
# time. Only a BARE idle copy goes: a clone or worktree (.git anywhere —
# unpushed commits), a copy a live process has as its cwd, and anything reached
# through a SYMLINKED session dir or s/ parent are never deleted.
CB="$TMP/claude-ssafe"; CLAUDE_TMP_BASE="$CB"
SL="$CB/s/555555555555"; SPX="$SL/scratchpad"
mkdir -p "$SPX/clone/src/launcher_tui" "$SPX/clone/.git" "$SPX/wt/src/launcher_tui" \
         "$SPX/busy/src/launcher_tui" "$SPX/bare/src/launcher_tui" "$SPX/drv"
echo x > "$SPX/clone/src/launcher_tui/m.py"; echo x > "$SPX/clone/.git/HEAD"
echo x > "$SPX/wt/src/launcher_tui/m.py";    echo "gitdir: /x" > "$SPX/wt/.git"
echo x > "$SPX/busy/src/launcher_tui/m.py"; echo x > "$SPX/bare/src/launcher_tui/m.py"
OUT1="$TMP/outside1"; mkdir -p "$OUT1/scratchpad/rev/src/launcher_tui" "$OUT1/scratchpad/d"
echo x > "$OUT1/scratchpad/rev/src/launcher_tui/m.py"
ln -s "$OUT1" "$CB/s/666666666666"                       # a symlinked session dir
OUT2="$TMP/outside2"; mkdir -p "$OUT2/777777777777/scratchpad"
echo x > "$OUT2/777777777777/scratchpad/f"
CB2="$TMP/claude-ssafe2"; mkdir -p "$CB2"; ln -s "$OUT2" "$CB2/s"   # a symlinked s/
find "$CB" "$OUT1" "$OUT2" -exec touch -h -d "$three_days_ago" {} +
echo y > "$SPX/drv/live.py"; echo y > "$OUT1/scratchpad/d/live.py"   # both "live"
( cd "$SPX/busy" && exec sleep 300 ) & BUSY_PID=$!
sleep 0.3
BASE="$TMP/no-pytest-tree"
out="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"   # ctime cannot be backdated: shift now +25 h
CLAUDE_TMP_BASE="$CB2"; out2="$(run_pgrep 1)"
kill "$BUSY_PID" 2>/dev/null; wait "$BUSY_PID" 2>/dev/null
check "s-safety: an idle BARE export is pruned (the leg still works)" \
  "$([ -d "$SPX/bare" ] && echo '' || echo ok)"
check "s-safety: an idle export with a .git DIR (a clone) is kept" \
  "$([ -f "$SPX/clone/.git/HEAD" ] && echo ok)"
check "s-safety: an idle export with a .git FILE (a worktree) is kept" \
  "$([ -f "$SPX/wt/.git" ] && echo ok)"
check "s-safety: an idle export that is a live process's cwd is kept" \
  "$([ -f "$SPX/busy/src/launcher_tui/m.py" ] && echo ok)"
check "s-safety: the verdict counts git refusals and in-use copies" \
  "$(echo "$out" | grep -q '2 kept (git' && echo "$out" | grep -q '1 in use' && echo ok)"
check "s-safety: a SYMLINKED s/<id> is never followed (target export kept)" \
  "$([ -f "$OUT1/scratchpad/rev/src/launcher_tui/m.py" ] && [ -L "$CB/s/666666666666" ] && echo ok)"
check "s-safety: a SYMLINKED s/ parent is never followed (target kept)" \
  "$([ -f "$OUT2/777777777777/scratchpad/f" ] && echo ok)"
CLAUDE_TMP_BASE="$TMP/claude-none"

# ── Fable r2 (2026-12-12): what the export / session legs must get right ──
#  D1 a FUTURE mtime (forged-clock fixtures) is not liveness
#  D3 a copy made NOW from an old tree (old mtimes, fresh ctime) is kept
#  D4 only the TREE goes — a wrapper's notes / diffs beside it stay
#  D8 a bare src/ dropped in the scratchpad root never deletes the scratchpad
#  N5 .git DEEP in a wrapper (wrapper/tree/.git) still refuses
#  N7 a symlinked scratchpad is never followed
#  N4 an idle session that is a live process's cwd is kept
CB="$TMP/claude-r2"; CLAUDE_TMP_BASE="$CB"
FUT="$CB/s/101010101010"; LV="$CB/s/202020202020"; SPL="$LV/scratchpad"
CWD_S="$CB/s/303030303030"; LNK="$CB/s/404040404040"; OUT3="$TMP/outside3"
mkdir -p "$FUT/scratchpad/ptfull" "$SPL/wrap/tree/src/launcher_tui" \
         "$SPL/deep/tree/src/launcher_tui" "$SPL/deep/tree/.git" "$SPL/src/launcher_tui" \
         "$SPL/fresh_old_tree/src/launcher_tui" "$SPL/drv" "$CWD_S/scratchpad" \
         "$LNK" "$OUT3/rev/src/launcher_tui"
echo x > "$FUT/scratchpad/ptfull/f"
echo x > "$SPL/wrap/tree/src/launcher_tui/m.py"; echo n > "$SPL/wrap/notes.md"; echo d > "$SPL/wrap/fix.diff"
echo x > "$SPL/deep/tree/src/launcher_tui/m.py"; echo x > "$SPL/deep/tree/.git/HEAD"
echo x > "$SPL/src/launcher_tui/m.py"; echo k > "$SPL/keep.md"
echo x > "$SPL/fresh_old_tree/src/launcher_tui/m.py"
echo x > "$CWD_S/scratchpad/f"; echo x > "$OUT3/rev/src/launcher_tui/m.py"
ln -s "$OUT3" "$LNK/scratchpad"
find "$CB" "$OUT3" -exec touch -h -d "$three_days_ago" {} +
touch -h -d "@$(( $(date +%s) + 400*86400 ))" "$FUT/scratchpad/ptfull/f"   # D1 forged future
echo y > "$SPL/drv/live.py"; echo y > "$LNK/live.py"                     # live sessions
( cd "$CWD_S/scratchpad" && exec sleep 300 ) & CWD_PID=$!
sleep 0.3
BASE="$TMP/no-pytest-tree"
outa="$(run_pgrep 1)"                         # REAL now: D3's fresh ctime must keep it
check "r2 D3: a copy made NOW from an old tree (fresh ctime) is kept" \
  "$([ -f "$SPL/fresh_old_tree/src/launcher_tui/m.py" ] && echo ok)"
check "r2 D1: a session whose only 'recent' entry is a FUTURE mtime is pruned" \
  "$([ -d "$FUT" ] && echo '' || echo ok)"
check "r2 N4: an idle session that is a live process's cwd is kept" \
  "$([ -f "$CWD_S/scratchpad/f" ] && echo ok)"
outb="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"   # +25 h: exports idle by both clocks
kill "$CWD_PID" 2>/dev/null; wait "$CWD_PID" 2>/dev/null
check "r2 D4: the wrapper's TREE goes" \
  "$([ -d "$SPL/wrap/tree" ] && echo '' || echo ok)"
check "r2 D4: the wrapper's notes and diff beside it stay" \
  "$([ -f "$SPL/wrap/notes.md" ] && [ -f "$SPL/wrap/fix.diff" ] && echo ok)"
check "r2 D8: a bare src/ in the scratchpad root never deletes the scratchpad" \
  "$([ -f "$SPL/keep.md" ] && [ -f "$SPL/drv/live.py" ] && echo ok)"
check "r2 N5: .git DEEP in a wrapper still refuses the export" \
  "$([ -f "$SPL/deep/tree/.git/HEAD" ] && echo ok)"
check "r2 N7: a symlinked scratchpad is never followed" \
  "$([ -f "$OUT3/rev/src/launcher_tui/m.py" ] && echo ok)"
CLAUDE_TMP_BASE="$TMP/claude-none"

# ── prune follow-up slice (2026-12-12 Fable r3 + recorded nits) ───────────
#  I1 (nested copies at ANY depth) DEFERRED: Fable F1 — unlimited depth let a
#     newline in a dir name truncate a root onto an ancestor (notes deleted).
#     Next slice: NUL-delimited reads. Nested fixtures below must stay KEPT.
#  B2 deleting a tree bumps its parent dir's mtime — the session leg then read
#     the PRUNER as a live session (~1 more day; the 2026-11-03 class)
#  B1 a failed export rm stripped src/launcher_tui, FAILed once, then the
#     remnant was no longer repo-shaped and every later run said OK over it
#  N  a dir under the base that matches no session layout is COUNTED (the
#     class of the 12-12 incident: an unknown layout was silently skipped)
#  N  CLAUDE_TMP_NOW_S / the windows go through the ONE number reader
#  M16 the export ctime window is the export window (24 h), pinned
CB="$TMP/claude-s2"; CLAUDE_TMP_BASE="$CB"
S2="$CB/s/909090909090"; SP2="$S2/scratchpad"
S3="$CB/s/919191919191"; SP3="$S3/scratchpad"
mkdir -p "$SP2/rev/tree/src/launcher_tui" "$SP2/rev/r3/fable/fix/tree/src/launcher_tui" \
         "$SP2/deeponly/a/b/tree/src/launcher_tui" "$SP2/solo/src/launcher_tui" "$SP2/wraponly/tree/src/launcher_tui" "$SP2/drv" \
         "$SP3/blk/src/launcher_tui" "$SP3/blk/docs/locked" "$SP3/drv" \
         "$CB/bash-edit-diff/123-456" "$CB/newlayout/abc"
for t in "$SP2/rev/tree" "$SP2/rev/r3/fable/fix/tree" "$SP2/deeponly/a/b/tree" "$SP2/solo" "$SP2/wraponly/tree" "$SP3/blk"; do
  echo x > "$t/src/launcher_tui/m.py"
done
echo n > "$SP2/rev/r3/fable/notes.md"; echo n > "$SP2/deeponly/a/notes.md"
echo x > "$SP3/blk/docs/locked/f"
echo y > "$SP2/drv/live.py"; echo y > "$SP3/drv/live.py"
find "$CB" -exec touch -h -d "$three_days_ago" {} +
half_day_ago="@$(( $(date +%s) - 12*3600 ))"
touch -d "$half_day_ago" "$SP2/drv/live.py" "$SP3/drv/live.py"   # live at +25 h, idle at +37 h
chmod 555 "$SP3/blk/docs/locked"                                 # rm cannot empty this dir
BASE="$TMP/no-pytest-tree"
out0="$(CLAUDE_TMP_NOW_S=$(( $(date +%s) + 23*3600 )) run_pgrep 1)"
check "s2 M16: an export idle 23 h by ctime is kept (window is 24 h)" \
  "$([ -f "$SP2/rev/tree/src/launcher_tui/m.py" ] && echo ok)"
out1="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"
check "s2: a shallow tree in a wrapper goes" \
  "$([ -d "$SP2/rev/tree" ] && echo '' || echo ok)"
# deferral pins: unlimited depth returns ONLY together with the F1 fix + its test
check "s2 I1-deferred: a NESTED copy (wrapper/r3/fable/fix/tree) is still kept" \
  "$([ -f "$SP2/rev/r3/fable/fix/tree/src/launcher_tui/m.py" ] && echo ok)"
check "s2 I1-deferred: a wrapper whose ONLY tree is deeper than 3 levels is kept" \
  "$([ -f "$SP2/deeponly/a/b/tree/src/launcher_tui/m.py" ] && echo ok)"
check "s2: a wrapper that IS the tree, or held only a tree, goes whole" \
  "$([ -d "$SP2/solo" ] || [ -d "$SP2/wraponly" ] && echo '' || echo ok)"
check "s2: notes beside nested trees stay" \
  "$([ -f "$SP2/rev/r3/fable/notes.md" ] && [ -f "$SP2/deeponly/a/notes.md" ] && echo ok)"
check "s2 B1: an export rm cannot empty is refused BEFORE rm (tree intact)" \
  "$([ -f "$SP3/blk/src/launcher_tui/m.py" ] && echo ok)"
check "s2 B1: ...and the run says FAIL naming the blocker" \
  "$(echo "$out1" | grep -q 'FAIL' && echo "$out1" | grep -q 'docs/locked' && echo ok)"
out2="$(CLAUDE_TMP_NOW_S=$SHIFT_NOW run_pgrep 1)"
check "s2 B1: the NEXT run still says FAIL (no OK over a remnant)" \
  "$(echo "$out2" | grep -q 'FAIL' && [ -f "$SP3/blk/src/launcher_tui/m.py" ] && echo ok)"
check "s2 N: dirs matching no session layout are counted in the verdict" \
  "$(echo "$out1" | grep -q '2 dir(s) under the base match no session layout' && echo ok)"
check "s2 N: ...and never touched" \
  "$([ -d "$CB/bash-edit-diff/123-456" ] && [ -d "$CB/newlayout/abc" ] && echo ok)"
chmod -R u+rwx "$S3"; rm -rf "$S3"; touch -h -d "$three_days_ago" "$CB/s"
out3="$(CLAUDE_TMP_NOW_S=$(( $(date +%s) + 37*3600 )) run_pgrep 1)"
check "s2 B2: pruning exports does not keep the session alive (parent mtimes kept)" \
  "$([ -d "$S2" ] && echo '' || echo ok)"
# a garbage clock / window must SKIP both claude legs, never read as 0
S4="$CB/s/929292929292"
for bad in "CLAUDE_TMP_NOW_S=abc" "CLAUDE_TMP_NOW_S=99999999999999999999" \
           "CLAUDE_TMP_IDLE_DAYS=x" "CLAUDE_TMP_EXPORT_IDLE_H=-1"; do
  mkdir -p "$S4/scratchpad"; echo y > "$S4/scratchpad/live"   # fresh each case: no masking
  outb="$(env "$bad" PATH="$STUB:$PATH" PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" \
            CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" HOME="$TMP" bash "$SCRIPT" 2>&1)"
  check "s2 N: $bad keeps a live session and says the legs were skipped" \
    "$([ -f "$S4/scratchpad/live" ] && echo "$outb" | grep -q 'claude scratch: skipped' && echo ok)"
done
CLAUDE_TMP_BASE="$TMP/claude-none"
# ── bare repo copies in ~/.cache are DISK that only grows (2026-12-01) ────
#
# After /tmp crashed the manager (11-29) review + mutant copies moved to
# ~/.cache — nothing removed them: 9 GB, root fs 72%. Operator: "maintainable
# and not a manual rm". Only a BARE copy (src/launcher_tui directly inside, no
# .git anywhere) idle by CTIME goes; wrappers / worktrees / git trees are
# refused and COUNTED. Fable r1 drilled all three important cases below.
# ctime cannot be back-dated, so fixtures are aged with the PRUNE_NOW_S test
# clock: things made before T_MID are "old" once PRUNE_NOW_S = T_MID + 72h.
CC="$TMP/cache-fixture"
mkcopy() { mkdir -p "$1/src/launcher_tui"; echo x > "$1/src/launcher_tui/main.py"; echo x > "$1/README.md"; }
mkcopy "$CC/rev_old"
mkcopy "$CC/meshforge-review/fable-old"
mkcopy "$CC/meshforge-review/fable-fresh"
mkcopy "$CC/wt_old"; echo "gitdir: /x/.git/worktrees/wt_old" > "$CC/wt_old/.git"
mkdir -p "$CC/C_wrapper"; echo notes > "$CC/C_wrapper/findings.md"; mkcopy "$CC/C_wrapper/r2"
mkcopy "$CC/D_holder"; mkdir -p "$CC/D_holder/wt"; echo "gitdir: /x" > "$CC/D_holder/wt/.git"
mkcopy "$CC/E_clone"; mkdir -p "$CC/E_clone/.git/refs"
mkcopy "$CC/future_old"; touch -d "@$(( $(date +%s) + 400*86400 ))" "$CC/future_old/README.md"
mkcopy "$CC/$(printf 'N l\nx *g')"
mkdir -p "$CC/chromium/Default/Cache" "$CC/pip/http"
echo x > "$CC/chromium/Default/Cache/blob"; echo x > "$CC/pip/http/blob"
mkcopy "$TMP/real_repo"; ln -s "$TMP/real_repo" "$CC/link_to_repo"
ln -s "$TMP/real_repo" "$CC/meshforge-review/link_in_container"
mkdir -p "$TMP/linked_container"; mkcopy "$TMP/linked_container/inner_old"
CC2="$TMP/cache-linked"; mkdir -p "$CC2"; ln -s "$TMP/linked_container" "$CC2/meshforge-review"
T_MID=$(( $(date +%s) + 1 )); sleep 2
# made AFTER T_MID = in use: a plain fresh copy, a git-archive --prefix copy
# of an old commit (EVERY entry incl. the top dir carries the commit's mtime),
# and a `cp -a` of an idle tree
mkcopy "$CC/meshforge-review/fable-fresh-new"
mkcopy "$TMP/src_tree"; find "$TMP/src_tree" -exec touch -h -d "@$(( T_MID - 30*86400 ))" {} +
tar -C "$TMP" -cf "$TMP/arch.tar" src_tree; tar -C "$CC" -xf "$TMP/arch.tar"; mv "$CC/src_tree" "$CC/prefix_fresh"
cp -a "$TMP/src_tree" "$CC/cpa_fresh"
echo y > "$CC/meshforge-review/fable-fresh/src/launcher_tui/main.py"   # an older copy, written to now
BASE="$TMP/no-pytest-tree"
# 1) the 72 h default: at T_MID + 71h nothing has been idle long enough
out="$(PRUNE_NOW_S=$(( T_MID + 71*3600 )) CACHE_EXPORT_BASE="$CC" run_pgrep 1)"
check "cache: at 71 h idle nothing is pruned (the 72 h default holds)" \
  "$([ -d "$CC/rev_old" ] && [ -d "$CC/meshforge-review/fable-old" ] && echo ok)"
# 2) at T_MID + 72h
out="$(PRUNE_NOW_S=$(( T_MID + 72*3600 )) CACHE_EXPORT_BASE="$CC" run_pgrep 1)"
check "cache: an idle bare copy under the cache root is pruned" \
  "$([ -d "$CC/rev_old" ] && echo '' || echo ok)"
check "cache: an idle bare copy inside the meshforge-review container is pruned" \
  "$([ -d "$CC/meshforge-review/fable-old" ] && echo '' || echo ok)"
check "cache: a copy holding a FUTURE-dated fixture still goes (ctime, not mtime)" \
  "$([ -d "$CC/future_old" ] && echo '' || echo ok)"
check "cache: a NEWLINE name is never judged (kept) and the run does not crash" \
  "$([ -d "$CC/$(printf 'N l\nx *g')" ] && echo ok)"
check "cache: the run still speaks a verdict after the odd name" \
  "$(echo "$out" | grep -q 'pytest_tmp_prune: OK' && echo ok)"
check "cache: the container itself is kept" "$([ -d "$CC/meshforge-review" ] && echo ok)"
check "cache: a copy WRITTEN TO recently is kept" \
  "$([ -f "$CC/meshforge-review/fable-fresh/src/launcher_tui/main.py" ] && echo ok)"
check "cache: a fresh copy is kept" "$([ -d "$CC/meshforge-review/fable-fresh-new" ] && echo ok)"
check "cache: a git-archive --prefix copy of an old commit, made now, is kept" \
  "$([ -f "$CC/prefix_fresh/src/launcher_tui/main.py" ] && echo ok)"
check "cache: a cp -a of an idle tree, made now, is kept" \
  "$([ -f "$CC/cpa_fresh/src/launcher_tui/main.py" ] && echo ok)"
check "cache: a git WORKTREE (.git file at its root) is kept" "$([ -f "$CC/wt_old/.git" ] && echo ok)"
check "cache: notes beside a NESTED copy (a wrapper) are kept" "$([ -f "$CC/C_wrapper/findings.md" ] && echo ok)"
check "cache: a worktree one level DOWN keeps its holder" "$([ -f "$CC/D_holder/wt/.git" ] && echo ok)"
check "cache: a tree with a .git DIR (clone / git init) is kept" "$([ -d "$CC/E_clone/.git" ] && echo ok)"
check "cache: a symlink to a repo tree is never followed (target intact)" \
  "$([ -f "$TMP/real_repo/src/launcher_tui/main.py" ] && [ -L "$CC/link_to_repo" ] && [ -L "$CC/meshforge-review/link_in_container" ] && echo ok)"
check "cache: browser + pip caches are never touched" \
  "$([ -f "$CC/chromium/Default/Cache/blob" ] && [ -f "$CC/pip/http/blob" ] && echo ok)"
check "cache: the verdict SAYS what it pruned and what it refused" \
  "$(echo "$out" | grep -q 'cache copies: pruned 3 bare.*4 kept (git/wrapper.*; 1 unobservable kept' && echo ok)"
# 3) a SYMLINKED container is never descended
PRUNE_NOW_S=$(( T_MID + 72*3600 )) CACHE_EXPORT_BASE="$CC2" run_pgrep 1 >/dev/null
check "cache: a symlinked container is never descended" \
  "$([ -d "$TMP/linked_container/inner_old" ] && echo ok)"
# 4) an unreadable subtree = unobservable: kept AND counted (not silent)
if [ "$(id -u)" != 0 ]; then
  CU="$TMP/cache-unobs"; mkcopy "$CU/u_old"; mkdir -p "$CU/u_old/locked"; chmod 000 "$CU/u_old/locked"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$CU" run_pgrep 1)"
  chmod 755 "$CU/u_old/locked"
  check "cache: an unreadable copy is kept" "$([ -d "$CU/u_old" ] && echo ok)"
  check "cache: ... and counted as unobservable in the verdict" \
    "$(echo "$out" | grep -q '1 unobservable kept' && echo ok)"
  # an unremovable copy is a FAIL naming the blocker
  CS="$TMP/cache-stuck"; mkcopy "$CS/stuck_old"; mkdir -p "$CS/stuck_old/src/ro"; echo x > "$CS/stuck_old/src/ro/f"
  chmod 555 "$CS/stuck_old/src/ro"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$CS" run_pgrep 1)"
  chmod 755 "$CS/stuck_old/src/ro"
  check "cache: an unremovable copy is a FAIL naming the blocker" \
    "$(echo "$out" | grep -q 'FAIL.*stuck_old' && echo ok)"
fi
# 5) the default base is $HOME/.cache (behaviour, not a grep)
H2="$TMP/home2"; mkcopy "$H2/.cache/def_old"
PATH="$PATH" PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) \
  CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" HOME="$H2" bash "$SCRIPT" >/dev/null 2>&1
check "cache: with no CACHE_EXPORT_BASE the pass runs on \$HOME/.cache" \
  "$([ -d "$H2/.cache/def_old" ] && echo '' || echo ok)"
# 6) HOME unset: the pass is skipped, the run still speaks (no set -u crash)
out="$(env -u HOME PATH="$PATH" PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" \
  CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" CLAUDE_TMP_BASE="$CLAUDE_TMP_BASE" bash "$SCRIPT" 2>&1)"; rc=$?
check "cache: HOME unset => pass skipped, rc 0, verdict spoken" \
  "$([ "$rc" = 0 ] && echo "$out" | grep -q 'cache copies: skipped (no cache base)' && echo ok)"
# 7) Fable r2. (I1) an unremovable copy must FAIL on EVERY run, not once: the
#    old partial rm stripped src/launcher_tui, the remnant was no longer
#    repo-shaped, and every later run said OK with it still on disk.
if [ "$(id -u)" != 0 ]; then
  C7="$TMP/cache-stuck2"; mkcopy "$C7/stuck"; mkdir -p "$C7/stuck/src/ro"; echo x > "$C7/stuck/src/ro/f"
  chmod 555 "$C7/stuck/src/ro"
  o1="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C7" run_pgrep 1)"
  o2="$(PRUNE_NOW_S=$(( $(date +%s) + 800*3600 )) CACHE_EXPORT_BASE="$C7" run_pgrep 1)"
  chmod 755 "$C7/stuck/src/ro"
  check "cache r2: an unremovable copy FAILs on the first run" "$(echo "$o1" | grep -q 'FAIL.*stuck' && echo ok)"
  check "cache r2: ... and STILL FAILs on the next run" "$(echo "$o2" | grep -q 'FAIL.*stuck' && echo ok)"
  check "cache r2: ... and nothing of it was deleted (still repo-shaped)" \
    "$([ -f "$C7/stuck/src/launcher_tui/main.py" ] && echo ok)"
  # (N4) an unreadable copy root or src/ is counted, not silently kept
  # (r3 N-c) only a tree that IS this repo is counted; an unreadable root or a
  # foreign src/ (pip's) is left alone silently — it is not provably ours
  C8="$TMP/cache-unobs2"; mkcopy "$C8/a"; mkdir -p "$C8/a/scripts"; echo x > "$C8/a/scripts/pytest_tmp_prune.sh"
  mkcopy "$C8/b"; mkdir -p "$C8/pip/src/pkg"
  chmod 000 "$C8/a/src" "$C8/b" "$C8/pip/src"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C8" run_pgrep 1)"
  chmod 755 "$C8/a/src" "$C8/b" "$C8/pip/src"
  check "cache r2/r3: an unreadable src/ in THIS repo's tree is counted; root + foreign src are not" \
    "$(echo "$out" | grep -q '; 1 unobservable kept' && [ -d "$C8/a" ] && [ -d "$C8/b" ] && [ -d "$C8/pip/src" ] && echo ok)"
fi
# (I2) the REAL clock path, with no PRUNE_NOW_S: a copy made just now is kept
# at the default window; with a 0 h window it goes
C9="$TMP/cache-realclock"; mkcopy "$C9/fresh"
CACHE_EXPORT_BASE="$C9" run_pgrep 1 >/dev/null
check "cache r2: real clock, default window: a fresh copy is kept" "$([ -d "$C9/fresh" ] && echo ok)"
sleep 1
CACHE_EXPORT_IDLE_H=0 CACHE_EXPORT_BASE="$C9" run_pgrep 1 >/dev/null
check "cache r2: real clock, 0 h window: it goes" "$([ -d "$C9/fresh" ] && echo '' || echo ok)"
# (N5) a non-integer window skips the pass and SAYS so; never prunes, never crashes
C10="$TMP/cache-badwin"; mkcopy "$C10/fresh"
for w in -1 abc 1.5; do
  out="$(CACHE_EXPORT_IDLE_H="$w" CACHE_EXPORT_BASE="$C10" run_pgrep 1)"; rc=$?
  check "cache r2: window '$w' => skipped, said, rc 0, nothing pruned" \
    "$([ "$rc" = 0 ] && [ -d "$C10/fresh" ] && echo "$out" | grep -q 'cache copies: skipped (bad CACHE_EXPORT_IDLE_H' && echo ok)"
done
# (N1) a copy a live process has as its cwd is kept, however idle
C11="$TMP/cache-live"; mkcopy "$C11/soak"
( cd "$C11/soak" && exec sleep 60 ) & SOAK=$!
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C11" run_pgrep 1)"
kill "$SOAK" 2>/dev/null; wait "$SOAK" 2>/dev/null
check "cache r2: a copy that is a live process's cwd is kept" "$([ -d "$C11/soak" ] && echo ok)"
check "cache r2: ... and counted as in use" "$(echo "$out" | grep -q '1 in use by a process' && echo ok)"
# (N6) DISK MB freed never trips the tmpfs CONCERN
C12="$TMP/cache-big"; mkcopy "$C12/big"; head -c 3000000 /dev/zero > "$C12/big/blob"
BASE="$TMP/empty-pytest-tree"; mkdir -p "$BASE"   # the CONCERN branch runs only with a tree
out="$(PYTEST_TMP_CONCERN_MB=1 PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C12" run_pgrep 1)"
check "cache r2: freeing cache DISK never raises the tmpfs CONCERN" \
  "$([ ! -d "$C12/big" ] && echo "$out" | grep -q 'pytest_tmp_prune: OK' && echo ok)"
BASE="$TMP/no-pytest-tree"
# a du that prints nothing: sizes read 0, the run still prunes and speaks
C13="$TMP/cache-nodu"; mkcopy "$C13/x"
mkcopy "$C13/refused"; mkdir -p "$C13/refused/.git"   # the refused path sums sizes too
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUB/du"; chmod +x "$STUB/du"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C13" run_pgrep 1)"
rm -f "$STUB/du"
check "cache r2: an empty du reading is 0, the run prunes and speaks" \
  "$([ ! -d "$C13/x" ] && [ -d "$C13/refused" ] && echo "$out" | grep -q 'cache copies: pruned 1 bare.*1 kept (git' && echo ok)"
# 8) Fable r3. (I1) the base is resolved PHYSICALLY before cwd matching: a
#    symlinked or trailing-slash base pruned a copy a live process sat in
C14="$TMP/cache-real"; mkcopy "$C14/soak"; ln -s "$C14" "$TMP/cache-viaLink"
( cd "$C14/soak/src" && exec sleep 60 ) & SOAK=$!
for b in "$TMP/cache-viaLink" "$C14/" "/$C14" "//$C14"; do   # r4 I1: leading // too
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$b" run_pgrep 1)"
  check "cache r3: base '$(basename "$b")' (link / trailing slash): a copy in use (cwd in a SUBDIR) is kept" \
    "$([ -d "$C14/soak" ] && echo "$out" | grep -q '1 in use by a process' && echo ok)"
done
kill "$SOAK" 2>/dev/null; wait "$SOAK" 2>/dev/null
# (I2) every number goes through one reader: overflow / octal-looking / 08
C15="$TMP/cache-nums"; mkcopy "$C15/fresh"
for w in 99999999999999999999 1234567; do
  out="$(CACHE_EXPORT_IDLE_H="$w" CACHE_EXPORT_BASE="$C15" run_pgrep 1)"
  check "cache r3: window '$w' (too long) => skipped and said, fresh copy kept" \
    "$([ -d "$C15/fresh" ] && echo "$out" | grep -q 'skipped (bad CACHE_EXPORT_IDLE_H' && echo ok)"
done
out="$(PRUNE_NOW_S=$(( $(date +%s) + 9*3600 )) CACHE_EXPORT_IDLE_H=010 CACHE_EXPORT_BASE="$C15" run_pgrep 1)"
check "cache r3: window 010 is TEN hours (not octal 8): a 9 h-idle copy is kept, said as 10h" \
  "$([ -d "$C15/fresh" ] && echo "$out" | grep -q 'idle > 10h' && echo ok)"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 9*3600 )) CACHE_EXPORT_IDLE_H=08 CACHE_EXPORT_BASE="$C15" run_pgrep 1 2>&1)"
check "cache r3: window 08 is 8 h: no error, the 9 h-idle copy goes" \
  "$([ ! -d "$C15/fresh" ] && echo "$out" | grep -q 'idle > 8h' && ! echo "$out" | grep -q 'value too great' && echo ok)"
mkcopy "$C15/fresh2"
out="$(PRUNE_NOW_S=abc CACHE_EXPORT_BASE="$C15" run_pgrep 1)"; rc=$?
check "cache r3: an unreadable test clock skips the pass, rc 0, verdict spoken" \
  "$([ "$rc" = 0 ] && [ -d "$C15/fresh2" ] && echo "$out" | grep -q 'skipped (unreadable clock' && echo ok)"
# (N-b) an EMPTY read-only dir does not block rm, so the copy goes (no false FAIL)
if [ "$(id -u)" != 0 ]; then
  C16="$TMP/cache-emptyro"; mkcopy "$C16/c"; mkdir -p "$C16/c/emptyro"; chmod 555 "$C16/c/emptyro"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C16" run_pgrep 1)"
  [ -d "$C16/c/emptyro" ] && chmod 755 "$C16/c/emptyro"
  check "cache r3: an idle copy holding an EMPTY read-only dir is pruned, no FAIL" \
    "$([ ! -d "$C16/c" ] && echo "$out" | grep -q 'pytest_tmp_prune: OK' && echo ok)"
fi
# (N-g) an X/src SYMLINK is refused (not pruned); refused MB are reported
C17="$TMP/cache-srclink"; mkdir -p "$C17/o/inner/src/launcher_tui"; ln -s inner/src "$C17/o/src"
head -c 2200000 /dev/zero > "$C17/o/blob"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C17" run_pgrep 1)"
check "cache r3: a copy whose src/ is a symlink is refused, and its MB are reported" \
  "$([ -d "$C17/o" ] && echo "$out" | grep -q '1 kept (git/wrapper, not provably regenerable: 2 MB)' && echo ok)"
# 9) Fable r4. (N1) reading NO cwd at all is blindness: every copy is kept
C18="$TMP/cache-blind"; mkcopy "$C18/c"
printf '#!/usr/bin/env bash\nexit 1\n' > "$STUB/readlink"; chmod +x "$STUB/readlink"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C18" run_pgrep 1)"
rm -f "$STUB/readlink"
check "cache r4: no readable cwd at all => blind => the copy is kept (counted in use)" \
  "$([ -d "$C18/c" ] && echo "$out" | grep -q '1 in use by a process' && echo ok)"
# (N3) src/launcher_tui itself a symlink is refused, the target untouched
C19="$TMP/cache-ltlink"; mkdir -p "$C19/w/src" "$C19/w/n/src/launcher_tui" "$TMP/lt_target"; echo p > "$TMP/lt_target/p"
ln -s "$TMP/lt_target" "$C19/w/src/launcher_tui"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C19" run_pgrep 1)"
check "cache r4: a copy whose src/launcher_tui is a symlink is refused" \
  "$([ -d "$C19/w" ] && [ -f "$TMP/lt_target/p" ] && echo "$out" | grep -q '1 kept (git/wrapper' && echo ok)"
# (N2 m18) a symlinked CHILD inside the container is never judged or followed
C20="$TMP/cache-cchild"; mkdir -p "$C20/meshforge-review"; mkcopy "$TMP/cchild_target"
ln -s "$TMP/cchild_target" "$C20/meshforge-review/linked"
PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C20" run_pgrep 1 >/dev/null
check "cache r4: a symlinked container child is left alone (link + target)" \
  "$([ -L "$C20/meshforge-review/linked" ] && [ -f "$TMP/cchild_target/src/launcher_tui/main.py" ] && echo ok)"
# (N4) an unlistable base is SAID, not an all-zero verdict
if [ "$(id -u)" != 0 ]; then
  C21="$TMP/cache-unlist"; mkcopy "$C21/c"; chmod 300 "$C21"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C21" run_pgrep 1)"
  chmod 755 "$C21"
  check "cache r4: an unlistable base => skipped, said unobservable" \
    "$([ -d "$C21/c" ] && echo "$out" | grep -q 'unlistable — unobservable' && echo ok)"
fi
# (N5) a bad value is echoed on ONE line
out="$(CACHE_EXPORT_IDLE_H=$'72\nX' CACHE_EXPORT_BASE="$C18" run_pgrep 1)"
check "cache r4: a bad window with a newline is refused and echoed on one line" \
  "$(echo "$out" | grep -q "bad CACHE_EXPORT_IDLE_H '72?X'" && echo ok)"
# 10) Fable r5. (I1) a copy named with a TRAILING newline, in use at its root, is kept
C22="$TMP/cache-nlname"; mkcopy "$C22/copy"$'\n'; mkcopy "$C22/meshforge-review/kid"$'\n'
( cd "$C22/copy"$'\n' && exec sleep 60 ) & SOAK=$!
( cd "$C22/meshforge-review/kid"$'\n' && exec sleep 60 ) & SOAK2=$!
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C22" run_pgrep 1)"
kill "$SOAK" "$SOAK2" 2>/dev/null; wait "$SOAK" "$SOAK2" 2>/dev/null
check "cache r5: trailing-newline copy names (root + container child) in use are kept" \
  "$([ -d "$C22/copy"$'\n' ] && [ -d "$C22/meshforge-review/kid"$'\n' ] && echo "$out" | grep -q 'pruned 0 bare' && echo ok)"
# a base with a newline is never judged (it resolved to a DIFFERENT dir)
C23="$TMP/cache-nlbase"; mkcopy "$C23/c"; mkdir -p "$C23"$'\n'
out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C23"$'\n' run_pgrep 1)"
check "cache r5: a base with a newline is never judged" \
  "$([ -d "$C23/c" ] && echo "$out" | grep -q 'cache copies: skipped' && echo ok)"
# (N3) CDPATH set + relative base: no doubled path, the pass runs normally
C24="$TMP/cache-cdpath"; mkcopy "$C24/c"
out="$(cd "$TMP" && CDPATH="$TMP" PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="cache-cdpath" run_pgrep 1)"
check "cache r5: CDPATH + a relative base judge the right dir, one-line verdict" \
  "$([ ! -d "$C24/c" ] && echo "$out" | grep -q 'cache copies: pruned 1 bare' && echo ok)"
# (N2) an existing base that cannot be entered (mode 000) is SAID
if [ "$(id -u)" != 0 ]; then
  C25="$TMP/cache-000"; mkcopy "$C25/c"; chmod 000 "$C25"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 80*3600 )) CACHE_EXPORT_BASE="$C25" run_pgrep 1)"
  chmod 755 "$C25"
  check "cache r5: a mode-000 base is said unlistable, not 'no cache base'" \
    "$([ -d "$C25/c" ] && echo "$out" | grep -q 'unlistable — unobservable' && echo ok)"
fi


# 8. Fable round 2 (2026-11-20). (a) a .lock that is NOT a regular file must
#    never be OPENED: a FIFO blocked `head` and hung the cron with no verdict
#    (the old code only stat'ed it); a symlink was followed to a dead pid.
#    (b) no pytest seen by pgrep (a pytest.main() driver does not match its
#    pattern) but the lock names a LIVE pid => KEEP — it used to be deleted
#    as "stranded (no live pytest)" mid-run.
BASE="$TMP/live8a"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkdir -p "$BASE/pytest-1/some_test0"; mkfifo "$BASE/pytest-1/.lock"
touch -h -d "@$(( $(date +%s) - 60 ))" "$BASE/pytest-1/.lock"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUB/pgrep"; chmod +x "$STUB/pgrep"
out="$(PATH="$STUB:$PATH" PYTEST_TMP_BASE="$BASE" CRON_VERDICT_LOG="$VERDICTS" \
  CRON_VERDICT_BIN="$HERE/../scripts/cron_verdict.sh" HOME="$TMP" \
  timeout 20 bash "$SCRIPT" 2>&1)"; rc=$?
check "a FIFO .lock + live pytest: the run FINISHES (rc $rc) and speaks" \
  "$(echo "$out" | grep -q 'pytest_tmp_prune: ' && echo ok)"
check "and the FIFO's dir is KEPT" "$([ -d "$BASE/pytest-1" ] && echo ok)"
if [ -n "$DEADPID" ]; then
  BASE="$TMP/live8s"; mkdir -p "$BASE"
  for n in 1 2 3 4 5; do mkrun $n; done
  printf '%s' "$DEADPID" > "$TMP/deadpid.target"
  mkdir -p "$BASE/pytest-1/some_test0"; ln -s "$TMP/deadpid.target" "$BASE/pytest-1/.lock"
  touch -h -d "@$(( $(date +%s) - 60 ))" "$BASE/pytest-1/.lock"
  run_pgrep 0 >/dev/null
  check "a SYMLINK .lock (even to a dead pid) + live pytest => KEPT" \
    "$([ -d "$BASE/pytest-1" ] && echo ok)"
fi
sleep 30 & LIVEPID2=$!
BASE="$TMP/live8b"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mklockpid 1 "$LIVEPID2"
out="$(run_pgrep 1)"          # pgrep: NO pytest seen — but the lock's owner lives
check "no pytest per pgrep, lock owner ALIVE => KEPT (pytest.main driver case)" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"
check "and it is not called 'stranded'" \
  "$(echo "$out" | grep -q 'stranded' && echo '' || echo ok)"
kill "$LIVEPID2" 2>/dev/null; wait "$LIVEPID2" 2>/dev/null

# 9. Fable r3 residuals (2026-11-20).
# 9a. PIN pytest's lock FORMAT — the reclaim rests on it. If a future pytest
#     wrote 'pid\n' (or anything but bare digits) every dead-owner lock would
#     read as "unparseable => keep" and the prune would silently go back to
#     skipping them all. A REAL pytest reads its own basetemp lock.
TR="$TMP/temproot"; mkdir -p "$TR" "$TMP/probe9"
cat > "$TMP/probe9/test_lockfmt.py" <<'PY'
import os
def test_lock_is_bare_pid(tmp_path):
    lock = tmp_path.parent / ".lock"          # basetemp/.lock; tmp_path = basetemp/<test>0
    data = lock.read_bytes()
    assert data == str(os.getpid()).encode(), (data, os.getpid())
PY
# hermetic (Fable r4): an inherited PYTEST_ADDOPTS (e.g. --basetemp) or an
# ancestor config must not steer the probe — `-c /dev/null`, ADDOPTS unset.
env -u PYTEST_ADDOPTS PYTEST_DEBUG_TEMPROOT="$TR" timeout 120 "${PY:-python3}" -m pytest \
  -q -p no:cacheprovider -c /dev/null --rootdir "$TMP/probe9" \
  "$TMP/probe9/test_lockfmt.py" >"$TMP/probe9.out" 2>&1
check "pytest's own .lock is EXACTLY its pid's digits (the format _lock_pid reads)" \
  "$(grep -q '1 passed' "$TMP/probe9.out" && echo ok)"

# 9b. a DANGLING-symlink lock is a lock, not "no lock": kept while a pytest
#     may run (it used to fail `[ -e ]` and be pruned in every mode).
BASE="$TMP/live9b"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkdir -p "$BASE/pytest-1/some_test0"; ln -s "$TMP/no-such-target" "$BASE/pytest-1/.lock"
touch -h -d "@$(( $(date +%s) - 60 ))" "$BASE/pytest-1/.lock"
run_pgrep 0 >/dev/null
check "dangling-symlink .lock + live pytest => KEPT" "$([ -d "$BASE/pytest-1" ] && echo ok)"

# 9c. say what was MEASURED: a pgrep error is "liveness UNKNOWN", never "IS running".
BASE="$TMP/live9c"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 60
out="$(run_pgrep 2)"
check "pgrep error: the skip says liveness UNKNOWN" \
  "$(echo "$out" | grep -q 'liveness UNKNOWN' && echo ok)"
check "pgrep error: the skip never claims 'pytest IS running'" \
  "$(echo "$out" | grep -q 'pytest IS running' && echo '' || echo ok)"
BASE="$TMP/live9d"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mkrun 1 60
out="$(run_pgrep 0)"
check "pgrep match: the skip still says 'pytest IS running'" \
  "$(echo "$out" | grep -q 'pytest IS running' && echo ok)"

# 9e. an UNREADABLE lock mtime reads as FRESH, never "ancient" (Fable r4: the
#     fix had no test — reverting it to `|| echo 0` stayed green). The lock is
#     REALLY 4 days old, but a stub `stat` fails on %Y: the old fallback (age =
#     now - 0) pruned it as stale; now it is fresh + unparseable => KEPT while
#     a pytest runs.
BASE="$TMP/live9e"; mkdir -p "$BASE"
for n in 1 2 3 4 5; do mkrun $n; done
mklockpid 1 "not-a-pid"; touch -d "@$(( $(date +%s) - 4 * 86400 ))" "$BASE/pytest-1/.lock"
printf '#!/usr/bin/env bash\ncase "$*" in *%%Y*) exit 1 ;; esac\nexec /usr/bin/stat "$@"\n' > "$STUB/stat"
chmod +x "$STUB/stat"
run_pgrep 0 >/dev/null
rm -f "$STUB/stat"
check "unreadable lock mtime + live pytest => KEPT (fresh, not 'ancient')" \
  "$([ -d "$BASE/pytest-1" ] && echo ok)"
# ── review scratch: the reserved mf-*/ma-* prefix in ~/.cache (2026-12-13) ──
# Operator 12-13: "I need better house cleaning with tmp files". Review/plant
# dirs hold notes + script copies, not a bare repo tree, so the cache leg never
# judged them: 49 dirs / 1.77 GB sat in ~/.cache, removable only by hand. The
# prefix IS the contract: everything Claude parks on disk goes under
# ~/.cache/mf-<arc> or ma-<arc>; idle by ctime past the cache window -> gone
# whole, unless .git is inside (kept + counted) or a process has its cwd there.
CS="$TMP/cache-scratch"
mkdir -p "$CS/mf-notes-old/sub"; echo f > "$CS/mf-notes-old/findings.md"; echo x > "$CS/mf-notes-old/sub/x"
mkdir -p "$CS/ma-review-old"; echo n > "$CS/ma-review-old/notes.md"; mkcopy "$CS/ma-review-old/tree"
mkdir -p "$CS/mf-git-old/.git/refs"; echo w > "$CS/mf-git-old/work.md"
mkdir -p "$CS/mf-locked-old/tree/locked/sub"; echo f > "$CS/mf-locked-old/tree/locked/sub/f"
chmod 555 "$CS/mf-locked-old/tree/locked/sub"
echo p > "$CS/mf-old.patch"
mkdir -p "$CS/mf-unread-old/a/z"; echo z > "$CS/mf-unread-old/a/z/f"; chmod 000 "$CS/mf-unread-old/a/z"
mkdir -p "$CS/$(printf 'mf-nl\nx')"; echo n > "$CS/$(printf 'mf-nl\nx')/n"
mkdir -p "$CS/mf-live/deep"
mkdir -p "$CS/mf-written"; echo old > "$CS/mf-written/a"
mkdir -p "$TMP/scratch_target"; echo t > "$TMP/scratch_target/keep"; ln -s "$TMP/scratch_target" "$CS/mf-link"
mkfifo "$CS/mf-fifo"; ln -s "$TMP/no-such-target" "$CS/mf-dangle"   # special + dangling: never judged, but COUNTED (12-13 nit 3)
mkdir -p "$CS/mfx-other" "$CS/mfnotes" "$CS/other"; echo o > "$CS/mfx-other/o"; echo o > "$CS/mfnotes/o"; echo o > "$CS/other/o"
CSB="$TMP/cache-scratch-blk"; mkdir -p "$CSB/mf-blocked-old/tree/locked"; echo f > "$CSB/mf-blocked-old/tree/locked/f"; echo n > "$CSB/mf-blocked-old/notes.md"
chmod 555 "$CSB/mf-blocked-old/tree/locked"
T_SC=$(( $(date +%s) + 1 )); sleep 2
mkdir -p "$CS/mf-fresh"; echo n > "$CS/mf-fresh/n"
mkdir -p "$CS/mf-cpa"; echo c > "$CS/mf-cpa/c"; touch -d 2020-01-01 "$CS/mf-cpa/c" "$CS/mf-cpa"   # mtime old, ctime fresh (cp -a / git archive)
echo new > "$CS/mf-written/b"
( cd "$CS/mf-live/deep" && exec sleep 120 ) & LIVE_PID=$!
sleep 0.3
out="$(PRUNE_NOW_S=$(( T_SC + 71*3600 )) CACHE_EXPORT_BASE="$CS" run_pgrep 1)"
check "scratch: at 71 h idle no mf-*/ma-* entry is pruned" \
  "$([ -d "$CS/mf-notes-old" ] && [ -f "$CS/mf-old.patch" ] && echo ok)"
# stub id: every dir reads as NOT ours, so the read-only fixture is a blocker
# this run cannot fix -> refused BEFORE any rm, FAIL, tree intact.
printf '#!/usr/bin/env bash\ncase "$*" in -u) echo 99999 ;; *) exec /usr/bin/id "$@" ;; esac\n' > "$STUB/id"; chmod +x "$STUB/id"
out="$(PRUNE_NOW_S=$(( T_SC + 72*3600 )) CACHE_EXPORT_BASE="$CSB" run_pgrep 1 2>&1)"
rm -f "$STUB/id"
check "scratch: a blocker dir this user cannot fix is refused BEFORE rm (tree intact, FAIL)" \
  "$([ -f "$CSB/mf-blocked-old/tree/locked/f" ] && [ -f "$CSB/mf-blocked-old/notes.md" ] && echo "$out" | grep -q 'FAIL' && echo "$out" | grep -q 'mf-blocked-old' && echo ok)"
chmod 755 "$CSB/mf-blocked-old/tree/locked"
out="$(PRUNE_NOW_S=$(( T_SC + 72*3600 )) CACHE_EXPORT_BASE="$CS" run_pgrep 1)"
kill "$LIVE_PID" 2>/dev/null; wait "$LIVE_PID" 2>/dev/null
check "scratch: an idle mf-* notes dir is pruned whole" "$([ -e "$CS/mf-notes-old" ] && echo '' || echo ok)"
check "scratch: an idle ma-* wrapper (notes + nested copy) is pruned whole" "$([ -e "$CS/ma-review-old" ] && echo '' || echo ok)"
check "scratch: an idle mf-* FILE (a patch) is pruned" "$([ -e "$CS/mf-old.patch" ] && echo '' || echo ok)"
check "scratch: our own read-only fixture dir does not block the prune" "$([ -e "$CS/mf-locked-old" ] && echo '' || echo ok)"
check "scratch: an mf-* dir holding .git is KEPT" "$([ -f "$CS/mf-git-old/work.md" ] && echo ok)"
check "scratch: a fresh mf-* dir is kept" "$([ -f "$CS/mf-fresh/n" ] && echo ok)"
check "scratch: an old mf-* dir written to recently is kept" "$([ -f "$CS/mf-written/a" ] && echo ok)"
check "scratch: an mf-* dir a live process has as cwd is kept" "$([ -d "$CS/mf-live/deep" ] && echo ok)"
check "scratch: an mf-* SYMLINK is never followed (link + target intact)" \
  "$([ -L "$CS/mf-link" ] && [ -f "$TMP/scratch_target/keep" ] && echo ok)"
check "scratch: an mf-* FIFO and a DANGLING mf-* link are left in place" "$([ -p "$CS/mf-fifo" ] && [ -L "$CS/mf-dangle" ] && echo ok)"
check "scratch: names outside the exact mf-/ma- prefix are never touched" \
  "$([ -f "$CS/mfx-other/o" ] && [ -f "$CS/mfnotes/o" ] && [ -f "$CS/other/o" ] && echo ok)"
check "scratch: the verdict SAYS what it pruned, kept for git, and kept in use" \
  "$(echo "$out" | grep -q 'review scratch (mf-\*/ma-\*): pruned 4 idle > 72h, freed [0-9]* MB; 1 kept (git inside, not provably regenerable: [0-9]* MB); 2 unobservable kept; 1 in use by a process; 3 not judged (symlink or special file, never followed)' && echo ok)"
check "scratch: a prefix entry is judged by ONE leg (cache leg does not also count the wrapper)" \
  "$(echo "$out" | grep -q 'cache copies: pruned 0 bare idle > 72h, freed 0 MB; 0 kept' && echo ok)"
check "scratch: the run still reads OK" "$(echo "$out" | grep -q 'pytest_tmp_prune: OK' && echo ok)"
check "scratch: idle is CTIME — an mtime-backdated (cp -a / git archive) dir made now is kept" "$([ -f "$CS/mf-cpa/c" ] && echo ok)"
check "scratch: a dir with an unreadable inner dir is KEPT (unobservable, never guessed idle)" "$([ -d "$CS/mf-unread-old/a/z" ] && echo ok)"
check "scratch: a NEWLINE name is never judged (kept)" "$([ -f "$CS/$(printf 'mf-nl\nx')/n" ] && echo ok)"
chmod 755 "$CS/mf-unread-old/a/z"
out="$(CACHE_EXPORT_IDLE_H=x CACHE_EXPORT_BASE="$CS" run_pgrep 1)"
check "scratch: a bad window skips this leg too, and SAYS so" \
  "$([ -f "$CS/mf-fresh/n" ] && echo "$out" | grep -q 'review scratch (mf-\*/ma-\*): not judged' && echo ok)"

# ── an UNWRITABLE parent: refused BEFORE rm, never a husk (2026-12-13) ──
# Fable r1 nit (2): rm -rf empties an entry, then cannot unlink it from a
# read-only parent. Scratch leg: the empty husk's fresh ctime read OK for 72 h.
# Copy leg: the husk is no longer repo-shaped, so it read OK FOREVER. The
# blocker is the PARENT (base or container), so the check is on it, pre-rm.
if [ "$(id -u)" != 0 ]; then   # root writes through 555: nothing to drill
  CH="$TMP/cache-husk"; mkdir -p "$CH/mf-husk-old/sub" "$CH/meshforge-review"
  echo n > "$CH/mf-husk-old/sub/n"; echo p > "$CH/mf-husk.patch"
  mkcopy "$CH/rev_husk"; mkcopy "$CH/meshforge-review/fable-husk"
  T_H=$(( $(date +%s) + 1 ))
  chmod 555 "$CH" "$CH/meshforge-review"
  for pass in 1 2; do
    out="$(PRUNE_NOW_S=$(( T_H + 73*3600 )) CACHE_EXPORT_BASE="$CH" run_pgrep 1)"
    check "husk pass $pass: an mf-* dir under a read-only base is left WHOLE (contents intact)" \
      "$([ -f "$CH/mf-husk-old/sub/n" ] && echo ok)"
    check "husk pass $pass: an mf-* FILE under a read-only base is left" "$([ -f "$CH/mf-husk.patch" ] && echo ok)"
    check "husk pass $pass: a bare copy under a read-only base is left WHOLE (still repo-shaped)" \
      "$([ -f "$CH/rev_husk/src/launcher_tui/main.py" ] && echo ok)"
    check "husk pass $pass: a copy under a read-only CONTAINER is left WHOLE" \
      "$([ -f "$CH/meshforge-review/fable-husk/src/launcher_tui/main.py" ] && echo ok)"
    check "husk pass $pass: the run FAILs (never OK) and counts all 4" \
      "$(echo "$out" | grep -q 'pytest_tmp_prune: FAIL' && echo "$out" | grep -q '4 could NOT be removed' && echo ok)"
    check "husk pass $pass: the FAIL names the read-only PARENT and its cure" \
      "$(echo "$out" | grep -q "first: $CH\(/meshforge-review\)\? (parent not writable, owner [^ ]*, mode dr-x" && echo "$out" | grep -q "chmod u+w '$CH\(/meshforge-review\)\?'" && echo ok)"
  done
  chmod 755 "$CH" "$CH/meshforge-review"
  # the FILE branch alone: rm -f leaves no husk, but its FAIL text used to say
  # "no non-writable dir found" — the read-only parent IS that dir.
  CHF="$TMP/cache-husk-file"; mkdir -p "$CHF"; echo p > "$CHF/mf-only.patch"; chmod 555 "$CHF"
  out="$(PRUNE_NOW_S=$(( $(date +%s) + 73*3600 )) CACHE_EXPORT_BASE="$CHF" run_pgrep 1)"
  check "husk: a lone mf-* FILE under a read-only base FAILs naming the parent, not 'no non-writable dir'" \
    "$([ -f "$CHF/mf-only.patch" ] && echo "$out" | grep -q "first: $CHF (parent not writable" && ! echo "$out" | grep -q 'no non-writable dir' && echo ok)"
  chmod 755 "$CHF"
fi

# ── disk scratch: the same prefix in /var/tmp (2026-12-25) ───────────────
DS="$TMP/disk"; mkdir -p "$DS"
mkdir -p "$DS/mf-bt-old/test_makes_a_repo0/repo/.git"; echo x > "$DS/mf-bt-old/test_makes_a_repo0/repo/f"
mkdir -p "$DS/mf-clone-old/repo/.git"; echo w > "$DS/mf-clone-old/repo/work"
ln -s test_makes_a_repo0 "$DS/mf-bt-old/test_makes_a_repocurrent"   # pytest's own mark
mkdir -p "$DS/mf-both-old/test_a0/.git" "$DS/mf-both-old/repo/.git"; ln -s test_a0 "$DS/mf-both-old/test_acurrent"
# hand-named dirs that only LOOK like pytest's (review r1), and a worktree FILE
mkdir -p "$DS/mf-hand-old/test_fix2/.git" "$DS/mf-wt-old/test_v2"; echo "gitdir: /x" > "$DS/mf-wt-old/test_v2/.git"
HC="$TMP/cache-hand"; mkdir -p "$HC/mf-hand-old/test_fix2/.git" "$HC/mf-bt-old/test_b0/r/.git"; ln -s test_b0 "$HC/mf-bt-old/test_bcurrent"
mkdir -p "$DS/mf-host-fence-u1-abc"; echo s > "$DS/mf-host-fence-u1-abc/systemctl"
mkdir -p "$DS/systemd-private-x" "$DS/meshforge-backup-abcdef"
echo l > "$DS/mf-old.log"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 71*3600 )) SCRATCH_DISK_BASE="$DS" run_pgrep 1)"
check "disk: nothing goes before the window" "$([ -d "$DS/mf-bt-old" ] && [ -f "$DS/mf-old.log" ] && echo ok)"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 73*3600 )) CACHE_EXPORT_BASE="$TMP/no-such-cache" SCRATCH_DISK_BASE="$DS" run_pgrep 1)"
check "disk: an idle pytest tree goes, a fixture repo inside does not keep it" "$([ -e "$DS/mf-bt-old" ] && echo '' || echo ok)"
check "disk: an idle log FILE goes" "$([ -e "$DS/mf-old.log" ] && echo '' || echo ok)"
check "disk: a real clone is KEPT" "$([ -f "$DS/mf-clone-old/repo/work" ] && echo ok)"
check "disk: a real clone beside a fixture repo is KEPT" "$([ -d "$DS/mf-both-old/repo/.git" ] && echo ok)"
check "disk: a clone in a hand-named test_fix2/ is KEPT, and so is a worktree" \
  "$([ -d "$DS/mf-hand-old/test_fix2/.git" ] && [ -f "$DS/mf-wt-old/test_v2/.git" ] && echo ok)"
PRUNE_NOW_S=$(( $(date +%s) + 73*3600 )) CACHE_EXPORT_BASE="$HC" run_pgrep 1 >/dev/null
check "cache: the same rule: hand-named clone KEPT, pytest fixture repo goes" \
  "$([ -d "$HC/mf-hand-old/test_fix2/.git" ] && [ ! -e "$HC/mf-bt-old" ] && echo ok)"
check "disk: the test fence is KEPT" "$([ -f "$DS/mf-host-fence-u1-abc/systemctl" ] && echo ok)"
check "disk: other names are never touched" "$([ -d "$DS/systemd-private-x" ] && [ -d "$DS/meshforge-backup-abcdef" ] && echo ok)"
check "disk: the verdict counts it, with no cache base at all" \
  "$(echo "$out" | grep -q 'disk scratch (.*): pruned 2 idle > 72h, freed [0-9]* MB; 4 kept (git inside' && echo "$out" | grep -q '0 not ours' && echo ok)"
# another user's entry (the real case: a root-run log). A stub stat says root
# owns that one name, inside this fixture; never aim this at the real /var/tmp.
DF="$TMP/disk-foreign"; mkdir -p "$DF"; echo r > "$DF/mf-rootlog.log"; echo m > "$DF/mf-mine.log"
printf '#!/usr/bin/env bash\ncase "$*" in *%%u*mf-rootlog*) echo 0 ;; *) exec %s "$@" ;; esac\n' "$(command -v stat)" > "$STUB/stat"
chmod +x "$STUB/stat"
out="$(PRUNE_NOW_S=$(( $(date +%s) + 73*3600 )) SCRATCH_DISK_BASE="$DF" run_pgrep 1)"
rm -f "$STUB/stat"
check "disk: another user's entry is counted, left, and does not FAIL the run" \
  "$([ -f "$DF/mf-rootlog.log" ] && [ ! -e "$DF/mf-mine.log" ] && echo "$out" | grep -q '1 not ours' && ! echo "$out" | grep -q FAIL && echo ok)"

# ── it leaves a cron verdict so #78 can see it ───────────────────────────
check "writes a cron_verdict line under its own name" \
  "$(grep -q 'pytest_tmp_prune' "$VERDICTS" 2>/dev/null && echo ok)"

echo "---"
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; else echo "FAILED"; exit 1; fi
