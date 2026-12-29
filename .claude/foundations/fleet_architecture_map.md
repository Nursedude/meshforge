# MeshForge Fleet Architecture Map — the hub, its legs, and how to reproduce it

> **Purpose**: one picture of how a MeshForge box is shaped, expressed so it can
> be **reproduced via the TUI with variations** (the Session-C feature). Pairs a
> human map (this file) with a machine-readable catalog (`docs/fleet_presets.yaml`).
> Live per-box snapshot detail lives in `.claude/research/fleet_architecture_2026_06_03.md`;
> this file is the *reproducible model*.
>
> Created 2026-06-24 (Session B of the gateway-dedup/reliability + fleet-map arc).

---

## 1. The model: meshforge is the hub; protocols are legs

```
                 ┌─────────────── meshforge (the hub) ───────────────┐
   Meshtastic ──▶│  PhoneAPI :4403 · MQTT bridge · mesh_bridge        │──▶ RNS / LXMF
   (ST, MQTT)    │  canonical_message · dedup(×5) · retry queue       │   (LF)
   MeshCore  ──▶ │  circuit breakers · bounded_rpc · delivery_counters│──▶ MeshCore
   AREDN src ──▶ │  watchdog probes                                   │──▶ (broadcast/DM)
                 └───────────────────────────────────────────────────┘
```

Every gateway box is the same hub code. What differs box-to-box is **two axes**:

> **A box's identity = (fleet ROLE) × (gateway.json bridge LEGS)**

- **Role** — *which systemd units run.* Source of truth: `docs/fleet_roles.yaml`
  (7 roles). Applied by `scripts/provision_role.py` (diff/enable/disable/mask vs the
  live systemd state via the `service_check` SSOT). A role is the difference between
  "this box bridges" (`meshforge-gateway: enabled`) and "this box only collects"
  (`meshforge-gateway: disabled`).
- **Legs** — *which protocols the bridge daemon wires.* Source of truth:
  `gateway.json` (rendered by `scripts/configure_gateway.sh` from
  `templates/gateway/gateway.json.template`). Each leg is an independently
  toggleable block: `rns_bridge_enabled` (RNS/LXMF), `mqtt_bridge.json_enabled`
  (Meshtastic MQTT ingest), `mesh_bridge.enabled` (dual-radio Meshtastic↔Meshtastic),
  `meshcore.enabled`. (`rns_transport` was removed 2026-10-01 — RNS over LoRa is an
  RNodeInterface in rnsd.) `bridge_mode` is an advisory label.

AREDN is a **data-source** overlay (map/telemetry ingest via `map_settings.json`
`aredn_node_ips`), not a gateway bridge leg.

---

## 2. The roles (from `fleet_roles.yaml`)

| Role | Singleton | `meshforge-gateway` | What it is |
|---|---|---|---|
| `primary` | yes | absent | the hub/manager: federation, canonical memory, map, mini — **no RF bridge** |
| `full-gateway` | no | **enabled** | the real Meshtastic↔RNS/LXMF bridge + map |
| `gateway-only` | no | **enabled** | bridge only, **map disabled** (fits a ~1GB Pi3B) |
| `cloud-publisher` | yes | disabled | publishes the cloud snapshot; bridge off |
| `collector` | no | disabled | RF-sparse site: telemetry + map/tiles, **no bridge** |
| `meshanchor-noc` | — | (external) | sister app (`provisioned_by: meshanchor`) — provisioner skips |
| `bot` | — | (external) | `meshing-around` autoresponder — provisioner skips |

Invariants the catalog honors: **one rnsd per box** (mask rivals), **one canonical
writer** (`primary`), **one cloud publisher**. Per-box `service_overrides` (with a
mandatory `reason`) capture true one-offs — reason over **base role + overrides +
effective gateway config**, never raw role names (the moc2 collector lesson, §7-B).

---

## 3. The live fleet (instances, not the model; measured over ssh 2026-12-26)

Units = which of these were active: gateway, meshtasticd, rnsd, map. A box's role:
`python3 scripts/provision_role.py --print-role` on it. Radios and antennas are not
measured here; ask the operator.

