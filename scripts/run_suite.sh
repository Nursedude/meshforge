#!/bin/bash
# run_suite.sh — the ONE way to run the full suite on a box (2026-12-14).
#
#   scripts/run_suite.sh [--wait] [pytest args]   # default args: tests/ -q -p no:cacheprovider
#
# Launches a transient USER unit (mf-suite-<id>) and returns once it has
# started (or, with --wait, blocks and exits with the verdict). Results:
#   ~/.local/state/meshforge/suite/<id>/verdict   "<PASS|FAIL|UNKNOWN|VOID> <why>"
#   ~/.local/state/meshforge/suite/<id>/log       pytest's output
# Exit (--wait / --inner): 0 PASS, 1 FAIL, 2 UNKNOWN (incl. interrupted, or the
# tree could not be fingerprinted), 3 refused (a suite is already running),
# 5 VOID (the tree changed during the run).
#
# WHY (operator 12-14: "tmp needs to be fixed"). One session's suite runs broke
# flow four ways: /tmp — a 3 GB tmpfs, i.e. RAM — hit 99% (pytest keeps 3 run
# dirs by default, ~1.1 GB each; a SIGINT'd or OOM-killed run strands its dir
# because pytest cleans at atexit); two runs were VOIDED by mid-run tree edits
# noticed only by hand; one was OOM-killed under a 3G cap. So the launcher, not
# pytest, owns the run:
#   - a private 0700 TMPDIR per run, removed by the unit's ExecStopPost (fires
#     on success, failure, SIGINT, OOM kill, SIGKILL) and by the inner trap;
#   - one suite at a time: a run lock (flock) held for the run's life, the
#     launch serialized by a second lock, and a refusal while ANY full-suite
#     pytest of this repo runs outside the launcher (honest_status's own);
#   - the tree is fingerprinted at start and end — a change is VOID; a tree
#     git cannot read is UNKNOWN (never a silent PASS);
#   - the verdict comes from mf_pytest_checked (pytest's exit code flaps
#     here); an interrupted run is UNKNOWN, never FAIL or PASS.
# Stop a run with SIGINT: `systemctl --user kill -s INT mf-suite-<id>`.
#
# Seams (tests): MF_SUITE_STATE, MF_SUITE_TMP_BASE, MF_SUITE_TMP_DISK,
# MF_SUITE_TMP_NEED_MB, MF_REPO_ROOT,
# MF_SUITE_PROC (a fake /proc for the scan), MF_PYTEST_VERDICT_SH (default: the sibling pytest_verdict.sh), MF_PYTEST_PY
# (forwarded into the unit), MF_SUITE_MEMMAX, MF_SUITE_OTHER_SCAN (0 = skip the /proc
# scan; tests only — a real suite elsewhere on the box must not flip them).

set -uo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO_ROOT="${MF_REPO_ROOT:-$(cd "$HERE/.." && pwd)}"
STATE="${MF_SUITE_STATE:-${HOME}/.local/state/meshforge/suite}"
TMP_BASE="$(realpath -m "${MF_SUITE_TMP_BASE:-/tmp}")"
DEFAULT_ARGS=(tests/ -q -p no:cacheprovider)
ID_RE='^[A-Za-z0-9_-][A-Za-z0-9._-]*$'

# HEAD + the tracked diff + every untracked (not ignored) file's name and
# bytes. Fails (rc 1) when git cannot answer — the caller says UNKNOWN.
_fingerprint() {
    local r="$1" f
    f="$(mktemp)" || return 1
    if git -C "$r" rev-parse HEAD >"$f" 2>/dev/null \
        && git -C "$r" diff HEAD --binary >>"$f" 2>/dev/null \
        && (cd "$r" && git ls-files -o --exclude-standard -z | xargs -0 -r sha256sum --) >>"$f" 2>/dev/null; then
        sha256sum <"$f" | cut -d' ' -f1
        rm -f "$f"
        return 0
    fi
    rm -f "$f"
    return 1
}

