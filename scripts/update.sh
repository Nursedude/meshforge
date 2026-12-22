#!/bin/bash
#
# MeshForge Quick Update Script
#
# Updates an existing MeshForge installation in-place.
# Preserves all configuration and user data.
#
# Usage:
#   cd /opt/meshforge && sudo ./scripts/update.sh
#   sudo ./scripts/update.sh              # from any directory
#   sudo ./scripts/update.sh --branch alpha  # update to specific branch
#
# What it does:
#   1. Fetches latest code from GitHub
#   2. Updates Python dependencies if changed
#   3. Reinstalls desktop integration (icons/launchers)
#   4. Updates systemd service files (rnsd, meshforge, the *-user.service
#      templates a copier may deploy). Templates their installer RENDERS
#      (nomadnet, meshchatx: `# MF-DEPLOY: rendered`) are NOT refreshed here —
#      Software Updates > User Unit Templates shows which are stale.
#   5. Preserves: /etc/meshforge/, ~/.config/meshforge/, radio configs
#
# What it does NOT do:
#   - Reinstall meshtasticd or rnsd (use install_noc.sh for that)
#   - Modify radio configurations
#   - Touch message queue or user settings
#

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

# Defaults
INSTALL_DIR="/opt/meshforge"
BRANCH=""
SKIP_DESKTOP=false
SKIP_DEPS=false

# Kept for the post-pull self re-exec (lib/update_reexec.sh).
_MF_ORIG_ARGS=("$@")

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --branch|-b)
            BRANCH="$2"
            shift 2
            ;;
        --skip-desktop)
            SKIP_DESKTOP=true
            shift
            ;;
        --skip-deps)
            SKIP_DEPS=true
            shift
            ;;
        --help|-h)
            echo "MeshForge Update Script"
            echo ""
            echo "Usage: sudo $0 [options]"
            echo ""
            echo "Options:"
            echo "  --branch, -b BRANCH   Update to specific branch (default: current)"
            echo "  --skip-desktop        Skip desktop integration update"
            echo "  --skip-deps           Skip Python dependency update"
            echo "  --help, -h            Show this help"
            echo ""
            echo "Examples:"
            echo "  sudo $0                    # Update current branch"
            echo "  sudo $0 -b alpha           # Switch to alpha branch"
            echo "  sudo $0 -b main            # Switch to main branch"
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            echo "Use --help for usage"
            exit 1
            ;;
    esac
done

echo -e "${CYAN}"
echo "╔═══════════════════════════════════════════════════════════╗"
echo "║              MeshForge Quick Update                       ║"
echo "╚═══════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# Check root
if [[ $EUID -ne 0 ]]; then
    echo -e "${RED}Error: This script must be run as root${NC}"
    echo "Please run: sudo $0"
    exit 1
fi

# Find installation
if [[ ! -d "$INSTALL_DIR" ]] && [[ ! -L "$INSTALL_DIR" ]]; then
    # Try current directory
    if [[ -f "./src/launcher_tui/main.py" ]]; then
        INSTALL_DIR="$(pwd)"
    else
        echo -e "${RED}Error: MeshForge not found at $INSTALL_DIR${NC}"
        echo "Run this script from your MeshForge directory, or install first with:"
        echo "  sudo bash scripts/install_noc.sh"
        exit 1
    fi
fi

cd "$INSTALL_DIR"

# Resolve symlinks
INSTALL_DIR="$(pwd -P)"
echo -e "Installation: ${GREEN}$INSTALL_DIR${NC}"

# Get current state
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
CURRENT_COMMIT=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
# Re-executed after updating itself: count changes from where the FIRST run
# started, or the second run reports "Already up to date" for a real update.
if [[ -n "${MESHFORGE_UPDATE_FROM:-}" ]] \
        && git cat-file -e "${MESHFORGE_UPDATE_FROM}^{commit}" 2>/dev/null; then
    CURRENT_COMMIT="$MESHFORGE_UPDATE_FROM"
fi
echo -e "Current branch: ${CYAN}$CURRENT_BRANCH${NC} ($CURRENT_COMMIT)"

# ─────────────────────────────────────────────────────────────────
# Step 1: Fetch updates
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}[1/5] Fetching updates...${NC}"

git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null || true

if ! git fetch origin 2>&1; then
    echo -e "${YELLOW}Warning: Could not fetch from origin${NC}"
    echo "Check your network connection"
fi

# Switch branch if requested
if [[ -n "$BRANCH" ]] && [[ "$BRANCH" != "$CURRENT_BRANCH" ]]; then
    echo -e "Switching to branch: ${GREEN}$BRANCH${NC}"

    # Check if branch exists
    if git show-ref --verify --quiet "refs/remotes/origin/$BRANCH"; then
        git checkout "$BRANCH" 2>/dev/null || git checkout -b "$BRANCH" "origin/$BRANCH"
        CURRENT_BRANCH="$BRANCH"
    else
        echo -e "${RED}Error: Branch '$BRANCH' not found${NC}"
        echo "Available branches:"
        git branch -r | grep -v HEAD | sed 's/origin\//  /'
        exit 1
    fi
fi

# Pull updates
echo "Pulling latest changes..."
if git pull origin "$CURRENT_BRANCH" 2>&1; then
    NEW_COMMIT=$(git rev-parse --short HEAD)
    if [[ "$CURRENT_COMMIT" != "$NEW_COMMIT" ]]; then
        echo -e "${GREEN}Updated: $CURRENT_COMMIT → $NEW_COMMIT${NC}"

        # Show what changed
        echo ""
        echo "Recent changes:"
        git log --oneline "$CURRENT_COMMIT..$NEW_COMMIT" 2>/dev/null | head -10
    else
        echo -e "${GREEN}Already up to date${NC}"
    fi
else
    echo -e "${YELLOW}Warning: Pull failed, continuing with current code${NC}"
fi

