# MeshForge

<p align="center">
  <img src="docs/img/readme/banner.svg" width="100%"
       alt="Two meshes that can't hear each other, joined: a Meshtastic mesh and a Reticulum mesh, both linked to one Raspberry Pi running MeshForge"/>
</p>

## Networks that can't hear each other, joined.

**A composable bridge for disparate networks.** Plug in the ones you have.
Each piece tells you what it keeps, what it loses, and whether your message
arrived, or that it can't tell.

*LoRa is where we started. Reticulum is how we go anywhere.*

| The road | Where it stands |
|---|---|
| Meshtastic ↔ Reticulum | Carrying real traffic since April 2026. Not yet with Reticulum 1.6.2, which NomadNet 1.5.2 needs: direct messages failed in our tests. Our installer uses NomadNet 1.5.1 until that is fixed |
| Meshtastic ↔ Meshtastic, different presets | 1,436 of 1,436 in one 24-hour bench run; field setup not proven yet |
| MeshCore | Experimental here; [MeshAnchor](https://github.com/Nursedude/meshanchor) is the MeshCore home, and a listening post on Hawaii's community CoreScope map since 2026-12-26 |
| AREDN | Monitored; Meshtastic bridge in pilot, through Raven |
| Any radio Reticulum can ride: packet, HF, serial | On the road, not tested yet |

It fits the box it runs on, works without AI, and tells you when it can't see.

No license needed to start. If it makes you want one, welcome to a thousand hobbies.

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

<p align="center">
  <img src="docs/img/readme/three_answers.svg" width="100%"
       alt="The three answers a MeshForge check can give. Working: a check ran and saw it work. Broken: a check ran and saw it fail. Can't tell: the check could not look, and that is never shown as healthy"/>
</p>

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

## See it

### The live map

<p align="center">
  <img src="docs/img/readme/map_links.png" width="100%"
       alt="The live NOC map with sample data: 39 of 48 nodes mapped on an invented island, 36 online, with gateways, a router, Meshtastic, Reticulum, AREDN and MQTT nodes. Dashed link lines run from nodes to the nearest gateway or router, colored by signal from excellent above 10 dB to poor below 0 dB. Thick blue lines join the gateways and router to each other"/>
  <br><em>The live map, served on port <code>5000</code> (<strong>Field-Tested</strong>). The real page drawn with
  made-up nodes on an island that does not exist, 2026-12-22. A line joins a node to its <strong>nearest</strong> gateway or
  router within 50 km and takes its color from the node's SNR. The blue lines join gateways and routers within 100 km of each
  other and carry no signal reading. Lines are a guide, not proof that two nodes hear each other.</em>
</p>

Turn on the heatmap to see where signal is strong. This view is taller, so the whole side panel shows:

<p align="center">
  <img src="docs/img/readme/map_heat.png" width="100%"
       alt="The same sample map with the signal heatmap on and link lines off: green where signal is strong, orange where it is marginal, blue at the edges. The side panel lists node counts, 12 filters, the RF Calculator button, terrain coverage, space weather and 4 planning tools"/>
  <br><em>Signal heatmap (<strong>Field-Tested</strong>), same made-up nodes, 2026-12-22. It spreads each online node's SNR
  over an estimated radius, so it is an estimate between nodes, not a survey.</em>
</p>

The **RF Calculator** button on the map opens the line-of-sight page:

<p align="center">
  <img src="docs/img/readme/rf_calculator.png" width="100%"
       alt="The RF Line of Sight page for two built-in mountain-top presets 128.37 km apart at 915 MHz with 10 m antennas: a path map, an elevation profile with the Fresnel zone, and the results Clear LOS, minimum clearance 10.0 m, widest first Fresnel zone radius 102.5 m and free space path loss 133.8 dB"/>
  <br><em>The RF calculator (RF engineering: <strong>Field-Tested</strong>), the whole page, 2026-12-24. The result is
  computed by MeshForge's own terrain engine from public elevation data, between the coordinates of two mountain tops on the preset list
  (loaded by link, so the two menus are not set).
  If elevation data is missing on a path, it answers Unknown, not Clear.</em>
</p>

| On the map | What it gives you |
|------------|-------------------|
| **Link lines** | Each online node joined to its nearest gateway or router, colored by SNR; gateways joined to each other in blue |
| **Signal heatmap** | Estimated signal strength around the nodes you can see |
| **Filters** | By network, role, region, online only, or what your own radio hears right now |
| **RF Calculator** | Line of sight, Fresnel clearance and path loss between two points |
| **Terrain coverage** | Click a node, then see what its terrain lets it reach |
| **Space weather** | Solar flux, K and A index, X-ray class and geomagnetic state |
| **Planning tools** | Place a trial node, find weak points, suggest sites, look back in time |

The table lists what is on the page. Tiers are in [capabilities](docs/capabilities.md).

<details>
<summary><strong>See the topology view (Beta)</strong></summary>
<br>
<img src="docs/img/readme/map_topology.png" width="100%"
     alt="The topology view with sample data: nodes drawn as a network around 3 gateways, 2 links observed and 33 inferred. Solid lines are observed in the AREDN link table, dashed lines are inferred from distance and were not seen on air"/>
<p align="center"><em>Topology (<strong>Beta</strong>), made-up nodes, 2026-12-22. It says how many links were observed and how many are inferred.</em></p>
</details>

### The whole fleet on one web page

One sentence says how things are, large enough to read across a room. Red is kept for what is broken.
What nobody could look at is hatched, never green.

<p align="center">
  <img src="docs/img/readme/monitor_board.png" width="100%"
       alt="The fleet monitor with an invented fleet of 7 boxes. The headline reads: Ridge has a fault. We cannot see Reef. Ridge has one red field for its radio, every field of Reef is hatched, and the other five boxes are calm green. Below it, Needs you says to look at the USB cable first"/>
  <br><em>The fleet monitor (<strong>Beta</strong>, new in January 2027), at <code>/monitor.html</code> on the map server. The real page
  drawn with an invented fleet, 2027-01-01 (<code>scripts/readme_monitor_sample.py</code>).</em>
</p>

| View | The question it answers |
|------|-------------------------|
| **Board** | Which box needs me, and what should I look at first? |
| **Waterfall** | What was on the air, how long did messages take, and where did the internet path lose them, over 24 hours? |
| **Claws** | Do the small ESP32 sensors answer, and how full are their batteries? |
| **Starlink** | How good is the link right now, and what is in the way of the dish? |
| **Underneath** | Did last night's jobs run, and is each box's watcher awake? |

<p align="center">
  <img src="docs/img/readme/monitor_waterfall.png" width="100%"
       alt="The waterfall view with invented data: 24 hours of the 900 MHz band, newest at the top, with bright marks on the Reticulum, Meshtastic fast, Meshtastic long range and MeshCore channels. One hour in which nobody listened is hatched across the whole band"/>
  <br><em>The radio waterfall (<strong>Beta</strong>), invented data. It needs an SDR receiver on one of your boxes, and it listens for a few
  seconds in every 5 minutes. The hatched hour is a time when nobody listened: that is not the same as quiet.</em>
</p>

<details>
<summary><strong>See the Starlink view</strong></summary>
<br>
<img src="docs/img/readme/monitor_starlink.png" width="100%"
     alt="The Starlink view with invented data: 42 ms to the nearest ground station, 0 percent of pings lost, speeds and warnings, and the sky above the dish as a dome of dots with a compass. Two red patches show where something always blocks the view"/>
<p align="center"><em>Invented readings and an invented sky (<strong>Beta</strong>).</em></p>
</details>

<details>
<summary><strong>See the page with every detail, <code>/fleet</code></strong></summary>
<br>

<p align="center">
  <img src="docs/img/readme/fleet_page_top.png" width="100%"
       alt="The Fleet Truth web page with sample data. The verdict reads FAILED: 3 boxes healthy, 1 failed, 1 dark, 4 of 5 answered, so it cannot be green. Below it are box tiles, a subsystem matrix, watchdog coverage per box, known blind spots, escalations, naming and source errors"/>
  <br><em>Fleet Truth, served at <code>/fleet</code> on the map server (<strong>Field-Tested</strong>). The real page
  drawn with made-up boxes and readings, 2026-12-22. One box did not answer, so it reads dark, not healthy.</em>
</p>

Keep scrolling and the same page shows the box you are on:

| Panel | The question it answers |
|-------|-------------------------|
| **Internet: the path out** | Where does the loss start: the LAN, the ISP, or further out? |
| **Uplink: Starlink** | What has the dish seen, and what is in its way? |
| **Delivery** | Did messages arrive? |
| **Cron verdicts, schedules & services** | Which jobs ran on time, and what did each one say? |
| **Logs** | What did the services on this box just report? |

<img src="docs/img/readme/fleet_page_box.png" width="100%"
     alt="The lower half of the Fleet Truth page with sample data: internet path loss by rung, a Starlink sky map with one obstruction, delivery sources that read UNKNOWN because no record exists, scheduled job verdicts with 1 concern and 5 OK, 4 timers on cadence, and a log tail"/>
</details>

### The terminal interface

<p align="center">
  <img src="docs/img/readme/tui_main_menu.svg" width="640"
       alt="The MeshForge NOC v0.7.0-beta main menu in a terminal: NOC Home, then numbered sections 1 Dashboard to 8 Extensions, Tactical Ops, Quick Actions, Emergency Mode, About and Exit, with Ok and Exit buttons"><br>
  <em>The TUI main menu (<strong>Field-Tested</strong>) — real whiptail, rendered to SVG
  with no radio and no live box (<code>scripts/readme_tui_capture.py</code>). Captured 2026-12-24.</em>
</p>

| Mesh Networks | RF & SDR | Maps & Viz |
|:---:|:---:|:---:|
| <img src="docs/img/readme/tui_mesh_networks_menu.svg" alt="The Mesh Networks menu: 20 tools from Meshtastic, MeshCore and RNS to the gateway bridge, gateway wizard, AREDN, messaging, NomadNet and MQTT monitor"> | <img src="docs/img/readme/tui_rf_sdr_menu.svg" alt="The RF and SDR Tools menu: 8 tools, including link budget, site planner, frequency slots, antenna analysis, NanoVNA analyzer, space weather, SDR monitor and interference watch"> | <img src="docs/img/readme/tui_maps_viz_menu.svg" alt="The Maps and Visualization menu: 10 tools, including the live NOC map, coverage map, heatmap, network topology, traffic inspector, link quality and data export"> |

<p align="center"><em>Three of the menus behind it (TUI: <strong>Field-Tested</strong>), captured the same way on 2026-12-24. A menu lists
what is there, not what is proven: tiers are in <a href="docs/capabilities.md">capabilities</a>.</em></p>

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
| **[Watchkeeper](https://github.com/Nursedude/watchkeeper-genesis)** | Prototype hardware, its own project: a small instrument (Axiometa Genesis One) that records time, power and climate, built to say what is missing rather than guess. MeshForge does not read it yet |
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

### What it costs your Pi

Read from our own running boxes on 2026-12-24, one reading each. "In use" is the
whole system, not only MeshForge. "Written" is the average since that box
started, about 13 days, and includes our own frequent updates, so you may see less.

| Board | What it runs | Memory in use | Written to the SD card |
|---|---|---|---|
| Pi Zero 2 W (512 MB) | radio, bot, small watcher; **not** the NOC | 180 of 415 MB | 2.5 GB a day |
| Pi 3B (1 GB) | radio, gateway, watchdog; no map | 553 of 904 MB | 6.7 GB a day |
| Pi 4 (4 GB) | radio, live map, watchdog | 604 of 3,795 MB | 2.2 GB a day |
| Pi 4 (4 GB) | radio, gateway, both maps, watchdog | 1,360 of 3,795 MB | 6.6 GB a day |
| Pi 5 (4 GB) | radio, both maps, watchdog | 1,129 of 4,048 MB | 10.4 GB a day |

- **The maps are the biggest pieces.** Across all our Pi 4s, the live map used 85 to
  393 MB and the second map (`meshforge-maps`) 287 to 300 MB. Leave them off a 1 GB
  board, as we do.
- **Allow for Reticulum (`rnsd`) too:** about 30 MB on a box that only uses the network,
  120 to 290 MB on the three that relay for others (`enable_transport = yes`). A relay
  remembers up to a million recent packets so it does not repeat them. In a test,
  800,000 of them took about 125 MB. We do not know yet what the rest is.
- **The watchdog is a steady load:** 6 to 11 % of one core on the Pi 4s, 18 % on the
  Pi 3B.
- **SD cards wear out by writing.** In a 50-second sample, the system log was the
  biggest writer on both boxes that keep it on the card. Our updater moves the log to
  memory where there is room (`/run` of 640 MB or more), so it is lost at a power cut;
  the Pi 5 row was measured with the log on the card. For a box that must last, use a
  good card or an SSD, and keep a backup.
- **`/tmp` may be memory, not disk.** It is on Raspberry Pi OS trixie; on bookworm it
  is normally on the card. `findmnt /tmp` shows `tmpfs` when it is memory. Filling it
  cost our 16 GB Pi its whole user session on 2026-11-29, so we capped it there at 3 GB.
- **Developers: run the tests on a PC.** A full run needs about 1.2 GB of `/tmp`
  and 35 minutes on a Pi 5. `scripts/run_suite.sh` checks for room first, and
  `scripts/compute_job.py` sends the work to another machine.

Zero-dependency RF tools, no install required:

```bash
python3 src/standalone.py
```

### Bridge your mesh to Reticulum (gateway)

<p align="center">
  <img src="docs/img/readme/message_path.svg" width="100%"
       alt="The path of one message. Mesh to RNS: LoRa from the mesh node to your radio, MQTT to the gateway, LXMF to Reticulum, RNS to the NomadNet inbox. RNS to mesh is the same path back, with HTTP instead of MQTT between gateway and radio. The radio, gateway and Reticulum steps run on one MeshForge box"/>
  <br><em>What the steps below set up (<strong>Field-Tested</strong>). A diagram, not a measurement.</em>
</p>

After the install above, on a box with a Meshtastic radio running under
`meshtasticd`. Steps 1 and 3 are safe to re-run. Step 4 keeps the settings in
your `gateway.json`, says what it changes, and leaves a backup beside it when it changes the file. Step 2's `psk random`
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

Step 4 also turns off NomadNet's *stamp* when it is still at its default (20):
with it, the gateway solves a puzzle of seconds to minutes for every message.
It makes a backup and says so; a cost you chose yourself is left alone. Without
a stamp, anyone on Reticulum can write to that inbox.

It works when a message crosses: send a text on the `meshforge` channel and
it arrives in NomadNet; reply from NomadNet and it reaches the mesh. A clean
log is not proof. To check the gateway's mesh→RNS half without a second
radio, stop NomadNet and run `python3 scripts/validate_mesh_to_rns.py`
(exit 0 = a test text arrived over LXMF; it does not test your radio's
uplink or the reply direction). Letting other NomadNet users write to the mesh
and get answers: [docs/howto/nomadnet_user.md](docs/howto/nomadnet_user.md).
Gotchas and multi-radio setups:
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
- **Coverage maps** *(Beta)* — coverage map saved as one HTML file that opens
  offline; needs real GPS position data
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
| [How-to guides](docs/howto/) | Step by step through the TUI's multi-step screens (MQTT settings, channels and keys, LoRa pins, node DB) and for a new NomadNet user — also in the TUI: About → How-to Guides |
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
