#!/usr/bin/env bash
# pytest_tmp_prune.sh — keep pytest's temp tree bounded, because /tmp is RAM.
# Also prunes idle Claude Code session scratch under /tmp/claude-<uid> (2026-10-13)
# and idle mf-*/ma-* scratch in ~/.cache (2026-12-13) and /var/tmp (2026-12-25).
#
# WHY (2026-07-28, measured on the manager box): /tmp is a tmpfs on every
# fleet Pi, so pytest's per-test temp tree is unreclaimable RAM, not disk. A
# green full-suite run leaves ~5,272 entries (~79 MB of shmem), and run dirs
# accumulated to 37 over two days — 3.0 GB, which drove user.slice to 91% of
# its 8 GB cap and tripped memory_cap_engaged. On moc3 (905 MB total) ONE
# retained run is ~9% of the box's memory.
#
# Why not fix it in pytest's own config: setting tmp_path_retention_policy to
# "failed" cuts a run to 64 KB, but pytest truncates temp dir names to 30
# chars, so same-named tests in different classes collide
# (test_debounce_first_tick_silen0) and deleting a passing test's dir frees
# the number for reuse — 4 tests then read a previous test's state file and
# failed. Measured, then reverted. A flaky suite is strictly worse than 79 MB.
#
# Why not rely on pytest's own retention: it works when observed, but is
# unexplained over the window where 37 dirs survived, and it runs at atexit —
# and this interpreter's shutdown is demonstrably unreliable here (see
# .claude/research/pytest_exit_status_flap_2026_07_28.md). This prune does not
# depend on knowing the answer.
#
# SAFETY: never touches a run dir that a LIVE pytest may own. A fresh .lock
# alone is NOT the guard — pytest's atexit often fails to remove it here, so
# fresh locks are routinely stranded. A fresh lock is judged by its OWNER: kept
# while its pid (pytest writes it into .lock) is alive; while a pytest runs or
# liveness is unobservable, kept unless that pid is PROVABLY dead; with no
# pytest running, pruned unless that pid is alive (2026-11-20, see below).
#
# Usage (crontab idiom — the script emits its own verdict; the `||` guard
# catches ONLY the case where the script dies before it can speak. The script
# exits 0 whenever it recorded a verdict — including a spoken FAIL — because a
# nonzero exit here would make the guard overwrite the informative verdict
# with a false "wrapper_crashed" as the newest line; 2026-07-28 review):
#   40 */6 * * * /opt/meshforge/scripts/pytest_tmp_prune.sh >/dev/null 2>&1 \
#     || /opt/meshforge/scripts/cron_verdict.sh pytest_tmp_prune FAIL wrapper_crashed
set -u

KEEP="${PYTEST_TMP_KEEP:-3}"

# The lock window is pytest's LOCK_TIMEOUT (60*60*24*3 = 3 days). The FIRST
# version hardcoded 10800 ("3h") — off by 24x from the real constant, so the
# pruner deleted trees of runs pytest still considered live. The SECOND
# version over-corrected: it spawned python3 + imported _pytest on every cron
# run on every box to re-derive a value that changes ~never — and asked bare
# python3, not the venv consumer-of-record, so the derivation itself could
# diverge on a box with a different system pytest (2026-07-28 review). ONE
# pinned constant, guarded by the drift pin in tests/test_pytest_tmp_prune.sh
# which asks pytest itself: if upstream changes LOCK_TIMEOUT the suite fails
# loudly instead of the pruner silently going unsafe again.
LOCK_PINNED_S=259200                               # pytest LOCK_TIMEOUT (3 days)
LOCK_MAX_AGE_S="${PYTEST_TMP_LOCK_AGE_S:-$LOCK_PINNED_S}"
CONCERN_MB="${PYTEST_TMP_CONCERN_MB:-1024}"        # freed >= this => say so out loud
BASE="${PYTEST_TMP_BASE:-${TMPDIR:-/tmp}/pytest-of-$(id -un)}"
VERDICT="${CRON_VERDICT_BIN:-$(dirname "$0")/cron_verdict.sh}"

SPOKE=0    # 1 once a cron_verdict line was actually recorded — the exit-code
           # contract above keys on this, not on the verdict's status
say() {  # $1 = status, $2 = message
  if [ -x "$VERDICT" ]; then
    "$VERDICT" pytest_tmp_prune "$1" "$2" >/dev/null 2>&1 && SPOKE=1
  fi
  echo "pytest_tmp_prune: $1 — $2"
}

# A failed rm must say WHICH dir and WHY, not only a count (2026-10-18: a
# reviewer's sudo drill left root-owned dirs in its scratchpad; the verdict
# said only "1 could NOT be removed"). rm -rf fails when a dir it must empty is
# not writable/readable/searchable, so the first such dir left behind IS the blocker.
STUCK=""   # first blocker seen this run, with its cure
_note_stuck() {  # $1 = the dir rm -rf failed on
  [ -n "$STUCK" ] && return
  local b owner p
  # A read-only PARENT blocks the final unlink, whatever is inside (12-13).
  p="$(dirname -- "$1")"
  if [ ! -w "$p" ]; then
    owner="$(stat -c %U "$p" 2>/dev/null || echo '?')"
    if [ "$owner" = "$(id -un)" ]; then
      STUCK="$p (parent not writable, owner $owner, mode $(stat -c %A "$p" 2>/dev/null)) — clear: chmod u+w '$p'"
    else
      STUCK="$p (parent not writable, owner $owner, mode $(stat -c %A "$p" 2>/dev/null)) — clear: sudo rm -rf '$1'"
    fi
    return
  fi
  # Writable is not enough: rm must also list (r) and enter (x) a dir, so a
  # 000/111/300 dir blocks too (review F4).
  b="$(find "$1" -type d \( ! -writable -o ! -readable -o ! -executable \) -print -quit 2>/dev/null)"
  if [ -z "$b" ]; then STUCK="$1 (no non-writable dir found — re-run rm by hand to see the error)"; return; fi
  owner="$(stat -c %U "$b" 2>/dev/null || echo '?')"
  if [ "$owner" = "$(id -un)" ]; then
    STUCK="$b (owner $owner, mode $(stat -c %A "$b" 2>/dev/null)) — clear: chmod -R u+rwx '$1' && rm -rf '$1'"
  else
    STUCK="$b (owner $owner, mode $(stat -c %A "$b" 2>/dev/null)) — clear: sudo rm -rf '$1'"
  fi
}
# Refuse BEFORE rm when the entry's parent is read-only (Fable r1 nit 2,
# 12-13): rm -rf would empty the entry and then fail to unlink it, leaving a
# husk — a fresh-ctime scratch husk read OK for 72 h, an emptied copy stopped
# being repo-shaped and read OK forever. Left whole, it FAILs every run.
_parent_blocks() {  # $1 = an entry about to be removed; 0 = refused + counted
  [ -w "$(dirname -- "$1")" ] && return 1
  c_failed=$((c_failed + 1)); _note_stuck "$1"; return 0
}

