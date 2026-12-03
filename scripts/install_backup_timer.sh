#!/bin/bash
# install_backup_timer.sh — install + arm the nightly fleet backup on THIS box.
#
# Operator 2026-12-03: "install the backup timer fleet-wide ... we need a limit
# on mem - keep it low - these are just rpi's". Until then only the SoT box ran
# meshforge-backup (a hand install); every peer's newest archive was months old.
#
# Callers: scripts/update.sh, and a per-box rollout
# (`ssh <box> sudo bash /opt/meshforge/scripts/install_backup_timer.sh`).
# provision_role.py --apply can also install units a role declares; to keep a
# box's timer OFF across all of them, set a deployment.json service_override.
#
# State machine (Fable r2: "never armed" and "disarmed on purpose" looked the
# same, so a FAILED first arm was never retried, and a mask was overwritten):
#   * a unit that is MASKED (a symlink to /dev/null) is never written or armed;
#   * ARMED marker absent  -> this installer never armed the timer here
#                             -> install + enable --now + verify active, THEN
#                                write the marker (a failure retries next run);
#   * marker present + timer enabled  -> keep units current, verify active;
#   * marker present + timer NOT enabled -> someone disarmed it: LEFT AS IS, said.
# A pending daemon-reload (NeedDaemonReload) is retried even with no file change.
#
# Memory cap: MemoryMax/MemoryHigh in the unit are a silent NO-OP where the
# cgroup memory controller is off (Pi firmware passes cgroup_disable=memory;
# cmdline.txt needs cgroup_enable=memory). Measured, and SAID on every run.
#
# The unit runs /opt/meshforge/scripts/fleet_backup.sh: a checkout that does
# not resolve to /opt/meshforge is refused.
#
# Raw `systemctl` here: a root bash installer with no Python import path;
# utils.service_check (the SSOT for Python callers) is not reachable.
#
# Exit: 0 armed/current, or left disarmed (said) · 1 failed (said) · 2 not root
#       · 3 wrong checkout location.
# Test seams: MF_SYSTEMD_DIR, MF_TEMPLATES_DIR, MF_STATE_DIR, MF_CGROUP_ROOT,
#             MF_INSTALL_DIR_OK.
set -u

INSTALL_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TEMPLATES="${MF_TEMPLATES_DIR:-$INSTALL_DIR/templates/systemd}"
UNIT_DIR="${MF_SYSTEMD_DIR:-/etc/systemd/system}"
STATE_DIR="${MF_STATE_DIR:-/var/lib/meshforge}"
ARMED="$STATE_DIR/backup-timer.armed"
CGROUP_ROOT="${MF_CGROUP_ROOT:-/sys/fs/cgroup}"
UNITS=(meshforge-backup.service meshforge-backup.timer)
TIMER=meshforge-backup.timer

say() { echo "install_backup_timer: $*"; }
fail() { echo "install_backup_timer: FAILED — $*" >&2; exit 1; }

if [[ -z "${MF_SYSTEMD_DIR:-}" && "$(id -u)" -ne 0 ]]; then
    echo "install_backup_timer: needs root (sudo bash $0)" >&2
    exit 2
fi
# compare RESOLVED paths: a symlinked /opt/meshforge is fine (r2)
if [[ "$INSTALL_DIR" != "$(readlink -f /opt/meshforge 2>/dev/null)" && -z "${MF_INSTALL_DIR_OK:-}" ]]; then
    echo "install_backup_timer: REFUSED — the unit runs /opt/meshforge/scripts/fleet_backup.sh," \
         "but this checkout is $INSTALL_DIR" >&2
    exit 3
fi
for u in "${UNITS[@]}"; do
    [[ -f "$TEMPLATES/$u" ]] || fail "template missing: $TEMPLATES/$u"
done
# a mask is a deliberate human act: never written over, never armed (r2)
for u in "${UNITS[@]}"; do
    if [[ -L "$UNIT_DIR/$u" && "$(readlink "$UNIT_DIR/$u")" == /dev/null ]]; then
        say "$u is MASKED on this box — LEFT AS IS (unmask: sudo systemctl unmask $u)"
        exit 0
    fi
done

memcap="memory cap ENFORCED"
if ! grep -qw memory "$CGROUP_ROOT/cgroup.controllers" 2>/dev/null; then
    memcap="memory cap NOT ENFORCED (no cgroup memory controller: add cgroup_enable=memory to cmdline.txt + reboot)"
fi

changed=0
for u in "${UNITS[@]}"; do
    if ! cmp -s "$TEMPLATES/$u" "$UNIT_DIR/$u"; then
        if ! cp -- "$TEMPLATES/$u" "$UNIT_DIR/$u.new" || ! mv -fT -- "$UNIT_DIR/$u.new" "$UNIT_DIR/$u"; then
            rm -f -- "$UNIT_DIR/$u.new"
            fail "cannot write $UNIT_DIR/$u"
        fi
        changed=1
    fi
done
what="units current"; [[ $changed -eq 1 ]] && what="units installed/updated"

if [[ $changed -eq 1 || "$(systemctl show -p NeedDaemonReload --value "${UNITS[@]}" 2>/dev/null | grep -c yes)" -gt 0 ]]; then
    systemctl daemon-reload || fail "daemon-reload (re-run to retry)"
fi

enabled=$(systemctl is-enabled "$TIMER" 2>/dev/null)
if [[ -e "$ARMED" && "$enabled" != "enabled" ]]; then
    say "${what}; $TIMER is '${enabled:-unknown}' on this box — LEFT AS IS" \
        "(re-arm: sudo systemctl enable --now $TIMER); $memcap"
    exit 0
fi
systemctl enable --now "$TIMER" >/dev/null 2>&1 || fail "cannot enable $TIMER (re-run to retry)"
state=$(systemctl is-active "$TIMER" 2>/dev/null)
[[ "$state" == "active" ]] || fail "$TIMER is '${state:-unknown}', not active (re-run to retry)"
if [[ ! -e "$ARMED" ]]; then
    { mkdir -p "$STATE_DIR" && date -u +%Y-%m-%dT%H:%M:%SZ > "$ARMED"; } \
        || fail "armed, but cannot record it in $ARMED (a later run could not tell a disarm)"
fi
say "${what}; $TIMER active; $memcap"
exit 0
