#!/bin/bash
#
# MeshForge NOC Stack Installer
#
# Installs the complete NOC stack:
#   - meshtasticd (Meshtastic daemon) - auto-detects USB or SPI radio
#   - Reticulum/RNS (rnsd)
#   - MeshForge (orchestrates everything)
#
# Supports:
#   - USB Serial radios (T-Beam, Heltec, RAK USB) → Python CLI
#   - Native SPI radios (Meshtoad, RAK HAT) → Native meshtasticd binary
#
# Usage:
#   sudo bash scripts/install_noc.sh
#
# Options:
#   --skip-meshtasticd    Don't install meshtasticd
#   --skip-rns            Don't install Reticulum
#   --client-only         Only install MeshForge as client (no daemons)
#   --force-native        Force native meshtasticd (for SPI radios)
#   --force-python        Force Python meshtastic CLI (for USB radios)
#

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Defaults
INSTALL_MESHTASTICD=true
INSTALL_RNS=true
INSTALL_DIR="/opt/meshforge"
# The REAL install path, kept even when --dry-run redirects INSTALL_DIR into a
# sandbox: "is MeshForge already installed on this box?" must be answered about
# the box, not about the sandbox we just created (which would always say yes).
REAL_INSTALL_DIR="$INSTALL_DIR"
VENV_DIR="$INSTALL_DIR/venv"
MESHTASTICD_CONFIG_DIR="/etc/meshtasticd"
UDEV_RULES_FILE="/etc/udev/rules.d/99-meshtastic.rules"  # real path in BOTH modes (a read decides the branch)
FORCE_NATIVE=false
FORCE_PYTHON=false
DRY_RUN=false
ROLE=""

# Architecture detection
ARCH=$(dpkg --print-architecture 2>/dev/null || uname -m)
case $ARCH in
    aarch64|arm64) ARCH="arm64" ;;
    armv7l|armhf) ARCH="armhf" ;;
    x86_64|amd64) ARCH="amd64" ;;
esac

# OpenSUSE Build Service repo for native meshtasticd
# Supports: Debian_12, Debian_13, Debian_Testing, Raspbian_12, Ubuntu_24.04, etc.
OBS_BASE_URL="https://download.opensuse.org/repositories/network:/Meshtastic:/beta"

# --help must work WITHOUT root and BEFORE any mutation. Added 2026-09-09 from
# the first-hour audit: `--help` returned "Unknown option: --help" and exit 1,
# so the universal reflex failed on the very command the README makes a
# newcomer's first instruction — `sudo bash scripts/install_noc.sh`. The five
# options below were already documented in docs/install.md; what was missing is
# that the SCRIPT could not tell you, at the terminal, where you actually are.
#
# Keep this list adjacent to the parser below so the two drift visibly rather
# than silently.
usage() {
    cat <<'USAGE'
MeshForge NOC Stack Installer

Usage:  sudo bash scripts/install_noc.sh [options]

Options:
  --skip-meshtasticd   Do not install/configure meshtasticd (the Meshtastic daemon)
  --skip-rns           Do not install Reticulum (RNS/rnsd)
  --client-only        Neither of the above: no radio daemon, no Reticulum.
                       Use this on a laptop/desktop with no radio attached.
                       The map server and mosquitto are still installed, unless
                       the role below leaves them out.
  --role NAME          What this box is for. Saved, and it decides which services
                       are installed: map, mosquitto, watchdog, meshtasticd,
                       Reticulum. Names and services: docs/fleet_roles.yaml.
                       Without it a role saved earlier counts; with none at all
                       you get everything except the watchdog.
  --force-native       Force the native meshtasticd package (OBS repo)
  --force-python       Force the Python meshtastic path instead of native
  -n, --dry-run        Preview every change WITHOUT making any. MUST run
                       unprivileged (do NOT prefix it with sudo — it will
                       refuse): running unprivileged is what makes anything the
                       preview misses get refused by the kernel rather than
                       silently applied. Read this before your first install.
  -h, --help           Show this help and exit

Installs to /opt/meshforge with a venv at /opt/meshforge/venv.

This script runs as root and DOES mutate the system: apt update/install,
systemd unit installation, and `systemctl enable` on services. Preview all of
it first with --dry-run (no sudo required, changes nothing), and prefer
--client-only on a machine you are not dedicating to this.

No radio, and just want the RF math? Nothing here is required:
  python3 src/standalone.py

Full instructions (hardware, install, first run, upgrades): docs/install.md
USAGE
}

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        -h|--help)
            usage
            exit 0
            ;;
        --dry-run|-n)
            DRY_RUN=true
            shift
            ;;
        --skip-meshtasticd)
            INSTALL_MESHTASTICD=false
            shift
            ;;
        --skip-rns)
            INSTALL_RNS=false
            shift
            ;;
        --client-only)
            INSTALL_MESHTASTICD=false
            INSTALL_RNS=false
            shift
            ;;
        --role)
            ROLE="${2:-}"
            [[ -n "$ROLE" ]] || { echo "--role needs a name (docs/fleet_roles.yaml)" >&2; exit 1; }
            shift 2
            ;;
        --force-native)
            FORCE_NATIVE=true
            shift
            ;;
        --force-python)
            FORCE_PYTHON=true
            shift
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            exit 1
            ;;
    esac
done

echo -e "${CYAN}"
echo "╔═══════════════════════════════════════════════════════════╗"
echo "║        MeshForge NOC Stack Installer                      ║"
echo "║        Network Operations Center for Mesh Networks        ║"
echo "╚═══════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# Check root. DRY-RUN IS DELIBERATELY EXEMPT — and that exemption is the
# load-bearing safety property, not a convenience (2026-09-09). Shadowing the
# mutating commands cannot cover shell redirections or heredocs, because those
# are not commands; running unprivileged means anything the preview misses is
# refused by the kernel instead of silently applied. Do NOT "fix" this by
# letting --dry-run run as root: that would convert every gap in the shadow
# list from a loud abort into a real mutation.
if [[ "$DRY_RUN" != "true" && $EUID -ne 0 ]]; then
   echo -e "${RED}Error: This script must be run as root${NC}"
   echo "Please run: sudo bash $0"
   echo "To see what it WOULD do first, no root needed: bash $0 --dry-run"
   exit 1
fi

# ...and the OTHER half of that exemption, which was missing until 2026-09-09:
# root + --dry-run must be REFUSED, not merely un-required. The exemption above
# short-circuits on DRY_RUN, so `sudo bash scripts/install_noc.sh --dry-run` —
# the spelling the usage text's own `Usage: sudo bash ...` line invites —
# sailed straight through with EUID 0 and dropped the load-bearing layer:
# every write the shadow list does not cover (heredocs, `>` redirections to
# hardcoded /etc paths, udevadm, the APT signing key) would then MUTATE FOR
# REAL while the trap printed "0 performed". A preview that installs an APT
# signing key is not a preview. Refuse loudly instead.
if [[ "$DRY_RUN" == "true" && $EUID -eq 0 ]]; then
   echo -e "${RED}Error: --dry-run must NOT be run as root.${NC}"
   echo ""
   echo "  This is not a nicety. The preview works by replacing mutating"
   echo "  commands with print-only shells — but shell REDIRECTIONS and"
   echo "  heredocs writing into /etc are not commands, so they cannot be"
   echo "  replaced either."
   echo "  Running unprivileged is what stops those: the kernel refuses them,"
   echo "  the run aborts loudly, and you learn the preview has a gap. As"
   echo "  root, that same gap silently writes to your system while this"
   echo "  script reports that nothing was performed."
   echo ""
   echo "  Run it without sudo:  bash $0 --dry-run"
   echo "  Then install for real: sudo bash $0"
   exit 1
fi

# Hardened install primitives (ensure_pip + checked pip/apt + import verify +
# service confirm + the install transcript). Sourced by the script's own dir so
# it works regardless of CWD.
MF_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/install_common.sh
source "$MF_SCRIPT_DIR/lib/install_common.sh"

# A role name that does not exist stops here, before anything is touched.
if [[ -n "$ROLE" ]]; then
    ROLES="$(awk '/^roles:/{on=1; next} /^[^ #]/{on=0} on && /^  [a-z][a-z-]*:/{sub(/:.*/, ""); print $1}' \
             "$MF_SCRIPT_DIR/../docs/fleet_roles.yaml")"
    if ! grep -qxF -- "$ROLE" <<< "$ROLES"; then
        echo "There is no role '$ROLE'. Roles: $(tr '\n' ' ' <<< "$ROLES")" >&2
        exit 1
    fi
fi
mf_log_init

if [[ "$DRY_RUN" == "true" ]]; then
    mf_dry_run_enable
    # Redirect the path VARIABLES into a sandbox so the `cat > "$INSTALL_DIR/..."`
    # style writes (21 of them) land there instead of on the real system.
    # Hardcoded /etc paths are NOT covered by this and do not need to be: they
    # fail unprivileged, which aborts loudly under `set -e`.
    DRY_SANDBOX="$(mktemp -d -t meshforge-dryrun-XXXXXX)"
    echo -e "  sandbox for previewed file writes: ${DRY_SANDBOX}\n"
    INSTALL_DIR="$DRY_SANDBOX/opt/meshforge"
    VENV_DIR="$INSTALL_DIR/venv"
    MESHTASTICD_CONFIG_DIR="$DRY_SANDBOX/etc/meshtasticd"
    # UDEV_RULES_FILE is deliberately NOT sandboxed: whether the rules get
    # written is a READ of the real box, and the preview must branch exactly as
    # a real run will (a sandboxed path previewed a write that never happens —
    # Fable r4). Both branches print a line, so the preview is never silent.
    command mkdir -p "$INSTALL_DIR" "$MESHTASTICD_CONFIG_DIR"

    # POPULATE the sandbox from the checkout this script is running out of.
    # Without this the sandbox tree stayed permanently EMPTY (git clone is
    # shadowed), so every `[[ -f "$INSTALL_DIR/templates/..." ]]` and
    # `[[ -x "$INSTALL_DIR/scripts/..." ]]` gate — eight of them — took its
    # inline-fallback / "not found, skipping" branch, and the preview was of a
    # program a real fresh install never runs: the template-rendered
    # meshtasticd/map units, the rnsd + nomadnet user units, the mini-dudeai
    # enrollment and the post-install verifier were all invisible. That is the
    # exact contract the shadow design promises to keep (reads pass through so
    # BRANCHING matches a real run) broken by the sandbox instead of a shadow.
    #
    # A SUBSET, deliberately: only the trees the installer reads. A full copy
    # is ~75 MB onto a tmpfs /tmp, which is unreclaimable RAM on the fleet's
    # Pis — the same cost the leaked venv used to impose.
    # HONEST LIMIT: .git is not copied, so mf_git_sync takes its CLONE branch
    # (shadowed) rather than the pull branch. Both are previewed; the file
    # gates downstream are what needed the content.
    for _d in templates requirements scripts configs; do
        [[ -d "$MF_SCRIPT_DIR/../$_d" ]] || continue
        command cp -a "$MF_SCRIPT_DIR/../$_d" "$INSTALL_DIR/" 2>/dev/null || true
    done
    for _f in requirements.txt README.md; do
        [[ -f "$MF_SCRIPT_DIR/../$_f" ]] || continue
        command cp -a "$MF_SCRIPT_DIR/../$_f" "$INSTALL_DIR/" 2>/dev/null || true
    done
    unset _d _f
    :  # the unified EXIT trap is installed below, for BOTH modes
fi

# ONE EXIT trap for both modes. Installed after the dry-run block so it cannot
# be clobbered by a second `trap ... EXIT` (the later trap silently wins, which
# is exactly how a failure report disappears). A dry-run abort is a COVERAGE
# finding; a real-run failure is a partially-configured box. Different messages,
# one handler.
mf_on_exit() {
    local rc=$?
    if [[ $rc -eq 0 ]]; then
        # "DRY RUN COMPLETE" is a claim about COVERAGE, so it may only be made
        # when the script actually reached its end. Every `exit 0` used to
        # print it — the ownership prompt's `q`, the SPI reboot gate — so a
        # preview that stopped inside phase 1 announced itself as a complete
        # preview of an 8-phase install. MF_REACHED_END is set by the last
        # statement of the script and nowhere else.
        if [[ "$DRY_RUN" == "true" && -z "${MF_REACHED_END:-}" ]]; then
            echo ""
            echo "  ══ DRY RUN ENDED EARLY (exit 0) ══"
            echo "  The script exited cleanly BEFORE the end of the install path,"
            echo "  at: [${MF_PHASE_NUM:-?}] ${MF_PHASE:-startup}"
            echo "  Everything above was previewed only; NOTHING was changed."
            echo "  This preview does NOT cover the steps after that point."
            echo ""
        else
            mf_dry_run_summary
        fi
    elif [[ "$DRY_RUN" == "true" ]]; then
        echo ""
        echo "  ══ DRY RUN ABORTED (exit $rc) ══"
        echo "  This is a FINDING, not a fault on your machine: the run reached a"
        echo "  path this preview does not cover, so it was STOPPED (set -e)"
        echo "  rather than allowed to proceed. NOTHING was changed."
        echo "  Failed during: [${MF_PHASE_NUM:-?}] ${MF_PHASE:-startup}"
        echo "  Please report the last command shown above."
        echo ""
    else
        mf_install_failed_report "$rc"
    fi
    # Remove the preview sandbox. `rm` is SHADOWED under dry-run (it would
    # print "would: rm -rf ..." and leave the tree), so this must use the real
    # binary. Before this, every dry-run left a ~19 MB venv under /tmp — on the
    # fleet's tmpfs /tmp that is unreclaimable RAM, once per preview and once
    # per test-suite run (37 of them, 636 MB, were found on this box).
    if [[ -n "${DRY_SANDBOX:-}" && -d "${DRY_SANDBOX:-}" \
          && "$(basename "$DRY_SANDBOX")" == meshforge-dryrun-* ]]; then
        command rm -rf "$DRY_SANDBOX" 2>/dev/null || true
    fi
    # LAST: close the transcript pipe and wait for tee to drain, so everything
    # printed above is flushed before this process goes away. Nothing may print
    # after this line.
    mf_log_flush
}
trap mf_on_exit EXIT