# The pull may have replaced THIS script; bash would keep running the old text
# (MeshAnchor #151 re-test). Re-run the new one, once.
# shellcheck source=lib/update_reexec.sh
. "$INSTALL_DIR/scripts/lib/update_reexec.sh"
mf_reexec_if_self_changed "$CURRENT_COMMIT" "$(git rev-parse --short HEAD)" \
    "$INSTALL_DIR" scripts/update.sh "${_MF_ORIG_ARGS[@]}"

# ─────────────────────────────────────────────────────────────────
# Step 2: Update Python dependencies
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}[2/5] Checking Python dependencies...${NC}"

if [[ "$SKIP_DEPS" == "true" ]]; then
    echo -e "${YELLOW}Skipped (--skip-deps)${NC}"
else
    VENV_DIR="$INSTALL_DIR/venv"

    if [[ -d "$VENV_DIR" ]]; then
        # Check if requirements.txt changed
        REQ_HASH=$(md5sum requirements.txt 2>/dev/null | cut -d' ' -f1)
        CACHED_HASH=""
        if [[ -f "$VENV_DIR/.requirements_hash" ]]; then
            CACHED_HASH=$(cat "$VENV_DIR/.requirements_hash")
        fi

        if [[ "$REQ_HASH" != "$CACHED_HASH" ]]; then
            echo "Requirements changed, updating..."
            "$VENV_DIR/bin/pip" install -q --upgrade pip
            "$VENV_DIR/bin/pip" install -q -r requirements.txt
            echo "$REQ_HASH" > "$VENV_DIR/.requirements_hash"
            echo -e "${GREEN}Dependencies updated${NC}"
        else
            echo -e "${GREEN}Dependencies up to date${NC}"
        fi
    else
        echo -e "${YELLOW}No venv found, skipping dependency update${NC}"
        echo "Run install_noc.sh to set up Python environment"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# Step 3: Update desktop integration
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}[3/5] Updating desktop integration...${NC}"

if [[ "$SKIP_DESKTOP" == "true" ]]; then
    echo -e "${YELLOW}Skipped (--skip-desktop)${NC}"
elif [[ -f "$INSTALL_DIR/scripts/install-desktop.sh" ]]; then
    bash "$INSTALL_DIR/scripts/install-desktop.sh" 2>&1 | grep -E "^(Installing|Updated|✓)" || true
    echo -e "${GREEN}Desktop integration updated${NC}"
else
    echo -e "${YELLOW}Desktop script not found, skipping${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Step 4: Update service files
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}[4/5] Updating systemd service files...${NC}"

SVC_UPDATED=false

# Update meshforge.service from repo template (if it exists in /etc/systemd/system/)
if [[ -f /etc/systemd/system/meshforge.service ]] && [[ -f "$INSTALL_DIR/scripts/meshforge.service" ]]; then
    # Never replace a unit that runs a DIFFERENT PROGRAM under the same name
    # (2026-10-21: the TUI launcher's unit overwrote the running NOC
    # orchestrator's; the next restart crash-looped it 2,172 times).
    sp_rc=0
    sp_out="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$INSTALL_DIR/src" timeout 30 python3 -m utils.user_unit_templates same-program /etc/systemd/system/meshforge.service "$INSTALL_DIR/scripts/meshforge.service" 2>/dev/null)" || sp_rc=$?
    if [[ $sp_rc -eq 0 ]]; then
        cp "$INSTALL_DIR/scripts/meshforge.service" /etc/systemd/system/meshforge.service
        echo -e "  ${GREEN}✓ meshforge.service updated${NC}"
        SVC_UPDATED=true
    else
        echo -e "  ${YELLOW}⚠ meshforge.service NOT replaced — installed vs template: ${sp_out:-same-program check could not run (rc=$sp_rc)}; decide which program owns the name, then install it by hand${NC}"
    fi
fi

# Update rnsd.service (system-level) if it exists
if [[ -f /etc/systemd/system/rnsd.service ]]; then
    RNSD_BIN=$(command -v rnsd 2>/dev/null || echo "/usr/local/bin/rnsd")
    # Only update if the current service lacks crash-loop protection
    if ! grep -q "StartLimitBurst" /etc/systemd/system/rnsd.service 2>/dev/null; then
        cat > /etc/systemd/system/rnsd.service << RNSD_SVC
[Unit]
Description=Reticulum Network Stack Daemon
Documentation=https://reticulum.network
After=network-online.target
Wants=network-online.target

# Stop crash-looping after 5 failures in 60 seconds
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=root
ExecStart=${RNSD_BIN} --service
Restart=on-failure
RestartSec=5

StandardOutput=journal
StandardError=journal
SyslogIdentifier=rnsd

[Install]
WantedBy=multi-user.target
RNSD_SVC
        echo -e "  ${GREEN}✓ rnsd.service updated (added crash-loop protection)${NC}"
        SVC_UPDATED=true
    else
        echo -e "  ${GREEN}✓ rnsd.service already current${NC}"
    fi
fi