# ── Claude session scratch (2026-10-13) ─────────────────────────────────
# Each Claude Code session gets /tmp/claude-<uid>/<project>/<session-uuid>/
# and nothing ever removes it. Measured on the manager: 49 session dirs, 642 MB
# of tmpfs, while user.slice paged memory_cap_engaged. A dir goes only when
# NOTHING inside changed for CLAUDE_IDLE_DAYS (a live session writes there) and
# only when its name is a session UUID — the shared pycache tree beside them
# (PYTHONPYCACHEPREFIX) is not a session and is left alone. Fixed default path,
# not $TMPDIR: inside a session TMPDIR can point INTO this tree.
CLAUDE_BASE="${CLAUDE_TMP_BASE:-/tmp/claude-$(id -u)}"
c_total=0; c_pruned=0; c_failed=0; c_freed_kb=0
c_unknown=0; c_unknown_kb=0   # dirs under the base matching no session layout
# ONE reader for every number this script takes from outside (Fable r3
# 2026-12-01: the window check let 99999999999999999999 overflow into pruning a
# fresh copy, read 010 as octal 8, and crashed on 08; 2026-12-12: the claude
# legs read their clock/windows raw — CLAUDE_TMP_NOW_S=abc evaluated to 0 and
# made every live session idle). Digits only, bounded length, always base 10.
# Prints the value; returns 1 for anything else.
_uint() {  # $1 = value, $2 = max digits
  case "$1" in ''|*[!0-9]*) return 1 ;; esac
  [ "${#1}" -le "$2" ] || return 1
  printf '%d' "$((10#$1))"
}
_san() { printf '%s' "${1//[^0-9A-Za-z.+-]/?}"; }   # an env value, safe to print
c_skip=""
CLAUDE_IDLE_DAYS="$(_uint "${CLAUDE_TMP_IDLE_DAYS:-2}" 4)" \
  || c_skip="bad CLAUDE_TMP_IDLE_DAYS '$(_san "${CLAUDE_TMP_IDLE_DAYS:-}")'"