# Resolve operator login for systemd User= placeholders.
# Refuses root and users not in /etc/passwd — loud-fail rather than
# silently install a unit that drifts from the TUI's $SUDO_USER home.
#
# SUDO_USER is consulted FIRST and that order is deliberate: under sudo the real
# uid IS root, and the operator we want is the one who invoked us. Only when
# BOTH env vars are absent do we fall back to the actual uid, because $USER and
# $SUDO_USER are ADVISORY — cron and systemd set neither, so a run that aborts
# there is reading a REPRESENTATION of who is running instead of the thing
# itself. (Found 2026-09-10: the 04:45 calibration_reverify cron marked a
# verified head "broke" because five dry-run tests hit this abort under an
# empty env.) Under sudo the fallback yields root and is refused below, which
# is the correct answer.
resolve_operator_user() {
    local uid_user; uid_user="$(id -un 2>/dev/null || true)"
    local u="${SUDO_USER:-${USER:-$uid_user}}"
    if [[ -z "$u" || "$u" == "root" ]]; then
        echo -e "${RED}✗ Cannot resolve operator user (SUDO_USER='$SUDO_USER' USER='$USER' id -un='$uid_user')${NC}" >&2
        echo -e "${YELLOW}  Run via: sudo bash scripts/install_noc.sh${NC}" >&2
        exit 1
    fi
    if ! getent passwd "$u" >/dev/null 2>&1; then
        echo -e "${RED}✗ User '$u' not in /etc/passwd${NC}" >&2
        exit 1
    fi
    echo "$u"
}

# ─────────────────────────────────────────────────────────────────
# Radio Type Detection Functions
# ─────────────────────────────────────────────────────────────────

detect_hardware_hints() {
    # Detect available hardware and report findings (does NOT decide radio type)
    # Sets: HW_HAS_SPI, HW_HAS_USB, HW_HAS_CH341, HW_USB_DEVS
    HW_HAS_SPI=false
    HW_HAS_USB=false
    HW_HAS_CH341=false
    HW_USB_DEVS=""

    # Check for CH341 (Meshtoad USB-to-SPI adapter)
    if dmesg 2>/dev/null | grep -qi "ch341.*spi\|ch341-spi"; then
        HW_HAS_CH341=true
    fi

    # Check for SPI devices
    if [[ -e /dev/spidev0.0 ]] || [[ -e /dev/spidev0.1 ]]; then
        HW_HAS_SPI=true
    fi

    # Check for USB serial devices
    HW_USB_DEVS=$(ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | tr '\n' ' ')
    if [[ -n "$HW_USB_DEVS" ]]; then
        HW_HAS_USB=true
    fi
}

ask_radio_type() {
    # Ask user what radio they have, showing detected hardware as hints
    # Returns (stdout): "spi", "usb", or "none"
    # All display output goes to stderr so it doesn't pollute the return value

    # DRY-RUN must never reach here — the caller answers from hardware
    # detection instead, because an interactive preview must not stop on a
    # whiptail menu or a blocking `read`. Guarded HERE as well as at the call
    # site: a future second caller would otherwise reintroduce the block
    # silently, and a preview that hangs looks like a hung machine.
    if [[ "${DRY_RUN:-false}" == "true" ]]; then
        echo "  BUG: ask_radio_type reached under --dry-run; not prompting." >&2
        echo "none"
        return 0
    fi

    detect_hardware_hints

    echo "" >&2
    echo -e "  ${BOLD}Hardware detected:${NC}" >&2
    if $HW_HAS_SPI; then
        echo -e "    ${GREEN}✓${NC} SPI bus available (/dev/spidev0.*)" >&2
    fi
    if $HW_HAS_CH341; then
        echo -e "    ${GREEN}✓${NC} CH341 USB-to-SPI adapter (Meshtoad)" >&2
    fi
    if $HW_HAS_USB; then
        echo -e "    ${GREEN}✓${NC} USB serial ports: $HW_USB_DEVS" >&2
    fi
    if ! $HW_HAS_SPI && ! $HW_HAS_USB && ! $HW_HAS_CH341; then
        echo -e "    ${YELLOW}!${NC} No LoRa hardware detected yet" >&2
    fi
    echo "" >&2

    # Try whiptail first (raspi-config style)
    if command -v whiptail &>/dev/null; then
        local DEFAULT_ITEM="none"
        if $HW_HAS_SPI || $HW_HAS_CH341; then
            DEFAULT_ITEM="spi"
        elif $HW_HAS_USB; then
            DEFAULT_ITEM="usb"
        fi

        local CHOICE
        flush_terminal_input
        CHOICE=$(whiptail --title "Radio Type" \
            --default-item "$DEFAULT_ITEM" \
            --menu \
            "What type of LoRa radio is connected to this device?\n\nSelect your hardware:" \
            15 60 3 \
            -- \
            "spi"  "meshtasticd radio: Pi HAT or CH341 USB stick (MeshToad)" \
            "usb"  "USB Meshtastic node (T-Beam, Heltec, RAK) - no daemon" \
            "none" "No radio connected / install later" \
            3>&1 1>&2 2>&3) || CHOICE="none"

        echo "$CHOICE"
        return
    fi

    # Fallback: simple text menu
    echo -e "  ${BOLD}What type of LoRa radio is connected?${NC}" >&2
    echo "    1) meshtasticd radio: Pi HAT, or CH341 USB stick (MeshToad, MeshStick)" >&2
    echo "    2) USB Meshtastic node (T-Beam, Heltec, RAK USB) - needs no meshtasticd" >&2
    echo "    3) No radio / install later" >&2
    echo "" >&2
    read -rp "  Select [1/2/3]: " radio_choice
    case "$radio_choice" in
        1) echo "spi" ;;
        2) echo "usb" ;;
        *) echo "none" ;;
    esac
}

get_usb_device() {
    # Find the first USB serial device
    for dev in /dev/ttyUSB* /dev/ttyACM*; do
        if [[ -e "$dev" ]]; then
            echo "$dev"
            return
        fi
    done
    echo ""
}

load_ch341_driver() {
    # Load CH341 kernel module if needed
    if ! lsmod | grep -q ch341; then
        echo -e "  ${CYAN}Loading CH341 driver...${NC}"
        modprobe ch341 2>/dev/null || true
        sleep 1
    fi
}

flush_terminal_input() {
    # Drain stale keystrokes before launching whiptail dialogs.
    # Without this, buffered input (from user typing during apt install etc.)
    # can cause whiptail to immediately process Enter/Escape and close.
    # Mirrors termios.tcflush() in src/launcher_tui/backend.py:106-109
    read -t 0.1 -n 10000 discard < /dev/tty 2>/dev/null || true
}

classify_template() {
    # ONE rule with the TUI: scripts/overlay_kind.py -> classify_overlay(),
    # judged on CONTENT (B7, 2026-09-30). The filename lied both ways:
    # `*-usb.yaml` held `Serial:` files meshtasticd ignores (no `Serial:`
    # key), upstream `lora-usb-*` held real CH341 configs. Prints
    # spi (Pi HAT) | usb (CH341 USB-SPI stick) | display (aux: not a radio) |
    # ignored. The helper is the checkout RUNNING this script ($MF_SCRIPT_DIR),
    # never the install dir — which may not be synced yet (reader pair,
    # 2026-09-30). Only stdout is the answer; anything outside the closed
    # vocabulary, or a failed run, is `ignored` AND said on stderr.
    local kind errf
    errf=$(mktemp)
    kind=$(python3 -B "$MF_SCRIPT_DIR/overlay_kind.py" "$1" 2>"$errf") || kind="!failed"
    case "$kind" in
        ch341) echo "usb" ;;
        spi)   echo "spi" ;;
        aux)   echo "display" ;;
        ignored) echo "ignored" ;;
        *)
            # Say it: a helper that cannot run would otherwise empty every
            # hardware menu without a word (unobservable != no templates).
            echo -e "  ${YELLOW}⚠ cannot classify $(basename "$1") — not offered: $(tr '\n' ' ' < "$errf")${NC}" >&2
            echo "ignored" ;;
    esac
    rm -f "$errf"
}

is_radio_overlay() {
    # A config.d file that really configures a radio (Pi HAT or CH341 stick).
    # A leftover `Serial:` overlay or a display overlay does not.
    case "$(classify_template "$1")" in spi|usb) return 0 ;; *) return 1 ;; esac
}

first_radio_overlay() {
    # The first radio overlay in a config.d/, or nothing.
    local f
    for f in "$1"/*.yaml; do
        [[ -f "$f" ]] || continue
        if is_radio_overlay "$f"; then echo "$f"; return; fi
    done
}

get_template_description() {
    # Return human-readable description for a hardware template.
    # Built-in lookup from RADIO_TEMPLATES (src/core/meshtasticd_templates.py),
    # then fallback to first comment line, then filename.
    # Mirrors src/launcher_tui/handlers/meshtasticd_radio.py:298-321
    local file="$1"
    local stem
    stem=$(basename "$file" .yaml)

    case "$stem" in
        # USB radios (CH341 USB-SPI boards; standalone USB nodes need no overlay)
        lora-pinedio-usb-sx1262)  echo "Pinedio USB (CH341 + SX1262)" ;;
        lora-usb-meshtoad-e22)    echo "MeshToad E22 USB (CH341 + SX1262)" ;;
        meshtoad-spi)        echo "Meshtoad/MeshStick USB (CH341 + SX1262)" ;;
        # SPI radios
        meshadv-pi-hat)      echo "MeshAdv-Pi-Hat 1W (SX1262, GPS)" ;;
        meshadv-mini)        echo "MeshAdv-Mini (SX1262, GPS, +22dBm)" ;;
        meshadv-pi-v1.1)     echo "MeshAdv-Pi v1.1 (SX1262)" ;;
        waveshare-sx1262)    echo "Waveshare SX1262 LoRa HAT" ;;
        rak-hat-spi)         echo "RAK WisLink / RAK2287 SPI HAT" ;;
        adafruit-rfm9x)      echo "Adafruit RFM9x Bonnet (SX1276)" ;;
        femtofox)            echo "FemtoFox LoRa Board (SX1262)" ;;
        ebyte-e22-900m30s)   echo "Ebyte E22-900M30S 1W (915MHz)" ;;
        ebyte-e22-400m30s)   echo "Ebyte E22-400M30S 1W (433MHz)" ;;
        elecrow-rfm95)       echo "Elecrow RFM95 HAT (SX1276)" ;;
        seeed-sensecap)      echo "Seeed SenseCAP E5 HAT (SX1262)" ;;
        # Upstream-named SPI templates
        lora-Adafruit-RFM9x)       echo "Adafruit RFM9x (upstream, SX1276)" ;;
        lora-MeshAdv-900M30S)       echo "MeshAdv E22-900M30S 1W (SX1262)" ;;
        lora-MeshAdv-Mini-900M22S)  echo "MeshAdv Mini E22-900M22S (SX1262)" ;;
        lora-RAK6421-13300-slot1)   echo "RAK6421 Pi-HAT RAK13300 Slot 1" ;;
        lora-RAK6421-13300-slot2)   echo "RAK6421 Pi-HAT RAK13300 Slot 2" ;;
        lora-meshstick-1262)        echo "MeshStick 1262 SPI (CH341)" ;;
        lora-piggystick-lr1121)     echo "PiggyStick LR1121 (CH341)" ;;
        lora-lyra-picocalc-wio-sx1262) echo "Lyra PicoCalc WIO SX1262" ;;
        lora-raxda-rock2f-starter-edition-hat) echo "Radxa Rock 2F Starter HAT" ;;
        lora-starter-edition-sx1262-i2c) echo "Starter Edition SX1262 I2C HAT" ;;
        lora-waveshare-sxxx)        echo "Waveshare SX126X XXXM HAT" ;;
        lora-ws-raspberry-pi-pico-to-rpi-adapter) echo "Waveshare Pico-to-RPi Adapter" ;;
        lora-ws-raspberry-pico-to-orangepi-03) echo "Waveshare SX1262 Orange Pi Zero3" ;;
        # Displays
        display-waveshare-1-44)  echo "Waveshare 1.44in LCD HAT (ST7735S)" ;;
        display-waveshare-2.8)   echo "Waveshare 2.8in LCD + Touch (ST7789)" ;;
        *)
            # Fallback: first comment line from file (strip all leading #)
            local desc
            desc=$(grep "^#" "$file" 2>/dev/null | head -1 | sed 's/^#[# ]*//' | head -c 55)
            if [[ -n "$desc" ]]; then
                echo "$desc"
            else
                echo "$stem"
            fi
            ;;
    esac
}

# Which meshtasticd service this box runs is decided in ONE place, for this
# script and the app: src/utils/meshtasticd_setup.py. It keeps a service somebody
# chose, never writes a root one for a new radio, and never makes an existing
# radio come back as a new node.
MESHTASTICD_UNIT_OK=true
settle_meshtasticd_unit() {
    if [[ "$DRY_RUN" == "true" ]]; then
        mf_dry_note "python3 $REAL_INSTALL_DIR/src/utils/meshtasticd_setup.py (keeps an existing service; else the package's own; else writes one, for the meshtasticd user unless this node's data is under /root)"
        return 0
    fi
    local said
    if said=$(PYTHONDONTWRITEBYTECODE=1 python3 "$REAL_INSTALL_DIR/src/utils/meshtasticd_setup.py" 2>&1); then
        echo -e "  ${GREEN}✓ meshtasticd service: ${said}${NC}"
    else
        echo -e "  ${RED}✗ meshtasticd service NOT set up: ${said}${NC}" >&2
        MESHTASTICD_UNIT_OK=false
        return 1
    fi
}