# Deploy the rnsd IPv6-DAD wait drop-in. Without it, RNS AutoInterface binds a
# still-`tentative` fe80 address at boot and rnsd exits 255 (root cause
# becd34cb, 2026-09-10). It was hand-deployed until 2026-09-26, and one fleet box
# never got it — that box crashed on its 2026-09-26 reboot. Written only when
# the content differs, then picked up by the daemon-reload below. rnsd is NOT
# restarted here: the gate acts at rnsd's next start, and a restart just to
# apply it would open the #69 race window for nothing.
RNSD_LL_TMPL="$INSTALL_DIR/templates/systemd/rnsd.service.d/10-wait-for-ipv6-ll.conf"
RNSD_LL_DST="/etc/systemd/system/rnsd.service.d/10-wait-for-ipv6-ll.conf"
if [[ -f /etc/systemd/system/rnsd.service && -f "$RNSD_LL_TMPL" ]]; then
    # The template names /opt/meshforge; follow a checkout that lives elsewhere.
    RNSD_LL_BODY="$(sed "s#/opt/meshforge/#${INSTALL_DIR}/#g" "$RNSD_LL_TMPL")"
    # A box carrying BOTH checkouts (MeshForge + MeshAnchor) must not flip the
    # file between the two on every update: an installed copy that differs only
    # in which checkout's wait_for_ipv6_ll.sh it runs, where that script exists
    # and is executable, is current. Any other difference is rewritten.
    RNSD_LL_NORM='s#^ExecStartPre=[^ ]*/scripts/wait_for_ipv6_ll\.sh#ExecStartPre=@WAIT@#'
    RNSD_LL_CUR="$(sed -nE 's#^ExecStartPre=([^ ]*/scripts/wait_for_ipv6_ll\.sh).*#\1#p' "$RNSD_LL_DST" 2>/dev/null)"
    if [[ -f "$RNSD_LL_DST" && -n "$RNSD_LL_CUR" && -x "$RNSD_LL_CUR" \
          && "$(sed -E "$RNSD_LL_NORM" "$RNSD_LL_DST")" == "$(printf '%s\n' "$RNSD_LL_BODY" | sed -E "$RNSD_LL_NORM")" ]]; then
        echo -e "  ${GREEN}✓ rnsd IPv6-DAD wait drop-in already current (runs ${RNSD_LL_CUR})${NC}"
    elif [[ "$(cat "$RNSD_LL_DST" 2>/dev/null)" != "$RNSD_LL_BODY" ]]; then
        mkdir -p "$(dirname "$RNSD_LL_DST")"
        printf '%s\n' "$RNSD_LL_BODY" > "$RNSD_LL_DST"
        chmod 644 "$RNSD_LL_DST"
        echo -e "  ${GREEN}✓ rnsd IPv6-DAD wait drop-in installed (applies at rnsd's next start)${NC}"
        SVC_UPDATED=true
    else
        echo -e "  ${GREEN}✓ rnsd IPv6-DAD wait drop-in already current${NC}"
    fi
fi

# Deploy the meshtasticd NTP-sync wait drop-in. Portduino meshtasticd rates its
# clock ONCE at startup from `timedatectl`; started before NTP sync it stamps
# every received packet rx_time 0 and no node's lastHeard ever advances (moc4:
# 0 of 374 online for 5.8 days, 2026-10-02). Written only when the content
# differs. meshtasticd is NOT restarted here: the gate acts at its next start,
# and a box that is already running synced is healthy — check with
# `num_online_nodes` in its journal, and restart only one that reads 0.
MTD_NTP_TMPL="$INSTALL_DIR/templates/systemd/meshtasticd.service.d/20-wait-for-ntp-sync.conf"
MTD_NTP_DST="/etc/systemd/system/meshtasticd.service.d/20-wait-for-ntp-sync.conf"
if [[ -f "$MTD_NTP_TMPL" ]] && [[ -f /etc/systemd/system/meshtasticd.service \
      || -f /lib/systemd/system/meshtasticd.service \
      || -f /usr/lib/systemd/system/meshtasticd.service ]]; then
    # The template names /opt/meshforge; follow a checkout that lives elsewhere.
    MTD_NTP_BODY="$(sed "s#/opt/meshforge/#${INSTALL_DIR}/#g" "$MTD_NTP_TMPL")"
    if [[ "$(cat "$MTD_NTP_DST" 2>/dev/null)" != "$MTD_NTP_BODY" ]]; then
        mkdir -p "$(dirname "$MTD_NTP_DST")"
        printf '%s\n' "$MTD_NTP_BODY" > "$MTD_NTP_DST"
        chmod 644 "$MTD_NTP_DST"
        echo -e "  ${GREEN}✓ meshtasticd NTP-sync wait drop-in installed (applies at meshtasticd's next start)${NC}"
        SVC_UPDATED=true
    else
        echo -e "  ${GREEN}✓ meshtasticd NTP-sync wait drop-in already current${NC}"
    fi
fi

# Deploy the meshtasticd log filter drop-in. Drops the two highest-volume lines
# ("Packet History - insert", "Sort took": 33-51% of meshtasticd's journal on
# the LongFast boxes, read by nothing in MeshForge) while LogLevel stays info,
# because our detectors read INFO lines. LogFilterPatterns= needs systemd >= 253
# (moc4 runs 252), so older boxes are skipped and told so. meshtasticd is NOT
# restarted here: the filter applies at its next start (measured 2026-10-13: a
# daemon-reload alone does not apply it).
MTD_LF_TMPL="$INSTALL_DIR/templates/systemd/meshtasticd.service.d/30-log-filter.conf"
MTD_LF_DST="/etc/systemd/system/meshtasticd.service.d/30-log-filter.conf"
if [[ -f "$MTD_LF_TMPL" ]] && [[ -f /etc/systemd/system/meshtasticd.service \
      || -f /lib/systemd/system/meshtasticd.service \
      || -f /usr/lib/systemd/system/meshtasticd.service ]]; then
    MTD_LF_SDVER="$(systemctl --version 2>/dev/null | awk 'NR==1{print $2}')"
    if [[ ! "$MTD_LF_SDVER" =~ ^[0-9]+$ ]] || (( MTD_LF_SDVER < 253 )); then
        echo -e "  ${YELLOW}! meshtasticd log filter skipped: systemd ${MTD_LF_SDVER:-unknown} has no LogFilterPatterns= (needs 253)${NC}"
    elif ! cmp -s "$MTD_LF_TMPL" "$MTD_LF_DST"; then
        mkdir -p "$(dirname "$MTD_LF_DST")"
        cp "$MTD_LF_TMPL" "$MTD_LF_DST"
        chmod 644 "$MTD_LF_DST"
        echo -e "  ${GREEN}✓ meshtasticd log filter drop-in installed (applies at meshtasticd's next start)${NC}"
        SVC_UPDATED=true
    else
        echo -e "  ${GREEN}✓ meshtasticd log filter drop-in already current${NC}"
    fi
fi

