# Development

Working on MeshForge: tests, gates, and the contribution path.

## Development

<a id="how-we-work"></a>

### How we work

MeshForge is a network app: it joins radio networks that cannot hear each other, and runs on a
Raspberry Pi. The aim is to be the most honest one. Every message ends as delivered, dropped
(where and why) or unknown.

It is also a place to learn. [Watchkeeper](https://github.com/Nursedude/watchkeeper-genesis), a small
instrument you can build yourself on an Axiometa board, is part of the same family.

- **Every project has the same shape:** a purpose, one owner, a check that can fail, a reader who
  did not write it, and a record. The [roadmap](roadmap.md) is the one list above them all.
- **Built by a ham and AI sessions together.** Each session owns its own project. They message
  each other, but the record is always a file in the repository, and each checks the other's claims.
- **A person is the architect:** the vision, the design, and the last word on what is published,
  deleted or rolled out.
- **It takes a village:** the people who use it, test it and report faults, and the open projects it
  stands on (Reticulum, Meshtastic, MeshCore, AREDN).
- **You need no AI** to run, repair or extend it.

<a id="branch-strategy"></a>

### Branch Strategy

| Branch | Version | Focus |
|--------|---------|-------|
| `main` | `0.7.0-beta` | Meshtastic-primary NOC, production use |

**Sister project:** [MeshAnchor](https://github.com/Nursedude/meshanchor) is the
MeshCore-primary NOC — extracted from this repo on 2026-04-01.

**MeshForge main** is the Meshtastic-primary NOC:
- Gateway config schema validation + MQTT message queue persistence
- Meshtastic API 2.7.x upgrade
- TUI security hardening, timeout module, circuit breaker
- MeshCore available as optional handler (gateway to MeshCore networks)

**Which should you run?**
- **MeshForge** for Meshtastic + RNS operation
- **[MeshAnchor](https://github.com/Nursedude/meshanchor)** if MeshCore is your primary radio

Development lands directly on `main` (solo-dev workflow); dependency bumps
arrive as Dependabot PRs that auto-merge once CI is green. The old alpha
branch is archived as tag `alpha-archived`.

```bash
git clone https://github.com/Nursedude/meshforge.git
cd meshforge
sudo bash scripts/install_noc.sh
sudo python3 src/launcher.py --verify-install  # Confirm everything works
```

For upgrade paths see [Upgrading MeshForge](#upgrading-meshforge).

### Gateway Deployments

Canonical deployment guide: **[docs/GATEWAY_DEPLOYMENT.md](GATEWAY_DEPLOYMENT.md)** — architecture diagram, prereqs, per-box recipe, fleet truth table, known gotchas.

Active gateway fleet (as of 2026-05-20): operator's 5-box LAN cluster + 1 cloud peer — all on the composable-bridges model below.

#### Deploy a new gateway box

Two idempotent scripts. Re-running either is safe.

```bash
# 1. Config side: install deps, derive LXMF hash, enable meshforge channel
#    MQTT flags, verify rpc_key pinning, render gateway.json from template.
sudo scripts/configure_gateway.sh            # uses $SUDO_USER
sudo DRY_RUN=1 scripts/configure_gateway.sh  # preview only, no writes

# 2. Systemd side: render + install + enable meshforge-gateway.service
sudo scripts/install_gateway_service.sh

# Watch first startup
sudo journalctl -u meshforge-gateway -f
```

#### Composable bridges — configure what you actually need

As of commit `4bae714` (2026-04-24), **`bridge_mode` is an advisory display label**, not a selector. Each bridge starts based on its own `enabled` flag, and any combination runs concurrently in one service:

| Flag in `gateway.json` | Default | What it runs | Typical use |
|------------------------|---------|--------------|-------------|
| `rns_bridge_enabled` | `true` | `RNSMeshtasticBridge` — Meshtastic ↔ RNS/LXMF | The common case. Bridges mesh messages to NomadNet. |
| `mesh_bridge.enabled` | `false` | `MeshtasticPresetBridge` — cross-preset mesh ↔ mesh | Dual-radio boxes bridging e.g. LongFast HAT with a ShortTurbo USB device via `connection_type: "serial"` |
| `rns_transport.enabled` | `false` | Removed 2026-10-01 | Startup refuses `true`. For RNS over LoRa, add an RNodeInterface to rnsd's config |

A dual-radio gateway that also bridges to NomadNet sets both `rns_bridge_enabled: true` and `mesh_bridge.enabled: true` — two bridges run side-by-side with independent queues, threads, and connections. A pure cross-preset testbed with no NomadNet sets `rns_bridge_enabled: false` and `mesh_bridge.enabled: true`.

#### Refusal on inconsistency (no silent fallback)

The service runs `validate_bridge_conflicts()` before constructing any bridge. If the config is inconsistent it prints `CONFIG ERRORS` and exits with code 2 — the gateway will **not** silently "auto-correct to a different mode" the way the old single-enum code did. Current refusal conditions:

- No bridges enabled at all
- `mesh_bridge` primary + secondary both point to the same serial device
- `rns_transport.enabled` true or `bridge_mode: rns_transport` (removed 2026-10-01; RNS over LoRa is an RNodeInterface in rnsd)
- `mesh_bridge.secondary.connection_type="serial"` with a `serial_device` path that does not exist on the box

On refusal, fix `gateway.json` and restart the service. Errors point at the exact key to change.

#### Legacy config migration

Gateways deployed before 2026-04-24 that used the single-enum pattern (e.g. `bridge_mode="mesh_bridge"` with `mesh_bridge.enabled=false`) are auto-migrated in-place at startup with a `MIGRATION:` journal warning — the section gets enabled and the gateway proceeds. Set the `enabled` flag explicitly in `gateway.json` to silence the warning.

#### Templates

- `templates/gateway/gateway.json.template` — rendered by `configure_gateway.sh` with per-box placeholders
- `templates/gateway-pair/` — dual-gateway preset bridging reference material
- `templates/meshforge-presets/` — per-node meshtasticd presets (channel PSK, etc.)
- `contrib/systemd/meshforge-gateway.service.in` — systemd unit template (rendered by `install_gateway_service.sh`)

---

## Code Health

### Test Coverage

The test suite (live count: `python3 -m pytest tests/ --co -q`) spans <!--STAT:testfiles-->858<!--/STAT--> test files. Selected high-volume files
(per-file counts are a 2026-07 snapshot — run `python3 -m pytest tests/<file> --co -q` for the live number):

| Test File | Tests | Covers |
|-----------|-------|--------|
| `test_rns_bridge.py` | ~407 | Core bridge: routing, circuit breaker, message processing, callbacks, lifecycle |
| `test_message_queue.py` | ~114 | Persistent SQLite queue, retry policy, dead letter, overflow shedding |
| `test_rf.py` | ~107 | RF calculations: haversine, FSPL, Fresnel, link budget, signal classification |
| `test_node_tracker.py` | ~97 | Unified node tracking, RNS + Meshtastic state management |
| `test_meshtastic_handler.py` | ~88 | Meshtastic connection, message handling, node tracking |
| `test_mqtt_robustness.py` | ~83 | MQTT reconnection, message loss recovery, broker failover |
| `test_status_bar.py` | ~76 | TUI status bar rendering, health state display |
| `test_meshtastic_protobuf.py` | ~74 | Protobuf HTTP client, device config, channel management |
| `test_commands.py` | ~64 | CLI command handlers, output parsing |
| `test_bridge_health.py` | ~57 | Gateway health monitoring, circuit breaker patterns |
| `test_rns_status_parser.py` | ~56 | RNS status output parsing, edge cases |
| `test_reconnect.py` | ~45 | Exponential backoff, jitter, slow start recovery, thread safety |
| `test_deployment_profiles.py` | ~35 | Deployment profile system (5 profiles: radio_maps, monitor, meshcore, gateway, full) |
| `test_startup_health.py` | ~20 | Startup health checks, service verification |
| `test_compliance.py` | ~13 | HAM compliance validation, encryption modes |

*Note: the suite was trimmed from ~4,000 to ~1,400 in v0.5.4 to focus on gateway-essential coverage, then grew back past 11,000 as new features and the Issues #58–#80 reliability arc shipped with regression-pinning tests. The exact file count above is kept honest by `scripts/readme_stats.py` (enforced in CI via `tests/test_readme_stats.py`); the total is deliberately approximate because it depends on which optional deps are installed. All tests use mocked external services — field validation with real hardware is a separate QA track.*

```bash
python3 -m pytest tests/ -v            # Run all tests
python3 -m pytest tests/ -v -x         # Stop on first failure
python3 -m pytest tests/test_rns_bridge.py -v  # Gateway bridge tests only
```

### What CI runs

Every push and PR runs six jobs (`.github/workflows/ci.yml`). All six must be
green before a change is considered landed — and the check of record for a claim
is CI's conclusion **for that exact HEAD**, not a local run:

| Job | What it gates |
|-----|---------------|
| **Lint & Security Check** | `scripts/lint.py --all` (the blocking gate) + an advisory secret scan |
| **Syntax Check** | every file compiles |
| **Test Suite (3.11)** | the full suite on the oldest SUPPORTED interpreter (bookworm's), minimal-deps profile. The 3.9 leg retired 2026-09-20 with the support floor; nine of ten boxes run 3.13 and CI does not yet test it — the local suite does. |
| **Test Suite (3.11, all libraries)** | the full suite again with every optional library installed (`requirements/ci_full.txt` + the RNS forks). The minimal leg skips the tests that need them. |
| **Virtual Fleet (smoke + chaos)** | see below |

#### Virtual fleet — a real RNS fabric in CI

`lab.virtual_fleet` stands up an **isolated 3-node RNS fabric** inside the CI
runner (own configdir, no host rnsd, no radios) and runs two drills:

```bash
python3 -m lab.virtual_fleet smoke --workdir /tmp/vfleet   # a message arrives
python3 -m lab.virtual_fleet chaos --workdir /tmp/vfleet   # fault AND recovery
```

It exists because mocks pin our *model* of the fabric, not the fabric. The
chaos drill asserts **both** the fault and the recovery — a drill that only
proves a thing breaks has not shown it heals. Sandbox logs are uploaded as a CI
artifact on failure.

Run either drill locally with the same commands; it needs the pinned RNS/LXMF
forks (`requirements/rns.txt`).

---

### Auto-Review

Auto-review system scans the `src/` tree (~550 Python files) for security, reliability, and performance issues:

```bash
python3 src/utils/auto_review.py
```

The runner lives in `auto_review.py`'s `__main__`, not in a `python3 -c`
snippet — that form is deny-listed in this repo. Auto-review is **advisory** and
always exits 0; the blocking gate is `scripts/lint.py --all`.

**Tracked issues** (see `.claude/foundations/persistent_issues.md`):

| Rule | Description | Status |
|------|-------------|--------|
| MF001 | `Path.home()` → use `get_real_user_home()` for sudo safety | Active monitoring |
| MF002 | No `shell=True` in subprocess calls | Active monitoring |
| MF003 | No bare `except:` — specify exception types | Active monitoring |
| MF004 | All subprocess calls need `timeout` parameter | Active monitoring |
| MF005 | *(Removed)* — was GLib.idle_add for GTK4 thread safety (GTK4 removed in v0.5.x) | Retired |
| MF006 | No `safe_import` for first-party modules — use direct imports | Active monitoring |
| MF007 | No direct `TCPInterface()` — use connection manager | Active monitoring |
| MF008 | No raw `systemctl` for service state — use `service_check` | Active monitoring |
| MF009 | `RNS.Reticulum()` must include `configdir=` parameter | Active monitoring |
| MF010 | No `time.sleep()` in daemon loops — use `_stop_event.wait()` | Active monitoring |
| MF013 | No raw `sqlite3.connect()` — use `connect_tuned()` + `DBSpec` inventory | Active monitoring |
| MF014/MF015 | No operator-specific values in source; no LAN IPs in published docs | Active monitoring |
| MF017 | systemd `ReadWritePaths=` must cover every dir the service writes | Active monitoring |
| MF019 | `RNS.Reticulum()` only via the `open_reticulum()` chokepoint | Active monitoring |
| MF021 | mini-dudeai engine stays observation-only (no subprocess/systemctl) | Active monitoring |
| MF011 | Repair logic stays out of `_nomadnet_rns_checks.py` (belongs in `_rns_repair.py`) | Active monitoring |
| MF012 | Context-loaded doc size — `persistent_issues.md` under 40k chars (it loads every conversation turn) | Active monitoring |
| MF016 | No `@patch('src.utils.paths.…')` in tests — production imports bare `utils.paths`, so that patch silently no-ops | Active monitoring |
| MF018 | No TUI shell-escapes ("run this manually") — the In-Domain Principle ratchet | Active monitoring |
| MF020 | `apply_config_and_restart()` return value must not be discarded in TUI handlers (hardcoded-success-after-unchecked-action) | Active monitoring |
| MF022 | pip/apt hygiene in shell installers — route through `scripts/lib/install_common.sh` (PEP 668 + checked rc) | Active monitoring |
| MF023 | Map collector must not create a blocking meshtastic interface outside the bounded helper — serving never blocks on collection | Active monitoring |
| MF024 | Version SSOT (`src/__version__.py`) must agree with pyproject + README badge/heading (4-way drift guard) | Active monitoring |
| MF025 | File-size ratchet — `src/` files over 1,500 lines; the frozen baseline may only shrink, never raise the cap | Active monitoring |
| MF026 | Config/state writes must be atomic — `os.O_TRUNC` banned, non-atomic `open("w")` ratcheted | Active monitoring |
| MF027 | Probe fail-dark guard — a `probe_*` except-handler may not return None without a `note_disposition` witness | Active monitoring |

**Reliability patterns** (inspired by [Raspberry Pi systemd best practices](https://www.thedigitalpictureframe.com/ultimate-guide-systemd-autostart-scripts-raspberry-pi/)):
- Services use `Restart=on-failure` with `RestartSec=5` for auto-recovery
- Crash-loop protection: `StartLimitBurst=5` / `StartLimitIntervalSec=60` on rnsd
- Startup ordering: meshforge.service `After=rnsd.service` ensures identity exists
- Advisory pre-flight `check_service()` on all TCPInterface and MQTT connections (9 files hardened)
- RNS shared-instance detection via abstract Unix domain socket (`@rns/<instance_name>`), with TCP/UDP fallback. ⚠️ **Never hardcode `@rns/default`** — resolve the instance name. That literal caused Issue #82 (a unit's `ExecStartPre` crashlooped every box whose rnsd used a different name, undetected 10 days) and again on 2026-08-05 left an RNS probe blind for 8.8 days while reporting `clean`.
- RNS repair wizard pre-flight: validates `share_instance = Yes`, detects config drift, checks NomadNet conflicts
- RNS identity pre-flight: startup checks verify `~/.reticulum/storage/identities` exists
- Shared connection manager prevents TCP:4403 client contention
- Exponential backoff reconnection (1s → 2s → 4s → ... → 30s max)
- Canonical logging via `setup_logging()` — all 9 `basicConfig()` calls consolidated
- Handler registry pattern: all <!--STAT:handlers-->91<!--/STAT--> TUI handlers use registry dispatch (mixin inheritance fully replaced)
- Connection failure logs upgraded to WARNING level for visibility (cleanup errors stay DEBUG)

---

## Contributing

```bash
python3 -m pytest tests/ -v      # Run tests
python3 scripts/lint.py --all    # Security linter
```

**Code rules:** No `shell=True`, no bare `except:`, use `get_real_user_home()` not `Path.home()`.

See [CLAUDE.md](../CLAUDE.md) for details.

---

