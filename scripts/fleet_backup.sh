#!/bin/bash
#
# MeshForge Fleet Backup
#
# Creates a backup archive of critical node state (identity, config, AI memory)
# and optionally pushes it to peer Pis for redundancy.
#
# Near-standalone for disaster-recovery bootstrap: needs bash, tar, python3 (to
# read fleet.json) and its own scripts/lib/ (backup_rotate.sh, backup_secrets.sh —
# it REFUSES to run without them). No MeshForge install required.
#
# What is BACKED UP:
#   /etc/reticulum/              (RNS config + transport identity + keys)
#   /etc/meshtasticd/            (radio daemon config + active HAT configs)
#   ~/.config/meshforge/         (gateway identity, settings, DBs)
#   ~/.claude/memory/            (AI memory — global)
#   ~/.claude/projects/*/memory/ (AI memory — project-specific)
#   ~/.claude/settings.json      (AI settings)
#   ~/.reticulum/                (the USER's RNS identity -- a SEPARATE key
#                                 from the service's above; restoring only one
#                                 rejoins the mesh as a different node)
#   /etc/systemd/system/         (units + drop-ins carrying forgotten fixes)
#   crontab + ~/*.sh             (box-local scripts no install script recreates)
#   custom_binaries.txt          (sha256 of custom /usr/local binaries; the
#                                 bytes only with --include-binaries)
#
# What is NOT backed up (too large, rebuilds over time):
#   ~/.local/share/meshforge/    (5GB+ map/telemetry history)
#   ~/.claude/sessions/          (conversation history)
#
# Fleet config is read from ~/.config/meshforge/fleet.json (local only, never
# committed to the repo). Without fleet.json, only --local mode works.
#
# Usage:
#   sudo bash fleet_backup.sh --local       # Backup this node only
#   sudo bash fleet_backup.sh --push        # Backup + push to peer Pis
#   sudo bash fleet_backup.sh --list        # List available backups
#   sudo bash fleet_backup.sh --rotate      # Prune old backups (newest N + newest of N days; also runs after every backup)
#   sudo bash fleet_backup.sh --help        # Show help
#

set -euo pipefail

# ONE rotation implementation (shipped to the peers by mf_remote_rotate_cmd)
# and ONE secret-exclude list (pinned to utils.state_inventory by test).
_MF_BACKUP_LIB_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib"
for _mf_lib in backup_rotate.sh backup_secrets.sh sqlite_snapshot.py; do
    if [[ ! -r "${_MF_BACKUP_LIB_DIR}/${_mf_lib}" ]]; then
        echo "fleet_backup: missing ${_MF_BACKUP_LIB_DIR}/${_mf_lib} — refusing to run" >&2
        exit 1
    fi
done
# shellcheck source=lib/backup_rotate.sh
source "${_MF_BACKUP_LIB_DIR}/backup_rotate.sh"
# shellcheck source=lib/backup_secrets.sh
source "${_MF_BACKUP_LIB_DIR}/backup_secrets.sh"
# Set by do_rotate / do_push when a rotation could not finish; exits 3 at the end.
ROTATE_FAILED=false
# Set by do_push when a fleet config exists but NO peer received the archive:
# exits 4 (r5: the root timer stayed green with no off-box copy).
PUSH_NONE=false
# Set by do_local_backup: the archive it wrote (push reads it; no $(...)).
LAST_ARCHIVE=""

# Colors (matching reinstall.sh)
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Defaults
INSTALL_DIR="/opt/meshforge"
QUIET=false
ACTION=""
# Bulky custom binaries (a locally built meshtasticd is ~88 MB) are recorded by
# sha256 by default and copied only on request -- a peer push runs over a Pi
# fleet's network, and provenance is what a re-image actually loses.
INCLUDE_BINARIES=false

# ─────────────────────────────────────────────────────────────────
# Detect real user home (handles sudo)
# ─────────────────────────────────────────────────────────────────
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    REAL_USER="$SUDO_USER"
elif [[ "${USER:-$(whoami)}" != "root" ]]; then
    REAL_USER="${USER:-$(whoami)}"
else
    # Bare root (e.g. systemd unit with no User=) — find first real user.
    # HOME isn't reliable here: systemd doesn't export it, and `set -u` trips.
    REAL_USER=$(getent passwd | awk -F: '$3 >= 1000 && $3 < 60000 {print $1; exit}')
fi

if [[ -z "${REAL_USER:-}" ]]; then
    echo -e "${RED}Error: No real user (UID >= 1000) found on this system${NC}" >&2
    exit 1
fi

REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)

if [[ -z "$REAL_HOME" ]]; then
    echo -e "${RED}Error: Cannot determine home directory for $REAL_USER${NC}"
    exit 1
fi

# MF_FLEET_BACKUP_BASE / MF_FLEET_CONFIG: also set by commands/fleet_backup.py
# rotate_backups (the TUI honours fleet.json backup_dir); test seams (tests/test_backup_rotate.py
# runs --rotate against a planted store). Unset under systemd and sudo.
BACKUP_BASE="${MF_FLEET_BACKUP_BASE:-${REAL_HOME}/.meshforge-fleet-backups}"
FLEET_CONFIG="${MF_FLEET_CONFIG:-${REAL_HOME}/.config/meshforge/fleet.json}"
HOSTNAME_SHORT=$(hostname -s)

# ─────────────────────────────────────────────────────────────────
# Helper functions
# ─────────────────────────────────────────────────────────────────
log_info() {
    $QUIET || echo -e "  ${GREEN}+${NC} $1" >&2
}

log_warn() {
    echo -e "  ${YELLOW}!${NC} $1" >&2
}

log_error() {
    echo -e "  ${RED}x${NC} $1" >&2
}

log_header() {
    $QUIET || echo -e "${CYAN}$1${NC}" >&2
}

# Safe SQLite backup — archive what a WAL-mode DB HOLDS, not just its .db.
#
# 2026-12-14 (outside review of the WAL-anchor seam 372ad124): the seam keeps
# each DB open, so -wal persists and recent commits live THERE. This used the
# sqlite3 CLI (present on ONE box) and otherwise `cp -a` of the .db ALONE —
# every nightly archive dropped the WAL's rows (500 -> 0). Now: one read-only
# backup-API snapshot (lib/sqlite_snapshot.py; python3 is always present, the
# CLI is gone — it opened read-WRITE as root). If the snapshot fails, the .db
# is never copied without its -wal, and a non-empty -wal makes the run a
# named gap (-gap archive, exit 2): a torn copy is said, never quiet.
safe_sqlite_backup() {
    local src="$1"
    local dst="$2"

    if [[ ! -f "$src" ]]; then
        return 1
    fi
    mkdir -p "$(dirname "$dst")" || return 1

    # timeout: Connection.backup retries BUSY/LOCKED with no deadline (an
    # EXCLUSIVE holder hung it >100 s, Fable r1) — a bound falls through to
    # the named-gap path instead of the unit's 600 s kill with no archive.
    timeout "${MF_SQLITE_SNAPSHOT_TIMEOUT:-120}" \
        python3 -I "${_MF_BACKUP_LIB_DIR}/sqlite_snapshot.py" "$src" "$dst" \
        && return 0

    log_warn "$(basename "$src"): consistent snapshot FAILED — copying .db with its -wal"
    rm -f "$dst" "${dst}-wal" "${dst}.part" "${dst}.part-wal" "${dst}.part-shm" "${dst}.part-journal"
    if ! cp -a "$src" "$dst"; then
        rm -f "$dst"
        return 1
    fi
    if [[ -s "${src}-wal" ]]; then
        if ! cp -a "${src}-wal" "${dst}-wal"; then
            rm -f "$dst" "${dst}-wal"
            return 1
        fi
    fi
    # A raw copy is never a verified snapshot (torn, corrupt, or taken under
    # a lock the snapshot timed out on) — always a named gap.
    echo "sqlite:$(basename "$src") (raw copy, not a verified snapshot)" \
        >> "${IDENTITY_GAP_FLAG:-/dev/null}"
    return 0
}

