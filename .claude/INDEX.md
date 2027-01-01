# MeshForge Documentation Index

Quick navigation for AI assistants. Load only what you need.

## Priority Order (Read First)

1. **CLAUDE.md** (root) - Primary instructions, ALWAYS read
2. **foundations/persistent_issues.md** - Known bugs & fixes
3. **foundations/domain_architecture.md** - Core vs Plugin model

## By Topic

### Architecture & Foundations
| File | Purpose |
|------|---------|
| `foundations/domain_architecture.md` | Core vs Plugin, privilege separation |
| `foundations/meshforge_ecosystem.md` | Every repo and fork, who owns what, how they connect |
| `foundations/bridge_contract_matrix.md` | **Bridge SSOT** — per edge: kept / lost / translated + pinning test; findings F1–F13 |
| `foundations/tui_architecture.md` | Handler registry pattern, DialogBackend, adding features |
| `foundations/ui_design_decisions.md` | TUI design principles |
| `foundations/web_ui.md` | **Every web screen: one look, the full list, order of work** (read before touching a page) |
| `foundations/persistent_issues.md` | Recurring bugs & resolution patterns |
| `foundations/persistent_issues_archive.md` | Resolved issues (historical) |
| `foundations/ai_principles.md` | Human-centered design philosophy + AI interface guidelines |

### Active Development
| File | Purpose |
|------|---------|
| `plans/TODO_PRIORITIES.md` | Current task priorities & branch strategy |
| `plans/missing_features.md` | TUI features gap tracker |

### RNS/Gateway Research
| File | Purpose |
|------|---------|
| `research/rns_comprehensive.md` | RNS protocol deep dive |
| `research/rns_complete.md` | RNS configuration guide |
| `research/rns_gateway_windows.md` | Windows RNS gateway setup |
| `research/gateway_setup_guide.md` | Gateway configuration guide (**SUPERSEDED 2026-06-04** — see `docs/GATEWAY_BRIDGE_CONFIG_GUIDE.md`) |
| `../docs/GATEWAY_BRIDGE_CONFIG_GUIDE.md` | Gateway/bridge config variants (standalone, fleet roles, dual-radio, LAB flags) + validated templates in `docs/gateway_config_templates/` |
| `research/gateway_scenario_analysis.md` | Gateway deployment scenarios |

### MeshCore (now an optional gateway handler on `main`; sister NOC: MeshAnchor)
| File | Purpose |
|------|---------|
| `research/dual_protocol_meshcore.md` | MeshCore bridge research |
| `research/meshcore_proxy_analysis.md` | MeshCore reliability patterns |

### RF & Physical Layer
| File | Purpose |
|------|---------|
| `research/lora_physical_layer.md` | LoRa PHY deep-dive |
| `research/semtech_official_reference.md` | Official Semtech LoRa reference |

### Integration & Infrastructure
| File | Purpose |
|------|---------|
| `research/hamclock_complete.md` | HamClock/NOAA integration |
| `research/hamclock_decoupling.md` | HamClock decoupling design |
| `research/local_mqtt_architecture.md` | MQTT bridging design |
| `research/aredn_integration.md` | AREDN mesh integration |
| `research/nginx_reliability_patterns.md` | Reliability patterns |
| `research/xtoc_integration.md` | XTOC/tactical interop |
| `research/meshtastic_js_api.md` | Meshtastic JS API reference |
| `research/maps_double_tap.md` | Map feature research |
| `research/session_rns_address_in_use.md` | RNS address conflict resolution |
| `research/firmware_viability.md` | Firmware flashing viability |
| `research/meshforge_enhancement_todos.md` | Enhancement backlog |
| `export/MESHFORGE_INTEGRATION.md` | MQTT integration guide (ecosystem) |

### Hardware
| File | Purpose |
|------|---------|
| `hardware/clockworkpi.md` | ClockworkPi DevTerm/uConsole |
| `research/uconsole_portable_noc.md` | Portable NOC design |

### Plans
| File | Purpose | Status |
|------|---------|--------|
| `plans/TODO_PRIORITIES.md` | **Current task priorities & branch strategy** | Active — start here |
| `ROADMAP.md` | **Roadmap SSOT** — identity, competition, best-available-route gap, Now/Next/Later | Active |
| `ROADMAP.md` | the domain's one roadmap (v1.0 criteria in "1.0 = these checks pass"; `plans/v1.0_roadmap.md` deleted 2026-10-22) | Active |
| `plans/strategic_improvements.md` | Tiered improvement roadmap (Sprints A-C done) | Active |
| `plans/missing_features.md` | TUI features gap tracker (most now have handlers) | Needs QTH testing |
| `plans/noc_test_plan.md` | Lab infrastructure & testing procedures | Reference |
| `plans/qth_test_checklist.md` | Field testing checklist (updated for TUI) | Reference |
| `plans/deferred-issues.md` | Deferred GitHub issues (1 of 3 completed) | Active |
| `plans/branch_convergence_guide.md` | main ↔ alpha merge strategy (single-branch model since 2026-04-19) | Reference |
| `plans/meshanchor_split_plan.md` | MeshCore sister-repo extraction (executed 2026-04-01) | Reference |

### Knowledge & Context
| File | Purpose |
|------|---------|
| `dude_ai_university.md` | Project vision, self-healing principles, plugin & Dude AI architecture |

## Directories

- **agents/** - Agent definitions (3 files)
- **archive/** - Historical documents (postmortems, articles, session notes, old audits). Not loaded by default.
- **commands/** - Slash command definitions (6 files)
- **export/** - Integration guides (1 file)
- **foundations/** - Core principles (9 files)
- **hardware/** - Device-specific docs (1 file)
- **plans/** - Implementation plans (10 files)
- **research/** - Technical research (21 files)
- **rules/** - Security & testing rules (2 files)
- **skills/** - Custom skill definitions (1 dir)
- **ui/** - UI patterns (1 file)

## Quick Lookups

**Path.home() bug?** -> `foundations/persistent_issues.md#issue-1`
**Service not starting?** -> `foundations/persistent_issues.md#issue-3`
**Core vs Plugin?** -> `foundations/domain_architecture.md`
**Large file guidelines?** -> `foundations/persistent_issues.md#issue-6`
**safe_import rules?** -> `foundations/persistent_issues.md#issue-5`

---
*Updated: 2026-04-24. 63 active files; ~30 archived. Project at v0.5.7-beta, 3,460 tests.*
*GTK refs preserved as historical context only — TUI is the sole interface.*
