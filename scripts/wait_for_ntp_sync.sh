#!/bin/sh
# wait_for_ntp_sync.sh — hold meshtasticd's start until the system clock is
# NTP-synchronized, so meshtasticd rates its clock high enough to stamp packets.
#
# WHY (measured 2026-10-02): portduino meshtasticd asks ONCE, at startup,
#   `timedatectl status | grep synchronized | grep yes -c`
# (firmware src/main.cpp, v2.7.26). Not synced → RTCQualityDevice, below the
# RTCQualityFromNet that Router.cpp requires for `rx_time = getValidTime(...)`.
# So every received packet carries rx_time 0, NodeDB::updateFrom never moves
# `last_heard`, and the node DB reads EVERY node offline for the life of the
# process. Nothing re-checks: moc4 ran 5.8 days at 0 of 374 online (started
# 15 s after boot), moc2 at 0 of 6 (7 s after boot), while lehua (25 s) won
# the race. A restart once NTP was synced flipped moc4 to 10 online within
# 4 minutes, nodes heard 10 s before.
#
# The predicate below is meshtasticd's own command, on purpose: the gate and
# its consumer must not disagree about what "synchronized" means
# (honest_failure_modes #5).
#
# FAIL-OPEN, deliberately. A box with no WAN (field kit, Starlink outage) must
# still get its radio: refusing to start would trade a stale node list for no
# mesh at all. After the budget this exits 0 and prints a WITNESS that names
# the consequence and the fix (honest_failure_modes #9). This only SHRINKS the
# window; an offline boot still starts meshtasticd at Device quality.
#
# AUTO-CURE (operator decision 12-18, "(c)"): the witness alone was not enough —
# moc3 and moc2 read 0 online for 7 days (12-11 -> 12-18) after a TIMED-OUT
# start while the watchdog reported it observe-only. So a TIMEOUT now also ARMS
# one re-rate waiter: a transient unit `meshtasticd-ntp-rerate` (outside
# meshtasticd's cgroup, so the restart cannot kill it) running THIS script in
# --rerate mode — one predicate, never two (hfm #5). Once timedatectl says
# synchronized it judges the start RUNNING at that moment by that start's own
# authenticated gate line: TIMEOUT -> `try-restart` ONCE; synchronized -> left
# alone; unreadable -> UNKNOWN, said (rerate()). A stopped radio stays stopped.
# The fixed unit name is the rate limit: systemd refuses a second waiter while
# one runs. Every
# outcome speaks under that unit's journal (hfm #9). Never touches rnsd; per
# box, per start, never fleet-wide.
#
# Usage: wait_for_ntp_sync.sh [budget_seconds]   (default 60)
#        wait_for_ntp_sync.sh --rerate <invocation_id> [budget_s] [poll_s]
#                                                   (default 86400 30; armed by the gate)
set -u

BUDGET="${1:-60}"
i=0
RERATE_UNIT="meshtasticd-ntp-rerate"
RERATE_BUDGET_DEFAULT=86400
# journald's trusted _COMM for this script when systemd EXECUTES it (the
# kernel's 15-char comm of the file name). ONE value with the watchdog probe:
# utils.watchdog_probes_clock.GATE_COMM, pinned equal by a test (hfm #5).
GATE_COMM="wait_for_ntp_sy"

# MONOTONIC deadline (2026-11-09, Fable 5.2 reviews r5 #4 + r6): the budget
# used to count ITERATIONS, so a slow timedatectl (D-Bus at boot) stretched it
# past TimeoutStartSec=120, systemd killed the gate before its witness, and
# Restart= looped. /proc/uptime is monotonic (never NTP-stepped — this gate
# runs exactly while the wall clock may jump), read with the `read` builtin
# so no external tool can fail here. WHOLE seconds only: the integer part
# never carries a leading zero (r6 F3: centiseconds like "089" are an octal
# error in dash). Anything not all-digits falls back to counting iterations.
uptime_s() {
    _u=""
    { read -r _u _rest < /proc/uptime; } 2>/dev/null || return 1
    _u="${_u%%.*}"
    case "$_u" in
        ''|*[!0-9]*) return 1 ;;
    esac
    _u="${_u#"${_u%%[!0]*}"}"          # leading zeros are octal in $(( ))
    echo "${_u:-0}"
}
START_S=$(uptime_s) || START_S=""
elapsed_s() {
    _e=""
    if [ -n "$START_S" ] && _now=$(uptime_s); then
        _e=$(( _now - START_S ))
    fi
    # Never let an unparseable clock end the loop early or blank the witness
    # (r6 F3: "TIMEOUT after s" without one timedatectl call): count instead.
    case "$_e" in
        ''|*[!0-9]*) echo "$i" ;;
        *) echo "$_e" ;;
    esac
}

