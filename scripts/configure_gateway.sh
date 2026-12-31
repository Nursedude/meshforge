#!/usr/bin/env bash
# Configure a MeshForge gateway on the local box.
#
# Idempotent companion to scripts/install_gateway_service.sh:
#   install_gateway_service.sh  → installs the systemd unit
#   configure_gateway.sh        → installs deps, configures gateway.json,
#                                 enables MQTT flags on the meshforge channel,
#                                 verifies rpc_key pinning, backs up any
#                                 previous gateway.json.
#
# Per Issue #31 (no silent persistent system changes), only runs on explicit
# operator action. A re-run keeps the gateway.json in use and changes only what this
# script owns, saying each change (gateway_config_keep.py). For a new file from the
# template, move the old one away first.
#
# Usage:
#   sudo scripts/configure_gateway.sh                # configure for $SUDO_USER
#   sudo scripts/configure_gateway.sh <username>     # specific user
#   sudo DRY_RUN=1 scripts/configure_gateway.sh      # preview only, no writes

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$REPO_ROOT/templates/gateway/gateway.json.template"
DRY_RUN="${DRY_RUN:-0}"

if [[ $EUID -ne 0 ]]; then
    echo "error: must run as root (use sudo)" >&2
    exit 1
fi

if [[ ! -f "$TEMPLATE" ]]; then
    echo "error: template not found: $TEMPLATE" >&2
    exit 1
fi

TARGET_USER="${1:-${SUDO_USER:-}}"
if [[ -z "$TARGET_USER" ]] || ! id "$TARGET_USER" >/dev/null 2>&1; then
    echo "error: target user missing or invalid. Pass a username or run via sudo." >&2
    exit 1
fi

TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
[[ -n "$TARGET_HOME" && -d "$TARGET_HOME" ]] || {
    echo "error: cannot resolve home for '$TARGET_USER'" >&2
    exit 1
}

CONFIG_DIR="$TARGET_HOME/.config/meshforge"
CONFIG_FILE="$CONFIG_DIR/gateway.json"
NOMADNET_IDENTITY="$TARGET_HOME/.nomadnetwork/storage/identity"

step() { echo; echo "==> $1"; }
warn() { echo "WARN: $1" >&2; }
die()  { echo "ERR:  $1" >&2; exit 1; }

# Hardened install primitives (ensure_pip + checked pip + import verify + log).
# shellcheck source=lib/install_common.sh
source "$REPO_ROOT/scripts/lib/install_common.sh"
mf_log_init

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
step "Preflight"

[[ -f "$NOMADNET_IDENTITY" ]] || die \
    "NomadNet identity not found at $NOMADNET_IDENTITY — start NomadNet once to create it."

command -v python3 >/dev/null || die "python3 not on PATH"

# Find a Python that can import LXMF + RNS. Prefer system Python (that's what
# the gateway systemd unit will use). Fall back to pipx nomadnet venv for
# hash derivation only — the gateway itself needs system Python.
SYS_PY="/usr/bin/python3"
PIPX_PY="$TARGET_HOME/.local/share/pipx/venvs/nomadnet/bin/python"
HASH_PY=""
if sudo -u "$TARGET_USER" "$SYS_PY" -c "import LXMF, RNS" >/dev/null 2>&1; then
    HASH_PY="$SYS_PY"
elif [[ -x "$PIPX_PY" ]] && sudo -u "$TARGET_USER" "$PIPX_PY" -c "import LXMF, RNS" >/dev/null 2>&1; then
    HASH_PY="$PIPX_PY"
    warn "System python3 lacks LXMF/RNS — deriving hash via pipx venv only. Install deps below will fix system python3."
else
    die "Neither system python3 nor pipx nomadnet venv has LXMF+RNS. Install with: sudo python3 -m pip install --break-system-packages --ignore-installed -r /opt/meshforge/requirements/rns.txt"
fi