# backup_config_dbs CFG_DIR STAGING_DIR — every SQLite store under
# ~/.config/meshforge, including mesh_bridge_queues/ (the bridge's durable
# queues; never archived before 2026-12-14). A DB that cannot be captured is
# a named gap (-gap archive, exit 2), never a quiet warning (Fable r1). A
# symlinked *.db is kept as the link (cp -a, as before) — the root timer
# never follows a user-made link into an archive.
backup_config_dbs() {
    local cfg="$1" staging="$2" db rel
    for db in "$cfg"/*.db "$cfg"/mesh_bridge_queues/*.db; do
        [[ -e "$db" || -L "$db" ]] || continue
        rel="${db#"$cfg"/}"
        if [[ -L "$db" ]]; then
            mkdir -p "$(dirname "$staging/$rel")" && cp -a "$db" "$staging/$rel" && continue
        elif safe_sqlite_backup "$db" "$staging/$rel"; then
            continue
        fi
        log_warn "${rel}: NOT captured"
        echo "sqlite:${rel} (NOT captured)" >> "${IDENTITY_GAP_FLAG:-/dev/null}"
    done
}

# backup_rns_address_book STORAGE DEST_DB LABEL: RNS 1.6 keeps known
# destinations AND ratchets in known_destinations.db and removes the old files.
# Older RNS has no such file: silent. Not captured = a named gap.
backup_rns_address_book() {
    local db="$1/known_destinations.db" dest="$2" label="$3"
    [[ -f "$db" ]] || return 0
    if safe_sqlite_backup "$db" "$dest"; then
        log_info "${label}/known_destinations.db"
        backed_up=$((${backed_up:-0} + 1))
        return 0
    fi
    log_warn "${label}/known_destinations.db: NOT captured"
    echo "sqlite:${label}/known_destinations.db (NOT captured)" >> "${IDENTITY_GAP_FLAG:-/dev/null}"
}

# Read a key from fleet.json using python3 (available on RPi OS)
# Falls back gracefully if python3 or fleet.json is missing
fleet_config_get() {
    local key="$1"
    local default="${2:-}"

    if [[ ! -f "$FLEET_CONFIG" ]]; then
        echo "$default"
        return
    fi

    python3 -c "
import json, sys
try:
    with open('$FLEET_CONFIG') as f:
        cfg = json.load(f)
    keys = '$key'.split('.')
    val = cfg
    for k in keys:
        val = val[k]
    if isinstance(val, (dict, list)):
        print(json.dumps(val))
    else:
        print(val)
except (KeyError, TypeError, json.JSONDecodeError):
    print('$default')
" 2>/dev/null || echo "$default"
}

# Get list of backup target hostnames for this node
get_backup_targets() {
    if [[ ! -f "$FLEET_CONFIG" ]]; then
        return
    fi

    python3 -c "
import json
try:
    with open('$FLEET_CONFIG') as f:
        cfg = json.load(f)
    this_host = cfg.get('this_host', '')
    peers = cfg.get('peers', {})
    if this_host in peers:
        targets = peers[this_host].get('backup_targets', [])
        for t in targets:
            if t in peers:
                # names-first (Arc 2): a 'name' key wins (ssh/DNS resolves
                # it fresh each run); 'ip' stays the documented fallback.
                # A peer with NEITHER is emitted as a SKIP sentinel — the
                # caller warns, so backup coverage never shrinks silently.
                addr = peers[t].get('name') or peers[t].get('ip', '')
                if addr:
                    print(f\"{t} {addr}\")
                else:
                    print(f\"SKIP {t}\")
except (json.JSONDecodeError, KeyError):
    pass
" 2>/dev/null
}

# --- /etc/meshforge (noc.yaml, waivers) + /etc/mosquitto (broker) ---
# 2026-12-02 state inventory (utils.state_inventory): /etc/mosquitto was in
# NO backup layer (conf.d/01-meshanchor.conf is hand-made); /etc/meshforge
# only in the monthly fleet-vault capture. Small text trees, copied whole
# MINUS secret-shaped names (lib/backup_secrets.sh): this tar is plaintext
# and scp'd to every peer, so a broker password_file / psk / TLS key must
# not ride it. A key there belongs in identity_backup (encrypted) — the
# state audit flags it until it is. A failed copy leaves NO partial tree.
# Literal staging paths (not a loop variable): test_backup_restore_pair
# reads `$staging/<path>` to pair every category with a restore leg.
# Prints the number of trees captured (stdout); warnings go to stderr.
# MF_ETC_ROOT: test seam (unset in production -> /etc).
backup_etc_trees() {
    local staging="$1" etc_root="${MF_ETC_ROOT:-/etc}" n=0
    if [[ -d "$etc_root/meshforge" ]]; then
        if mf_copy_tree_no_secrets "$etc_root/meshforge" "$staging/etc/meshforge"; then
            log_info "/etc/meshforge/ (secret-shaped names excluded)"
            n=$((n + 1))
        else
            log_warn "/etc/meshforge/ present but NOT captured"
        fi
    fi
    if [[ -d "$etc_root/mosquitto" ]]; then
        if mf_copy_tree_no_secrets "$etc_root/mosquitto" "$staging/etc/mosquitto"; then
            log_info "/etc/mosquitto/ (secret-shaped names excluded)"
            n=$((n + 1))
        else
            log_warn "/etc/mosquitto/ present but NOT captured"
        fi
    fi
    echo "$n"
}

# --- meshtasticd NODE STATE (the identity, not the config) ---
#
# WHY (2026-09-12, measured, and it cost a real identity): /etc/meshtasticd is
# CONFIGURATION. The node's own identity lives in the daemon's state root
# (fsdir), <fsdir>/prefs: the device/config protos carry the node number and
# its PKI keypair, beside the channel table and the node DB. On moc5's reflash
# that day only /etc/meshtasticd was captured, the package postinst
# auto-started meshtasticd, and the box came back as a different node wearing
# the same name. Nothing warned; the restore reported success.
#
# WHICH fsdir (2026-12-03, first content-level restore drill, RESTORE-1):
# meshtasticd uses --fsdir/-d, else $HOME/.portduino/default of the user it
# RUNS AS. The packaged unit runs as `meshtasticd` (home /var/lib/meshtasticd);
# six fleet boxes run it as ROOT (/root/.portduino). This leg captured only the
# /var/lib tree: three archives held a months-stale identity, two held none,
# and the restore preview said "+ the Meshtastic NODE identity".
#
# So: (1) ASK the unit which root is live — scripts/meshtasticd_state_root.py,
# the SAME resolver the radio tx-power pane uses (utils.radio_txpower_truth);
# (2) capture every known tree that exists, each at its own path (a stale tree
# put back where it was is harmless); (3) the archive is complete only if the
# LIVE root sits inside a tree captured this run AND its staged prefs/ hold a
# regular device.proto or config.proto (symlinks refused: a staged link would
# hold no identity). A stopped daemon with no tree on disk has nothing to lose.
# Anything else — live root unresolvable, outside the known trees, unreadable,
# copy failed, empty — lands in IDENTITY_GAP_FLAG with the reason, so a stale
# tree can never stand in for the live one. (4) The DECISION is written into
# the archive as meshtasticd_state.txt (live=, state=, verdict=, reason=): the
# ONE record fleet_restore.sh reads, so the writer and the reader can never
# disagree on whether this archive brings the identity back (Fable r3: a gap
# archive restored with zero failures because the reader re-derived it).
#
# Literal staging paths: test_backup_restore_pair reads `$staging/<path>`.
# Prints the number of trees captured (stdout); warnings go to stderr.
# Test seams (unset in production): MF_STATE_ROOT (prefix for the live paths),
# MF_MESHTASTICD_LIVE (the resolver's one-line answer: SEEN <root> <state> / ABSENT / UNOBSERVABLE).
MTD_STATE_TREES=(/var/lib/meshtasticd/.portduino /root/.portduino)

_mtd_gap() {
    echo -e "  ${RED}!${NC} $1 - the Meshtastic NODE IDENTITY is NOT in this archive." >&2
    echo "meshtasticd-node-identity" >> "${IDENTITY_GAP_FLAG:-/dev/null}"
}

# _capture_mtd_tree <live dir> <staging dir> <shown> — 0 captured, 1 absent,
# 2 failed (the tree exists and was NOT captured), 4 unobservable (cannot
# search the parent, so cannot tell whether a tree exists). Warns on stderr;
# never leaves a partial copy behind.
_capture_mtd_tree() {
    local src="$1" dst="$2" shown="$3" err=""
    if [[ ! -x "$(dirname "$src")" ]]; then
        # /root is mode 700: an unprivileged run cannot even SEE whether the
        # tree exists. That is unobservable, not absent.
        if [[ -d "$(dirname "$src")" ]]; then
            echo -e "  ${RED}!${NC} ${shown}/ UNREADABLE (cannot search $(dirname "$shown")) -" \
                    "run the backup as root" >&2
            return 4
        fi
        return 1
    fi
    [[ -e "$src" || -L "$src" ]] || return 1
    # A symlink (the tree itself or anything inside it) would be archived AS
    # the link: the tar holds no identity while every check that follows the
    # link on the live box says it does (Fable r2). Refuse, loudly.
    if [[ -L "$src" ]] || [[ -n "$(find "$src" -type l -print -quit 2>/dev/null)" ]]; then
        echo -e "  ${RED}!${NC} ${shown}/ is or contains a symbolic link - NOT captured" \
                "(the archive would hold the link, not the node state)" >&2
        return 2
    fi
    [[ -d "$src" ]] || { echo -e "  ${RED}!${NC} ${shown} is not a directory - NOT captured" >&2; return 2; }
    if [[ ! -r "$src" || ! -x "$src" ]]; then
        echo -e "  ${RED}!${NC} ${shown}/ UNREADABLE - run the backup as root" >&2
        return 2
    fi
    if err=$(mkdir -p "$(dirname "$dst")" 2>&1) && err=$(cp -a "$src" "$dst" 2>&1); then
        log_info "${shown}/ (meshtasticd state, $(find "$src" -name '*.proto' 2>/dev/null | wc -l) proto file(s))"
        return 0
    fi
    rm -rf -- "$dst" || true
    echo -e "  ${RED}!${NC} ${shown}/ copy FAILED: ${err%%$'\n'*}" >&2
    return 2
}

# _mtd_has_identity <staged prefs dir> <staging root> — the staged prefs dir
# resolves INSIDE the staging tree and holds a NON-EMPTY regular device.proto
# or config.proto (the files that carry the node number + PKI keypair; a
# nodes.proto alone is the node DB, a zero-byte proto is a truncated write).
_mtd_has_identity() {
    local prefs="$1" sroot real
    sroot=$(realpath -e -- "$2" 2>/dev/null) || return 1
    real=$(realpath -e -- "$prefs" 2>/dev/null) || return 1
    [[ "$real" == "$sroot/"* ]] || return 1
    [[ -s "$prefs/device.proto" && -f "$prefs/device.proto" && ! -L "$prefs/device.proto" ]] \
        || [[ -s "$prefs/config.proto" && -f "$prefs/config.proto" && ! -L "$prefs/config.proto" ]]
}

backup_meshtasticd_state() {
    local staging="$1" sroot="${MF_STATE_ROOT:-}" n=0 rc live t cap_var=1 cap_root=1
    local v_live="" v_state="" v_verdict="" v_reason=""
    rc=0; _capture_mtd_tree "$sroot/var/lib/meshtasticd/.portduino" \
        "$staging/var/lib/meshtasticd/.portduino" /var/lib/meshtasticd/.portduino || rc=$?
    [[ $rc -eq 0 ]] && n=$((n + 1)); cap_var=$rc
    rc=0; _capture_mtd_tree "$sroot/root/.portduino" \
        "$staging/root/.portduino" /root/.portduino || rc=$?
    [[ $rc -eq 0 ]] && n=$((n + 1)); cap_root=$rc

    live="${MF_MESHTASTICD_LIVE-$(python3 -B "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/meshtasticd_state_root.py" 2>/dev/null)}"
    case "$live" in
        ABSENT)
            # No meshtasticd unit here. A tree that EXISTS and failed to copy is
            # still a gap; an unsearchable /root on a radio-less box is not.
            # The decision is RECORDED either way (Fable r4): a silent archive
            # with /etc/meshtasticd in it is indistinguishable from a pre-record
            # one, and the reader would call it identity-less.
            v_live="ABSENT"
            if [[ $cap_var -eq 2 || $cap_root -eq 2 ]]; then
                v_verdict="gap" v_reason="a meshtasticd state tree could not be captured"
            else
                v_verdict="no-unit" v_reason="no meshtasticd unit on this box"
            fi
            ;;
        "SEEN /"*" running"|"SEEN /"*" stopped"|"SEEN /"*" unknown")
            local rest="${live#SEEN }" p tree="" tree_rc=1
            p="${rest% *}"; v_state="${rest##* }"; v_live="$p"
            for t in "${MTD_STATE_TREES[@]}"; do
                if [[ "$p" == "$t" || "$p" == "$t/"* ]]; then
                    tree="$t"
                fi
            done
            case "$tree" in
                /var/lib/meshtasticd/.portduino) tree_rc=$cap_var ;;
                /root/.portduino) tree_rc=$cap_root ;;
            esac
            if [[ -z "$tree" ]]; then
                v_verdict="gap" v_reason="meshtasticd's live state root ${p} is outside the trees this backup captures (${MTD_STATE_TREES[*]})"
            elif [[ $tree_rc -eq 1 && "$v_state" == "stopped" ]]; then
                # Installed, stopped, never wrote state (the tree is OBSERVED
                # absent): no identity on disk to lose. Not a gap (Fable r2).
                v_verdict="no-state" v_reason="meshtasticd is stopped and ${tree}/ does not exist"
                echo -e "  ${YELLOW}!${NC} ${v_reason} - no node state on disk to capture" >&2
            elif [[ $tree_rc -ne 0 ]]; then
                v_verdict="gap" v_reason="meshtasticd's live state root ${p} was not captured (${tree}/ $(case $tree_rc in 1) echo absent ;; 4) echo unobservable ;; *) echo unreadable/failed ;; esac))"
            elif ! _mtd_has_identity "$staging$p/prefs" "$staging"; then
                v_verdict="gap" v_reason="meshtasticd's live state root ${p} holds no non-empty prefs/device.proto or config.proto"
            else
                v_verdict="complete"
            fi
            ;;
        *)
            v_live="UNOBSERVABLE" v_verdict="gap"
            v_reason="cannot tell which state root meshtasticd uses (${live:-resolver printed nothing; run: python3 -B scripts/meshtasticd_state_root.py})"
            ;;
    esac
    [[ "$v_verdict" == "gap" ]] && _mtd_gap "$v_reason"
    if [[ -n "$v_verdict" ]]; then
        # One line per key; every value is flattened so none can forge a key.
        printf 'live=%s\nstate=%s\nverdict=%s\nreason=%s\n' "${v_live//$'\n'/ }" \
            "${v_state:-unknown}" "$v_verdict" "${v_reason//$'\n'/ }" > "$staging/meshtasticd_state.txt"
    fi
    echo "$n"
}

# ─────────────────────────────────────────────────────────────────
# Create local backup
# ─────────────────────────────────────────────────────────────────
do_local_backup() {
    local timestamp
    timestamp=$(date +%Y%m%d-%H%M%S)
    local archive_name="${HOSTNAME_SHORT}-${timestamp}"
    local tmpdir
    # Staging on DISK by default: /tmp is a RAM tmpfs on these Pis, and a copy
    # of every backed-up file sat in it for the whole run (operator 12-03:
    # "keep [memory] low"). MF_BACKUP_STAGING overrides (the unit sets it).
    local staging_root="${MF_BACKUP_STAGING:-/var/tmp}"
    # A run killed outright (MemoryMax OOM, SIGKILL) skips its EXIT trap, and
    # unlike /tmp, /var/tmp survives a reboot: a stale staging dir would keep
    # plaintext key copies. Remove our own leftovers older than a day (a live
    # run is minutes old; same-second runs are never a day apart).
    find "$staging_root" -maxdepth 1 -type d -name 'meshforge-backup-??????' -mmin +1440 \
        -exec rm -rf -- {} + 2>/dev/null || true
    tmpdir=$(mktemp -d "${staging_root}/meshforge-backup-XXXXXX")

    # Ensure cleanup on exit
    trap "rm -rf '$tmpdir'; rm -f '${IDENTITY_GAP_FLAG:-}'" EXIT

    local staging="${tmpdir}/${archive_name}"
    mkdir -p "$staging"

    log_header "[1/4] Collecting node state..."

    local backed_up=0

    # --- Reticulum config + identity ---
    if [[ -d /etc/reticulum ]]; then
        mkdir -p "$staging/etc/reticulum/storage"

        # Config file
        if [[ -f /etc/reticulum/config ]]; then
            cp -a /etc/reticulum/config "$staging/etc/reticulum/config"
            log_info "/etc/reticulum/config"
            backed_up=$((backed_up + 1))
        fi

        # Transport identity (CRITICAL — irreplaceable)
        if [[ -f /etc/reticulum/storage/transport_identity ]]; then
            cp -a /etc/reticulum/storage/transport_identity "$staging/etc/reticulum/storage/transport_identity"
            log_info "/etc/reticulum/storage/transport_identity (CRITICAL)"
            backed_up=$((backed_up + 1))
        fi

        # Service identities
        if [[ -d /etc/reticulum/storage/identities ]]; then
            cp -a /etc/reticulum/storage/identities "$staging/etc/reticulum/storage/identities"
            log_info "/etc/reticulum/storage/identities/"
            backed_up=$((backed_up + 1))
        fi

        # Key ratchets
        if [[ -d /etc/reticulum/storage/ratchets ]]; then
            cp -a /etc/reticulum/storage/ratchets "$staging/etc/reticulum/storage/ratchets"
            log_info "/etc/reticulum/storage/ratchets/"
            backed_up=$((backed_up + 1))
        fi

        # Known destinations (peer address book)
        if [[ -f /etc/reticulum/storage/known_destinations ]]; then
            cp -a /etc/reticulum/storage/known_destinations "$staging/etc/reticulum/storage/known_destinations"
            log_info "/etc/reticulum/storage/known_destinations"
            backed_up=$((backed_up + 1))
        fi

        backup_rns_address_book /etc/reticulum/storage \
            "$staging/etc/reticulum/storage/known_destinations.db" /etc/reticulum/storage

        # Interfaces directory (operator-managed RNS interface plugins, if any)
        if [[ -d /etc/reticulum/interfaces ]]; then
            cp -a /etc/reticulum/interfaces "$staging/etc/reticulum/interfaces"
            log_info "/etc/reticulum/interfaces/"
            backed_up=$((backed_up + 1))
        fi
    fi

    # --- Reticulum USER identity (a SECOND, different key) ---
    #
    # A box has TWO RNS identities: the rnsd SERVICE's under /etc/reticulum
    # (above) and the invoking user's under ~/.reticulum. Different keys,
    # different destination hashes. Restoring only one is the classic
    # half-migration: the box rejoins the mesh as a DIFFERENT node for
    # whichever half you missed, so peers' path tables, LXMF propagation
    # state and any hash-keyed allowlist silently stop matching -- and
    # nothing warns you.
    #
    # Gap found 2026-09-11 while preparing the moc5 reflash: this script had
    # 21 references to /etc/reticulum and ZERO to ~/.reticulum, i.e. exactly
    # the half-migration docs/install.md warns readers about, inverted.
    local user_rns="${REAL_HOME}/.reticulum"
    if [[ -d "$user_rns" ]]; then
        mkdir -p "$staging/home/reticulum/storage"

        if [[ -f "$user_rns/config" ]]; then
            cp -a "$user_rns/config" "$staging/home/reticulum/config"
            log_info "~/.reticulum/config"
            backed_up=$((backed_up + 1))
        fi

        if [[ -f "$user_rns/storage/transport_identity" ]]; then
            cp -a "$user_rns/storage/transport_identity" \
                  "$staging/home/reticulum/storage/transport_identity"
            log_info "~/.reticulum/storage/transport_identity (CRITICAL)"
            backed_up=$((backed_up + 1))
        fi

        for sub in identities ratchets; do
            if [[ -d "$user_rns/storage/$sub" ]]; then
                cp -a "$user_rns/storage/$sub" "$staging/home/reticulum/storage/$sub"
                log_info "~/.reticulum/storage/${sub}/"
                backed_up=$((backed_up + 1))
            fi
        done

        if [[ -f "$user_rns/storage/known_destinations" ]]; then
            cp -a "$user_rns/storage/known_destinations" \
                  "$staging/home/reticulum/storage/known_destinations"
            log_info "~/.reticulum/storage/known_destinations"
            backed_up=$((backed_up + 1))
        fi
        backup_rns_address_book "$user_rns/storage" \
            "$staging/home/reticulum/storage/known_destinations.db" "~/.reticulum/storage"
    fi

    # --- meshtasticd config ---
    if [[ -d /etc/meshtasticd ]]; then
        mkdir -p "$staging/etc/meshtasticd/config.d"

        if [[ -f /etc/meshtasticd/config.yaml ]]; then
            cp -a /etc/meshtasticd/config.yaml "$staging/etc/meshtasticd/config.yaml"
            log_info "/etc/meshtasticd/config.yaml"
            backed_up=$((backed_up + 1))
        fi

        # Active HAT configs
        if ls /etc/meshtasticd/config.d/*.yaml &>/dev/null 2>&1; then
            cp -a /etc/meshtasticd/config.d/*.yaml "$staging/etc/meshtasticd/config.d/"
            local hat_count
            hat_count=$(ls /etc/meshtasticd/config.d/*.yaml 2>/dev/null | wc -l)
            log_info "/etc/meshtasticd/config.d/ (${hat_count} HAT configs)"
            backed_up=$((backed_up + 1))
        fi
    fi

    # --- /etc/meshforge + /etc/mosquitto (see backup_etc_trees) ---
    backed_up=$((backed_up + $(backup_etc_trees "$staging")))

    # --- meshtasticd NODE STATE (see backup_meshtasticd_state) ---
    backed_up=$((backed_up + $(backup_meshtasticd_state "$staging")))

    # --- Things this project did not install ---
    #
    # A long-lived box accumulates deployment-specific state that no MeshForge
    # script knows about. The failure mode is not "the bytes are gone" -- most
    # of it is rebuildable -- it is that after a re-image you do not KNOW it was
    # ever there. So these three sections RECORD unconditionally and copy what
    # is cheap; bulky binaries are recorded by checksum and copied only on
    # request (see --include-binaries).

    # Custom binaries shadowing a packaged one, e.g. a locally built
    # meshtasticd in /usr/local/sbin. These are large (~88 MB) and usually
    # recoverable from a peer with an identical build or from a build recipe,
    # so the default records provenance rather than taxing every peer push.
    local localbin_manifest="$staging/custom_binaries.txt"
    local found_bins=0
    for d in /usr/local/sbin /usr/local/bin; do
        [[ -d "$d" ]] || continue
        while IFS= read -r binpath; do
            [[ -n "$binpath" ]] || continue
            # Skip small wrapper scripts -- those are pip/pipx shims, not builds
            local bsize
            bsize=$(stat -c %s "$binpath" 2>/dev/null || echo 0)
            [[ "$bsize" -gt 1048576 ]] || continue
            if [[ $found_bins -eq 0 ]]; then
                {
                    echo "# Custom binaries present on ${HOSTNAME_SHORT} at backup time."
                    echo "# NOT included in this archive unless --include-binaries was used."
                    echo "# sha256  size  mtime  path"
                } > "$localbin_manifest"
            fi
            printf '%s  %s  %s  %s\n' \
                "$(sha256sum "$binpath" 2>/dev/null | cut -d' ' -f1)" \
                "$bsize" \
                "$(date -u -r "$binpath" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)" \
                "$binpath" >> "$localbin_manifest"
            found_bins=$((found_bins + 1))
            if $INCLUDE_BINARIES; then
                mkdir -p "$staging${d}"
                cp -a "$binpath" "$staging${binpath}"
            fi
        done < <(find "$d" -maxdepth 1 -type f -perm -u+x 2>/dev/null)
    done
    if [[ $found_bins -gt 0 ]]; then
        if $INCLUDE_BINARIES; then
            log_info "custom binaries (${found_bins}, BYTES INCLUDED)"
        else
            log_info "custom_binaries.txt (${found_bins} recorded by sha256, bytes NOT included)"
        fi
        backed_up=$((backed_up + 1))
    fi

    # systemd units, ENABLEMENT LINKS and drop-ins carrying fixes for bugs you
    # have forgotten. Until 2026-09-13 this captured only maxdepth-1
    # `*.service` FILES, silently dropping every .timer -- including
    # meshtasticd-restart.timer, the VSZ-leak band-aid persistent_issues.md
    # says must STAY, and meshforge-backup.timer, this script's own schedule --
    # and all 76 `*.wants/` enablement symlinks. The archive reported success
    # either way (honest_failure_modes #9: a silent partial must leave a
    # witness). Types and both halves of the pair widen TOGETHER; see the
    # mirror loop in fleet_restore.sh.
    # Tiny, always included. The moc5 case: a 50-canary-pinedio-fix.conf
    # drop-in redirecting ExecStart at the patched binary -- invisible in any
    # config backup, and the box silently runs the WRONG binary without it.
    if [[ -d /etc/systemd/system ]]; then
        local unit_count=0
        mkdir -p "$staging/etc/systemd/system"
        while IFS= read -r unit; do
            [[ -n "$unit" ]] || continue
            cp -a "$unit" "$staging/etc/systemd/system/" 2>/dev/null && \
                unit_count=$((unit_count + 1))
        done < <(find /etc/systemd/system -maxdepth 1 -type f \
                      \( -name '*.service' -o -name '*.timer' -o -name '*.socket' \
                         -o -name '*.path' -o -name '*.mount' -o -name '*.target' \) 2>/dev/null)
        # Symlinks carry three things no unit FILE does, at TWO depths:
        #   depth 2  <target>.wants/<unit>  -- enablement. The target is
        #            whatever the unit DECLARES, so a live timer can sit in
        #            default.target.wants while declaring WantedBy=timers.target;
        #            never read just one directory.
        #   depth 1  <unit> -> /dev/null    -- a MASK. meshanchor-daemon.service
        #            is masked on this box: a deliberate human decision, and a
        #            restore that drops it silently re-arms the daemon
        #            (memory: a deliberate ABSENCE is a decision, not a gap).
        #   depth 1  <alias> -> <unit>      -- Alias= names (sshd.service).
        # Without these a restore reinstates every unit file with NOTHING
        # ENABLED and every mask lifted, and says "+ units" either way.
        local link_count=0
        while IFS= read -r link; do
            [[ -n "$link" ]] || continue
            local rel_link
            rel_link="${link#/etc/systemd/system/}"
            mkdir -p "$staging/etc/systemd/system/$(dirname "$rel_link")"
            cp -a "$link" "$staging/etc/systemd/system/$rel_link" 2>/dev/null && \
                link_count=$((link_count + 1))
        done < <(find /etc/systemd/system -mindepth 1 -maxdepth 2 -type l 2>/dev/null)
        while IFS= read -r dropin; do
            [[ -n "$dropin" ]] || continue
            local dropin_dir
            dropin_dir=$(dirname "$dropin")
            mkdir -p "$staging${dropin_dir}"
            cp -a "$dropin" "$staging${dropin}" 2>/dev/null && \
                unit_count=$((unit_count + 1))
        done < <(find /etc/systemd/system -mindepth 2 -maxdepth 2 -name '*.conf' 2>/dev/null)
        if [[ $unit_count -gt 0 || $link_count -gt 0 ]]; then
            log_info "/etc/systemd/system/ (${unit_count} units + drop-ins, ${link_count} enablement links)"
            backed_up=$((backed_up + 1))
        fi
    fi

    # USER-scope units. The system/user split is per-UNIT, not per-box: echo,
    # nomadnet, lxmd and mini-dudeai are user units here while the map and
    # gateway are system ones, and `sudo systemctl` cannot even see the user
    # ones. Captured by no other step until 2026-09-13 -- 26 unit files and 16
    # enablement links on this box went into every archive as silence.
    local user_units="${REAL_HOME}/.config/systemd/user"
    if [[ -d "$user_units" ]]; then
        local uu_files uu_links
        uu_files=$(find "$user_units" -maxdepth 1 -type f 2>/dev/null | wc -l)
        uu_links=$(find "$user_units" -mindepth 2 -maxdepth 2 -type l 2>/dev/null | wc -l)
        if [[ $uu_files -gt 0 || $uu_links -gt 0 ]]; then
            mkdir -p "$staging/home/systemd-user"
            if cp -a "$user_units/." "$staging/home/systemd-user/" 2>/dev/null; then
                log_info "~/.config/systemd/user/ (${uu_files} units, ${uu_links} enablement links)"
                backed_up=$((backed_up + 1))
            else
                log_warn "~/.config/systemd/user/ present but NOT captured -- user units will not survive a restore"
            fi
        fi
    fi

    # The user's crontab and any box-local scripts it calls. Found on moc5:
    # ~/power_capture.sh, running every minute, referenced by cron, present in
    # no repo -- no install script would ever recreate it.
    local cron_tmp="$staging/home/crontab.txt"
    mkdir -p "$staging/home"
    if crontab -u "$REAL_USER" -l > "$cron_tmp" 2>/dev/null && [[ -s "$cron_tmp" ]]; then
        log_info "crontab (${REAL_USER})"
        backed_up=$((backed_up + 1))
    else
        rm -f "$cron_tmp"
    fi
    local home_script_count=0
    while IFS= read -r hs; do
        [[ -n "$hs" ]] || continue
        mkdir -p "$staging/home/scripts"
        cp -a "$hs" "$staging/home/scripts/" 2>/dev/null && \
            home_script_count=$((home_script_count + 1))
    done < <(find "$REAL_HOME" -maxdepth 1 -type f -name '*.sh' 2>/dev/null)
    if [[ $home_script_count -gt 0 ]]; then
        log_info "~/*.sh (${home_script_count} box-local scripts)"
        backed_up=$((backed_up + 1))
    fi

    # --- MeshForge user config ---
    local mf_config="${REAL_HOME}/.config/meshforge"
    if [[ -d "$mf_config" ]]; then
        mkdir -p "$staging/home/config/meshforge"

        # Copy non-DB files (json, yaml, identity, ini, etc.)
        for f in "$mf_config"/*.json "$mf_config"/*.yaml "$mf_config"/*.ini; do
            if [[ -f "$f" ]]; then
                cp -a "$f" "$staging/home/config/meshforge/"
            fi
        done

        # Gateway identity (CRITICAL)
        if [[ -f "$mf_config/gateway_identity" ]]; then
            cp -a "$mf_config/gateway_identity" "$staging/home/config/meshforge/gateway_identity"
            log_info "gateway_identity (CRITICAL)"
        fi

        # SQLite databases — consistent snapshots (WAL rows included)
        backup_config_dbs "$mf_config" "$staging/home/config/meshforge"

        # Subdirectories (plugins, lxmf_storage, etc.)
        for subdir in plugins lxmf_storage backups; do
            if [[ -d "$mf_config/$subdir" ]]; then
                cp -a "$mf_config/$subdir" "$staging/home/config/meshforge/$subdir"
            fi
        done

        log_info "~/.config/meshforge/ (configs + databases)"
        backed_up=$((backed_up + 1))
    fi

    # --- Claude Code AI memory ---
    local claude_dir="${REAL_HOME}/.claude"
    if [[ -d "$claude_dir" ]]; then
        # Global memory
        if [[ -d "$claude_dir/memory" ]]; then
            mkdir -p "$staging/home/claude/memory"
            cp -a "$claude_dir/memory/"*.md "$staging/home/claude/memory/" 2>/dev/null || true
            local mem_count
            mem_count=$(find "$claude_dir/memory" -maxdepth 1 -name '*.md' 2>/dev/null | wc -l) \
                || { mem_count="?"; log_warn "~/.claude/memory/ could not be fully read"; }
            log_info "~/.claude/memory/ (${mem_count} global memory files)"
            backed_up=$((backed_up + 1))
        fi

        # Project-specific memories (only memory subdirs, not sessions/history)
        if [[ -d "$claude_dir/projects" ]]; then
            mkdir -p "$staging/home/claude/projects"
            for proj_dir in "$claude_dir/projects"/*/; do
                if [[ -d "${proj_dir}memory" ]]; then
                    local proj_name
                    proj_name=$(basename "$proj_dir")
                    mkdir -p "$staging/home/claude/projects/${proj_name}/memory"
                    cp -a "${proj_dir}memory/"*.md "$staging/home/claude/projects/${proj_name}/memory/" 2>/dev/null || true
                fi
            done
            log_info "~/.claude/projects/*/memory/ (project memories)"
            backed_up=$((backed_up + 1))
        fi

        # Claude settings
        if [[ -f "$claude_dir/settings.json" ]]; then
            mkdir -p "$staging/home/claude"
            cp -a "$claude_dir/settings.json" "$staging/home/claude/settings.json"
            log_info "~/.claude/settings.json"
            backed_up=$((backed_up + 1))
        fi
    fi

    # --- Project-level Claude config ---
    if [[ -f "$INSTALL_DIR/.claude.json" ]]; then
        mkdir -p "$staging/opt/meshforge"
        cp -a "$INSTALL_DIR/.claude.json" "$staging/opt/meshforge/.claude.json"
        log_info "/opt/meshforge/.claude.json"
        backed_up=$((backed_up + 1))
    fi

    if [[ $backed_up -eq 0 ]]; then
        log_warn "No state found to back up"
        rm -rf "$tmpdir"
        trap - EXIT
        return 1
    fi

    # ─────────────────────────────────────────────────────────────
    # Create manifest
    # ─────────────────────────────────────────────────────────────
    log_header "[2/4] Writing manifest..."

    local mf_version="unknown"
    if [[ -f "$INSTALL_DIR/src/__version__.py" ]]; then
        mf_version=$(python3 -c "
import sys; sys.path.insert(0, '$INSTALL_DIR/src')
from __version__ import __version__; print(__version__)
" 2>/dev/null || echo "unknown")
    fi

    local mf_commit="unknown"
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        mf_commit=$(git -C "$INSTALL_DIR" rev-parse --short HEAD 2>/dev/null || echo "unknown")
    fi

    # Build manifest with python3 for proper JSON
    python3 -c "
import json, os, hashlib, datetime

manifest = {
    'hostname': '${HOSTNAME_SHORT}',
    'timestamp': '$(date -Iseconds)',
    'meshforge_version': '${mf_version}',
    'meshforge_commit': '${mf_commit}',
    'backup_type': 'fleet_config',
    'items_backed_up': ${backed_up},
    'created_by': 'fleet_backup.sh',
}

# Walk staging dir for file inventory
files = []
staging = '${staging}'
for root, dirs, fnames in os.walk(staging):
    for fname in fnames:
        fpath = os.path.join(root, fname)
        relpath = os.path.relpath(fpath, staging)
        # Enablement links (<target>.wants/<unit>) point at /lib/systemd/...,
        # OUTSIDE the staging tree, so they are dangling here BY CONSTRUCTION.
        # Their content IS the link target -- record that. os.walk lists a
        # dangling link among fnames, so an unguarded os.stat() below raises
        # FileNotFoundError and takes the whole manifest (and the backup's
        # exit code) down with it -- caught 2026-09-13 by running the backup
        # rather than reading it.
        if os.path.islink(fpath):
            try:
                target = os.readlink(fpath)
            except OSError as exc:
                target = 'UNREADABLE: %s' % exc
            files.append({
                'path': relpath,
                'symlink_to': target,
                'size': 0,
                'sha256': None,
            })
            continue
        stat = os.stat(fpath)
        with open(fpath, 'rb') as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        files.append({
            'path': relpath,
            'size': stat.st_size,
            'sha256': sha,
        })

manifest['files'] = sorted(files, key=lambda x: x['path'])
manifest['total_size_bytes'] = sum(f['size'] for f in files)

with open(os.path.join(staging, 'manifest.json'), 'w') as f:
    json.dump(manifest, f, indent=2)
" 2>/dev/null

    log_info "manifest.json"

    # ─────────────────────────────────────────────────────────────
    # Create archive
    # ─────────────────────────────────────────────────────────────
    log_header "[3/4] Creating archive..."

    local archive_path
    archive_path=$(write_archive "$tmpdir" "$archive_name") || return 1

    # Fix ownership if running as sudo. We must chown BACKUP_BASE itself
    # (not only the host subdir); otherwise when a peer SSHs in as
    # $REAL_USER to push its backup, it can't create its own subdir under
    # the root-owned parent and every incoming push fails as "unreachable".
    # Under the systemd unit (bare root, no SUDO_USER) the same applies — the
    # nightly timer on a box with no store yet created it ROOT-owned (timer
    # review r2), so key the chown on running as root, not on SUDO_USER.
    if [[ $EUID -eq 0 && -n "${REAL_USER:-}" && "$REAL_USER" != "root" ]]; then
        chown "$REAL_USER:" "$BACKUP_BASE" 2>/dev/null || true
        chown -R "$REAL_USER:" "$BACKUP_BASE/${HOSTNAME_SHORT}" 2>/dev/null || true
    fi

    local archive_size
    archive_size=$(du -h "$archive_path" | cut -f1)

    log_header "[4/4] Backup complete"
    log_info "Archive: ${archive_path}"
    log_info "Size: ${archive_size}"
    log_info "Items: ${backed_up} categories"
    LAST_ARCHIVE="$archive_path"

    # Cleanup
    rm -rf "$tmpdir"
    trap - EXIT

    echo "$archive_path"
}

# ─────────────────────────────────────────────────────────────────
# Push backup to peer Pis
# ─────────────────────────────────────────────────────────────────
# N3 (reviews r12 + 12-02 r1): an archive written while an identity could not
# be read is NAMED for it (<host>-<stamp>-gap.tar.gz) and never becomes
# `latest` — so a restore of `latest` never silently loses the node identity,
# and mf_rotate_dir (lib/backup_rotate.sh) always keeps the newest COMPLETE
# archive while gap archives rotate like any other (bounded). Rotation reads
# the store, not this run, so a later --rotate is just as safe.
this_run_incomplete() {
    [[ -s "${IDENTITY_GAP_FLAG:-/nonexistent}" ]]
}

# write_archive TMPDIR NAME — tar TMPDIR/NAME into this host's store as
# NAME.tar.gz (NAME-gap.tar.gz on a gap run), mode 600, and move latest.tar.gz
# onto it only when complete. Prints the archive path; rc 1 on any failure.
# It runs inside $(...), where bash switches set -e OFF (Fable r3: a failed tar
# went on to move latest onto the truncated archive at rc 0) — so every step
# that matters returns explicitly, and a partial archive is removed.
write_archive() {
    local tmpdir="$1" archive_name="$2"
    mkdir -p "$BACKUP_BASE/${HOSTNAME_SHORT}" \
        || { log_warn "archive write FAILED: cannot create $BACKUP_BASE/${HOSTNAME_SHORT}"; return 1; }
    local archive_file="${archive_name}"
    if this_run_incomplete; then archive_file="${archive_name}-gap"; fi
    local archive_path="${BACKUP_BASE}/${HOSTNAME_SHORT}/${archive_file}.tar.gz"

    local tar_err
    if ! tar_err=$(tar -czf "$archive_path" -C "$tmpdir" "$archive_name" 2>&1); then
        rm -f -- "$archive_path"
        log_warn "archive write FAILED (${archive_file}.tar.gz): ${tar_err:-tar failed} — latest NOT moved"
        return 1
    fi

    # Set restrictive permissions (contains identity keys)
    chmod 600 "$archive_path" \
        || { rm -f -- "$archive_path"; log_warn "archive write FAILED: chmod 600 refused — archive removed"; return 1; }

    # Update 'latest' symlink — never onto an archive missing an identity
    local latest_link="${BACKUP_BASE}/${HOSTNAME_SHORT}/latest.tar.gz"
    if this_run_incomplete; then
        log_warn "latest.tar.gz NOT moved: this archive is INCOMPLETE ($(basename "$archive_path"))"
    else
        ln -sf "$(basename "$archive_path")" "$latest_link" \
            || { log_warn "latest.tar.gz could NOT be moved onto $(basename "$archive_path")"; return 1; }
    fi
    echo "$archive_path"
}

do_push() {
    local archive_path="$1"

    if [[ ! -f "$FLEET_CONFIG" ]]; then
        log_warn "No fleet config at $FLEET_CONFIG — skipping push"
        echo "push: pushed 0 failed 0 (skipped: no fleet config)" >&2
        log_warn "Create fleet.json to enable cross-Pi backup replication"
        return 0
    fi

    local ssh_key
    ssh_key=$(fleet_config_get "ssh_key" "")
    ssh_key="${ssh_key/#\~/$REAL_HOME}"

    if [[ -z "$ssh_key" || ! -f "$ssh_key" ]]; then
        log_warn "SSH key not found at $ssh_key — skipping push"
        echo "push: pushed 0 failed 0 (skipped: no ssh key)" >&2
        PUSH_NONE=true   # a fleet config exists: a push was meant to happen
        return 0
    fi

    local archive_name
    archive_name=$(basename "$archive_path")
    local keep
    if ! keep=$(fleet_keep_backups); then
        log_warn "fleet.json unreadable — peer rotation SKIPPED (never guess keep)"
        ROTATE_FAILED=true
        keep=""
    fi
    local push_ok=0
    local push_fail=0
    local push_refused=0

    log_header "Pushing to peer Pis..."

    while IFS=' ' read -r peer_name peer_ip; do
        if [[ "$peer_name" == "SKIP" ]]; then
            # fleet.json peer with neither 'name' nor 'ip' — coverage
            # must not shrink silently (honest_failure_modes #9)
            log_warn "${peer_ip} — no name/ip in fleet.json, backup target skipped"
            push_fail=$((push_fail + 1))
            continue
        fi
        if [[ -z "$peer_name" || -z "$peer_ip" ]]; then
            continue
        fi

        local remote_dir=".meshforge-fleet-backups/${HOSTNAME_SHORT}"

        # Create remote directory + copy archive
        # Note: ssh/scp need stdin redirected from /dev/null; otherwise
        # they consume the while-read loop's input and only the first
        # peer is processed.
        # accept-new: a peer whose key changed is REFUSED. The archive holds
        # this box's identity keys, unencrypted (SEC-3, 2026-12-30).
        local ssh_err
        if ssh_err=$(ssh -n -i "$ssh_key" \
               -o ConnectTimeout=10 \
               -o BatchMode=yes \
               -o StrictHostKeyChecking=accept-new \
               "$REAL_USER@$peer_ip" \
               "mkdir -p ~/${remote_dir}" 2>&1 >/dev/null); then

            if scp -i "$ssh_key" \
                   -o ConnectTimeout=10 \
                   -o BatchMode=yes \
                   -o StrictHostKeyChecking=accept-new \
                   "$archive_path" \
                   "$REAL_USER@$peer_ip:~/${remote_dir}/${archive_name}" </dev/null 2>/dev/null; then

                # Update latest symlink on remote — never onto a -gap archive
                [[ "$archive_name" == *-gap.tar.gz ]] || ssh -n -i "$ssh_key" \
                    -o ConnectTimeout=10 \
                    -o BatchMode=yes \
                    -o StrictHostKeyChecking=accept-new \
                    "$REAL_USER@$peer_ip" \
                    "cd ~/${remote_dir} && ln -sf '${archive_name}' latest.tar.gz" 2>/dev/null || true

                log_info "${peer_name} (${peer_ip}) — pushed"
                push_ok=$((push_ok + 1))

                # Prune THIS host's copies on the peer with the same function
                # that prunes them here (was never done: ~201 archives/peer).
                local remote_rotate remote_out remote_rc=0
                if ! remote_rotate=$(mf_remote_rotate_cmd "${remote_dir}" "$keep" "$HOSTNAME_SHORT"); then
                    log_warn "${peer_name} — remote rotation refused (bad keep/host/dir)"
                    ROTATE_FAILED=true
                    continue
                fi
                remote_out=$(ssh -n -i "$ssh_key" \
                    -o ConnectTimeout=10 \
                    -o BatchMode=yes \
                    -o StrictHostKeyChecking=accept-new \
                    "$REAL_USER@$peer_ip" "$remote_rotate" 2>&1) || remote_rc=$?
                if [[ $remote_rc -eq 0 && "$remote_out" == *" ignored "* ]]; then
                    log_warn "${peer_name} — ${remote_out} (ignored = future/invalid stamps, never pruned)"
                elif [[ $remote_rc -eq 0 ]]; then
                    log_info "${peer_name} — ${remote_out}"
                else
                    log_warn "${peer_name} — remote rotation rc=${remote_rc}: ${remote_out}"
                    ROTATE_FAILED=true
                fi
            else
                log_warn "${peer_name} (${peer_ip}) — SCP failed"
                push_fail=$((push_fail + 1))
            fi
        elif [[ "$ssh_err" == *"Host key verification failed"* \
                || "$ssh_err" == *"IDENTIFICATION HAS CHANGED"* ]]; then
            # On stderr even under --quiet: a retry never cures this one.
            echo "push: REFUSED ${peer_name} (${peer_ip}): its SSH key is not the one saved here." \
                 "Reinstalled? Check that box, then, as $(id -un): ssh-keygen -R ${peer_ip}" >&2
            push_fail=$((push_fail + 1))
            push_refused=$((push_refused + 1))
        else
            log_warn "${peer_name} (${peer_ip}) — unreachable"
            push_fail=$((push_fail + 1))
        fi
    done < <(get_backup_targets)

    if [[ $push_ok -gt 0 ]]; then
        log_info "Pushed to ${push_ok} peer(s)"
    fi
    if [[ $push_fail -gt $push_refused ]]; then
        log_warn "$((push_fail - push_refused)) peer(s) unreachable (will retry next backup)"
    fi
    # machine-readable, even under --quiet (commands/fleet_backup.py reads it)
    echo "push: pushed ${push_ok} failed ${push_fail}" >&2
    if [[ $push_ok -eq 0 ]]; then
        PUSH_NONE=true
    fi
}

# ─────────────────────────────────────────────────────────────────
# List backups
# ─────────────────────────────────────────────────────────────────
do_list() {
    if [[ ! -d "$BACKUP_BASE" ]]; then
        echo -e "${YELLOW}No backups found at ${BACKUP_BASE}${NC}"
        return 0
    fi

    echo -e "${CYAN}╔════════════════════════════════════════════════════════╗${NC}"
    echo -e "${CYAN}║          MeshForge Fleet Backups                       ║${NC}"
    echo -e "${CYAN}╚════════════════════════════════════════════════════════╝${NC}"
    echo ""

    local total=0

    for host_dir in "$BACKUP_BASE"/*/; do
        if [[ ! -d "$host_dir" ]]; then
            continue
        fi

        local host_name
        host_name=$(basename "$host_dir")
        local count
        count=$(find "$host_dir" -maxdepth 1 -name '*.tar.gz' ! -type l 2>/dev/null | wc -l)

        if [[ $count -eq 0 ]]; then
            continue
        fi

        echo -e "  ${BOLD}${host_name}${NC} (${count} backups):"

        # Show backups newest first (skip symlinks)
        ls -t "$host_dir"/*.tar.gz 2>/dev/null | while read -r archive; do
            # Skip the "latest" symlink
            if [[ -L "$archive" ]]; then
                continue
            fi
            local fname
            fname=$(basename "$archive")
            local fsize
            fsize=$(du -h "$archive" | cut -f1)
            local fdate
            fdate=$(stat -c '%y' "$archive" 2>/dev/null | cut -d. -f1)

            local latest_marker=""
            if [[ -L "$host_dir/latest.tar.gz" ]]; then
                local link_target
                link_target=$(readlink "$host_dir/latest.tar.gz")
                if [[ "$link_target" == "$fname" ]]; then
                    latest_marker=" ${GREEN}(latest)${NC}"
                fi
            fi

            echo -e "    ${fname}  ${fsize}  ${fdate}${latest_marker}"
        done

        echo ""
        total=$((total + count))
    done

    if [[ $total -eq 0 ]]; then
        echo -e "  ${YELLOW}No backups found${NC}"
    else
        echo -e "  ${BOLD}Total: ${total} backup(s)${NC}"
    fi
}

# ─────────────────────────────────────────────────────────────────
# Rotate old backups
# ─────────────────────────────────────────────────────────────────
# keep_backups from fleet.json; default 7 ONLY when the file is absent. A file
# that exists but does not parse is NOT "no setting" (review r2: a JSON typo
# silently became keep=7 and deleted archives an operator meant to keep).
fleet_keep_backups() {
    if [[ ! -e "$FLEET_CONFIG" && ! -L "$FLEET_CONFIG" ]]; then
        echo 7    # truly absent: the documented default
        return 0
    fi
    # present in ANY form (dir, dangling link, unreadable) but not a readable
    # regular file -> error, never the default (review r3)
    [[ -f "$FLEET_CONFIG" && -r "$FLEET_CONFIG" ]] || return 1
    python3 - "$FLEET_CONFIG" <<'PYEOF' 2>/dev/null
import json, sys
with open(sys.argv[1]) as f:
    cfg = json.load(f)
v = cfg.get("keep_backups", 7) if isinstance(cfg, dict) else None
if v is None:
    sys.exit(1)
print(v)
PYEOF
}

do_rotate() {
    local keep
    if ! keep=$(fleet_keep_backups); then
        log_warn "fleet.json present but unreadable — rotation SKIPPED (never guess keep)"
        ROTATE_FAILED=true
        return 0
    fi

    if [[ ! -d "$BACKUP_BASE" ]]; then
        log_info "No backups to rotate"
        return 0
    fi

    log_header "Rotating backups (keeping ${keep} per host)..."

    # Every host dir here: this box's own archives AND what peers pushed in.
    # The dir name IS the archive prefix (archives are <host>-<stamp>.tar.gz).
    local host_dir host_name out rc
    for host_dir in "$BACKUP_BASE"/*/; do
        [[ -d "$host_dir" ]] || continue
        host_name=$(basename "$host_dir")
        if [[ ! "$host_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
            # cannot hold <host>-<stamp>.tar.gz archives; nothing to prune
            log_warn "${host_name}: not a host dir name — skipped"
            continue
        fi
        rc=0
        out=$(mf_rotate_dir "${host_dir%/}" "$keep" "$host_name" 2>&1) || rc=$?
        if [[ $rc -eq 0 && "$out" == *" ignored "* ]]; then
            # never pruned, store grows (a stale clock or a bogus name) — SAY it,
            # even under --quiet (review r4)
            log_warn "${host_name}: ${out} (ignored = future/invalid stamps, never pruned)"
        elif [[ $rc -eq 0 ]]; then
            log_info "${host_name}: ${out}"
        else
            log_warn "${host_name}: rotation rc=${rc}: ${out}"
            ROTATE_FAILED=true
        fi
    done
}

# ─────────────────────────────────────────────────────────────────
# Parse arguments
# ─────────────────────────────────────────────────────────────────
show_help() {
    echo "MeshForge Fleet Backup"
    echo ""
    echo "Usage: sudo bash $0 [action] [options]"
    echo ""
    echo "Actions:"
    echo "  --local          Backup this node only (local archive)"
    echo "  --push           Backup + push to peer Pis (requires fleet.json)"
    echo "  --list           List all available backups"
    echo "  --rotate         Prune old backups per host: newest N + newest of each of N days"
    echo "                   (N = keep_backups, default 7; also runs after every --local/--push,
                   and prunes this host's copies on each peer after a push)"
    echo ""
    echo "Options:"
    echo "  --quiet, -q      Suppress progress output"
    echo "  --include-binaries  Copy custom /usr/local binaries into the archive."
    echo "                   Default records them by sha256 only (a locally built"
    echo "                   meshtasticd is ~88 MB and is usually recoverable from"
    echo "                   a peer with an identical build). Use on a standalone"
    echo "                   box with no peer to copy from."
    echo "  --help, -h       Show this help"
    echo ""
    echo "Fleet config: ${FLEET_CONFIG}"
    echo "Backup store: ${BACKUP_BASE}"
    echo ""
    echo "Without fleet.json, only --local mode is available."
    echo "See docs for fleet.json format and setup."
}

# ── exit honestly ────────────────────────────────────────────────────────────
# Prints every incomplete leg, then returns the exit code: identity gap (2)
# outranks no-peer push (4), which outranks rotation (3); all are always SAID.
fleet_backup_exit_status() {
    if $PUSH_NONE; then
        echo -e "${RED}PUSH INCOMPLETE:${NC} a fleet config exists but NO peer received" \
                "the archive — there is no off-box copy of this run." >&2
    fi
    if $ROTATE_FAILED; then
        echo -e "${RED}ROTATION INCOMPLETE:${NC} old archives could not all be pruned" \
                "(local or on a peer) — the store will grow; see the warnings above." >&2
    fi
    if [[ -s "${IDENTITY_GAP_FLAG:-/nonexistent}" ]]; then
        # "identity category" is matched by commands/fleet_backup.py _GAP_SAID
        # — a torn sqlite: entry rides the same line (and the same exit 2).
        echo -e "${RED}INCOMPLETE:${NC} $(wc -l < "$IDENTITY_GAP_FLAG") identity category(ies)" \
                "could not be read and are NOT in this archive:" \
                "$(tr '\n' ' ' < "$IDENTITY_GAP_FLAG")" >&2
        return 2
    fi
    if $PUSH_NONE; then
        return 4
    fi
    if $ROTATE_FAILED; then
        return 3
    fi
    return 0
}

fleet_backup_main() {
while [[ $# -gt 0 ]]; do
    case $1 in
        --local)
            ACTION="local"
            shift
            ;;
        --include-binaries)
            INCLUDE_BINARIES=true
            shift
            ;;
        --push)
            ACTION="push"
            shift
            ;;
        --list)
            ACTION="list"
            shift
            ;;
        --rotate)
            ACTION="rotate"
            shift
            ;;
        --quiet|-q)
            QUIET=true
            shift
            ;;
        --help|-h)
            show_help
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            echo "Use --help for usage"
            exit 1
            ;;
    esac
