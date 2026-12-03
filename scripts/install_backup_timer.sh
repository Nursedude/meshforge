#!/bin/bash
# install_backup_timer.sh — install + arm the nightly fleet backup on THIS box.
#
# Operator 2026-12-03: "install the backup timer fleet-wide ... we need a limit
# on mem - keep it low - these are just rpi's". Until then only the SoT box ran
# meshforge-backup (a hand install); every peer's newest archive was months old.
#
# Callers: scripts/update.sh, and a per-box rollout
# (`ssh <box> sudo bash /opt/meshforge/scripts/install_backup_timer.sh`).
# provision_role.py --apply can also install units a role declares.
#
# The ROLE SSOT decides whether this box arms it — and provision_role makes
# the decision, not this script (timer review r4: re-interpreting its tokens
# here drifted; an unhonored override armed silently). One query:
#   provision_role.py --arm-decision meshforge-backup.timer
#     arm:<why>                    -> arm (external role / waiver noted)
#     keep-off:<state>             -> never armed; if the timer IS enabled
#                                     here that is a CONFLICT (exit 1, said) —
#                                     this installer never disables anything
#     refuse:override-not-honored  -> exit 1: fix the deployment.json override
#     arm:no-role                  -> operator 12-03 fleet-wide default, SAID
#   ANYTHING ELSE (the query failed, timed out, printed no verdict) -> NOT
#   armed, exit 1 with its stderr (r5: a failed query read as "no role" and
#   armed over a valid waiver). The installer arms ONLY on an explicit arm:*.
# Under bare root (cron / a unit) provision_role would look for deployment.json
# in /root: the query runs with SUDO_USER = the operator (first UID >= 1000,
# the same rule as fleet_backup.sh) when SUDO_USER is unset OR root (r4/r5).
#
# State machine (Fable r2: "never armed" and "disarmed on purpose" looked the
# same, so a FAILED first arm was never retried, and a mask was overwritten):
#   * a unit that is MASKED (a symlink to /dev/null, or an EMPTY unit file —
#     systemd reads both as masked) is never written or armed;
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
#             MF_INSTALL_DIR_OK, MF_ARM_DECISION (stands in for the query).
set -u

INSTALL_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TEMPLATES="${MF_TEMPLATES_DIR:-$INSTALL_DIR/templates/systemd}"
UNIT_DIR="${MF_SYSTEMD_DIR:-/etc/systemd/system}"
STATE_DIR="${MF_STATE_DIR:-/var/lib/meshforge}"
ARMED="$STATE_DIR/backup-timer.armed"
CGROUP_ROOT="${MF_CGROUP_ROOT:-/sys/fs/cgroup}"
UNITS=(meshforge-backup.service meshforge-backup.timer)
TIMER=meshforge-backup.timer

memcap=""
say() { echo "install_backup_timer: $*"; }
fail() { echo "install_backup_timer: FAILED — $*${memcap:+; $memcap}" >&2; exit 1; }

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
memcap="memory cap ENFORCED"
if ! grep -qw memory "$CGROUP_ROOT/cgroup.controllers" 2>/dev/null; then
    memcap="memory cap NOT ENFORCED (no cgroup memory controller: add cgroup_enable=memory to cmdline.txt + reboot)"
fi
for u in "${UNITS[@]}"; do
    [[ -f "$TEMPLATES/$u" ]] || fail "template missing: $TEMPLATES/$u"
done
# a mask is a deliberate human act: never written over, never armed (r2) —
# a /dev/null symlink, or an empty unit file (systemd reads both as masked; r3)
for u in "${UNITS[@]}"; do
    if [[ ( -L "$UNIT_DIR/$u" && "$(readlink "$UNIT_DIR/$u")" == /dev/null ) \
          || ( -f "$UNIT_DIR/$u" && ! -L "$UNIT_DIR/$u" && ! -s "$UNIT_DIR/$u" ) ]]; then
        say "$u is MASKED on this box — LEFT AS IS (unmask: sudo systemctl unmask $u); $memcap"
        exit 0
    fi
done
# provision_role DECIDES (r4); this script only acts on its verdict
if [[ -n "${MF_ARM_DECISION+x}" ]]; then
    decision="$MF_ARM_DECISION"
else
    q_user="${SUDO_USER:-}"
    [[ "$q_user" == "root" ]] && q_user=""      # fleet_backup.sh's rule (r5)
    if [[ -z "$q_user" && "$(id -u)" -eq 0 ]]; then
        q_user=$(getent passwd | awk -F: '$3 >= 1000 && $3 < 60000 {print $1; exit}')
    fi
    # no pipe: the query's OWN exit status decides; no bytecode written as root
    q_err=$(mktemp) || fail "mktemp"
    if q_out=$(cd "$INSTALL_DIR" && SUDO_USER="$q_user" PYTHONDONTWRITEBYTECODE=1 \
               timeout 30 python3 scripts/provision_role.py --arm-decision "$TIMER" 2>"$q_err"); then
        decision=${q_out##*$'\n'}
    else
        decision="query-failed:rc$?: $(tail -n 2 "$q_err" | tr '\n' ' ')"
    fi
    rm -f -- "$q_err"
fi
role_note=""
case "$decision" in
    keep-off:*)
        now=$(systemctl is-enabled "$TIMER" 2>/dev/null)
        act=$(systemctl is-active "$TIMER" 2>/dev/null)
        # anything but off is live: enabled-runtime/alias/linked/static/... or
        # started without enable (r5: only the literal "enabled" was caught)
        if [[ "$act" == "active" || ! "$now" =~ ^(disabled|masked|not-found|)$ ]]; then
            fail "CONFLICT: this box's role says $TIMER '${decision#keep-off:}' but the timer" \
                 "is '${now:-?}'/'${act:-?}' here — this installer never disables" \
                 "(disarm: sudo systemctl disable --now $TIMER)"
        fi
        say "this box's role says $TIMER '${decision#keep-off:}' — not armed (timer is '${now:-not installed}'); $memcap"
        exit 0 ;;
    refuse:*)
        fail "the role SSOT refuses to vouch: '${decision#refuse:}' — fix deployment.json" \
             "(a waiver needs a string 'reason' and a state of enabled|disabled|absent, keyed" \
             "$TIMER); nothing armed" ;;
    arm:role-enabled|arm:role-silent) ;;
    arm:waived-enabled) role_note=" (armed by a deployment.json waiver)" ;;
    arm:external-role)  role_note=" (external role — operator 2026-12-03 fleet-wide default applied)" ;;
    arm:no-role)        role_note=" (no role assigned — operator 2026-12-03 fleet-wide default applied)" ;;
    *)
        fail "no arm verdict from provision_role (${decision:-empty}) — NOT armed; re-run to retry" ;;
esac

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
        "(re-arm: sudo systemctl enable --now $TIMER); $memcap${role_note}"
    exit 0
fi
systemctl enable --now "$TIMER" >/dev/null 2>&1 || fail "cannot enable $TIMER (re-run to retry)"
state=$(systemctl is-active "$TIMER" 2>/dev/null)
[[ "$state" == "active" ]] || fail "$TIMER is '${state:-unknown}', not active (re-run to retry)"
if [[ ! -e "$ARMED" ]]; then
    { mkdir -p "$STATE_DIR" && date -u +%Y-%m-%dT%H:%M:%SZ > "$ARMED"; } \
        || fail "armed, but cannot record it in $ARMED (a later run could not tell a disarm)"
fi
say "${what}; $TIMER active; $memcap${role_note}"
exit 0