# Working dirs of this user's live processes (Fable r2 N1): a soak or server
# started from a copy keeps its cwd there and lazy-imports from it long after
# its last write — ctime cannot see it. Read once, and only when a copy is
# actually about to go. /proc cwd links are PHYSICAL paths; the base is made
# physical too (Fable r3 I1: a symlinked or trailing-slash base never
# matched). No /proc = unobservable = every copy counts as in use (kept).
# (Defined here, before the session leg, so tree exports use it too —
# review 2026-12-12; it was below, reachable only by the cache leg.)
_live_state=unread; _live_cwds=()
_in_use() {  # $1 = dir (physical); 0 = in use, or unobservable
  local c t
  if [ "$_live_state" = unread ]; then
    if [ -d /proc/self ]; then
      _live_state=ok
      for c in /proc/[0-9]*/cwd; do
        t="$(readlink -- "$c" 2>/dev/null)" && [ -n "$t" ] && _live_cwds+=("$t")
      done
      # this process's own cwd is always readable when /proc is observable:
      # reading NONE is blindness, not "nothing in use" (Fable r4 N1)
      [ "${#_live_cwds[@]}" -gt 0 ] || _live_state=blind
    else
      _live_state=blind
    fi
  fi
  [ "$_live_state" = ok ] || return 0
  for c in "${_live_cwds[@]+"${_live_cwds[@]}"}"; do
    case "$c" in "$1"|"$1"/*) return 0 ;; esac
  done
  return 1
}

# ── tree EXPORTS inside a LIVE session (2026-11-16) ─────────────────────
# A live session is kept whole (any fresh file), so full repo copies made for
# reviews / mutant runs / replays (~60 MB each) piled up INSIDE sessions younger
# than the idle window: ~1.6 GB of tmpfs on the manager, user.slice 8.51/8.59 GB,
# operator paged. An EXPORT is an immediate scratchpad child holding a repo tree
# (a src/launcher_tui dir within 3 levels); it goes when nothing inside changed
# for CLAUDE_TMP_EXPORT_IDLE_H. Everything else in a live session — drafts,
# notes, drills, logs — is never touched (not regenerable). Unobservable = keep.
# Since the s/<id> layout armed this leg on REAL scratchpads (2026-12-12
# review), it takes the cache leg's rules: only a BARE copy goes — a tree with
# .git ANYWHERE (a clone, or a worktree's .git file: unpushed commits) is
# refused and counted; a copy some live process has as its cwd is kept.
CLAUDE_EXPORT_IDLE_H="$(_uint "${CLAUDE_TMP_EXPORT_IDLE_H:-24}" 6)" \
  || c_skip="${c_skip:-bad CLAUDE_TMP_EXPORT_IDLE_H '$(_san "${CLAUDE_TMP_EXPORT_IDLE_H:-}")'}"
e_pruned=0; e_freed_kb=0; e_refused=0; e_live=0
# "Now" for the session + export legs; a TEST seam (ctime cannot be backdated,
# so the suite shifts now forward instead of aging files). Through _uint: a
# garbage clock SKIPS both legs, never reads as 0 (= everything idle).
CLAUDE_NOW_S="$(_uint "${CLAUDE_TMP_NOW_S:-$(date +%s)}" 12)" \
  || c_skip="${c_skip:-unreadable clock '$(_san "${CLAUDE_TMP_NOW_S:-date}")'}"
# Recent by mtime = inside (now - window, now + 60 s]. A FUTURE mtime is not
# evidence of a live session (Fable r2 12-12: forged-clock test fixtures dated
# 2027/2028 kept a 430 MB idle session "live" forever while the verdict said
# OK); 60 s is clock skew, not a forgery. $1 dir, $2 window min, $3.. find args.
_recent_m() {
  local d="$1" w="$2"; shift 2
  find "$d" "$@" -newermt "@$((CLAUDE_NOW_S - w * 60))" \
       ! -newermt "@$((CLAUDE_NOW_S + 60))" -print -quit 2>/dev/null
}
# rm of a child bumps its PARENT dir's mtime; the session leg reads dir mtimes,
# so a pruned export made the pruner look like a live session (~1 more day of
# tmpfs; 2026-12-12 Fable r3 — the 2026-11-03 class). Put the parent's mtime
# back. Only a dir mtime moves: a live writer's own files keep theirs.
_keep_mtime_read() { stat -c %Y -- "$1" 2>/dev/null; }
_keep_mtime_put() {  # $1 dir, $2 mtime read before the rm ("" = unread: leave it)
  [ -n "$2" ] && [ -d "$1" ] && [ ! -L "$1" ] && touch -m -d "@$2" -- "$1" 2>/dev/null
  return 0
}
_prune_exports() {  # $1 = a LIVE session dir
  local x kb recent g phys m root roots w p pm sm
  w=$((CLAUDE_EXPORT_IDLE_H * 60))
  # a symlinked scratchpad would walk OUTSIDE the session (Fable r2 N7)
  [ -L "$1/scratchpad" ] && return 0
  for x in "$1"/scratchpad/*/; do
    x="${x%/}"
    [ -d "$x" ] && [ ! -L "$x" ] || continue
    [ -n "$(find "$x" -maxdepth 3 -type d -path '*/src/launcher_tui' -print -quit 2>/dev/null)" ] || continue
    recent="$(_recent_m "$x" "$w")" || continue
    [ -n "$recent" ] && continue
    # ...and by CTIME: a copy made minutes ago from an OLD tree (cp -a, rsync
    # -a, git archive <old-sha>) carries old mtimes but a fresh ctime, which a
    # copy cannot backdate (Fable r2 12-12 — the cache leg's rule since r1)
    recent="$(find "$x" -newerct "@$((CLAUDE_NOW_S - w * 60))" -print -quit 2>/dev/null)" || continue
    [ -n "$recent" ] && continue
    g="$(find "$x" -name .git -print -quit 2>/dev/null)" || continue   # unobservable = keep
    if [ -n "$g" ]; then e_refused=$((e_refused + 1)); continue; fi
    phys="$(realpath -e -- "$x" 2>/dev/null)" || continue
    if _in_use "$phys"; then e_live=$((e_live + 1)); continue; fi
    # Only the TREE goes (the parent of each src/launcher_tui), never its
    # siblings — a review wrapper's notes / diffs / logs beside the tree are
    # not regenerable (Fable r2 12-12). A tree root ABOVE the child (a bare
    # src/ dropped straight into the scratchpad) is never deleted.
    roots=()
    while IFS= read -r m; do
      root="$(dirname "$(dirname "$m")")"
      case "$root" in "$x"|"$x"/*) roots+=("$root") ;; esac
    done < <(find "$x" -maxdepth 3 -type d -path '*/src/launcher_tui' 2>/dev/null)
    # -maxdepth 3 KEPT (2026-12-12 slice 2): unlimited depth (I1) let a newline
    # in a nested dir name truncate a root onto an ANCESTOR inside x and delete
    # notes beside the tree (Fable F1). Redo with NUL-delimited reads.
    [ "${#roots[@]}" -gt 0 ] || continue
    sm="$(_keep_mtime_read "$1/scratchpad")"
    for root in "${roots[@]}"; do
      [ -d "$root" ] || continue   # nested inside a root already gone
      # A dir rm cannot empty is checked BEFORE any rm (the cache leg's rule,
      # Fable r2 12-01): a partial rm strips src/launcher_tui, the remnant
      # stops being repo-shaped and every later run said OK over it (Fable r3
      # 12-12). Refused whole — it FAILs every run until cleared. An EMPTY
      # read-only dir does not block rm, so it does not count.
      if [ -n "$(find "$root" -type d \( ! -readable -o ! -executable -o \( ! -writable ! -empty \) \) -print -quit 2>/dev/null)" ]; then
        c_failed=$((c_failed + 1)); _note_stuck "$root"; continue
      fi
      p="$(dirname "$root")"; pm="$(_keep_mtime_read "$p")"
      kb=$(du -sk "$root" 2>/dev/null | cut -f1)
      if rm -rf "$root" 2>/dev/null; then
        e_pruned=$((e_pruned + 1)); e_freed_kb=$((e_freed_kb + ${kb:-0}))
      else
        c_failed=$((c_failed + 1)); _note_stuck "$root"
      fi
      _keep_mtime_put "$p" "$pm"
    done
    rmdir "$x" 2>/dev/null || true   # only when nothing else was beside the tree
    _keep_mtime_put "$1/scratchpad" "$sm"
  done
}
if [ -z "$c_skip" ] && [ -d "$CLAUDE_BASE" ]; then
  for d in "$CLAUDE_BASE"/*/*/; do
    d="${d%/}"
    # A session dir is <project>/<uuid> (the original layout, still used for
    # task output) OR s/<numeric-id> (the CURRENT scratch layout, 2026-12-12:
    # the UUID-only test skipped every one — both legs blind while tmpfs hit
    # 86% and the verdict said "OK — pruned 0"). Anything else is not ours.
    # a symlinked session dir or s/ parent would walk OUTSIDE the base and
    # prune its target (2026-12-12 review): never followed, never judged
    [ -L "$d" ] || [ -L "$(dirname "$d")" ] && continue
    _bn="$(basename "$d")"
    if [[ "$_bn" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then :
    elif [[ "$(basename "$(dirname "$d")")" == s && "$_bn" =~ ^[0-9]{6,20}$ ]]; then :
    else
      # Not judged, but COUNTED with its size (2026-12-12: a new layout was
      # skipped silently while tmpfs hit 86%). A steady small number is
      # Claude Code's own non-session dirs; a growing one is a layout to learn.
      c_unknown=$((c_unknown + 1))
      kb=$(du -sk -- "$d" 2>/dev/null | cut -f1)
      case "$kb" in ''|*[!0-9]*) ;; *) c_unknown_kb=$((c_unknown_kb + kb)) ;; esac
      continue
    fi
    c_total=$((c_total + 1))
    # Any entry modified inside the window = in use. find erroring (unreadable)
    # prints nothing, so guard on its exit too: unobservable is kept, not pruned.
    # A tree holding a BLOCKER (a dir rm cannot empty) is judged on non-dir
    # entries only (2026-11-03): our own failed rm deletes what it can, which
    # bumps the parents' mtimes, so dir mtimes there read the PRUNER as a live
    # session — the next run skipped it and said OK, then FAILed 2 days later.
    # Without a blocker, dir mtimes still count (a fresh empty session is live).
    notdir=()
    if [ -n "$(find "$d" -type d \( ! -writable -o ! -readable -o ! -executable \) -print -quit 2>/dev/null)" ]; then
      notdir=(! -type d)
    fi
    recent="$(_recent_m "$d" $((CLAUDE_IDLE_DAYS * 1440)) "${notdir[@]}")" || continue
    if [ -n "$recent" ]; then _prune_exports "$d"; continue; fi   # live: only its stale exports go
    # a session some live process has as its cwd is live, writes or not
    # (Fable r2 N4); unobservable /proc = kept
    _phys_d="$(realpath -e -- "$d" 2>/dev/null)" || continue
    if _in_use "$_phys_d"; then _prune_exports "$d"; continue; fi
    kb=$(du -sk "$d" 2>/dev/null | cut -f1)
    if rm -rf "$d" 2>/dev/null; then
      c_pruned=$((c_pruned + 1)); c_freed_kb=$((c_freed_kb + ${kb:-0}))
    else
      c_failed=$((c_failed + 1)); _note_stuck "$d"
    fi
  done
