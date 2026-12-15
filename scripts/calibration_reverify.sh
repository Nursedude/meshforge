#!/usr/bin/env bash
# calibration_reverify.sh — daily HEAVYWEIGHT re-derivation of the calibration
# ledger. "Silence is not golden in this domain": the lightweight warmstart
# re-derivation only flips a claim when an honest_status marker happens to cover
# its head. THIS job actively RE-RUNS the code verification (pytest + lint) on
# the current HEAD and flips any open VERIFIED claims held/broke — the literal
# "do it N more times" pass^k check that catches a green that does not hold on
# repeat (flaky/nondeterministic/env-drifted).
#
# DESIGN — re-derivation keys on CODE (pytest + lint), NOT honest_status's overall
# verdict. A remote fleet watchdog wedge or a pending CI run must never false-flip
# MY code claim to "broke" (the cry-wolf trap; calibration_drift is /fleet-only,
# no ntfy, until it soaks low-false-positive). Fleet/CI health is watched
# separately (honest_status, the watchdog). A broken claim surfaces via the
# calibration_drift watchdog signal (which reads the ledger); THIS job's own
# liveness is recorded by the cron-verdict regime in the crontab line — so the
# re-derivation loop itself can never go silently dead.
#
# Exit codes (consumed by cron_verdict.sh in the crontab line):
#   0 = reverify ran to completion (held/broke recorded in the ledger)
#   4 = ran, but minted NO verdict N nights in a row (default 2): the suite
#       UNKNOWN/VOID (an OOM kill every night, an interrupt, RuntimeMaxSec) or
#       a dirty tree. One such night stays exit 0 (alarm on a RUN, not one
#       event); a clean held/broke night resets it; an unwritable counter is
#       4 at once. cron_verdict records FAIL(4); the cause is on stderr
#       (~/calibration_reverify.log via the crontab line).
#   3 = could not run (repo / env / ledger problem) — an infra failure, NOT a
#       claim verdict; cron_verdict records it FAIL so #78 surfaces the dead job.
set -u
export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"
REPO="${MESHFORGE_REPO:-/opt/meshforge}"
cd "$REPO" || { echo "calibration_reverify: cannot cd $REPO" >&2; exit 3; }

HEAD=$(git rev-parse HEAD 2>/dev/null) || { echo "reverify: no git HEAD" >&2; exit 3; }
[ -n "$HEAD" ] || { echo "reverify: empty HEAD" >&2; exit 3; }

# Re-run the code verification of record. File-routed real exit codes, never a
# streamed tail (the exact masked-exit trap this whole arc exists to kill).
# The interpreter is explicit: this script PREPENDS system paths for cron
# hygiene, so bare `python3` means "first system python3" — which is right on
# fleet boxes but not necessarily where pytest lives elsewhere (CI runners
# carry a setup-python env; run 30670815668 minted a false `broke` from
# "No module named pytest" on exactly this line). One interpreter runs the
# suite, the lint, and the ledger heredoc — never a mix.
PY="${MESHFORGE_PYTHON:-python3}"
# The suite runs through the ONE launcher, scripts/run_suite.sh --wait
# (2026-12-14, with honest_status): a private TMPDIR removed on any exit (this
# job's own pytest left a ~1.1 GB basetemp in /tmp — RAM — every morning), one
# suite at a time, and a start/end tree fingerprint (a mid-run edit is VOID,
# never a verdict about HEAD). The launcher is this script's SIBLING (the
# harness), CR_RUN_SUITE the test seam; it runs $REPO with interpreter $PY.
#
# Its verdict comes from the shared classifier (pytest_verdict.sh via
# mf_pytest_checked). That matters most HERE: this job writes held/broke into
# the ledger, and pytest's bare exit code flaps toward 0 on this fleet (~50% of
# full runs, measured 2026-07-28) — a lost failure would mint a false HELD.
# Audited 2026-07-31: 21 of the 34 `held` verdicts in the ledger were minted
# through an unclassified path.
CR_TMP="$(mktemp -d -t creverify.XXXXXX)" || { echo "reverify: no scratch dir" >&2; exit 3; }
trap 'rm -rf "$CR_TMP"' EXIT
RS="${CR_RUN_SUITE:-$(dirname "$(readlink -f "$0")")/run_suite.sh}"
if [ ! -x "$RS" ]; then
  echo "reverify: $RS missing or not executable — suite did not run, no verdict written" >&2
  exit 3