# Refresh the GPS bridge (gpsd -> meshtasticd) ONLY where it was opted in with
# scripts/gps_bridge_setup.sh install (or the TUI). Never installs it or
# starts a stopped one: an update must not change which services a box runs.
if [[ -f /etc/systemd/system/meshforge-gps-bridge.service ]]; then
    if GPSB_OUT="$(bash "$INSTALL_DIR/scripts/gps_bridge_setup.sh" refresh 2>&1)"; then
        case "$GPSB_OUT" in
            *"DIFFERENT VERSION"*|*UNKNOWN*) echo -e "  ${YELLOW}! GPS bridge: ${GPSB_OUT}${NC}" ;;
            *) echo -e "  ${GREEN}✓ GPS bridge: ${GPSB_OUT}${NC}" ;;
        esac
    else
        echo -e "  ${YELLOW}! GPS bridge refresh failed: ${GPSB_OUT}${NC}"
    fi
fi

# Deploy the journald size cap drop-in. Every box was found at a hand-placed
# 200M (2026-10-13): 2.5-4.7 days of history, so a weekly timer could never be
# judged. 95- sorts after both hand-placed files (40-rpi-volatile-storage,
# 90-meshforge-persistent), which are left alone. journald re-reads its config
# only on restart, and a restart keeps services' log streams.
JD_CAP_TMPL="$INSTALL_DIR/templates/systemd/journald.conf.d/95-meshforge-journal-cap.conf"
JD_CAP_DST="/etc/systemd/journald.conf.d/95-meshforge-journal-cap.conf"
if [[ -f "$JD_CAP_TMPL" ]]; then
    if ! cmp -s "$JD_CAP_TMPL" "$JD_CAP_DST"; then
        mkdir -p "$(dirname "$JD_CAP_DST")"
        cp "$JD_CAP_TMPL" "$JD_CAP_DST"
        chmod 644 "$JD_CAP_DST"
        systemctl restart systemd-journald 2>/dev/null || true
        echo -e "  ${GREEN}✓ journald size cap installed (SystemMaxUse=1G; journald restarted)${NC}"
    else
        echo -e "  ${GREEN}✓ journald size cap already current${NC}"
    fi
fi

# Deploy the journald in-RAM drop-in. A persistent journal cost ~95 KB of SD
# writes per entry (2026-12-08: 4.3 GB/day on a Pi 5) against the 1-2 GB/day
# per-box write budget. 96- sorts after the 95 cap, so it wins; removing it
# restores the 1G persistent journal. Lost: logs across a reboot. Runs AFTER
# the cap block; a box below the class line (below) ends on the persistent
# 95 setting BY DESIGN.
JD_RAM_TMPL="$INSTALL_DIR/templates/systemd/journald.conf.d/96-meshforge-journal-volatile.conf"
JD_RAM_DST="/etc/systemd/journald.conf.d/96-meshforge-journal-volatile.conf"
# 97 = the RAM cap (RuntimeMaxUse=160M), always paired with 96. CLASS RULE
# (slice B, 2026-12-10; operator 2026-12-09: floor 7 h, cap <= 25 % of /run,
# else REFUSE and keep the SD journal): RAM only where /run >= this size, so
# the fixed 160M stays <= 25 % of /run -- every 4 GB fleet Pi (/run 759 MiB);
# moc3 (181) and lehua (83) stay on SD. A 322-639 MiB box (none on the fleet)
# is refused too although a smaller cap would reach 7 h there: the SAFE side
# (SD writes, never a short journal) instead of per-box sizing (Fable r2 #1).
# The constants are pinned by tests/test_log_volume_dropins.py.
JD_RAM_MIN_RUN_MIB=640
JD_RAMCAP_TMPL="$INSTALL_DIR/templates/systemd/journald.conf.d/97-meshforge-journal-ram-cap.conf"
JD_RAMCAP_DST="/etc/systemd/journald.conf.d/97-meshforge-journal-ram-cap.conf"
jd_sync() {     # one template -> one installed file (no src:dst string split, r2 #4)
    if [[ -f "$1" ]]; then
        if ! cmp -s "$1" "$2"; then cp "$1" "$2"; chmod 644 "$2"; jd_changed=1; fi
    elif [[ -f "$2" ]]; then
        rm -f "$2"; jd_changed=1        # a template withdrawn on its own (r1 #3)
    fi
}
if [[ -f "$JD_RAM_TMPL" ]]; then
    # last line of df, outer blanks trimmed; ONLY plain ASCII digits with no
    # leading zero and <= 16 of them count -- anything else is unreadable and
    # changes nothing (hfm #1/#2; r2 #2: no arithmetic error may fall through)
    jd_run="$(df -B1 --output=size /run 2>/dev/null | tail -1 | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    jd_changed=0
    if ! [[ "$jd_run" =~ ^[123456789][0123456789]{0,15}$ ]]; then
        echo -e "  ${YELLOW}⚠ journald: /run size unreadable — RAM journal drop-ins left as they are${NC}"
    elif (( jd_run >= JD_RAM_MIN_RUN_MIB * 1048576 )); then
        mkdir -p "$(dirname "$JD_RAM_DST")"
        jd_sync "$JD_RAM_TMPL" "$JD_RAM_DST"
        jd_sync "$JD_RAMCAP_TMPL" "$JD_RAMCAP_DST"
        jd_cap="$(grep -h '^RuntimeMaxUse=' "$JD_RAMCAP_DST" 2>/dev/null | tail -1)"
        jd_cap="${jd_cap:-RuntimeMaxUse at the journald default (10% of /run)}"
        if [[ $jd_changed -eq 1 ]]; then
            systemctl restart systemd-journald 2>/dev/null || true
            echo -e "  ${GREEN}✓ journald in RAM (Storage=volatile, ${jd_cap}; SD writes from logs ~0; journald restarted)${NC}"
        else
            echo -e "  ${GREEN}✓ journald in-RAM drop-ins already current (${jd_cap})${NC}"
        fi
    else
        for f in "$JD_RAM_DST" "$JD_RAMCAP_DST"; do
            if [[ -f "$f" ]]; then rm -f "$f"; jd_changed=1; fi
        done
        jd_mib=$(( jd_run / 1048576 ))
        jd_why="/run is ${jd_mib} MiB, below the ${JD_RAM_MIN_RUN_MIB} MiB class line for the RAM journal (its fixed cap would exceed 25 % of /run); not eligible for journal pull (RAM-journal boxes only)"
        jd_what="journald stays on the SD journal"
        if [[ $jd_changed -eq 1 ]]; then
            systemctl restart systemd-journald 2>/dev/null || true
            # a restart alone can keep writing /run until a flush (r1 #1)
            jd_flush_rc=0
            journalctl --flush 2>/dev/null || jd_flush_rc=$?
            jd_what="journald moved back to the SD journal (96/97 removed, journald restarted, flush rc=${jd_flush_rc})"
        fi
        # derived here, not borrowed from the 95 block's variable (block order)
        if [[ -f "$(dirname "$JD_RAM_DST")/95-meshforge-journal-cap.conf" ]]; then
            echo -e "  ${GREEN}✓ ${jd_what}: ${jd_why}${NC}"
        else
            # r3 #1: a revert is announced here too, never only in the 95 arm
            jd_done=""
            [[ $jd_changed -eq 1 ]] && jd_done=" ${jd_what};"
            echo -e "  ${YELLOW}⚠ journald:${jd_done} no MeshForge RAM journal (${jd_why}) — but the 95 persistent drop-in is absent, so the OS's own drop-ins decide where the journal goes${NC}"
        fi
    fi