| Box | Board | RAM | OS | Active | Notes |
|---|---|---|---|---|---|
| VolcanoAI | Pi 5B | 16 GB | trixie | meshtasticd, rnsd, map | `primary`: manager, canonical memory, no gateway |
| moc | Pi 4B | 4 GB | trixie | gateway, meshtasticd, rnsd, map | `full-gateway`: bridges the two radio presets |
| moc1 | Pi 5B | 4 GB | trixie | meshtasticd, rnsd, map | `cloud-publisher`; behind an AREDN hAP, no wifi |
| moc2 | Pi 4B | 4 GB | trixie | meshtasticd, rnsd, map | `collector`; hosts the ESP32 bench |
| moc3 | Pi 3B | 1 GB | trixie | gateway, meshtasticd, rnsd | `gateway-only`: no map, by design |
| moc4 | Pi 4B | 4 GB | bookworm | meshtasticd, rnsd, map | `collector`; the only box still on bookworm |
| moc5 | Pi 4B | 4 GB | trixie | meshtasticd, rnsd, map | `collector`; Airspy SDR |
| kiai | Pi 4B | 4 GB | trixie | meshtasticd, rnsd, map | `collector`; GPS; stays put until it has a case and power |
| lehua | Pi Zero 2 W | 512 MB | trixie | meshtasticd | `field-node`: the routing bot, no RNS |
| meshforge-lab | Pi 4B | 4 GB | trixie | none of these | `lab` |
| meshanchor-server | Pi 4B | 4 GB | trixie | rnsd, MeshAnchor daemon | MeshAnchor's box, its own installer |

Not fleet boxes, so not in this list (workers read over ssh 2026-12-29):

- `pilina`, compute worker: NucBox G3 Plus, x86_64, 4 CPUs, 8 GB.
- `meshforge-pro`, compute worker: MacBookPro9,1, x86_64, 8 CPUs, 16 GB.
- CM5 Lite 8 GB, on hand, no carrier or case yet: moc3's planned replacement, indoors (operator
  2026-12-28). `.claude/plans/cm5_enclosure_brief_2026_12_28.md`.
- `malihini`, the stranger box: its spare Pi 4 is NOT on hand (operator 2026-12-28). moc4 on a clean
  card stands in: `.claude/plans/moc4_real_pi_test_2026_12_28.md`.

