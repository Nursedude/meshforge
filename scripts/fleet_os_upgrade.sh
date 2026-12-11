#!/bin/bash
# fleet_os_upgrade.sh — distro package upgrades across the fleet, deliberately.
#
# Born 2026-09-19 from a fleet-wide trixie/bookworm roll that was driven by
# hand. Everything that made that roll SAFE was reconstructed live, in a
# terminal, under time pressure; everything that made it SLOW was discovered
# the same way. This script is that session compiled down so the next one
# does not re-derive it.
#
# ⚠️ This script ACTS. It is not a menu item and must not become one: a
# fleet-wide apt path behind a keystroke is the 2026-07-24 shape (a sweep
# that restarted "every installed unit" started a service that was off BY
# DESIGN). The read-only surface is the TUI's Update Readiness screen and
# `scripts/fleet_platform.py show`. This is the knowing act.
#
# What the 09-19 roll taught, encoded here:
#
#   1. HOLDS ARE THE ONLY GUARD. meshtasticd is apt-mark held on every box
#      that has it, because published builds regress the USB (CH341) boxes
#      into firmware#10468. Several boxes carry the OBS alpha repo at
#      priority 500, so a hold that quietly vanished would put an ALPHA on
#      the fleet. `survey` proves the hold against a real simulation, and
#      `upgrade` re-checks it AFTER and shouts if it moved.
#
#   2. SIMULATE BEFORE INSTALLING. `apt-get -s full-upgrade` names removals.
#      On 09-19 every box planned exactly one (pcmanfm -> pcmanfm-pi, a Pi OS
#      rename). Unreviewed removals are refused unless --allow-removals.
#
#   3. RUN DETACHED ON THE REMOTE. An ssh drop must never interrupt a dpkg
#      transaction. The work runs under setsid+nohup writing markers to
#      /var/log/mf_osupgrade.log; this script polls that file.
#
#   4. NON-INTERACTIVE OR IT HANGS. DEBIAN_FRONTEND=noninteractive,
#      NEEDRESTART_MODE=l, and --force-confold so a conffile prompt cannot
#      block a detached run forever. confold KEEPS local edits.
#
#   5. THE WAN IS ~2 Mbps AND THE BOXES ARE LAN-LOCAL. 522 MB x 8 boxes over
#      the uplink is ~4 hours; seeding one box's /var/cache/apt/archives to
#      the others over LAN made it ~35 min. `seed` does that. Seed FROM an
#      idle box: on 09-19 seeding from a box that was itself upgrading drove
#      its load average to 6.9 and crawled.
#
#   6. VERIFY AFTER SETTLE, NOT AT FIRST ANSWER. A box that answers ssh 38 s
#      after reboot still has units starting; sampling then reported
#      meshforge-watchdog "inactive" when it was merely not-yet-started.
#      `reboot` waits, then reads NRestarts and the radio init line rather
#      than trusting is-active (which reads a false green while a unit
#      cycles -- 2026-09-14 lehua).
#
# Usage:
#   scripts/fleet_os_upgrade.sh survey [box...]      # READ-ONLY (default)
#   scripts/fleet_os_upgrade.sh seed <src> <dst>...  # LAN cache copy
#   scripts/fleet_os_upgrade.sh upgrade <box>...     # [--allow-removals]
#   scripts/fleet_os_upgrade.sh reboot <box>...      # serial, recovery measured
#
# No --all. Naming the boxes is the point: this is the knowing act.
#
# Exit: 0 all good; 1 a box failed or a hold moved; 2 nothing to act on.

set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=8)
LOG=/var/log/mf_osupgrade.log
ALLOW_REMOVALS=0
RC=0

. "$REPO/scripts/lib/fleet_hosts.sh"

die() { echo "ERROR: $*" >&2; exit 1; }

# ── remote helpers ───────────────────────────────────────────────────────
rsh() { timeout "${2:-60}" ssh "${SSH_OPTS[@]}" "$1" "${3:-true}" 2>/dev/null; }