# Any full-suite pytest of this repo running OUTSIDE the launcher (e.g.
# honest_status's own leg). Prints "<pid> <cmdline head>" per hit. Our own
# ancestors are skipped (a suite that runs this file's tests is not "other").
_other_suites() {
    local p c a=$$ ppid
    local -A mine=()
    while [[ -n "$a" && "$a" != 0 ]]; do
        mine[$a]=1
        ppid="$(sed 's/.*) //' "/proc/$a/stat" 2>/dev/null | awk '{print $2}')" || break
        [[ "$ppid" == "$a" ]] && break
        a="$ppid"
    done
    for p in "${MF_SUITE_PROC:-/proc}"/[0-9]*; do
        [[ -n "${mine[${p##*/}]:-}" ]] && continue
        # argv as NUL-separated FIELDS, never one flattened string: an
        # observer shell whose COMMAND TEXT mentions "pytest" and " tests "
        # is one argv field — the old substring match REFUSED honest_status's
        # suite on exactly that (12-14 10:51, hs exit 2). The parse lives in
        # _is_suite_argv. 2>/dev/null BEFORE the <: a pid that exits mid-scan
        # printed "No such file" ahead of it.
        local -a av=()
        mapfile -d '' -t av 2>/dev/null <"$p/cmdline" || continue
        [[ ${#av[@]} -gt 0 ]] || continue
        _is_suite_argv "$p" "${av[@]}" || continue
        echo "${p##*/} $(printf '%s ' "${av[@]}" | tr '\n' ' ' | cut -c1-120)"
    done
}

# "./tests/", "tests//", "/opt/x/./tests" -> "tests", "/opt/x/tests".
_norm_path() {
    local p="$1"
    while [[ "$p" == *//* ]]; do p="${p//\/\//\/}"; done
    while [[ "$p" == */./* ]]; do p="${p//\/.\//\/}"; done
    while [[ "$p" == ./* ]]; do p="${p#./}"; done
    p="${p%/}"; p="${p%/.}"
    [[ "$p" == . ]] && p=""
    printf '%s' "$p"
}

# A RELATIVE test path is relative to the process's cwd: one under another
# repo (MeshAnchor's suite) is not this repo's. An unreadable cwd counts as
# this repo — refusing is the safe side.
_cwd_is_repo() {
    local cwd
    cwd="$(readlink "$1/cwd" 2>/dev/null)" || return 0
    [[ -z "$cwd" || "$cwd" == "$REPO_ROOT" ]]
}

# 0 when argv is a FULL-SUITE pytest run of this repo. $1 = the /proc/<pid>
# dir, $2.. = argv. Real pytest only: argv[0] pytest/py.test(-3), or a python
# interpreter whose OWN options are skipped until `-m pytest` / `-mpytest` /
# a pytest script (a `-m pytest` pair inside any other program — `git commit
# -m pytest tests/` — is not pytest; `python -c …` never is). Then pytest's
# options are skipped WITH their values (`-k tests` is not a path); a full
# suite names the tests dir (normalized), or names no path at all
# (pyproject testpaths = ["tests"]). Fable review 12-14 (r1 of this fix).
_is_suite_argv() {
    local pdir="$1"; shift
    local -a a=("$@")
    local n=${#a[@]} i=1 hit=0 f norm paths=0
    case "${a[0]##*/}" in
        pytest|py.test|pytest-3|py.test-3) hit=1 ;;
        python|python3|python3.[0-9]*|python2*|pypy3)
            while (( i < n )); do
                case "${a[i]}" in
                    -m) [[ "${a[i+1]:-}" == pytest ]] && { hit=1; i=$((i + 2)); }; break ;;
                    -mpytest) hit=1; i=$((i + 1)); break ;;
                    -c|-) return 1 ;;
                    -X|-W|--check-hash-based-pycs) i=$((i + 2)) ;;
                    -*) i=$((i + 1)) ;;
                    *) case "${a[i]##*/}" in
                           pytest|py.test|pytest-3|py.test-3) hit=1; i=$((i + 1)) ;;
                       esac
                       break ;;
                esac
            done ;;
    esac
    [[ $hit -eq 1 ]] || return 1
    while (( i < n )); do
        f="${a[i]}"
        case "$f" in
            -k|-m|-p|-o|-c|-W|-n|-r|--ignore|--ignore-glob|--deselect|--rootdir|--basetemp|--confcutdir|--durations|--maxfail|--timeout|--junitxml|--log-file|--tb|--color|--import-mode|--cov|--cov-report)
                i=$((i + 2)); continue ;;
            -*) i=$((i + 1)); continue ;;
        esac
        paths=1
        norm="$(_norm_path "$f")"
        if [[ "$norm" == "$REPO_ROOT/tests" ]]; then return 0; fi
        if [[ "$norm" == tests ]] && _cwd_is_repo "$pdir"; then return 0; fi
        i=$((i + 1))
    done
    [[ $paths -eq 0 ]] && _cwd_is_repo "$pdir"
}