# LINGER after speaking (2026-11-09, Fable 5.2 review r2 F1): journald reads
# a line's trusted _COMM from /proc/<pid> LAZILY, and the watchdog's
# meshtasticd_clock_unrated probe authenticates this gate's lines by that
# _COMM. Exiting right after `echo` lost it on 22/30 and 11/30 lines (0 s
# path, systemd-cat drill); a 0.3 s linger kept 30/30. 1 s is margin for a
# loaded boot — it delays meshtasticd's start by 1 s.
LINGER=1

# Each call bounded too, and KILLED if it ignores TERM (r6 F4): worst case
# BUDGET + 7 s + 1 s sleep + LINGER, under TimeoutStartSec. Without the
# `timeout` binary (coreutils is Essential; r6 F5) ask timedatectl directly
# rather than read "cannot ask" as "not synchronized".
if command -v timeout >/dev/null 2>&1; then
    BOUND="timeout -k 2 5"
else
    BOUND=""
fi
synced() {
    [ "$($BOUND timedatectl status 2>/dev/null | grep synchronized | grep -c yes)" = "1" ]
}

# A systemd InvocationID is 32 hex chars; accept a plain [A-Za-z0-9-] token
# only — it reaches argv and a string comparison, never a shell.
valid_invocation() {
    case "$1" in
        ''|*[!A-Za-z0-9-]*) return 1 ;;
    esac
    return 0
}

# Every line of this mode leads with the mark the probe keys on.
rerate_say() {
    echo "wait_for_ntp_sync: re-rate $*" >&2
}

# `systemctl show` of meshtasticd as "<ActiveState> <InvocationID>", "_" for
# a missing field (keeps the two apart). Parsed by key, never by line order.
unit_state() {
    _st=""; _id=""
    _out=$($BOUND systemctl show -p ActiveState -p InvocationID meshtasticd.service 2>/dev/null) || _out=""
    while IFS= read -r _l; do
        case "$_l" in
            ActiveState=*) _st="${_l#ActiveState=}" ;;
            InvocationID=*) _id="${_l#InvocationID=}" ;;
        esac
    done <<UNIT
$_out
UNIT
    case "$_st" in *[!a-z-]*) _st="" ;; esac       # systemd states are [a-z-]
    valid_invocation "$_id" || _id=""
    echo "${_st:-_} ${_id:-_}"
}

# What a start's OWN gate said, read from the journal and authenticated the
# way the watchdog probe does it — journald's trusted _COMM is the gate's
# (a mesh payload logs under meshtasticd's comm and cannot forge it):
#   timeout | synced | unknown
# THE SEAM (Fable r2, the same defect kind twice — r1 I-1, r2 I-A/I-B): the
# waiter used to GUESS which start rated an unsynced clock from what its own
# polls saw; it missed a start between polls and took over a healthy one on a
# sync flap or a slow timedatectl. Each start's gate already recorded the
# answer; the waiter now asks it and never guesses.
gate_verdict() {
    _gl=$($BOUND journalctl "_SYSTEMD_INVOCATION_ID=$1" "_COMM=$GATE_COMM" \
            -n 20 -o cat -q --no-pager 2>/dev/null) || _gl=""
    case "$_gl" in
        "wait_for_ntp_sync: TIMEOUT"*|*"
wait_for_ntp_sync: TIMEOUT"*) echo timeout ;;
        "wait_for_ntp_sync: clock synchronized after"*|*"
wait_for_ntp_sync: clock synchronized after"*) echo synced ;;
        *) echo unknown ;;
    esac
}

