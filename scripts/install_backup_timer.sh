#!/bin/bash
# install_backup_timer.sh — install + arm the nightly fleet backup on THIS box.
#
# Operator 2026-12-03: "install the backup timer fleet-wide ... we need a limit
# on mem - keep it low - these are just rpi's". Until then only the SoT box ran
# meshforge-backup (a hand install); every peer's newest archive was months old.
#
# ONE implementation, two callers: scripts/update.sh runs it on every update,
# and a rollout runs it per box (`ssh <box> sudo bash .../install_backup_timer.sh`).
# Idempotent: copies the two units only when they differ, daemon-reloads only
# then, and ends with the timer active, deliberately left disabled (said),
# or a failure that says why.
#
# The resource limits (MemoryMax, Nice, IO best-effort/7, staging off tmpfs)
# live in the unit template, not here: templates/systemd/meshforge-backup.service.
#
# ARMS the timer only on a FIRST install (no unit on the box yet) or where it
# is already enabled. A timer someone disabled or masked on purpose is LEFT
# ALONE and said (review r1: update.sh re-enabled it on every run — a deploy
# must never change WHICH services run; a deliberate absence is a human call).
#
# The unit runs /opt/meshforge/scripts/fleet_backup.sh: a checkout elsewhere
# is refused, never "installed" into a unit that fails at 03:00 (review r1).
#
# Raw `systemctl` here: this is a root bash installer with no Python import
# path; utils.service_check (the SSOT for Python callers) is not reachable.
#
# Exit: 0 installed/current (armed, or left disabled — said) · 1 failed (said)
#       · 2 not root · 3 wrong checkout location.
# MF_SYSTEMD_DIR / MF_TEMPLATES_DIR / MF_INSTALL_DIR_OK: test seams.
set -u

INSTALL_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TEMPLATES="${MF_TEMPLATES_DIR:-$INSTALL_DIR/templates/systemd}"
UNIT_DIR="${MF_SYSTEMD_DIR:-/etc/systemd/system}"
UNITS=(meshforge-backup.service meshforge-backup.timer)

if [[ -z "${MF_SYSTEMD_DIR:-}" && "$(id -u)" -ne 0 ]]; then
    echo "install_backup_timer: needs root (sudo bash $0)" >&2
    exit 2
fi
if [[ "$INSTALL_DIR" != "/opt/meshforge" && -z "${MF_INSTALL_DIR_OK:-}" ]]; then
    echo "install_backup_timer: REFUSED — the unit runs /opt/meshforge/scripts/fleet_backup.sh," \
         "but this checkout is $INSTALL_DIR" >&2
    exit 3
fi
# every template present BEFORE anything is written (r1: a missing timer
# template left a rewritten, never-reloaded service unit behind)
for u in "${UNITS[@]}"; do
    if [[ ! -f "$TEMPLATES/$u" ]]; then
        echo "install_backup_timer: FAILED — template missing: $TEMPLATES/$u" >&2
        exit 1
    fi
done
first_install=1
for u in "${UNITS[@]}"; do
    [[ -e "$UNIT_DIR/$u" ]] && first_install=0
done

changed=0
for u in "${UNITS[@]}"; do
    src="$TEMPLATES/$u"
    if ! cmp -s "$src" "$UNIT_DIR/$u"; then
        if ! cp -- "$src" "$UNIT_DIR/$u.new" || ! mv -fT -- "$UNIT_DIR/$u.new" "$UNIT_DIR/$u"; then
            rm -f -- "$UNIT_DIR/$u.new"
            echo "install_backup_timer: FAILED — cannot write $UNIT_DIR/$u" >&2
            exit 1
        fi
        changed=1
    fi
done

if [[ $changed -eq 1 ]]; then
    systemctl daemon-reload || { echo "install_backup_timer: FAILED — daemon-reload" >&2; exit 1; }
fi
enabled=$(systemctl is-enabled meshforge-backup.timer 2>/dev/null)
if [[ $first_install -eq 0 && "$enabled" != "enabled" ]]; then
    what="units current"; [[ $changed -eq 1 ]] && what="units installed/updated"
    echo "install_backup_timer: ${what}; meshforge-backup.timer is '${enabled:-unknown}' on" \
         "this box — LEFT AS IS (re-arm: sudo systemctl enable --now meshforge-backup.timer)"
    exit 0
fi
if ! systemctl enable --now meshforge-backup.timer >/dev/null 2>&1; then
    echo "install_backup_timer: FAILED — cannot enable meshforge-backup.timer" >&2
    exit 1
fi
state=$(systemctl is-active meshforge-backup.timer 2>/dev/null)
if [[ "$state" != "active" ]]; then
    echo "install_backup_timer: FAILED — meshforge-backup.timer is '${state:-unknown}', not active" >&2
    exit 1
fi
if [[ $changed -eq 1 ]]; then
    echo "install_backup_timer: units installed/updated; meshforge-backup.timer active"
else
    echo "install_backup_timer: units current; meshforge-backup.timer active"
fi
exit 0