_verdict() { echo "$1" >"$out/verdict"; }

# This unit's cgroup OOM-kill counter (cgroup v2 memory.events). Empty when
# unreadable — then the OOM leg below is blind and says nothing.
# MF_SUITE_MEMEVENTS is the test seam.
_oom_kills() {
    local f="${MF_SUITE_MEMEVENTS:-/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup 2>/dev/null)/memory.events}"
    awk '$1=="oom_kill"{print $2}' "$f" 2>/dev/null
}

# THE one place that decides "this run was stopped from outside, so its
# outcome says nothing about the code" (Fable 12-14, rounds 1-3: the same
# defect kind three times — a collection error read "interrupted", an OOM kill
# read FAIL, then a segfault read UNKNOWN and a unit OOM read "interrupted").
# Prints the reason and returns 0 when stopped; returns 1 to let the
# classifier judge. Checked BEFORE any verdict is written, in this order:
#   1. the unit's oom_kill counter rose during the run — even if pytest went on
#      to print FAIL (a killed worker/subprocess), and even when systemd's
#      OOMPolicy=stop then SIGINTs the rest (which would read "interrupted");
#   2. a SIGINT/SIGTERM reached this script, or pytest printed KeyboardInterrupt
#      (NOT "Interrupted: N error during collection" — that is a real FAIL);
#   3. pytest died of an EXTERNAL signal: HUP 129, INT 130, KILL 137, TERM 143.
#      Crash signals (ABRT 134, BUS 135, FPE 136, SEGV 139) are the code under
#      test failing — they fall through to the classifier's FAIL.
_stopped_from_outside() {
    local oom1
    oom1="$(_oom_kills)"
    if [[ -n "$oom0" && -n "$oom1" && "$oom1" -gt "$oom0" ]]; then
        echo "OOM-killed under the unit's MemoryMax (oom_kill $oom0→$oom1; pytest exit ${MF_PYTEST_RC:-?})"
        return 0
    fi
    if [[ $interrupted -eq 1 ]] || grep -qE '^!+ KeyboardInterrupt' "$out/log" 2>/dev/null; then
        echo "interrupted (SIGINT/SIGTERM or RuntimeMaxSec)"
        return 0
    fi
    case "${MF_PYTEST_RC:-0}" in
        129|130|137|143)
            echo "pytest killed by signal $((MF_PYTEST_RC - 128)) from outside (oom_kill ${oom1:-unreadable})"
            return 0 ;;
    esac
    return 1
}

