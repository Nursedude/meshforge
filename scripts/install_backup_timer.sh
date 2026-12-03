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
# then, and always ends with the timer enabled + active — or says why not.
#
# The resource limits (MemoryMax, Nice, IO idle, staging off the /tmp tmpfs)
# live in the unit template, not here: templates/systemd/meshforge-backup.service.
#
# Exit: 0 installed/current + timer active · 1 failed (said) · 2 not root.
# MF_SYSTEMD_DIR / MF_TEMPLATES_DIR: test seams (unset in production).
set -u

INSTALL_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TEMPLATES="${MF_TEMPLATES_DIR:-$INSTALL_DIR/templates/systemd}"
UNIT_DIR="${MF_SYSTEMD_DIR:-/etc/systemd/system}"
UNITS=(meshforge-backup.service meshforge-backup.timer)

if [[ -z "${MF_SYSTEMD_DIR:-}" && "$(id -u)" -ne 0 ]]; then
    echo "install_backup_timer: needs root (sudo bash $0)" >&2
    exit 2
fi

changed=0
for u in "${UNITS[@]}"; do
    src="$TEMPLATES/$u"
    if [[ ! -f "$src" ]]; then
        echo "install_backup_timer: FAILED — template missing: $src" >&2
        exit 1
    fi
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
