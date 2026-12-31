#!/bin/bash
#
# MeshForge Fleet Restore
#
# Restores a MeshForge node from a fleet backup archive on a fresh
# Raspberry Pi OS installation. Works with zero dependencies beyond
# standard Debian tools (tar, bash, ssh).
#
# The restore process:
#   1. Validates the backup archive
#   2. Installs MeshForge from GitHub (git clone + install_noc.sh)
#   3. Overlays backed-up configs, identities, and AI memory
#   4. Restarts services with restored identity
#   5. Runs post-install verification
#
# Usage:
#   # From local archive (SCP'd from another Pi):
#   sudo bash fleet_restore.sh /path/to/<hostname>-<timestamp>.tar.gz
#
#   # Pull latest backup from a peer Pi:
#   sudo bash fleet_restore.sh --pull-from <peer_ip> --hostname <hostname>
#
#   # Dry run (show what would be restored):
#   sudo bash fleet_restore.sh backup.tar.gz --dry-run
#

set -euo pipefail

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Defaults
INSTALL_DIR="/opt/meshforge"
REPO_URL="https://github.com/Nursedude/meshforge.git"
BRANCH="main"
DRY_RUN=false
ARCHIVE_PATH=""
PULL_FROM=""
RESTORE_HOSTNAME=""
SET_HOSTNAME=""
NO_CONFIRM=false
# Target user resolution. Two things make this different from every other
# operator-login site in the tree, and both argue against ANY default:
#
#   1. This script CREATES the account it targets — `useradd -m` plus
#      sudo/dialout/gpio/spi/i2c — when the name does not resolve.
#   2. It then restores the operator's config, .claude memory, and
#      gateway_identity (an RNS PRIVATE KEY) into that home and chowns them to
#      it.
#
# So a guessed name does not merely write to the wrong place: it manufactures a
# sudo-capable account holding key material. The old chain ended in the literal
# `pi`, which is reachable whenever both env vars are unset (a root cron or a
# systemd unit sets NEITHER) and is simply wrong on a fleet whose operator is
# not `pi`.
#
# EXPLICIT vs INFERRED is the distinction that matters, and it is tracked
# rather than guessed at: a name the operator NAMED (--user, or
# $MESHFORGE_TARGET_USER) may create an account, because that is the legitimate
# fresh-Pi restore this script is for. A name merely INFERRED from the
# environment may not — it must already exist. Neither may be empty or root.
TARGET_USER_EXPLICIT=false
if [[ -n "${MESHFORGE_TARGET_USER:-}" ]]; then
    TARGET_USER="$MESHFORGE_TARGET_USER"
    TARGET_USER_EXPLICIT=true
else
    # $SUDO_USER/$USER are advisory; end the chain in the real uid, never a
    # literal login name.
    TARGET_USER="${SUDO_USER:-${USER:-$(id -un 2>/dev/null || true)}}"
fi

# ─────────────────────────────────────────────────────────────────
# Parse arguments
# ─────────────────────────────────────────────────────────────────
show_help() {
    echo "MeshForge Fleet Restore"
    echo ""
    echo "Restores a MeshForge node from a fleet backup archive."
    echo "Run on a fresh Raspberry Pi OS installation."
    echo ""
    echo "Usage: sudo bash $0 <archive.tar.gz> [options]"
    echo "       sudo bash $0 --pull-from <ip> --hostname <name> [options]"
    echo ""
    echo "Options:"
    echo "  --pull-from IP     Pull latest backup from a peer Pi"
    echo "  --hostname NAME    Hostname to restore (required with --pull-from)"
    echo "  --set-hostname     Set this Pi's hostname from the backup"
    echo "  --branch BRANCH    MeshForge branch to install (default: main)"
    echo "  --user USER        Target user account. Required to CREATE a missing"
    echo "                     account (that grants sudo/dialout/gpio and restores a"
    echo "                     private key into its home, so it is never inferred)."
    echo "                     Otherwise defaults to \$MESHFORGE_TARGET_USER, \$SUDO_USER,"
    echo "                     \$USER, or the real uid — and that account must exist."
    echo "  --dry-run          Show what would be restored without doing it"
    echo "  --no-confirm, -y   Skip confirmation prompt"
    echo "  --help, -h         Show this help"
}

while [[ $# -gt 0 ]]; do
    case $1 in
        --pull-from)
            PULL_FROM="$2"
            shift 2
            ;;
        --hostname)
            RESTORE_HOSTNAME="$2"
            shift 2
            ;;
        --set-hostname)
            SET_HOSTNAME="yes"
            shift
            ;;
        --branch|-b)
            BRANCH="$2"
            shift 2
            ;;
        --user|-u)
            TARGET_USER="$2"
            # Named by the operator — this is the ONLY way an account may be
            # created below (see the resolution block at the top).
            TARGET_USER_EXPLICIT=true
            shift 2
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --no-confirm|-y)
            NO_CONFIRM=true
            shift
            ;;
        --help|-h)
            show_help
            exit 0
            ;;
        -*)
            echo -e "${RED}Unknown option: $1${NC}"
            echo "Use --help for usage"
            exit 1
            ;;
        *)
            ARCHIVE_PATH="$1"
            shift
            ;;
    esac
done

# ─────────────────────────────────────────────────────────────────
# Pre-flight checks
# ─────────────────────────────────────────────────────────────────

# Must be root — EXCEPT a dry run of a local archive (RESTORE-1, operator
# 2026-12-03): the preview and its verdict (0 / 3 INCOMPLETE / 2 UNKNOWN) come
# from the archive's own record, and it writes nothing but its private temp dir
# (tests/test_fleet_restore_dry_run.py). The monthly restore drill runs it this
# way so an unattended drill never runs the restore script as root. --pull-from
# stays root-only (ssh keys + a fixed /tmp path).
if [[ $EUID -ne 0 ]] && ! { $DRY_RUN && [[ -z "$PULL_FROM" ]]; }; then
    echo -e "${RED}Error: This script must be run as root${NC}"
    echo "Please run: sudo bash $0 ...  (a local-archive --dry-run needs no root)"
    exit 1
fi

# Refuse an unresolved or root target BEFORE anything reads or writes a home.
# There is no safe default at this point: the phases below create the account
# and write private key material into it, so "pick something reasonable" is the
# one thing this must never do.
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
    echo -e "${RED}Error: cannot resolve a target user${NC}" >&2
    echo "  MESHFORGE_TARGET_USER='${MESHFORGE_TARGET_USER:-}' SUDO_USER='${SUDO_USER:-}' USER='${USER:-}' id -un='$(id -un 2>/dev/null || true)'" >&2
    echo "  This script creates the account and restores a private key into its home," >&2
    echo "  so it will not guess. Name it: sudo bash $0 <archive> --user <login>" >&2
    exit 1
fi

# Determine target user home
TARGET_HOME=$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 || true)
if [[ -z "$TARGET_HOME" ]]; then
    # User doesn't exist yet — will create later (only if EXPLICIT; the
    # creation step re-checks and refuses an inferred name).
    TARGET_HOME="/home/${TARGET_USER}"
fi