all_hosts() {
    if fleet_hosts_resolve "$REPO"; then printf '%s\n' "$FLEET_HOSTS_LIST"
    elif [ -n "${FLEET_HOSTS_ERROR:-}" ]; then die "$FLEET_HOSTS_ERROR"  # r7f F6
    else die "no fleet_hosts list found; name boxes explicitly"; fi
}

# ── survey: read-only ────────────────────────────────────────────────────
do_survey() {
    local hosts=("$@") _list
    if [ ${#hosts[@]} -eq 0 ]; then
        # Resolve in THIS shell (r10): `die` inside `< <(all_hosts)` exited
        # only the subshell — a refused list became an empty survey, rc 0.
        _list="$(all_hosts)" || exit 1
        [ -n "$_list" ] || die "the fleet host list has no hosts; name boxes explicitly"
        mapfile -t hosts <<< "$_list"
    fi
    printf '%-20s %-9s %-6s %-5s %-8s %s\n' BOX BASE PEND REMV REBOOT HOLDS
    for h in "${hosts[@]}"; do
        out=$(timeout 300 ssh "${SSH_OPTS[@]}" "$h" '
            . /etc/os-release
            sudo apt-get update -qq >/dev/null 2>&1
            sudo apt-get -s full-upgrade 2>/dev/null > /tmp/mf_sim.txt
            i=$(grep -c "^Inst " /tmp/mf_sim.txt)
            r=$(grep -c "^Remv " /tmp/mf_sim.txt)
            rl=$(grep "^Remv " /tmp/mf_sim.txt | awk "{print \$2}" | tr "\n" "," | sed "s/,$//")
            hold=$(apt-mark showhold | tr "\n" "," | sed "s/,$//")
            rb=$([ -f /var/run/reboot-required ] && echo yes || echo no)
            echo "$VERSION_CODENAME|$i|$r|$rb|${hold:-none}|${rl:-none}"' 2>/dev/null)
        if [ -z "$out" ]; then
            printf '%-20s %s\n' "$h" "UNREACHABLE — state UNKNOWN, not 'fine'"; RC=1; continue
        fi
        IFS='|' read -r base pend remv rb hold rl <<<"$out"
        printf '%-20s %-9s %-6s %-5s %-8s %s\n' "$h" "$base" "$pend" "$remv" "$rb" "$hold"
        [ "$remv" != "0" ] && echo "                     removals: $rl"
    done
}

# ── seed: LAN cache copy ─────────────────────────────────────────────────
do_seed() {
    local src="$1"; shift
    [ $# -eq 0 ] && die "seed needs a source and at least one destination"
    local busy
    busy=$(rsh "$src" 30 'pgrep -c apt-get 2>/dev/null || echo 0')
    if [ "${busy:-0}" != "0" ]; then
        echo "WARNING: $src is running apt right now. Seeding from a busy box is slow"
        echo "         (09-19: load average hit 6.9 and the copy crawled). Prefer an idle box."
    fi
    for d in "$@"; do
        local t0 n; t0=$(date +%s)
        n=$(timeout 1800 ssh "${SSH_OPTS[@]}" "$src" 'sudo tar -C /var/cache/apt/archives --exclude=partial --exclude=lock -cf - . 2>/dev/null' \
            | timeout 1800 ssh "${SSH_OPTS[@]}" "$d" 'sudo tar -C /var/cache/apt/archives -xf - 2>/dev/null; ls /var/cache/apt/archives/*.deb 2>/dev/null | wc -l')
        if [ -z "$n" ]; then echo "seed $src -> $d FAILED"; RC=1
        else echo "seeded $d -> $n debs in $(( $(date +%s)-t0 ))s"; fi
    done
    echo "NOTE: a truncated .deb is harmless — apt checksum-verifies the cache and refetches."
}

# ── upgrade ──────────────────────────────────────────────────────────────
launch_upgrade() {
    local h="$1"
    # Clear any PRIOR run's log FIRST. The remote script truncates via
    # `exec >`, but the waiter polls for MF_UPGRADE_END and a stale marker
    # from a previous upgrade would be read as THIS run's result -- a
    # degraded state wearing a valid-looking value (honest_failure_modes #1).
    rsh "$h" 30 "sudo rm -f $LOG" >/dev/null 2>&1
    timeout 120 ssh "${SSH_OPTS[@]}" "$h" 'cat <<'"'"'EOS2'"'"' | sudo tee /usr/local/sbin/mf_osupgrade.sh >/dev/null
#!/bin/bash
LOG=/var/log/mf_osupgrade.log
exec >"$LOG" 2>&1
echo "MF_UPGRADE_START=$(date -Is) host=$(hostname)"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
apt-get update -qq
apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
rc=$?
echo "MF_UPGRADE_RC=$rc"
echo "MF_HOLD_AFTER=$(apt-mark showhold | tr "\n" " ")"
echo "MF_REBOOT_REQUIRED=$([ -f /var/run/reboot-required ] && echo yes || echo no)"
echo "MF_KERNEL_RUNNING=$(uname -r)"
echo "MF_UPGRADE_END=$(date -Is)"
EOS2
sudo chmod +x /usr/local/sbin/mf_osupgrade.sh
sudo setsid nohup /usr/local/sbin/mf_osupgrade.sh >/dev/null 2>&1 < /dev/null &
sleep 2' >/dev/null 2>&1
}

# How long to wait for ONE launched box's MF_UPGRADE_END before calling its
# state UNKNOWN. 09-19's slowest box (a Pi4, ~520 MB from a seeded cache)
# finished well inside this; a box past it is not "still fine", it is a
# box nobody can vouch for — say so and move on to the others.
UPGRADE_DEADLINE_S="${MF_UPGRADE_DEADLINE_S:-7200}"

do_upgrade() {
    [ $# -eq 0 ] && die "upgrade needs at least one box"
    local -a holds_before=() launched=()
    for h in "$@"; do
        local sim remv rl hold
        sim=$(timeout 300 ssh "${SSH_OPTS[@]}" "$h" '
            sudo apt-get update -qq >/dev/null 2>&1
            sudo apt-get -s full-upgrade 2>/dev/null > /tmp/mf_sim.txt; s=$?
            echo "$(grep -c "^Remv " /tmp/mf_sim.txt)|$(grep "^Remv " /tmp/mf_sim.txt | awk "{print \$2}" | tr "\n" "," | sed "s/,$//")|$(apt-mark showhold | tr "\n" "," | sed "s/,$//")|$s"' 2>/dev/null)
        [ -z "$sim" ] && { echo "$h: UNREACHABLE — skipping"; RC=1; continue; }
        local sim_rc
        IFS='|' read -r remv rl hold sim_rc <<<"$sim"
        # A failed simulation leaves an empty file, which grep-counts as 0
        # removals; the detached run would then remove whatever it planned
        # (review 2026-09-22 residual 5). No plan seen = no launch.
        if [ "$sim_rc" != "0" ]; then
            echo "$h: REFUSING — apt-get -s full-upgrade simulation failed (rc=${sim_rc:-none}); removals unknown"
            RC=1; continue
        fi
        holds_before+=("$h=$hold")
        if [ "$remv" != "0" ] && [ "$ALLOW_REMOVALS" != "1" ]; then
            echo "$h: REFUSING — plan removes $remv package(s): $rl"
            echo "     Review them, then re-run with --allow-removals."
            RC=1; continue
        fi
        echo "$h: launching (removals=$remv, holds=$hold)"
        if launch_upgrade "$h"; then
            launched+=("$h")
        else
            echo "  !! $h: launch failed — upgrade state UNKNOWN (it may or may not have started)"
            RC=1
        fi
    done

    # Wait ONLY on boxes this run launched. Until 2026-09-22 this looped over
    # every box NAMED: a refused box was polled forever, or — if an earlier
    # run's log was still on it (launch_upgrade is what clears it, and a
    # refused box never gets there) — its stale MF_UPGRADE_RC=0 was reported
    # as THIS run's success. And with no deadline, one box that never wrote
    # its marker hung the whole script (review 2026-09-22, Opus 5.5).
    [ ${#launched[@]} -eq 0 ] && { echo; echo "nothing launched."; return; }
    echo; echo "=== waiting for completion (${launched[*]}) ==="
    for h in "${launched[@]}"; do
        local deadline=$(( $(date +%s) + UPGRADE_DEADLINE_S ))
        # Wait on the LAST marker the remote writes, never MF_UPGRADE_RC: the
        # remote runs `apt-mark showhold` between the RC line and the
        # MF_HOLD_AFTER line, and on 12-11 (lehua, Zero 2W) the reader landed
        # in that gap, read an empty hold and cried "HOLD CHANGED ... now ''"
        # while the hold was intact. The RC line alone is not a finished run.
        until rsh "$h" 20 "sudo grep -q MF_UPGRADE_END $LOG" 2>/dev/null; do
            if [ "$(date +%s)" -ge "$deadline" ]; then
                echo "  !! $h: no MF_UPGRADE_END after ${UPGRADE_DEADLINE_S}s — state UNKNOWN."
                echo "     Check it by hand: ssh $h sudo tail $LOG"
                RC=1; continue 2
            fi
            sleep 30
        done
        local res rc_h hold_after before
        res=$(rsh "$h" 20 "sudo grep -E 'MF_UPGRADE_RC|MF_HOLD_AFTER|MF_REBOOT_REQUIRED|MF_KERNEL_RUNNING' $LOG")
        rc_h=$(echo "$res" | grep -oP 'MF_UPGRADE_RC=\K[0-9]+')
        hold_after=$(echo "$res" | grep -oP 'MF_HOLD_AFTER=\K.*' | tr -s ' ' | sed 's/ $//' | tr ' ' ',')
        echo "$h: $(echo "$res" | tr '\n' ' ')"
        [ "$rc_h" != "0" ] && { echo "  !! $h upgrade rc=$rc_h"; RC=1; }
        for b in "${holds_before[@]}"; do
            before="${b#*=}"; [ "${b%%=*}" = "$h" ] || continue
            if [ "$before" != "none" ] && [ "$hold_after" != "$before" ]; then
                echo "  !! HOLD CHANGED on $h: was '$before', now '$hold_after'"
                echo "     A vanished meshtasticd hold means the next upgrade can land an alpha."
                RC=1
            fi
        done
    done
}

# ── reboot: serial, verified ─────────────────────────────────────────────
# Recovery = the box answers on a NEW boot_id, rnsd owns @rns (where rnsd
# exists), and the same services are running as before. Polled to those
# criteria with timings, not judged after a fixed settle: on 09-19 a box
# sampled at 38 s read meshforge-watchdog "inactive" that was merely late.
#
# No reboot-required gate. On 2026-10-25 /var/run/reboot-required was absent
# on all 10 boxes after 71-121 upgrades incl. firmware -- on Pi OS only
# unattended-upgrades writes it, and only for kernels -- so the old gate
# skipped every box. Naming the box is the decision; the marker is shown.
# Polls, each 10 s sleep + up to 60 s of bounded ssh: >= 15 min, ~100 min
# worst case on a box that answers but never recovers (moc took 154 s 10-25).
REBOOT_POLLS="${MF_REBOOT_POLLS:-90}"

# Active services, system + user. Noise excluded: desktop/session daemons that
# start on demand (colord read as "lost" on moc 10-25; polkit on kiai 12-03 --
# static + D-Bus activated, so "active before" only meant something had asked),
# one-shot timers' services, and this roll's own units. polkit leaves the
# snapshot but NOT the verdict: POLKIT_CMD below proves it activates.
# Each leg prints <leg>:FAIL when it cannot answer, so a half-failed snapshot
# can never pass as a smaller healthy one (review of e37da0ca: a failed system
# leg left only user units, read RECOVERED, and dropped the rnsd check).
SNAP_CMD='{ systemctl list-units --type=service --state=active --no-legend --plain || echo FAIL; } | awk "{print \"sys:\"\$1}"; { systemctl --user list-units --type=service --state=active --no-legend --plain 2>/dev/null || echo FAIL; } | awk "{print \"usr:\"\$1}"'
SNAP_NOISE='(user@|user-runtime-dir@|systemd-|getty@|serial-getty@|apt-daily|man-db|e2scrub|fstrim|logrotate|dpkg-db-backup|packagekit|fwupd|plymouth|rpi-eeprom-update|sshd-session|pipewire|wireplumber|filter-chain|gvfs|xdg-|at-spi|dconf|obex|pulse|gnome|kanshi|colord|:polkit\.service$|dbus\.service$|run-.*\.service)'
# polkit FUNCTION, not presence. pkaction asks polkitd over D-Bus, which
# activates it. Where the pkexec desktop launcher is installed
# (assets/org.meshforge.policy; measured 12-03: 3 of 11 boxes, the desktop ones)
# the check is the launcher's OWN action id + the pkexec binary -- a bare
# pkaction listing passes with the policy or pkexec gone (review 12-03).
# pkaction ships in polkitd, so ABSENT means polkitd is not installed.
POLKIT_CMD='command -v pkaction >/dev/null 2>&1 || { echo POLKIT=ABSENT; exit 0; }; if [ -f /usr/share/polkit-1/actions/org.meshforge.policy ]; then timeout 20 pkaction --action-id org.meshforge.run >/dev/null 2>&1; r=$?; command -v pkexec >/dev/null 2>&1 && x=yes || x=no; echo "POLKIT_LAUNCHER_RC=$r PKEXEC=$x"; else timeout 20 pkaction >/dev/null 2>&1; echo "POLKIT_RC=$?"; fi'

# polkit's state BEFORE the reboot, as a token line: systemctl always prints
# a word (`inactive` rc 3, unknown unit `inactive` rc 4), so a missing or
# empty PKB line means the READ failed, never "was not running".
PKB_CMD='echo "PKB=$(systemctl is-active polkit 2>/dev/null)"'
pk_before_of() { rsh "$1" 20 "$PKB_CMD" | grep -E '^PKB=' | tail -n1 | sed 's/^PKB=//'; }

# Sets pk_ok (1 = pass) and pk_line for host $1; $2 = pk_before_of BEFORE the
# reboot. Up to 3 tries: D-Bus activation on a box still settling can be
# slow. Only the POLKIT token line is read, so profile noise on a
# non-interactive ssh cannot turn a healthy answer into UNKNOWN.
polkit_verdict() {
    local h="$1" before="$2" pk try
    pk_ok=0
    for try in 1 2 3; do
        pk=$(rsh "$h" 40 "$POLKIT_CMD" | grep -E '^POLKIT' | tail -n1)
        case "$pk" in
            POLKIT=ABSENT)
                # deterministic: retrying cannot change it
                case "$before" in
                    active|activating|reloading|deactivating)
                        pk_line="polkit: GONE — polkit.service was $before before the reboot, pkaction is missing now" ;;
                    "")
                        pk_line="polkit: UNKNOWN — pkaction is missing and the pre-reboot polkit state was not observed" ;;
                    *)
                        pk_ok=1; pk_line="polkit: not installed (was '$before' before the reboot)" ;;
                esac
                return ;;
            POLKIT_RC=0)
                pk_ok=1; pk_line="polkit: activates (pkaction rc 0)"; return ;;
            "POLKIT_LAUNCHER_RC=0 PKEXEC=yes")
                pk_ok=1; pk_line="polkit: launcher action org.meshforge.run resolves, pkexec present"; return ;;
            POLKIT_RC=124|"POLKIT_LAUNCHER_RC=124 "*)
                pk_line="polkit: did NOT activate — no answer from polkitd within 20 s" ;;
            POLKIT_LAUNCHER_RC=*)
                pk_line="polkit: pkexec launcher BROKEN here (${pk#POLKIT_})" ;;
            POLKIT_RC=*)
                pk_line="polkit: did NOT activate (pkaction rc ${pk#POLKIT_RC=})" ;;
            *)
                pk_line="polkit: UNKNOWN — the check did not answer" ;;
        esac
        [ "$try" -lt 3 ] && sleep 10
    done
}
# EVERY @rns/ listener's owner, comma-joined: rnsd holds two rows and ss row
# order is not a contract, so judging the first row let a squatter on the
# other one pass (review 2026-10-25). Recovered only when this is exactly rnsd.
RNS_OWNER_CMD='sudo -n true 2>/dev/null || { echo SUDO_REFUSED; exit 0; }; sudo -n ss -xnpl 2>/dev/null | grep "@rns/" | grep -oE "\(\"[^\"]+\"" | tr -d "(\"" | sort -u | paste -sd,'