if [[ "${1:-}" == "--inner" ]]; then
    id="${2:-}"
    shift 2 || exit 2
    [[ "$id" =~ $ID_RE ]] || { echo "run_suite: bad run id '$id'" >&2; exit 2; }
    out="$STATE/$id"
    mkdir -p "$out" || exit 2
    exec 9>"$STATE/.run.lock"
    if ! flock -n 9; then
        _verdict "UNKNOWN refused — another suite holds $STATE/.run.lock"
        exit 3
    fi
    : >"$out/started"
    run_tmp="$TMP_BASE/mf-suite-$id"
    trap 'python3 -I "$HERE/lib/suite_tmp_clean.py" "$run_tmp" 2>>"$out/clean.err" || true' EXIT
    interrupted=0
    trap 'interrupted=1' INT TERM
    if ! mkdir -m 700 "$run_tmp" 2>/dev/null; then
        _verdict "UNKNOWN cannot create a FRESH $run_tmp (exists or no space)"
        exit 2
    fi
    export TMPDIR="$run_tmp"
    [[ $# -gt 0 ]] || set -- "${DEFAULT_ARGS[@]}"
    if ! fp0="$(_fingerprint "$REPO_ROOT")"; then
        _verdict "UNKNOWN git cannot fingerprint $REPO_ROOT — a mid-run edit would be invisible; not run"
        exit 2
    fi
    # The classifier is the HARNESS's (this script's sibling), never the tree
    # under test's: MF_REPO_ROOT may name a fake or old tree (honest_status's
    # own tests, a reviewer's worktree), and a tree without the classifier
    # must not decide how its own run is judged.
    export MF_PYTEST_VERDICT_SH="${MF_PYTEST_VERDICT_SH:-$HERE/pytest_verdict.sh}"
    # shellcheck source=lib/pytest_checked.sh
    . "$HERE/lib/pytest_checked.sh"
    cd "$REPO_ROOT" || exit 2
    oom0="$(_oom_kills)"
    MF_REPO_ROOT="$REPO_ROOT" mf_pytest_checked "$@"
    rc=$?
    mv -f "$MF_PYTEST_LOG" "$out/log" 2>/dev/null || true
    if why="$(_stopped_from_outside)"; then
        _verdict "UNKNOWN $why — not a verdict about the code"
        exit 2
    fi
    if ! fp1="$(_fingerprint "$REPO_ROOT")"; then
        _verdict "UNKNOWN git could not re-fingerprint $REPO_ROOT at the end — ${MF_PYTEST_VERDICT:-?} unconfirmed"
        exit 2
    fi
    if [[ "$fp0" != "$fp1" ]]; then
        _verdict "VOID the tree changed during the run — its ${MF_PYTEST_VERDICT:-?} is about no committable tree; re-run"
        exit 5
    fi
    _verdict "${MF_PYTEST_VERDICT:-UNKNOWN} ${MF_PYTEST_WHY:-}"
    exit "$rc"
fi

wait_for=false
if [[ "${1:-}" == "--wait" ]]; then
    wait_for=true
    shift
fi

# cron (calibration_reverify's 04:45 job) runs with no XDG_RUNTIME_DIR, and
# `systemctl --user` then cannot reach the user bus — measured 12-14: exit 1,
# i.e. every cron launch REFUSED. The user manager lives at /run/user/<uid>
# (lingering keeps it up), so default to it; an explicit value wins.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

mkdir -p "$STATE" || exit 2
exec 8>"$STATE/.launch.lock"
if ! flock -n 8; then
    echo "run_suite: REFUSED — another launch is in progress" >&2
    exit 3
fi
exec 9>"$STATE/.run.lock"
if ! flock -n 9; then
    echo "run_suite: REFUSED — a suite is running (holds $STATE/.run.lock)" >&2
    exit 3
fi
flock -u 9
exec 9>&-
if ! active="$(systemctl --user list-units --type=service --no-legend \
        --state=active,activating,deactivating 'mf-suite-*' 2>&1)"; then
    echo "run_suite: REFUSED — cannot list user units (systemctl: ${active:0:200})" >&2
    exit 3
fi
if [[ -n "$active" ]]; then
    echo "run_suite: REFUSED — a suite unit is running (one at a time on a Pi):" >&2
    echo "$active" >&2
    exit 3
fi
others=""
[[ "${MF_SUITE_OTHER_SCAN:-1}" == 0 ]] || others="$(_other_suites)"
if [[ -n "$others" ]]; then
    echo "run_suite: REFUSED — a full-suite pytest of this repo is already running outside the launcher:" >&2
    echo "$others" >&2
    exit 3
fi

# Room for the whole run, measured BEFORE it starts (2026-12-24: /tmp filled at
# 94 % of the suite, 559 false failures; tmpfs is RAM, on a Pi that is a box
# down). A run writes ~1.1 GB. Too little, or not measurable: use the disk,
# slower and safe. /var/tmp, never under $HOME: three isolation tests refuse a
# temp dir inside the operator's home. No room there either: refuse.
_free_mb() { df -Pm -- "$1" 2>/dev/null | awk 'NR==2 && $4 ~ /^[0-9]+$/ {print $4}'; }
need="${MF_SUITE_TMP_NEED_MB:-1500}"
free="$(_free_mb "$TMP_BASE")"
if [[ -z "$free" || "$free" -lt "$need" ]]; then
    disk="$(realpath -m "${MF_SUITE_TMP_DISK:-/var/tmp}")"
    dfree="$(_free_mb "$disk")"
    if [[ -z "$dfree" || "$dfree" -lt "$need" ]]; then
        echo "run_suite: REFUSED — not enough temp space: $TMP_BASE ${free:-unreadable} MB free, $disk ${dfree:-unreadable} MB, a run needs $need" >&2
        exit 3
    fi
    echo "run_suite: $TMP_BASE has ${free:-unreadable} MB free, a run needs $need — temp files go to $disk (slower)" >&2
    TMP_BASE="$disk"
fi

id="$(date +%Y%m%d-%H%M%S)-$$"
py="$(command -v python3)"
args=(--user --collect --unit="mf-suite-$id"
      -p KillSignal=SIGINT
      -p "MemoryMax=${MF_SUITE_MEMMAX:-4G}"
      -p RuntimeMaxSec=4800
      -p "ExecStopPost=$py -I $HERE/lib/suite_tmp_clean.py $TMP_BASE/mf-suite-$id"
      --working-directory="$REPO_ROOT"
      -E "SSH_AUTH_SOCK=${SSH_AUTH_SOCK:-}"
      -E "MF_SUITE_STATE=$STATE"
      -E "MF_SUITE_TMP_BASE=$TMP_BASE")
[[ -n "${MF_REPO_ROOT:-}" ]] && args+=(-E "MF_REPO_ROOT=$MF_REPO_ROOT")
# The interpreter that runs pytest (honest_status passes the consumer-of-record
# venv python). The unit does not inherit the caller's env — forward it.
# Resolved HERE, on the caller's PATH: the unit resolves a bare name on the
# user manager's PATH, which need not match (one interpreter, not two).
if [[ -n "${MF_PYTEST_PY:-}" ]]; then
    if ! py_abs="$(command -v -- "$MF_PYTEST_PY")" || [[ "$py_abs" != /* ]]; then
        echo "run_suite: REFUSED — MF_PYTEST_PY '$MF_PYTEST_PY' does not resolve to an executable" >&2
        exit 3
    fi
    args+=(-E "MF_PYTEST_PY=$py_abs")
fi
$wait_for && args+=(--wait --quiet)

# A signal to THIS launcher stops the RUN, not just the wait (Fable review
# 12-14, reproduced): `systemd-run --wait` exits on Ctrl-C but the unit keeps
# running up to RuntimeMaxSec, and every later launch is REFUSED until it
# ends. systemd-run runs in the background + `wait` so a TERM to this pid
# alone (honest_status's trap sends one) is handled now, not after the suite.
# HUP too: an ssh drop mid-run must not orphan the unit (review 12-14).
_on_signal() {
    local how
    [[ -n "${sd_pid:-}" ]] && kill "$sd_pid" 2>/dev/null
    if systemctl --user kill -s INT "mf-suite-$id.service" >/dev/null 2>&1; then
        how="SIGINT sent to mf-suite-$id"
    else
        # Not checked = not claimed: the unit may not have registered yet,
        # or may be running on. Say so, with the command that settles it.
        how="SIGINT to mf-suite-$id NOT confirmed — check: systemctl --user status mf-suite-$id"
    fi
    echo "run_suite: interrupted — $how" >&2
    $wait_for && echo "UNKNOWN interrupted — the launcher was signalled; $how"
    exit 2
}
trap _on_signal INT TERM HUP
systemd-run "${args[@]}" /bin/bash "$HERE/run_suite.sh" --inner "$id" "$@" &
sd_pid=$!
wait "$sd_pid"
launch_rc=$?
trap - INT TERM HUP
if [[ $launch_rc -ne 0 && ! -f "$STATE/$id/verdict" ]]; then
    # "no run" only when systemd says so: a killed systemd-run can leave the
    # unit running (review 12-14).
    st="$(systemctl --user show -p ActiveState --value "mf-suite-$id.service" 2>/dev/null)"
    case "$st" in
        inactive|failed) echo "run_suite: systemd-run failed (rc $launch_rc) — no run (unit $st)" >&2 ;;
        "") echo "run_suite: systemd-run failed (rc $launch_rc); unit state UNOBSERVABLE — NOT confirmed stopped; check: systemctl --user status mf-suite-$id" >&2 ;;
        *) echo "run_suite: systemd-run failed (rc $launch_rc) but mf-suite-$id is $st — NOT stopped; check: systemctl --user status mf-suite-$id" >&2 ;;
    esac
    $wait_for && echo "UNKNOWN systemd-run failed (rc $launch_rc)"
    exit 2
fi
echo "run_suite: id=$id  verdict: $STATE/$id/verdict  log: $STATE/$id/log" >&2
if ! $wait_for; then
    # hold the launch lock until the run owns its run lock (no launch race)
    for _ in $(seq 1 60); do
        [[ -e "$STATE/$id/started" ]] && exit 0
        timeout 1 tail -f /dev/null
    done
    echo "run_suite: the unit did not start within 60 s — check: systemctl --user status mf-suite-$id" >&2
    exit 2
fi
v="$(cat "$STATE/$id/verdict" 2>/dev/null)" || v="UNKNOWN no verdict file (unit died before writing it; rc $launch_rc)"
echo "$v"
case "$v" in
    PASS*) exit 0 ;;
    FAIL*) exit 1 ;;
    VOID*) exit 5 ;;
    *) exit 2 ;;
esac