elif [[ -f "$JD_RAM_DST" || -f "$JD_RAMCAP_DST" ]]; then
    # Template withdrawn from the repo = revert: without this branch the boxes
    # that already have it would stay in RAM while the repo says otherwise.
    rm -f "$JD_RAM_DST" "$JD_RAMCAP_DST"
    systemctl restart systemd-journald 2>/dev/null || true
    jd_flush_rc=0
    journalctl --flush 2>/dev/null || jd_flush_rc=$?
    # r3 nit 7: "persistent" only when the 95 drop-in says so
    if [[ -f "$(dirname "$JD_RAM_DST")/95-meshforge-journal-cap.conf" ]]; then
        jd_to="back to the persistent journal"
    else
        jd_to="the 95 persistent drop-in is absent, so the OS's own drop-ins decide where the journal goes"
    fi
    echo -e "  ${YELLOW}↺ journald in-RAM drop-ins withdrawn (${jd_to}; journald restarted, flush rc=${jd_flush_rc})${NC}"
fi

# Deploy the no-MPTCP sysctl drop-in. CVE-2026-98432 (2026-10-31): the fleet
# uses no MPTCP, and the published exploit needs an MPTCP listener. Applies
# this one file immediately; no service restart.
MPTCP_TMPL="$INSTALL_DIR/templates/sysctl.d/90-meshforge-no-mptcp.conf"
MPTCP_DST="/etc/sysctl.d/90-meshforge-no-mptcp.conf"
if [[ -f "$MPTCP_TMPL" ]]; then
    if ! cmp -s "$MPTCP_TMPL" "$MPTCP_DST"; then
        mkdir -p "$(dirname "$MPTCP_DST")"
        cp "$MPTCP_TMPL" "$MPTCP_DST"
        chmod 644 "$MPTCP_DST"
        sysctl -q -p "$MPTCP_DST" 2>/dev/null || true
        echo -e "  ${GREEN}✓ MPTCP disabled (sysctl drop-in installed and applied)${NC}"
    else
        echo -e "  ${GREEN}✓ MPTCP sysctl drop-in already current${NC}"
    fi
fi

# Cap Chromium's disk cache with a managed policy. 2026-12-01, measured on the
# manager (the one desktop box): ~/.cache/chromium 2.5 GB, root fs 72%.
# Chromium enforces the cap itself and evicts as it goes — the maintainable
# fix, not a cron deleting a live browser's cache. Only where Chromium is
# installed (/etc/chromium exists); takes effect at the browser's next start.
# DiskCacheSize bounds the HTTP cache ("Cache/"); "Code Cache/js" + "/wasm"
# size themselves separately (Fable r1, unmeasured) — this is NOT a cap on
# the whole ~/.cache/chromium. Check after a restart: chrome://policy.
CHROMIUM_POLICY_TMPL="$INSTALL_DIR/templates/chromium/policies/managed/meshforge-disk-cache.json"
CHROMIUM_POLICY_DST="/etc/chromium/policies/managed/meshforge-disk-cache.json"
if [[ -f "$CHROMIUM_POLICY_TMPL" && -d "/etc/chromium" ]]; then
    if ! cmp -s "$CHROMIUM_POLICY_TMPL" "$CHROMIUM_POLICY_DST"; then
        mkdir -p "$(dirname "$CHROMIUM_POLICY_DST")"
        cp "$CHROMIUM_POLICY_TMPL" "$CHROMIUM_POLICY_DST"
        chmod 644 "$CHROMIUM_POLICY_DST"
        echo -e "  ${GREEN}✓ Chromium HTTP disk-cache cap installed (512 MB; Code Cache is sized separately; applies at next browser start)${NC}"
    else
        echo -e "  ${GREEN}✓ Chromium disk-cache cap already current${NC}"
    fi
fi

# Deploy the meshtasticd MUDP-leg self-heal guard (oneshot + timer). The guard
# script self-gates: it no-ops unless meshtasticd is active AND the box has been
# seen actually using UDP multicast (224.0.0.69:4403), so it is safe to install
# fleet-wide. Boot-race origin 2026-06-24 — meshtasticd came up "active" without
# binding the multicast socket, so the meshforge channel went dark ~13h.
# See scripts/meshtasticd_mudp_guard.sh + docs/fleet_roles.yaml.
if [[ -f "$INSTALL_DIR/templates/systemd/meshtasticd-mudp-guard.timer" ]]; then
    cp "$INSTALL_DIR/templates/systemd/meshtasticd-mudp-guard.service" /etc/systemd/system/ 2>/dev/null || true
    cp "$INSTALL_DIR/templates/systemd/meshtasticd-mudp-guard.timer"   /etc/systemd/system/ 2>/dev/null || true
    systemctl daemon-reload 2>/dev/null || true
    SVC_UPDATED=true
    # Enable only where meshtasticd exists (role model lists it on meshtasticd
    # roles); the guard is a cheap no-op everywhere else, but no point arming a
    # timer on a box that has no radio daemon to guard.
    if systemctl list-unit-files meshtasticd.service &>/dev/null; then
        systemctl enable --now meshtasticd-mudp-guard.timer 2>/dev/null || true
        echo -e "  ${GREEN}✓ meshtasticd-mudp-guard.timer deployed + enabled${NC}"
    else
        echo -e "  ${GREEN}✓ meshtasticd-mudp-guard units deployed (no meshtasticd; timer not armed)${NC}"
    fi