# The `meshtastic` command, for a radio that meshtasticd runs. README's gateway
# steps and configure_gateway.sh need it. Until 2026-12-28 it came only when the
# meshtasticd package FAILED to install (stranger drill 52425661673). One that is
# there, pipx included, is left alone. A failure is said, and the install goes on:
# the radio works without it.
ensure_meshtastic_cli() {
    local home
    home="$(getent passwd "$(resolve_operator_user)" | cut -d: -f6)"
    if command -v meshtastic &>/dev/null || [[ -n "$home" && -x "$home/.local/bin/meshtastic" ]]; then
        echo -e "  ${GREEN}✓ meshtastic command already installed${NC}"
    elif [[ "${DRY_RUN:-false}" == "true" ]]; then
        mf_dry_note "install the meshtastic command (pip: '$(mf_meshtastic_spec)' paho-mqtt)"
    elif mf_pip_install python3 $PIP_ARGS --ignore-installed -q "$(mf_meshtastic_spec)" paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
        echo -e "  ${GREEN}✓ meshtastic command installed${NC}"
    else
        echo -e "  ${YELLOW}⚠ The meshtastic command could not be installed (see ${MF_INSTALL_LOG:-console}).${NC}"
        echo -e "  ${YELLOW}  In the app: Configuration > Software Updates > Update Meshtastic CLI${NC}"
    fi
}

# A placeholder only where there is no service at all: it must never replace a
# radio's own unit because its program was not found this minute.
no_meshtasticd_unit() { ! systemctl cat meshtasticd.service &>/dev/null; }

deploy_meshforge_templates() {
    # Deploy MeshForge's curated hardware templates to available.d/.
    # Uses cp -f to overwrite system templates (which have garbage descriptions)
    # with MeshForge's curated versions (which have proper # Description headers).
    # Must be called AFTER apt install meshtasticd to overwrite dpkg's copies.
    if [[ -d "$INSTALL_DIR/templates/available.d" ]]; then
        mkdir -p "$MESHTASTICD_CONFIG_DIR/available.d"
        cp -f "$INSTALL_DIR/templates/available.d/"*.yaml \
            "$MESHTASTICD_CONFIG_DIR/available.d/" 2>/dev/null || true
        local deployed
        deployed=$(ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | wc -l)
        echo -e "  ${GREEN}✓ Deployed ${deployed} hardware templates to available.d/${NC}"
    else
        echo -e "  ${YELLOW}⚠ templates/available.d/ not found in $INSTALL_DIR${NC}"
    fi
}

install_hat_overlay() {
    # Activate ONE template into config.d/ — SANITIZED, never a raw cp (#58).
    # A config.d/ overlay overrides config.yaml, so a template carrying
    # Webserver:/TCP:/Logging:/MQTT:/... moves the daemon's ports out from
    # under the box (moc3's `Webserver: Port: 443` rode in on a raw cp of an
    # upstream template). Same function the TUI uses (core.meshtasticd_templates
    # .sanitize_hat_overlay) via scripts/sanitize_overlay.py — ONE rule.
    # A failure installs NOTHING and says so: fail loud, never fall back to cp.
    local src="$1" dst_dir="$2"
    if [[ "$DRY_RUN" == "true" ]]; then
        mf_dry_note "python3 $REAL_INSTALL_DIR/scripts/sanitize_overlay.py $src $dst_dir/"
        return 0
    fi
    mkdir -p "$dst_dir"
    if python3 "$REAL_INSTALL_DIR/scripts/sanitize_overlay.py" "$src" "$dst_dir/"; then
        return 0
    fi
    echo -e "  ${RED}✗ Overlay NOT installed: $(basename "$src") — sanitizer failed (see above)${NC}" >&2
    echo -e "  ${YELLOW}  Fix: sudo python3 $REAL_INSTALL_DIR/scripts/sanitize_overlay.py $src $dst_dir/${NC}" >&2
    return 1
}

detect_os_repo() {
    # Detect OS and return the correct OpenSUSE Build Service repo name
    # Returns: Debian_12, Debian_13, Raspbian_12, Ubuntu_24.04, etc.

    if [[ ! -f /etc/os-release ]]; then
        echo "Debian_12"  # Fallback
        return
    fi

    # shellcheck source=/dev/null
    source /etc/os-release

    local os_name="${ID}"
    local version="${VERSION_ID:-}"
    local version_codename="${VERSION_CODENAME:-}"

    case "$os_name" in
        debian)
            case "$version" in
                12) echo "Debian_12" ;;
                13) echo "Debian_13" ;;
                *)
                    # Use codename for sid/testing
                    case "$version_codename" in
                        bookworm) echo "Debian_12" ;;
                        trixie)   echo "Debian_13" ;;
                        sid)      echo "Debian_Unstable" ;;
                        *)        echo "Debian_Testing" ;;
                    esac
                    ;;
            esac
            ;;
        raspbian)
            case "$version" in
                12) echo "Raspbian_12" ;;
                11) echo "Raspbian_11" ;;
                *)  echo "Raspbian_12" ;;  # Fallback to latest supported
            esac
            ;;
        ubuntu)
            case "$version" in
                24.04|24.10) echo "xUbuntu_24.04" ;;
                22.04)       echo "xUbuntu_22.04" ;;
                20.04)       echo "xUbuntu_20.04" ;;
                *)           echo "xUbuntu_24.04" ;;  # Fallback to latest
            esac
            ;;
        *)
            # Fallback: try Debian version if it's a Debian derivative
            if [[ -n "$version" ]]; then
                echo "Debian_${version%%.*}"
            else
                echo "Debian_12"
            fi
            ;;
    esac
}

add_meshtastic_repo() {
    # Add OpenSUSE Build Service meshtastic repo for the detected OS
    local os_repo
    os_repo=$(detect_os_repo)

    echo -e "  ${CYAN}Adding Meshtastic repo for ${BOLD}${os_repo}${NC}"

    local repo_url="${OBS_BASE_URL}/${os_repo}/"
    local key_url="${OBS_BASE_URL}/${os_repo}/Release.key"

    # Add repo
    printf 'deb %s /\n' "${repo_url}" \
        | mf_write_stdin /etc/apt/sources.list.d/meshtastic.list

    # Add GPG key. The redirect MUST go through mf_write_stdin. A bare
    # `gpg --dearmor > /etc/apt/trusted.gpg.d/meshtastic.gpg` is a redirection,
    # not a command, so the dry-run cannot shadow it — and because this whole
    # function is invoked as an `if` CONDITION (set -e is off for its body) the
    # unprivileged EACCES was swallowed: the preview printed a bare
    # "Permission denied", then went on to report the repo added and walk the
    # package-install branch. Route it, and fail the function loudly if the key
    # cannot be written.
    if ! curl -fsSL "$key_url" \
        | gpg --dearmor \
        | mf_write_stdin /etc/apt/trusted.gpg.d/meshtastic.gpg; then
        echo -e "  ${YELLOW}Warning: could not install the Meshtastic signing key${NC}"
        return 1
    fi

    # Update apt cache
    if ! apt-get update -qq 2>/dev/null; then
        echo -e "  ${YELLOW}Warning: apt update had errors (repo may be unavailable)${NC}"
        return 1
    fi

    return 0
}

# ─────────────────────────────────────────────────────────────────
# Detect existing installations
# ─────────────────────────────────────────────────────────────────
mf_phase "1/8" "Checking existing installations..."
MESHTASTICD_EXISTS=false
RNS_EXISTS=false
MESHFORGE_EXISTS=false

if systemctl list-unit-files | grep -q meshtasticd; then
    MESHTASTICD_EXISTS=true
    echo -e "  ${YELLOW}⚡ meshtasticd already installed${NC}"
fi

if command -v rnsd &> /dev/null; then
    RNS_EXISTS=true
    echo -e "  ${YELLOW}⚡ Reticulum (RNS) already installed${NC}"
fi

if [[ -d "$REAL_INSTALL_DIR" ]]; then
    MESHFORGE_EXISTS=true
    echo -e "  ${YELLOW}⚡ MeshForge already installed${NC}"
fi

if ! $MESHTASTICD_EXISTS && ! $RNS_EXISTS && ! $MESHFORGE_EXISTS; then
    echo -e "  ${GREEN}✓ Fresh installation${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# What this box is for: its ROLE decides which services it gets. Read before
# anything is installed. No role = everything, except the watchdog.
# ─────────────────────────────────────────────────────────────────
# >>> role
MF_ROLE="$ROLE"
MF_DEPLOYMENT_JSON="$(getent passwd "$(resolve_operator_user)" | cut -d: -f6)/.config/meshforge/deployment.json"
if [[ -n "$ROLE" || -e "$MF_DEPLOYMENT_JSON" ]] && ! python3 -c 'import yaml' 2>/dev/null; then
    { apt-get update -qq && mf_apt_install python3 python3-yaml; } || true   # the role file is YAML
fi
WANT_MOSQUITTO=true
WANT_WATCHDOG=false
for role_unit in meshtasticd rnsd mosquitto meshforge-map meshforge-watchdog; do
    verdict="$(mf_role_verdict "$role_unit")"
    case "$verdict" in
        refuse:*)
            echo -e "  ${RED}✗ This box's role is not clear (${verdict#refuse:}): the install stops here.${NC}" >&2
            echo -e "  ${YELLOW}  Correct $MF_DEPLOYMENT_JSON (or move it away), then run this again.${NC}" >&2
            exit 1 ;;
        keep-off:*) echo -e "  ${CYAN}role: ${role_unit} is left out (${verdict#keep-off:})${NC}" ;;
    esac
    case "$role_unit:$verdict" in
        meshtasticd:keep-off:*) INSTALL_MESHTASTICD=false ;;
        rnsd:keep-off:*)        INSTALL_RNS=false ;;
        mosquitto:keep-off:*)   WANT_MOSQUITTO=false ;;
        meshforge-map:*)              MAP_VERDICT="$verdict" ;;
        # a root service: only where a role or the box's own file asks for it
        meshforge-watchdog:arm:role-enabled|meshforge-watchdog:arm:waived-enabled) WANT_WATCHDOG=true ;;
    esac
done
if [[ -n "$ROLE" ]]; then
    if [[ "$DRY_RUN" == "true" ]]; then
        mf_dry_note "save role '$ROLE' in $MF_DEPLOYMENT_JSON"
    else
        python3 "$MF_SCRIPT_DIR/provision_role.py" --set-role "$ROLE" || exit 1
    fi
fi
# <<< role

# ─────────────────────────────────────────────────────────────────
# Handle existing meshtasticd
# ─────────────────────────────────────────────────────────────────
if $MESHTASTICD_EXISTS && $INSTALL_MESHTASTICD; then
    echo ""
    echo -e "${YELLOW}═══ Existing meshtasticd Detected ═══${NC}"
    echo ""
    echo "  MeshForge can work in different modes:"
    echo ""
    echo -e "  ${BOLD}1)${NC} Take ownership ${GREEN}(Recommended)${NC}"
    echo "     MeshForge manages meshtasticd as part of NOC stack"
    echo ""
    echo -e "  ${BOLD}2)${NC} Connect as client"
    echo "     Use existing meshtasticd without managing it"
    echo ""
    echo -e "  ${BOLD}3)${NC} Skip meshtasticd setup"
    echo "     Install MeshForge only, configure later"
    echo ""
    echo -e "  ${BOLD}q)${NC} Quit installer"
    echo ""

    # DRY-RUN NEVER PROMPTS. An interactive question is not a preview: an
    # operator running `bash scripts/install_noc.sh --dry-run` from a terminal
    # on any box that already has meshtasticd (every fleet box) used to BLOCK
    # here, and answering `q` exited 0 — which then printed "DRY RUN COMPLETE"
    # for a preview that had covered phase 1 only. Default to the recommended
    # mode and SAY which branch the preview is therefore walking; the reader
    # can re-run with --skip-meshtasticd to preview the other one.
    if [[ "$DRY_RUN" == "true" ]]; then
        echo -e "  ${CYAN}[dry-run]${NC} a real run would ASK here; previewing the default,"
        echo -e "  ${CYAN}[dry-run]${NC} mode 1 (take ownership of meshtasticd)."
        echo -e "  ${CYAN}[dry-run]${NC} To preview modes 2/3 instead: re-run with --skip-meshtasticd"
    elif mf_have_tty; then
        read -p "  Select mode [1/2/3/q] (default: 1): " -n 1 -r mode_choice < /dev/tty
        echo ""
        case $mode_choice in
            2)
                INSTALL_MESHTASTICD=false
                echo -e "  ${CYAN}→ Client mode selected${NC}"
                ;;
            3)
                INSTALL_MESHTASTICD=false
                echo -e "  ${CYAN}→ Skipping meshtasticd setup${NC}"
                ;;
            q|Q|0)
                echo -e "  ${YELLOW}→ Installation cancelled${NC}"
                exit 0
                ;;
            *)
                echo -e "  ${GREEN}→ Taking ownership of meshtasticd${NC}"
                ;;
        esac
    fi
fi

# ─────────────────────────────────────────────────────────────────
# System dependencies
# ─────────────────────────────────────────────────────────────────
mf_phase "2/8" "Installing system dependencies..."
# Show detected OS
OS_REPO=$(detect_os_repo)
if [[ -f /etc/os-release ]]; then
    # shellcheck source=/dev/null
    source /etc/os-release
    echo -e "  ${CYAN}Detected: ${BOLD}${PRETTY_NAME:-$ID}${NC} → repo: ${BOLD}${OS_REPO}${NC}"
fi

apt-get update -qq
# Checked apt (no &>/dev/null swallow); ✓ only on a real success.
# python3-msgpack is needed for NomadNet peer cache reading in
# src/utils/_map_collector_rns.py. Without it, meshforge-map logs
# "msgpack not available for NomadNet peer reading" every collect
# cycle and silently skips the peer-cache code path. Installed via
# apt (not pip) so the venv — which uses include-system-site-packages
# — picks it up without needing --break-system-packages in the venv.
# dialog: the TUI's in-app config editor (whiptail has NO --editbox; on a
# whiptail-only box "Edit Config" silently did nothing 06-16..10-30).
if mf_apt_install \
    python3 python3-pip python3-venv \
    python3-msgpack python3-yaml \
    unattended-upgrades \
    git wget curl gnupg \
    libusb-1.0-0 \
    $($WANT_MOSQUITTO && echo mosquitto mosquitto-clients) \
    sqlite3 tmux dialog; then
    echo -e "  ${GREEN}✓ System dependencies installed${NC}"
else
    echo -e "  ${RED}✗ System dependency install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# OS security updates — unattended-upgrades (added 2026-09-06)
