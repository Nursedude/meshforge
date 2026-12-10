#!/usr/bin/env bash
# ensure_power_capture.sh — point a box's hand-installed power_capture at the
# repo copy, so a fix reaches every box on the next pull.
#
# WHY (2026-12-09): the per-minute power/throttle record was hand-copied to
# ~/power_capture.sh on six boxes and lived in no repo. Its ring-buffer trim
# rewrote the whole ~1.1 MB log every minute once full — measured ~1.6 GB/day
# of SD writes per box, over the 1-2 GB/day budget on its own — and the fix
# could only reach a box by hand. Called by fleet_sync.sh (every fleet box and
# the self side) so no box keeps the old copy.
#
# Rules, in order:
#   * no live crontab line runs power_capture.sh -> absent (left alone: which
#     boxes keep the record is a decision, never made here)
#   * the line's path already resolves to THIS repo's script -> present
#   * the path is a regular file -> would_link / linked: the file is backed up
#     to ~/.local/state/meshforge/ and replaced by a symlink to the repo copy
#   * anything else (missing path, a link to elsewhere, two different paths)
#     -> error, nothing touched
# The crontab itself is NEVER written. An unreadable crontab is an error,
# never read as empty.
#
# Output: one status line (absent | present | would_link | linked | error).
# Exit 0 on the first four, 1 on error. Dry-run by default.
#
# Usage: scripts/ensure_power_capture.sh [--apply]
set -u

APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1
CRONTAB="${CRONTAB_BIN:-crontab}"
REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TARGET="$REPO/scripts/power_capture.sh"
STATE="$HOME/.local/state/meshforge"

err="$(mktemp)"; cur="$(mktemp)"; trap 'rm -f "$err" "$cur"' EXIT
if ! "$CRONTAB" -l >"$cur" 2>"$err"; then
    if grep -qi "no crontab for" "$err"; then
        : >"$cur"
    else
        echo "error: crontab unreadable — $(tr '\n' ' ' <"$err" | head -c 120)"
        exit 1
    fi
fi

# Every path a LIVE line runs power_capture.sh by: comment lines and a
# trailing ` # …` are not runs; the file's basename must be EXACTLY
# power_capture.sh (2026-12-09 review: `my_power_capture.sh` matched and was
# replaced). `~` and `$HOME` are expanded with this helper's HOME — the
# crontab owner's, since fleet_sync runs it as that user.
paths="$(grep -v -E '^[[:space:]]*#' "$cur" \
    | sed -E 's/[[:space:]]#.*$//' \
    | grep -o -E "[^[:space:]\"';|&<>()]*power_capture\.sh([^[:alnum:]._-]|$)" \
    | sed -E 's/[^[:alnum:]._-]$//' \
    | awk -F/ '$NF == "power_capture.sh"' \
    | sed -e "s|^~/|$HOME/|" -e "s|^\\\$HOME/|$HOME/|" -e "s|^\\\${HOME}/|$HOME/|" \
    | sort -u)"
if [ -z "$paths" ]; then
    echo "absent: no crontab line runs power_capture.sh — left alone"
    exit 0
fi
if [ "$(printf '%s\n' "$paths" | wc -l)" -ne 1 ]; then
    echo "error: more than one power_capture.sh path in the crontab: $(printf '%s' "$paths" | tr '\n' ' ')"
    exit 1
fi
p="$paths"
case "$p" in
    /*) ;;
    *) echo "error: the cron runs power_capture.sh by a relative path ($p) — not touched"; exit 1 ;;
esac

if [ -e "$p" ] && [ "$(readlink -f "$p")" = "$(readlink -f "$TARGET")" ]; then
    echo "present: $p"
    exit 0
fi
if [ -L "$p" ] || [ ! -f "$p" ]; then
    echo "error: $p is not a regular file (missing, or a link elsewhere) — not touched"
    exit 1
fi
if [ ! -f "$TARGET" ]; then
    echo "error: repo script $TARGET missing — not touched"
    exit 1
fi

if [ "$APPLY" = 0 ]; then
    echo "would_link: $p -> $TARGET"
    exit 0
fi

mkdir -p "$STATE" || { echo "error: cannot create $STATE"; exit 1; }
bak="$STATE/power_capture.sh.bak-$(date -u +%Y%m%dT%H%M%SZ)"
cp -p "$p" "$bak" || { echo "error: cannot back up $p to $STATE — not touched"; exit 1; }
if ln -sfn "$TARGET" "$p"; then
    echo "linked: $p -> $TARGET (old copy: $bak)"
    exit 0
fi
echo "error: link failed for $p (backup kept: $bak)"
exit 1
