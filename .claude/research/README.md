# MeshForge Research Documents

> Technical research, integration notes, and deep-dives for MeshForge development.

## Contents

### Core Integration Research

| Document | Description |
|----------|-------------|
| `dual_protocol_meshcore.md` | Dual-Protocol Mesh: Meshtastic <> MeshCore bridge research (Alpha) |
| `meshcore_proxy_analysis.md` | MeshCore-Meshtastic-Proxy firmware analysis for reliability patterns |
| `rns_comprehensive.md` | Complete Reticulum/RNS protocol documentation |
| `rns_complete.md` | RNS configuration and setup guide |
| `rns_integration.md` | RNS integration patterns for MeshForge |
| `rns_gateway_windows.md` | Windows-specific RNS gateway setup |

### Feature Integration

| Document | Description |
|----------|-------------|
| `xtoc_integration.md` | XTOC/XCOM tactical operations features, X1 protocol, integration roadmap |
| `hamclock_complete.md` | HamClock/NOAA API and integration (NOAA primary, HamClock optional) |
| `hamclock_decoupling.md` | HamClock decoupling session notes |
| `aredn_integration.md` | AREDN mesh network integration research |
| `meshforge_enhancement_todos.md` | Prioritized enhancement TODOs from proxy analysis |

### Meshtastic Technical Notes

| Document | Description |
|----------|-------------|
| `meshtastic_js_api.md` | Meshtastic JavaScript API reference |

### RF & Physical Layer Research

| Document | Description |
|----------|-------------|
| `measured_routing_2026_12_29.md` | Who else measures route choice; what BIC-6 takes from HERMES |
| `lora_physical_layer.md` | LoRa PHY deep-dive: CSS modulation, SNR limits, link budget |
| `semtech_official_reference.md` | Official Semtech LoRa reference data |

### Tools & Planning

| Document | Description |
|----------|-------------|
| `maps_double_tap.md` | Maps vision & task breakdown |
| `gateway_setup_guide.md` | Gateway configuration guide (**SUPERSEDED 2026-06-04** — pre-mesh_bridge era; see `docs/GATEWAY_BRIDGE_CONFIG_GUIDE.md` + `docs/gateway_config_templates/`) |
| `firmware_viability.md` | Firmware compatibility analysis |

### Architecture & Design

| Document | Description |
|----------|-------------|
| `nginx_reliability_patterns.md` | NGINX patterns for MeshForge reliability |
| `local_mqtt_architecture.md` | Local MQTT bridging design |
| `uconsole_portable_noc.md` | uConsole portable NOC design |
| `fleet_architecture_2026_06_03.md` | Full fleet diagnosis: per-box roles, routing/messaging/telemetry/RF/transport map, gateway-cornerstone verdict, federation+cloud flow, 4-theme roadmap. +2026-06-04: Theme-A shipped, dual-radio/downlink data plane (§7.6), live config matrix + drift findings (§7.7) |
| `dudeclaw_second_brain_2026_06_17.md` | **Deep-research findings** (workflow `wf_0e34d5bd-51a`, 21/25 claims 3-vote-verified) for the dude-claw second-brain arc: autonomy ladder = Run-Time Assurance/Simplex (verified filter, not "trust the agent"); edge/brain split (guardrail migrates to the edge); cited power budget (ESP32-S3+WiFi dominant, GPS near-free, LoRa-TX = 1A peak); DTN/BPv7 solo mode (Pi-tier only); 3T cyber-physical naming. Answers the kickoff `.claude/plans/dudeclaw_second_brain_2026_06_18.md` |

### Session Notes

| Document | Description |
|----------|-------------|
| `session_rns_address_in_use.md` | RNS address-in-use troubleshooting session |
| `pytest_exit_status_flap_2026_07_28.md` | pytest exits 0 while reporting a failure (~50% of full-suite runs, byte-identical output). Its own `sessionfinish` hook says `TESTS_FAILED: 1` — the status is lost in CPython shutdown, where ~25 leaked non-daemon `ThreadPoolExecutor` workers are joined. Heisenbug: instrumentation suppresses it. 6 hypotheses refuted by measurement; cure is consumer-side (no gate may trust an exit code alone) |