# --rerate <invocation> [budget_s] [poll_s] — runs in the transient unit.
# Waits for a MEASURED sync (a failed/slow timedatectl just means "ask again";
# nothing is decided on "not synchronized"), then judges the start that is
# running AT THAT MOMENT by its own gate line: TIMEOUT -> try-restart once;
# synchronized -> healthy, left alone; unreadable -> UNKNOWN, left alone and
# said. The armed id only names who armed it — any later start that timed out
# while this waiter held the name is covered the same way.
rerate() {
    inv="${2:-}"
    rbudget="${3:-$RERATE_BUDGET_DEFAULT}"
    poll="${4:-30}"
    if ! valid_invocation "$inv"; then
        rerate_say "NOT restarted: invalid invocation id argument (caller bug)"
        return 0
    fi
    case "$rbudget$poll" in
        *[!0-9]*) rerate_say "NOT restarted: non-numeric budget/poll (caller bug)"; return 0 ;;
    esac
    # Leading zeros would be octal in $(( )); 0 would be a tight loop.
    poll="${poll#"${poll%%[!0]*}"}"
    [ -n "$poll" ] || poll=1
    set -f                                  # no globbing of systemd's output
    while [ "$(elapsed_s)" -lt "$rbudget" ] && [ "$i" -lt "$rbudget" ]; do
        if synced; then
            set -- $(unit_state)
            st="${1:-_}"; cur="${2:-_}"
            [ "$cur" = "_" ] && cur=""; [ "$st" = "_" ] && st="unknown"
            if [ -z "$cur" ]; then
                rerate_say "NOT restarted: UNKNOWN — clock synchronized but meshtasticd's" \
                    "current InvocationID is unreadable (armed by $inv) — check its node" \
                    "list; restart by hand if every node reads offline"
                return 0
            fi
            if [ "$st" = "activating" ] || [ "$st" = "reloading" ]; then
                rerate_say "NOT restarted: start $cur is still starting — its own gate sees" \
                    "the synchronized clock (armed by $inv)"
                return 0
            fi
            v=$(gate_verdict "$cur")
            if [ "$v" = "synced" ]; then
                rerate_say "NOT restarted: running start $cur passed its own gate" \
                    "synchronized — left alone (armed by $inv)"
                return 0
            fi
            if [ "$v" != "timeout" ]; then
                rerate_say "NOT restarted: UNKNOWN whether start $cur timed out — no" \
                    "authenticated gate line readable (journalctl -u meshtasticd -g" \
                    "wait_for_ntp_sync); check its node list, restart by hand if every" \
                    "node reads offline"
                return 0
            fi
            if [ "$st" != "active" ]; then
                rerate_say "NOT restarted: start $cur timed out but is $st, not active —" \
                    "a stopped radio stays stopped; its next start re-rates the clock"
                return 0
            fi
            if command -v timeout >/dev/null 2>&1; then
                timeout -k 5 180 systemctl try-restart meshtasticd.service
            else
                systemctl try-restart meshtasticd.service
            fi
            rc=$?
            set -- $(unit_state)
            after="${2:-_}"; [ "$after" = "_" ] && after=""
            if [ "$rc" -ne 0 ]; then
                rerate_say "try-restart of meshtasticd FAILED rc=$rc — start $cur (gate" \
                    "TIMEOUT) NOT confirmed restarted; fix by hand: sudo systemctl" \
                    "restart meshtasticd"
            elif [ -z "$after" ]; then
                rerate_say "UNKNOWN whether restarted: try-restart exited 0 but the" \
                    "InvocationID is unreadable after it — check: systemctl status meshtasticd"
            elif [ "$after" = "$cur" ]; then
                rerate_say "NOT restarted: try-restart exited 0 but the start is still" \
                    "$cur (unit left active?) — check: systemctl status meshtasticd"
            else
                nv=$(gate_verdict "$after")
                if [ "$nv" = "timeout" ]; then
                    rerate_say "RESTARTED meshtasticd: start $cur (gate TIMEOUT) -> $after," \
                        "but the NEW start's gate ALSO timed out (clock lost sync?) — NOT" \
                        "cured; restart by hand once 'timedatectl' shows synchronized"
                else
                    rerate_say "RESTARTED meshtasticd: start $cur (gate TIMEOUT) -> $after" \
                        "(new gate: $nv), clock synchronized after $(elapsed_s)s of waiting"
                fi
            fi
            return 0
        fi
        sleep "$poll"
        i=$((i + poll))
    done
    rerate_say "NOT restarted: clock never synchronized within ${rbudget}s — the" \
        "running meshtasticd start may still read every node offline; restart it" \
        "once 'timedatectl' shows synchronized"
    return 0
}