# ─────────────────────────────────────────────────────────────────
# 9 of 10 fleet boxes were imaged WITHOUT unattended-upgrades and nothing
# ever noticed: every trixie box sat on 35 pending security updates and the
# python stack drifted years behind (urllib3 1.26.12 on one box). The package
# is in the apt list above; this makes sure the periodic config that actually
# turns it on exists. Never overwrite an operator's own 20auto-upgrades —
# only write it when absent. Security-origin only (the package default); it
# does not touch the Meshtastic repo or reboot anything.
AUTO_UPGRADES_CONF="/etc/apt/apt.conf.d/20auto-upgrades"
if [[ ! -f "$AUTO_UPGRADES_CONF" ]]; then
    printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
        | mf_write_stdin "$AUTO_UPGRADES_CONF"
    echo -e "  ${GREEN}✓ Enabled periodic security updates (${AUTO_UPGRADES_CONF})${NC}"
fi
if systemctl enable --now unattended-upgrades >/dev/null 2>&1; then
    echo -e "  ${GREEN}✓ unattended-upgrades service enabled${NC}"
else
    echo -e "  ${YELLOW}⚠ unattended-upgrades service could not be enabled — check: systemctl status unattended-upgrades${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Detect PEP 668 (externally-managed-environment)
# ─────────────────────────────────────────────────────────────────
# PEP 668 flags via the shared SSOT detector (replaces the local glob).
PIP_ARGS="$(mf_pip_args python3)"
if mf_pep668_active python3; then
    echo -e "${YELLOW}  Detected: Externally managed Python (PEP 668)${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Fix known ALSA udev packaging bug (RPi OS)
# 90-alsa-restore.rules may have GOTO targets with no matching LABEL
# ─────────────────────────────────────────────────────────────────
ALSA_RULES="/usr/lib/udev/rules.d/90-alsa-restore.rules"
if [[ -f "$ALSA_RULES" ]] && [[ ! -f /etc/udev/rules.d/90-alsa-restore.rules ]]; then
    NEEDS_FIX=false
    while IFS= read -r goto_label; do
        if ! grep -q "LABEL=\"$goto_label\"" "$ALSA_RULES"; then
            NEEDS_FIX=true
            break
        fi
    done < <(grep -oP 'GOTO="\K[^"]+' "$ALSA_RULES" | sort -u)

    if $NEEDS_FIX; then
        echo -e "  ${YELLOW}Fixing broken ALSA udev rules (RPi OS packaging bug)...${NC}"
        cp "$ALSA_RULES" /etc/udev/rules.d/90-alsa-restore.rules
        # Append missing LABEL declarations before EOF
        while IFS= read -r goto_label; do
            if ! grep -q "LABEL=\"$goto_label\"" "$ALSA_RULES"; then
                mf_append_line /etc/udev/rules.d/90-alsa-restore.rules \
                    "LABEL=\"$goto_label\""
                echo "    Added missing LABEL=\"$goto_label\""
            fi
        done < <(grep -oP 'GOTO="\K[^"]+' "$ALSA_RULES" | sort -u)
        udevadm control --reload-rules 2>/dev/null || true
        echo -e "  ${GREEN}ALSA udev rules fixed${NC}"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# Sync MeshForge source FIRST — later steps read from $INSTALL_DIR
# (hardware templates in [4/8], requirements/rns.txt in [5/8]). On a
# fresh box the repo does not exist yet; syncing after those steps
# broke the kiai 2026-07-12 provision ("Could not open requirements
# file: .../requirements/rns.txt").
# ─────────────────────────────────────────────────────────────────
mf_phase "3/8" "Syncing MeshForge source..."
# Clone/update via the shared helper — honors an optional MESHFORGE_REF pin
# (unresolvable pin hard-fails) and records the resolved HEAD for provenance.
if ! mf_git_sync "https://github.com/Nursedude/meshforge.git" "$INSTALL_DIR"; then
    echo -e "  ${RED}✗ MeshForge source sync failed (MESHFORGE_REF unresolvable?)${NC}" >&2
    exit 1
fi
cd "$INSTALL_DIR"

echo -e "  ${GREEN}✓ MeshForge source ready${NC}"

# ─────────────────────────────────────────────────────────────────
# Install meshtasticd (auto-detect USB vs SPI)
# ─────────────────────────────────────────────────────────────────
if $INSTALL_MESHTASTICD; then
    mf_phase "4/8" "Installing meshtasticd..."
    # The radio rules below are 0660 + GROUP (SEC-3/A), so the groups they name
    # must EXIST before udev applies them (an unknown GROUP is dropped and the
    # node stays root:root 0660 — the SPI HAT goes dark for the non-root
    # meshtasticd user) and the operator must be IN dialout whatever the RNS
    # flag says (USB radio clients, MeshCore, a non-sudo TUI probe). Both were
    # previously masked by 0666. Shadowed under --dry-run; idempotent for real.
    # A plain assignment so set -e stops HERE, before any rule is written, when
    # the operator cannot be resolved (inside "$(...)" an `exit 1` only killed
    # the subshell and the install carried on with nobody granted).
    RADIO_OPERATOR="$(resolve_operator_user)"
    groupadd -f -r spi 2>/dev/null \
        || echo -e "  ${YELLOW}⚠ could not create group spi — SPI radios fall back to root-only${NC}"
    if ! id -nG "$RADIO_OPERATOR" 2>/dev/null | tr ' ' '\n' | grep -qx dialout; then
        echo -e "  ${YELLOW}⚠ $RADIO_OPERATOR joins dialout now — log out and back in (reboot for user-scope services) before using a USB radio as $RADIO_OPERATOR${NC}"
    fi
    usermod -aG dialout "$RADIO_OPERATOR" 2>/dev/null \
        || echo -e "  ${YELLOW}⚠ could not add $RADIO_OPERATOR to dialout — USB radios need it${NC}"
    # Create udev rules first (needed for detection)
    if [[ ! -f "$UDEV_RULES_FILE" ]]; then
        echo "  Creating udev rules for radio devices..."
        mf_write_stdin "$UDEV_RULES_FILE" << 'UDEV_RULES'
# Meshtastic USB devices
# T-Beam, Heltec, RAK, etc.
# MODE 0660 + GROUP, never world-open (SEC-3/A): only root, the meshtasticd user
# (dialout+spi) and the operator running rnsd (dialout) may open a radio.

# Silicon Labs CP210x
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", MODE="0660", GROUP="dialout"

# CH340/CH341 (USB serial AND USB-to-SPI for Meshtoad)
SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="7523", MODE="0660", GROUP="dialout"
SUBSYSTEM=="usb", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="5512", MODE="0660", GROUP="dialout"

# FTDI
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", MODE="0660", GROUP="dialout"

# ESP32 native USB
SUBSYSTEM=="tty", ATTRS{idVendor}=="303a", ATTRS{idProduct}=="1001", MODE="0660", GROUP="dialout"

# SPI device permissions (for native meshtasticd)
SUBSYSTEM=="spidev", MODE="0660", GROUP="spi"
UDEV_RULES

        # Guarded like the ALSA sibling above. Two reasons, one shape: an
        # unprivileged dry-run gets "Permission denied" rc=1 from both (this
        # block sits in an `if` BODY, so set -e killed the whole preview in
        # phase 4 and phases 4-8 were never shown), and a real install inside a
        # container/chroot with no udevd fails the same way. Neither is fatal:
        # the rules file is written, it applies on the next reboot or replug.
        # (Under --dry-run udevadm is also shadowed, so this is previewed.)
        udevadm control --reload-rules 2>/dev/null \
            || echo -e "  ${YELLOW}⚠ udevadm reload failed — rules apply after reboot/replug${NC}"
        udevadm trigger 2>/dev/null || true
        sleep 1
    else
        # Never rewritten (an operator may have edited it) — but never SILENT:
        # an upgraded box keeping a world-open file is told so, with the fix.
        echo "  Keeping existing $UDEV_RULES_FILE (not rewritten)"
        if grep -q '0666' "$UDEV_RULES_FILE" 2>/dev/null; then
            echo -e "  ${YELLOW}⚠ it opens radios to every local user (mode 0666) — SECURITY.md \"Known gaps\" has the one-line fix${NC}"
        fi
    fi

    # Load CH341 driver if present (Meshtoad)
    load_ch341_driver

    # Determine radio type - ask user with hardware hints
    if $FORCE_NATIVE; then
        RADIO_TYPE="spi"
        echo -e "  ${CYAN}Radio type forced: ${BOLD}spi${NC} (--force-native)"
    elif $FORCE_PYTHON; then
        RADIO_TYPE="usb"
        echo -e "  ${CYAN}Radio type forced: ${BOLD}usb${NC} (--force-python)"
    elif [[ "$DRY_RUN" == "true" ]]; then
        # DRY-RUN NEVER PROMPTS — same rule as the phase-1 ownership question.
        # ask_radio_type raises a whiptail menu (or a blocking `read`) and an
        # interactive preview would stop dead on it. Take the answer the
        # hardware already gives, name it, and name the flags that override.
        detect_hardware_hints
        if $HW_HAS_SPI || $HW_HAS_CH341; then RADIO_TYPE="spi"
        elif $HW_HAS_USB; then RADIO_TYPE="usb"
        else RADIO_TYPE="none"; fi
        echo -e "  ${CYAN}[dry-run]${NC} a real run would ASK which radio is attached;"
        echo -e "  ${CYAN}[dry-run]${NC} previewing the hardware-detected answer: ${BOLD}${RADIO_TYPE}${NC}"
        echo -e "  ${CYAN}[dry-run]${NC} force the other branch with --force-native / --force-python"
    else
        RADIO_TYPE=$(ask_radio_type)
    fi

    echo -e "  ${CYAN}Selected radio type: ${BOLD}${RADIO_TYPE}${NC}"

    # Create meshtasticd config directory structure (if not exists)
    echo "  Creating /etc/meshtasticd/ structure..."
    mkdir -p "$MESHTASTICD_CONFIG_DIR"/{available.d,config.d,ssl}
    chmod 700 "$MESHTASTICD_CONFIG_DIR/ssl"

    # MeshForge hardware templates are deployed AFTER apt install meshtasticd
    # (via deploy_meshforge_templates) so they overwrite dpkg's copies which
    # lack proper description comments. See Issue #33: whiptail non-interactive.

    # Deploy config.yaml if missing
    if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
        if [[ -f "$INSTALL_DIR/templates/config.yaml" ]]; then
            cp "$INSTALL_DIR/templates/config.yaml" "$MESHTASTICD_CONFIG_DIR/config.yaml"
            echo -e "  ${GREEN}✓ Created config.yaml${NC}"
        fi
    else
        echo -e "  ${GREEN}✓ config.yaml already exists${NC}"
    fi

    echo -e "  ${CYAN}Available hardware configs:${NC}"
    if ls "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | head -5 >/dev/null; then
        ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | head -10 | xargs -I {} basename {} | sed 's/^/    - /'
        AVAIL_COUNT=$(ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | wc -l)
        if [[ "$AVAIL_COUNT" -gt 10 ]]; then
            echo "    ... and $((AVAIL_COUNT - 10)) more"
        fi
    else
        echo -e "  ${YELLOW}⚠ No templates deployed — TUI will generate from built-in list${NC}"
    fi

    # Install appropriate daemon based on radio type
    case "$RADIO_TYPE" in
        spi)
            echo -e "  ${CYAN}Installing native meshtasticd for SPI radio...${NC}"

            NATIVE_INSTALLED=false

            # Check if already installed
            if command -v meshtasticd &>/dev/null; then
                INSTALLED_VERSION=$(meshtasticd --version 2>/dev/null || echo "unknown")
                echo -e "  ${GREEN}✓ Native meshtasticd already installed (${INSTALLED_VERSION})${NC}"
                NATIVE_INSTALLED=true
                deploy_meshforge_templates
            else
                # Add OpenSUSE Build Service repo and install via apt
                if add_meshtastic_repo; then
                    echo -e "  ${CYAN}Installing meshtasticd via apt (this may take a minute)...${NC}"
                    # config.yaml was written above, so the package asks about
                    # it: mf_apt_install answers, and shows what apt says
                    if mf_apt_install meshtasticd; then
                        # Verify it actually installed
                        if command -v meshtasticd &>/dev/null; then
                            INSTALLED_VERSION=$(meshtasticd --version 2>/dev/null || echo "unknown")
                            echo -e "  ${GREEN}✓ Native meshtasticd installed (${INSTALLED_VERSION})${NC}"
                            NATIVE_INSTALLED=true
                            deploy_meshforge_templates
                        else
                            echo -e "  ${RED}Package installed but binary not found${NC}"
                        fi
                    else
                        echo -e "  ${RED}Failed to install meshtasticd via apt${NC}"
                    fi
                else
                    echo -e "  ${RED}Failed to add Meshtastic repo${NC}"
                fi

                # If native install failed, fall back to Python CLI
                if ! $NATIVE_INSTALLED; then
                    echo -e "  ${YELLOW}Native meshtasticd required for SPI radios${NC}"
                    echo -e "  ${YELLOW}Install from: https://meshtastic.org/docs/software/linux-native/${NC}"
                    if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q "$(mf_meshtastic_spec)" paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                        echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                        exit 1
                    fi

                    # Create placeholder service explaining the requirement
                    if no_meshtasticd_unit; then
                    mf_write_stdin /etc/systemd/system/meshtasticd.service << 'SPI_NEEDS_NATIVE'
[Unit]
Description=Meshtastic (Native daemon required for SPI)
Documentation=https://meshtastic.org/docs/software/linux-native/

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/echo "SPI radios require native meshtasticd. Install from meshtastic.org then run: meshforge"

[Install]
WantedBy=multi-user.target
SPI_NEEDS_NATIVE
                    fi
                    DAEMON_TYPE="spi-pending"
                    RADIO_TYPE="spi"  # Mark as SPI mode needing native daemon

                    # Only create config.yaml if it doesn't exist (meshtasticd package provides it)
                    if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                        mf_write_stdin "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'FALLBACK_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