fi

# Arm the nightly fleet backup on every box (operator 2026-12-03: "install the
# backup timer fleet-wide"; memory-capped in the unit template). ONE installer,
# also run per box by a rollout: scripts/install_backup_timer.sh.
if [[ -f "$INSTALL_DIR/scripts/install_backup_timer.sh" ]]; then
    if ib_out=$(bash "$INSTALL_DIR/scripts/install_backup_timer.sh" 2>&1); then
        echo -e "  ${GREEN}✓ ${ib_out}${NC}"
        [[ "$ib_out" == *"installed/updated"* ]] && SVC_UPDATED=true
    else
        echo -e "  ${YELLOW}⚠ ${ib_out}${NC}"
    fi
fi

# Deploy user-level service templates
#
# $SUDO_USER and $USER are ADVISORY — a root cron or a systemd unit sets
# NEITHER, and `eval echo "~"` then expands to the invoking user's home, so
# every unit below lands under the wrong account while this still prints
# "✓ User service templates deployed". That false success is the defect;
# the empty value is only how it gets there (honest_failure_modes #1).
#
# Fall back to the real uid, which is the thing rather than a claim about it.
# When even that yields no operator — root with no sudo context — there IS no
# right answer, so SKIP the block loudly instead of deploying somewhere.
# Companion: resolve_operator_user() in scripts/install_noc.sh (7916d12d).
REAL_USER="${SUDO_USER:-${USER:-$(id -un 2>/dev/null || true)}}"
if [[ -z "$REAL_USER" || "$REAL_USER" == "root" ]]; then
    echo -e "  ${YELLOW}⚠ No operator login resolved (SUDO_USER='$SUDO_USER' USER='$USER' id -un='$(id -un 2>/dev/null || true)')${NC}"
    echo -e "  ${YELLOW}  Skipping user-service deployment — re-run as: sudo bash scripts/update.sh${NC}"
    REAL_USER=""
fi
REAL_HOME=$(eval echo "~${REAL_USER}")
REAL_UID="$(id -u "${REAL_USER}" 2>/dev/null || echo "")"
USER_SYSTEMD_DIR="${REAL_HOME}/.config/systemd/user"

# User-scope systemctl that bridges a sudo/root context to the operator's
# user bus (Issue #45 documented incantation, shared with install_nomadnet.sh).
# Used to daemon-reload + restart changed USER units so a `git pull` actually
# lands the new code on the running daemon (the defect: nothing restarted the
# mini user units before, leaving the daemon on OLD code until a hand-restart).
run_user_systemctl() {
    if [[ "$(id -un)" == "${REAL_USER}" ]]; then
        systemctl --user "$@"
    elif [[ -n "${REAL_UID}" ]]; then
        sudo -u "${REAL_USER}" -H \
            env "XDG_RUNTIME_DIR=/run/user/${REAL_UID}" \
                "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${REAL_UID}/bus" \
            systemctl --user "$@"
    else
        return 1
    fi
}

USER_SVC_UPDATED=false
# -n "$REAL_USER" is the gate: with no resolvable operator the target below is
# the invoking user's home, and deploying there then reporting success is worse
# than not deploying. The warning above already said why.
if [[ -n "$REAL_USER" && -d "$INSTALL_DIR/templates/systemd" ]]; then
    mkdir -p "$USER_SYSTEMD_DIR"
    # *-user.service templates map to <name>.service (existing behavior).
    # BEGIN user-template deploy (one rule: utils/user_unit_templates.py)
    # A template that DECLARES `# MF-DEPLOY: rendered TOKEN by <installer>`
    # is rendered by that installer and never copied raw here (2026-10-21: a raw
    # copy overwrote meshcore-chat's working unit; the next restart ran the
    # literal token). The plan is computed by the module the TUI uses too; if it
    # cannot run, NOTHING is copied and that is said — never a raw fallback.
    uut_rc=0
    uut_plan="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$INSTALL_DIR/src" timeout 30 python3 -m utils.user_unit_templates plan "$INSTALL_DIR/templates/systemd" "$USER_SYSTEMD_DIR" 2>&1)" || uut_rc=$?
    if [[ $uut_rc -ne 0 ]]; then
        echo -e "  ${YELLOW}⚠ user-unit plan failed (rc=$uut_rc) — no *-user.service template copied: ${uut_plan:0:200}${NC}"
    else
        while IFS=$'\t' read -r uut_act uut_a uut_b uut_c uut_say; do
            case "$uut_act" in
                copy) cp "$uut_a" "$USER_SYSTEMD_DIR/$uut_b" 2>/dev/null || true ;;
                skip)
                    # the plan decides when a skip is worth saying (installed
                    # here, or the template itself is wrong) — the TUI prints
                    # the same set
                    if [[ "$uut_say" == "1" ]]; then
                        echo -e "  ${YELLOW}↷ ${uut_a}: not copied (${uut_b}) — ${uut_c}${NC}"
                    fi ;;
            esac
        done <<< "$uut_plan"
    fi
    # END user-template deploy
    # mini-dudeai user units have NO -user suffix, so the loop above misses
    # them; enumerate them explicitly (service + dream service/timer). Copy
    # 1:1 — the unit names match the template names exactly.
    for mini_tmpl in \
        "$INSTALL_DIR/templates/systemd/meshforge-mini-dudeai.service" \
        "$INSTALL_DIR/templates/systemd/meshforge-mini-dudeai-dream.service" \
        "$INSTALL_DIR/templates/systemd/meshforge-mini-dudeai-dream.timer" \
        "$INSTALL_DIR/templates/systemd/meshforge-mini-dudeai-claw.service" \
        "$INSTALL_DIR/templates/systemd/meshforge-mini-dudeai-claw@.service"; do
        if [[ -f "$mini_tmpl" ]]; then
            cp "$mini_tmpl" "$USER_SYSTEMD_DIR/$(basename "$mini_tmpl")" 2>/dev/null || true
        fi
    done
    chown -R "${REAL_USER}:" "$USER_SYSTEMD_DIR" 2>/dev/null || true
    USER_SVC_UPDATED=true
    if [[ $uut_rc -eq 0 ]]; then
        echo -e "  ${GREEN}✓ User service templates deployed${NC}"
    else
        echo -e "  ${YELLOW}⚠ *-user.service templates NOT refreshed (plan failed above)${NC}"
    fi