done

if [[ -z "$ACTION" ]]; then
    show_help
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# Dispatch
# ─────────────────────────────────────────────────────────────────
# A backup missing an IDENTITY must not report success to a cron: that is the
# "valid-looking value" class this fleet keeps paying for. do_local_backup
# runs in a subshell under `push`, so the flag rides a file, not a variable.
IDENTITY_GAP_FLAG="$(mktemp -t mf-backup-idgap.XXXXXX)"
export IDENTITY_GAP_FLAG
trap 'rm -f "$IDENTITY_GAP_FLAG"' EXIT

case "$ACTION" in
    local)
        $QUIET || echo -e "${CYAN}"
        $QUIET || echo "╔════════════════════════════════════════════════════════╗"
        $QUIET || echo "║          MeshForge Fleet Backup — Local                ║"
        $QUIET || echo "╚════════════════════════════════════════════════════════╝"
        $QUIET || echo -e "${NC}"
        $QUIET || echo -e "  Host: ${BOLD}${HOSTNAME_SHORT}${NC}"
        $QUIET || echo ""
        do_local_backup
        do_rotate
        ;;
    push)
        $QUIET || echo -e "${CYAN}"
        $QUIET || echo "╔════════════════════════════════════════════════════════╗"
        $QUIET || echo "║          MeshForge Fleet Backup — Push                 ║"
        $QUIET || echo "╚════════════════════════════════════════════════════════╝"
        $QUIET || echo -e "${NC}"
        $QUIET || echo -e "  Host: ${BOLD}${HOSTNAME_SHORT}${NC}"
        $QUIET || echo ""
        # NOT $(do_local_backup): set -e is OFF inside a command substitution,
        # so a failed identity copy was logged as captured and the archive
        # named COMPLETE at rc 0 (Fable r5). Called directly, a failure stops
        # the run exactly as under --local; the path comes back in LAST_ARCHIVE.
        do_local_backup
        echo ""
        do_push "$LAST_ARCHIVE"
        do_rotate
        ;;
    list)
        do_list
        ;;
    rotate)
        do_rotate
        ;;
esac

local rc=0
fleet_backup_exit_status || rc=$?
# do_local_backup's own EXIT trap replaces the flag cleanup — remove it here
# (pre-existing leak, one temp file per --local run; review r4)
rm -f "${IDENTITY_GAP_FLAG:-}"
exit "$rc"
}

# Sourceable for tests (tests/test_backup_rotate.py drives do_push/do_rotate
# with stubbed ssh/scp); runs only when executed.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    fleet_backup_main "$@"
fi