FALLBACK_CONFIG
                        echo -e "  ${GREEN}✓ Created placeholder config.yaml${NC}"
                    fi

                    # User needs to install native meshtasticd manually
                    echo -e "  ${YELLOW}After installing meshtasticd, run 'meshforge' to select your HAT${NC}"
                fi
            fi

            # Only configure SPI if native binary is installed
            if $NATIVE_INSTALLED; then
                MESHTASTICD_BIN=$(command -v meshtasticd)
                echo -e "  ${GREEN}✓ Binary at: ${MESHTASTICD_BIN}${NC}"
                ensure_meshtastic_cli

                # ── Step 1: Check SPI bus is enabled ──
                echo -e "  ${CYAN}Checking SPI bus...${NC}"
                SPI_ENABLED=false
                SPI_NEEDS_REBOOT=false

                if [[ -e /dev/spidev0.0 ]] || [[ -e /dev/spidev0.1 ]]; then
                    echo -e "  ${GREEN}✓ SPI bus active (/dev/spidev0.*)${NC}"
                    SPI_ENABLED=true
                else
                    # SPI device not present - check boot config
                    BOOT_CONFIG=""
                    if [[ -f /boot/firmware/config.txt ]]; then
                        BOOT_CONFIG="/boot/firmware/config.txt"
                    elif [[ -f /boot/config.txt ]]; then
                        BOOT_CONFIG="/boot/config.txt"
                    fi

                    if [[ -n "$BOOT_CONFIG" ]]; then
                        if grep -q "^dtparam=spi=on" "$BOOT_CONFIG" 2>/dev/null; then
                            echo -e "  ${YELLOW}⚠ SPI enabled in config but device not loaded${NC}"
                            echo -e "  ${YELLOW}  A reboot is required to activate SPI${NC}"
                            SPI_NEEDS_REBOOT=true
                        else
                            echo -e "  ${YELLOW}⚠ SPI not enabled in ${BOOT_CONFIG}${NC}"
                            echo -e "  ${CYAN}  Enabling SPI...${NC}"

                            # Enable SPI in boot config
                            if grep -q "^#dtparam=spi=on" "$BOOT_CONFIG" 2>/dev/null; then
                                # Uncomment existing line
                                sed -i 's/^#dtparam=spi=on/dtparam=spi=on/' "$BOOT_CONFIG"
                            else
                                # Add to [all] section or end of file
                                mf_append_line "$BOOT_CONFIG" ""
                                mf_append_line "$BOOT_CONFIG" "# SPI enabled by MeshForge for LoRa HAT"
                                mf_append_line "$BOOT_CONFIG" "dtparam=spi=on"
                            fi
                            echo -e "  ${GREEN}✓ SPI enabled in ${BOOT_CONFIG}${NC}"
                            SPI_NEEDS_REBOOT=true
                        fi
                    else
                        echo -e "  ${YELLOW}⚠ Cannot find boot config to enable SPI${NC}"
                        echo -e "  ${YELLOW}  Run: sudo raspi-config → Interface Options → SPI${NC}"
                    fi

                    if $SPI_NEEDS_REBOOT; then
                        echo ""
                        echo -e "  ${YELLOW}╔════════════════════════════════════════════════════╗${NC}"
                        echo -e "  ${YELLOW}║  REBOOT REQUIRED to activate SPI bus              ║${NC}"
                        echo -e "  ${YELLOW}║  After reboot, re-run this installer to continue  ║${NC}"
                        echo -e "  ${YELLOW}╚════════════════════════════════════════════════════╝${NC}"
                        echo ""
                        echo -e "  ${CYAN}Run: sudo reboot${NC}"
                        echo -e "  ${CYAN}Then: sudo bash /opt/meshforge/scripts/install_noc.sh${NC}"
                        echo ""

                        # Still create minimal config and service so re-run picks up where we left off
                        if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                            mf_write_stdin "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'REBOOT_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