fi

# The pytest_tmp_prune cron (/tmp is RAM on the Pis). It was hand-installed box
# by box and one box never got it (2026-10-18). Adds it only where no line
# mentions the script; a commented line is a deliberate absence and is kept.
# Same helper fleet_sync.sh runs on every fleet box.
if [[ -n "$REAL_USER" && -f "$INSTALL_DIR/scripts/ensure_prune_cron.sh" ]]; then
    if [[ "$(id -un)" == "${REAL_USER}" ]]; then
        prune_out="$(timeout 30 bash "$INSTALL_DIR/scripts/ensure_prune_cron.sh" --apply 2>&1)" || true
    else
        prune_out="$(timeout 30 sudo -u "${REAL_USER}" -H bash "$INSTALL_DIR/scripts/ensure_prune_cron.sh" --apply 2>&1)" || true
    fi
    # `|| true`: this file runs under set -e, and a cron that cannot be
    # installed must not abort the update before the user-unit restarts below
    # (review F1). Only the three healthy statuses earn a tick; anything else —
    # a helper error, sudo refusing, a timeout's empty output — warns (F2).
    case "$prune_out" in
        present*|opted_out*|added*) echo -e "  ${GREEN}✓ prune cron: ${prune_out%%:*}${NC}" ;;
        *) echo -e "  ${YELLOW}⚠ prune cron: ${prune_out:-no output (timeout 30s?)}${NC}" ;;
    esac
fi

# The hourly log-copy check, only on a host that set up a journal pull (the
# center record is written by scripts/journal_pull_key_install.py).
if [[ -n "$REAL_USER" && -f "$INSTALL_DIR/scripts/journal_pull_check.py" ]]; then
    jpc_home="$(getent passwd "$REAL_USER" | cut -d: -f6)"
    if [[ -n "$jpc_home" && -f "$jpc_home/.config/meshforge/journal_pull/center" ]]; then
        if [[ "$(id -un)" == "${REAL_USER}" ]]; then
            jpc_out="$(timeout 30 python3 "$INSTALL_DIR/scripts/journal_pull_check.py" --ensure-cron --apply 2>&1)" || true
        else
            jpc_out="$(timeout 30 sudo -u "${REAL_USER}" -H PYTHONPYCACHEPREFIX="$jpc_home/.cache/meshforge/pycache" python3 "$INSTALL_DIR/scripts/journal_pull_check.py" --ensure-cron --apply 2>&1)" || true
        fi
        case "$jpc_out" in
            present*|opted_out*|added*) echo -e "  ${GREEN}✓ log-copy check: ${jpc_out%%:*}${NC}" ;;
            *) echo -e "  ${YELLOW}⚠ log-copy check: ${jpc_out:-no output (timeout 30s?)}${NC}" ;;
        esac
    fi
fi

# Opt-in login autostart (deployment.json desktop_autostart) on a console box —
# the same helper fleet_sync.sh runs (2026-10-25). Step 3 above deliberately
# still runs install-desktop.sh on EVERY box, headless included: besides the
# menu entry it installs the `meshforge` command, the polkit policy and the
# SSH login message, which headless boxes use. The helper converges only
# console boxes and, on a headless one, reports what is there ("files
# present") rather than claiming there is no launcher (review of 5aec69f1).
if [[ -n "$REAL_USER" && "$SKIP_DESKTOP" != "true" && -f "$INSTALL_DIR/scripts/ensure_desktop.sh" ]]; then
    if [[ "$(id -un)" == "${REAL_USER}" ]]; then
        desk_out="$(timeout 150 bash "$INSTALL_DIR/scripts/ensure_desktop.sh" --apply 2>&1)" || true
    else
        desk_out="$(timeout 150 sudo -u "${REAL_USER}" -H bash "$INSTALL_DIR/scripts/ensure_desktop.sh" --apply 2>&1)" || true
    fi
    # ONE judgement shared with fleet_sync's self leg: both status lines, no
    # error. A helper killed by its timeout prints neither — not a tick.
    # `|| true` (set -e): an unloadable lib leaves the function undefined,
    # which the `if` reads as not-healthy — a warning, never an aborted update.
    # shellcheck source=lib/desktop.sh
    . "$INSTALL_DIR/scripts/lib/desktop.sh" || true
    if desktop_out_healthy "$desk_out" 2>/dev/null; then
        echo -e "  ${GREEN}✓ desktop: $(sed -E 's/ —.*//' <<<"$desk_out" | tr '\n' ' ')${NC}"
    else
        echo -e "  ${YELLOW}⚠ desktop: ${desk_out:-no output (timeout 150s?)}${NC}"
    fi
fi

# Reload systemd if anything changed
if $SVC_UPDATED; then
    systemctl daemon-reload 2>/dev/null || true
    echo -e "  ${GREEN}✓ systemctl daemon-reload${NC}"
fi