snap() { rsh "$1" 30 "$SNAP_CMD" | grep -vE "$SNAP_NOISE" | sort; }

do_reboot() {
    [ $# -eq 0 ] && die "reboot needs at least one box"
    for h in "$@"; do
        local need old t0 nb pre post has_rns owner t_ssh t_rns t_set pk_before pk_ok pk_line
        old=$(rsh "$h" 20 'cat /proc/sys/kernel/random/boot_id')
        [ -z "$old" ] && { echo "SKIP $h — unreachable, state UNKNOWN"; RC=1; continue; }
        need=$(rsh "$h" 20 '[ -f /var/run/reboot-required ] && echo yes || echo no')
        # SNAP_NOISE drops polkit from the comparison, so keep its raw state:
        # "was running, now its tools are gone" must not read "not installed".
        pk_before=$(pk_before_of "$h")
        pre=$(snap "$h")
        # An empty snapshot is a FAILED observation, not "no services": empty
        # pre == empty post read as RECOVERED and turned the rnsd check off
        # (review 2026-10-25, Fable). No baseline = no reboot.
        if [ -z "$pre" ] || grep -q ':FAIL$' <<<"$pre"; then
            echo "SKIP $h — service snapshot failed, state UNKNOWN; not rebooting"; RC=1; continue
        fi
        has_rns=0; grep -q '^sys:rnsd\.service$' <<<"$pre" && has_rns=1
        echo "--- $h: rebooting (reboot-required marker: ${need:-?}; $(grep -c . <<<"$pre") services; rnsd: $([ $has_rns = 1 ] && echo yes || echo no)) ---"
        t0=$(date +%s)
        rsh "$h" 20 'sudo systemctl reboot' >/dev/null 2>&1
        sleep 20
        t_ssh=""; t_rns=""; t_set=""; owner=""
        for _ in $(seq 1 "$REBOOT_POLLS"); do
            nb=$(rsh "$h" 15 'cat /proc/sys/kernel/random/boot_id')
            if [ -n "$nb" ] && [ "$nb" != "$old" ]; then
                [ -z "$t_ssh" ] && t_ssh=$(( $(date +%s)-t0 ))
                if [ $has_rns = 1 ] && [ -z "$t_rns" ]; then
                    owner=$(rsh "$h" 15 "$RNS_OWNER_CMD")
                    [ "$owner" = rnsd ] && t_rns=$(( $(date +%s)-t0 ))
                fi
                post=$(snap "$h")
                [ -z "$t_set" ] && [ -n "$post" ] && [ "$post" = "$pre" ] && t_set=$(( $(date +%s)-t0 ))
                [ -n "$t_set" ] && { [ $has_rns = 0 ] || [ -n "$t_rns" ]; } && break
            fi
            sleep 10
        done
        if [ -z "$t_ssh" ]; then
            echo "!! $h DID NOT RETURN — state UNKNOWN"; RC=1; continue
        fi
        polkit_verdict "$h" "$pk_before"
        if [ -n "$t_set" ] && { [ $has_rns = 0 ] || [ -n "$t_rns" ]; } && [ "$pk_ok" = 1 ]; then
            echo "  RECOVERED ssh=+${t_ssh}s rns=+${t_rns:-n/a}s services=+${t_set}s"
            echo "  $pk_line"
        else
            echo "  !! $h NOT RECOVERED (ssh=+${t_ssh}s)"
            echo "     $pk_line"
            if [ $has_rns = 1 ] && [ -z "$t_rns" ]; then
                if [ "$owner" = SUDO_REFUSED ]; then
                    echo "     @rns owner: UNOBSERVABLE — sudo -n refused on $h; do NOT restart rnsd on this evidence"
                else
                    echo "     @rns owner: '${owner:-none}' — must be rnsd (#69)"
                fi
            fi
            if [ -z "$t_set" ]; then
                echo "     service set differs from before the reboot (< before, > after):"
                diff <(echo "$pre") <(echo "$post") | grep '^[<>]' | sed 's/^/       /'
                echo "     A service that was started by hand and is disabled at boot is"
                echo "     an operator decision -- do not restore it blindly."
            fi
            RC=1
        fi
        timeout 60 ssh "${SSH_OPTS[@]}" "$h" '
            echo "  kernel=$(uname -r)  reboot_required=$([ -f /var/run/reboot-required ] && echo STILL_YES || echo no)"
            for u in meshtasticd rnsd meshforge-map meshforge-watchdog meshforge-gateway; do
              systemctl cat $u >/dev/null 2>&1 && echo "  $u=$(systemctl is-active $u) NRestarts=$(systemctl show -p NRestarts --value $u)"
            done
            echo "  failed units: $(systemctl --failed --no-legend --plain | awk "{print \$1}" | tr "\n" " ")"
            # rnstatus is often ONLY in ~/.local/bin, which is NOT on the
            # non-interactive ssh PATH (live-caught on kiai 2026-09-19: bare
            # `rnstatus` returned 127 -- "command not found" -- which reads
            # like a status code and is not one. An instrument that could not
            # RUN must say UNKNOWN, never emit a number a reader will skim as
            # a verdict.)
            if systemctl cat rnsd >/dev/null 2>&1; then
              rs=$(command -v rnstatus 2>/dev/null || true)
              [ -z "$rs" ] && [ -x "$HOME/.local/bin/rnstatus" ] && rs="$HOME/.local/bin/rnstatus"
              [ -z "$rs" ] && [ -x /usr/local/bin/rnstatus ] && rs=/usr/local/bin/rnstatus
              if [ -n "$rs" ]; then timeout 10 "$rs" >/dev/null 2>&1; echo "  rnstatus_rc=$? (via $rs)"
              else echo "  rnstatus=UNKNOWN - binary not found; RNS NOT verified here"; fi
            fi
            systemctl cat meshtasticd >/dev/null 2>&1 && echo "  radio: $(sudo journalctl -u meshtasticd -b --no-pager 2>/dev/null | grep -oE "init result [0-9-]+|init success" | tail -2 | tr "\n" " ")"
        ' 2>/dev/null
    done
}

# ── dispatch ─────────────────────────────────────────────────────────────
MODE="${1:-survey}"; shift 2>/dev/null || true
ARGS=()
for a in "$@"; do
    case "$a" in
        --allow-removals) ALLOW_REMOVALS=1 ;;
        -*) die "unknown flag: $a" ;;
        *) ARGS+=("$a") ;;
    esac
done

case "$MODE" in
    survey)  do_survey "${ARGS[@]+"${ARGS[@]}"}" ;;
    seed)    do_seed "${ARGS[@]+"${ARGS[@]}"}" ;;
    upgrade) do_upgrade "${ARGS[@]+"${ARGS[@]}"}" ;;
    reboot)  do_reboot "${ARGS[@]+"${ARGS[@]}"}" ;;
    *) die "usage: $0 {survey|seed|upgrade|reboot} [box...] [--allow-removals]" ;;
esac
exit $RC