fi
MF_REPO_ROOT="$REPO" MF_PYTEST_PY="$PY" "$RS" --wait >"$CR_TMP/suite.out" 2>"$CR_TMP/suite.err"; pyrc=$?
suite_line=$(head -n 1 "$CR_TMP/suite.out")
"$PY" "$REPO/scripts/lint.py" --all >"$CR_TMP/lint" 2>&1; lintrc=$?
suite_verdict=${suite_line%% *}

# Launcher contract: 0 PASS, 1 FAIL, 2 UNKNOWN, 3 refused, 5 VOID.
#   refused / not run (3, 126, 127, >128 …) → infra failure, exit 3: nothing
#     ran, so no verdict is written and cron_verdict records FAIL — the dead
#     job surfaces (adversarial review 2026-07-31, finding 1: a run that proved
#     nothing must never fall through to code_exit=1 and mint `broke`).
#   2 / 5, or an exit code that DISAGREES with the verdict word → suite_rc 2:
#     ran but observed nothing committable; claims stay open.
# A run COUNTS only when the launcher both names a unit it ran ("run_suite:
# id=…", printed after systemd-run returns) AND prints a verdict word. Its
# systemd-run-failed / state-dir / syntax-error exits are 2 with no id line
# — that is "nothing ran", exit 3, or cron_verdict reads OK forever over a
# dead job (Fable review 12-14, reproduced).
if ! grep -q '^run_suite: id=' "$CR_TMP/suite.err" || [ -z "$suite_verdict" ]; then
  pyrc="norun:$pyrc"
fi
case "$pyrc:$suite_verdict" in
  0:PASS) suite_rc=0 ;;
  1:FAIL) suite_rc=1 ;;
  2:*|5:*|0:*|1:*) suite_rc=2 ;;
  *) echo "reverify: run_suite did not run the suite (rc=$pyrc: $(head -c 200 "$CR_TMP/suite.err" | tr '\n' ' ')) — no verdict written" >&2
     exit 3 ;;
esac

# Tri-state, and the UNKNOWN leg is not cosmetic: the old collapse
# (`pyrc==0 && lintrc==0 ? 0 : 1`) mapped an OOM-killed or unreported suite to
# code_exit=1, which flips previously-verified claims to **broke** — proving
# not-green from a run that proved nothing (honest_failure_modes #2). Exit 2
# leaves those claims open, which rederive_open already treats as "could not
# verify"; open is an honest terminal state, a false `broke` is not.
if [ "$suite_rc" = 2 ]; then
  code_exit=2
elif [ "$suite_rc" = 0 ] && [ "$lintrc" = 0 ]; then
  code_exit=0
else
  code_exit=1
fi

# Flip open claims on HEAD against this fresh code verdict and persist the
# verdict events into the ledger. Reuses the unit-tested rederive_and_persist —
# no duplicated fold logic (honest_failure_modes #5).
HV_HEAD="$HEAD" HV_EXIT="$code_exit" HV_PY="$pyrc" HV_LINT="$lintrc" \
  CR_DIRTY_FILE="$CR_TMP/dirty" \
  HV_SUITE="$suite_verdict" \
  "$PY" - <<'PY' || { echo "reverify: re-derivation step failed" >&2; exit 3; }
