# MeshForge

<p align="center">
  <img src="assets/shaka-simple.svg" alt="Shaka" width="64" height="64"/>
</p>

<p align="center">
  <strong>Mesh Network Operations Center</strong><br>
  <em>Meshtastic + Reticulum, with AREDN monitoring — one interface over incompatible meshes,
  and an honest answer when it can't see.</em>
</p>

<p align="center"><a href="docs/roadmap.md"><strong>Roadmap</strong></a> — what we are building next, and where we need testers.</p>

<p align="center">
  <a href="https://github.com/Nursedude/meshforge"><img src="https://img.shields.io/badge/version-0.7.0--beta-blue.svg" alt="Version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-green.svg" alt="License"></a>
  <a href="https://python.org"><img src="https://img.shields.io/badge/python-3.11+-yellow.svg" alt="Python"></a>
  <a href="https://github.com/Nursedude/meshforge/actions/workflows/ci.yml"><img src="https://github.com/Nursedude/meshforge/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
</p>

<p align="center">
  <a href="https://wh6gxznursedude.substack.com">Development Blog</a> |
  <a href="https://github.com/Nursedude/meshforge/issues">Report Issues</a> |
  <a href="docs/development.md">Contribute</a>
</p>

---

## What is MeshForge?

**MeshForge turns a Raspberry Pi into a mesh network operations center.**

> **How it answers you:** measure first; assert only where measurement is not
> possible, and say so; fall back to physics when neither is available. A
> degraded reading is reported as degraded — never smoothed into a healthy
> number — and "I cannot see that right now" is a first-class answer. The same
> rule binds the tools that watch the tools: unobservable is not healthy.

Modern mesh networks are fragmented. Meshtastic nodes can't talk to Reticulum
nodes. AREDN operates on a different layer entirely. Each ecosystem has its own
tools, its own interfaces, its own learning curve. MeshForge is one interface
over all of them, plus the gateway that actually bridges messages between
incompatible meshes.

**The one thing it is for:** two meshes that can't hear each other, joined,
with the truth about each message — which legs it crossed, and whether each one
delivered, failed, or can't be seen.

```mermaid
flowchart LR
  A["Meshtastic radio<br/>(one preset)"] <--> B["MeshForge box<br/>one dedup table"]
  C["Meshtastic radio<br/>(another preset)"] <--> B
  B <--> R(("RNS hub"))
  R <--> D["Other MeshForge boxes<br/>MeshCore · LXMF clients"]
```

It runs on **one Raspberry Pi** with no cloud dependencies, no subscriptions and
no account; you reach it over SSH. Several boxes can also run as one fleet, with
RNS as the hub between them — that is how we run ours.