REBOOT_CONFIG
                        fi
                        DAEMON_TYPE="spi-reboot-needed"
                        # Skip HAT selection and service start until after reboot
                        SPI_ENABLED=false
                    fi
                fi

                # ── Step 2: HAT selection (only if SPI is active) ──
                if $SPI_ENABLED; then
                    echo -e "  ${CYAN}Selecting SPI HAT configuration...${NC}"

                    AVAIL_DIR="$MESHTASTICD_CONFIG_DIR/available.d"
                    HAT_SELECTED=false

                    # Check if a HAT config is already in config.d/
                    EXISTING_HAT=""
                    if [[ -d "$MESHTASTICD_CONFIG_DIR/config.d" ]]; then
                        EXISTING_HAT=$(first_radio_overlay "$MESHTASTICD_CONFIG_DIR/config.d")
                    fi

                    if [[ -n "$EXISTING_HAT" ]]; then
                        HAT_NAME=$(basename "$EXISTING_HAT")
                        echo -e "  ${GREEN}✓ HAT config already active: ${HAT_NAME}${NC}"
                        HAT_SELECTED=true
                    elif [[ -d "$AVAIL_DIR" ]] && ls -1 "$AVAIL_DIR/"*.yaml &>/dev/null; then
                        # Build HAT menu from available.d/ — SPI templates only
                        declare -a HAT_OPTIONS=()
                        declare -A HAT_TAG_MAP=()
                        while IFS= read -r hat_file; do
                            # meshtasticd-driven radios: Pi HATs AND CH341 USB sticks
                            # (a detected CH341 lands here; hiding its overlays was a
                            # regression — reader pair, 2026-09-30). Skip display/ignored.
                            case "$(classify_template "$hat_file")" in spi|usb) ;; *) continue ;; esac
                            hat_base=$(basename "$hat_file" .yaml)
                            hat_desc=$(get_template_description "$hat_file")
                            # Sanitize tag: prefix if starts with '-' (whiptail flag confusion)
                            tag="$hat_base"
                            [[ "$tag" == -* ]] && tag="f:$tag"
                            HAT_TAG_MAP["$tag"]="$hat_base"
                            HAT_OPTIONS+=("$tag" "$hat_desc")
                        done < <(ls -1 "$AVAIL_DIR/"*.yaml 2>/dev/null | sort)

                        if [[ ${#HAT_OPTIONS[@]} -gt 0 ]]; then
                            HAT_COUNT=$((${#HAT_OPTIONS[@]} / 2))
                            SELECTED_HAT=""

                            if [[ "$DRY_RUN" == "true" ]]; then
                                # DRY-RUN NEVER PROMPTS — same rule as the
                                # phase-1 ownership question and ask_radio_type.
                                # A whiptail menu (or the `read` fallback below)
                                # stops an interactive preview dead, and under
                                # </dev/null the fallback silently selects
                                # nothing, so the preview walked the "no HAT
                                # selected" branch instead of the real one.
                                SELECTED_HAT="${HAT_TAG_MAP[${HAT_OPTIONS[0]}]:-${HAT_OPTIONS[0]#f:}}"
                                echo -e "  ${CYAN}[dry-run]${NC} a real run would ASK which of the ${HAT_COUNT} HAT config(s) is fitted;" >&2
                                echo -e "  ${CYAN}[dry-run]${NC} previewing the first one: ${SELECTED_HAT}" >&2
                            elif command -v whiptail &>/dev/null; then
                                MENU_H=$((HAT_COUNT + 7))
                                [[ $MENU_H -lt 12 ]] && MENU_H=12
                                [[ $MENU_H -gt 22 ]] && MENU_H=22
                                # Cap list-height to available dialog space
                                LIST_H=$((MENU_H - 8))
                                [[ $LIST_H -gt $HAT_COUNT ]] && LIST_H=$HAT_COUNT
                                [[ $LIST_H -lt 1 ]] && LIST_H=$HAT_COUNT

                                flush_terminal_input
                                SELECTED_HAT=$(whiptail --title "SPI HAT Selection" \
                                    --menu \
                                    "Which LoRa HAT is connected to this Pi?\n\nConfigs from: ${AVAIL_DIR}/" \
                                    $MENU_H 70 $LIST_H \
                                    -- \
                                    "${HAT_OPTIONS[@]}" \
                                    3>&1 1>&2 2>&3) || SELECTED_HAT=""

                                # Resolve tag back to original filename stem
                                if [[ -n "$SELECTED_HAT" ]] && [[ -n "${HAT_TAG_MAP[$SELECTED_HAT]+x}" ]]; then
                                    SELECTED_HAT="${HAT_TAG_MAP[$SELECTED_HAT]}"
                                fi
                            fi

                            # Fallback: text menu (if whiptail unavailable or failed).
                            # Excluded under --dry-run: the branch above already
                            # answered, and a blocking `read` here would stop an
                            # interactive preview (DRY-RUN NEVER PROMPTS).
                            if [[ -z "$SELECTED_HAT" && "$DRY_RUN" != "true" ]]; then
                                if command -v whiptail &>/dev/null; then
                                    echo -e "  ${YELLOW}Dialog failed or cancelled — trying text menu...${NC}" >&2
                                fi
                                echo "" >&2
                                echo -e "  ${BOLD}Select your SPI HAT:${NC}" >&2
                                i=1
                                for ((idx=0; idx<${#HAT_OPTIONS[@]}; idx+=2)); do
                                    echo "    $i) ${HAT_OPTIONS[$((idx+1))]}" >&2
                                    ((i++))
                                done
                                echo "" >&2
                                read -rp "  Select [1-${HAT_COUNT}]: " hat_choice || true
                                if [[ "$hat_choice" =~ ^[0-9]+$ ]] && [[ "$hat_choice" -ge 1 ]] && [[ "$hat_choice" -le "$HAT_COUNT" ]]; then
                                    idx=$(( (hat_choice - 1) * 2 ))
                                    sel_tag="${HAT_OPTIONS[$idx]}"
                                    SELECTED_HAT="${HAT_TAG_MAP[$sel_tag]:-${sel_tag#f:}}"
                                fi
                            fi

                            if [[ -n "$SELECTED_HAT" ]]; then
                                # Activate the selected HAT config into config.d/ — sanitized (#58)
                                if install_hat_overlay "$AVAIL_DIR/${SELECTED_HAT}.yaml" "$MESHTASTICD_CONFIG_DIR/config.d"; then
                                    echo -e "  ${GREEN}✓ HAT config installed: ${SELECTED_HAT}.yaml${NC}"
                                    HAT_SELECTED=true
                                fi
                            else
                                echo -e "  ${YELLOW}⚠ No HAT selected - meshtasticd may not start correctly${NC}"
                                echo -e "  ${YELLOW}  Fix: sudo python3 $REAL_INSTALL_DIR/scripts/sanitize_overlay.py /etc/meshtasticd/available.d/<your-hat>.yaml /etc/meshtasticd/config.d/${NC}"
                            fi
                        else
                            echo -e "  ${YELLOW}⚠ No SPI HAT templates found (all templates are USB/display)${NC}"
                            echo -e "  ${YELLOW}  Fix: sudo python3 $REAL_INSTALL_DIR/scripts/sanitize_overlay.py /etc/meshtasticd/available.d/<your-hat>.yaml /etc/meshtasticd/config.d/${NC}"
                        fi
                    else
                        echo -e "  ${YELLOW}⚠ No HAT templates found in ${AVAIL_DIR}/${NC}"
                        echo -e "  ${YELLOW}  Templates are provided by the meshtasticd package${NC}"
                        echo -e "  ${YELLOW}  Create config manually in /etc/meshtasticd/config.d/${NC}"
                    fi

                    # ── Step 3: Verify config.yaml exists (meshtasticd package provides it) ──
                    if [[ -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                        if grep -q "Webserver:" "$MESHTASTICD_CONFIG_DIR/config.yaml" 2>/dev/null; then
                            echo -e "  ${GREEN}✓ config.yaml valid (Webserver section present)${NC}"
                        else
                            echo -e "  ${YELLOW}⚠ config.yaml missing Webserver section - adding${NC}"
                            cat >> "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'ADD_WEBSERVER'

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web
ADD_WEBSERVER
                            echo -e "  ${GREEN}✓ Added Webserver section to config.yaml${NC}"
                        fi
                    else
                        echo -e "  ${CYAN}Creating fallback config.yaml...${NC}"
                        mf_write_stdin "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'SPI_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
SPI_CONFIG
                        echo -e "  ${GREEN}✓ Created config.yaml${NC}"
                    fi

                    # ── Step 4: The systemd service ──
                    if settle_meshtasticd_unit; then

                    # ── Step 5: Start meshtasticd ──
                    echo -e "  ${CYAN}Starting meshtasticd...${NC}"
                    # || true: under set -e a radio that does not start would end the
                    # whole install here, silently. Step 6 looks and says it.
                    systemctl enable meshtasticd 2>/dev/null || true
                    systemctl restart meshtasticd || true

                    # ── Step 6: Verify service is running ──
                    echo -e "  ${CYAN}Verifying meshtasticd...${NC}"
                    sleep 3  # Give it time to start

                    if systemctl is-active --quiet meshtasticd; then
                        echo -e "  ${GREEN}✓ meshtasticd is running${NC}"

                        # Check TCP port 4403
                        SPI_VERIFY_OK=false
                        for attempt in 1 2 3; do
                            if timeout 2 bash -c "echo >/dev/tcp/localhost/4403" 2>/dev/null; then
                                echo -e "  ${GREEN}✓ TCP port 4403 responding${NC}"
                                SPI_VERIFY_OK=true
                                break
                            fi
                            sleep 2
                        done

                        if ! $SPI_VERIFY_OK; then
                            echo -e "  ${YELLOW}⚠ Port 4403 not responding yet (may need more time)${NC}"
                            echo -e "  ${YELLOW}  Check: sudo journalctl -u meshtasticd -f${NC}"
                        fi

                        # Web client on port 9443 (HTTPS)
                        echo -e "  ${GREEN}✓ Web client available on port 9443${NC}"
                    else
                        echo -e "  ${RED}✗ meshtasticd failed to start${NC}"
                        echo -e "  ${YELLOW}  Check logs: sudo journalctl -u meshtasticd --no-pager -n 20${NC}"
                        if ! $HAT_SELECTED; then
                            echo -e "  ${YELLOW}  Likely cause: No HAT config in /etc/meshtasticd/config.d/${NC}"
                        fi
                    fi

                    fi
                    DAEMON_TYPE="native"
                else
                    # SPI not enabled / needs reboot - service not started
                    DAEMON_TYPE=${DAEMON_TYPE:-"spi-pending"}
                fi
            fi
            ;;

        usb)
            # A standalone USB Meshtastic node runs its own firmware.
            # meshtasticd has no serial-radio mode (no `Serial:` key), so no
            # meshtasticd, no overlay and no unit are installed for it — the
            # CLI talks to the node directly (B7 phase 2, 2026-09-30; the
            # orchestrator already treats `usb-direct` as "meshtasticd not
            # required"). An existing meshtasticd install is left untouched.
            echo -e "  ${CYAN}Installing for a USB Meshtastic node...${NC}"

            if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q "$(mf_meshtastic_spec)" paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                exit 1
            fi
            echo -e "  ${GREEN}✓ Python meshtastic CLI installed${NC}"

            USB_DEV=$(get_usb_device)
            if [[ -n "$USB_DEV" ]]; then
                echo -e "  ${GREEN}  USB device: $USB_DEV${NC}"
            fi
            echo -e "  ${CYAN}  meshtasticd is not used for a USB node (it cannot drive one).${NC}"
            echo -e "  ${CYAN}  Reach the node with: meshtastic --port ${USB_DEV:-/dev/ttyACM0} --info${NC}"
            echo -e "  ${CYAN}  A CH341 USB LoRa stick (MeshToad, MeshStick) is different: re-run${NC}"
            echo -e "  ${CYAN}  and choose the meshtasticd radio option.${NC}"
            DAEMON_TYPE="usb-direct"
            ;;

        none)
            echo -e "  ${YELLOW}⚠ No radio detected${NC}"
            echo -e "  ${YELLOW}  Installing Python meshtastic CLI tools${NC}"

            if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q "$(mf_meshtastic_spec)" paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                exit 1
            fi

            # Check if native meshtasticd is available
            if command -v meshtasticd &> /dev/null; then
                MESHTASTICD_BIN=$(command -v meshtasticd)
                echo -e "  ${GREEN}✓ Native meshtasticd available: ${MESHTASTICD_BIN}${NC}"
                echo -e "  ${YELLOW}  Configure hardware in /etc/meshtasticd/config.d/${NC}"

                settle_meshtasticd_unit || true     # it said so; the rest goes on

                DAEMON_TYPE="native"
            else
                echo -e "  ${YELLOW}  Connect USB radio or configure SPI HAT${NC}"

                # Don't overwrite a working service with a placeholder
                if systemctl show meshtasticd --property=ExecStart 2>/dev/null | grep -q meshtasticd; then
                    echo -e "  ${GREEN}✓ Existing meshtasticd service is valid — keeping it${NC}"
                    DAEMON_TYPE="native"
                else
                    mf_write_stdin /etc/systemd/system/meshtasticd.service << 'NO_RADIO_SERVICE'
[Unit]
Description=Meshtastic (No Radio Configured)
Documentation=https://meshtastic.org

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/echo "No radio detected. Connect USB radio or configure SPI HAT, then run: meshforge"

[Install]
WantedBy=multi-user.target
NO_RADIO_SERVICE

                    DAEMON_TYPE="placeholder"
                fi
            fi
            ;;
    esac

    # meshtasticd NTP-sync wait drop-in: portduino meshtasticd rates its clock
    # once at startup; before NTP sync no node's lastHeard ever advances (moc4
    # 2026-10-02). Same template update.sh deploys. Written whenever a
    # meshtasticd unit exists by now (installer-written or the apt package's).
    if [[ -f "$INSTALL_DIR/templates/systemd/meshtasticd.service.d/20-wait-for-ntp-sync.conf" ]] \
       && systemctl cat meshtasticd.service &>/dev/null; then
        mkdir -p /etc/systemd/system/meshtasticd.service.d
        # Template on STDIN (dry-run shadow reads "-i" in sed args as in-place).
        sed "s#/opt/meshforge/#${INSTALL_DIR}/#g" \
            < "$INSTALL_DIR/templates/systemd/meshtasticd.service.d/20-wait-for-ntp-sync.conf" \
            | mf_write_stdin /etc/systemd/system/meshtasticd.service.d/20-wait-for-ntp-sync.conf
    fi

    systemctl daemon-reload

    if $MESHTASTICD_UNIT_OK; then
        echo -e "  ${GREEN}✓ meshtasticd installed (${DAEMON_TYPE})${NC}"
    else
        echo -e "  ${RED}✗ meshtasticd is installed, but its service was NOT set up (reason above)${NC}" >&2
    fi
    echo -e "  ${GREEN}✓ Config directory: $MESHTASTICD_CONFIG_DIR${NC}"
else
    mf_phase "4/8" "Skipping meshtasticd..."
    echo -e "  ${YELLOW}⊘ Skipped${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Install Reticulum (RNS)
# ─────────────────────────────────────────────────────────────────
if $INSTALL_RNS; then
    mf_phase "5/8" "Installing Reticulum (RNS)..."
    # Install pipx (needed for NomadNet install via menu) — non-fatal.
    if ! command -v pipx &>/dev/null; then
        echo "  Installing pipx..."
        mf_apt_install pipx \
            || echo -e "  ${YELLOW}⚠ pipx install failed (NomadNet menu install may not work)${NC}" >&2
    fi

    # Install the MeshForge-owned RNS/LXMF forks (+ crypto pins) from the pinned
    # requirements file — the single source of truth for the fork git URLs and
    # versions (upstream Carrier Switch, Dec 2025; see requirements/rns.txt).
    if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q -r "$INSTALL_DIR/requirements/rns.txt"; then
        echo -e "  ${RED}✗ RNS/LXMF fork install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
        exit 1
    fi

    # Post-install fork-pin gate: confirm rns/lxmf match the MF-FORK-PIN in
    # requirements/rns.txt (run against system python3, where rnsd reads them).
    # A box may intentionally lag, so this WARNs rather than aborting — but it
    # records drift in the transcript instead of letting a silent fork-fetch
    # failure pass as success.
    if python3 "$INSTALL_DIR/scripts/rns_version_check.py" >/dev/null 2>&1; then
        echo -e "  ${GREEN}✓ RNS/LXMF versions match the fork pin${NC}"
    else
        echo -e "  ${YELLOW}⚠ RNS/LXMF drifted from requirements/rns.txt — check: python3 scripts/rns_version_check.py${NC}" >&2
    fi

    # Born-correct permission foundation (arch-meeting 2026-06-01): rnsd and its
    # RNS tree are owned by the non-root operator user (fleet parity), not root.
    # Ensure that user can reach serial/USB radio hardware (gateways) — systemd
    # reads group membership at service start, so no re-login is needed for rnsd.
    RNSD_USER="$(resolve_operator_user)"
    usermod -aG dialout,plugdev "$RNSD_USER" 2>/dev/null || true

    # Create /etc/reticulum directory structure
    # RNS stores data in a 'storage' subdirectory of its config directory.
    # When using system-wide config (/etc/reticulum/config), rnsd needs
    # the storage directory to exist with proper permissions.
    # Subdirectories required by RNS:
    #   ratchets/  - Identity.persist_job() key ratcheting
    #   resources/ - Reticulum.__init__() resource storage
    #   interfaces/ - Custom RNS interface plugins (operator-managed)
    echo "  Creating /etc/reticulum/ structure..."
    mkdir -p /etc/reticulum/storage/ratchets
    mkdir -p /etc/reticulum/storage/resources
    mkdir -p /etc/reticulum/interfaces
    chmod 755 /etc/reticulum
    chmod 755 /etc/reticulum/storage
    chmod 755 /etc/reticulum/storage/ratchets
    chmod 755 /etc/reticulum/storage/resources
    chmod 755 /etc/reticulum/interfaces

    # Deploy reticulum config — template if none exists, validate if it does
    if [[ ! -f /etc/reticulum/config ]]; then
        if [[ -f "$INSTALL_DIR/templates/reticulum.conf" ]]; then
            cp "$INSTALL_DIR/templates/reticulum.conf" /etc/reticulum/config
            chmod 644 /etc/reticulum/config
            echo -e "  ${GREEN}✓ RNS config deployed (share_instance=Yes)${NC}"
        else
            echo -e "  ${YELLOW}⚠ No config template found — rnsd will create default${NC}"
        fi
    else
        # Existing config — validate share_instance is enabled
        # Without this, rnsd runs but port 37428 never binds
        if grep -q '^\s*share_instance\s*=\s*[Yy]es' /etc/reticulum/config 2>/dev/null || \
           grep -q '^\s*share_instance\s*=\s*[Tt]rue' /etc/reticulum/config 2>/dev/null; then
            echo -e "  Existing config preserved (share_instance=Yes)"
        else
            echo -e "  ${YELLOW}⚠ Existing config has share_instance disabled${NC}"
            if grep -q '^\s*share_instance' /etc/reticulum/config 2>/dev/null; then
                sed -i 's/^\(\s*\)share_instance\s*=.*/\1share_instance = Yes/' /etc/reticulum/config
            elif grep -q '^\[reticulum\]' /etc/reticulum/config 2>/dev/null; then
                sed -i '/^\[reticulum\]/a\  share_instance = Yes' /etc/reticulum/config
            fi
            echo -e "  ${GREEN}✓ Fixed: share_instance = Yes${NC}"
        fi
    fi

    # rpc_key invariant (Issue #41 + rpc_key guard).
    # Every box MUST have its own unique 64-hex rpc_key. Substitute the
    # template's __RPC_KEY__ placeholder (fresh-install path) OR insert a
    # new line under [reticulum] if the config was hand-rolled without one.
    # Never overwrite an existing valid key.
    # ONE pinner (r13): the new bytes are checked against rnsd's own parser
    # before writing — no sed/grep grammar guess (that wrote a 2nd [reticulum]).
    if [[ -f /etc/reticulum/config ]]; then
        pin_rc=0
        python3 "$MF_SCRIPT_DIR/rns_rpc_key_pin.py" /etc/reticulum/config || pin_rc=$?
        case "$pin_rc" in
            0)  echo -e "  Existing rpc_key preserved" ;;
            10) echo -e "  ${GREEN}✓ Pinned unique rpc_key for this box${NC}" ;;
            *)  echo -e "  ${YELLOW}⚠ rpc_key NOT pinned (rc $pin_rc, reason above) — fix /etc/reticulum/config, then: python3 $MF_SCRIPT_DIR/rns_rpc_key_pin.py /etc/reticulum/config${NC}" ;;
        esac
    fi

    # Create systemd service (deploy from template or create inline)
    echo "  Setting up rnsd systemd service..."

    # Find rnsd binary — prefer venv (has all dependencies)
    if [[ -x "$VENV_DIR/bin/rnsd" ]]; then
        RNSD_BIN="$VENV_DIR/bin/rnsd"
    else
        RNSD_BIN=$(command -v rnsd 2>/dev/null || echo "/usr/local/bin/rnsd")
    fi

    # System-wide service running as the non-root operator user (fleet parity,
    # arch-meeting 2026-06-01), pinned to the canonical /etc/reticulum configdir
    # so it uses the born-correct, operator-owned RNS tree.
    mf_write_stdin /etc/systemd/system/rnsd.service << RNSD_SERVICE
[Unit]
Description=Reticulum Network Stack Daemon
Documentation=https://reticulum.network
After=network-online.target meshtasticd.service
Wants=network-online.target

# Stop crash-looping after 5 failures in 60 seconds
# (e.g., NomadNet holding port 37428)
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=${RNSD_USER}
Group=${RNSD_USER}
ExecStart=${RNSD_BIN} --config /etc/reticulum --service
Restart=on-failure
RestartSec=5

StandardOutput=journal
StandardError=journal
SyslogIdentifier=rnsd

[Install]
WantedBy=multi-user.target
RNSD_SERVICE

    # IPv6-DAD wait drop-in: without it AutoInterface binds a still-`tentative`
    # fe80 at boot and rnsd exits 255 (becd34cb). Same template update.sh
    # deploys, so a fresh box is born with it instead of waiting for a hand.
    if [[ -f "$INSTALL_DIR/templates/systemd/rnsd.service.d/10-wait-for-ipv6-ll.conf" ]]; then
        mkdir -p /etc/systemd/system/rnsd.service.d
        # Template on STDIN, not as an argument: the dry-run shadow reads any
        # sed whose args contain "-i" as an in-place write, and "wait-for-ipv6"
        # does — the preview would then report writing an empty file.
        sed "s#/opt/meshforge/#${INSTALL_DIR}/#g" \
            < "$INSTALL_DIR/templates/systemd/rnsd.service.d/10-wait-for-ipv6-ll.conf" \
            | mf_write_stdin /etc/systemd/system/rnsd.service.d/10-wait-for-ipv6-ll.conf
    fi

    # Also deploy user-level service template for non-root setups
    # Route through the chokepoint rather than re-deriving the same login a
    # second way. With both env vars empty the old inline form silently yielded
    # "", so `eval echo "~"` expanded to the INVOKING user's home and the tree
    # below was created — and chown'd ":" — under the wrong account. Two
    # consumers of one fact, two derivations, one of them silent (hfm #5).
    REAL_USER="$(resolve_operator_user)"
    REAL_HOME=$(eval echo "~${REAL_USER}")
    USER_SYSTEMD_DIR="${REAL_HOME}/.config/systemd/user"
    if [[ -d "$INSTALL_DIR/templates/systemd" ]]; then
        # whole chain, not the leaf: a fresh account has no ~/.config (drill 45652768967)
        uud_rc=0
        mf_mkdir_for_user "$REAL_USER" "$REAL_HOME" "$USER_SYSTEMD_DIR" || uud_rc=$?
        if [[ $uud_rc -ne 0 ]]; then
            [[ $uud_rc -eq 2 ]] && uud_why="refused: home missing, '/', or the path is not under it" || uud_why="mkdir failed (its error is above)"
            echo -e "  ${YELLOW}⚠ User service templates NOT deployed — ${uud_why} (rc $uud_rc): user='${REAL_USER}' home='${REAL_HOME}'${NC}" >&2
        else
            cp "$INSTALL_DIR/templates/systemd/rnsd-user.service" "$USER_SYSTEMD_DIR/rnsd.service" 2>/dev/null || true
            if [[ -f "$INSTALL_DIR/templates/systemd/nomadnet-user.service" ]]; then
                # One rule with update.sh + the TUI (utils.user_unit_templates): a
                # template its installer RENDERS is never copied raw (2026-10-21).
                # A plan that cannot run copies nothing.
                uut_rc=0
                uut_plan="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$INSTALL_DIR/src" timeout 30 python3 -m utils.user_unit_templates plan \
                        "$INSTALL_DIR/templates/systemd" "$USER_SYSTEMD_DIR" 2>&1)" || uut_rc=$?
                uut_copy="$(printf '%s\n' "$uut_plan" | awk -F'\t' '$1=="copy" && $3=="nomadnet.service" {print "yes"; exit}')"
                uut_why="$(printf '%s\n' "$uut_plan" | awk -F'\t' '$1=="skip" && $2=="nomadnet.service" {print $4; exit}')"
                if [[ $uut_rc -ne 0 ]]; then
                    echo -e "  ${YELLOW}⚠ nomadnet.service: not copied — user-unit plan failed (rc=$uut_rc): ${uut_plan:0:160}${NC}"
                elif [[ "$uut_copy" == "yes" ]]; then
                    cp "$INSTALL_DIR/templates/systemd/nomadnet-user.service" "$USER_SYSTEMD_DIR/nomadnet.service" 2>/dev/null || true
                else
                    echo -e "  ${YELLOW}↷ nomadnet.service: not copied — ${uut_why:-no copy step in the plan}${NC}"
                fi
            fi
            chown -R "${REAL_USER}:" "$USER_SYSTEMD_DIR" 2>/dev/null || true
            echo -e "  ${GREEN}✓ User service templates deployed to ${USER_SYSTEMD_DIR}${NC}"
        fi
    fi

    # Born-correct permission foundation: the canonical RNS tree
    # (configdir root:${RNSD_USER} 1775, logfile + storage operator-owned) and the
    # app data-roots, applied via the SSOT — the SAME path the converge/repair flow
    # uses. The installer no longer leans on the TUI _fix_rnsd_user step for this.
    # DRY-RUN gate: this is a CHILD PROCESS, and the shadow list lives in this
    # shell's function table — a child python3 does not inherit it. `apply`
    # chowns/chmods the real RNS tree. Since 2026-09-09 the sandbox is
    # populated from the checkout, so this line is now REACHABLE under
    # --dry-run; before that the file did not exist and it silently no-opped.
    if [[ "$DRY_RUN" == "true" ]]; then
        mf_dry_note "python3 scripts/fleet_foundation.py apply --user $RNSD_USER"
    else
        python3 "$INSTALL_DIR/scripts/fleet_foundation.py" apply --user "$RNSD_USER" 2>/dev/null \
            || echo -e "  ${YELLOW}⚠ foundation apply skipped — run: sudo python3 scripts/fleet_foundation.py apply${NC}"
    fi

    systemctl daemon-reload
    systemctl enable rnsd 2>/dev/null || true
    systemctl start rnsd 2>/dev/null || true
    # Confirm rnsd actually came up instead of echoing "started" unconditionally
    # (the rnsd gap — meshtasticd/map already verify is-active). A wedged rnsd
    # here is the common Issue-#24 / missing-meshtastic case; surface it loudly.
    sleep 2
    if mf_systemctl_confirm rnsd; then
        echo -e "  ${GREEN}✓ rnsd (User=${RNSD_USER}) enabled and active${NC}"
    else
        echo -e "  ${YELLOW}⚠ rnsd enabled but NOT active — see the journalctl hint above.${NC}" >&2
        echo -e "  ${YELLOW}  Common cause: meshtastic not importable by root (Issue #24).${NC}" >&2
    fi

    echo -e "  ${GREEN}✓ Reticulum installed${NC}"
else
    mf_phase "5/8" "Skipping Reticulum..."
    echo -e "  ${YELLOW}⊘ Skipped${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# MeshForge source was synced in [3/8]; re-anchor the working
# directory for the relative paths below in case a prior step moved.
# ─────────────────────────────────────────────────────────────────
cd "$INSTALL_DIR"

# ─────────────────────────────────────────────────────────────────
# Python dependencies
# ─────────────────────────────────────────────────────────────────
mf_phase "6/8" "Installing Python dependencies..."
# Use virtual environment
if [[ ! -d "$VENV_DIR" ]]; then
    # `python3 -m venv` is not in the shadow list (shadowing `python3` itself
    # would break every read the script makes through it), so every dry-run
    # BUILT a real ~19 MB venv inside the mktemp sandbox — on the fleet's
    # tmpfs /tmp that is unreclaimable RAM, once per preview and once per
    # test-suite run. Route it through a note instead. Second reason: on a box
    # without python3-venv, phase 2's apt install was only PREVIEWED, so the
    # real `venv` call failed and the dry-run aborted at [6/8] blaming the box.
    if [[ "$DRY_RUN" == "true" ]]; then
        mf_dry_note "python3 -m venv $VENV_DIR --system-site-packages"
    else
        python3 -m venv "$VENV_DIR" --system-site-packages
    fi
fi

VENV_PY="$VENV_DIR/bin/python"
mf_ensure_pip "$VENV_PY" || { echo -e "  ${RED}✗ pip unavailable in venv${NC}" >&2; exit 1; }
if ! mf_pip_install "$VENV_PY" -q --timeout 60 --upgrade pip; then
    echo -e "  ${RED}✗ venv pip self-upgrade failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi
if ! mf_pip_install "$VENV_PY" -q --timeout 60 -r requirements.txt; then
    echo -e "  ${RED}✗ Python dependency install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi
if mf_verify_import "$VENV_PY" rich; then
    echo -e "  ${GREEN}✓ Python dependencies installed${NC}"
else
    echo -e "  ${RED}✗ deps installed but 'rich' not importable in venv${NC}" >&2
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# Create NOC configuration
# ─────────────────────────────────────────────────────────────────
mf_phase "7/8" "Configuring NOC mode..."
# Determine mode based on what we installed
NOC_MODE="local"
if ! $INSTALL_MESHTASTICD; then
    NOC_MODE="client"
fi

# Set defaults if not set earlier
DAEMON_TYPE=${DAEMON_TYPE:-"python"}
RADIO_TYPE=${RADIO_TYPE:-"unknown"}
USB_DEV=${USB_DEV:-$(get_usb_device)}

# Create config directory
CONFIG_DIR="/etc/meshforge"
mkdir -p "$CONFIG_DIR"

# Create comprehensive NOC config
mf_write_stdin "$CONFIG_DIR/noc.yaml" << NOC_CONFIG
# MeshForge NOC Configuration
# Generated by install_noc.sh on $(date)
# Architecture: $ARCH

noc:
  mode: "$NOC_MODE"  # local | client | remote-only
  version: "1.0.0"

  # Radio configuration
  radio:
    type: "$RADIO_TYPE"        # spi | usb | none
    daemon: "$DAEMON_TYPE"     # native | python
    device: "$USB_DEV"         # USB device path (if applicable)
    config_dir: "$MESHTASTICD_CONFIG_DIR"

  # Service management
  services:
    meshtasticd:
      managed: $INSTALL_MESHTASTICD
      auto_start: $INSTALL_MESHTASTICD
      daemon_type: "$DAEMON_TYPE"
      port: 4403

    rnsd:
      managed: $INSTALL_RNS
      auto_start: $INSTALL_RNS

  # Startup behavior
  startup:
    auto_start_services: true
    health_check_interval: 30
    restart_on_failure: true
    max_restart_attempts: 3

  # Paths
  paths:
    install_dir: "$INSTALL_DIR"
    venv_dir: "$VENV_DIR"
    meshtasticd_config: "$MESHTASTICD_CONFIG_DIR"
    meshforge_config: "$CONFIG_DIR"
NOC_CONFIG

echo -e "  ${GREEN}✓ NOC mode: $NOC_MODE${NC}"
echo -e "  ${GREEN}✓ Radio type: $RADIO_TYPE${NC}"
echo -e "  ${GREEN}✓ Daemon type: $DAEMON_TYPE${NC}"

# ─────────────────────────────────────────────────────────────────
# Create system commands and services
# ─────────────────────────────────────────────────────────────────
mf_phase "8/8" "Creating system integration..."
# Main command
# SYMLINK, not a generated copy: this heredoc froze the installed command at
# install time, and its privileged `venv/bin/python` wrote root-owned
# __pycache__ into the repo on every run (the cause of the fleet chown
# sweeps). scripts/meshforge-launcher.sh now owns this logic — venv
# selection, PYTHONPYCACHEPREFIX and all — and a symlink tracks it.
# ⚠️ Never restore a heredoc here: `cat >`/`mf_write_stdin` FOLLOW a symlink
# and would write through into the repo script.
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge

# The five other commands — SYMLINKS to the launcher, dispatched on basename
# (2026-09-20). They were heredocs here until then: frozen at install time,
# and the -noc one ran a privileged venv python with no pycache prefix.
# ⚠️ Never restore a heredoc: `cat >`/mf_write_stdin FOLLOW a symlink and
# would write through into the repo script. TestPrivilegedPycachePrefix pins
# all six lines. `meshforge-map` is the map SERVER control (port 5000), which the
# launcher routes to `mapserver`, not to its coverage-map `map` subcommand.
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge-noc
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge-lora
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge-status
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge-web
ln -sfn /opt/meshforge/scripts/meshforge-launcher.sh /usr/local/bin/meshforge-map

# Install MeshForge Map Server systemd service
# Map server runs as the operator (not root) so it reads/writes
# ~/.config/meshforge/map_settings.json + ~/.local/share/meshforge/node_history.db
# — same paths the TUI (sudo, $SUDO_USER) uses, eliminating drift.
MESHFORGE_MAP_USER="$(resolve_operator_user)"
if [[ "$MAP_VERDICT" == keep-off:*absent ]]; then
    echo -e "  ${CYAN}role: no map server on this box${NC}"
elif [[ -f "$INSTALL_DIR/scripts/meshforge-map.service" ]]; then
    sed "s/__MESHFORGE_USER__/${MESHFORGE_MAP_USER}/g" \
        "$INSTALL_DIR/scripts/meshforge-map.service" \
        | mf_write_stdin /etc/systemd/system/meshforge-map.service
    echo -e "  ${GREEN}✓ meshforge-map.service installed (User=${MESHFORGE_MAP_USER})${NC}"
else
    # Inline service definition (fallback) — heredoc unquoted so $MESHFORGE_MAP_USER expands
    mf_write_stdin /etc/systemd/system/meshforge-map.service << MAP_SERVICE
[Unit]
Description=MeshForge Map Server - NOC Web Interface
Documentation=https://github.com/Nursedude/meshforge
After=network.target meshtasticd.service
Wants=meshtasticd.service

[Service]
Type=simple
User=${MESHFORGE_MAP_USER}
WorkingDirectory=/opt/meshforge/src
RuntimeDirectory=meshforge
RuntimeDirectoryPreserve=yes
ExecStart=/bin/bash -c 'if [ -x /opt/meshforge/venv/bin/python ]; then exec /opt/meshforge/venv/bin/python -m utils.map_data_service --daemon --host 0.0.0.0 --port 5000; else exec python3 -m utils.map_data_service --daemon --host 0.0.0.0 --port 5000; fi'
ExecStop=/bin/kill -TERM \$MAINPID
TimeoutStopSec=10
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
StandardOutput=journal
StandardError=journal
SyslogIdentifier=meshforge-map

[Install]
WantedBy=multi-user.target
MAP_SERVICE
    echo -e "  ${GREEN}✓ meshforge-map.service created (User=${MESHFORGE_MAP_USER})${NC}"
fi

# Update systemd service to use orchestrator
# Start order: meshtasticd -> rnsd -> meshforge
mf_write_stdin /etc/systemd/system/meshforge.service << 'MESHFORGE_SERVICE'
[Unit]
Description=MeshForge Mesh Network Operations Center
Documentation=https://github.com/Nursedude/meshforge
After=network.target meshtasticd.service rnsd.service
Wants=meshtasticd.service rnsd.service

[Service]
Type=simple
User=root
WorkingDirectory=/opt/meshforge/src
# Orchestrator manages meshtasticd and rnsd (graceful: stay up even if services missing)
ExecStart=/opt/meshforge/venv/bin/python -m core.orchestrator --start --monitor --graceful
ExecStop=/opt/meshforge/venv/bin/python -m core.orchestrator --stop
Restart=on-failure
RestartSec=10

Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
MESHFORGE_SERVICE

# The watchdog: the same file provision_role.py --apply writes.
if $WANT_WATCHDOG; then
    mf_write_stdin /etc/systemd/system/meshforge-watchdog.service \
        < "$MF_SCRIPT_DIR/../templates/systemd/meshforge-watchdog.service"
fi

systemctl daemon-reload

if $WANT_WATCHDOG; then
    if systemctl enable --now meshforge-watchdog.service; then
        echo -e "  ${GREEN}✓ watchdog installed and started (this box's role asks for it)${NC}"
    else
        echo -e "  ${YELLOW}⚠ the watchdog did not start (check: journalctl -u meshforge-watchdog)${NC}"
    fi
fi

echo -e "  ${GREEN}✓ System integration complete${NC}"

# ─────────────────────────────────────────────────────────────────
# Enroll the mini-dudeai USER units (the local rule-loop watcher).
# These run on the operator's user bus (systemctl --user), NOT as system
# units, so they need explicit copy + daemon-reload + enable on the user bus.
# Idempotent: copy is overwrite-safe, enable --now is a no-op if already on.
# The daemon needs ~/.config/meshforge/mini_dudeai.env (operator-specific
# ntfy topic, MF014) before it can pass the preset's MINI_DUDEAI_NTFY_TOPIC
# guard; until that exists the unit Restart=on-failure-loops harmlessly and
# the operator wires the env file post-install.
# ─────────────────────────────────────────────────────────────────
MINI_USER="$(resolve_operator_user)"
MINI_HOME="$(getent passwd "$MINI_USER" | cut -d: -f6)"
MINI_UID="$(id -u "$MINI_USER" 2>/dev/null || echo "")"
MINI_USER_SYSTEMD_DIR="${MINI_HOME}/.config/systemd/user"

# User-scope systemctl bridged from this sudo/root context (Issue #45
# incantation; same shape as install_nomadnet.sh / update.sh).
mini_user_systemctl() {
    if [[ "$(id -un)" == "${MINI_USER}" ]]; then
        systemctl --user "$@"
    elif [[ -n "${MINI_UID}" ]]; then
        sudo -u "${MINI_USER}" -H \
            env "XDG_RUNTIME_DIR=/run/user/${MINI_UID}" \
                "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${MINI_UID}/bus" \
            systemctl --user "$@"
    else
        return 1
    fi
}

MINI_TMPL_DIR="$INSTALL_DIR/templates/systemd"
if [[ -f "$MINI_TMPL_DIR/meshforge-mini-dudeai.service" ]]; then
    mud_rc=0
    mf_mkdir_for_user "$MINI_USER" "$MINI_HOME" "$MINI_USER_SYSTEMD_DIR" || mud_rc=$?
    if [[ $mud_rc -ne 0 ]]; then
        [[ $mud_rc -eq 2 ]] && mud_why="refused: home empty (not in passwd), missing, or '/'" || mud_why="mkdir failed (its error is above)"
        echo -e "  ${YELLOW}⚠ mini-dudeai NOT enrolled — ${mud_why} (rc $mud_rc): user='${MINI_USER}' home='${MINI_HOME}'${NC}" >&2
    else
        for mini_unit in meshforge-mini-dudeai.service \
                         meshforge-mini-dudeai-dream.service \
                         meshforge-mini-dudeai-dream.timer; do
            if [[ -f "$MINI_TMPL_DIR/$mini_unit" ]]; then
                cp "$MINI_TMPL_DIR/$mini_unit" "$MINI_USER_SYSTEMD_DIR/$mini_unit" 2>/dev/null || true
            fi
        done
        chown -R "${MINI_USER}:" "$MINI_USER_SYSTEMD_DIR" 2>/dev/null || true

        # Lingering keeps the user bus + units alive without an active login —
        # required for a 24/7 watcher on a headless box.
        loginctl enable-linger "$MINI_USER" 2>/dev/null || true

        if mini_user_systemctl daemon-reload 2>/dev/null; then
            # Enable+start the daemon and the nightly dream timer (the dream
            # .service is pulled by its timer — enable the timer, not the service).
            mini_user_systemctl enable --now meshforge-mini-dudeai.service 2>/dev/null || true
            mini_user_systemctl enable --now meshforge-mini-dudeai-dream.timer 2>/dev/null || true
            echo -e "  ${GREEN}✓ mini-dudeai user units enrolled (service + nightly dream timer)${NC}"
        else
            echo -e "  ${YELLOW}⚠ mini-dudeai units copied but the user bus was unreachable.${NC}"
            echo -e "  ${YELLOW}  As ${MINI_USER}: systemctl --user daemon-reload && systemctl --user enable --now meshforge-mini-dudeai.service meshforge-mini-dudeai-dream.timer${NC}"
        fi
        echo -e "  ${YELLOW}  mini-dudeai needs ${MINI_HOME}/.config/meshforge/mini_dudeai.env (ntfy topic, MF014).${NC}"
    fi
fi

# Radio hardware already detected and configured above (ask_radio_type + SPI/USB setup)

# ─────────────────────────────────────────────────────────────────
# Summary
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║         MeshForge NOC Installation Complete!              ║${NC}"
echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "${CYAN}Installed Components:${NC}"
if $INSTALL_MESHTASTICD; then
    case "$DAEMON_TYPE" in
        native)
            echo -e "  ${GREEN}✓${NC} meshtasticd (native SPI - running)"
            ;;
        native-usb)
            echo -e "  ${GREEN}✓${NC} meshtasticd (native USB serial - running)"
            ;;
        spi-reboot-needed)
            echo -e "  ${YELLOW}⚠${NC} meshtasticd installed (SPI enabled - REBOOT REQUIRED)"
            ;;
        spi-pending)
            echo -e "  ${YELLOW}⚠${NC} meshtasticd not available (native build required for SPI)"
            ;;
        usb-direct)
            echo -e "  ${GREEN}✓${NC} meshtastic CLI (USB radio - no daemon needed)"
            ;;
        placeholder)
            echo -e "  ${YELLOW}⚠${NC} meshtastic CLI (no radio configured yet)"
            ;;
        *)
            echo -e "  ${GREEN}✓${NC} meshtastic (Python CLI)"
            ;;
    esac