fi

# ── bare repo copies in ~/.cache (2026-12-01) ───────────────────────────
# After /tmp crashed the manager (2026-11-29) review + mutant copies moved to
# ~/.cache — off tmpfs, onto DISK that only grew: 9 GB measured, root fs 72%.
# Operator: "maintainable and not a manual rm". DISK, not RAM — so the freed
# MB stay out of the tmpfs CONCERN threshold below.
#
# Only a BARE copy goes: a direct child of the cache root (or of a CONTAINER,
# meshforge-review/, judged child by child) that IS a repo tree
# (src/launcher_tui directly inside it) with NO .git anywhere in it. A wrapper
# (notes beside a nested copy), a git worktree, a git-init'd or cloned tree
# (unpushed work is indistinguishable from scratch) is REFUSED — and counted,
# so what is left stays visible in the verdict instead of silently growing.
#
# Idle = no entry's CTIME newer than the cutoff. ctime, not mtime (Fable r1):
# `git archive --prefix` / `cp -a` / tar stamp every entry — the top dir too —
# with the COMMIT's date, so a copy made a minute ago read as days idle; ctime
# is set by the kernel at creation and cannot be back-dated that way. A
# FUTURE ctime (the clock stepped back) reads as fresh = keep, the safe side.
# find failing anywhere inside (unreadable dir) = unobservable = keep + count.
# A copy a live process has as its cwd is kept (counted "in use").
# Residuals, stated: a note written INTO a bare copy goes with it after the
# window — a review copy is regenerable; its findings travel in the report.
# "In use" is cwd only: a process launched by absolute path from elsewhere,
# or one owned by ANOTHER user (a sudo soak; its cwd is unreadable to us),
# is invisible — it needs 72 h with no write anywhere in the copy. Non-git
# work (.hg, loose notes) in a bare copy is treated as regenerable. A bind
# mount of a copy elsewhere hides its users (nothing here bind-mounts). A
# clock stepped FORWARD > the window after a copy was made (RTC-less Pi
# booting stale, then NTP) makes a minutes-old copy read idle — only the cwd
# check protects it then (honest_failure_modes #6; small, regenerable).
CACHE_EXPORT_BASE="${CACHE_EXPORT_BASE:-${HOME:+$HOME/.cache}}"
CACHE_EXPORT_IDLE_H="${CACHE_EXPORT_IDLE_H:-72}"
CACHE_CONTAINERS="meshforge-review"
k_pruned=0; k_freed_kb=0; k_refused=0; k_refused_kb=0; k_unobs=0; k_live=0
# Numbers from outside go through _uint (defined above the claude legs).
_kb() {  # $1 = dir; prints its size in KB as digits only (a newline in a name cannot leak in)
  local v
  v="$(du -sk -- "$1" 2>/dev/null | head -n 1 | cut -f1)"
  case "$v" in ''|*[!0-9]*) echo 0 ;; *) echo "$v" ;; esac
}
_prune_cache_copy() {  # $1 = a candidate dir
  local x="$1" recent g kb
  [ -d "$x" ] && [ ! -L "$x" ] || return 0
  # A newline in the path is never judged (Fable r5 I1): $(…) strips trailing
  # newlines from the /proc cwd it is compared with, so such a copy could be
  # in use and look free. No copy we make is named so; kept and counted.
  case "$x" in *$'\n'*) k_unobs=$((k_unobs + 1)); return 0 ;; esac
  # an unreadable root cannot be shape-tested: not provably ours, left alone.
  [ -r "$x" ] && [ -x "$x" ] || return 0
  # an unreadable src/ inside a tree that IS this repo (its own pruner is
  # there) is kept and SAID (Fable r2 N4); pip's src/ etc. stay silent (r3)
  if [ -d "$x/src" ] && { [ ! -r "$x/src" ] || [ ! -x "$x/src" ]; }; then
    [ -f "$x/scripts/pytest_tmp_prune.sh" ] && k_unobs=$((k_unobs + 1))
    return 0
  fi
  # not repo-shaped at all (browser, pip, toolchain caches): not ours, not counted
  [ -n "$(find "$x" -maxdepth 3 -type d -path '*/src/launcher_tui' -print -quit 2>/dev/null)" ] || return 0
  g="$(find "$x" -name .git -print -quit 2>/dev/null)" || { k_unobs=$((k_unobs + 1)); return 0; }
  if [ ! -d "$x/src/launcher_tui" ] || [ -L "$x/src" ] || [ -L "$x/src/launcher_tui" ] || [ -n "$g" ]; then
    k_refused=$((k_refused + 1)); k_refused_kb=$((k_refused_kb + $(_kb "$x"))); return 0
  fi
  recent="$(find "$x" -newerct "@$_cache_cutoff" -print -quit 2>/dev/null)" \
    || { k_unobs=$((k_unobs + 1)); return 0; }
  [ -n "$recent" ] && return 0
  if _in_use "$x"; then k_live=$((k_live + 1)); return 0; fi
  _parent_blocks "$x" && return 0                 # read-only parent: no husk (12-13)
  # A dir rm cannot empty is checked BEFORE any rm (Fable r2 I1): a partial rm
  # strips src/launcher_tui, the remnant stops being repo-shaped and every
  # later run said OK over it. Refuse whole — it FAILs every run until cleared.
  # An EMPTY read-only dir does not block rm (r3 N-b), so it does not count.
  if [ -n "$(find "$x" -type d \( ! -readable -o ! -executable -o \( ! -writable ! -empty \) \) -print -quit 2>/dev/null)" ]; then
    c_failed=$((c_failed + 1)); _note_stuck "$x"; return 0
  fi
  kb=$(_kb "$x")
  if rm -rf -- "$x" 2>/dev/null; then
    k_pruned=$((k_pruned + 1)); k_freed_kb=$((k_freed_kb + kb))
  else
    c_failed=$((c_failed + 1)); _note_stuck "$x"
  fi
}
# ── review scratch: the reserved mf-*/ma-* prefix (2026-12-13) ─────────
# Operator 12-13: "I need better house cleaning with tmp files". Review and
# plant dirs (notes, script copies, fixtures) are not a bare repo tree, so the
# leg above never judged them — 49 dirs / 1.77 GB sat in ~/.cache, removable
# only by hand (Claude's rm -rf is denied). The PREFIX is the contract: what a
# session parks on disk goes under ~/.cache/mf-<arc> or ma-<arc>, nothing else
# is ever named so, and such an entry is judged HERE only (never twice).
# Same window as the copies (one knob, CACHE_EXPORT_IDLE_H), by CTIME. Kept:
# .git inside, except in a pytest test dir (unpushed work — counted), a process cwd inside (counted),
# a newline name, a symlink (never followed). A dir another user owns that rm
# cannot empty is refused BEFORE any rm and FAILs every run (chmod would bump
# ctime and hide it); our OWN read-only dirs (test fixtures) are made writable
# right before the rm. Residual: an unreadable dir of our own makes the entry
# unobservable — kept and counted, never guessed idle.
s_pruned=0; s_freed_kb=0; s_git=0; s_git_kb=0; s_unobs=0; s_live=0; s_skip=0
_is_scratch() { case "$(basename -- "$1")" in mf-?*|ma-?*) return 0 ;; esac; return 1; }
# The first .git that could hold unpushed work. A repo inside a test dir PYTEST
# made is a fixture, not work (2026-12-25: one kept a whole --basetemp tree
# forever). The name test_<x><n> alone is no proof (review r1: it deleted a
# clone in test_fix2/); pytest also leaves a symlink test_<x>current beside it.
# Returns nonzero when find could not see everything (unobservable = keep).
_work_git() {  # $1 = scratch dir
  local g d base stem rc
  { while IFS= read -r -d '' g; do
      [ "$g" = rc ] && { IFS= read -r -d '' rc; break; }
      d="$(dirname -- "$g")"; stem=""
      while [ "${#d}" -gt "${#1}" ]; do
        base="${d##*/}"
        if [[ "$base" =~ ^(test_.*[^0-9])[0-9]+$ ]] \
           && [ -L "${d%/*}/${BASH_REMATCH[1]}current" ]; then stem=pytest; break; fi
        d="${d%/*}"
      done
      [ -n "$stem" ] || { printf '%s' "$g"; return 0; }
    done; return "${rc:-1}"
  } < <(find "$1" -name .git -prune -print0 2>/dev/null; printf 'rc\0%s\0' "$?")
}
_prune_scratch() {  # $1 = a direct child of a scratch base named mf-*/ma-*
  local x="$1" g recent kb
  [ -L "$x" ] && { s_skip=$((s_skip + 1)); return 0; }   # never followed, but COUNTED (12-13 nit 3)
  case "$x" in *$'\n'*) s_unobs=$((s_unobs + 1)); return 0 ;; esac
  if [ -f "$x" ]; then
    recent="$(find "$x" -maxdepth 0 -newerct "@$_cache_cutoff" -print 2>/dev/null)" \
      || { s_unobs=$((s_unobs + 1)); return 0; }
    [ -n "$recent" ] && return 0
    kb=$(_kb "$x")
    if rm -f -- "$x" 2>/dev/null; then s_pruned=$((s_pruned + 1)); s_freed_kb=$((s_freed_kb + kb))
    else c_failed=$((c_failed + 1)); _note_stuck "$x"; fi
    return 0
  fi
  [ -d "$x" ] || { s_skip=$((s_skip + 1)); return 0; }   # FIFO / socket / device: not ours to judge
  [ -r "$x" ] && [ -x "$x" ] || { s_unobs=$((s_unobs + 1)); return 0; }
  g="$(_work_git "$x")" || { s_unobs=$((s_unobs + 1)); return 0; }
  if [ -n "$g" ]; then s_git=$((s_git + 1)); s_git_kb=$((s_git_kb + $(_kb "$x"))); return 0; fi
  recent="$(find "$x" -newerct "@$_cache_cutoff" -print -quit 2>/dev/null)" \
    || { s_unobs=$((s_unobs + 1)); return 0; }
  [ -n "$recent" ] && return 0
  if _in_use "$x"; then s_live=$((s_live + 1)); return 0; fi
  _parent_blocks "$x" && return 0               # before chmod: no ctime bump, no husk
  if [ -n "$(find "$x" -type d ! -user "$_uid" \( ! -readable -o ! -executable -o \( ! -writable ! -empty \) \) -print -quit 2>/dev/null)" ]; then
    c_failed=$((c_failed + 1)); _note_stuck "$x"; return 0
  fi
  find "$x" -type d -user "$_uid" ! -perm -u=rwx -exec chmod u+rwx -- {} \; 2>/dev/null
  kb=$(_kb "$x")
  if rm -rf -- "$x" 2>/dev/null; then
    s_pruned=$((s_pruned + 1)); s_freed_kb=$((s_freed_kb + kb))
  else
    c_failed=$((c_failed + 1)); _note_stuck "$x"
  fi
}
_scratch_counts() {
  printf '%s' "pruned $s_pruned idle > ${_idle_h}h, freed $((s_freed_kb / 1024)) MB; $s_git kept (git inside, not provably regenerable: $((s_git_kb / 1024)) MB); $s_unobs unobservable kept; $s_live in use by a process; $s_skip not judged (symlink or special file, never followed)"
}
s_note="review scratch (mf-*/ma-*): not judged (cache leg skipped)"
k_note="cache copies: skipped (no cache base)"
_idle_h="$(_uint "$CACHE_EXPORT_IDLE_H" 6)" || _idle_h=""
_now_s="$(_uint "${PRUNE_NOW_S:-$(date +%s)}" 12)" || _now_s=""   # PRUNE_NOW_S = test clock
if [ -z "$_idle_h" ]; then
  k_note="cache copies: skipped (bad CACHE_EXPORT_IDLE_H '${CACHE_EXPORT_IDLE_H//[^0-9A-Za-z.+-]/?}' — whole hours, at most 6 digits)"