# Called on the TIMEOUT path only. Says ARMED / NOT armed — never silent.
arm_rerate() {
    inv="${INVOCATION_ID:-}"
    if ! valid_invocation "$inv"; then
        echo "wait_for_ntp_sync: re-rate NOT armed — no valid INVOCATION_ID (not run" \
             "by systemd?); restart meshtasticd by hand once synchronized" >&2
        return 0
    fi
    self=$(readlink -f "$0" 2>/dev/null) || self=""
    [ -n "$self" ] || self="$0"
    if $BOUND systemd-run --no-block --collect --quiet --unit="$RERATE_UNIT" \
            --description="Re-rate meshtasticd's clock once NTP syncs (start $inv)" \
            --property=RuntimeMaxSec=$((RERATE_BUDGET_DEFAULT + 600)) \
            "$self" --rerate "$inv" >/dev/null 2>&1; then
        echo "wait_for_ntp_sync: re-rate ARMED — $RERATE_UNIT.service will try-restart" \
             "meshtasticd ONCE when the clock synchronizes (journalctl -u $RERATE_UNIT)" >&2
    else
        # r1 N-3: name every cause; a waiter that IS running judges the start
        # RUNNING at sync by that start's own gate line (rerate()) — this one
        # included.
        echo "wait_for_ntp_sync: re-rate NOT armed — systemd-run failed or timed out" \
             "(rc=$?: a waiter already running judges the start current at sync by" \
             "its gate line; not root; slow D-Bus). CHECK: systemctl status $RERATE_UNIT — if none runs," \
             "restart meshtasticd by hand once synchronized" >&2
    fi
    return 0
}

if [ "${1:-}" = "--rerate" ]; then
    rerate "$@"
    sleep "$LINGER" 2>/dev/null
    exit 0
fi

while [ "$i" -lt "$BUDGET" ] && [ "$(elapsed_s)" -lt "$BUDGET" ]; do
    if synced; then
        # ALWAYS speak (2026-11-09), even at 0 s: a start whose journal holds no
        # gate line then means the gate did NOT run — the watchdog's
        # meshtasticd_clock_unrated probe reads that absence as unknown.
        echo "wait_for_ntp_sync: clock synchronized after ${i}s" >&2
        sleep "$LINGER" 2>/dev/null
        exit 0
    fi
    i=$((i + 1))
    sleep 1
done

# 2026-11-09: the consequence is a RISK, not a certainty — lehua's gate timed
# out (10-26) and its radio read 17 -> 33 nodes online from the first telemetry
# line. The watchdog's meshtasticd_clock_unrated probe reads THIS line (and the
# telemetry below, labelled unverified) — OBSERVE-ONLY: it reports, never pages.
echo "wait_for_ntp_sync: TIMEOUT after $(elapsed_s)s — system clock not NTP-synchronized." \
     "Starting meshtasticd anyway (fail-open). THIS LINE IS THE WITNESS: meshtasticd" \
     "may rate its clock Device quality, stamp received packets with rx_time 0, and" \
     "freeze every node's lastHeard (all read offline) until it restarts. CHECK:" \
     "its DeviceTelemetry lines read num_online_nodes=0 while it logs '[Router] Received'." \
     "FIX once 'timedatectl' shows synchronized: sudo systemctl restart meshtasticd." >&2
arm_rerate
sleep "$LINGER" 2>/dev/null
exit 0