fi
if $INSTALL_RNS; then
    echo -e "  ${GREEN}✓${NC} Reticulum (RNS)"
fi
echo -e "  ${GREEN}✓${NC} MeshForge NOC"
if [[ "$MAP_VERDICT" == arm:* ]]; then
    echo -e "  ${GREEN}✓${NC} MeshForge Map Server (port 5000)"
fi
echo ""
echo -e "${CYAN}Configuration:${NC}"
echo -e "  NOC Mode:    ${BOLD}$NOC_MODE${NC}"
echo -e "  Radio Type:  ${BOLD}$RADIO_TYPE${NC}"
echo -e "  Daemon:      ${BOLD}$DAEMON_TYPE${NC}"
if [[ -n "$USB_DEV" ]]; then
    echo -e "  USB Device:  ${BOLD}$USB_DEV${NC}"
fi
echo ""
echo -e "${CYAN}Config Files:${NC}"
echo "  /etc/meshforge/noc.yaml           - MeshForge NOC config"
echo "  /etc/meshtasticd/config.yaml      - Meshtasticd config"
echo "  /etc/meshtasticd/available.d/     - Radio templates"
echo "  /etc/meshtasticd/config.d/        - Active configs"
echo ""
echo -e "${CYAN}Commands:${NC}"
echo -e "  ${GREEN}meshforge-status${NC}             - Quick system status (no sudo needed)"
echo -e "  ${GREEN}meshforge-web${NC}                - Open radio web client (config)"
echo -e "  ${GREEN}meshforge-map url${NC}            - Show NOC map URL (port 5000)"
echo -e "  ${GREEN}meshforge-map status${NC}         - Check map server status"
echo -e "  ${GREEN}meshforge${NC}                    - Launch interface wizard"
echo -e "  ${GREEN}meshforge-noc --start${NC}        - Start NOC services"
echo -e "  ${GREEN}meshforge-noc --status${NC}       - Check service status"
echo -e "  ${GREEN}meshforge-noc --stop${NC}         - Stop NOC services"
echo ""
echo -e "${CYAN}Systemd Services:${NC}"
echo -e "  ${GREEN}sudo systemctl enable meshforge${NC}       - Enable NOC on boot"
if [[ "$MAP_VERDICT" == arm:* ]]; then
    echo -e "  ${GREEN}sudo systemctl enable meshforge-map${NC}   - Enable Map Server on boot"
    echo -e "  ${GREEN}sudo systemctl start meshforge-map${NC}    - Start Map Server now"