elif [ -z "$_now_s" ]; then
  _pn="${PRUNE_NOW_S:-date}"; k_note="cache copies: skipped (unreadable clock '${_pn//[^0-9A-Za-z.+-]/?}')"
else
  _cache_cutoff=$(( _now_s - _idle_h * 3600 ))
  # ONE spelling of the base (Fable r3 I1, r4 I1): physical (cd -P), with a
  # run of leading slashes collapsed — bash keeps `//` through pwd -P while
  # /proc cwd links never carry it. Every refusal below reads THIS value.
  _cb=""
  case "$CACHE_EXPORT_BASE" in *$'\n'*) CACHE_EXPORT_BASE="" ;; esac   # never judged (r5 I1)
  [ -n "$CACHE_EXPORT_BASE" ] && _cb="$(CDPATH='' cd -P -- "$CACHE_EXPORT_BASE" >/dev/null 2>&1 && pwd -P)" || _cb=""
  while [ "${_cb#//}" != "$_cb" ]; do _cb="${_cb#/}"; done
  if [ -z "$_cb" ] && [ -d "$CACHE_EXPORT_BASE" ]; then
    k_note="cache copies: skipped (cache base unlistable — unobservable)"   # exists, cannot enter (r5 N2)
  fi
  case "$_cb" in
    ""|/|/.cache) ;;                                   # unset / unreachable / root / HOME=/: never
    *)
      if [ ! -r "$_cb" ] || [ ! -x "$_cb" ]; then
        k_note="cache copies: skipped (cache base $_cb unlistable — unobservable)"
      else
          for x in "$_cb"/*/; do
            x="${x%/}"
            [ -L "$x" ] && continue                    # a symlinked container/copy: never followed
            _is_scratch "$x" && continue               # the review-scratch leg's alone
            case " $CACHE_CONTAINERS " in
              *" $(basename -- "$x") "*) for y in "$x"/*/; do _prune_cache_copy "${y%/}"; done ;;
              *) _prune_cache_copy "$x" ;;
            esac
          done
          k_note="cache copies: pruned $k_pruned bare idle > ${_idle_h}h, freed $((k_freed_kb / 1024)) MB; $k_refused kept (git/wrapper, not provably regenerable: $((k_refused_kb / 1024)) MB); $k_unobs unobservable kept; $k_live in use by a process"
          if _uid="$(id -u 2>/dev/null)" && [ -n "$(_uint "$_uid" 10)" ]; then
            for x in "$_cb"/*; do
              _is_scratch "$x" || continue          # the ONE prefix test (both legs)
              _prune_scratch "$x"
            done
            s_note="review scratch (mf-*/ma-*): $(_scratch_counts)"
          else
            s_note="review scratch (mf-*/ma-*): not judged (own uid unreadable)"
          fi
      fi ;;
  esac
