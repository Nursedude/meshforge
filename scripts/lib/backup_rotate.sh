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
#   stdout: one line "rotate: kept K removed R failed F"
#   rc 0 = done (incl. an absent dir: "kept 0 removed 0 failed 0")
#   rc 1 = at least one delete failed (witness, #9)
#   rc 2 = refused: bad KEEP (must be an integer >= 1) or unsafe PREFIX
mf_rotate_dir() {
    local dir="${1:-}" keep="${2:-}" prefix="${3:-}"

    if [[ ! "$keep" =~ ^[0-9]+$ ]] || (( 10#$keep < 1 )); then
        echo "rotate: REFUSED keep='${keep}' (need an integer >= 1)" >&2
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
    local stamp
    for f in "$dir"/"$prefix"-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9].tar.gz; do
        [[ -f "$f" && ! -L "$f" ]] || continue
        # calendar-valid stamps only (review r2: "99999999-999999" took a
        # newest slot AND a day slot forever); anything else is left alone
        stamp=${f: -22:15}
        [[ "$stamp" =~ ^(19|20)[0-9][0-9](0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])-([01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]$ ]] || continue
        names+=("$(basename "$f")")
    done

    local -a sorted=()
    if (( ${#names[@]} > 0 )); then
        mapfile -t sorted < <(printf '%s\n' "${names[@]}" | LC_ALL=C sort -r)
    fi

    # newest of each of the newest KEEP distinct days (sorted is newest first)
    local -A day_keep=()
    local day days=0 name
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

    echo "rotate: kept ${kept} removed ${removed} failed ${failed}"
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
    [[ "$keep" =~ ^[0-9]+$ ]] || { echo "rotate: REFUSED keep='${keep}'" >&2; return 2; }
    [[ "$prefix" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "rotate: REFUSED prefix='${prefix}'" >&2; return 2; }
    [[ "$dir" =~ ^[A-Za-z0-9._/-]+$ && "$dir" != /* && "$dir" != *..* ]] \
        || { echo "rotate: REFUSED dir='${dir}'" >&2; return 2; }
    payload=$( { declare -f mf_rotate_dir; echo 'mf_rotate_dir "$@"'; } | base64 -w0)
    printf 'bash -c "$(echo %s | base64 -d)" _ %s %s %s\n' "$payload" "$dir" "$keep" "$prefix"
}
