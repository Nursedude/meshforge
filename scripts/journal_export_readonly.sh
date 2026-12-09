#!/bin/bash
# journal_export_readonly.sh — the ONLY thing a JOURNAL pull key can run on a box.
#
# Installed ONLY by the one grant writer (box_truth_grant.py add --kind journal),
# as the forced command
#   /bin/bash /opt/meshforge/scripts/journal_export_readonly.sh --grant SHA256:<fp> </dev/null
# so sshd puts the session's requested command in $SSH_ORIGINAL_COMMAND and
# runs THIS instead. The center (pro, operator 12-08: "SSH PULL from pro, no new
# listener") pipes our stdout into systemd-journal-remote.
#
# Contract — exactly TWO requests are allowed, everything else is refused:
#   ""                               → the CURRENT BOOT's journal, then follow
#   "--after-cursor=<sd cursor>"     → every entry AFTER that one, then follow
#       <sd cursor> = s=<32 hex>;i=<1-16 hex>;b=<32 hex>;m=<1-16 hex>;t=<1-16 hex>;x=<1-16 hex>
#       (lowercase; the SAME pattern as journal_pull.py CURSOR_PATTERN —
#       test-pinned equal). The center resumes by the box's exact cursor
#       (operator 12-09): a realtime bound duplicated or skipped entries
#       after a clock step (Fable r5).
# Both exec ONE fixed argv:
#   /usr/bin/journalctl -o export --follow --no-tail --no-pager --boot=0 [--after-cursor=…]
# --boot=0 is EXPLICIT (Fable r9): journalctl >= 254 implies it with --follow,
# 252/253 do not — there "" replayed every disk-era file a converted box still
# holds. Measured 12-09 on 257: identical first entry with or without it, and
# --after-cursor stays exact with it (3/3).
# Nothing is passed through a shell; no unit/field/path filter, no other output
# mode, no other program. Every request is logged with its verdict BEFORE the
# exec; an unwritable log refuses (no unaudited access).
#
# Exit: journalctl's own exit code when allowed; 126 when refused.
# Gates: tests/test_journal_export_readonly.py. Any change to this file needs a
# NON-AUTHOR review by running before it reaches a box holding a journal key.

set -u
# The client's LANG/LC_* reach us through sshd; every check below assumes bytes.
export LC_ALL=C

# HOME resolved ONCE (eval_pf_readonly.sh, Fable 11-14 round 10). An unset,
# empty, relative or `/` HOME gives an unwritable log path → every request
# refuses. No env override of the log path (sshd sets HOME from passwd; a
# client-settable LOG could send the audit to /dev/null) — tests set HOME.
case "${HOME-}" in
    /?*) RHOME="$(realpath -m -- "$HOME" 2>/dev/null)" ;;
    *) RHOME="" ;;
esac
case "$RHOME" in /?*) ;; *) RHOME="/nonexistent-home" ;; esac
LOG="$RHOME/.local/state/meshforge/journal_export_readonly.log"
# Absolute and FIXED — never from the environment (sshd AcceptEnv is the
# client's; a program path must not be). Tests run a COPY with this line swapped.
JOURNALCTL=/usr/bin/journalctl
GRANT="-"
# One journal cursor (sd_journal_get_cursor). Pinned equal to journal_pull.py
# CURSOR_PATTERN by tests/test_journal_export_readonly.py — edit both or neither.
CURSOR_RE='s=[0-9a-f]{32};i=[0-9a-f]{1,16};b=[0-9a-f]{32};m=[0-9a-f]{1,16};t=[0-9a-f]{1,16};x=[0-9a-f]{1,16}'

log() {  # verdict, request, [exec'd argv]
    mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
    # Only printable ASCII reaches the log (C0, DEL, C1, bidi → '?').
    local v="${1//[^ -~]/?}" r="${2//[^ -~]/?}" x="${3:--}"
    x="${x//[^ -~]/?}"
    if ! printf '%s\t%s\t%s\t%s\t%s\n' "$(date -Is)" "${v:0:120}" "${r:0:200}" "$GRANT" "$x" 2>/dev/null >>"$LOG"; then
        echo "journal_export_readonly: refused (audit log $LOG is not writable)" >&2
        exit 126
    fi
}

refuse() {  # reason
    log "REFUSED:$1" "$REQ"
    echo "journal_export_readonly: refused ($1). Allowed: nothing, or --after-cursor=<journal cursor>" >&2
    exit 126
}

REQ="${SSH_ORIGINAL_COMMAND-}"
# The grant binds its fingerprint in as `--grant SHA256:<43>`; anything else in
# our own argv means we were not invoked by the grant line — refuse.
if [ "$#" -gt 0 ]; then
    if [ "$#" -eq 2 ] && [ "$1" = "--grant" ] && [[ "$2" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]]; then
        GRANT="$2"
    else
        refuse "wrapper invoked with unexpected arguments"
    fi
fi

ARGV=("$JOURNALCTL" -o export --follow --no-tail --no-pager --boot=0)
if [ -z "$REQ" ]; then
    :
elif [[ "$REQ" =~ ^--after-cursor=$CURSOR_RE$ ]]; then
    ARGV+=("$REQ")
else
    refuse "request is not empty and not --after-cursor=<journal cursor>"
fi

log ALLOWED "$REQ" "${ARGV[*]}"
exec "${ARGV[@]}"
