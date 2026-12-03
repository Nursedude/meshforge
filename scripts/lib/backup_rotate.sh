# shellcheck shell=bash
# backup_rotate.sh — ONE rotation implementation for fleet_backup archives.
#
# Sourced by scripts/fleet_backup.sh, which runs it on the local store after
# every successful backup AND ships the same function body over ssh to prune
# this host's copies on each peer (honest_failure_modes #5: two consumers of
# one policy share ONE implementation).
#
# Why it exists: until 2026-12-02 nothing ever ran `--rotate`; the timer only
# ran `--push`. The SoT box held 221 local archives (477 MB) and ~201 more on
# EACH of four peers (~430 MB each) against keep_backups=7.
#
# Contract:
#   mf_rotate_dir DIR KEEP PREFIX
#     Among archives named exactly PREFIX-YYYYMMDD-HHMMSS.tar.gz (ordered by
#     the NAME's timestamp — mtime is forgeable on RTC-less Pis, #6) keeps:
#       * the newest KEEP archives, AND
#       * the newest archive of each of the newest KEEP distinct DAYS
#     so a burst of manual runs cannot rotate away the daily history (12-02:
#     the 7 newest were all one hour of restore-drill runs). At most 2*KEEP.
#     Never touches any other file, and never deletes the archive
#     `latest.tar.gz` points at.
#     PREFIX-YYYYMMDD-HHMMSS-gap.tar.gz = an archive written while an identity
#     could not be read (fleet_backup exit 2). It takes slots like any other
#     (bounded: a gap that never clears cannot grow the store), but the newest
#     COMPLETE archive is always kept — a run of gap archives can never rotate
#     away the last copy that holds the identity (review N3 + r1, 12-02).
#     Stamps must be real calendar dates (Feb 31 is not) and not after
#     tomorrow by this box's clock; others are IGNORED — left alone, never
#     counted (a bogus/future name would otherwise hold a slot forever).
#     A box whose clock is BEHIND ignores its newest archives: nothing is
#     deleted that should not be, and the count says so.
#   stdout: one line "rotate: kept K removed R failed F" (+ " ignored I")
#   rc 0 = done (incl. an absent dir: "kept 0 removed 0 failed 0")
#   rc 1 = at least one delete failed (witness, #9)
#   rc 2 = refused: bad KEEP (an integer 1..9999) or unsafe PREFIX
# _mf_stamp_valid YYYYMMDD-HHMMSS — a real calendar date and time (pure bash).
_mf_stamp_valid() {
    local st="$1"
    [[ "$st" =~ ^((19|20)[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])-([01][0-9]|2[0-3])([0-5][0-9])([0-5][0-9])$ ]] || return 1
    local y=$((10#${BASH_REMATCH[1]})) m=$((10#${BASH_REMATCH[3]})) d=$((10#${BASH_REMATCH[4]}))
    local -a dim=(0 31 28 31 30 31 30 31 31 30 31 30 31)
    if (( y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) )); then dim[2]=29; fi
    (( d <= dim[m] ))
}

mf_rotate_dir() {
    local dir="${1:-}" keep="${2:-}" prefix="${3:-}"

    # <= 4 digits: bash arithmetic wraps 2^64+1 to 1 (review r3)
    if [[ ! "$keep" =~ ^[0-9]{1,4}$ ]] || (( 10#$keep < 1 )); then
        echo "rotate: REFUSED keep='${keep}' (need an integer 1..9999)" >&2
        return 2
    fi
    keep=$((10#$keep))
    if [[ ! "$prefix" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
        echo "rotate: REFUSED prefix='${prefix}'" >&2
        return 2
    fi
    if [[ -z "$dir" ]]; then
        echo "rotate: REFUSED empty dir" >&2
        return 2
    fi
    if [[ ! -d "$dir" ]]; then
        echo "rotate: kept 0 removed 0 failed 0"
        return 0
    fi

    local pinned=""
    if [[ -L "$dir/latest.tar.gz" ]]; then
        pinned=$(basename "$(readlink "$dir/latest.tar.gz")")
    fi

    local -a names=()
    local f
    local stamp ignored=0 tomorrow
    tomorrow=$(date -d tomorrow +%Y%m%d 2>/dev/null || echo 99991231)
    local base
    for f in "$dir"/"$prefix"-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9].tar.gz \
             "$dir"/"$prefix"-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]-gap.tar.gz; do
        [[ -f "$f" && ! -L "$f" ]] || continue
        # calendar-valid stamps only (review r2: "99999999-999999" took a
        # newest slot AND a day slot forever); anything else is left alone
        base=$(basename "$f")
        stamp=${base:${#prefix}+1:15}
        if ! _mf_stamp_valid "$stamp" || [[ "${stamp:0:8}" > "$tomorrow" ]]; then
            ignored=$((ignored + 1))
            continue
        fi
        names+=("$base")
    done

    local -a sorted=()
    if (( ${#names[@]} > 0 )); then
        # newest STAMP first, ordered on the stamp alone (a plain name sort
        # gives the same order today — '-' < '.' — this just says what matters)
        mapfile -t sorted < <(for name in "${names[@]}"; do
                                  printf '%s %s\n' "${name:${#prefix}+1:15}" "$name"
                              done | LC_ALL=C sort -r -k1,1 -s | cut -d' ' -f2)
    fi
    # the newest COMPLETE archive is always kept
    local complete="" name
    for name in "${sorted[@]}"; do
        [[ "$name" == *-gap.tar.gz ]] && continue
        complete=$name
        break
    done

    # newest of each of the newest KEEP distinct days (sorted is newest first)
    local -A day_keep=()
    local day days=0
    for name in "${sorted[@]}"; do
        day=${name:${#prefix}+1:8}
        if [[ -z "${day_keep[$day]+x}" ]] && (( days < keep )); then
            day_keep[$day]=$name
            days=$((days + 1))
        fi
    done

    local i kept=0 removed=0 failed=0
    for (( i = 0; i < ${#sorted[@]}; i++ )); do
        day=${sorted[i]:${#prefix}+1:8}
        if (( i < keep )) || [[ "${sorted[i]}" == "$pinned" ]] \
                || [[ "${sorted[i]}" == "$complete" ]] \
                || [[ "${day_keep[$day]:-}" == "${sorted[i]}" ]]; then
            kept=$((kept + 1))
            continue
        fi
        if rm -f -- "$dir/${sorted[i]}" && [[ ! -e "$dir/${sorted[i]}" ]]; then
            removed=$((removed + 1))
        else
            failed=$((failed + 1))
        fi
    done

    if (( ignored > 0 )); then
        echo "rotate: kept ${kept} removed ${removed} failed ${failed} ignored ${ignored}"
    else
        echo "rotate: kept ${kept} removed ${removed} failed ${failed}"
    fi
    (( failed == 0 )) || return 1
    return 0
}

# mf_remote_rotate_cmd DIR KEEP PREFIX
#   Prints ONE command string that runs mf_rotate_dir DIR KEEP PREFIX on a
#   peer over ssh. The function body travels base64-encoded, so the peer's
#   LOGIN shell only parses plain words (review r2: printf %q emitted $'...',
#   which dash rejects). DIR is relative to the peer user's home (ssh's cwd).
#   Args are validated here too — the same refusals as mf_rotate_dir, before
#   anything leaves the box.
mf_remote_rotate_cmd() {
    local dir="${1:-}" keep="${2:-}" prefix="${3:-}" payload
    [[ "$keep" =~ ^[0-9]{1,4}$ ]] || { echo "rotate: REFUSED keep='${keep}'" >&2; return 2; }
    [[ "$prefix" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "rotate: REFUSED prefix='${prefix}'" >&2; return 2; }
    [[ "$dir" =~ ^[A-Za-z0-9._/-]+$ && "$dir" != /* && "$dir" != *..* ]] \
        || { echo "rotate: REFUSED dir='${dir}'" >&2; return 2; }
    payload=$( { declare -f _mf_stamp_valid mf_rotate_dir; echo 'mf_rotate_dir "$@"'; } | base64 -w0)
    printf 'bash -c "$(echo %s | base64 -d)" _ %s %s %s\n' "$payload" "$dir" "$keep" "$prefix"
}