import os, sys, time
repo = os.environ.get("MESHFORGE_REPO", "/opt/meshforge")
sys.path.insert(0, os.path.join(repo, "src"))
from mini_dudeai import calibration_ledger as cl
head = os.environ["HV_HEAD"]
code_exit = int(os.environ["HV_EXIT"])
green = {0: "green", 1: "RED"}.get(code_exit, "UNKNOWN")
# ONE marker shape, ONE tree predicate — shared with honest_status.sh
# (finding 11, 2026-09-09). This dict was hand-typed here and carried NO
# dirty_tree/scope_narrowed, so a reverify on a dirty tree passed
# rederive_open's refusal (None is falsy) and minted `held` for code other
# than HEAD. `scope_narrowed` is False by construction: this instrument makes
# a CODE-only claim about HEAD (see the header) and never a fleet one — the
# `instrument` field carries that; the tree predicate is what keeps the
# code claim honest. `instrument` names the producer; `summary` is the
# message that rides along in the verdict detail (2026-07-31, f8).
marker = cl.build_marker(
    head, code_exit,                 # 0 held / 1 broke (code-only, no fleet/CI)
    instrument="calibration_reverify",
    summary=(f"suite={os.environ['HV_SUITE']}"
             f"(rc={os.environ['HV_PY']})+lint(rc={os.environ['HV_LINT']})"),
    ran_full_suite=True,
    scope_narrowed=False,
    dirty_tree=cl.tree_is_dirty(repo),
)
if marker["dirty_tree"]:
    print(f"reverify: tree at {repo} is dirty (or unreadable) — the marker "
          "is stamped dirty_tree and mints no verdict; claims stay open",
          file=sys.stderr)
# Hand the SHARED predicate's answer to the shell's UNKNOWN-run counter (a
# dirty morning mints no verdict — it must not reset the run). One predicate.
with open(os.environ["CR_DIRTY_FILE"], "w") as fh:
    fh.write("1" if marker["dirty_tree"] else "0")
state = cl.rederive_and_persist(cl.ledger_path(), head, marker, time.time())
ratio = state["ratio"]
print(f"reverify head={head[:7]} code={green} -> held={state['n_held']} "
      f"broke={state['n_broke']} open={state['n_open']} "
      f"ratio={'n/a' if ratio is None else round(ratio, 3)}")
PY

# The UNKNOWN run (operator 12-14: OOM kills stay UNKNOWN for the code claim;
# this keeps a nightly no-verdict from reading OK forever). A night COUNTS when
# it minted no verdict: the suite was UNKNOWN/VOID/disagreed (code_exit 2) OR
# the tree was dirty (the marker refuses to mint — Fable 12-14: resetting on a
# dirty morning hid a run, and "untouched" stayed silent forever). Only a clean
# held/broke night resets it. One counter file, one writer (this daily cron),
# replaced atomically; an unreadable counter restarts the run at this night,
# never invents a longer one; a counter that cannot be WRITTEN on a no-verdict
# night is exit 4 at once — it could never reach the threshold otherwise.
CR_STATE="${CR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/meshforge}"
run_file="$CR_STATE/calibration_reverify_unknown_run"
threshold="${CR_UNKNOWN_RUN:-2}"
dirty="$(head -c 1 "$CR_TMP/dirty" 2>/dev/null)"
cause=""
if [ "$code_exit" = 2 ]; then
  cause="suite not a verdict (${suite_line:-no verdict line})"
elif [ "$dirty" != 0 ]; then
  cause="tree dirty (or unreadable) at $REPO — no verdict minted"
fi
prev="$(head -c 16 "$run_file" 2>/dev/null)"
[[ "$prev" =~ ^[0-9]+$ ]] || prev=0
if [ -n "$cause" ]; then run=$((10#$prev + 1)); else run=0; fi
mkdir -p "$CR_STATE" 2>/dev/null
t=""
if t="$(mktemp "$CR_STATE/.reverify_run.XXXXXX" 2>/dev/null)" && echo "$run" >"$t" && mv -f "$t" "$run_file"; then
  wrote=1
else
  rm -f "${t:-}" 2>/dev/null
  wrote=0
  echo "reverify: could not record the no-verdict run in $run_file" >&2
fi
if [ -n "$cause" ]; then
  echo "reverify: $cause — no-verdict run $run/$threshold" >&2
  if [ "$wrote" = 0 ]; then
    echo "reverify: the run counter is unwritable — failing NOW, it could never reach $threshold" >&2
    exit 4
  fi
  if [ "$run" -ge "$threshold" ]; then
    echo "reverify: $run no-verdict nights in a row — this job has verified nothing since; read the causes above (OOM? interrupt? dirty tree?)" >&2
    exit 4
  fi
fi
exit 0