**Four parts:** standalone (one box, one ham) · fleet (many boxes run as one) ·
an AI co-pilot that builds it, optional to you (see [How it's built](#how-its-built)) ·
open source (GPL-3.0).

**The design constraint is honesty.** Mesh monitoring fails in a specific way:
the dashboard reads healthy because the thing measuring it died. Silence and
success look identical. MeshForge is built against that failure — every probe
distinguishes *working*, *broken*, and *I can't tell*; an unobservable state is
reported as unobservable, never as healthy; and the status gate refuses to
report green without quoting the check that produced it.

```bash
scripts/meshforge-launcher.sh
```

<p align="center">
  <img src="docs/img/readme/tui_main_menu.svg" width="640"
       alt="The MeshForge NOC v0.7.0-beta main menu in a terminal: NOC Home, then numbered sections 1 Dashboard to 8 Extensions, Tactical Ops, Quick Actions, Emergency Mode, About and Exit, with Ok and Exit buttons"><br>
  <em>The TUI main menu (<strong>Field-Tested</strong>) — real whiptail, rendered to SVG
  with no radio and no live box (<code>scripts/readme_tui_capture.py</code>). Captured 2026-12-19.</em>
</p>

**Built for:** hams, engineers and off-grid builders who want to *measure* their
mesh, not just look at it.

---

## Composable by design

MeshForge is **not** one monolithic thing you install whole. Each component
stands on its own, and you run the ones your site needs. A node that only does
coverage mapping never installs a gateway; a gateway box never needs the map
server.

| Component | What it does | Needs |
|-----------|--------------|-------|
| **Radio + RF tools** | meshtasticd, radio config, link budgets, site planning | LoRa radio |
| **Coverage maps** | SNR-based link quality, terrain-aware coverage | Radio + position data |
| **NOC map** | Live Meshtastic *and* RNS nodes on one map | Any source above |
| **Gateway bridge** | Meshtastic ⇄ Reticulum over MQTT, zero interference | Radio + RNS |
| **Reticulum (RNS)** | Encrypted transport, LXMF messaging, propagation | Network or radio |
| **Traffic inspection** | Wireshark-grade packet dissection, both networks | MQTT or radio |
| **AREDN** | Monitoring integration for the AREDN layer | AREDN node |
| **AI diagnostics** | Offline symptom → cause → fix, no API key required. Optional AI assist with your own Claude API key or subscription | — |
| **Watchdog + mini-dudeai** | One probe per failure class; briefs and pages | — |

You choose the combination at install with a **deployment profile** —
`radio_maps`, `monitor`, `meshcore`, `gateway`, `field`, or `full` — and change it later
without reinstalling:

```bash
python3 src/launcher.py --profile gateway   # or omit to auto-detect
```

### Sister project and extensions

Each of these is a separate, independently-runnable thing — install only what
you want.

| Project | Role |
|---------|------|
| **[MeshAnchor](https://github.com/Nursedude/meshanchor)** | Sister NOC, MeshCore-primary radio. Same reliability spine, different mesh. |
| **[MeshForge Maps](https://github.com/Nursedude/meshforge-maps)** | Multi-source map (Meshtastic, AREDN, MeshCore, MQTT, RNS), port 8808 |
| **NomadNet** | Terminal LXMF client for Reticulum users |
| **MeshChatX** ([setup](docs/MESHCHATX_IN_MESHFORGE.md)) | Browser LXMF chat, installer-only (no TUI surface since 2026-09-06); NomadNet is the supported client |
| **Dude-claw** | Pi brain driving WireClaw ESP32 edge nodes over NATS — sensors → rules → actuators |
| **Meshing Around** (client/monitor) | Alerting + maps-writer layer for the meshing-around bot — **not** the bot itself |

> **Two "meshing-around" repos — don't conflate them:** `Nursedude/meshing_around_meshforge`
> (above) is the **client/monitor + alerting** layer. The actual command **bot** is
> a separate fork, `Nursedude/meshing-around` (a T2 fork of `SpudGunMan/meshing-around`,
> governed by its `FORK.md`).

Extensions are managed as systemd services, and the TUI handles the whole
lifecycle: install (clone, venv, deps, service), auto-diagnose (wrong user,
missing venv, permission errors), one-click repair, and start/stop/logs/health.

---

## Quick start

```bash
sudo git clone https://github.com/Nursedude/meshforge.git /opt/meshforge
cd /opt/meshforge
sudo bash scripts/install_noc.sh      # guided install
scripts/meshforge-launcher.sh   # the NOC
```

Runs on a **Pi 4 or Pi 5** (64-bit). Our own fleet, read 2026-11-13: seven
Pi 4, two Pi 5, one Pi 3B (1 GB, a gateway) and one Pi Zero 2 W. The Zero 2 W
runs `meshtasticd`, the meshing-around bot and MeshForge's small watcher
daemon, **not** the NOC; there is
no lightweight or radio-free MeshForge install yet, so do not plan on a Zero.

**What "runs" means here:** these boards run MeshForge in our own fleet. The
README install is checked to complete on fresh Raspberry Pi OS bookworm and
trixie (64-bit) images, not yet on each board from scratch. Anything else (other
boards, other Debian-based systems) may work, untested.

Zero-dependency RF tools, no install required:

```bash
python3 src/standalone.py
```

### Bridge your mesh to Reticulum (gateway)

After the install above, on a box with a Meshtastic radio running under
`meshtasticd`. Steps 1, 3 and 4 are safe to re-run; step 2's `psk random`
makes a NEW key — run it once, on your first gateway only (re-running it
cuts off every radio already sharing the old key).

```bash
# 1. NomadNet — the gateway delivers mesh messages to its LXMF address
bash scripts/install_nomadnet.sh

# 2. A `meshforge` channel on your radio, with your own key
#    (N = the index --ch-add reports)
meshtastic --host localhost --ch-add meshforge
meshtastic --host localhost --ch-index N --ch-set psk random

# 3. Pin rnsd's rpc_key once, then restart rnsd
#    (exit 10 = a key was just pinned; 0 = one already was — both fine)
sudo python3 scripts/rns_rpc_key_pin.py \
    "$(python3 scripts/rns_rpc_key_pin.py --rnsd-config --home "$HOME")"
sudo systemctl restart rnsd

# 4. Configure the gateway, then install its service
sudo scripts/configure_gateway.sh
sudo scripts/install_gateway_service.sh
```

It works when a message crosses: send a text on the `meshforge` channel and
it arrives in NomadNet; reply from NomadNet and it reaches the mesh. A clean
log is not proof. To check the gateway's mesh→RNS half without a second
radio, stop NomadNet and run `python3 scripts/validate_mesh_to_rns.py`
(exit 0 = a test text arrived over LXMF; it does not test your radio's
uplink or the reply direction). Gotchas and multi-radio setups:
[docs/GATEWAY_DEPLOYMENT.md](docs/GATEWAY_DEPLOYMENT.md).

**Full instructions — hardware, install, first run, upgrades: [docs/install.md](docs/install.md)**

---

## What Works (v<!--STAT:version-->0.7.0-beta<!--/STAT-->)

Each line carries its tier from [docs/capabilities.md](docs/capabilities.md):
**Field-Tested** = run on real radios and services in the reference fleet;
**Beta** = automated tests pass, field validation still owed.

- **Calibrated status** *(Field-Tested)* — probes report *working / broken /
  unobservable* as three distinct states; the status gate quotes the check
  behind any green
- **Gateway bridge** *(Field-Tested)* — Meshtastic ⇄ Reticulum via MQTT, zero
  radio interference. It runs in the fleet; per-message delivery accounting
  (delivered / dropped / unknown for every message) is not proven yet
- **Live NOC map** *(Field-Tested)* — both protocols on one map, SNR-coloured
  links, federation across fleet boxes
- **RF engineering** *(Field-Tested)* — link budgets, Fresnel zones, terrain,
  site planning
- **Radio config** *(Field-Tested)* — meshtastic CLI integration, transient and
  non-interfering
- **Offline diagnostics** *(Field-Tested)* — symptom→cause→fix knowledge base
- **Coverage maps** *(Beta)* — Folium coverage generation; needs real GPS
  position data and internet for tiles
- **Traffic inspection** *(Beta)* — packet dissection for Meshtastic, RNS, and
  MQTT; needs real packet flow
- **AI assist** *(Beta, optional)* — your own Claude API key (in-TUI assistant)
  or subscription (Claude Code in the repo) — [how](docs/capabilities.md#ai-assist--optional-and-yours-to-configure)

**The full inventory, with what's proven vs. what needs field validation:
[docs/capabilities.md](docs/capabilities.md)**

---

## Why it's built this way

MeshForge is developed in Hawaii, where the failure modes aren't hypothetical.
During Hurricane Lala the power went out and the internet went with it, and
battery-and-solar LoRa nodes kept working — while the
infrastructure monitoring them did not.

That's the design target: a monitoring layer that survives what it monitors, and
reports honestly when it doesn't. It isn't there yet, and the gaps are written
down rather than hidden — see [docs/capabilities.md](docs/capabilities.md) for
what's proven and what isn't.

## How it's built

MeshForge is built with an AI co-pilot (Claude) inside a harness made for this
one domain. The harness is a deliberate second purpose of the project, not
overhead. The aim: a focused harness lets each new model pick up the domain
where the last one stopped, and get better at it. Self-improvement is the goal;
it is not shown yet.

- **What the harness is:** rules every session loads (`.claude/rules/`); lint
  rules MF000–MF030 and regression guards, most added after a real failure; a
  record of known issues; a watcher daemon on every box; and a check of record,
  `scripts/honest_status.sh`, that a session cannot argue its way past. Map:
  [`.claude/foundations/harness_map.md`](.claude/foundations/harness_map.md).
- **How we check the co-pilot:** every completion claim is tagged VERIFIED,
  BELIEVED or UNKNOWN, logged, and re-checked later from ground truth. As of
  2026-11-13: 152 claims logged; of the 51 re-checked, 48 held and 3 broke;
  101 are not re-checked yet. (The ledger lives on the build box, not in the repo.)
- **What it has not shown yet:** that it improves without the operator; that
  it improves from one model to the next (a planted-fault benchmark, `EVAL-PF`,
  is planned, not built); and review from outside one AI vendor. Today the
  radios, systemd and CI are the checks that are not Claude.
- **What it is not:** a requirement. Everything in MeshForge runs without any
  AI. AI help inside the app is optional, and you configure it yourself.

---

## Documentation

| Doc | What's in it |
|-----|--------------|
| [Install](docs/install.md) | Hardware, install, first run, upgrade paths, re-imaging a box |
| [Capabilities](docs/capabilities.md) | Full feature inventory, AI tiers, coverage maps |
| [Architecture](docs/architecture.md) | How the pieces fit; where the code lives |
| [Configuration](docs/configuration.md) | Every knob and its file |
| [How-to guides](docs/howto/) | Step by step through the TUI's multi-step screens (MQTT settings, channels and keys, LoRa pins, node DB) — also in the TUI: About → How-to Guides |
| [Development](docs/development.md) | Tests, gates, contributing |
| [The Lab](docs/the-lab.md) | The dev fleet, live demo, research foundation |

Deeper technical material lives in [`docs/`](docs/) — gateway deployment,
MeshChatX, environment variables, and the research notes.

---

## The Lab

MeshForge is developed on a live multi-box fleet across home-LAN and AREDN-linked
remote sites. **That fleet is the lab, not the product** — every box in it started
as a standalone install and was federated afterwards, which is the same path you'd
take. The fleet exists to find failures early, not because MeshForge needs one.

See [docs/the-lab.md](docs/the-lab.md) for how it's run, the live demo, and the
research foundation.

---

## Resources

| Resource | Link | Relation |
|----------|------|----------|
| Development Blog | [wh6gxznursedude.substack.com](https://wh6gxznursedude.substack.com) | Project updates |
| Meshtastic Docs | [meshtastic.org/docs](https://meshtastic.org/docs/) | Primary radio network |
| Reticulum Network | [reticulum.network](https://reticulum.network/) | Bridge target (encrypted transport) |
| AREDN Mesh | [arednmesh.org](https://www.arednmesh.org/) | Monitoring integration |
| RTL-SDR / Airspy | [rtl-sdr.com](https://www.rtl-sdr.com/) | SDR interference watch live on two fleet boxes (channel busy %, foreign carriers, per-box freshness in the fleet watchers pane); signal-intercept decoders still unscheduled |
| MeshCore | [meshcore.co](https://meshcore.co/) | Optional gateway handler on MeshForge; primary radio on [MeshAnchor](https://github.com/Nursedude/meshanchor) |

---

## License

GPL-3.0 — See [LICENSE](LICENSE), with an additional permission under GPL §7 for the
Reticulum (RNS) and LXMF libraries, which use the Reticulum License — see
[LICENSE-EXCEPTION.md](LICENSE-EXCEPTION.md) and [ATTRIBUTION.md](ATTRIBUTION.md).

---

<p align="center">
  <img src="assets/shaka-simple.svg" alt="Shaka" width="32" height="32"/><br>
  <strong>MeshForge</strong><br>
  <em>Made with aloha for the mesh community</em><br>
  WH6GXZ | Hawaii
</p>