# ─────────────────────────────────────────────────────────────────
# Phase 0: Acquire backup archive
# ─────────────────────────────────────────────────────────────────
if [[ -n "$PULL_FROM" ]]; then
    if [[ -z "$RESTORE_HOSTNAME" ]]; then
        echo -e "${RED}Error: --hostname is required with --pull-from${NC}"
        exit 1
    fi

    echo -e "${CYAN}Pulling backup for ${BOLD}${RESTORE_HOSTNAME}${NC}${CYAN} from ${PULL_FROM}...${NC}"

    # Try to find the SSH key
    SSH_KEY=""
    for key_path in \
        "${TARGET_HOME}/.claude/ssh/id_ed25519" \
        "${TARGET_HOME}/.ssh/id_ed25519" \
        "${TARGET_HOME}/.ssh/id_rsa" \
        "/root/.ssh/id_ed25519" \
        "/root/.ssh/id_rsa"; do
        if [[ -f "$key_path" ]]; then
            SSH_KEY="$key_path"
            break
        fi
    done

    # A changed key is refused: this archive is unpacked as root. A box never
    # seen before is still accepted, so compare its key on a fresh install.
    SSH_OPTS=(-o ConnectTimeout=15 -o BatchMode=yes -o StrictHostKeyChecking=accept-new)
    if [[ -n "$SSH_KEY" ]]; then
        SSH_OPTS+=(-i "$SSH_KEY")
    fi

    REMOTE_PATH=".meshforge-fleet-backups/${RESTORE_HOSTNAME}/latest.tar.gz"
    ARCHIVE_PATH="/tmp/${RESTORE_HOSTNAME}-restore.tar.gz"

    if ! scp "${SSH_OPTS[@]}" "${TARGET_USER}@${PULL_FROM}:~/${REMOTE_PATH}" "$ARCHIVE_PATH"; then
        echo -e "${RED}Error: Could not pull backup from ${PULL_FROM}${NC} (reason above)"
        echo "  Tried: ~/${REMOTE_PATH}"
        echo "  Make sure the peer Pi has a backup for ${RESTORE_HOSTNAME}"
        exit 1
    fi

    echo -e "  ${GREEN}+${NC} Downloaded backup to ${ARCHIVE_PATH}"
fi

if [[ -z "$ARCHIVE_PATH" ]]; then
    echo -e "${RED}Error: No backup archive specified${NC}"
    echo "Use: sudo bash $0 <archive.tar.gz>"
    echo "Or:  sudo bash $0 --pull-from <ip> --hostname <name>"
    exit 1
fi

if [[ ! -f "$ARCHIVE_PATH" ]]; then
    echo -e "${RED}Error: Archive not found: ${ARCHIVE_PATH}${NC}"
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# meshtasticd NODE STATE — pairs with fleet_backup.sh backup_meshtasticd_state
# ─────────────────────────────────────────────────────────────────
# The archive carries every meshtasticd state tree the box had, each at its own
# path, plus meshtasticd_state.txt — the WRITER's decision (live=<the state root
# the unit ran from>, state=, verdict=complete|gap|no-state, reason=). The
# reader takes the verdict from that record instead of re-deriving it (Fable
# r3: a gap archive restored with zero failures because the reader guessed),
# and re-checks only that a "complete" live root really holds an identity.
# Archives without the record predate 2026-12-03: judged by their protos.
# Preview and restore share every function here, so neither can claim an
# identity the archive does not hold. Defined before the preview uses them.

# _mtd_record <key> — that key's value from meshtasticd_state.txt, or "".
_mtd_record() {
    local f="$EXTRACT_DIR/meshtasticd_state.txt"
    [[ -f "$f" && ! -L "$f" ]] || return 0
    sed -n "s/^$1=//p" "$f" | head -n 1
    return 0
}

# _mtd_live_root — the recorded live root if it is a clean absolute path, else "".
_mtd_live_root() {
    local p
    p=$(_mtd_record live)
    [[ "$p" =~ ^/[A-Za-z0-9._+/-]*$ && "$p" != *..* ]] && printf '%s' "$p"
    return 0
}

# _mtd_proto_ok <prefs dir> — a NON-EMPTY regular device.proto or config.proto.
_mtd_proto_ok() {
    [[ -s "$1/device.proto" && -f "$1/device.proto" && ! -L "$1/device.proto" ]] \
        || [[ -s "$1/config.proto" && -f "$1/config.proto" && ! -L "$1/config.proto" ]]
}

# _mtd_live_has_identity — the recorded live root is in the archive with one.
_mtd_live_has_identity() {
    local live
    live=$(_mtd_live_root)
    [[ -n "$live" ]] && _mtd_proto_ok "$EXTRACT_DIR$live/prefs"
}

# _mtd_tree_has_identity <archived tree> — any non-empty regular device/config proto in it.
_mtd_tree_has_identity() {
    [[ -d "$1" ]] || return 1
    [[ -n "$(find "$1" -type f -size +0 \( -name device.proto -o -name config.proto \) -print -quit 2>/dev/null)" ]]
}

# _mtd_any_identity — some archived state tree holds an identity proto.
_mtd_any_identity() {
    _mtd_tree_has_identity "$EXTRACT_DIR/var/lib/meshtasticd/.portduino" \
        || _mtd_tree_has_identity "$EXTRACT_DIR/root/.portduino"
}

# _mtd_archive_problem — one line naming why this archive cannot bring the
# meshtasticd identity back, or nothing. Shared by preview, dry-run exit and restore.
_mtd_archive_problem() {
    local verdict live reason
    if [[ -f "$EXTRACT_DIR/meshtasticd_state.txt" ]]; then
        verdict=$(_mtd_record verdict); live=$(_mtd_live_root); reason=$(_mtd_record reason)
        case "$verdict" in
            gap)
                echo "the backup recorded this archive INCOMPLETE: ${reason:-no reason recorded} — meshtasticd will come back as a NEW node" ;;
            complete)
                _mtd_live_has_identity \
                    || echo "meshtasticd ran from ${live:-an unrecorded root}, which this archive does NOT hold with an identity proto — meshtasticd will come back as a NEW node" ;;
            no-state|no-unit) ;;
            *)
                echo "meshtasticd_state.txt is malformed (verdict='${verdict}') — cannot tell whether this archive holds the node identity" ;;
        esac
    elif ! _mtd_any_identity && [[ -d "$EXTRACT_DIR/etc/meshtasticd" ]]; then
        echo "NO Meshtastic node identity (device.proto / config.proto) in this archive — meshtasticd will come back as a NEW node"
    fi
    return 0
}

# _mtd_archive_unknown — one line when the archive has meshtasticd config but
# NO state record (a pre-2026-12-03 backup) and no problem: an identity may be
# in it, but nothing says it was the LIVE one (RESTORE-1: the 05:51 manager-box
# archive held a months-stale tree). UNKNOWN is never a pass: the dry-run
# exits 2 on it; the restore warns but does not count it.
_mtd_archive_unknown() {
    if [[ ! -f "$EXTRACT_DIR/meshtasticd_state.txt" && -d "$EXTRACT_DIR/etc/meshtasticd" ]] \
       && [[ -z "$(_mtd_archive_problem)" ]]; then
        echo "no meshtasticd state record (pre-2026-12-03 backup): whether the identity here is the LIVE one is UNKNOWN — take a fresh backup to know"
    fi
    return 0
}

# _mtd_tree_label <tree> — what restoring that tree means, in words.
_mtd_tree_label() {
    local tree="$1" live
    live=$(_mtd_live_root)
    if [[ ! -f "$EXTRACT_DIR/meshtasticd_state.txt" ]]; then
        if _mtd_tree_has_identity "$EXTRACT_DIR$tree"; then
            echo "meshtasticd state — which tree was LIVE is UNKNOWN (no state record: written by a pre-2026-12-03 backup)"
        else
            echo "meshtasticd state with NO identity proto — which tree was LIVE is UNKNOWN (no state record)"
        fi
    elif [[ "$(_mtd_record verdict)" == "no-unit" ]]; then
        echo "meshtasticd state — the box had NO meshtasticd unit at backup time"
    elif [[ -z "$live" ]]; then
        echo "meshtasticd state — the backup could not tell which tree was LIVE"
    elif [[ "$live" == "$tree" || "$live" == "$tree/"* ]]; then
        if [[ "$(_mtd_record verdict)" == "complete" ]] && _mtd_live_has_identity; then
            echo "the Meshtastic NODE IDENTITY — meshtasticd ran from ${live}"
        else
            echo "meshtasticd ran from ${live}, but the archive holds NO usable identity there"
        fi
    else
        echo "meshtasticd state, NOT the live identity (meshtasticd ran from ${live})"
    fi
}

# mtd_preview — the dry-run/confirmation lines for the node state.
mtd_preview() {
    local t problem
    for t in /var/lib/meshtasticd/.portduino /root/.portduino; do
        [[ -d "$EXTRACT_DIR$t" ]] || continue
        echo -e "  ${GREEN}+${NC} ${t}/ ($(_mtd_tree_label "$t"))"
    done
    problem=$(_mtd_archive_problem)$(_mtd_archive_unknown)
    [[ -z "$problem" ]] || echo -e "  ${YELLOW}!${NC} ${problem}"
    return 0
}