# rpc_key must be pinned in rnsd's config or Issue #37/#41 re-surface.
# The checker resolves the config rnsd LOADS for $TARGET_USER, in rnsd's own
# order by EXISTENCE (/etc/reticulum, ~/.config/reticulum, ~/.reticulum) —
# a later file is never consulted past an existing one (r13.5, Fable r15 #5:
# this loop searched on, and even /root, so a key rnsd never reads passed).
# r13.6 (Fable r17 NIT 3/6): the home is EXPLICIT (--home "$TARGET_HOME", no
# SUDO_USER/LOGNAME inference — TARGET_USER=root fell to LOGNAME) and the
# check runs on HASH_PY, the python just proven to import RNS.
# rc vocabulary: rns_rpc_key_pin.py UNKNOWN_RCS (1 2 5) / NOT_PINNED_RCS (3 4).
RPC_CHECK=("$HASH_PY" "$REPO_ROOT/scripts/rns_rpc_key_pin.py" --check --home "$TARGET_HOME")
RPC_RC=0
RPC_WHY="$("${RPC_CHECK[@]}" 2>&1)" || RPC_RC=$?
case "$RPC_RC" in
    0)  echo "    $RPC_WHY" ;;
    3|4)
        warn "rpc_key is NOT pinned in rnsd's config ($RPC_WHY). The gateway will"
        warn "likely hit AuthenticationError on inbound RNS traffic (Issue #37/#41)."
        warn "Fix:   sudo python3 $REPO_ROOT/scripts/rns_rpc_key_pin.py <that config>"
        warn "       (pins a key only if rnsd will read it; never a duplicate), restart rnsd." ;;
    *)
        warn "rpc_key UNKNOWN — could not verify it (rc=$RPC_RC): $RPC_WHY"
        warn "Check: sudo ${RPC_CHECK[*]}"
        warn "       (rc=5: install RNS for that python; rc=1/2: the reason above names the file)" ;;
esac

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
step "Installing system-python dependencies for the gateway service"

DEPS=(lxmf rns paho-mqtt meshtastic)
if [[ "$DRY_RUN" = "1" ]]; then
    echo "    (dry-run) would: sudo -u $TARGET_USER $SYS_PY -m pip install --user $(mf_pip_args "$SYS_PY") ${DEPS[*]}"
else
    # Checked install — NO `| tail` (that handed pip's exit code to tail, which
    # always succeeds, so a failed gateway-dependency install reported success:
    # the single worst silent failure in the installer). Ensure pip exists,
    # capture the real exit code, then VERIFY the consumer can import the libs
    # before declaring success.
    mf_ensure_pip "$SYS_PY" || die "pip unavailable for $SYS_PY"
    if ! mf_run_logged sudo -u "$TARGET_USER" "$SYS_PY" -m pip install --user \
            $(mf_pip_args "$SYS_PY") "${DEPS[@]}"; then
        die "gateway dependency install failed (transcript: ${MF_INSTALL_LOG:-console})"
    fi
    if mf_verify_import "$SYS_PY" "LXMF" "$TARGET_USER" \
            && mf_verify_import "$SYS_PY" "RNS" "$TARGET_USER" \
            && mf_verify_import "$SYS_PY" "meshtastic" "$TARGET_USER"; then
        HASH_PY="$SYS_PY"
    else
        die "gateway deps installed but LXMF/RNS/meshtastic not importable as $TARGET_USER"
    fi
fi

# ---------------------------------------------------------------------------
# Derive LXMF destination hash
# ---------------------------------------------------------------------------
step "Deriving NomadNet LXMF destination hash"

LXMF_HASH=""
if [[ "$DRY_RUN" = "1" ]]; then
    LXMF_HASH="@LXMF_DESTINATION@"
    echo "    (dry-run) would derive from $NOMADNET_IDENTITY"
else
    LXMF_HASH="$(sudo -u "$TARGET_USER" "$HASH_PY" - <<PY
import LXMF, RNS
import tempfile, os
tmp = tempfile.mkdtemp(prefix="mf_cfg_")
RNS.Reticulum(configdir=tmp, loglevel=0)
ident = RNS.Identity.from_file("$NOMADNET_IDENTITY")
dest = RNS.Destination(ident, RNS.Destination.IN, RNS.Destination.SINGLE, "lxmf", "delivery")
print(RNS.hexrep(dest.hash, delimit=False))
PY
)" || die "Failed to derive LXMF hash — check python deps above."
    [[ "$LXMF_HASH" =~ ^[0-9a-f]{32}$ ]] || die "Bad LXMF hash shape: $LXMF_HASH"
    echo "    LXMF destination: $LXMF_HASH"
fi

# ---------------------------------------------------------------------------
# NomadNet's stamp: a new NomadNet makes the gateway solve a puzzle per message
# (operator 2026-12-28: turn its default off here, say so, keep a chosen value)
# ---------------------------------------------------------------------------
step "Checking what NomadNet asks of senders"

STAMP_ARGS=(--home "$TARGET_HOME")
[[ "$DRY_RUN" = "1" ]] && STAMP_ARGS+=(--dry-run)
STAMP_RC=0
STAMP_WHY="$(sudo -u "$TARGET_USER" "$SYS_PY" "$REPO_ROOT/scripts/nomadnet_stamp_cost.py" "${STAMP_ARGS[@]}" 2>&1)" || STAMP_RC=$?
case "$STAMP_RC" in
    0) echo "    $STAMP_WHY" ;;
    10)
        sed 's/^/    /' <<<"$STAMP_WHY"
        if [[ "$DRY_RUN" != "1" ]]; then
            # NomadNet reads the file, and tells the network, only when it starts
            NN_ENV=(sudo -u "$TARGET_USER" "XDG_RUNTIME_DIR=/run/user/$(id -u "$TARGET_USER")")
            if "${NN_ENV[@]}" systemctl --user is-active --quiet nomadnet 2>/dev/null \
                    && "${NN_ENV[@]}" systemctl --user restart nomadnet; then
                echo "    NomadNet restarted. A running gateway stops solving within seconds. One that was"
                echo "    stopped may go on until NomadNet announces itself again (up to 6 hours)."
            else
                warn "NomadNet was not restarted here. Close it and start it again: until then it still asks."
            fi
        fi ;;
    *) while IFS= read -r line; do warn "$line"; done <<<"$STAMP_WHY" ;;