fi
echo -e "  ${GREEN}sudo systemctl status meshtasticd${NC}     - Check meshtasticd"
echo ""

# ─────────────────────────────────────────────────────────────────
# SPI Reboot Gate: If SPI was just enabled, stop here cleanly
# ─────────────────────────────────────────────────────────────────
if [[ "$DAEMON_TYPE" == "spi-reboot-needed" ]]; then
    echo ""
    echo -e "${YELLOW}╔═══════════════════════════════════════════════════════════╗${NC}"
    echo -e "${YELLOW}║  NEXT STEPS                                               ║${NC}"
    echo -e "${YELLOW}╠═══════════════════════════════════════════════════════════╣${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  1. Reboot now:                                           ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}sudo reboot now${NC}${YELLOW}                                       ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  2. When back, complete SPI setup:                        ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}cd /opt/meshforge${NC}${YELLOW}                                     ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}sudo bash scripts/install_noc.sh${NC}${YELLOW}                      ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  The second run will:                                     ║${NC}"
    echo -e "${YELLOW}║    • Detect SPI bus is active                             ║${NC}"
    echo -e "${YELLOW}║    • Present HAT selection menu                           ║${NC}"
    echo -e "${YELLOW}║    • Start meshtasticd                                    ║${NC}"
    echo -e "${YELLOW}║    • Verify everything works                              ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}╚═══════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "${CYAN}Software installed: meshtasticd, RNS, MeshForge${NC}"
    echo -e "${CYAN}SPI enabled in boot config - reboot activates the bus${NC}"
    echo ""
    exit 0
fi

# ─────────────────────────────────────────────────────────────────
# Post-Install Verification (CRITICAL - Issue #23)
# See: .claude/foundations/install_reliability_triage.md
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}╔═══════════════════════════════════════════════════════════╗${NC}"
echo -e "${CYAN}║           Verifying Installation...                       ║${NC}"
echo -e "${CYAN}╚═══════════════════════════════════════════════════════════╝${NC}"
echo ""

VERIFY_SCRIPT="$INSTALL_DIR/scripts/verify_post_install.sh"
if [[ "$DRY_RUN" == "true" ]]; then
    # A preview installed NOTHING, so running the post-install verifier here
    # would grade a system this run never touched and print its verdict —
    # "Installation has warnings" — as if it were about the install being
    # previewed. A check that is right about the wrong quantity is worse than
    # no check. (It is also a child process, outside the shadow list.)
    echo -e "  ${CYAN}[dry-run]${NC} a real run verifies the install here:"
    echo -e "  ${CYAN}[dry-run]${NC}   bash $VERIFY_SCRIPT"
    echo -e "  ${CYAN}[dry-run]${NC} not run — nothing was installed to verify."
elif [[ -x "$VERIFY_SCRIPT" ]]; then
    if bash "$VERIFY_SCRIPT"; then
        echo ""
        echo -e "${GREEN}✓ Installation verified successfully${NC}"
    else
        VERIFY_EXIT=$?
        echo ""
        if [[ $VERIFY_EXIT -eq 1 ]]; then
            echo -e "${RED}╔═══════════════════════════════════════════════════════════╗${NC}"
            echo -e "${RED}║  WARNING: Installation has critical issues                ║${NC}"
            echo -e "${RED}╚═══════════════════════════════════════════════════════════╝${NC}"
            echo ""
            echo -e "${YELLOW}Review the failures above and fix before proceeding.${NC}"
            echo -e "${YELLOW}Re-run verification: sudo bash $VERIFY_SCRIPT${NC}"
        else
            echo -e "${YELLOW}⚠ Installation has warnings - review above${NC}"
        fi
    fi
else
    echo -e "${YELLOW}⚠ Verification script not found: $VERIFY_SCRIPT${NC}"
    echo -e "${YELLOW}  Skipping verification${NC}"
fi

# Enable and start MeshForge Map Server (NOC web UI), unless the role says no
echo ""
if [[ "$MAP_VERDICT" == arm:* ]]; then
    echo -e "${CYAN}Enabling MeshForge Map Server...${NC}"
    systemctl daemon-reload
    systemctl enable meshforge-map 2>/dev/null || true
    systemctl start meshforge-map 2>/dev/null || true
    sleep 2
fi
if [[ "$MAP_VERDICT" != arm:* ]]; then
    echo -e "  ${CYAN}role: the map server was not started (${MAP_VERDICT#keep-off:})${NC}"
    # never stopped here: an installer that stops services surprises someone
    if systemctl is-active --quiet meshforge-map; then
        echo -e "  ${YELLOW}⚠ but it is running. To follow the role: sudo python3 $REAL_INSTALL_DIR/scripts/provision_role.py --apply${NC}"
    fi
elif systemctl is-active --quiet meshforge-map; then
    LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")
    echo -e "  ${GREEN}✓ Map Server running: http://${LOCAL_IP}:5000/${NC}"
else
    echo -e "  ${YELLOW}⚠ Map Server not running (check: journalctl -u meshforge-map)${NC}"
fi

# Offer to start services (only if services can actually run).
# DRY-RUN never prompts and never starts anything: an interactive question is
# not a preview, and `read < /dev/tty` fails outright in a non-interactive
# context, which aborted the 2026-09-09 dry-run one line from the end.
if [[ "$DRY_RUN" == "true" ]]; then
    echo ""
    echo -e "  ${CYAN}[dry-run]${NC} a real run would offer to start the NOC here"
    echo -e "  ${CYAN}[dry-run]${NC} would run: /usr/local/bin/meshforge-noc --start"
elif [[ "$DAEMON_TYPE" != "spi-pending" && "$DAEMON_TYPE" != "placeholder" ]] && mf_have_tty; then
    echo ""
    echo -e "${CYAN}Would you like to start MeshForge NOC now? [Y/n]${NC}"
    read -r response < /dev/tty
    if [[ ! "$response" =~ ^([nN][oO]|[nN])$ ]]; then
        echo ""
        echo -e "${GREEN}Starting MeshForge NOC...${NC}"
        /usr/local/bin/meshforge-noc --start
        echo ""
        echo -e "${GREEN}NOC is running. Launch interface with: meshforge${NC}"
    fi
fi

# Show web client URL if meshtasticd is running (the primary config interface)
if [[ "$DAEMON_TYPE" == "native" || "$DAEMON_TYPE" == "native-usb" ]]; then
    LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")
    if timeout 2 bash -c "echo >/dev/tcp/${LOCAL_IP}/9443" 2>/dev/null; then
        echo ""
        echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
        echo -e "${GREEN}║  Meshtastic Web Client Ready                              ║${NC}"
        echo -e "${GREEN}╠═══════════════════════════════════════════════════════════╣${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  ${NC}${BOLD}https://${LOCAL_IP}:9443${NC}${GREEN}                               ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  Configure your radio:                                    ║${NC}"
        echo -e "${GREEN}║    Config → LoRa     (Region, Preset, TX Power)           ║${NC}"
        echo -e "${GREEN}║    Config → Channels (PSK, channel names)                 ║${NC}"
        echo -e "${GREEN}║    Config → Device   (Node name, position)                ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  Also: ${NC}${BOLD}meshforge-web${NC}${GREEN}  (shows this URL anytime)            ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
    fi
fi

echo ""
echo -e "${CYAN}Documentation:${NC} https://github.com/Nursedude/meshforge"
echo -e "${CYAN}Made with aloha for the mesh community${NC}"
echo ""

# NOTE: no explicit mf_dry_run_summary call here. The unified EXIT trap
# (mf_on_exit) prints it on a clean exit. Calling it here TOO printed the
# summary twice — caught by the drill on 2026-09-09, not by reading.
#
# This flag is the trap's ONLY evidence that the script reached its end, and it
# is why "DRY RUN COMPLETE" is a claim about coverage rather than about exit
# status. Set it here and nowhere else: any earlier `exit 0` (the ownership
# prompt's `q`, the SPI reboot gate) must NOT be able to claim a complete
# preview.
MF_REACHED_END=1