# _restore_mtd_tree <archive dir> <dest> <owner> <shown>
# REPLACES the destination: on a fresh install the package postinst has usually
# started meshtasticd already and minted a fresh tree. `cp -a SRC DST` onto it
# nested the archive at DST/.portduino (pre-2026-12-03); copying INTO it would
# MERGE, leaving any fresh-only file beside the restored ones. The fresh tree is
# moved aside (kept, never deleted) and the archived tree copied in its place;
# if that copy fails the fresh tree is moved back. A failure is counted in
# ETC_RESTORE_FAILED (final banner + exit 3). MF_RESTORE_ROOT: test seam.
_restore_mtd_tree() {
    local src="$1" dst="$2" owner="$3" shown="$4" aside=""
    [[ -d "$src" ]] || return 0
    if [[ -e "$dst" || -L "$dst" ]]; then
        aside="${dst}.pre-restore-$(date +%Y%m%d-%H%M%S)"
        if ! mv -T -- "$dst" "$aside"; then
            echo -e "  ${YELLOW}!${NC} ${shown}/ NOT restored (could not move the existing one aside) — the node identity there is MISSING"
            ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
            return 0
        fi
    fi
    if mkdir -p "$(dirname "$dst")" && cp -a "$src" "$dst"; then
        if id -u "$owner" >/dev/null 2>&1; then
            chown -R "$owner:$owner" "$dst" 2>/dev/null || true
        fi
        chmod 700 "$dst" 2>/dev/null || true
        # The device/config protos hold the node's PKI private key.
        find "$dst" -type f -name '*.proto' -exec chmod 600 {} \; 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} ${shown}/ restored ($(_mtd_tree_label "$shown"))${aside:+; previous tree kept at ${aside#"${MF_RESTORE_ROOT:-}"}}"
        RESTORED=$((RESTORED + 1))
    else
        rm -rf -- "$dst" 2>/dev/null || true
        if [[ -n "$aside" ]]; then
            mv -T -- "$aside" "$dst" 2>/dev/null || true
        fi
        echo -e "  ${YELLOW}!${NC} ${shown}/ NOT restored (cp failed) — the node identity there is MISSING"
        ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
    fi
    return 0
}

restore_meshtasticd_state() {
    local root="${MF_RESTORE_ROOT:-}" problem
    _restore_mtd_tree "$EXTRACT_DIR/var/lib/meshtasticd/.portduino" \
        "$root/var/lib/meshtasticd/.portduino" meshtasticd /var/lib/meshtasticd/.portduino
    _restore_mtd_tree "$EXTRACT_DIR/root/.portduino" \
        "$root/root/.portduino" root /root/.portduino
    problem=$(_mtd_archive_problem)
    if [[ -n "$problem" ]]; then
        echo -e "  ${YELLOW}!${NC} ${problem}"
        ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
    fi
    problem=$(_mtd_archive_unknown)
    [[ -z "$problem" ]] || echo -e "  ${YELLOW}!${NC} ${problem}"
    return 0
}

# ─────────────────────────────────────────────────────────────────
# Phase 1: Validate archive
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}"
echo "╔════════════════════════════════════════════════════════╗"
echo "║          MeshForge Fleet Restore                       ║"
echo "╚════════════════════════════════════════════════════════╝"
echo -e "${NC}"

echo -e "${CYAN}[1/6] Validating backup archive...${NC}"

# Test archive integrity
if ! tar -tzf "$ARCHIVE_PATH" &>/dev/null; then
    echo -e "${RED}Error: Archive is corrupted or not a valid gzip tarball${NC}"
    exit 4   # archive unusable (the drill: FAIL); 1 stays infrastructure/usage
fi

echo -e "  ${GREEN}+${NC} Archive integrity OK"

# Extract to temp dir for inspection
# Under the caller's $TMPDIR (default /tmp): the drill points it at a private
# tmpfs dir so extracted key material never lands on the SD card.
RESTORE_TMP=$(mktemp -d -t "meshforge-restore-XXXXXX")
# chmod first: an archive can hold read-only dirs, and a failed rm under
# set -e turned a clean dry-run into rc 1 and left the extraction behind (r3 F2)
trap "chmod -R u+rwx '$RESTORE_TMP' 2>/dev/null; rm -rf '$RESTORE_TMP' || true" EXIT

# A failed extraction is a refusal (exit 1), never set -e's tar rc 2 — the
# drill reads 2 as "cannot confirm the LIVE identity" (Fable r2).
if ! tar -xzf "$ARCHIVE_PATH" -C "$RESTORE_TMP"; then
    echo -e "${RED}Error: could not extract the archive${NC}" >&2
    # 5 = a NON-root dry-run could not extract (a device node, an owner it may
    # not set): a root restore might — UNKNOWN to the drill, never "refused".
    # 4 = root could not extract it either: the archive is unusable.
    [[ $EUID -ne 0 ]] && exit 5
    exit 4
fi

# Find the extracted directory (should be {hostname}-{timestamp})
EXTRACT_DIR=$(find "$RESTORE_TMP" -mindepth 1 -maxdepth 1 -type d | head -1)

if [[ -z "$EXTRACT_DIR" || ! -d "$EXTRACT_DIR" ]]; then
    echo -e "${RED}Error: Archive does not contain expected directory structure${NC}"
    exit 4
fi

BACKUP_NAME=$(basename "$EXTRACT_DIR")

# Read manifest
if [[ -f "$EXTRACT_DIR/manifest.json" ]]; then
    # The manifest path is passed as an ARGUMENT, never pasted into Python
    # source: the archive's top-dir name is attacker-shaped (a peer store can
    # hold any archive), and the monthly drill dry-runs peer copies unattended
    # — a quote in that name used to run code (restore drill review r4).
    # Values are flattened to one printable line each.
    mapfile -t _MF < <(python3 - "$EXTRACT_DIR/manifest.json" 2>/dev/null <<'PYMANIFEST' || true
import json, sys
def one(v):
    return "".join(c if c.isprintable() and c != "\\" else "?" for c in str(v))[:200] or "unknown"
try:
    with open(sys.argv[1]) as f:
        m = json.load(f)
    if not isinstance(m, dict):
        raise ValueError
except (OSError, ValueError):
    for _ in range(4):
        print("unknown")
    sys.exit(0)
files = m.get("files", [])
print(one(m.get("hostname", "unknown")))
print(one(m.get("timestamp", "unknown")))
print(one(m.get("meshforge_version", "unknown")))
print(one(f"{len(files) if isinstance(files, list) else 0} files, {m.get('total_size_bytes', 0)} bytes"))
PYMANIFEST
)
    BACKUP_HOSTNAME="${_MF[0]:-unknown}"
    BACKUP_TIMESTAMP="${_MF[1]:-unknown}"
    BACKUP_VERSION="${_MF[2]:-unknown}"
    BACKUP_ITEMS="${_MF[3]:-unknown}"

    echo -e "  ${GREEN}+${NC} Manifest found"
    echo ""
    echo -e "  Backup of:  ${BOLD}${BACKUP_HOSTNAME}${NC}"
    echo -e "  Created:    ${BACKUP_TIMESTAMP}"
    echo -e "  Version:    ${BACKUP_VERSION}"
    echo -e "  Contents:   ${BACKUP_ITEMS}"
else
    echo -e "${YELLOW}  Warning: No manifest.json found — proceeding with best-effort restore${NC}"
    BACKUP_HOSTNAME="unknown"
fi

# Hostname mismatch warning
CURRENT_HOSTNAME=$(hostname -s)
if [[ "$BACKUP_HOSTNAME" != "unknown" && "$BACKUP_HOSTNAME" != "$CURRENT_HOSTNAME" ]]; then
    echo ""
    echo -e "  ${YELLOW}Note: This Pi is '${CURRENT_HOSTNAME}' but backup is from '${BACKUP_HOSTNAME}'${NC}"
    if [[ "$SET_HOSTNAME" == "yes" ]]; then
        echo -e "  ${CYAN}Will set hostname to '${BACKUP_HOSTNAME}' (--set-hostname)${NC}"
    fi