esac

# ---------------------------------------------------------------------------
# Detect meshforge channel index + enable uplink/downlink
# ---------------------------------------------------------------------------
step "Detecting meshforge channel and enabling MQTT flags"

# Prefer pipx meshtastic CLI; fall back to .local/bin or system
MESH_CLI=""
for candidate in "$TARGET_HOME/.local/bin/meshtastic" "$TARGET_HOME/.local/share/pipx/venvs/meshtastic/bin/meshtastic" "/usr/local/bin/meshtastic" "/usr/bin/meshtastic"; do
    if [[ -x "$candidate" ]]; then MESH_CLI="$candidate"; break; fi
done

CHANNEL_INDEX=""
CHANNEL_GUESSED=()
if [[ -z "$MESH_CLI" ]]; then
    warn "meshtastic CLI not found — assuming channel index 2 (fleet convention)."
    CHANNEL_INDEX=2; CHANNEL_GUESSED=(--channel-guessed)
else
    # Find the line "Index N: ... "name": "meshforge" ..."
    CH_INFO="$(sudo -u "$TARGET_USER" "$MESH_CLI" --host localhost --info 2>&1 | grep -E '^\s*Index [0-9]+:.*"name":\s*"meshforge"' || true)"
    if [[ -n "$CH_INFO" ]]; then
        CHANNEL_INDEX="$(echo "$CH_INFO" | sed -E 's/^\s*Index ([0-9]+):.*/\1/')"
        echo "    meshforge found at channel index: $CHANNEL_INDEX"
    else
        warn "No 'meshforge' channel configured in meshtasticd yet."
        warn "Create it in your mesh client or CLI, then re-run. Using 2 as placeholder."
        CHANNEL_INDEX=2; CHANNEL_GUESSED=(--channel-guessed)
    fi

    # Enable MQTT uplink + downlink on that channel. Idempotent: setting an
    # already-true flag is a no-op on the device.
    if [[ "$DRY_RUN" = "1" ]]; then
        echo "    (dry-run) would: meshtastic --ch-index $CHANNEL_INDEX --ch-set uplink_enabled true --ch-set downlink_enabled true"
    elif [[ -n "$CH_INFO" ]]; then
        sudo -u "$TARGET_USER" "$MESH_CLI" --host localhost \
            --ch-index "$CHANNEL_INDEX" \
            --ch-set uplink_enabled true \
            --ch-set downlink_enabled true 2>&1 | tail -3 || \
            warn "channel flag update failed — enable manually if needed."
    fi
fi

# ---------------------------------------------------------------------------
# The radio must publish JSON to the LOCAL mosquitto: that is what the gateway
# reads. Found on moc 2026-05-02: 0 bridged with everything else right.
#
#   mqtt.address      = localhost  : another broker here starves the gateway
#   mqtt.json_enabled = true       : without it only encrypted packets go out
#   mqtt.enabled      = true       : off on a new radio, and then the firmware
#                                    publishes nothing at all (found 2026-12-30)
#
# ONE --set call for all three: the radio takes them together, so it is never
# switched on while it still points at the public server.
# ---------------------------------------------------------------------------
step "Ensuring meshtasticd publishes JSON to local mosquitto (bridge prereq)"

MQTT_SET=(--set mqtt.address localhost --set mqtt.json_enabled true --set mqtt.enabled true)

mesh_get() {  # the value the radio reports now; empty = it did not answer
    sudo -u "$TARGET_USER" "$MESH_CLI" --host localhost --get "$1" 2>&1 | \
        sed -n "s/^${1//./\\.}: *//p" | head -1 || true
}
mqtt_state() { echo "$(mesh_get mqtt.address) $(mesh_get mqtt.json_enabled) $(mesh_get mqtt.enabled)"; }

if [[ -z "$MESH_CLI" ]]; then
    warn "meshtastic CLI not found: the radio's MQTT settings were not checked."
    warn "After installing it: meshtastic --host localhost ${MQTT_SET[*]}"
elif [[ "$DRY_RUN" = "1" ]]; then
    echo "    (dry-run) would: meshtastic ${MQTT_SET[*]}"