| `host_memory_caps_and_watchdog_2026_07_24.md` | Three lessons from reset #8 and the self-inflicted outage 100 min later: never pair `MemoryHigh` (throttles BY generating reclaim pressure) with systemd-oomd's `ManagedOOMMemoryPressure=kill` (fires ON it) — one implicit shared signal, and oomd kills a whole SCOPE where `MemoryMax` kills one PROCESS; verify a cap at the cgroup FILE, never `systemctl show` (which read `MemoryHigh=infinity` while `memory.high` held 7 GB); and `system.conf` drop-ins merge in LEXICAL order across ALL directories, so a vendor `40-` file beats a local `10-` one (`/etc` outranks `/usr/lib` only for the SAME filename) — read `RuntimeWatchdogUSec` and re-exec, never reload. Includes the cap-viability test (window < 2x = no safe value) |

| `map_wedge_classes_2026_05_22.md` | `http_local_unresponsive` on :5000 has SIX different causes sharing one symptom, so the useful knowledge is which class this one is. The GIL-bound serialization class (#70/#71): `json.dumps`+`gzip.compress` hold the GIL for seconds on a 24–47 MB body, federation polls queue behind it and `/healthz` misses the watchdog's 2 s probe — nothing deadlocked, the process just cannot answer. Cure is caching the SERIALIZED BYTES with single-flight rebuild (a data cache does NOT fix it; geojson already had one). ⚠️ All known instances are cured, so a NEW wedge is a NEW class — includes the differential table against fd leak (#73), RNS wedge, `TCPInterface` leak (#75), dead probe (#76) and collect-coupling, plus the two lint/guard-pinned invariants |
| `landscape_2026_11_04.md` | Three peers read 11-04 (CoreScope, mesh-api, AMMB): two more projects already relay Meshtastic↔MeshCore text and CoreScope owns MeshCore observer analytics, so the defensible ground is RNS/LXMF as the hub + per-leg delivery truth. Full rows + the four proposed CoreScope items (MC-OBS, HI-OBS, CS-READ, CS-ISSUE — operator to place); ROADMAP "Why we win" points here |
| `corescope_cs1_2026_11_18.md` | CS-1 from pinned source: companion 0x88 → meshcoretomqtt shape → CoreScope ingest unchanged (v3.18.0); what must change on meshanchor-server (no container runtime, bundled mosquitto/Caddy, packet retention unset, 0x88 drops > 173 B); lab hardware options; what our domain adds to the Hawaii community. Places MC-OBS/HI-OBS/CS-READ as ROADMAP CS-1 |
| `hawaii_mesh_channels_rf_2026_11_16.md` | Why inter-island links seemed worse, and what four public channels cost on one frequency. Suspects ranked by the fingerprint each leaves at BOTH ends: lost relays after Hurricane Lala, delivery that was MQTT all along, a split fleet; weather and the solar cycle ruled out by physics. Ends in 11 actions, first a relay census |
| `meshtastic_2m_vhf_2026_11_14.md` | Meshtastic on 2 m and firmware 2.8: what merged, what the US rules seem to allow (BELIEVED), what breaks here. The evidence behind ROADMAP FW28-0 and the checklist for leaving 2.7.26; the 2.8.2 tag ships a remote shell switched on |
| `cardputerzero_cardmesh_2026_11_16.html` | CardputerZero + Cap LoRa-1262 as a MeshForge box, a pocket screen or a carried witness. Lesson: take radio presets from upstream (our Femtofox pins are wrong), and check what a preset cannot say (power rail, gate) |

---

*<!--STAT:researchdocs-->66<!--/STAT--> research documents. Updated 2026-12-26.*