fi

echo ""

# Show what will be restored
echo -e "${CYAN}Will restore:${NC}"

[[ -d "$EXTRACT_DIR/etc/reticulum" ]] && echo -e "  ${GREEN}+${NC} /etc/reticulum/ (RNS config + identity)"
[[ -d "$EXTRACT_DIR/etc/meshtasticd" ]] && echo -e "  ${GREEN}+${NC} /etc/meshtasticd/ (radio config)"
[[ -d "$EXTRACT_DIR/etc/meshforge" ]] && echo -e "  ${GREEN}+${NC} /etc/meshforge/ (noc.yaml, waivers)"
[[ -d "$EXTRACT_DIR/etc/mosquitto" ]] && echo -e "  ${GREEN}+${NC} /etc/mosquitto/ (MQTT broker config)"
[[ -d "$EXTRACT_DIR/home/config/meshforge" ]] && echo -e "  ${GREEN}+${NC} ~/.config/meshforge/ (MeshForge settings)"
[[ -d "$EXTRACT_DIR/home/claude" ]] && echo -e "  ${GREEN}+${NC} ~/.claude/ (AI memory + settings)"
[[ -f "$EXTRACT_DIR/opt/meshforge/.claude.json" ]] && echo -e "  ${GREEN}+${NC} /opt/meshforge/.claude.json (project config)"
# Keep this preview in step with Phase 4 below. A dry run that under-reports is
# a dishonest surface: the operator approves a restore on the strength of this
# list. (Found 2026-09-11 by dry-running the restore right after adding the
# legs -- the actions were wired and this preview was not.)
[[ -d "$EXTRACT_DIR/home/reticulum" ]] && echo -e "  ${GREEN}+${NC} ~/.reticulum/ (the USER's RNS identity — a SECOND key)"
[[ -d "$EXTRACT_DIR/etc/systemd/system" ]] && echo -e "  ${GREEN}+${NC} /etc/systemd/system/ (units + drop-ins + enablement links, then daemon-reload)"
[[ -d "$EXTRACT_DIR/home/systemd-user" ]] && echo -e "  ${GREEN}+${NC} ~/.config/systemd/user/ (user units + enablement links)"
mtd_preview
[[ -d "$EXTRACT_DIR/home/scripts" ]] && echo -e "  ${GREEN}+${NC} ~/*.sh (box-local scripts)"
[[ -f "$EXTRACT_DIR/home/crontab.txt" ]] && echo -e "  ${GREEN}+${NC} crontab"
if [[ -f "$EXTRACT_DIR/custom_binaries.txt" ]]; then
    if [[ -d "$EXTRACT_DIR/usr/local" ]]; then
        echo -e "  ${GREEN}+${NC} custom binaries (bytes present — VERIFY ldd linkage after)"
    else
        echo -e "  ${YELLOW}!${NC} custom binaries RECORDED BUT NOT IN ARCHIVE — will be listed, not restored"
    fi
fi

echo ""

# Dry run exits here. An archive that cannot bring the meshtasticd identity
# back exits 3 (the full restore's INCOMPLETE code), never 0: the restore drill
# that found the 2026-12-03 gap was a dry-run at exit 0 (Fable r3). One that
# cannot SAY whether its identity is the live one exits 2 (UNKNOWN, r4).
if $DRY_RUN; then
    echo -e "${YELLOW}DRY RUN — no changes made${NC}"
    if [[ -n "$(_mtd_archive_problem)" ]]; then
        echo -e "${RED}INCOMPLETE:${NC} this archive cannot restore the Meshtastic node identity (see above)" >&2
        exit 3
    fi
    if [[ -n "$(_mtd_archive_unknown)" ]]; then
        echo -e "${YELLOW}UNKNOWN:${NC} cannot confirm this archive holds the LIVE Meshtastic identity (see above)" >&2
        exit 2
    fi
    exit 0
fi

# Confirmation
if ! $NO_CONFIRM && [[ -c /dev/tty ]]; then
    read -rp "  Continue with restore? [y/N] " confirm < /dev/tty
    if [[ ! "$confirm" =~ ^[yY]$ ]]; then
        echo -e "${YELLOW}Cancelled${NC}"
        exit 0
    fi
fi

echo ""

# ─────────────────────────────────────────────────────────────────
# Phase 2: System preparation
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[2/6] Preparing system...${NC}"

# Create target user if needed.
#
# Gated on EXPLICIT: creating an account grants sudo/dialout/gpio and the
# restore then writes gateway_identity (a private key) and .claude memory into
# its home. That is the right behavior for the fresh-Pi restore this script
# exists for — when the operator NAMED the account. It is never right for a
# name inferred from the environment, because the inference failing and the
# account genuinely not existing yet are indistinguishable here.
if ! id "$TARGET_USER" &>/dev/null; then
    if ! $TARGET_USER_EXPLICIT; then
        echo -e "${RED}Error: target user '${TARGET_USER}' does not exist${NC}" >&2
        echo "  ...and it was INFERRED from the environment, not named." >&2
        echo "  Refusing to create an account from an inference: this step adds it to" >&2
        echo "  sudo/dialout/gpio/spi/i2c, and the restore then writes gateway_identity" >&2
        echo "  (an RNS private key) and .claude memory into its home." >&2
        echo "  If that is genuinely what you want, say so:" >&2
        echo "      sudo bash $0 <archive> --user ${TARGET_USER}" >&2
        exit 1
    fi
    echo -e "  ${GREEN}+${NC} Creating user ${TARGET_USER}"
    useradd -m -s /bin/bash "$TARGET_USER"
    # Add to standard groups
    for grp in sudo dialout gpio spi i2c; do
        usermod -aG "$grp" "$TARGET_USER" 2>/dev/null || true
    done
    TARGET_HOME=$(getent passwd "$TARGET_USER" | cut -d: -f6)
fi

# Set hostname if requested
if [[ "$SET_HOSTNAME" == "yes" && "$BACKUP_HOSTNAME" != "unknown" ]]; then
    echo -e "  ${GREEN}+${NC} Setting hostname to ${BACKUP_HOSTNAME}"
    hostnamectl set-hostname "$BACKUP_HOSTNAME" 2>/dev/null || \
        echo "$BACKUP_HOSTNAME" > /etc/hostname
fi

# Ensure git is available
if ! command -v git &>/dev/null; then
    echo -e "  ${GREEN}+${NC} Installing git"
    apt-get update -qq && apt-get install -y -qq git
fi

echo -e "  ${GREEN}+${NC} System ready"

# ─────────────────────────────────────────────────────────────────
# Phase 3: Install MeshForge (if not already present)
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[3/6] Installing MeshForge...${NC}"

if [[ -d "$INSTALL_DIR/.git" ]]; then
    echo -e "  ${GREEN}+${NC} MeshForge already installed at ${INSTALL_DIR}"
    echo -e "  ${GREEN}+${NC} Updating to latest..."
    git -C "$INSTALL_DIR" pull --ff-only 2>/dev/null || true
else
    echo -e "  ${GREEN}+${NC} Cloning MeshForge (branch: ${BRANCH})"
    git clone -b "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi

# Run install script if available
if [[ -f "$INSTALL_DIR/scripts/install_noc.sh" ]]; then
    echo -e "  ${GREEN}+${NC} Running install_noc.sh..."
    echo -e "  ${YELLOW}!${NC} This may take several minutes"
    bash "$INSTALL_DIR/scripts/install_noc.sh" --no-confirm 2>&1 | \
        while IFS= read -r line; do
            # Show progress dots, suppress verbose output
            echo -n "." >&2
        done
    echo "" >&2
    echo -e "  ${GREEN}+${NC} install_noc.sh complete"
else
    echo -e "  ${YELLOW}!${NC} install_noc.sh not found — manual setup may be needed"
fi

# ─────────────────────────────────────────────────────────────────
# Phase 4: Overlay backed-up state
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[4/6] Restoring backed-up state...${NC}"

RESTORED=0
ETC_RESTORE_FAILED=0