# Restart changed USER units on the operator's bus so the running daemon picks
# up the new code. try-restart only touches an already-active unit, so an
# operator-disabled/stopped mini daemon stays stopped (intent honored). Without
# this step the git pull above leaves the daemon on OLD code until a manual
# restart — the deploy gap this fix closes.
if $USER_SVC_UPDATED; then
    if run_user_systemctl daemon-reload 2>/dev/null; then
        # Promote the role seed BEFORE the restart, so the daemon comes up on
        # the merged rules. Third leg of the same fix as fleet_sync.sh's
        # promote_seed / promote_local_seed — a seed bump used to ship as CODE
        # while the live rules file waited for a hand-run, which made
        # rules_seed_drift ~15% of all fleet escalation volume (signal-yield
        # pass, 2026-07-26). Idempotent; dry-run by default, hence --apply.
        # A box with no declared role exits 2 BY DESIGN and must not fail the
        # update, but the reason is echoed rather than swallowed.
        if [ -f "$INSTALL_DIR/scripts/promote_seed_rules.py" ]; then
            # timeout 60: a wedged resolver/import must not hang the update
            # (same doctrine as fleet_sync.sh / mini_cadence_launch.sh).
            if ! seed_out="$(cd "$INSTALL_DIR" && timeout 60 python3 scripts/promote_seed_rules.py --apply 2>&1)"; then
                echo "  NOTE: mini seed not promoted — ${seed_out%%$'\n'*}"
            fi
        fi
        # mini-dudeai is the daemon to refresh on code change; the dream
        # .timer pulls a fresh oneshot at its next fire, so it needs no
        # restart here.
        run_user_systemctl try-restart meshforge-mini-dudeai.service 2>/dev/null || true
        # standalone dude-claw sibling — try-restart is a no-op on boxes
        # that don't run it (only the claw-brain box does)
        run_user_systemctl try-restart meshforge-mini-dudeai-claw.service 2>/dev/null || true
        # Templated dude-claw brains — enumerate ACTIVE @-instances instead
        # of hardcoding claw02 (a future @claw03 would silently re-open #79).
        for _cin in $(run_user_systemctl list-units --plain --no-legend 'meshforge-mini-dudeai-claw@*.service' 2>/dev/null | cut -d' ' -f1); do
            run_user_systemctl try-restart "$_cin" 2>/dev/null || true
        done
        # Other long-lived USER daemons that run MeshForge code from this repo
        # and would otherwise sit on OLD code after the pull (the #79 deploy
        # gap, surfaced 2026-06-15 by the §3b-ii honesty guard): the lab echo
        # responder (lab.lxmf_echo) and the nomadnet silence watcher
        # (src/monitoring/nomadnet_silence_watch.py). try-restart is a no-op on boxes
        # that don't run them, and honors an operator-disabled unit. Oneshot
        # user units (synth-soak, lab-rollup, drain-snapshot, tracer, dream)
        # are deliberately NOT here — they pull fresh code at their next timer
        # fire, so a restart would be pointless churn.
        run_user_systemctl try-restart meshforge-echo.service 2>/dev/null || true
        run_user_systemctl try-restart nomadnet-silence-watch.service 2>/dev/null || true
        echo -e "  ${GREEN}✓ mini-dudeai + lab user daemons refreshed (try-restart)${NC}"
    else
        echo -e "  ${YELLOW}⚠ Could not reach the operator user bus to restart mini-dudeai.${NC}"
        echo -e "  ${YELLOW}  As ${REAL_USER}: systemctl --user restart meshforge-mini-dudeai.service${NC}"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# Step 5: Verify installation
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}[5/5] Verifying installation...${NC}"

# Check version
VERSION=$(python3 -c "import sys; sys.path.insert(0, '$INSTALL_DIR/src'); from __version__ import __version__; print(__version__)" 2>/dev/null || echo "unknown")
echo -e "Version: ${GREEN}$VERSION${NC}"

# Quick import test
if python3 -c "import sys; sys.path.insert(0, '$INSTALL_DIR/src'); from gateway.circuit_breaker import CircuitBreaker" 2>/dev/null; then
    echo -e "Circuit breaker: ${GREEN}OK${NC}"
else
    echo -e "Circuit breaker: ${YELLOW}Not available${NC}"
fi

if python3 -c "import sys; sys.path.insert(0, '$INSTALL_DIR/src'); from gateway.bridge_health import BridgeStatus" 2>/dev/null; then
    echo -e "Bridge health: ${GREEN}OK${NC}"
else
    echo -e "Bridge health: ${YELLOW}Not available${NC}"
fi

# The TUI's in-app config editor needs `dialog` (whiptail has no --editbox;
# "Edit Config" silently did nothing on whiptail-only boxes 06-16..10-30).
# Same helper fleet_sync.sh runs on every fleet box. update.sh is root, so no
# sudo. Runs LAST, after every restart: an apt install (up to ~600 s on a
# stale index) must not hold the services on old code. `|| true` (set -e): a failed apt must not abort the update; it warns.
if [[ -f "$INSTALL_DIR/scripts/ensure_editor_pkg.sh" ]]; then
    edpkg_out="$(timeout 700 bash "$INSTALL_DIR/scripts/ensure_editor_pkg.sh" --apply 2>&1)" || true
    case "$edpkg_out" in
        present*|added*|no_apt*) echo -e "  ${GREEN}✓ TUI editor package: ${edpkg_out%%:*}${NC}" ;;
        *) echo -e "  ${YELLOW}⚠ TUI editor package: ${edpkg_out:-no output (timeout 700s?)}${NC}" ;;
    esac
fi

# ─────────────────────────────────────────────────────────────────
# Done
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║              Update complete!                             ║${NC}"
echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
echo ""
echo "Branch: $CURRENT_BRANCH"
echo "Version: $VERSION"
echo ""
echo "To run MeshForge:"
echo "  meshforge              # If desktop installed"
echo "  $INSTALL_DIR/scripts/meshforge-launcher.sh"
echo "    (use the launcher, not a bare sudo python3 — it keeps root bytecode out of the repo)"
echo ""