else
    MQTT_NOW="$(mqtt_state)"
    if [[ "$MQTT_NOW" = "localhost True True" ]]; then
        echo "    the radio already publishes JSON to this box"
    else
        echo "    now (address, JSON, on): ${MQTT_NOW}. Setting: localhost True True"
        case "$MQTT_NOW" in
            localhost*) ;;
            *" True") warn "the radio was publishing to '${MQTT_NOW%% *}' (empty = Meshtastic's own server) and stops doing so. To feed that server"
                      warn "as well, set up a mosquitto bridge: the radio itself knows only one." ;;
        esac
        sudo -u "$TARGET_USER" "$MESH_CLI" --host localhost "${MQTT_SET[@]}" 2>&1 | tail -3 || true
        # it may restart to take it: wait, then ask until it answers
        sleep 5
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            MQTT_NOW="$(mqtt_state)"
            [[ "$MQTT_NOW" = "localhost True True" ]] && break
            sleep 3
        done
        if [[ "$MQTT_NOW" = "localhost True True" ]]; then
            echo "    the radio has stored it: JSON to this box, MQTT on"
        else
            warn "The radio did not take it (address, JSON, on: '${MQTT_NOW}'). Until it does, nothing"
            warn "from the mesh reaches NomadNet. Run this, then this script again:"
            warn "  meshtastic --host localhost ${MQTT_SET[*]}"
        fi
    fi
fi

# ---------------------------------------------------------------------------
# Render gateway.json
# ---------------------------------------------------------------------------
step "Rendering gateway.json"

# only when it is missing: on a folder its owner closed, this opened it again
[[ -d "$CONFIG_DIR" ]] || install -d -o "$TARGET_USER" -g "$TARGET_USER" -m 0755 "$CONFIG_DIR"

NEW_CONFIG="$(mktemp)"
trap 'rm -f "$NEW_CONFIG"' EXIT
sed -e "s|@LXMF_DESTINATION@|$LXMF_HASH|g" \
    -e "s|@MESHFORGE_CHANNEL_INDEX@|$CHANNEL_INDEX|g" \
    "$TEMPLATE" > "$NEW_CONFIG"

# The template limits nobody. A file in use stays, with what setup owns brought up to
# date: written new, a second run opened a gateway its owner had restricted.
if [[ -f "$CONFIG_FILE" ]]; then
    KEEP_RC=0
    KEEP_WHY="$("$SYS_PY" "$REPO_ROOT/scripts/gateway_config_keep.py" "${CHANNEL_GUESSED[@]}" --old "$CONFIG_FILE" --new "$NEW_CONFIG" 2>&1)" || KEEP_RC=$?
    case "$KEEP_RC" in
        0) ;;
        3) die "$KEEP_WHY
      gateway.json was not changed. Repair it, or start new, open to every sender:
      sudo mv '$CONFIG_FILE' '$CONFIG_FILE.unreadable'   and run this again." ;;
        *) die "$KEEP_WHY
      gateway.json was not changed, and is not at fault: this setup script failed (rc=$KEEP_RC)." ;;
    esac
    [[ -z "$KEEP_WHY" ]] || sed 's/^/    /' <<<"$KEEP_WHY"
fi

if [[ -f "$CONFIG_FILE" ]] && cmp -s "$NEW_CONFIG" "$CONFIG_FILE"; then
    echo "    gateway.json needs no change."
    [[ "$DRY_RUN" = "1" ]] || { chown "$TARGET_USER:$TARGET_USER" "$CONFIG_FILE"; chmod 0600 "$CONFIG_FILE"; }
elif [[ "$DRY_RUN" = "1" ]]; then
    echo "    (dry-run) would render to: $CONFIG_FILE"
    # no diff here: it showed passwords
else
    if [[ -f "$CONFIG_FILE" ]]; then
        BACKUP="$CONFIG_FILE.bak.$(date +%Y%m%d-%H%M%S)"
        install -m 0600 -o "$TARGET_USER" -g "$TARGET_USER" "$CONFIG_FILE" "$BACKUP"
        echo "    previous config backed up to $BACKUP"
    fi
    # it can hold the MQTT password: its owner reads it, and root, nobody else
    install -m 0600 -o "$TARGET_USER" -g "$TARGET_USER" "$NEW_CONFIG" "$CONFIG_FILE"
    echo "    wrote $CONFIG_FILE"
fi

# ---------------------------------------------------------------------------
# Post-configure: nudge the service if it's already installed
# ---------------------------------------------------------------------------
step "Done"

if systemctl list-unit-files meshforge-gateway.service >/dev/null 2>&1; then
    echo "systemd unit is installed. To apply this config:"
    echo "    sudo systemctl restart meshforge-gateway"
    echo "    sudo journalctl -u meshforge-gateway -f"
else
    echo "systemd unit is NOT installed. Run next:"
    echo "    sudo scripts/install_gateway_service.sh $TARGET_USER"
fi