> **Transport-truth invariant (2026-07-01):** any active gateway on a segment where
> a peer delivers true-origin (untagged) content MUST have `rns.true_origin_downlink_enabled`
> on, or it re-bridges the untagged echo (Option A cross-box recognition). Now a
> **default in `gateway.json.template`**, so every provisioned gateway inherits it;
> true-origin *delivery* stays opt-in via `meshtastic.injection_mode=downlink` + a
> channel PSK. Live: moc (delivery) + moc3 (recognition) since 06-30; moc1 pre-set as
> the future gateway. Ref for moc2's repurpose: Axiometa Genesis mini starter kit
> (https://hackmakemod.com/products/axiometa-genesis-mini-starter-kit).

---

## 4. The lab-hardened variation catalog

The curated, proof-backed presets a user picks from. **Machine-readable SSOT:
`docs/fleet_presets.yaml`** (validated by `tests/test_fleet_presets.py` — every
preset references a real role + real legs). Summary:

| Preset | Shorthand | Role | Bridge legs | Board | Maturity |
|---|---|---|---|---|---|
| `full-bridge` | ST↔meshforge↔LF | full-gateway | meshtastic_mqtt, rns_lxmf | Pi4 4GB | field-proven |
| `gateway-only-slim` | ST↔meshforge↔LF | gateway-only | meshtastic_mqtt, rns_lxmf | Pi3B 1GB | field-proven |
| `dual-radio-cross-preset` | ST↔meshforge↔ST | full-gateway | + mesh_bridge | Pi4 | field-proven |
| `meshcore-bridge` | ST↔meshforge↔MeshCore | full-gateway | meshtastic_mqtt, meshcore | Pi4 | alpha |
| `monitor-ingest` | ST→meshforge | collector | — (bridge off) | Pi4 | field-proven |
| `aredn-site` | AREDN↔meshforge | collector + AREDN src | — | Pi4 | field-proven |
| `hub-manager` | — | primary (singleton) | — | Pi4/5 | field-proven |
| `cloud-publisher` | — | cloud-publisher (singleton) | — | Pi4/5 | field-proven |

**Operator shorthand → catalog:**
- `ST <> meshforge` → `monitor-ingest` (single-sided ingest, no bridge)
- `LF <> meshforge <> ?` → `full-bridge` / `gateway-only-slim` / `meshcore-bridge`
  (the `?` picks the second leg)
- `? <> meshforge <> ?` → any bridge preset (two-sided)

---

## 5. How to reproduce a box (today, manual)

1. `sudo bash scripts/install_noc.sh` — install the stack (no role set).
2. `python3 scripts/provision_role.py --set-role <role>` — write `{"role": …}` to
   `~/.config/meshforge/deployment.json` (merges; preserves `profile`/overrides).
3. `sudo python3 scripts/provision_role.py --apply` — converge units to the role
   (the permission foundation is applied on every converge).
4. Bridge boxes: `sudo scripts/configure_gateway.sh` + `install_gateway_service.sh`
   — render `gateway.json` (set the preset's legs) and install `meshforge-gateway`.
5. `scripts/rns_alignment.py normalize` if the RNS tree drifted; add the box to
   `~/.config/meshforge/fleet_hosts`.

## 6. How the TUI will reproduce it (Session C — dry-run first)

A new `handlers/fleet_provision.py` (BaseHandler) that **wraps the above**, no new
convergence logic:
1. Read `docs/fleet_presets.yaml` + `fleet_roles.yaml` (via `provision_role.load_roles`/
   `resolve_role`). Show the current box's effective role + legs + drift.
2. User picks a lab-hardened preset → render the **dry-run** diff
   (`provision_role.plan()` + `configure_gateway.sh DRY_RUN=1`). No apply in v1.
3. Apply lands as a guarded follow-on (Session D), with the deployment.json
   key-merge already fixed (`save_profile` 2026-06-24).

> ⚠️ `deployment.json` is shared by the profile and role systems. Always MERGE
> (never overwrite) — `provision_role.write_role()` and (since 2026-06-24)
> `save_profile()` both do.

---

## 7. Fleet operations — distributing a `git` HEAD to a fleet

Two tools push code out to boxes; both read a host list (one host per line) from
`~/.config/meshforge/fleet_hosts` (or `/etc/meshforge/`).

- **`scripts/fleet_pull.sh [<repo-dir>]`** — ff-only `git pull` on every box, **no
  service restarts**. The repo is a VARIABLE (arg 1 or `$REPO_DIR`, default
  `/opt/meshforge`), so the ONE script serves every fleet in the domain:
  ```bash
  scripts/fleet_pull.sh                       # MeshForge   (/opt/meshforge)
  scripts/fleet_pull.sh /opt/meshforge-maps   # the maps sister repo
  scripts/fleet_pull.sh /opt/meshanchor       # the MeshAnchor (MeshCore) fleet
  ```
  Each fleet gets its OWN membership via a **per-repo host list** that wins over
  the generic one: `fleet_hosts.<repo-basename>` (e.g. `fleet_hosts.meshanchor`,
  created 2026-07-16). Reports each box's post-pull SHA vs the target; exit 0 =
  all converged. Use it to deliver a src-only change WITHOUT restarting anything
  (the safe deploy during a soak — see the fleet_sync caveat below).
- **`scripts/fleet_sync.sh`** — the heavier deploy: pulls **and restarts** the
  affected services. ⚠️ Restarts remote `meshforge-gateway` on any `^src/` diff —
  never run it during an in-flight gateway soak (use `fleet_pull.sh` there).

**Why one parameterized `fleet_pull.sh <repo>`, not `fleet.meshforge.pull.sh` +
`fleet.meshanchor.pull.sh`:** two near-identical copies drift (honest_failure_modes
#5). The *fleet* is data (a `fleet_hosts.<repo>` file); the *pull* is code — one
script, N host lists. Adding a new fleet = drop a host-list file, no new script.

---

## References
- `docs/fleet_roles.yaml` — role SSOT · `docs/fleet_presets.yaml` — preset catalog
- `scripts/provision_role.py` — convergence engine · `scripts/configure_gateway.sh` — leg config
- `scripts/fleet_pull.sh` — repo-parameterized ff-only fleet pull (no restarts) ·
  `scripts/fleet_sync.sh` — pull + restart (MeshForge-scoped; soak-unsafe)
- `.claude/research/fleet_architecture_2026_06_03.md` — live per-box snapshot + §7-B drift lesson
- `tests/test_fleet_presets.py` — catalog integrity guard