fi

# ── the same prefix in /var/tmp (2026-12-25) ────────────────────────────
# Test output moved there from /tmp (RAM) on 12-24 and nothing removed it: 3 GB
# in two days on the manager's SD card. Same prefix, window and rules as the
# leg above. Two differences, because this dir is shared and sticky:
#   - only entries WE own are judged; another user's (a root-run log) cannot be
#     unlinked by us and would FAIL every run. Counted, never touched.
#   - mf-host-fence-* is kept: tests/conftest's stand-ins for systemctl/reboot
#     live there for good, and a running suite relies on them.
# Independent of the cache base: a box without ~/.cache still gets this leg.
SCRATCH_DISK_BASE="${SCRATCH_DISK_BASE:-/var/tmp}"
_db="$(CDPATH='' cd -P -- "$SCRATCH_DISK_BASE" >/dev/null 2>&1 && pwd -P)" || _db=""
while [ "${_db#//}" != "$_db" ]; do _db="${_db#/}"; done
d_note="disk scratch: not judged"
if [ -z "$_idle_h" ] || [ -z "$_now_s" ]; then d_note="$d_note (bad window or clock)"
elif ! _uid="$(id -u 2>/dev/null)" || [ -z "$(_uint "$_uid" 10)" ]; then d_note="$d_note (own uid unreadable)"
elif [ ! -e "$SCRATCH_DISK_BASE" ]; then d_note="disk scratch: none"
elif [ -z "$_db" ] || [ "$_db" = / ] || [ ! -r "$_db" ]; then d_note="$d_note (base unlistable)"
elif [ "$_db" = "${_cb:-}" ]; then d_note="disk scratch: same dir as the cache base"
else
  s_pruned=0; s_freed_kb=0; s_git=0; s_git_kb=0; s_unobs=0; s_live=0; s_skip=0; d_other=0
  for x in "$_db"/*; do
    _is_scratch "$x" || continue
    case "$(basename -- "$x")" in mf-host-fence-*) continue ;; esac
    # an owner stat cannot read is not ours either
    [ "$(stat -c %u -- "$x" 2>/dev/null)" = "$_uid" ] || { d_other=$((d_other + 1)); continue; }
    _prune_scratch "$x"
  done
  d_note="disk scratch ($_db mf-*/ma-*): $(_scratch_counts); $d_other not ours (another user, or owner unreadable), not touched"
