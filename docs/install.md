# Installing MeshForge

Hardware, install, first run, and upgrades. The short version lives in the [README](../README.md); this is the full path.

## Quick Start

> **Already running MeshForge?** See [Upgrading](#upgrading-meshforge) for upgrade paths.

### Hardware

MeshForge runs on a **Raspberry Pi 4 or Pi 5** (64-bit / `aarch64`). Our own
fleet, read 2026-11-13: seven Pi 4, two Pi 5, one Pi 3B (1 GB, a gateway) and one
Pi Zero 2 W.

**Smaller boards:** the Pi 3B runs a gateway in our fleet but has not been
installed from scratch. The Pi Zero 2 W runs `meshtasticd`, the meshing-around
bot and MeshForge's small watcher daemon, **not** the NOC — there is no lightweight or radio-free MeshForge
install yet, so do not plan on a Zero. If you do try a small board:

- **Keep the memory-saving defaults on.** The node directory uses a bounding-box
  filter plus a node-count cap, and the large API responses (`/api/nodes/directory`,
  `/api/nodes/geojson`, `/api/network/topology`) are byte-cached. Together these keep
  RAM and the on-disk DB small — on one box the node DB dropped from multiple GB to
  single-digit MB once the bbox filter and cap were set. Don't disable them on a
  constrained board.
- **Expect some swap** under the map service on a large mesh; a high-endurance SD card
  (or a USB SSD) helps latency and reduces card wear.

### Fresh Install

```bash
# Clone INTO /opt/meshforge: the installer installs and runs from there, so a
# checkout anywhere else is not the code that gets installed.
sudo git clone https://github.com/Nursedude/meshforge.git /opt/meshforge
cd /opt/meshforge
sudo bash scripts/install_noc.sh    # Full NOC stack install
```

The installer auto-detects your radio hardware (SPI HAT or USB), installs
meshtasticd + Reticulum, and sets up systemd services. It will prompt you
to select your HAT if SPI is detected.

**Installer options:**
```bash
sudo bash scripts/install_noc.sh --skip-meshtasticd   # Don't install meshtasticd
sudo bash scripts/install_noc.sh --skip-rns            # Don't install Reticulum
sudo bash scripts/install_noc.sh --client-only         # No radio daemon, no Reticulum (the map still runs)
sudo bash scripts/install_noc.sh --role full-gateway   # Services by role, see below
sudo bash scripts/install_noc.sh --force-native        # Force SPI mode
sudo bash scripts/install_noc.sh --force-python        # Force USB mode
```

**A box with a role.** `--role NAME` says what the box is for. The installer
saves it in `~/.config/meshforge/deployment.json` and installs only the services
that role lists in `docs/fleet_roles.yaml`: `full-gateway`, for example, gets the
map, mosquitto, both daemons and the watchdog; `field-node` gets the radio daemon
and little else. Run the installer again later without `--role` and it reads the
saved one. It never stops a service that already runs; to make a box match its
role: `sudo python3 scripts/provision_role.py --apply`.

Without a role you get everything except the watchdog, a root service that checks
the others and restarts nothing by itself. See what any choice does, with nothing
changed: `bash scripts/install_noc.sh --role NAME --dry-run` (no sudo).

### MeshAnchor (MeshCore-Primary Sister App)

**[MeshAnchor](https://github.com/Nursedude/meshanchor)** is the sister project
where MeshCore is the primary radio and Meshtastic is an optional gateway — the
mirror image of MeshForge's architecture.

```
MeshForge (this repo)          MeshAnchor (live)
  Primary: Meshtastic            Primary: MeshCore
  Gateway to: MeshCore/RNS       Gateway to: Meshtastic/RNS
```

MeshAnchor was extracted from MeshForge main on 2026-04-01. Both share the same
TUI framework, gateway bridge, and RF tools. They differ in which radio is "home."

```bash
sudo git clone https://github.com/Nursedude/meshanchor.git /opt/meshanchor
cd /opt/meshanchor
sudo bash scripts/install_noc.sh
scripts/meshanchor-launcher.sh
```

### Deployment Profiles

MeshForge supports 6 deployment profiles. Install only the dependencies you need:

| Profile | Services Needed | Install | Use Case |
|---------|----------------|---------|----------|
| `radio_maps` | meshtasticd | `pip install -r requirements/core.txt -r requirements/maps.txt` | Radio config + coverage maps |
| `monitor` | (none) | `pip install -r requirements/core.txt -r requirements/mqtt.txt` | MQTT packet analysis |
| `meshcore` | (none) | `pip install -r requirements/core.txt` + meshcore | MeshCore companion radio |
| `gateway` | meshtasticd, rnsd | `pip install -r requirements/core.txt -r requirements/rns.txt -r requirements/mqtt.txt` | Meshtastic <> RNS bridge |
| `field` | meshtasticd, rnsd | `pip install -r requirements/core.txt -r requirements/rns.txt -r requirements/maps.txt` | Off-grid EMCOMM kit: Meshtastic + RNS + tactical, no broker |
| `full` | meshtasticd, rnsd, mosquitto | `pip install -r requirements.txt` | Everything |

```bash
# Select profile at launch
python3 src/launcher.py --profile gateway

# Auto-detect (default): scans running services and installed packages
python3 src/launcher.py

# Profile is saved to ~/.config/meshforge/deployment.json
```

### Already Have meshtasticd?

```bash
scripts/meshforge-launcher.sh
```

### RF Tools Only (no sudo, no radio)

```bash
python3 src/standalone.py
```

### Upgrade / Reinstall

Already running MeshForge? Both ways keep your radio settings, identities and
MeshForge settings. Each was tested from v0.7.0-beta on fresh Debian 12 and 13
boxes with a simulated radio: a message crossed to NomadNet before and after.

**Option 1: update in place**

```bash
cd /opt/meshforge && sudo bash scripts/update.sh
```

From v0.7.0-beta, run it **once more**. The old updater finishes on its old
text, so some changes only come with the second run.

**Option 2: clean reinstall** (removes the code, installs it fresh, restores your configs)

```bash
if dpkg -l | grep '^.[HUF]'; then echo "STOP: see 'If something is wrong' below"; else sudo bash /opt/meshforge/scripts/reinstall.sh; fi
```

The check matters: v0.7.0-beta's script does not look for half-installed
packages itself. It would remove MeshForge and then fail.

Releases older than v0.7.0-beta: neither way was tested.

Then, for both:

```bash
# Restart MeshForge's services, then close MeshForge and open it again.
# (If you run the `meshforge` service itself, reboot instead.)
sudo systemctl try-restart 'meshforge-*.service'

# ONLY on a gateway that delivers to NomadNet: turn off a NomadNet default that
# makes every message slow. It makes a backup and says what it means.
cd /opt/meshforge && python3 scripts/nomadnet_stamp_cost.py --home "$HOME"
systemctl --user restart nomadnet
```

If the last command says the unit is not found, you start NomadNet by hand:
close it and start it again. A gateway that was stopped at that moment may stay
slow until NomadNet announces itself again (up to 6 hours).

In the app, open **System > Security Check**: updating does not close every old
gap by itself.

**If something is wrong**

- *A package is not fully installed* (the check printed one, or `apt` or
  `reinstall.sh` says so):
  `sudo dpkg --force-confdef --force-confold --configure -a`
- *"Permission denied" in `~/.config/meshforge`* (an old installer fault on a
  new user account): `sudo chown -R "$(id -un):" ~/.config`
- *"meshtastic: command not found":* in the app, Configuration > Software
  Updates > Update Meshtastic CLI.

**Upgrading from pre-v0.5.4?** The gateway now uses MQTT instead of TCP.
**Upgrading from v0.5.4?** The old in-app MeshChat handler was removed (upstream unmaintained), and
the MeshChatX TUI handler followed it on 2026-09-06. **NomadNet is the supported LXMF client.** A
browser client is still available installer-only — `scripts/install_meshchatx.sh`, see
**[docs/MESHCHATX_IN_MESHFORGE.md](MESHCHATX_IN_MESHFORGE.md)** — with no TUI surface.
Install mosquitto (`sudo apt install mosquitto`) and configure via
`TUI → Mesh Networks → Gateway Bridge → MQTT Bridge Settings → Run MQTT Setup Guide`.

After any upgrade, verify:
```bash
sudo bash scripts/verify_post_install.sh
```

### TUI Menu Structure

The TUI uses a raspi-config style interface (whiptail/dialog) designed for SSH and
headless operation. Navigation is keyboard-driven with max 10 items per menu level:

```
Main Menu (MeshForge NOC)
├── 1. Dashboard             Service status, health, alerts, data path check
├── 2. Mesh Networks         Meshtastic, RNS, MeshCore, AREDN, MQTT, Gateway
│       └── RNS submenu      NomadNet Client (install/manage)
├── 3. RF & SDR              Link budget, site planner, frequency slots, SDR
├── 4. Maps & Viz            Live NOC map, coverage, topology, traffic inspector
├── 5. Configuration         Radio, channels, RNS config, services, backup
├── 6. System                Hardware detect, logs, network tools, shell, reboot
├── q. Quick Actions         Common shortcuts (2-tap access)
├── e. Emergency Mode        Field ops, weather/EAS alerts, SOS beacon
├── a. About                 Version, web client, help
└── x. Exit
```

**Design principles** (inspired by
[raspi-config](https://www.raspberrypi.com/documentation/computers/configuration.html)):
- Max 10 items per menu (cognitive load limit)
- Grouped by user task, not technical domain
- 2-tap max for common operations via Quick Actions
- Startup checks detect conflicts, verify services, warn on misconfigs

---

## Hardware

**Supported:** Raspberry Pi 4 or 5 + a Meshtastic radio (USB, or an SPI HAT)

| Component | Options |
|-----------|---------|
| **Computer** | Raspberry Pi 4/5. A Pi 3B runs a gateway in our fleet (not installed from scratch); a Pi Zero 2 W runs the bot and the watcher daemon, not the NOC |
| **OS** | Raspberry Pi OS 64-bit, bookworm or trixie (both run in our fleet). Needs Python ≥ 3.11 (`pyproject.toml`); other Debian-based systems may work, untested |
| **Radio (SPI)** | See SPI HATs table below |
| **Radio (USB)** | See USB Radios table below |
| **Optional** | RTL-SDR (spectrum analysis), GPS module, NanoVNA |

### SPI HATs

Native SPI HATs connect directly to the Pi's GPIO header and are managed by `meshtasticd`.
The installer auto-detects SPI and presents a HAT selection menu. Configs live in `/etc/meshtasticd/available.d/`.

| HAT | Radio Module | TX Power | Notes |
|-----|-------------|----------|-------|
| **MeshAdv-Pi HAT** | SX1262 | 33dBm (1W) | High power, GPS, PPS |
| **MeshAdv-Mini** | SX1262/SX1268 | 22dBm | GPS, temp sensor, fan, I2C/Qwiic |
| **MeshAdv-Pi v1.1** | SX1262 | Standard | Standard Pi HAT |
| **PiMesh-1W** ([MeshSmith](https://meshsmith.net/)) | SX1262 (E22-900M30S) | 30dBm (1W) | Commercial MeshAdv-class — TXCO, SMA, PoE/GPS; pin-identical to the `lora-MeshAdv-900M30S` preset (zero-config drop-in); lab-test candidate |
| **Waveshare SX126X** | SX1262 | Standard | DIO2 RF switch |
| **Ebyte E22-900M30S** | SX1262 | 30dBm (1W) | 915MHz high power |
| **Ebyte E22-400M30S** | SX1268 | 30dBm (1W) | 433MHz (EU/Asia) |
| **RAK RAK2287** | SX1262 | Standard | WisBlock HAT |
| **Adafruit RFM9x** | SX1276 | Standard | LoRa Bonnet |
| **Elecrow RFM95** | SX1276 | Standard | LoRa HAT |
| **FemtoFox** | SX1262 | Standard | DIO2/DIO3 support |
| **Seeed SenseCAP E5** | SX1262 | Standard | - |
| **PiTx LoRa** | SX1276 | Standard | - |

### USB Radios

USB radios run their own firmware. `meshtasticd` can manage them, or they work standalone via the `meshtastic` CLI.
The installer auto-detects connected USB devices.

| Device | Chipset | Notes |
|--------|---------|-------|
| **Heltec V3/V4** | ESP32-S3 (CDC) | V4 supports 28dBm TX, gateway capable |
| **Station G2** | CP2102 | Gateway capable, PoE option |
| **LILYGO T-Beam S3** | CH9102 | Built-in GPS, gateway capable |
| **RAK4631** | nRF52840 | Ultra-low power, UF2 flashing |
| **MeshToad / MeshTadpole** | CH341 (USB-SPI, `1a86:5512`) | MtnMesh devices, 900mA peak draw; meshtasticd drives it over SPI, not a serial port |
| **MeshStick** | Native USB | Official Meshtastic device |
| **FTDI-based modules** | FT232 | Generic LoRa boards |

---

## Upgrading MeshForge

### Decision Tree

```
Do you need to upgrade?
  │
  ├── Import errors, stale .pyc, major version bump, or something "feels off"
  │   └── Clean Reinstall
  │
  └── Everything else
      └── Quick Update (update.sh)
```

### Clean Reinstall

Fresh code and no stale files. Since v0.8.0 it stops before removing anything if a
half-installed package would make the install fail:

```bash
sudo bash /opt/meshforge/scripts/reinstall.sh
```

**What happens:**
1. Backs up configs to `~/meshforge-backup-<timestamp>/`
2. Stops MeshForge services
3. Removes `/opt/meshforge` (source + venv only)
4. Fresh `git clone` from GitHub
5. Runs `install_noc.sh` to rebuild
6. Restores your configs from backup

**What is preserved (never touched):**

| Preserved | Path | Why |
|-----------|------|-----|
| meshtasticd | apt package + `/etc/meshtasticd/config.yaml` | Separate package, your radio config |
| Radio hardware configs | `/etc/meshtasticd/config.d/` | Backed up + restored |
| Reticulum identity | `~/.reticulum/` | Your RNS address + keys |
| MeshForge user settings | `~/.config/meshforge/` | Backed up + restored |
| MQTT broker | mosquitto service + config | Separate service |
| System packages | pip, apt installs | Not managed by MeshForge |

No need to re-image your Pi. Your radio stays configured.

### If you DO re-image — what the table above stops protecting

Everything in that table is preserved because `reinstall.sh` only replaces
`/opt/meshforge`. **A fresh OS image destroys every row in it.** That is a
different operation with different consequences, and one of them is not
recoverable by reinstalling.

**The part that is not just "set up again": your Reticulum identity.**

```
~/.reticulum/storage/transport_identity        your RNS address as your user
~/.reticulum/storage/known_destinations
/etc/reticulum/storage/transport_identity      the rnsd SERVICE instance's own
/etc/reticulum/storage/known_destinations      address - a SEPARATE identity
```

Lose these and the box comes back as a **different node on the mesh**. The keys
are regenerated, so the destination hash changes, and anything that referred to
the old one stops matching: peers' path tables, LXMF propagation state, any
allowlist keyed by hash, and any monitoring that targets the box by destination
rather than by name. Nothing warns you — the box simply looks new to everyone
else. Note there are usually **two** identities (your user's and the rnsd
service's, under `/etc/reticulum/`); copying only `~/.reticulum` is the common
half-migration.

⚠️ `RNS.Identity.to_file` writes these **world-readable**. Whatever you copy
them onto, `chmod 600` them there — a backup drive is the classic place a
private key ends up at mode 644.

**Capture before you wipe** (adjust to what your box actually has):

```bash
# identities - the irreplaceable ones
~/.reticulum/storage/           /etc/reticulum/storage/
~/.config/meshforge/*identity*  # lab echo / tracer identities, if present

# configuration - recreatable, but tedious and easy to get subtly wrong
/etc/reticulum/config           /etc/reticulum/interfaces/
~/.config/meshforge/*.json      # deployment.json carries this box's ROLE
/etc/meshtasticd/config.yaml    /etc/meshtasticd/config.d/
/etc/meshtasticd/ssl/           # web-client cert; :9443 binds with or without
                                # one, so a missing cert fails SILENTLY
```

**Then check for things this project did not install.** A long-lived box
accumulates deployment-specific state that no MeshForge script knows about and
no backup script will find for you:

- **custom binaries** — e.g. a locally built `meshtasticd` in `/usr/local/sbin/`
  shadowing the apt package. These take tens of minutes to rebuild and the
  build usually has its own gotchas.
- **systemd drop-ins** — `/etc/systemd/system/<unit>.service.d/*.conf`. Small
  files, easy to miss, and they often carry the fix for a bug you have already
  forgotten about.
- **anything else you added over the years** — `systemctl list-unit-files
  --state=enabled` and `docker ps -a` are the two fastest ways to find out what
  is actually on the box before it stops existing.

**Restore order**, after `install_noc.sh` on the fresh image: put the
identities back *before* first start, or the services generate new ones and you
have to do it twice. Then configs, then start.

**Verify you are the same node, not a new one:** `rnstatus` should show your
expected address, and a peer should reach you at the destination it already
knew — not at a newly announced one. If peers only find you after a fresh
announce, the identity did not come across.

> A re-image is also the only honest test of the install path. If you are doing
> one anyway, it is worth treating as a drill: note what the fresh install
> could not do for you, because that list is the install path's real backlog.

**Reinstall flags:**
```bash
sudo bash scripts/reinstall.sh --no-confirm    # Skip confirmation prompt
```

### Quick Update

Updates code, dependencies, and service files. From v0.7.0-beta, run it twice
(see [Upgrade / Reinstall](#upgrade--reinstall)):

```bash
cd /opt/meshforge && sudo bash scripts/update.sh
```

**What happens:**
1. Pulls latest code from GitHub
2. Updates Python dependencies if `requirements.txt` changed
3. Updates desktop integration
4. Deploys updated systemd service files (rnsd crash-loop protection, startup ordering)
5. Runs `systemctl daemon-reload`

Or manually (code only — does NOT update service files):
```bash
cd /opt/meshforge && sudo git pull origin main
```

### Post-Upgrade Verification

Run the built-in verification after any upgrade:

```bash
# Automated check (recommended)
sudo python3 src/launcher.py --verify-install

# Manual checks
python3 -c "from src.__version__ import __version__; print(__version__)"
systemctl status meshtasticd rnsd
scripts/meshforge-launcher.sh
```

The `--verify-install` flag checks Python imports, service status, config
file integrity, and radio hardware detection without modifying anything.

### Troubleshooting Upgrades

| Issue | Solution |
|-------|----------|
| Python import errors | `sudo bash scripts/reinstall.sh` (clean reinstall) |
| `Local changes would be overwritten` | `git stash` before pull, or use clean reinstall |
| Service won't start | `journalctl -u meshtasticd -n 50` |
| Config file conflicts | Restore from `~/meshforge-backup-*` or regenerate via TUI |
| `meshtastic` module not found | See "Python Library Conflicts" below |
| Stale `.pyc` files | Clean reinstall handles this automatically |
| Wrong bridge mode after upgrade | As of 0.5.7-beta, `bridge_mode` is an advisory label only — each bridge is gated by its own `.enabled` flag. Legacy configs auto-migrate in-place at startup with a `MIGRATION:` journal warning. If the gateway exits with a `CONFIG ERRORS` block, read the message and fix the named key in `gateway.json`; see `docs/GATEWAY_DEPLOYMENT.md` → "Refusal on inconsistency". |
| `:9443` web UI can't send messages / empty reply | Legacy TCP-mode bridges held the single-client slot on `:4403`. Check `ss -tnp \| grep :4403`. Fix: set `mesh_bridge.enabled` to `false` and `bridge_mode` to `"mqtt_bridge"` in `gateway.json`. For a new config from the template, move `gateway.json` away, then run `scripts/configure_gateway.sh`; your limits on who may send are not in it. |
| Gateway exits immediately with `CONFIG ERRORS` | The new refusal-on-inconsistency preflight caught a config bug — e.g. `rns_transport` still enabled (removed 2026-10-01), or `mesh_bridge` primary + secondary sharing a serial device. The error block names the exact key to change. This is by design: the gateway will not silently run a different mode than you asked for. |

#### Python Library Conflicts

On Raspberry Pi OS Bookworm+ (externally-managed Python), the `meshtastic`
library may fail to install. If you see "externally-managed-environment" or
module import failures:

```bash
# Force reinstall (use with caution on managed Python)
pip install 'meshtastic<2.8' --break-system-packages --ignore-installed

# Alternative: virtual environment
python3 -m venv ~/.meshforge-venv
source ~/.meshforge-venv/bin/activate
pip install 'meshtastic<2.8'
```

The `--break-system-packages` flag bypasses PEP 668 protections. Only use
this if you understand the implications for your system Python.

MeshForge's diagnostics can detect this automatically:
```bash
# TUI: Mesh Networks → Gateway Pre-Flight
# Launch the TUI with:
scripts/meshforge-launcher.sh  # Dashboard shows import warnings
```

### Version History

See the full changelog in `src/__version__.py` or run:
```bash
python3 -c "from src.__version__ import show_version_history; show_version_history()"
```

---