# --- Stop services before restoring identity files ---
for svc in rnsd meshtasticd meshforge meshforge-map; do
    systemctl stop "$svc" 2>/dev/null || true
done

# --- Reticulum ---
if [[ -d "$EXTRACT_DIR/etc/reticulum" ]]; then
    mkdir -p /etc/reticulum/storage

    # Config
    if [[ -f "$EXTRACT_DIR/etc/reticulum/config" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/config" /etc/reticulum/config
        echo -e "  ${GREEN}+${NC} /etc/reticulum/config"
        RESTORED=$((RESTORED + 1))

        # Never overwrite a restored rpc_key (that would break the
        # box's existing shared-instance auth). But if the restored
        # config somehow lacks one — pre-Issue-#41 snapshot, hand-rolled
        # by the operator, or a leftover __RPC_KEY__ placeholder — fill
        # in a fresh unique value so rnsd boots cleanly.
        # ONE pinner (r13): checked against rnsd's own parser before writing.
        pin_rc=0
        python3 "$(dirname "${BASH_SOURCE[0]}")/rns_rpc_key_pin.py" /etc/reticulum/config || pin_rc=$?
        case "$pin_rc" in
            0)  : ;;
            10) echo -e "  ${GREEN}+${NC} rpc_key pinned (restore lacked a valid one)" ;;
            *)  echo -e "  ${YELLOW}!${NC} rpc_key NOT pinned (rc $pin_rc, reason above) — fix /etc/reticulum/config, then re-run scripts/rns_rpc_key_pin.py" ;;
        esac
    fi

    # Transport identity (CRITICAL)
    if [[ -f "$EXTRACT_DIR/etc/reticulum/storage/transport_identity" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/storage/transport_identity" /etc/reticulum/storage/transport_identity
        chmod 600 /etc/reticulum/storage/transport_identity
        echo -e "  ${GREEN}+${NC} /etc/reticulum/storage/transport_identity ${BOLD}(CRITICAL)${NC}"
        RESTORED=$((RESTORED + 1))
    fi

    # Identities
    if [[ -d "$EXTRACT_DIR/etc/reticulum/storage/identities" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/storage/identities" /etc/reticulum/storage/
        echo -e "  ${GREEN}+${NC} /etc/reticulum/storage/identities/"
        RESTORED=$((RESTORED + 1))
    fi

    # Ratchets
    if [[ -d "$EXTRACT_DIR/etc/reticulum/storage/ratchets" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/storage/ratchets" /etc/reticulum/storage/
        echo -e "  ${GREEN}+${NC} /etc/reticulum/storage/ratchets/"
        RESTORED=$((RESTORED + 1))
    fi

    # Known destinations
    if [[ -f "$EXTRACT_DIR/etc/reticulum/storage/known_destinations" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/storage/known_destinations" /etc/reticulum/storage/
        echo -e "  ${GREEN}+${NC} /etc/reticulum/storage/known_destinations"
        RESTORED=$((RESTORED + 1))
    fi

    # Interfaces
    if [[ -d "$EXTRACT_DIR/etc/reticulum/interfaces" ]]; then
        cp -a "$EXTRACT_DIR/etc/reticulum/interfaces" /etc/reticulum/
        echo -e "  ${GREEN}+${NC} /etc/reticulum/interfaces/"
        RESTORED=$((RESTORED + 1))
    fi

    # Fix permissions (rnsd needs access)
    chmod -R a+rX /etc/reticulum/storage/ 2>/dev/null || true
    chmod 600 /etc/reticulum/storage/transport_identity 2>/dev/null || true
fi

# --- meshtasticd ---
if [[ -d "$EXTRACT_DIR/etc/meshtasticd" ]]; then
    mkdir -p /etc/meshtasticd/config.d

    if [[ -f "$EXTRACT_DIR/etc/meshtasticd/config.yaml" ]]; then
        cp -a "$EXTRACT_DIR/etc/meshtasticd/config.yaml" /etc/meshtasticd/config.yaml
        echo -e "  ${GREEN}+${NC} /etc/meshtasticd/config.yaml"
        RESTORED=$((RESTORED + 1))
    fi

    if ls "$EXTRACT_DIR/etc/meshtasticd/config.d/"*.yaml &>/dev/null 2>&1; then
        cp -a "$EXTRACT_DIR/etc/meshtasticd/config.d/"*.yaml /etc/meshtasticd/config.d/
        local_count=$(ls "$EXTRACT_DIR/etc/meshtasticd/config.d/"*.yaml 2>/dev/null | wc -l)
        echo -e "  ${GREEN}+${NC} /etc/meshtasticd/config.d/ (${local_count} HAT configs)"
        RESTORED=$((RESTORED + 1))
    fi
fi

# --- /etc/meshforge + /etc/mosquitto (pairs with fleet_backup.sh, 2026-12-02) ---
# Restored as whole trees. mosquitto is NOT restarted here: the operator
# restarts services after reviewing the restore (same as meshtasticd above).
# Best-effort (review r1): under `set -e` a failed cp here would abort BEFORE
# the meshtasticd node-identity restore below, and the radio would come back
# as a NEW node. Warn, count, and keep going.
# Secret-shaped names were never in this tar (lib/backup_secrets.sh):
# restore broker passwords/keys from identity_backup or by hand.
# Sets RESTORED / ETC_RESTORE_FAILED. MF_RESTORE_ROOT: test seam (unset -> /).
# tests/test_backup_rotate.py extracts and runs this function.
restore_etc_trees() {
    local root="${MF_RESTORE_ROOT:-}"
    if [[ -d "$EXTRACT_DIR/etc/meshforge" ]]; then
        if mkdir -p "$root/etc/meshforge" && cp -a "$EXTRACT_DIR/etc/meshforge/." "$root/etc/meshforge/"; then
            echo -e "  ${GREEN}+${NC} /etc/meshforge/"
            RESTORED=$((RESTORED + 1))
        else
            echo -e "  ${YELLOW}!${NC} /etc/meshforge/ NOT restored (cp failed) — continuing"
            ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
        fi
    fi
    if [[ -d "$EXTRACT_DIR/etc/mosquitto" ]]; then
        if mkdir -p "$root/etc/mosquitto" && cp -a "$EXTRACT_DIR/etc/mosquitto/." "$root/etc/mosquitto/"; then
            echo -e "  ${GREEN}+${NC} /etc/mosquitto/ (restart mosquitto to apply; secrets not in this archive)"
            RESTORED=$((RESTORED + 1))
        else
            echo -e "  ${YELLOW}!${NC} /etc/mosquitto/ NOT restored (cp failed) — continuing"
            ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
        fi
    fi
    return 0
}
restore_etc_trees

# meshtasticd node state — BEFORE meshtasticd starts (see _restore_mtd_tree above)
restore_meshtasticd_state

# --- MeshForge user config ---
#
# 2026-12-14 (Fable r1 #4 of the backup-snapshot fix, pre-existing): this
# was `cp -a archive/* ~/.config/meshforge/`. A target still carrying
# X.db-wal/-shm (the WAL-anchor seam makes a persistent -wal NORMAL; a crash
# leaves one too) got the archived .db dropped beside its OLD wal — measured:
# "database disk image is malformed" on the next open, for both archive
# shapes. And cp onto an existing .db truncates the inode a running daemon
# has open. Now each archived DB is swapped in as a NEW file after the
# target's sidecars are removed, and a DB some process holds is refused
# loudly (ETC_RESTORE_FAILED -> INCOMPLETE, exit 3), never overwritten.
# tests/test_fleet_restore_sqlite.py extracts and runs these functions.

# _db_holders DB — print "<pid> <unit-or-comm>" for every process holding
# DB or its -wal/-shm open (one /proc scan; root sees every process).
# Returns 2 when the scan saw NO fd at all — this shell itself holds fds, so
# an empty scan means /proc could not be read: UNOBSERVABLE, never "nobody
# holds it" (Fable r1 N5).
_db_holders() {
    local db="$1" scan pid who
    scan=$(find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%h\t%l\n' 2>/dev/null) || true
    [[ -n "$scan" ]] || return 2
    for pid in $(printf '%s\n' "$scan" \
        | DBA="$db" DBB="$db-wal" DBC="$db-shm" awk -F'\t' \
            '$2==ENVIRON["DBA"] || $2==ENVIRON["DBB"] || $2==ENVIRON["DBC"] { split($1, p, "/"); print p[3] }' | sort -u); do
        # name the UNIT to stop, not just "python3" (Fable r1 N6) — never the
        # user manager itself (stopping user@N.service kills every user unit,
        # r2 N3): a scope under it falls back to the process name.
        who=$(grep -o '[^/]*\.service' "/proc/$pid/cgroup" 2>/dev/null \
            | grep -v '^user@' | tail -1) || true
        [[ -n "$who" ]] || who=$(cat "/proc/$pid/comm" 2>/dev/null) || who="?"
        echo "$pid $who"
    done
    return 0
}

# _db_fail REL WHY — one loud, counted refusal.
_db_fail() {
    echo -e "  ${RED}!${NC} ${_DB_LABEL:-~/.config/meshforge}/$1 NOT restored: $2" >&2
    ETC_RESTORE_FAILED=$((ETC_RESTORE_FAILED + 1))
}

# _db_entry PATH — true for an archived SQLite file restore_config_dbs owns
# (a regular *.db, or any *.db-wal/-shm/-journal); a symlinked *.db is NOT
# one: it rides the plain copy as the link the backup kept.
_db_entry() {
    case "$1" in
        *.db) [[ -f "$1" && ! -L "$1" ]] ;;
        *.db-wal|*.db-shm|*.db-journal) return 0 ;;
        *) return 1 ;;
    esac
}

# restore_config_dbs ARCHIVE_CFG TARGET_CFG — every archived *.db (and
# mesh_bridge_queues/*.db), each landed as what it holds.
restore_config_dbs() {
    local src="$1" dst="$2" db rel dir t holders rc tmp waltmp
    for db in "$src"/*.db "$src"/mesh_bridge_queues/*.db; do
        _db_entry "$db" || continue
        [[ "$db" == *.db ]] || continue
        rel="${db#"$src"/}"
        dir="$dst/$(dirname "$rel")"
        if ! mkdir -p "$dir" 2>/dev/null; then
            _db_fail "$rel" "cannot create its dir"
            continue
        fi
        t="$(readlink -f "$dir")/$(basename "$rel")"
        tmp="$t.mf-restore-tmp" waltmp="$t.mf-restore-waltmp"
        # Only a regular file (or nothing) is replaced: a symlinked target
        # hides its holder from the fd scan, a directory swallows the mv
        # (Fable r1 N1/N2) — refuse, the operator decides.
        if [[ -L "$t" || ( -e "$t" && ! -f "$t" ) ]]; then
            _db_fail "$rel" "the target is a symlink or not a regular file — restore it by hand"
            continue
        fi
        rc=0
        holders=$(_db_holders "$t") || rc=$?
        if [[ $rc -ne 0 ]]; then
            _db_fail "$rel" "cannot see which processes hold it (/proc unreadable) — UNOBSERVABLE, not overwritten"
            continue
        fi
        if [[ -n "$holders" ]]; then
            _db_fail "$rel" "held open by $(printf '%s' "$holders" | tr '\n' ',') — stop that unit and re-run"
            continue
        fi
        # A temp from an aborted earlier run must never be adopted (Fable r1
        # I1: a stale waltmp became the new DB's -wal -> malformed, F=0).
        rm -f "$tmp" "$waltmp" 2>/dev/null || true
        if [[ -e "$tmp" || -L "$tmp" || -e "$waltmp" || -L "$waltmp" ]]; then
            _db_fail "$rel" "a stale ${tmp##*/} / ${waltmp##*/} cannot be removed"
            continue
        fi
        if ! { cp -a "$db" "$tmp" \
                && { [[ ! -f "$db-wal" ]] || cp -a "$db-wal" "$waltmp"; } \
                && rm -f "$t-wal" "$t-shm" "$t-journal"; }; then
            rm -f "$tmp" "$waltmp" 2>/dev/null || true
            _db_fail "$rel" "copy or old-sidecar removal failed — the .db is unchanged, but its old -wal/-shm may already be gone"
            continue
        fi
        if ! mv -f "$tmp" "$t"; then
            rm -f "$tmp" "$waltmp" 2>/dev/null || true
            _db_fail "$rel" "swap failed (its old -wal/-shm already removed)"
            continue
        fi
        if [[ -f "$db-wal" ]] && ! mv -f "$waltmp" "$t-wal"; then
            rm -f "$waltmp" 2>/dev/null || true
            _db_fail "$rel" "PARTIAL — the .db was replaced but its archived -wal could not be placed; this DB is missing the archive's newest rows"
            continue
        fi
        # Witness for the ~ms swap window (r2 N1): a connect-per-use writer
        # that opened it mid-swap can leave it torn. Say so, never F=0.
        rc=0
        holders=$(_db_holders "$t") || rc=$?
        if [[ $rc -ne 0 || -n "$holders" ]]; then
            _db_fail "$rel" "restored, but opened DURING the swap by $(printf '%s' "${holders:-an unobservable process}" | tr '\n' ',') — stop it and re-run the restore"
        fi
    done
}

# restore_rns_address_books: RNS 1.6's known_destinations.db (pairs with
# backup_rns_address_book). Same swap and same refusal of a held DB.
# MF_RESTORE_ROOT: test seam (unset -> /).
restore_rns_address_books() {
    local pair src dst failed
    for pair in "$EXTRACT_DIR/etc/reticulum/storage|${MF_RESTORE_ROOT:-}/etc/reticulum/storage" \
                "$EXTRACT_DIR/home/reticulum/storage|${TARGET_HOME}/.reticulum/storage"; do
        src="${pair%%|*}" dst="${pair#*|}"
        [[ -f "$src/known_destinations.db" ]] || continue
        failed=$ETC_RESTORE_FAILED
        local _DB_LABEL="$dst"
        restore_config_dbs "$src" "$dst"
        [[ $ETC_RESTORE_FAILED -eq $failed ]] || continue
        echo -e "  ${GREEN}+${NC} $dst/known_destinations.db"
        RESTORED=$((RESTORED + 1))
    done
}

# restore_meshforge_config — the ~/.config/meshforge leg: DBs first (above),
# then everything else copied as before.
restore_meshforge_config() {
    local a="$EXTRACT_DIR/home/config/meshforge" local_cfg="${TARGET_HOME}/.config/meshforge" e q
    [[ -d "$a" ]] || return 0
    mkdir -p "$local_cfg"

    restore_config_dbs "$a" "$local_cfg"

    for e in "$a"/*; do
        [[ -e "$e" || -L "$e" ]] || continue
        _db_entry "$e" && continue
        if [[ "$(basename "$e")" == mesh_bridge_queues && -d "$e" && ! -L "$e" ]]; then
            # unguarded under set -e this aborted the WHOLE restore with the
            # services still stopped (r2 I1) — count it and go on.
            if ! mkdir -p "$local_cfg/mesh_bridge_queues" 2>/dev/null; then
                _db_fail "mesh_bridge_queues/" "cannot create the dir (a file or dangling link is in the way)"
                continue
            fi
            for q in "$e"/*; do
                [[ -e "$q" || -L "$q" ]] || continue
                _db_entry "$q" && continue
                cp -a "$q" "$local_cfg/mesh_bridge_queues/" 2>/dev/null || true
            done
            continue
        fi
        cp -a "$e" "$local_cfg/" 2>/dev/null || true
    done

    # Fix ownership
    chown -R "${TARGET_USER}:${TARGET_USER}" "$local_cfg"

    # Identity files get restricted permissions
    if [[ -f "$local_cfg/gateway_identity" ]]; then
        chmod 600 "$local_cfg/gateway_identity"
    fi

    echo -e "  ${GREEN}+${NC} ~/.config/meshforge/ (configs + databases)"
    RESTORED=$((RESTORED + 1))
}
restore_meshforge_config
restore_rns_address_books

# --- Claude Code AI memory ---
if [[ -d "$EXTRACT_DIR/home/claude" ]]; then
    local_claude="${TARGET_HOME}/.claude"
    mkdir -p "$local_claude"

    # Global memory
    if [[ -d "$EXTRACT_DIR/home/claude/memory" ]]; then
        mkdir -p "$local_claude/memory"
        cp -a "$EXTRACT_DIR/home/claude/memory/"* "$local_claude/memory/" 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} ~/.claude/memory/ (global AI memory)"
        RESTORED=$((RESTORED + 1))
    fi

    # Project-specific memories
    if [[ -d "$EXTRACT_DIR/home/claude/projects" ]]; then
        for proj_dir in "$EXTRACT_DIR/home/claude/projects"/*/; do
            if [[ -d "$proj_dir" ]]; then
                proj_name=$(basename "$proj_dir")
                mkdir -p "$local_claude/projects/${proj_name}/memory"
                if [[ -d "${proj_dir}memory" ]]; then
                    cp -a "${proj_dir}memory/"* "$local_claude/projects/${proj_name}/memory/" 2>/dev/null || true
                fi
            fi
        done
        echo -e "  ${GREEN}+${NC} ~/.claude/projects/*/memory/ (project AI memories)"
        RESTORED=$((RESTORED + 1))
    fi

    # Claude settings
    if [[ -f "$EXTRACT_DIR/home/claude/settings.json" ]]; then
        cp -a "$EXTRACT_DIR/home/claude/settings.json" "$local_claude/settings.json"
        echo -e "  ${GREEN}+${NC} ~/.claude/settings.json"
        RESTORED=$((RESTORED + 1))
    fi

    # Fix ownership
    chown -R "${TARGET_USER}:${TARGET_USER}" "$local_claude"
fi

# --- Reticulum USER identity (the SECOND key; see fleet_backup.sh) ---
#
# A box has TWO RNS identities and restoring only the service's brings the box
# back as a different node for the user's half. The backup side gained this on
# 2026-09-11; this reader was written the same day, after a grep showed
# fleet_restore.sh had ZERO references to ~/.reticulum while the archive had
# just started carrying it -- a captured-but-never-restored file is the same
# half-migration moved one step later (honest_failure_modes #4: reader and
# writer wire together or fail together).
if [[ -d "$EXTRACT_DIR/home/reticulum" ]]; then
    user_rns="${TARGET_HOME}/.reticulum"
    mkdir -p "$user_rns/storage"

    if [[ -f "$EXTRACT_DIR/home/reticulum/config" ]]; then
        cp -a "$EXTRACT_DIR/home/reticulum/config" "$user_rns/config"
        echo -e "  ${GREEN}+${NC} ~/.reticulum/config"
        RESTORED=$((RESTORED + 1))
    fi

    if [[ -f "$EXTRACT_DIR/home/reticulum/storage/transport_identity" ]]; then
        cp -a "$EXTRACT_DIR/home/reticulum/storage/transport_identity" \
              "$user_rns/storage/transport_identity"
        chmod 600 "$user_rns/storage/transport_identity"
        echo -e "  ${GREEN}+${NC} ~/.reticulum/storage/transport_identity ${BOLD}(CRITICAL)${NC}"
        RESTORED=$((RESTORED + 1))
    fi

    for sub in identities ratchets; do
        if [[ -d "$EXTRACT_DIR/home/reticulum/storage/$sub" ]]; then
            cp -a "$EXTRACT_DIR/home/reticulum/storage/$sub" "$user_rns/storage/"
            echo -e "  ${GREEN}+${NC} ~/.reticulum/storage/${sub}/"
            RESTORED=$((RESTORED + 1))
        fi
    done

    if [[ -f "$EXTRACT_DIR/home/reticulum/storage/known_destinations" ]]; then
        cp -a "$EXTRACT_DIR/home/reticulum/storage/known_destinations" "$user_rns/storage/"
        echo -e "  ${GREEN}+${NC} ~/.reticulum/storage/known_destinations"
        RESTORED=$((RESTORED + 1))
    fi

    chown -R "${TARGET_USER}:${TARGET_USER}" "$user_rns"
    chmod 600 "$user_rns/storage/transport_identity" 2>/dev/null || true
fi

# --- systemd units + drop-ins ---
#
# Drop-ins carry fixes for bugs you have forgotten; moc5's
# 50-canary-pinedio-fix.conf redirects ExecStart at a patched binary, and
# without it the box silently runs the wrong one.
if [[ -d "$EXTRACT_DIR/etc/systemd/system" ]]; then
    unit_n=0
    link_n=0
    while IFS= read -r u; do
        [[ -n "$u" ]] || continue
        cp -a "$u" /etc/systemd/system/ 2>/dev/null && unit_n=$((unit_n + 1))
    done < <(find "$EXTRACT_DIR/etc/systemd/system" -maxdepth 1 -type f \
                  \( -name '*.service' -o -name '*.timer' -o -name '*.socket' \
                     -o -name '*.path' -o -name '*.mount' -o -name '*.target' \) 2>/dev/null)
    # Enablement links, masks and aliases. MUST widen in lockstep with
    # fleet_backup.sh's capture loop: an archive that carries timers is
    # worthless if this half still only looks for *.service. Units restored
    # without their <target>.wants symlink are present, correct, and start on
    # no boot; a depth-1 `-> /dev/null` dropped here silently UNMASKS a unit
    # the operator deliberately masked.
    while IFS= read -r l; do
        [[ -n "$l" ]] || continue
        rel="${l#$EXTRACT_DIR/etc/systemd/system/}"
        mkdir -p "/etc/systemd/system/$(dirname "$rel")"
        cp -a "$l" "/etc/systemd/system/$rel" 2>/dev/null && link_n=$((link_n + 1))
    done < <(find "$EXTRACT_DIR/etc/systemd/system" -mindepth 1 -maxdepth 2 -type l 2>/dev/null)
    while IFS= read -r d; do
        [[ -n "$d" ]] || continue
        rel="${d#$EXTRACT_DIR/etc/systemd/system/}"
        mkdir -p "/etc/systemd/system/$(dirname "$rel")"
        cp -a "$d" "/etc/systemd/system/$rel" 2>/dev/null && unit_n=$((unit_n + 1))
    done < <(find "$EXTRACT_DIR/etc/systemd/system" -mindepth 2 -maxdepth 2 -name '*.conf' 2>/dev/null)
    if [[ $unit_n -gt 0 || $link_n -gt 0 ]]; then
        systemctl daemon-reload 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} /etc/systemd/system/ (${unit_n} units + drop-ins, ${link_n} enablement links, daemon-reloaded)"
        RESTORED=$((RESTORED + 1))
    fi
fi

# --- USER-scope systemd units ---
#
# The system/user split is per-UNIT, not per-box (echo/nomadnet/lxmd/mini are
# user units; map/gateway are system ones). `sudo systemctl` cannot see these,
# so nothing else in this script would notice their absence.
if [[ -d "$EXTRACT_DIR/home/systemd-user" ]]; then
    user_units="${TARGET_HOME}/.config/systemd/user"
    mkdir -p "$user_units"
    if cp -a "$EXTRACT_DIR/home/systemd-user/." "$user_units/" 2>/dev/null; then
        chown -R "${TARGET_USER}:${TARGET_USER}" "$user_units"
        uu_n=$(find "$user_units" -maxdepth 1 -type f 2>/dev/null | wc -l)
        uu_l=$(find "$user_units" -mindepth 2 -maxdepth 2 -type l 2>/dev/null | wc -l)
        echo -e "  ${GREEN}+${NC} ~/.config/systemd/user/ (${uu_n} units, ${uu_l} enablement links)"
        RESTORED=$((RESTORED + 1))
        # A user manager exists only while that user has a session or lingering
        # is on. Its ABSENCE is reported, never absorbed: the files are on disk
        # either way, but nothing has read them yet and `is-enabled` would lie.
        tgt_uid=$(id -u "$TARGET_USER" 2>/dev/null || true)
        if [[ -n "$tgt_uid" ]] && sudo -u "$TARGET_USER" \
                XDG_RUNTIME_DIR="/run/user/${tgt_uid}" \
                systemctl --user daemon-reload 2>/dev/null; then
            echo -e "      user manager daemon-reloaded"
        else
            echo -e "  ${YELLOW}!${NC} user manager not reachable -- these units are ON DISK but UNREAD."
            echo -e "      As ${TARGET_USER}: systemctl --user daemon-reload"
            echo -e "      If they must run headless: loginctl enable-linger ${TARGET_USER}"
        fi
    else
        echo -e "  ${RED}x${NC} ~/.config/systemd/user/ present in archive but NOT restored"
    fi
fi

# --- Custom binaries: restore bytes if present, SHOUT if only recorded ---
#
# The bytes are optional in the archive by design (fleet_backup --include-binaries).
# What must never happen is silence: a box whose ExecStart points at a custom
# binary that is not here will start and fail in a way no config check sees.
if [[ -f "$EXTRACT_DIR/custom_binaries.txt" ]]; then
    if [[ -d "$EXTRACT_DIR/usr/local" ]]; then
        cp -a "$EXTRACT_DIR/usr/local/." /usr/local/ 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} custom binaries restored from archive"
        echo -e "  ${YELLOW}!${NC} VERIFY LINKAGE before trusting them: a binary built on a"
        echo -e "      different distro will not run here (noble links libgpiod.so.2,"
        echo -e "      trixie libgpiod.so.3). Check: ldd <binary>"
        RESTORED=$((RESTORED + 1))
    else
        echo -e "  ${YELLOW}!${NC} ${BOLD}This box had custom binaries that are NOT in this archive:${NC}"
        grep -v '^#' "$EXTRACT_DIR/custom_binaries.txt" 2>/dev/null | while read -r line; do
            echo -e "      ${line}"
        done
        echo -e "      Copy from a peer with a matching sha256, or rebuild. A unit whose"
        echo -e "      ExecStart names one of these will fail until you do."
    fi
fi

# --- crontab + box-local scripts (scripts FIRST, then the crontab) ---
if [[ -d "$EXTRACT_DIR/home/scripts" ]]; then
    script_n=0
    for hs in "$EXTRACT_DIR/home/scripts"/*; do
        [[ -f "$hs" ]] || continue
        cp -a "$hs" "$TARGET_HOME/" && script_n=$((script_n + 1))
    done
    if [[ $script_n -gt 0 ]]; then
        chown "${TARGET_USER}:${TARGET_USER}" "$TARGET_HOME"/*.sh 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} ~/*.sh (${script_n} box-local scripts)"
        RESTORED=$((RESTORED + 1))
    fi
fi
if [[ -f "$EXTRACT_DIR/home/crontab.txt" ]]; then
    if crontab -u "$TARGET_USER" "$EXTRACT_DIR/home/crontab.txt" 2>/dev/null; then
        echo -e "  ${GREEN}+${NC} crontab (${TARGET_USER})"
        RESTORED=$((RESTORED + 1))
    else
        echo -e "  ${YELLOW}!${NC} crontab restore FAILED — reinstate by hand from"
        echo -e "      ${EXTRACT_DIR}/home/crontab.txt"
    fi
fi

# --- Project-level Claude config ---
if [[ -f "$EXTRACT_DIR/opt/meshforge/.claude.json" ]]; then
    cp -a "$EXTRACT_DIR/opt/meshforge/.claude.json" "$INSTALL_DIR/.claude.json"
    echo -e "  ${GREEN}+${NC} /opt/meshforge/.claude.json"
    RESTORED=$((RESTORED + 1))
fi

echo ""
echo -e "  Restored ${BOLD}${RESTORED}${NC} items"

# ─────────────────────────────────────────────────────────────────
# Phase 5: Restart services
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[5/6] Restarting services...${NC}"

STARTED=0

for svc in meshtasticd rnsd; do
    if systemctl is-enabled "$svc" &>/dev/null 2>&1; then
        if systemctl start "$svc" 2>/dev/null; then
            echo -e "  ${GREEN}+${NC} Started ${svc}"
            STARTED=$((STARTED + 1))
        else
            echo -e "  ${YELLOW}!${NC} ${svc} failed to start (check: journalctl -u ${svc})"
        fi
    else
        echo -e "  ${YELLOW}!${NC} ${svc} not enabled"
    fi
done

for svc in meshforge meshforge-map; do
    if systemctl is-enabled "$svc" &>/dev/null 2>&1; then
        systemctl start "$svc" 2>/dev/null || true
        echo -e "  ${GREEN}+${NC} Started ${svc}"
        STARTED=$((STARTED + 1))
    fi
done

# ─────────────────────────────────────────────────────────────────
# Phase 6: Verify
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[6/6] Verifying restore...${NC}"

# Check RNS identity
if [[ -f /etc/reticulum/storage/transport_identity ]]; then
    IDENTITY_SIZE=$(stat -c %s /etc/reticulum/storage/transport_identity 2>/dev/null || echo 0)
    if [[ "$IDENTITY_SIZE" -gt 0 ]]; then
        IDENTITY_HASH=$(sha256sum /etc/reticulum/storage/transport_identity | cut -c1-16)
        echo -e "  ${GREEN}+${NC} RNS transport identity: ${BOLD}${IDENTITY_HASH}...${NC}"
    else
        echo -e "  ${RED}x${NC} RNS transport identity is empty!"
    fi
else
    echo -e "  ${YELLOW}!${NC} No RNS transport identity (new identity will be generated)"
fi

# Check gateway identity
if [[ -f "${TARGET_HOME}/.config/meshforge/gateway_identity" ]]; then
    echo -e "  ${GREEN}+${NC} Gateway identity present"
else
    echo -e "  ${YELLOW}!${NC} No gateway identity (will be generated on first gateway start)"
fi

# Check meshtasticd config
if [[ -f /etc/meshtasticd/config.yaml ]]; then
    echo -e "  ${GREEN}+${NC} meshtasticd config present"
else
    echo -e "  ${YELLOW}!${NC} No meshtasticd config"
fi

# Check Claude memory
local_claude_mem="${TARGET_HOME}/.claude/memory"
if [[ -d "$local_claude_mem" ]]; then
    mem_count=$(ls "$local_claude_mem/"*.md 2>/dev/null | wc -l)
    echo -e "  ${GREEN}+${NC} Claude memory: ${mem_count} files restored"
else
    echo -e "  ${YELLOW}!${NC} No Claude memory files"
fi

# Run post-install verification if available
if [[ -f "$INSTALL_DIR/scripts/verify_post_install.sh" ]]; then
    echo ""
    echo -e "  Running post-install verification..."
    bash "$INSTALL_DIR/scripts/verify_post_install.sh" --quiet 2>/dev/null && \
        echo -e "  ${GREEN}+${NC} Post-install verification passed" || \
        echo -e "  ${YELLOW}!${NC} Some verification checks failed (run verify_post_install.sh for details)"
fi

# ─────────────────────────────────────────────────────────────────
# Done
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}╔════════════════════════════════════════════════════════╗${NC}"
if [[ $ETC_RESTORE_FAILED -gt 0 ]]; then
echo -e "${CYAN}║  ${RED}Restore INCOMPLETE${CYAN} (see warnings above)              ║${NC}"
else
echo -e "${CYAN}║  ${GREEN}Restore complete!${CYAN}                                     ║${NC}"
fi
echo -e "${CYAN}╚════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "  Node:       ${BOLD}$(hostname -s)${NC}"
echo -e "  From:       ${BACKUP_NAME}"
echo -e "  Restored:   ${RESTORED} items"
echo -e "  Services:   ${STARTED} started"
echo ""
echo -e "  ${CYAN}Next steps:${NC}"
echo -e "    1. Verify radio at http://localhost:9443"
echo -e "    2. Check RNS: rnstatus"
echo -e "    3. Launch TUI: sudo meshforge"
echo ""

# Exit honestly: an /etc leg that failed must not read as a clean restore.
if [[ $ETC_RESTORE_FAILED -gt 0 ]]; then
    echo -e "  ${RED}INCOMPLETE:${NC} ${ETC_RESTORE_FAILED} item(s) failed to restore — /etc and/or the Meshtastic node identity, or a ~/.config/meshforge database (see warnings above)" >&2
    exit 3
fi