fi
s_note="$s_note; $d_note"

if [ -n "$c_skip" ]; then
  c_detail="claude scratch: skipped ($c_skip) — sessions and exports NOT judged; $k_note; $s_note"
else
  c_detail="claude scratch: pruned $c_pruned of $c_total session dir(s) idle > ${CLAUDE_IDLE_DAYS}d, freed $((c_freed_kb / 1024)) MB; tree exports: pruned $e_pruned idle > ${CLAUDE_EXPORT_IDLE_H}h, freed $((e_freed_kb / 1024)) MB, $e_refused kept (git: not provably regenerable), $e_live in use"
  [ "$c_unknown" -gt 0 ] && c_detail="$c_detail; $c_unknown dir(s) under the base match no session layout, not judged ($((c_unknown_kb / 1024)) MB)"
  c_detail="$c_detail; $k_note; $s_note"
fi
# The failure count is appended ONCE, where the verdict is spoken — appending
# it here too printed it twice on the full path (2026-10-18).

# A box that never runs the suite has no tree. That is not an error and not a
# silence to explain — it is nothing to do.
if [ ! -d "$BASE" ]; then
  if [ "$c_failed" -gt 0 ]; then
    say FAIL "no pytest temp tree at $BASE; $c_detail, $c_failed could NOT be removed; first: $STUCK"
    if [ "$SPOKE" = 1 ]; then exit 0; else exit 1; fi
  fi
  say OK "no pytest temp tree at $BASE — nothing to do; $c_detail"
  exit 0
fi

now=$(date +%s)
before_kb=$(du -sk "$BASE" 2>/dev/null | cut -f1); before_kb=${before_kb:-0}

# Is a pytest actually RUNNING as this user? (2026-07-29)
#
# The safety property was never "the lock file is fresh" — it is "a pytest is
# using this directory right now". Lock age was a proxy, and on this fleet it
# is a BAD one: pytest removes its lock in an atexit handler, and this
# interpreter's shutdown is demonstrably unreliable here (the same race that
# makes its exit status untrustworthy — tests/test_honest_status_suite_leg.sh).
# So locks are routinely STRANDED. Measured on the manager the day the true
# 3-day LOCK_TIMEOUT landed: 15 run dirs / 1.9 GB of tmpfs, 12 fresh locks, ZERO
# pytest processes — the pruner freed nothing while tmpfs filled. Correcting the
# constant made the tool safe and useless at the same time.
#
# Returns 0 = a pytest is running OR liveness is UNDETERMINABLE, 1 = definitively
# none. Undeterminable resolves to "assume running" so it SKIPS: "I could not
# tell" is not "nothing is running" (honest_failure_modes #2). Evaluated ONCE
# per run, not per directory — cheaper, and it cannot flip mid-loop.
#
# ⚠️ The pattern must not match THIS script: its own path ends in
# "pytest_tmp_prune.sh", and a naive `pgrep -f pytest` matches that substring,
# so the pruner would see itself, conclude a pytest is running, and skip
# forever. Anchoring on a path/word boundary FOLLOWED BY whitespace-or-end is
# what excludes it (pinned by a test that runs the real pgrep).
LIVENESS="unknown"   # what pgrep MEASURED, for the verdict: "running" | "none" | "unknown"
_pytest_running() {
  command -v pgrep >/dev/null 2>&1 || { LIVENESS="unknown"; return 0; }  # cannot tell -> assume yes
  pgrep -u "$(id -u)" -f '(^|/)pytest([[:space:]]|$)|-m[[:space:]]+pytest([[:space:]]|$)' \
    >/dev/null 2>&1
  case $? in
    0) LIVENESS="running"; return 0 ;;   # match: a pytest is running
    1) LIVENESS="none"; return 1 ;;      # pgrep's "no match" — definitively none
    *) LIVENESS="unknown"; return 0 ;;   # pgrep errored: undeterminable -> assume yes
  esac
}
if _pytest_running; then PYTEST_LIVE=1; else PYTEST_LIVE=0; fi

