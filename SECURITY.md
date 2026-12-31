# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.7.x (current `main`) | :white_check_mark: |
| < 0.7   | :x:                |

MeshForge is beta software run from `main`; fixes land on `main`, not on old tags.

## Reporting a Vulnerability

**Please do NOT report security vulnerabilities through public GitHub issues.**

Instead, use GitHub's private form: this repository's **Security** tab, then
**Report a vulnerability**. Only the maintainer sees it. If you cannot use the
form, open a GitHub issue titled **"Security contact request"** with no details
of the problem, and the maintainer will reply with a private channel.

This is a one-maintainer project: we aim to answer within a few days, and a
confirmed issue is fixed on `main` as soon as complexity allows.

In the form or the private channel, and only there, please include:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

## Security Measures

MeshForge's security measures are listed below. Read **Known gaps** first:
it says where the installed defaults are weaker than this list suggests.

### Known gaps (as of 0.7.0-beta, 2026-12-30)

**On your box: System > Security Check** shows which running services are root, which ones the network can reach, and who can log in to the MQTT broker. Open the app in Admin mode, or ports it cannot see read UNKNOWN.

| What | Where | Why it matters |
|------|-------|----------------|
| **`rnsd` may run as root on older installs** | `/etc/systemd/system/rnsd.service`: `scripts/install_noc.sh` now writes it for your own user, but older installs, and `scripts/update.sh` before 2026-12-25, could write `User=root` | It is the Reticulum daemon: it talks to the network and to an RNode radio. Check: System > Security Check, or `systemctl show -p User rnsd` (empty or `root`). The updater does not change the user; the app offers to only when an RNS tool cannot connect |
| **`meshtasticd` runs as root where an older MeshForge wrote its service** | `/etc/systemd/system/meshtasticd.service` from `scripts/install_noc.sh` or the in-app install before 2026-12-25, and an older `meshtasticd-alt.service` | It listens on the network (port 4403, and the web port if turned on), so a flaw in it could reach the whole box. New installs use the Debian package's own service, which runs as the `meshtasticd` user, or write one for that user (`src/utils/meshtasticd_setup.py`). An installer never changes the user of a service that exists: the node's identity and channels are under `/root`, and without them the radio comes back as a new node. For the same reason it still writes a root service, and says so, where the node is under `/root` but no service runs it. Check: System > Security Check, or `systemctl show -p User meshtasticd` (empty or `root`). System > Radio Off Root moves it to its own user with the data, proves it is the same node, and puts everything back if not (`src/utils/radio_account.py`); an older `meshtasticd-alt.service` it does not change. Until then, keep those ports on a network you trust |
| The map service listens on **all interfaces** when installed, and part of it answers **without a login** | `scripts/install_noc.sh` / `scripts/meshforge-map.service`: `--host 0.0.0.0 --port 5000` (the code default is `127.0.0.1`; the installer overrides it) | Three tiers. **Writes** (radio transmit and `toradio`, inbox send, map settings, restart, the fleet test runner) and the journal-log and raw-radio stream (`/fleet/logs`, `/api/v1/fromradio`) need an **operator login**, from a trusted client, carrying this page's Origin. **Message reads** (`/api/messages/queue`, `/api/messages/received`, `/api/inbox`), the radio's own pages (`/api/radio/*`: each read can throw another program off the radio) and terrain (`/api/los`, `/api/coverage`) need a trusted client: loopback, the /24 of every IPv4 address the box has when the map starts — a VPN or AREDN interface included — or a `/etc/meshforge/trusted_networks` entry. It is an IP check, not a login. **Everything else answers anyone who can reach port 5000 on any interface**, an AREDN mesh or a VPN included: the map, the node roster and positions, `/api/network/topology` (mesh routing structure), the radio's node list and report where its firmware serves them (`/json/nodes`, `/json/report`), the other `/fleet` panes, and the delivery counters (message ids, sources, recipients and status notes; no message text). Every route but `/healthz` and `/metrics` refuses a request addressed to a public DNS name (DNS rebinding). This is deliberate for 0.8.0 — the LAN map is the product. To narrow it, firewall ports 5000 and 5001 to your LAN, or change `--host` to `127.0.0.1` |
| The map's live-message **WebSocket (port 5001)** binds wherever the map does | `src/utils/map_data_service.py` (bind follows `--host`) | Same exposure as the map: every handshake passes the map's IP/Origin gate, not a login |
| meshtasticd's TCP API (**4403**) and web server (**9443**) listen on all interfaces | meshtasticd's own behaviour; MeshForge presets in `templates/meshforge-presets/` turn the web server on | Anyone on your LAN can connect to the radio as a client. MeshForge itself talks to it on `127.0.0.1`; firewall these ports if your LAN is not trusted |
| Mosquitto config **generated before 0.8.0 listens on all interfaces** | `/etc/mosquitto/conf.d/meshforge.conf` written by Broker Manager's "Install Mosquitto Config" | New configs listen on loopback only (`listener 1883 localhost`); the LAN listener is an explicit per-profile choice and is refused without a username and password. An older file keeps its address-less `listener 1883` line, which means every interface. The gateway-pair example `examples/configs/broker-private.conf` listens on the LAN on purpose, with a password required. Check with `grep -n '^listener' /etc/mosquitto/conf.d/meshforge.conf`; fix by re-running Install Mosquitto Config, then restarting mosquitto. The LAN listener is plain TCP: the radio's password crosses the LAN unencrypted. Install refuses a port another mosquitto config already uses. Install's port check covers its own port only, and another file that sets `allow_anonymous true` can let clients in although this config asks for a password. **Broker Manager > Mosquitto Service > Status** checks the running broker (which addresses it listens on, and whether a login without a password gets in) and names other listeners and such lines in the config files (at most 12, then a count). It does not work out which file wins; the login attempt answers that for the running broker. A broker that only accepts certain client ids can refuse that attempt and still let others in. By hand: list them with `sudo grep -RnE '^[[:space:]]*(listener|port|bind_address|allow_anonymous|per_listener_settings|include_dir)' /etc/mosquitto --include='*.conf'`; if an `include_dir` line names a folder outside `/etc/mosquitto`, run the same command on that folder too. What is really listening: `sudo ss -ltnp | grep mosquitto` |
| Radio udev rules on **older installs are world-writable** (`MODE="0666"`) | `/etc/udev/rules.d/99-meshtastic.rules` written by `scripts/install_noc.sh` before 0.8.0, or by MeshAnchor's installer before its SEC-3/A port (MeshAnchor `c5a656bf`) (USB-serial radios and all `spidev` devices) | Any local user can talk to the radio. New MeshForge installs write `MODE="0660"` with a group (`dialout`, `spi`). The installer never rewrites an existing file, so an upgraded box, or one MeshAnchor installed first, keeps the old rule: check with `grep 0666 /etc/udev/rules.d/99-meshtastic.rules`; confirm every user that runs a radio client is in `dialout` (`id <user>`) and, for an SPI HAT, that group `spi` exists with the meshtasticd user in it (`getent group spi`), then fix with `sudo sed -i 's/MODE="0666"/MODE="0660"/' /etc/udev/rules.d/99-meshtastic.rules && sudo udevadm control --reload-rules && sudo udevadm trigger`. Two rules MeshForge does not tighten yet: the meshtasticd package's own `/lib/udev/rules.d/60-meshtasticd.rules` opens CH341 USB-SPI (Meshtoad, `1a86:5512`) with `0666` wherever no `99-meshtastic.rules` overrides it, and a `/etc/udev/rules.d/99-meshcore.rules` copied from MeshAnchor before `c5a656bf` is `0666` with no group (MeshAnchor's SECURITY.md has its in-place fix) |
| **Three services run as root** where they are installed | `/etc/systemd/system/meshforge.service` (the orchestrator), `scripts/meshforge-daemon.service` and `templates/systemd/lxmd.service` | A flaw in one of them could reach the whole box. The orchestrator only starts, stops and repairs services. The daemon runs the gateway, which reads radio and RNS traffic; no installer turns it on. `lxmd` handles messages from other people and is sandboxed. Check: System > Security Check, or `systemctl show -p Id -p LoadState -p User meshforge meshforge-daemon lxmd` (an empty `User=` or `root` means root; `LoadState=not-found` means that one is not installed). Turn off what you do not use |
| **Fleet backups are not encrypted** and hold the box's identity keys | `scripts/fleet_backup.sh`, `scripts/fleet_restore.sh` (only on boxes with a `fleet.json` that names peers) | Whoever can read a backup, on this box or on a peer, can pose as this box on RNS and as its radio node. Passwords are left out. A peer whose SSH key changed is refused, and the backup says so. A peer never seen before is accepted: on a new box, compare the peer's key yourself before you restore from it, because a restore writes system services as root |
| The optional **passwordless sudo rule is the same as full root** | `templates/sudoers.d/meshforge-nopasswd` | It lets its group write any file under `/etc/systemd/system`, so a member can run anything as root. No installer copies it. Use it only on a box where that account may be root anyway |
| The RNS "TCP Server" template listens on all interfaces | `src/commands/rns_templates.py` | Only when you choose that template; it accepts RNS peers from the network by design |

### Coding Standards (Linter-Enforced)

MeshForge's custom linter (`scripts/lint.py`) defines rules MF000–MF030.
The ones that guard security and correctness the most are:

| Rule | Description | Severity |
|------|-------------|----------|
| **MF001** | No `Path.home()` — use `get_real_user_home()` for sudo compatibility | Error |
| **MF002** | No `shell=True` in subprocess calls — use argument lists | Error |
| **MF003** | No bare `except:` — always specify exception type | Warning |
| **MF004** | All `subprocess.run()`/`call()` must include `timeout` | Warning |
| **MF005** | *(Removed)* — was GTK4 thread dispatch (GTK4 removed in v0.5.x) | Retired |
| **MF006** | No `safe_import()` for first-party modules — use direct imports | Error |
| **MF007** | No direct `TCPInterface()` — use connection manager or acquire lock | Error |
| **MF008** | No raw `systemctl` for service state — use `service_check` helpers | Warning |
| **MF009** | `RNS.Reticulum()` must include `configdir=` parameter | Error |
| **MF010** | No `time.sleep()` in daemon loops — use `_stop_event.wait()` | Warning |
| **MF013** | No direct `sqlite3.connect()` — use `connect_tuned()` | Error |
| **MF014 / MF015** | No literal LAN IP addresses in source, templates or public docs | Error |

The full list is in `scripts/lint.py`; run `python3 scripts/lint.py --all`.

### Command Injection Prevention

- No `os.system()` calls — all commands use `subprocess.run()` with argument lists
- No `shell=True` in subprocess calls
- `shlex.split()` for parsing user-provided commands where needed
- All subprocess calls include timeout parameters

### Input Validation

All user input is validated before use:

- **Message content**: 230-byte limit, UTF-8 validation
- **Node IDs**: Hexadecimal format validation (8-16 characters)
- **File paths**: Path traversal prevention
- **YAML parsing**: All uses of `yaml.safe_load()` (no unsafe `yaml.load()`)
- **Journalctl time parameters**: Whitelist validation with safe patterns only

### Privilege Separation

- **Viewer Mode** (default, no sudo): Monitoring, RF calculations, API data
- **Admin Mode** (sudo): Service control, `/etc/` configuration, hardware
- `get_real_user_home()` ensures config files target the real user's home under sudo
- Service operations use `utils/service_check.py` as single source of truth

### Network Security

- Code defaults bind to `127.0.0.1`; the installer opens the map to the LAN on purpose, and generated broker configs listen on loopback unless a profile chooses the LAN (see **Known gaps**)
- The config API (`127.0.0.1:8081`) answers only root and the account that runs it, and never a web page (`src/utils/local_api_gate.py`)
- HTTPS for external API calls (NOAA SWPC, GitHub)
- Local services (Prometheus, HamClock) use HTTP on localhost only
- SSL certificate verification enabled by default in agent protocol

### Secure Defaults

- Code defaults bind to localhost; installed services may not (see **Known gaps**)
- Sensitive operations require confirmation via TUI dialogs
- No secrets stored in code or committed config files

### Unsafe Deserialization Prevention

- No `pickle.loads()` usage
- No `eval()` or `exec()` in production code
- All SQL uses parameterized queries with `?` placeholders

## Security Audit History

These entries are historical records of each review at the time, not a statement about today's code.

### v0.5.4-beta (2026-03-02) - Routine Security Review

Full codebase audit (285 Python files) using automated linter (`scripts/lint.py --all`), test suite, and manual analysis.

| Category | Result |
|----------|--------|
| Linter errors | 0 |
| Linter warnings | 7 (all MF010 — `time.sleep()` in daemon loops) |
| Tests passing | 2,459 of 2,474 (17 skipped) across 67 files |
| `shell=True` / `eval()` / `exec()` | None |
| Hardcoded secrets | None |
| SQL injection vectors | None (parameterized queries throughout) |
| `Path.home()` violations | None |
| Installation paths | All 6 deployment profiles verified |

**MF010 locations** (non-critical, graceful shutdown improvement):
- `src/launcher_tui/handlers/rns_diagnostics.py` (4 instances)
- `src/launcher_tui/handlers/rns_monitor.py` (1 instance)
- `src/utils/message_listener.py` (1 instance)
- `src/utils/telemetry_poller.py` (1 instance; module retired 2026-12-01)

### v0.5.4-beta (2026-02-21) - Comprehensive Security Review

Full codebase audit (274 Python files, 153K lines) using automated linter, auto-review system, and manual grep analysis across all OWASP categories.

| Finding | Severity | Status |
|---------|----------|--------|
| stderr file handle not context-managed (`main.py`) | Low | Fixed |
| `webbrowser.open()` with f-string file paths | Low | Fixed |
| SECURITY.md version/feature drift | High (docs) | Fixed |

**Clean audit results:**
- 0 linter violations (MF001-MF006; MF007-MF010 not yet implemented at time of audit)
- No `shell=True`, `os.system()`, `eval()`, `exec()`, `pickle.loads()`
- No hardcoded secrets or API keys
- All YAML uses `safe_load`, all SQL uses parameterized queries
- SSL verification defaults to `True`

### v0.4.2 (2026-01-03) - Initial Security Audit

| Issue | Severity | Status |
|-------|----------|--------|
| Journalctl time parameter injection | Critical | Fixed |
| Insecure default binding (0.0.0.0) | High | Fixed |
| Missing security headers | High | Fixed |
| TUI command injection via split() | High | Fixed |
| Missing message validation | Medium | Fixed |

## Development Security Guidelines

When contributing to MeshForge, follow these security practices:

### Do

- Use `subprocess.run()` with argument lists and `timeout`
- Validate all user input before use
- Use `get_real_user_home()` from `utils/paths.py` instead of `Path.home()`
- Use `check_service()` from `utils/service_check.py` for service operations
- Use `yaml.safe_load()` for YAML parsing
- Use parameterized queries for SQL
- Bind to `127.0.0.1` by default

### Don't

- Use `os.system()` or `os.popen()`
- Use `shell=True` in subprocess
- Use `Path.home()` directly (breaks under sudo)
- Trust user input without validation
- Store secrets in code or config files
- Use `eval()`, `exec()`, or `pickle.loads()`
- Use `safe_import()` for first-party modules

### Code Examples

**Safe subprocess usage:**
```python
# Good
subprocess.run(["journalctl", "-u", "meshtasticd", "--since", validated_time], timeout=30)

# Bad - never do this
os.system(f"journalctl --since {user_input}")
subprocess.run(f"journalctl --since {user_input}", shell=True)
```

**Safe path handling under sudo:**
```python
# Good - works correctly with sudo
from utils.paths import get_real_user_home
config = get_real_user_home() / ".config" / "meshforge" / "settings.json"

# Bad - returns /root when running with sudo
config = Path.home() / ".config" / "meshforge" / "settings.json"
```

**Input validation:**
```python
# Good
def validate_node_id(node_id):
    if not node_id:
        return False
    if not re.match(r'^[a-fA-F0-9]{8,16}$', node_id):
        return False
    return True

# Bad - trusting user input
node_id = request.form.get('node_id')
send_message(node_id, message)  # No validation!
```

## Security Contact

Use **Report a vulnerability** on the Security tab. The backup is a GitHub issue titled "Security contact request" with no details; the maintainer will reply with a private channel.

## Acknowledgments

Thanks to security researchers and contributors who help keep MeshForge secure.

---
*Made with aloha for the mesh community*