# Is THIS lock's owner provably dead? (2026-11-20)
#
# "A pytest is running" protected EVERY fresh lock, so on a test-heavy box the
# prune never got a window: 2026-11-20 00:11 freed 1,367 MB in one burst
# (CONCERN), and 06:11 skipped 71 dirs while 93 locks named DEAD pids. pytest
# writes its own pid into .lock (_pytest/pathlib.py create_cleanup_lock); a run
# killed by SIGTERM / SIGKILL / pytest-timeout's thread method never removes it.
#
# Returns 0 ONLY when the content is exactly one well-formed pid AND /proc is
# observable AND that pid does not exist. Everything else returns 1 = keep:
# empty (pytest creates the file, then writes), garbage, unreadable, no /proc,
# or a LIVE pid (even a recycled one — a wrong keep is harmless; a wrong delete
# corrupts a live run). Residual, stated: a pytest in ANOTHER pid namespace
# sharing this /tmp would read as dead here — none on this fleet.
_lock_pid() {  # $1 = lock path; prints the pid and returns 0 ONLY for a well-formed one
  local c
  # Never OPEN anything but a regular, non-symlink file (Fable r2): a FIFO
  # blocked `head` forever — the cron hung with no verdict — and a symlink was
  # followed to someone else's pid.
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  c="$(head -c 16 -- "$1" 2>/dev/null)" || return 1
  case "$c" in ''|*[!0-9]*|0*) return 1 ;; esac       # one positive decimal, no leading 0
  [ "${#c}" -le 10 ] || return 1                       # no real pid is that long
  # $(…) silently drops NUL bytes and trailing newlines: the FILE must be exactly
  # the digits read, byte for byte (pytest writes the pid with no newline).
  [ "$(wc -c < "$1" 2>/dev/null)" = "${#c}" ] || return 1
  printf '%s' "$c"
}
_lock_owner_dead() {  # $1 = lock path; 0 = PROVABLY dead, 1 = keep
  local p
  [ -d /proc/self ] || return 1                       # /proc unobservable -> keep
  p="$(_lock_pid "$1")" || return 1
  [ -e "/proc/$p" ] && return 1                        # owner alive (or pid reused) -> keep
  return 0
}
_lock_owner_alive() {  # $1 = lock path; 0 = the lock names a pid that EXISTS
  local p
  [ -d /proc/self ] || return 1
  p="$(_lock_pid "$1")" || return 1
  [ -e "/proc/$p" ]
}

# Newest-first BY RUN NUMBER, not mtime: the number is the sequence pytest
# itself assigns, and mtime moves when anything inside is touched.
mapfile -t dirs < <(ls -d "$BASE"/pytest-[0-9]* 2>/dev/null \
                    | sed 's/.*pytest-//' | sort -rn | sed "s|^|$BASE/pytest-|")
total=${#dirs[@]}

pruned=0; skipped_locked=0; stranded=0; dead_owner=0; owner_alive=0; failed=0
i=0
for d in "${dirs[@]}"; do
  i=$((i + 1))
  [ "$i" -le "$KEEP" ] && continue          # keep the newest $KEEP
  lock="$d/.lock"
  if [ -e "$lock" ] || [ -L "$lock" ]; then   # a DANGLING symlink is still a lock, not "no lock" (Fable r3)
    # an UNREADABLE lock mtime is "fresh", never "ancient" (it used to read as age=now → pruned)
    lock_age=$(( now - $(stat -c %Y "$lock" 2>/dev/null || echo "$now") ))
    if [ "$lock_age" -lt "$LOCK_MAX_AGE_S" ]; then
      if [ "$PYTEST_LIVE" = 1 ]; then
        if _lock_owner_dead "$lock"; then
          # stranded even though others run — its OWN counter, never ALSO
          # "stranded (no live pytest)": that would state a falsehood and
          # double-count (Fable review 2026-11-20)
          dead_owner=$((dead_owner + 1))
        else
          skipped_locked=$((skipped_locked + 1)) # a live run may own this
          continue
        fi
      else
        if _lock_owner_alive "$lock"; then
          # pgrep saw no pytest, but the lock's OWN pid is alive — a pytest
          # pgrep's pattern misses (a `pytest.main()` driver: Fable r2 drilled it
          # losing its tmp dir mid-run). The lock outranks the process scan.
          owner_alive=$((owner_alive + 1))
          continue
        fi
        # Fresh lock, NO pytest running, owner not alive: nothing can own it.
        # Stranded by a shutdown that never finished — reclaimable, and counted
        # separately so the reclaim is visible rather than folded into "pruned".
        stranded=$((stranded + 1))
      fi
    fi
  fi
  if rm -rf "$d" 2>/dev/null; then pruned=$((pruned + 1)); else failed=$((failed + 1)); _note_stuck "$d"; fi
done

after_kb=$(du -sk "$BASE" 2>/dev/null | cut -f1); after_kb=${after_kb:-0}
freed_mb=$(( (before_kb - after_kb) / 1024 ))
remain=$(ls -d "$BASE"/pytest-[0-9]* 2>/dev/null | wc -l)
detail="pruned $pruned of $total dir(s), freed ${freed_mb} MB, $remain remain"
# Say what was MEASURED (Fable r3): a pgrep error is "liveness unknown", never "IS running".
if [ "$LIVENESS" = running ]; then why="pytest IS running"; else why="pytest liveness UNKNOWN (pgrep unavailable or errored) — kept"; fi
[ "$skipped_locked" -gt 0 ] && detail="$detail, $skipped_locked skipped (lock < ${LOCK_MAX_AGE_S}s, $why)"
[ "$stranded" -gt 0 ] && detail="$detail, $stranded stranded (fresh lock, no live pytest — shutdown left it behind)"
[ "$dead_owner" -gt 0 ] && detail="$detail, $dead_owner stranded though a pytest may be running (fresh lock, owner pid dead — a killed run left it behind)"
[ "$owner_alive" -gt 0 ] && detail="$detail, $owner_alive kept (no pytest per pgrep, but the lock's owner pid is alive)"
detail="$detail; $c_detail"
failed=$((failed + c_failed))

if [ "$failed" -gt 0 ]; then
  say FAIL "$detail, $failed could NOT be removed; first: $STUCK"
  # The verdict line above IS the failure report. Exit 0 so the crontab's
  # `|| ... wrapper_crashed` guard — reserved for dying before speaking —
  # does not append a second, FALSE verdict over it (the newest line is what
  # #78 and the operator read first). Exit 1 ONLY if the verdict could not be
  # recorded: then the guard's wrapper_crashed is the closest available truth.
  if [ "$SPOKE" = 1 ]; then exit 0; else exit 1; fi
fi
if [ "$freed_mb" -ge "$CONCERN_MB" ]; then
  # Routine pruning is OK and stays quiet. Freeing a GB+ means accumulation
  # outran this cadence — the condition that actually cost memory. Say it, and
  # self-clear next run (the fleet_hosts_drift convention).
  say CONCERN "$detail — accumulation outran the prune cadence"
  exit 0
fi
say OK "$detail"
exit 0
