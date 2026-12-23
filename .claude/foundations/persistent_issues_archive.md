# MeshForge Persistent Issues — Archive

> **Purpose**: Historical record of resolved issues.
> These were moved from `persistent_issues.md` to reduce file size.
> Last updated: 2026-05-18
>
> **Note**: GTK-specific issues (#2, #11, #13, #14, #15) were removed during
> the 2026-02-21 cleanup. GTK4 was removed in v0.5.x; TUI is the only interface.

---

## Issue #53: meshforge-map.service stale daemon → :4403 contention starves :9443 web UI (2026-05-02)

**Symptom**: User reported `<ip>:9443` "not functional" on a fleet box.
The web UI's HTML shell loaded but the SPA's data calls hung. Survey
showed `python pid=N (utils.map_data_service) ESTABLISHED` to
`127.0.0.1:4403` on moc, moc1, and volcanoai (moc2 had a
CLOSE-WAIT remnant; moc3 unaffected — gateway profile, no
meshforge-map). `/api/v1/fromradio?all=true` returned `size=0` on
the affected boxes — exactly the
`project_tcp_contention_pattern` shape.

**Root cause**: stale daemon, not a current-code regression. The
running `meshforge-map.service` had been live since 2026-05-01 (~21h
on moc1) and was loading pre-fix module code. Subsequent fleet
syncs updated the working tree to current `main` but did NOT
restart `meshforge-map.service` — `scripts/fleet_sync.sh` only
restarts `meshforge` (gateway, this-repo) and `meshforge-maps`
(sister :8808 service); the singular `meshforge-map.service`
(:5000 map from this repo) is omitted from the restart loop.

The map collector's HTTP path
(`_collect_via_http` in `src/utils/_map_collector_meshtastic.py`)
talks to meshtasticd on :9443. When :4403 is contended, that fetch
is starved → returns empty → the collector falls through to
`_collect_via_tcp_interface` (line 86), which opens its OWN
:4403 socket via `get_connection_manager`, which the singleton
caches between cycles → self-reinforcing starvation.

**Fix** (immediate): `sudo systemctl restart meshforge-map.service`
on each affected box. Post-restart, current code keeps :4403 clear
across at least one full collect cycle (verified 75s on each box,
moc / moc1 / volcanoai).

**Operator diagnostic**:
```bash
sudo ss -tnp | grep ":4403" | grep python   # any output = contention
curl -sk -o /dev/null -w "%{size_download}\n" \
    "https://127.0.0.1:9443/api/v1/fromradio?all=true" -m 5
# size=0 with python on :4403 = the failure mode
# size=0 with no python on :4403 = normal empty-state (benign)
```

**Prevention** (shipped 2026-05-02, commit `660f26f`):
`scripts/fleet_sync.sh` now restarts `meshforge-map.service`
alongside the existing `meshforge` and `meshforge-maps` units —
three sync_repo calls instead of two. The second call against
`/opt/meshforge` re-pulls (no-op, ~50ms LAN) and try-restarts the
map daemon only when it's already active, preserving operator-
disabled state. Verified end-to-end on all five fleet boxes:
PIDs changed and :4403 stayed clear through one full collect
cycle. Tracker memory:
`project_meshforge_map_stale_daemon_pattern.md`.

---

## Issue #47: NomadNet operator confusion — two kinds of conversation in a gateway-equipped fleet (2026-04-25)

**Symptom**: After single-gateway topology + multi-recipient deploy,
operators report "fleet-host-1/fleet-host-2/fleet-host-3 NomadNets don't see each other."
Mesh↔NomadNet gateway path is healthy, `rnpath` resolves peer LXMF
hashes, every box's `~/.nomadnetwork/storage/directory` has the current
peer hashes. Substrate is fine.

**Root cause — UX, not transport.** NomadNet's **Conversations** panel
populates only when an LXMF *message* arrives/sends; **Network / Known
Nodes** populates from `lxmf.delivery` *announces*. Peers that have
only exchanged announces show under Known Nodes but not Conversations.
The peer is one keystroke away, not missing.

**Two-conversation rubric** in a gateway-equipped fleet:

- **MeshForge Gateway (\<hostname\>)** — single thread indexed by the
  gateway's hash (e.g. `f68c2f56…`). All Mesh-bridged content,
  `[Mesh:xxxx]` prefixed (Issue #35). One per gateway.
- **Peer-NomadNet conversations** — one per operator, indexed by their
  `lxmf.delivery` hash (e.g. `522c4ac1…`). Direct LXMF over RNS
  Transport, no gateway, no `[Mesh:]` prefix.

Both coexist; neither replaces the other.

**Operator seeding flow** — Known-Nodes → Conversations:
1. `ssh <box> -t 'tmux attach -t nomadnet'`
2. Navigate to Network/Known Nodes panel (help bar shows the keybind).
3. Highlight peer ("meshforge fleet-host-2 nomad"); press "Converse" key.
4. Send a one-line hello. Recipient's Conversations panel auto-creates
   within ~30s. One round trip per pair seeds both directions.

**Verification — peer LXMF didn't accidentally route via gateway**:
```bash
ssh fleet-host-3 'sudo journalctl -u meshforge-gateway --since "5 min ago" \
  --no-pager | grep -E "Bridge|delivery confirmed"'
```
Should stay quiet during peer-to-peer sends. Gateway in the data path
for peer NomadNet would be a topology bug.

**Future**: TUI helper to walk Known-Nodes and seed conversations
(matches `feedback_user_audience_ux_bar.md`). Add to
`docs/GATEWAY_DEPLOYMENT.md`. Open question: drop legacy
`[[Regional RNS]]` TCPClient on fleet-host-1/fleet-host-2 to force the fleet-host-3 hub
path; today both interfaces work, RNS picks whichever responds first.

---

## Issue #56: Federation peer timeout sized for ancient directories (2026-05-17)

**Symptom**: After deploying #55 and restarting moc3, federation
showed `consecutive_failures: 1, last_error: "TimeoutError: timed out"`
on moc (and reciprocally, moc → moc3). All four MF peers had healthy
`/fleet/slo` (sub-200 ms post-#55), so the diagnostic puzzle: which
endpoint federation actually hits is `/api/nodes/directory`, not
`/fleet/slo`.

**Root cause**: `DEFAULT_TIMEOUT = 5.0` in `src/utils/map_federation.py`
was set when `/api/nodes/directory` returned ~1 MB. After Issue #49
(directory split) and the external-bulk collectors (Issue #50/#51 —
meshcore_public, worldmap, etc.), the directory has grown ~30× —
moc's response is **35 MB in 5.37 s** measured 2026-05-17. urllib's
`urlopen(timeout=)` is a per-recv timeout, not a whole-request
timeout, so a stream that takes >5 s total can succeed as long as
each chunk arrives within 5 s; one slow chunk and the whole fetch
fails. moc ↔ moc3 saw symmetric `TimeoutError` because each box's
directory was too big for the other's 5 s budget.

**Fix**:
- `map_federation.DEFAULT_TIMEOUT`: 5.0 → **30.0** s.
- `map_data_collector` bootstrap default `federation_timeout_seconds`:
  5 → 30. `TestDefaultTimeout` (3 tests) pins both, asserts they stay
  in sync, and pins `DEFAULT_TIMEOUT < DEFAULT_POLL_INTERVAL` so a
  future bump can't make poll cycles overlap themselves.
- Operator can override per-box via `map_settings.json`.

The 50 MB `DEFAULT_MAX_RESPONSE_BYTES` cap still protects against
unbounded directory growth — this isn't a slippery slope to a 60 s
timeout. Follow-up roadmap (gzip on `/api/nodes/directory`,
pagination) tracked in `project_federation_peer_name_correlation`
memory.

**Companion to Issue #55**: both are "timeout sized for a response
that has since grown." #55 fixed `/fleet/slo` by making it faster;
#56 gives the federation collector more time to consume the bigger
`/api/nodes/directory`. Pairing matters — either alone leaves a
class of timeouts uncovered.

---

## Issue #55: `/fleet/slo` serial systemctl probes consumed MA's peer-fetch budget (2026-05-17)

**Symptom — `peer fetch: timeout: timed out`** in MA `/fleet/rollup`
for one or more MF peers, even when those peers were healthy at the
HTTP layer. Reproduced 2026-05-17: moc2's `/fleet/slo` from VolcanoAI
returned `200 OK size=1106` but took **2.43 s** — only 19% headroom
under MA's `PEER_HTTP_TIMEOUT_S = 3.0`. Any contention (a concurrent
dashboard tick, a slow disk read in the schedules block) tipped it
past 3 s and the host dropped out of the rollup with the "peer fetch:
timeout" string.

**Root cause**: `_services_rollup()` ran 6 × `_systemctl_state()` =
6 × `subprocess.run(["systemctl", "is-active", svc], timeout=3)`
serially. On Pi-class hardware each fork+systemd-RPC round trip
costs ~300–400 ms. Six in series = ~2 s before any other block
(`_probe_radio`, `_schedules_block`, `_path_table_summary`, etc.)
got a turn. The 3 s MA budget had no margin.

**Fix** (`src/utils/fleet_snapshot.py`):
1. Module-level **TTL cache** for `_systemctl_state` (default 2.0 s).
   MA polls `/fleet/slo` every 5–15 s; a 2 s TTL coalesces overlapping
   handlers (dashboard fast-tick + rollup slow-tick that fire within
   the same window) so each unit gets probed at most once per cache
   window. `_systemctl_state_uncached` is the bypass primitive; tests
   that want a guaranteed fresh fork use it.
2. **Parallel fanout** via `_probe_services_parallel(units)` — small
   `ThreadPoolExecutor` (cap = 6 workers, one per service). Total
   wall-time drops from `Σ(unit_cost)` to `max(unit_cost)` ≈ 400 ms.
   `subprocess.run` releases the GIL during the wait, so concurrency
   is real.

Together: cold `/fleet/slo` is now ~400 ms on Pi (~6× headroom under
the 3 s MA timeout); a warm second call within 2 s is sub-50 ms (all
services served from cache, no forks).

**Tests** (10 new in `tests/test_fleet_snapshot.py`):
- `TestSystemctlStateCache` (6 tests): cache hit skips subprocess; per-
  unit independence; `ttl_s=0` bypasses cache; TTL expiry triggers
  refresh; default-TTL value locked at 2.0 s; `_systemctl_state_uncached`
  bypass exists and works.
- `TestProbeServicesParallel` (5 tests): every unit returns; empty
  input is a no-op (no executor spawn); per-unit states stay distinct;
  a worker that raises gets normalized to `"not_running"` rather than
  corrupting the result dict; `_services_rollup` is wired to the
  parallel path (`patch` interception confirms it's no longer the
  serial dict-comprehension).
- Autouse fixture `_clear_systemctl_cache` resets state between tests
  so the cache doesn't leak across them.

**Operator verification**:
```bash
# Before fix (any Pi-class peer): ~2.4 s
curl -sS -m 8 -o /dev/null \
  -w "%{time_total}s code=%{http_code}\n" \
  http://<peer-ip>:5000/fleet/slo
# After fix on cold cache: ~400 ms.
# Hit it again within 2 s: ~50 ms (all units cached).
```

**Companion to Issue #54**: #54 added operator-visibility for a peer
that drops out of the rollup (peer_name correlation). #55 keeps the
peer *in* the rollup in the first place by removing the latency cliff
that was tipping marginal hosts over MA's timeout. Both close the
"federation persistent issues" gap from different angles —
diagnostics + raw latency budget.

---

## Issue #54: Federation peer_status keyed by IP; cross-view diagnostics need name (2026-05-17)

**Symptom**: Operator-visible state across three fleet diagnostic
surfaces uses different identifiers for the same peer, forcing manual
IP↔hostname mapping during incidents:
- LXMF tracer leaderboard (`lab-traffic-rollup-leaderboard.md`) — fleet
  hostnames (`fleet-host-2`, etc.).
- MA `/fleet/rollup` — names from MA's `fleet.json` (`<host>-MF`).
- MF `/api/status.federation.peer_status[]` — `hostname` was the
  literal connection target, which is the IP from MF's `fleet.json`.

When one box goes black-hole (the 2026-05-17 trigger: every peer
reported 100% tracer timeout to one fleet host while MF federation
showed the same host as `ok=true` 208 ms), the operator's first
instinct — search `/api/status` for that hostname — returned no hits
because federation only knew the IP. Diagnosing took longer than the
underlying state change warranted.

**Root cause**: `_bootstrap_federation_peers` in
`src/utils/map_data_collector.py` extracts `peers.<name>.ip` from
`fleet.json` and discards the name. `FederationCollector` accepted only
a flat list of endpoints, with no slot for a friendly identifier.

**Fix**:
- `FederationPeerStatus.peer_name: Optional[str] = None` (the carry-
  through field). Serialized by `_serve_status()` alongside `hostname`.
- `FederationCollector(..., peer_names: Optional[Dict[str, str]] = None)`
  — endpoint → friendly-name mapping. Stamps `peer_name` on the initial
  per-peer status entries and on every status that flows through
  `poll_once` (success, soft-fail, and executor-crash branches all
  refreshed — easy to miss the crash branch, hence the explicit test).
- New `MapDataCollector._load_fleet_peer_names()` reads `fleet.json` at
  `_init_federation` time and passes the mapping. Cached settings
  schema unchanged — backwards-compatible.

**Diagnostic flow after this fix**:
```bash
curl -s http://localhost:5000/api/status | \
  jq '.federation.peer_status[] | select(.ok == false) |
      {peer_name, hostname, last_error, consecutive_failures}'
# Now returns rows operators can correlate against the tracer
# leaderboard and MA rollup without a fleet.json round-trip.
```

**Tests**: 6 new in `TestPeerNamePlumbing` (`tests/test_map_federation.py`)
— construction-time stamping, default-None for unmapped peers, name
stamped after successful poll, after soft-fail, after executor crash
(the easy-to-miss branch), and the mixed-fleet case where one peer is
mapped and another isn't (name doesn't leak across rows).

**What this does NOT fix**: the underlying RNS/LXMF isolation that left
one fleet host's tracer column at 100% timeout. That's an upstream
transport state — the box itself remained healthy at the HTTP layer
throughout, and federation continued to poll its `/api/nodes/directory`
successfully. The fix here is purely operator-visibility: when the
*next* black-hole happens (and per
`project_fleet_monitor_reliability_assessment.md` it will), the cross-
view correlation is no longer guesswork.

---

## Issue #33: Gateway Bridge Field Validation — First Green End-to-End (2026-04-18)

**Status**: RX path (Meshtastic→NomadNet) validated end-to-end for the first time on hardware.
Remaining: field TX validation with a second Meshtastic radio on the `meshforge` channel.

**Environment**:
- HAT: US / SHORT_TURBO / channel_num=8 (already correct at start; Phase 1 was no-op)
- RNode: Silicon Labs CP2102 on `/dev/ttyUSB0` → added as `[[RNode LoRa]]` in `/etc/reticulum/config`
- rnsd runs as root; NomadNet runs as `wh6gxz` via pipx venv — `--rnsconfig /etc/reticulum` keeps them aligned
- NomadNet LXMF delivery hash: `d69f7e802960b39561768588fc6e6082` (matched pre-configured `default_lxmf_destination`)
- Gateway LXMF source hash: `0123456789abcdef0123456789abcdef` (from `~/.config/meshforge/gateway_identity`)

**Non-obvious gotchas** (recurring footguns — worth surfacing in install path):

1. **LXMF is NOT installed with RNS**. `pip install rns` does not pull `lxmf`. The gateway's
   `_rns_bridge_connection.py` logs `"RNS/LXMF library not installed - bridge cannot connect"`
   and continues with RNS subsystem marked `disabled`. Fix:
   ```
   pip3 install --user --break-system-packages lxmf
   ```
   The NomadNet pipx venv has its own LXMF but it is not on the system Python path.

2. **MQTT uplink/downlink default off**. Fresh Meshtastic devices ship with `uplinkEnabled=false`
   on all channels. Gateway `mqtt_bridge` mode receives NOTHING until at least one channel has
   uplink enabled. Preferred pattern: dedicated bridge channel (named `meshforge` in our config)
   with its own PSK, leave primary channel untouched for local mesh privacy:
   ```
   meshtastic --ch-index 2 --ch-set uplink_enabled true --ch-set downlink_enabled true
   ```

3. **gateway.json `mqtt_channel` must match channel NAME, not preset name.** The gateway
   subscribes to `msh/{REGION}/2/json/{CHANNEL_NAME}/#`. Default config ships with `"LongFast"`.
   Update both `meshtastic.mqtt_channel` and `mqtt_bridge.channel` to the actual channel name.

4. **Local HAT TX uplink to MQTT depends on firmware**. ~~Only RX from other nodes is uplinked.~~
   **UPDATED 2026-04-20 (fleet-host-3, meshtasticd 2.7.15)**: the local HAT's own TX *does* uplink when
   `mqtt.enabled=true`, `mqtt.json_enabled=true`, and the sending channel has `uplinkEnabled=true`.
   A send of `meshtastic --host localhost --sendtext 'probe' --ch-index 2 --dest '!ffffffff'`
   appears on `msh/US/2/json/meshforge/{local_node_id}` within ~1s and is bridged to NomadNet
   end-to-end (confirmed by `Message bridged` gateway log + conversation file under
   `~/.nomadnetwork/storage/conversations/<gateway_hash>/`). Older firmware may suppress local TX —
   if you hit a silent bridge on an older fleet box, upgrade meshtasticd before blaming the gateway.
   To exercise the RX path without a HAT at all (synthetic probe):
   ```
   mosquitto_pub -h 127.0.0.1 -t 'msh/US/2/json/meshforge/!deadbeef' \
     -m '{"payload":{"text":"test"},"sender":"!deadbeef","type":"text","channel":2,"to":4294967295,"from":3735928559}'
   ```

5. **traffic.log permission noise**. `monitoring/traffic_storage.py` tries to write to
   `~/.cache/meshforge/logs/traffic.log`; fails with `Errno 13` when the dir doesn't exist or
   is root-owned. Non-fatal, gateway still bridges — but noisy. Create dir at install time or
   handle `FileNotFoundError` by creating parents.

**Regression guards** (all 15 pass as of 2026-04-18):
- `tests/test_regression_guards.py` — TCP/MQTT/service-check/PathHome/shell/event-bus contracts
- `python3 scripts/lint.py --all` — MF001-010 clean

**Rollback**: `/etc/reticulum/config.bak.20260418-074417` preserves pre-change state.


---

## Issue #34: mqtt_bridge topic shape mismatch (2026-04-18)

**Symptom**: `bridge_mode=mqtt_bridge` gateway reports "MQTT bridge handler connected"
but never receives any real mesh traffic from local meshtasticd. Gateway appears green
in logs; actual RX count stays at zero. Meanwhile `bridge_mode=message_bridge` is the
only mode that delivers messages — at the cost of holding :4403 forever and starving
the :9443 web UI.

**Root cause**: `mqtt_bridge_handler._on_connect` subscribed to
`{root}/{REGION}/2/json/{channel}/#`, but meshtasticd 2.7.x publishes to
`{root}/2/json/{channel}/{node}` — no region segment. MQTT `+` is single-segment,
so one subscription pattern can't match both shapes.

**How it slipped through Issue #33's validation**: the "first green end-to-end"
on fleet-host-1 was validated with a crafted `mosquitto_pub -t 'msh/US/2/json/meshforge/...'`
that happened to match the region-ful pattern. Nobody ever observed meshtasticd's
real publishes go through the bridge.

**Fix** (`be6f411`):
- `_on_connect` now subscribes to both shapes for JSON and protobuf:
  `{root}/+/2/json/{channel}/#` and `{root}/2/json/{channel}/#`
- TX publish path omits the region segment when `mqtt_bridge.region == ""` to match
  what meshtasticd subscribes to for downlink.
- `MQTTBridgeConfig.region` default changed from `"US"` to `""`. Explicit `"US"` or
  similar stays valid for daemon builds that DO include region in the topic path.

**Validation** on fleet-host (meshtasticd 2.7.15):
```
mosquitto_pub -h 127.0.0.1 -u mesh_publish -P <pass> \
  -t 'msh/2/json/meshforge/!deadbeef' \
  -m '{"payload":{"text":"…"},"sender":"!deadbeef","type":"text","channel":3,"to":4294967295,"from":3735928559,"id":9999001}'
```
→ gateway logs `node_tracker | Added new node: !deadbeef` and
`gateway.cli | Message bridged: meshtastic -> !ffffffff`. :9443 stays healthy (200),
:4403 has no persistent TCP client.

**Fleet state post-fix** (2026-04-18):
- fleet-host, fleet-host-3: `bridge_mode=mqtt_bridge`, `region=""`, restarted, subscribed to both shapes
- moc, fleet-host-1, fleet-host-2: no `gateway.json` exists — picked up code change, ready for first config
- Backups preserved as `gateway.json.bak.20260418-*`

**Prevention**:
- Future MQTT-bridge validation must use real meshtasticd publishes, not crafted
  `mosquitto_pub` commands that assume a topic shape.
- When adding MQTT topic logic, default to subscribing to every plausible shape
  rather than one "correct" one — MQTT wildcards can't match structurally different paths.


---

## Issue #37: NomadNet AuthenticationError on startup — rnsd rpc_key mismatch (2026-04-20)

**Symptom**: NomadNet crashes on startup with a Python traceback ending in:
```
File ".../RNS/Reticulum.py", line 1094, in get_rpc_client
    return multiprocessing.connection.Client(
        self.rpc_addr, family=self.rpc_type, authkey=self.rpc_key)
File ".../multiprocessing/connection.py", line 964, in answer_challenge
    raise AuthenticationError('digest sent was rejected')
```
Observed on fleet-host-1 and fleet-host-2 with fresh NomadNet installs. Repeating at every launch attempt.

**Root cause**: RNS shared-instance RPC uses `multiprocessing.connection.Client` with an
authkey derived from the RNS config that NomadNet loaded. If the **rnsd daemon** currently
listening on `@rns/default` was started with a DIFFERENT config dir (or a config that has
since been regenerated), its authkey differs and it rejects the client's digest.

Common triggers:
1. rnsd was started before `/etc/reticulum/config` existed (systemd auto-start on first
   boot), so it generated a key from `~/.reticulum/config` which has since been replaced.
2. `/etc/reticulum/config` was regenerated/edited after rnsd already loaded an older
   version — rnsd is still running with the old key.
3. A stale rnsd process from a prior install is still bound to `@rns/default` while a
   newer rnsd's config is what we expect to see.
4. Two users on the same box each have their own `~/.reticulum/config` and whichever
   rnsd won the race owns the abstract socket; the loser's config diverges.

**Not the cause on this fleet**: missing `--rnsconfig` flag. MeshForge's TUI launcher
always passes `--rnsconfig /etc/reticulum` via `_get_rns_config_for_user()`
(`src/launcher_tui/handlers/nomadnet.py:188`). The flag is unconditionally present.

**Wrapper patch (shipped in version 6)**: `nomadnet_wrapper.py` now catches
`multiprocessing.context.AuthenticationError` in `_safe_get_interface_stats`. NomadNet
starts without interface stats instead of crashing. See
`src/launcher_tui/handlers/_nomadnet_install_utils.py:_WRAPPER_VERSION` to force
re-creation on each fleet box. The wrapper is regenerated on every NomadNet launch via
TUI if the version marker changed.

**Diagnostic checklist** when AuthenticationError reappears on a box:
1. `ps -ef | grep rnsd` — note PID, config flag (`-c` or absence), start time. If
   rnsd is older than `/etc/reticulum/config`, it loaded a pre-edit key.
2. `sudo systemctl status rnsd` — confirm it's the systemd-managed one, not a
   leftover. Start time here vs. file mtime of `/etc/reticulum/config` is the tell.
3. `grep -rE '^\s*rpc_key|^\s*shared_instance_rpc_key' /etc/reticulum ~/.reticulum 2>/dev/null` —
   any explicit `rpc_key` entries? If different between rnsd's and the client's config,
   that's the proof. Legacy `shared_instance_rpc_key` lines (silently ignored by RNS)
   also flagged — rename them to `rpc_key`.
4. `ls -la /home/*/.reticulum/config 2>/dev/null` — are there competing per-user
   configs any fleet script might race with?
5. `lsof 2>/dev/null | grep '@rns/default'` — identify which PID currently owns the
   abstract socket.

**Real fix** (manual, per-box): `sudo systemctl restart rnsd` **after** `/etc/reticulum/config`
is in its final state. That forces rnsd to re-derive the key from the current config, aligning
with what NomadNet loads on next start.

**Prevention**: MeshForge install paths should order "write /etc/reticulum/config" BEFORE
"start rnsd" (not the reverse). If the Issue #37 wrapper patch masks the crash, a follow-up
preflight check should explicitly probe the RPC socket and warn the operator — that's
future work, not part of this ship. (Issue #41 closes the gateway-side complement by
pinning `rpc_key` into all MeshForge-written client configs.)


---

## Issue #38: NomadNet single-identity consolidation (2026-04-20)

**Background**: fleet-host-3 was running TWO NomadNet processes in parallel — a `--daemon`
on the default storage dir (`~/.nomadnetwork/`) and an interactive TUI on a separate
dir (`~/.nomadnetwork-interactive/`) with its own identity. Gateway targeted the
daemon. Operator read the interactive. Bridged mesh messages landed in a directory
no human opened. Issue #35 documents the user-visible symptom.

**Resolution (fleet-host-3, 2026-04-20)**: consolidated to a single NomadNet per box, wrapped
in a detached tmux session managed by a systemd-user service. Deployed end-to-end
and validated with a real HAT probe (`consolidation-1776737308` → 1.0 s round-trip
→ visible in tmux TUI with the ✉ unread indicator).

**The pattern**:
- One NomadNet process per box, using the default storage dir (`~/.nomadnetwork/`).
- Detached tmux session `nomadnet` owns the TUI. Operator attaches on demand:
  `tmux attach -t nomadnet`. `Ctrl-b d` to detach without killing the process.
- Systemd-user unit `~/.config/systemd/user/nomadnet.service` manages lifecycle.
  See the canonical template at `templates/systemd/nomadnet-user.service`.
- `loginctl enable-linger $USER` so the service survives operator logout.
- rnsd remains a system service as root (no user rnsd.service needed or wanted).
- Gateway's `rns.default_lxmf_destination` points at this single identity's LXMF
  destination hash (NOT the root identity hash — see below).

**Fleet migration steps per box** (fleet-host-3 is the reference; fleet-host-1/fleet-host-2/fleet-host next):

1. `sudo apt install tmux` (now in `scripts/install_noc.sh` for new installs).
2. Backup: `tar -czf ~/nomadnet-backups/<host>-$(date +%Y%m%d-%H%M%S).tgz
   -C ~ .nomadnetwork .nomadnetwork-interactive` (include whichever dirs exist).
3. Choose the identity to keep. Recommendation: the one the operator has been
   actively using (peers already have its hash). On fleet-host-3 this was the interactive's
   identity at `~/.nomadnetwork-interactive/`.
4. Stop both old NomadNet processes cleanly (`sudo kill <pid>`).
5. Archive the old daemon dir: `mv ~/.nomadnetwork ~/.nomadnetwork-daemon-archived-<date>`.
6. Promote the kept dir: `mv ~/.nomadnetwork-interactive ~/.nomadnetwork`.
7. Install the systemd unit from `templates/systemd/nomadnet-user.service` into
   `~/.config/systemd/user/nomadnet.service`.
8. `systemctl --user daemon-reload && systemctl --user enable --now nomadnet`.
9. Verify tmux + NomadNet alive: `tmux capture-pane -t nomadnet -p | head -5`.
10. Resolve the kept identity's LXMF destination hash (see next section).
11. Edit `~/.config/meshforge/gateway.json` → set `rns.default_lxmf_destination` to
    that hash. Back up the old file as `.bak.<timestamp>-preconsolidate` first.
12. Restart gateway: `sudo systemctl restart meshforge-gateway`.
13. Validate with a real HAT probe:
    `meshtastic --host localhost --sendtext 'consolidation-probe' --ch-index <n> --dest '!ffffffff'`.
14. Confirm: gateway log shows `Message bridged` + `LXMF delivery confirmed`, and
    the tmux NomadNet UI shows ✉ unread on the "MeshForge Gateway" conversation.
15. Retain the daemon-archived dir for 7 days, then remove.

**How to resolve an LXMF destination hash offline** (needed for Step 10):
```python
# Via the nomadnet venv python (has LXMF + RNS installed):
python3 <<'PY'
import tempfile, os
cfg = tempfile.mkdtemp(prefix='rns_hashcalc_')
with open(os.path.join(cfg, 'config'), 'w') as f:
    f.write("[reticulum]\n  enable_transport = No\n  share_instance = No\n\n")
import RNS
RNS.Reticulum(configdir=cfg, loglevel=0)
ident = RNS.Identity.from_file('/home/<user>/.nomadnetwork/storage/identity')
dest = RNS.Destination(ident, RNS.Destination.IN, RNS.Destination.SINGLE, "lxmf", "delivery")
print("LXMF destination hash:", dest.hash.hex())
PY
```

**Backout** (if validation fails): stop the new unit, swap the dirs back
(`mv ~/.nomadnetwork ~/.nomadnetwork-consolidated-failed && mv ~/.nomadnetwork-daemon-archived-<date> ~/.nomadnetwork`),
restore `gateway.json` from the `.bak.<timestamp>-preconsolidate` copy, restart
gateway. Old daemon + interactive processes can be resurrected manually or via
prior TUI menu actions.

**Side observation (2026-04-20)**: the gateway itself also hit an
`AuthenticationError: digest sent was rejected` in its `first_hop_timeout` RPC
call during LXMF path lookup (same root cause as Issue #37). The gateway swallowed
it and delivery still completed in 0.1 s — so non-fatal, but worth a future
defensive patch in `src/gateway/_rns_bridge_connection.py` to match the wrapper's
resilience. (Closed by Issue #41 pin.)

**Prevention**: new installs pick up the consolidated pattern automatically because
`templates/systemd/nomadnet-user.service` is now the tmux-wrapped version and
`install_noc.sh` adds `tmux` to the apt install list. Do NOT manually re-introduce
a `--daemon` NomadNet alongside the tmux one.


---

## Issue #25: rnsd PermissionError on /etc/reticulum/storage/ratchets

### Symptom
rnsd crashes in a background thread with:
```
PermissionError: [Errno 13] Permission denied: '/etc/reticulum/storage/ratchets'
```
Additionally, `/etc/reticulum/identity` is never created, and the TUI "Show local identity" shows "No identity provided, cannot continue."

### Root Cause
RNS added **key ratcheting** support which requires a `ratchets/` subdirectory under storage. `Identity.persist_job()` runs in a background thread and calls `os.makedirs(ratchetdir)`. The install script didn't create this directory, and `ReticulumPaths.ensure_system_dirs()` was defined but never called at runtime.

### Fix (v0.5.x, 2026-02-09)
**Self-healing at runtime** — MeshForge now creates the directories automatically:
1. `startup_checks.check_all()` calls `ensure_system_dirs()` at TUI launch
2. `rns_bridge._init_rns_main_thread()` calls it before RNS init
3. `install_noc.sh` creates `storage/ratchets/` during install
4. `check_rns_storage_permissions()` diagnostic detects the issue
5. After fixing dirs, MeshForge auto-restarts rnsd via `apply_config_and_restart()`

### Files
- `src/utils/paths.py` — `ETC_RATCHETS`, `ensure_system_dirs()`
- `src/gateway/rns_bridge.py` — Self-heal in `_init_rns_main_thread()`
- `src/launcher_tui/startup_checks.py` — Self-heal in `check_all()`
- `src/core/diagnostics/checks/rns.py` — `check_rns_storage_permissions()`
- `scripts/install_noc.sh` — Pre-create dirs
- `src/launcher_tui/rns_menu_mixin.py` — Fixed `rnid` invocation

### Status: RESOLVED


---

## Issue #26: ReticulumPaths Fallback Copies Cause Config Divergence

### Symptom
`.reticulum` interface configuration is "lost" between sessions. RNS config changes made in the TUI have no effect. rnsd uses a different config file than what MeshForge reads/writes.

### Root Cause
**Four separate copies** of `ReticulumPaths` existed in the codebase:
1. `src/utils/paths.py` — **Canonical** (correct: checks `/etc/reticulum`, XDG, `~/.reticulum`)
2. `src/launcher_tui/main.py` — Fallback (missing `get_interfaces_dir`, `ensure_system_dirs`)
3. `src/launcher_tui/rns_menu_mixin.py` — Fallback (missing `ensure_system_dirs`)
4. `src/core/diagnostics/checks/rns.py` — Fallback (**WRONG: skipped `/etc/reticulum` and XDG entirely**)
5. `src/gateway/rns_bridge.py` — Fallback (missing `get_interfaces_dir`, `ensure_system_dirs`)

### Fix (v0.5.x, 2026-02-09)
**Eliminated all fallback copies.** Every file now imports directly:
```python
# NO try/except, NO fallback class
from utils.paths import ReticulumPaths
```

### Prevention
- **NEVER** duplicate `ReticulumPaths`. Always import from `utils/paths.py`.
- `utils/paths.py` is the SINGLE SOURCE OF TRUTH for all path resolution.

### Status: RESOLVED


---

## Issue #28: API Proxy Steals fromradio Packets from Native Web Client

**Date Identified**: 2026-02-10
**Severity**: Critical (breaks meshtasticd web client at :9443)

### Symptom
When MeshForge is running, the Meshtastic web client at `ip:9443` shows
no data. The gateway bridge works fine (RX green), NomadNet talks to other
RNS nodes normally. Only the native web client is broken.

### Root Cause
`MeshtasticApiProxy` was **enabled by default**. It continuously polls
`GET /api/v1/fromradio` from meshtasticd's HTTP API on port 9443.
This endpoint is **queue-based** — each GET pops the next protobuf packet.
MeshForge drained the queue before the native web client could read it.

### Fix Applied
1. **Default `enable_api_proxy` to `False`** in `MapServer.__init__`
2. **Added `--enable-api-proxy` CLI flag** for explicit opt-in
3. **`/mesh/` redirects to native `:9443`** when proxy is disabled

### Prevention
Never enable the API proxy by default. The gateway (TCP:4403) and
web client (HTTP:9443) are separate channels and should coexist.

### Status: RESOLVED


---

## Health Check Reconciliation (2026-02-20) — Moved from persistent_issues.md

The code review health check (2026-01-24) identified 5 critical (C1-C5) and 1 high (H1)
issues. All resolved:

| ID | Issue | Status | Evidence |
|----|-------|--------|----------|
| C1 | LXMF Source None after partial RNS init | **MITIGATED** | Guard at `rns_bridge.py:579-580` |
| C2 | reconnect.py raises None on early interruption | **FIXED** | `reconnect.py:176-178` |
| C3 | Unbounded node tracking dicts (memory leak) | **FIXED** | MAX_NODES caps + eviction |
| C4 | Stats dict race conditions (24 racy increments) | **FIXED** | threading.Lock added |
| C5 | Atomic write uses deterministic temp path | **FIXED** | `tempfile.mkstemp()` |
| H1 | Non-interruptible shutdown in daemon loops | **FIXED** | `_stop_event.wait()` everywhere |


---

## Issue #1: Path.home() Returns /root with sudo — RESOLVED (2026-02-20)

Zero `Path.home()` violations remain. Use `get_real_user_home()` from `utils/paths.py`.
Fixed last 3 violations in `mqtt_bridge_handler.py`, `cli.py`, `rns_config.py`.
Linter (`scripts/lint.py`) checks MF001. Regression test in `test_regression_guards.py`.

---

## Issue #5: Duplicate Utility Functions — RESOLVED (2026-02-20)

All 20 `safe_import` fallback copies consolidated to direct imports (-220 lines).
Rule: `safe_import` is for EXTERNAL deps only. First-party modules always use direct imports.
Follow-up: `startup_checks.py` converted from `safe_import('utils.service_check')` to direct import.

---

## Issue #6: Large Files — Extraction History (2026-03-02)

8 files split in Session 2 (2026-03-02):
- meshtasticd_config.py: 1,497 → 516 (meshtasticd_templates.py)
- rns.py: 1,505 → 1,306 (rns_templates.py)
- prometheus_exporter.py: 1,523 → 1,399 (metrics_server.py)
- map_http_handler.py: 1,557 → 1,404 (_map_meshtastic_proxy.py)
- map_data_collector.py: 1,568 → 1,320 (_map_collector_rns.py)
- service_check.py: 1,573 → 1,410 (_service_iptables.py)
- rns_bridge.py: 1,599 → 1,349 (_rns_bridge_connection.py)
- nomadnet.py: 1,610 → 1,315 (_nomadnet_rns_checks.py)

Previous extractions (2026-02-06):
- traffic_inspector.py: 2,194 → 442, main.py: 1,799 → 1,489
- node_tracker.py: 1,808 → 989, metrics_export.py: 1,762 → 96
- engine.py: 1,767 → 709, rns_menu_mixin.py: 1,524 → 1,210

---

## Issue #7: Missing File References — RESOLVED

Create scripts before referencing them in menu options. Use commands layer when possible.

---

## Issue #8: Outdated Fallback Versions — RESOLVED

Search for hardcoded version strings when bumping: `grep -rn "0\.[0-9]\.[0-9]" src/*.py`

---

## Issue #9: Broad Exception Swallowing — MOSTLY RESOLVED (2026-02-20)

28/30 fixed across 7 files (tcp_monitor, system_diagnostics, setup_wizard, hardware_config,
rns_sniffer, site_planner). 2 benign by design (packet_dissectors, pskreporter_subscriber).

---

## Issue #10: Map Control Panel Scrollbar Overlap — FIXED (2026-02-25)

Added thin dark-themed scrollbar CSS to `web/node_map.html`.

---

## Handler Registry Migration — COMPLETE (2026-02-28)

49-mixin inheritance chain replaced with handler registry pattern.
See `handler_protocol.py` (Protocol + BaseHandler + TUIContext) and
`handler_registry.py` (register/lookup/dispatch). 60 handler files in
`launcher_tui/handlers/`. `main.py` dropped from 1,947 to 1,148 lines.


---

## Issue #17: Meshtastic Connection Contention (Single-Client TCP) — RESOLVED (2026-04-21 archived)

**meshtasticd only supports ONE TCP client at a time.** Multiple components creating
independent connections causes thrashing every 1-2 seconds.

### Fix: Shared Connection Manager
All components share ONE persistent connection via `get_connection_manager()`.
Short-lived reads use `MeshtasticConnection` context manager.
Long-lived connections acquire `MESHTASTIC_CONNECTION_LOCK`.

### HTTP fromradio Contention Fix
The `/api/v1/fromradio` endpoint is also single-consumer. `send_text_direct()` POSTs
directly to `/api/v1/toradio` without ever reading fromradio. All TX paths use this.

### Prevention (automated)
- Lint `MF007` — no direct `TCPInterface()` outside connection infrastructure.
- `TestTCPConnectionContract` — regression guard against new violations.
- `TestFromradioContract` — TX must use `send_text_direct()`.


---

## Issue #18: Auto-Reconnect on Connection Drop — RESOLVED (2026-04-21 archived)

Gateway uses health monitoring + exponential backoff (1s → 2s → 4s → ... → 30s max)
in `rns_bridge.py`. All persistent connections should have health monitoring.
Release connection manager resources on disconnect.

### Status
Behavioral pattern; no regression guards required. Still the correct pattern for any
new persistent connection code — verify by reading the existing health-monitor in
`rns_bridge.py` before writing new reconnect logic.


---

## Issue #19: RNS Node Discovery from path_table — RESOLVED (2026-04-21 archived)

Use `RNS.Transport.path_table` (not just `destinations`) for complete routing info.
**path_table may be empty immediately after connect** — use delayed checks (5s) and
periodic re-checks (30s).

Location: `src/gateway/node_tracker.py`

### Status
Stable implementation detail since 2026-02. Retain pattern if rewriting node
discovery — don't re-introduce the `destinations`-only shortcut.


---

## Issue #20: Service Detection & Status Display — RESOLVED (2026-04-21 archived)

All 3 components resolved:

1. **Service Detection**: Simplified to systemctl-only for systemd services (SSOT)
2. **Status Display**: Separates "service state" from "detection capability" —
   never shows "FAILED" when service is running
3. **RX Messages**: `event_bus.py` → `websocket_server.py` → TUI live feed

### RNS Socket Detection
RNS uses abstract Unix domain sockets (`\0rns/{instance_name}`), not UDP port 37428.
Use `check_rns_shared_instance()` (3-tier: Unix socket → TCP → UDP fallback).

### Prevention (automated)
- Lint `MF008` — no raw `systemctl is-active` for service state (use `check_service()`).
- `TestServiceCheckContract` — regression guard against raw `systemctl` state checks.
- `TestKnownServicesConsistency` — keeps `KNOWN_SERVICES` correct.
- `TestEventBusThreadPool` — event-bus emission contract stable.
- UI-layer rule still in force: always distinguish "service state" from "detection
  capability" in any new status display code.


---

## Issue #16: Gateway Message Routing Reliability — RESOLVED (2026-04-21 archived)

Delivery is **best-effort** — inherent to mesh networking. Message queue persists
to SQLite for retry. UI always shows "Sent (delivery not guaranteed)" or "Queued".

Files: `commands/messaging.py`, `gateway/rns_bridge.py`, `gateway/message_queue.py`

### Status
Behavioral pattern, stable since early gateway bring-up. Retain UI wording and
SQLite retry path in any new messaging flow — don't show "Delivered" for
best-effort mesh transports.


---

## Issue #24: Python Environment Mismatch (rnsd + meshtastic module) — ARCHIVED (2026-04-21)

rnsd's `Meshtastic_Interface.py` plugin requires the `meshtastic` Python module.
pipx isolation, different Python versions, or user-vs-system site-packages can
make the module invisible to rnsd.

**Fix**: `sudo pip3 install --break-system-packages --ignore-installed meshtastic`
or install into the interpreter rnsd uses: `head -1 $(which rnsd)` then use that
interpreter's pip.

**Diagnose**: `sudo python3 -c "import meshtastic; print(meshtastic.__version__)"`

### Status
Upstream-driven; stable since initial bring-up. Still a relevant footgun for
fresh Pi installs — the plugin itself is disabled on the fleet per Issue #36.


---

## Issue #27: rnsd is OPTIONAL — ARCHIVED (2026-04-21)

MeshForge supports two independent transports:
- **MQTT** (mosquitto) — Meshtastic native. Used for preset bridging, monitoring.
- **RNS** (rnsd) — Reticulum. Used for LXMF messaging, cross-protocol bridging.

**Meshtastic preset bridging** (LF ↔ ST) needs only mosquitto — both radios MQTT
uplink/downlink to the same broker with same channel/PSK. No gateway code needed.

**Full NOC** (Meshtastic + RNS) uses both transports. They coexist independently.

### Status
Design principle, stable. When scoping a deployment, check whether RNS is
actually required — many preset-bridging use cases don't need it.


---

## Issue #36: Meshtastic_Interface rnsd plugin — keep disabled (2026-04-20, archived 2026-04-21)

**Decision**: the rnsd `Meshtastic_Interface.py` plugin is installed
(`/etc/reticulum/interfaces/Meshtastic_Interface.py.disabled`) but NOT loaded.
MeshForge's gateway owns the text-bridging contract.

**Why disabled**: if enabled, the plugin forwards only packets with
`decoded.portnum == RETICULUM_TUNNEL_APP` (native RNS-over-Meshtastic tunneling),
which would bypass `gateway/message_routing.py`, the `gateway.log` audit trail,
the SQLite retry queue, LXMF source identity aggregation, and all plain-text
Meshtastic support.

**Coexistence**: no port conflict with the current `mqtt_bridge` gateway (which
uses MQTT for RX and HTTP `/api/v1/toradio` for TX, never holding `:4403`). The
plugin could be enabled alongside without fighting for the TCP slot.

**If a future use case needs it** (e.g. native RNS peers communicating over
LoRa without any MQTT broker):
```
sudo mv /etc/reticulum/interfaces/Meshtastic_Interface.py.disabled \
        /etc/reticulum/interfaces/Meshtastic_Interface.py
sudo systemctl restart rnsd
sudo journalctl -u rnsd -n 50   # expect "Meshtastic: Opening tcp device..."
```
Requires `python3 -c 'import meshtastic'` from rnsd's interpreter (Issue #24).

### Status
Stable decision; do not re-enable casually. The plugin is complementary
infrastructure, not a gateway replacement.


---

## Issue #30: NomadNet RPC ConnectionRefusedError (2026-03-11, archived 2026-04-21)

NomadNet crashes on startup when `get_interface_stats()` can't connect to rnsd's RPC socket.

**Root causes**: RNS version mismatch (pipx venv vs system rnsd), user mismatch
(root rnsd vs user NomadNet), rnsd still initializing, or stale state.

**Fix**: Pre-launch check in `_nomadnet_rns_checks.py` uses NomadNet's own Python
interpreter to test RPC (not system rnstatus). Detects version mismatches and
suggests `pipx upgrade nomadnet`. Auto-restarts rnsd if needed.

Post-failure diagnosis in `nomadnet.py:_diagnose_nomadnet_error` detects
`ConnectionRefusedError` / `Errno 111` patterns in NomadNet logfile.

### Status: RESOLVED


---

## Issue #31: No Silent Persistent System Changes on Startup (2026-03-12, archived 2026-04-21)

**Rule**: NEVER make persistent system changes silently on startup.

MeshForge's `auto_lock_port()` was silently adding iptables REJECT rules on port 9443
every TUI launch, persisting after exit. This broke the Meshtastic web UI.

**Prohibited on startup**: iptables rules, cron jobs, udev rules, systemd unit mods,
config file overwrites (see also Issue #22).

MeshForge **observes and assists** — it does not take over infrastructure.
Explicit user actions (e.g., service_menu lock/unlock) are acceptable.

**Cleanup for affected users**: `sudo iptables -D INPUT -p tcp --dport 9443 ! -s 127.0.0.1 -j REJECT`

### Status: RESOLVED (behavioral design principle)


---

## Issue #32: NomadNet "Enabled but Disconnected" Interfaces (2026-03-13, archived 2026-04-21)

**Symptoms**: NomadNet shows interfaces as "enabled" but disconnected with no RX/TX.
MeshForge status says "rnsd: RUNNING (shared instance available)" when rnsd is actually dead.

**Root causes** (3 bugs):

1. **pgrep false positive**: `check_process_running('rnsd')` fallback used `pgrep -f 'python.*rnsd'`
   which matched any process mentioning "rnsd" (shell invocations, test runners, editors).

2. **Blind status display**: NomadNet status printed "(shared instance available)" without calling
   `check_rns_shared_instance()` — it assumed shared instance from process detection alone.

3. **No diagnostics when down**: Interface health checks (rnstatus, blocking interfaces) only
   ran when rnsd was detected as "running". When detection was wrong or rnsd was genuinely
   down, user got zero actionable diagnostic info.

**Fixes** (2026-03-13):

- `_port_detection.py`: Tightened pgrep regex, added `/proc/{pid}/cmdline` verification
  via `_verify_process_cmdline()` to eliminate self-matches. Same fix for `check_process_with_pid()`.
- `nomadnet.py`: Status display now calls `get_rns_shared_instance_info()` to verify shared
  instance. Shows three states: verified connected (with method), running but no shared instance,
  or not running (with systemd fix hint). Blocking interface diagnostics now shown even when
  rnsd is down.

**Prevention**:
- `check_process_running()` now verifies all pgrep hits via `/proc/cmdline`
- Status display always distinguishes process detection from shared instance availability
- `find_blocking_interfaces()` runs regardless of rnsd state for pre-startup diagnostics

### Status: RESOLVED
---

## Issue #39: Gateway bridge becomes identifying and two-way directable (2026-04-21)

**Background**: until this change, the Meshtastic↔RNS bridge was half-duplex
in both directions — RNS peers saw every bridged mesh message as coming from
the gateway's single LXMF identity with only `[Mesh:xxxx]` (last 4 hex of the
node id) in the body, and had no way to reply to a specific Meshtastic node.
Everything sent by an RNS peer went out as `!ffffffff` broadcast. Extends
Issue #35 (which documented the gateway-hash conversation indexing) with a
real fix for identity + addressability rather than just a UI workaround.

**What changed** (single commit, `src/gateway/rns_bridge.py` +
`src/gateway/mqtt_bridge_handler.py` + `src/gateway/node_tracker.py`):

1. **Mesh → RNS identity surfaces in the LXMF envelope, not the body.**
   `_process_mesh_to_rns` now consults `node_tracker.get_node_by_mesh_id()`
   (which has had the `long_name`/`short_name` since forever — it was simply
   never queried, see `rns_bridge.py:1442` standing TODO) and builds:
   - `title = "<long_name> (<!id>) via Meshtastic"` when name is known,
     else `"<!id> via Meshtastic"`.
   - `fields` dict with namespaced keys so future LXMF clients can parse
     without guessing which string is which:
     ```
     meshforge_from_id       e.g. "!ebfa1b11"
     meshforge_from_long     e.g. "HAT-fleet-host-3"
     meshforge_from_short    e.g. "HAT3"
     meshforge_channel       e.g. "meshforge"
     meshforge_source_network "meshtastic"
     ```
   - Body is now the clean original text — no `[Mesh:xxxx]` prefix.

2. **RNS → Mesh supports `@address` directed downlink.**
   `_process_rns_to_mesh` parses the leading token of the LXMF body:
   - `@!ebfa1b11 roger` → DM to node `!ebfa1b11`, body `[RNS:xxxx] roger`.
   - `@HAT3 roger`     → short_name resolved via
     `node_tracker.get_node_by_short_name()` (new helper); DM to resolved id.
   - `plain text`      → broadcast on the bridge channel (unchanged).
   - Unresolvable `@foo …` → logged, falls through to broadcast with the
     original content preserved (no silent drop, no accidental misdelivery).
   - The `destination` is threaded through the persistent-queue payload as
     a new `destination` key.

3. **MQTT publish honors the directed `to` field.** `publish_to_mqtt` in
   `mqtt_bridge_handler.py` converts a `!xxxxxxxx` destination to its
   numeric form (`int(hex, 16)`) and adds `"to": <numeric>` to the outbound
   JSON only when present. No destination = no `"to"` field (meshtasticd
   treats that as broadcast, preserving the current semantic).

**Operator recipe** (what this looks like from NomadNet):
- A mesh message from the HAT now shows with subject line
  `HAT-fleet-host-3 (!ebfa1b11) via Meshtastic` and body `<just the text>`. The
  conversation is still indexed under the gateway's LXMF source hash
  (`f68c2f56…` on fleet-host-3), because that is who LXMF thinks the sender is —
  but the subject line resolves Issue #35's "who actually sent this" gap.
- To reply DM to a specific Meshtastic node, type
  `@!ebfa1b11 <text>` or `@HAT3 <text>` in the NomadNet message box. The
  gateway sends it as a Meshtastic DM (not broadcast). Verify with
  `mosquitto_sub -v -t 'msh/#'` — the published JSON will contain
  `"to": 3958611729` (decimal of `0xebfa1b11`).
- To broadcast, send a plain message with no `@` prefix — same as before.

**Backward compatibility**:
- Existing LXMF clients that did not parse the old `[Mesh:xxxx]` body prefix
  (which is every client we know of on the fleet — grep confirmed nothing
  in meshforge or meshanchor code depends on the old prefix) see a cleaner
  body and a richer title. No regression.
- Tests that asserted on the old body prefix have been rewritten to assert
  title + clean body instead. Plain-broadcast reply semantics unchanged.
- `send_to_rns` gained optional `title=` and `fields=` kwargs; the
  persistent-queue retry path (`rns_bridge.py:810`) uses defaults and is
  unchanged.

**Known limits (deferred to a later plan)**:
- No per-Meshtastic-node RNS identities. Meshtastic nodes still do not
  appear as first-class peers in NomadNet's Known Nodes page. The single
  gateway identity is still the sender of every bridged message; the
  `[Mesh:…]` era just got replaced by a richer LXMF envelope. If we want
  distinct RNS peers per mesh node we'd need announces-per-node plus
  inbound routing-by-destination — larger architectural ship, held for
  field-feedback on Issue #39's `@address` convention first.

**Prevention / where future work hooks in**:
- The `meshforge_*` fields-dict namespace is intentionally reserved for
  gateway-authored metadata. Any future sidecar data (hops, SNR, RSSI,
  position, portnum) should use this namespace, not collide with LXMF's
  own `FIELD_*` reserved keys.
- When a future plan introduces per-node identities, the `@address`
  resolution helper `_resolve_mesh_destination` is the single choke point
  to extend — callers do not care whether a destination came from hex-id
  parsing, short-name resolution, or future RNS-identity-to-mesh-node
  routing.


---



## Issue #3: Services Not Started/Verified — MOSTLY RESOLVED (archived 2026-04-25)

**Rule**: Always call `check_service()` before connecting to services.

- **Advisory** (daemons): Warn + continue — service may run outside systemd
- **Blocking** (TUI actions): Show error + fix hint, don't proceed

**Note**: Gateway checks are ADVISORY. Blocking checks caused "waiting for delivery"
regression when mosquitto wasn't detectable via systemctl.

**Remaining** (acceptable): `system_tools_mixin.py` and `service_menu_mixin.py` use
`systemctl status` for display only, not state decisions.

| Service | Port | systemd name |
|---------|------|--------------|
| meshtasticd | 4403 | meshtasticd |
| rnsd | None | rnsd |
| hamclock | 8080 | hamclock |
| mosquitto | 1883 | mosquitto |


## Issue #6: Large Files — ALL UNDER THRESHOLD (archived 2026-04-25)

Only `knowledge_content.py` (1,993 lines) exceeds 1,500 — acceptable as content file.
Monitor files approaching 1,400 lines. Split proactively at 1,000 lines when adding features.

Top files: `meshtastic_protobuf_client.py` (1,433), `service_check.py` (1,410),
`map_http_handler.py` (1,404), `prometheus_exporter.py` (1,399).


## Issue #21: Meshtastic CLI Preset Bug (Upstream) (archived 2026-04-25)

**Not a MeshForge bug.** The Python meshtastic CLI doesn't always apply modem preset
changes correctly. Always verify in browser at `http://localhost:9443` after CLI changes.
Consider direct meshtasticd API calls instead of CLI.
## Issue #35: Gateway-delivered LXMF lands under GATEWAY's hash, not receiver's (2026-04-20)

**Symptom**: operator sends from local Meshtastic HAT on channel `meshforge`, gateway logs
`Message bridged: meshtastic -> !ffffffff` and `LXMF delivery confirmed`, but NomadNet appears
not to show the message. Classic "I sent it, where did it go?"

**Root cause (not a bug)**: the receiving NomadNet indexes the conversation by the LXMF
**sender** identity — which is the **gateway's own** source hash (`f68c2f56…` on fleet-host-3) —
NOT by the `default_lxmf_destination` (which is the RECEIVING NomadNet's own hash) or by the
original Meshtastic node id. Operators looking for a new "inbox" under their own identity, or a
new conversation per-Meshtastic-node, will not find one.

**Verification recipe**:
```
ls -lt ~/.nomadnetwork/storage/conversations/<gateway_lxmf_source_hash>/ | head
```
The newest file's mtime should match the send time. Content check:
```
strings -n 6 <that_file> | grep -E '^\[Mesh:'
```
Look for `[Mesh:<last-4-of-sender-nodeid>] <your text>`.

**Operator guidance**: open the conversation indexed by the GATEWAY's hash in NomadNet.
The text body is prefixed with `[Mesh:xxxx]` where `xxxx` is the last 4 hex chars of the
originating Meshtastic node id. All bridged traffic for a given gateway aggregates into that
single conversation — one-to-many from the NomadNet user's perspective.

**Prevention**: the TUI now has a **Delivery Audit** entry under the Gateway Bridge menu that
lists recent `Message bridged` / `LXMF delivery confirmed` log lines along with the gateway's
LXMF source hash and the NomadNet conversation path, so operators can navigate to the right
thread without filesystem spelunking. See `src/launcher_tui/handlers/gateway.py` → `_show_delivery_audit`.




---

## Issue #40: RNS→Mesh bridge — bytes payload crash + wrong-topic MQTT downlink (2026-04-21)

**Symptom**: Since Issue #33's first-green-end-to-end (2026-04-18), the bridge
stat was stuck at `R→M: 0` across every gateway restart. Meshtastic clients
never received messages sent by NomadNet/RNS peers. The broken path was
simultaneously hiding two independent defects; both had to fall to unblock TX.

**Root cause 1 — `_process_rns_to_mesh()` crashed on bytes LXMF content.**
LXMF delivers `message.content` as `bytes`. `_on_lxmf_receive` at
`src/gateway/rns_bridge.py:1191` stored it into `BridgedMessage.content` without
decoding. Then `_process_rns_to_mesh()` did `body = msg.content or ""` followed
by str operations (`body.startswith('@')`, `prefix + body`). On any real LXMF
message this raised `TypeError: can only concatenate str (not "bytes") to str`;
the `except` branch tried to `_requeue_failed_message()` but that serialized
bytes to JSON and raised `Object of type bytes is not JSON serializable`. Net
effect: every RNS-inbound message crashed twice and was dropped without trace
in the persistent queue.

**Root cause 2 — `publish_to_mqtt()` used an uplink-shaped topic meshtasticd
never subscribes to.** `src/gateway/mqtt_bridge_handler.py:746–750` published
to `msh/{REGION}/2/json/{CHANNEL_NAME}/meshforge`. Meshtasticd 2.7.x subscribes
to `msh/{REGION}/2/json/mqtt/#` — the channel segment is literally the string
`"mqtt"` (firmware PR #3183 convention), never the actual channel name. The
daemon's own log confirmed it was dropping our publishes with
`WARN | [mqtt] JSON downlink received on channel not called 'mqtt' or without
downlink enabled`. Even with cause #1 fixed, every message queued for MQTT
downlink would have been silently dropped by the daemon.

**Fix**:

1. **Decode bytes→str at function entry** in both `_process_rns_to_mesh()` and
   `_requeue_failed_message()`. Handle `bytes`, `str`, and None uniformly with
   `errors="replace"` to survive non-UTF-8 payloads.

2. **Reroute the MQTT-bridge-mode enqueue from `destination="mqtt"` to
   `destination="meshtastic"`.** The persistent queue already has a registered
   handler for `"meshtastic"` (`rns_bridge.py:384`) that dispatches to
   `MQTTBridgeHandler.queue_send()` → `send_text()` → `send_text_direct()` —
   the HTTP `/api/v1/toradio` path that is the Issue #29 blessed single-writer
   TX contract.

3. **`publish_to_mqtt()` is now dead code on the live TX path** and has been
   left in place for potential future resurrection (a true MQTT-only gateway
   with no `:9443` / :443 HTTP access).

**Tests added** (`tests/test_rns_bridge.py`):
`test_bytes_content_is_decoded`, `test_bytes_content_with_at_prefix`,
`test_invalid_utf8_uses_replacement`, `test_mqtt_bridge_mode_enqueues_to_meshtastic`,
`test_bytes_content_serializes_as_str`.

**Field-validation note**: Issue #37 manifests on the gateway side
(divergent rnsd/client identity → divergent rpc_key → AuthenticationError
in `__update_phy_stats()` → `get_packet_rssi()` RPC). Closed by Issue #41.

**Prevention**:
- Never regress the LXMF bytes assumption — `test_bytes_content_is_decoded`.
- Never regress away from the HTTP TX path — `test_mqtt_bridge_mode_enqueues_to_meshtastic`.

## Issues #43-#46 (archived 2026-04-30 from persistent_issues.md)

## Issue #43: MeshCore + AREDN visibility on :5000 map (2026-04-22)

**Symptom**: MeshCore + AREDN nodes visible on external `:8808` (`meshforge-maps`)
but never on built-in `:5000`. Operators assumed `:5000` was Meshtastic-only.

**Three distinct gaps, not one bug**:

1. **MeshCore — position filter, not protocol filter.** `_collect_unified_tracker`
   already ingested every protocol including MeshCore; `node_tracker.to_geojson()`
   filters to `get_nodes_with_position()`, and MeshCore advertisements carry no
   GPS by design → every MeshCore node silently dropped.
2. **AREDN — silent "not configured".** `_collect_aredn` returned `[]` at DEBUG
   when `aredn_node_ips` empty AND `localnode.local.mesh` unresolvable.
   Indistinguishable from "AREDN unsupported."
3. **Diagnostic gap.** `/api/status` never surfaced per-source
   attempt/yield/reason. "Why isn't my node there" meant reading source code.

**Fix** (commit reference; see `git log`): diagnostic dict + `_record_diagnostic`
helper per source (taxonomy: `ok | not_configured | unreachable | no_positions
| source_disabled`). `_collect_unified_tracker` appends non-Meshtastic
position-less nodes to `_nodes_without_position`. `_collect_via_http` switched
from `=` overwrite to `.extend()` so MeshCore entries aren't clobbered. New
`_apply_operator_positions()` promotes entries matching `meshcore_positions` in
`map_settings.json` (full id or prefix match) to real features. `/api/status`
now emits `source_diagnostics`, `nodes_without_position: {total, by_network}`,
and `radio_config` (local HAT preset + channel_num + region + frequency —
so operators can diff fleet boxes on incompatible presets without SSHing).
Map-module log levels raised to INFO so the per-source summary surfaces in
`journalctl -t meshforge` without `--verbose`.

**:8808 parity**: `meshforge-maps` consumes the same `/api/nodes/geojson` —
MeshCore nodes with operator-assigned positions appear on `:8808` automatically.
Position-less MeshCore surfaced via the sibling `nodes_without_position` array
in the response; UI rendering (sidebar list, legend) is an external-repo concern
for `Nursedude/meshforge-maps` CSS/JS.

**Operator recipe — expose a MeshCore node**:
```bash
curl http://localhost:5000/api/status | jq '.nodes_without_position, .source_diagnostics.unified_tracker'
# Grab the node id from nodes_without_position array in /api/nodes/geojson
$EDITOR ~/.config/meshforge/map_settings.json
# Add: "meshcore_positions": {"abc123": {"lat": 19.42, "lon": -155.28, "note": "Hilo"}}
sudo systemctl restart meshforge-map
# Verify:
curl -s http://localhost:5000/api/nodes/geojson | jq '.features[] | select(.properties.source=="operator_positions")'
```

**Operator recipe — "why is node X missing from box Y's map?"**:
1. `curl http://Y:5000/api/status | jq '.radio_config, .source_diagnostics'`.
2. If `radio_config` differs from the box where X is visible (e.g.
   `modem_preset` LongFast vs SHORT_TURBO), that's config-by-design —
   see `project_fleet_radio_heterogeneity` memory. Cross-preset visibility
   requires MQTT/RNS bridging, not RF.
3. Any `source_diagnostics[*].reason_if_zero != "ok"` is a concrete pointer.

**Tests**: `tests/test_map_data_collector_diagnostics.py` (19 tests) lock in
diagnostic shape, reason taxonomy, operator position promotion, AREDN
not_configured vs unreachable distinction, and the `_collect_via_http`
extend-not-overwrite contract.


---

## Issue #44: Map server threading — RNS main-thread invariant (2026-04-22)

**Background**: `meshforge-map` (`src/utils/map_data_service.py`) switched
from single-threaded `HTTPServer` to `ThreadingHTTPServer` to unblock the
stall where a slow `/api/nodes/geojson` (20MB for ~38k MeshCore features)
blocked every subsequent request (fleet-host-3, 2026-04-22). Throughput was
immediately better; a new regression surfaced in the same session.

**The trap — RNS.Reticulum() must init from the main thread**.
`RNS.Reticulum.__init__` at `RNS/Reticulum.py:349-350` unconditionally
calls `signal.signal(SIGINT/SIGTERM, handler)`. CPython only allows
signal handler registration from the main thread; any worker-thread
caller raises `ValueError: signal only works in main thread of the main
interpreter`. With `HTTPServer`, request handlers ran on the main thread
and this never fired. With `ThreadingHTTPServer`, every request runs on
a spawned worker; the first cache-miss `/api/status` or
`/api/nodes/geojson` triggered `_collect_rns_direct` which called
`Reticulum()` on the worker, and `rns_direct` ended up permanently
recording `reason_if_zero: unreachable, notes: "signal only works in
main thread..."`. Worse: at the point `signal.signal` raises,
`Reticulum.__instance` has **already** been assigned (line 226, before
the signal call at line 349), so the singleton is half-initialized and
subsequent in-process code paths may trust it.

**Design invariants** (must hold anywhere RNS + threaded HTTP coexist):

1. **Pre-warm RNS from the main thread before accepting HTTP requests.**
   `MapServer._prewarm_collector()` calls `collector.collect()` once on
   the main thread in `start()` / `start_background()` before creating
   `ThreadingHTTPServer`. This installs RNS signal handlers correctly;
   subsequent worker-thread calls hit the singleton-reuse branch and
   skip init.

2. **Check the singleton via `RNS.Reticulum.get_instance()`, not
   name-mangled attrs.** An earlier fix peeked at
   `_Reticulum__instance` directly and sometimes returned False in a
   worker even after main-thread init had set it (mechanism unknown —
   possibly RNS-version-dependent name mangling). The public
   `get_instance()` classmethod is stable across RNS 1.1.x.

3. **Treat "signal only works in main thread" as benign in init catch
   blocks.** If a worker-thread init does slip through, Transport is
   already running (instance was assigned before signal failed). The
   OSError handler in `_collect_rns_direct` now catches both "reinitialise"
   AND "main thread" patterns and falls through to read
   `Transport.path_table` instead of recording `unreachable`.

4. **`MapDataCollector.collect()` must serialize**. Under threading, two
   simultaneous cache-miss callers would stomp on `_nodes_without_position`
   and `_source_diagnostics` (both reset at the top of each collection).
   Fix: `threading.Lock`, cache-hit fast path outside the lock, inside-lock
   cache re-check so the second caller returns the first caller's fresh
   result.

**Files**:
- `src/utils/map_data_service.py` — `ThreadingHTTPServer`, `daemon_threads=True`,
  `_prewarm_collector()` called from main thread in both start paths.
- `src/utils/map_data_collector.py` — `self._collect_lock`, `collect()` +
  `_collect_locked()` split.
- `src/utils/_map_collector_rns.py` — `_rns_is_initialized()` uses
  `get_instance()`; init `except` covers both `reinitialise` and
  `main thread` OSError messages.

**Tests**: `tests/test_map_data_collector_diagnostics.py`
`TestCollectIsThreadSafe` — concurrent-caller dedup + cache-hit fast-path
non-blocking under held lock.

**Prevention**: any future code that calls `RNS.Reticulum()` (or any
other stdlib function that registers signal handlers) from inside a
web request handler must either (a) run on the main thread, or (b)
ensure a prior main-thread call has already installed the handlers.
The lint catalog (MF009 — "RNS.Reticulum() without configdir") is the
nearest enforcement point; if this becomes a second source of bugs,
extend MF009 to also flag calls outside known main-thread init sites.


---

## Issue #45: NomadNet TUI — tmux-wrapped service is first-class (2026-04-23)

**Background**: Issue #38 consolidated NomadNet onto a tmux-wrapped
systemd user unit (`templates/systemd/nomadnet-user.service` →
`~/.config/systemd/user/nomadnet.service`). On every fleet box the
operator attaches with `tmux attach -t nomadnet` and that's been stable.
The TUI menu, however, still exposed the pre-#38 world: Default
Identity / Interactive Client each offered "Launch Text UI / Start
Daemon / Stop" that went *directly* to the nomadnet binary via pkill +
subprocess, with no knowledge that a supervised process might already
own the identity.

**Three concrete failure modes this produced**:

1. **pkill vs `Restart=on-failure`**: `_stop_nomadnet()` without a
   `config_dir` ran `pkill -f bin/nomadnet`. If the systemd user unit
   was supervising the process, systemd's `Restart=on-failure` respawned
   it within `RestartSec=5`. MeshForge reported "Stopped." The operator
   walked away thinking it was off.
2. **Double-bound LXMF identity**: `_launch_nomadnet_textui()` /
   `_launch_nomadnet_daemon()` spawned a second nomadnet against
   `~/.nomadnetwork/` when the service was already using it. The LXMF
   exclusivity lock on port 37428 flapped; the tmux-wrapped instance
   often lost its delivery socket.
3. **Fragmented logs**: the NomadNet logfile only. `journalctl --user
   -u nomadnet` (service-level ImportError, wrapper crash, pipx venv
   drift) and `tmux capture-pane -p -t nomadnet` (live TUI state, which
   tells you whether the client actually rendered) were invisible. A
   crash-loop was undetectable from the TUI.

**Fix**:

* **SSOT**: `NomadNetServiceOpsMixin._nomadnet_service_state()` returns
  `{unit_installed, active, enabled, sub_state, main_pid, n_restarts,
  tmux_session, error}`. Every guard consults it; no ad-hoc
  `systemctl --user` checks.
* **Top-level menu**: Status + Attach + Service Control + Logs + Config
  + Advanced (holds the old Default Identity / Interactive Client
  submenus unchanged).
* **Never pkill a supervised process**: `_stop_nomadnet(config_dir=None)`
  short-circuits with a msgbox when `service_state.active` is true.
  Identity-scoped stop still pkills (correct for Interactive Client).
* **Raw launch guards**: `_launch_nomadnet_textui`/`_launch_nomadnet_daemon`
  yesno-warn when the service is active; operator must explicitly opt in.
* **Unified logs**: `_unified_logs_menu` in `_nomadnet_io_ops.py`. Health
  Snapshot = service state + journal-tail-20 + tmux-pane-tail-40 +
  logfile-tail-20 on one screen.
* **Sudo → real-user bridging**: `_user_systemctl_argv()` builds
  `sudo -u <user> -H env XDG_RUNTIME_DIR=/run/user/<uid>
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/<uid>/bus systemctl
  --user <verb> nomadnet` — the documented root-to-user incantation.
  Falls back to plain `systemctl --user` when not sudo.
* **Unit installer**: copy template → `daemon-reload` + `enable --now`
  + `loginctl enable-linger $USER` for headless survival.
* **Inline config toggles**: yesno-flip for `enable_node`,
  `enable_client`, `announce_at_start`; inputbox setters for
  `display_name`, `node_name`. Existing `_configure_propagation_node`
  moved into the config_ops mixin.
* **`service_check.py` extension**: `user=False` kwarg across 9 helpers.
  User scope skips sudo and the Meshtastic placeholder heuristics.

**Files**:
- `src/launcher_tui/handlers/_nomadnet_service_ops.py` **NEW** — SSOT + service control + tmux attach + unit installer
- `src/launcher_tui/handlers/_nomadnet_config_ops.py` **NEW** — inline toggles + `_configure_propagation_node` (moved)
- `src/launcher_tui/handlers/nomadnet.py` — MRO, top-level menu, status block, stop/launch guards
- `src/launcher_tui/handlers/_nomadnet_io_ops.py` — unified logs menu + 5 focused views + journal/tmux capture helpers
- `src/launcher_tui/handlers/_nomadnet_submenus.py` — `_advanced_menu` + `_reset_identity_dir`
- `src/utils/service_check.py` — `user=False` kwarg across 9 helpers; `_systemctl_argv()` chooser
- `src/utils/_port_detection.py` — `check_systemd_service(user=False)`

**Tests** (33 new assertions): `TestServiceStateDetection`,
`TestWarnIfServiceActive`, `TestStopRefusesWhenServiceManaged`,
`TestLaunchRefusesWhenServiceManaged`, `TestConfigToggles`,
`TestNomadNetServiceOpsSudoBridging`, `TestInstallUserUnit` in
`tests/test_nomadnet_handler.py`. `TestUserScopeSystemctl` (10
assertions) in `tests/test_service_check.py`.

**Operator recipe — install the user unit on a fleet box**:
```
sudo python3 src/launcher_tui/main.py
# NomadNet Client > Service Control > Install systemd user unit
# Afterward: NomadNet Client > Attach tmux session
```

**Operator recipe — diagnose "I stopped it but it's still running"**:
```
sudo python3 src/launcher_tui/main.py
# NomadNet Client > Status — look for `Unit: ACTIVE / enabled`
# and `Restarts: N` under --- Service State ---.
# If Restarts > 0, Logs > Health snapshot shows journal + tmux pane.
```

**Prevention**:
- **Rule**: Never `pkill` NomadNet when `systemctl --user is-active
  nomadnet` returns `active`. `_stop_nomadnet()` enforces this at the
  TUI layer; CLI operators should use `systemctl --user stop
  nomadnet` for the service and reserve `pkill` for the Interactive
  Client (not service-managed).
- **Rule**: future code that needs to know "is NomadNet running" must
  call `_nomadnet_service_state()` before falling back to
  `find_competing_clients()`. The fallback is only valid when
  `unit_installed` is `False`.
- The `NomadNetServiceOpsMixin._user_systemctl_argv()` helper is the
  single choke point for root→user-scope bridging; don't build
  `['sudo', '-u', ..., 'systemctl', '--user', ...]` at call sites.
- File-size compliance: `nomadnet.py` sits at ~1,447 lines after the
  refactor; the new service_ops / config_ops mixins keep the main
  file under the 1,500-line cap. Future new functionality should
  land in the appropriate mixin, not in `nomadnet.py`.


---

## Issue #46: Fleet-wide RNS config alignment (2026-04-25)

**Background**: Issue #41 introduced `rpc_key` pinning to fix
AuthenticationError between rnsd and clients on a single box. This
session's fleet audit (`scripts/rns_alignment.py audit --fleet`)
showed only 1 of 5 boxes was even close to canonical: rnsd running
from `/root/.reticulum/`, NomadNet pointing at empty
`/etc/reticulum/`, MeshForge clients writing root-owned
`/tmp/meshforge_rns_client/config` with no rpc_key. fleet-host-1 had been in
a NomadNet 392-restart loop for five days. Issue #41 only ratchets
when configs already share a directory — the fleet-wide reality was
worse than that.

**Symptom shape**:
- NomadNet user-unit fails to stay up; "Restarts: N" climbs into the
  hundreds with no actionable signal in the journal.
- `/home/<user>/.cache/meshforge/logs/tui_errors.log`:
  `multiprocessing.context.AuthenticationError: digest sent was rejected`.
- TUI Status panel: "RPC auth failure (identity mismatch)".

**Canonical layout (enforced by tooling)**:
- `rnsd.service` ExecStart drop-in: `--config /etc/reticulum`.
- `/etc/reticulum/config`: exists, root:root, contains
  `rpc_key = <64-hex>` pinned.
- NomadNet user-unit: `--rnsconfig /etc/reticulum`.
- MeshForge clients: `/tmp/meshforge_rns_client/config` inherits
  `rpc_key` + `instance_name` via the Issue #41 helpers.
- `/home/<user>/.reticulum/` (if present): user-owned, NOT root.

**Tools shipped**:
- `src/utils/rns_alignment.py` — `probe_local()` snapshots a host
  without carrying the rpc_key VALUE in any dataclass (only `bool`
  presence — safe to log). `analyze_drift()` renders human reasons.
  `plan_normalize()` is idempotent: aligned host → empty plan.
- `scripts/rns_alignment.py` CLI:
  `probe | audit | audit --fleet | normalize [--dry-run|--yes]`.
- TUI: NomadNet → Service Control → Repair RNS alignment.
- `nomadnet_wrapper.py` v7: **refuses-loud** on AuthenticationError
  (exit 87 + repair instructions to stderr). Previously swallowed
  it and booted NomadNet with empty stats — hiding the bug for days.
- `templates/systemd/nomadnet-user.service`: `StartLimitBurst=5`,
  `StartLimitIntervalSec=300`. After 5 wrapper-87 exits in 5 min the
  unit parks in failed state — no more 392-restart silent loops.

**Operator recipe**:
```bash
python3 /opt/meshforge/scripts/rns_alignment.py audit --fleet
ssh <box> "sudo python3 /opt/meshforge/scripts/rns_alignment.py normalize"
```
Or via TUI on the box: `NomadNet → Service Control → Repair RNS alignment`.

**Prevention**:
- Audit catches drift before NomadNet enters a restart-loop.
- Wrapper exit-87 surfaces the actual failure in the journal.
- `StartLimitBurst` caps journal noise; failure becomes loud.
- `TestPlanNormalize::test_idempotent_on_already_normalized` guards
  the planner so re-running normalize on an aligned host is a no-op.
- Library/CLI never carry the rpc_key value in any field or log line;
  verified by `TestRpcKeyScriptDoesNotLeakViaDescription`.

**Sister concern — install-method coherence (2026-04-25)**: alignment
fixes rnsd/NomadNet identity + rpc_key match, but a parallel failure
mode is install-method drift on the NomadNet client itself (pip-user
vs pipx vs apt). Non-pipx installs put the binary where
`_get_wrapper_command()` cannot derive the venv python, so the unit
silently fell back to bare `nomadnet` — bypassing the refuse-loud
wrapper entirely and reproducing the exact "392 silent restarts"
mode that alignment was meant to kill.

Fix: `scripts/install_nomadnet.sh` is the canonical, idempotent,
pipx-first installer (modes: default | --check | --refresh |
--reinstall [--wipe-identity]). Exposed in TUI as
`NomadNet > Service Control > Reinstall NomadNet (idempotent)`.
Preconditions on `rns_alignment.py audit` returning OK; refreshes
the wrapper from `templates/python/nomadnet_wrapper.py` (now the
single source of truth shared with `_create_nomadnet_wrapper` —
wrapper bumped to v8); renders the user unit by substituting
`__NOMADNET_EXEC__` with `<venv-python> <wrapper> --rnsconfig
/etc/reticulum`; then `loginctl enable-linger` + `systemctl --user
enable --now nomadnet`. Re-running on a canonical install is a no-op.

Wrapper-bypass closure: `_get_wrapper_command` now returns `None`
when the pipx venv python isn't found, and every callsite refuses-
loud with a msgbox steering to the canonical installer. The pre-
fix silent fallback to `[nn_path]` is gone. `_find_nomadnet_binary`
similarly refuses anything that isn't `~/.local/bin/nomadnet` with
an adjacent venv `python3`. Tests in
`TestCanonicalNomadnetInstaller`.

**Operator recipe — install-method drift on a fleet box**:
```bash
ssh <box> "bash /opt/meshforge/scripts/install_nomadnet.sh --check"
# RESULT: drifted → run the installer (idempotent):
ssh <box> "bash /opt/meshforge/scripts/install_nomadnet.sh"
```
Or via TUI on the box: NomadNet → Service Control → Reinstall NomadNet.


---
## Issue #41: rpc_key pinning closes the Issue #37/#40 gateway inbound gap (2026-04-21)

**Symptom**: After `ddb40de` the bridge stat `R→M` stayed at zero. Unit tests
proved the bytes-decode path was correct; real inbound LXMF still never fired
`_on_lxmf_receive`. Same root cause as Issue #37, but on the gateway side.

**Root cause**: MeshForge writes three client-only configs in
`/tmp/meshforge_rns_client/` (gateway, TUI RNS commands, map collector).
Each caused `RNS.Reticulum(configdir=…)` to generate a fresh transport
identity, and rnsd's `multiprocessing.connection` authkey is derived from
identity private bytes. Divergent identities → divergent authkeys → every
RPC to rnsd (`get_packet_rssi`, `first_hop_timeout`, etc.) fails
`AuthenticationError: digest sent was rejected`. On the gateway this
aborts inbound link-packet processing before LXMF delivery.

**Fix**: propagate rnsd's `rpc_key` into each client config when pinned.
Completes Issue #40's "Prevention / future work" option (b).

- `src/utils/paths.py` — `ReticulumPaths.get_shared_rpc_key()`: strict
  64-hex reader, lowercase-normalized, rejects malformed / commented-out
  / missing-file. 6 new tests.
- `src/commands/rns.py`, `src/gateway/node_tracker.py`,
  `src/utils/_map_collector_rns.py` — each appends the key when available.
  The `node_tracker.py` site is the R→M=0 unblocker.

**Operator preflight**: `grep '^  rpc_key' /etc/reticulum/config`. If absent,
generate (`openssl rand -hex 32`) and add under `[reticulum]`, then
`sudo systemctl restart rnsd` and any MeshForge consumers. Verify:
`grep '^  rpc_key\|^rpc_key' /tmp/meshforge_rns_client/config` matches.

**Correction (2026-04-21)**: initial implementation shipped with option name
`shared_instance_rpc_key`, which RNS 1.1.x silently ignores — only literal
`rpc_key` is parsed (see `RNS/Reticulum.py` line ~477). The helper and all
three callsites were renamed to write `rpc_key`. Any fleet box carrying the
old option name is equivalent to unpinned — apply `sed -i
s/shared_instance_rpc_key/rpc_key/` to every RNS config on the box (both
`/etc/reticulum/config` and, on split-identity boxes, `/root/.reticulum/config`
and `/home/*/.reticulum/config`) and restart rnsd.

**Prevention**: future client-config writers should call
`get_shared_rpc_key()` rather than hand-rolling a stanza. Worth adding a
preflight warning when the pinned key is absent — today's silent-None
regresses to Issue #37 behavior without a surface error. Cross-reference:
closes out Issue #37 (NomadNet side masked by wrapper `1856b58`) and
Issue #40 (bytes + TX landed in `ddb40de`; this is the inbound complement).


---

## Issue #48: Phase-2 migration inherits source WAL → cold-start stall (2026-04-27)

**Symptom**: After Phase-2 migration (User=root → User=$op), service
restart hung ~3 min in D-state (`ext4_sync_file`) before binding
`:5000`. WAL was 350 MB on the migrated DB.

**Cause**: Migration cp's `*-wal`/`*-shm` sidecars verbatim. New
service's first open checkpoints the inherited WAL → multi-min SD
fsync stall. Phase 1.5 dedup bounds observation-table writes, not
WAL between checkpoints.

**Fix** (Phase A of map-arc): run `PRAGMA wal_checkpoint(TRUNCATE)` on
source DB before cp. WAL → 0 bytes; new service first-open is fast.
Idempotent on clean DB; non-fatal on busy-reader (warns, copies as-is).

**Tests**: `tests/test_migrate_map_service.py` — 6 assertions
(PRAGMA contract, script structure, idempotence, non-fatal path,
end-to-end via subprocess).

**Companion deferred** to Phase D (F3 in `project_map_arc_findings`):
bind-first + 503/warming handler swap so cold starts surface as
"warming" rather than "connection refused" to monitoring.

**Operator diagnosis — stalled `:5000`**:
```bash
sudo cat /proc/$(systemctl show meshforge-map -p MainPID --value)/stack
# ext4_sync_file → SD fsync stall (WAL replay)
ls -lh ~/.local/share/meshforge/node_history.db-wal
# >50MB = active replay, resolves 1-3 min on SD
```

---
## Issue #49: Lean node directory — split "what we know" from "what we observed" (2026-04-28)

**Why**: Single-table `node_observations` with 7d retention forced an
impossible trade — extend retention to keep quiet nodes cached, balloon
the time-series; cut retention to slim the DB, lose silent nodes after
a week. External references (rmap.world, map.meshcore.io, KN6PLV
MeshMap) all separate persistent node directory from time-series.
MeshForge now does too.

**Two tables in `node_history.db`**:
1. `nodes` (new) — one row per `(network, node_id)`. first_seen,
   last_seen, last_lat/lon/altitude, name, role, hardware,
   source_origin, protocol_meta JSON, obs_count. Position **nullable**
   so MeshCore adverts and RNS announces still produce a directory row.
2. `node_observations` (existing) — retention 7d → **48h**. Trajectories
   only; directory answers "did we ever hear this node?" on the long tail.

**Tiered retention** (drives the prune SQL — module-level
`EXTERNAL_BULK_ORIGINS` set is the SSOT):
- Local origins (local_radio, rns_path_table, aredn_local, mqtt_local,
  node_tracker, operator_positions): **30 days**.
- External-bulk (meshcore_public, aredn_worldmap, mqtt_global): **7 days**.
- Hard count cap **50_000 rows**, LRU evict by oldest last_seen.

**Sticky source-origin promotion**: priority lookup
(`local_radio`=100 > `rns_path_table`=90 > `aredn_local`=80 >
`mqtt_local`=70 > `node_tracker`=60 > `operator_positions`=50 >
external bulk=30 > `public_fallback`=20). UPSERT only overwrites
source_origin when incoming priority ≥ existing. A node first heard
via `meshcore_public` promotes to `local_radio` when the radio
actually hears it (moves to 30d tier); reverse demotion never happens.
SQL: `WHEN ? >= ({existing_case})` in the ON CONFLICT branch.

**Endpoints**:
- `GET /api/nodes/directory` — full directory dump as GeoJSON +
  `nodes_without_position` sibling. Superset of `/api/nodes/geojson`.
- `GET /api/status` extended with `directory` block: total, by_network,
  by_source_origin, with/without-position counts, oldest/newest
  last_seen, retention + cap config.

**Files**: `src/utils/node_history.py` (schema +
`_apply_features_to_directory()` + tiered `_maybe_prune()` +
`get_directory_stats/snapshot()`); `src/utils/map_data_collector.py`
(`_tag_source_origin()` per-merge-site, unified-tracker per-network);
`src/utils/map_http_handler.py` (`_serve_directory()` + status block);
`src/utils/db_inventory.py` (DBSpec note).

**Tests** (17 in `tests/test_node_history.py` + 3 in
`tests/test_map_data_collector_diagnostics.py`): UPSERT shape,
position-null preservation, protocol_meta 4 KB cap, sticky promotion
both directions, tiered prune at boundaries, count-cap LRU,
observation retention cut, status block, snapshot split, origin
priority invariant, malformed-feature tolerance.

**Backfill**: lazy. `_init_db()` creates the table; next collect cycle
populates it. No bulk replay from observations.

**Deferred** (call out, separate PRs): cross-fleet federation
("every map sees every box's nodes" — directory is the prerequisite,
user framed "live is another issue"); frontend "offline cached" badge;
meshforge-maps :8808 parallel directory.

**Operator recipe — see what's cached / verify tiers**:
```bash
curl -s http://<box>:5000/api/status | jq '.directory'
sqlite3 ~/.local/share/meshforge/node_history.db <<'EOF'
SELECT source_origin, COUNT(*) AS n,
       printf('%.1f', (julianday('now') - julianday(MIN(last_seen), 'unixepoch'))) AS oldest_d
FROM nodes GROUP BY source_origin ORDER BY n DESC;
EOF
# Expect: meshcore_public oldest_d ≤ 7.0; local_radio oldest_d ≤ 30.0
```


---

## Issue #50: Directory tier retention defeated by UPSERT last_seen rewrite (2026-04-30)

**Symptom (fleet-wide)**: After Issue #49 shipped, `node_history.db`
ballooned on every box that had external-bulk collectors enabled —
volcanoai 2.0 GB, moc3 803 MB, moc1 692 MB, moc 654 MB. moc2 stayed at
19 MB (no `meshcore_public` / `public_fallback` / `aredn_worldmap`).
4 of 5 boxes pinned at exactly 60,298 directory rows — 20% over the
50,000 LRU cap, with `oldest_last_seen == newest_last_seen` in
`/api/status`. The 7d external retention tier never fired.

**Root cause**: external-bulk sources republish their entire dataset
every collect cycle (meshcore.dev = 41k nodes, public_fallback = 14k).
`_apply_features_to_directory` stamped `last_seen = now` at INSERT and
unconditionally overwrote it with `excluded.last_seen = now` on
CONFLICT. Result: every row's tier clock reset to NOW each cycle, so
`directory_retention_external = 7d` could never fire. Only the 50k LRU
cap pruned anything; with 41k meshcore_public rows republished every
cycle, eviction churned >5k rows/cycle and the next cycle re-INSERTed
them immediately.

**Fix** (in `src/utils/node_history.py`):
1. `_build_directory_row` reads `properties.last_heard` from the feature
   for external-bulk origins (`meshcore_public`, `aredn_worldmap`,
   `mqtt_global`, `public_fallback`) and uses it as the row's `last_seen`
   when present and `0 < ts ≤ now`. Local origins always use `now`.
   Future-dated upstream timestamps are clamped to `now` so a misbehaving
   source can't poison the prune horizon.
2. ON CONFLICT clause changed from `last_seen = excluded.last_seen` to
   `last_seen = MAX(nodes.last_seen, excluded.last_seen)`. Re-publishing
   an unchanged upstream record leaves the tier clock alone; only a
   genuinely newer upstream observation advances `last_seen`.
3. `first_seen` decoupled from `last_seen` on INSERT — first_seen is
   always `now` ("when WE first inserted this row"), `last_seen` is the
   upstream-aware candidate. On a fresh row from an old upstream record,
   `first_seen > last_seen` is intentional and accurate.

**Why option 3 (upstream stamp)** over the alternatives in
`project_map_arc_findings.md`:
- "Skip directory writes for external bulk" loses the
  "did we ever hear about this node" answer that Issue #49 added the
  directory for.
- "Conditional last_seen update" required a side-channel signal for
  "is this fresh"; the upstream `last_heard` already encodes that.
- All three external-bulk parsers
  (`_parse_meshcore_public_node`, `_parse_worldmap_row`,
  `_parse_*_public` in `_map_collector_public.py`) already emit
  `properties.last_heard`, so option 3 was a precise low-blast-radius
  edit.

**Tests**: `TestDirectoryUpstreamTimestamp` in `tests/test_node_history.py`
(9 tests) — upstream-stamp wiring, republish-no-advance, newer-upstream-
advances, MAX-monotonic guard against regression, last_heard=0 fallback,
future-clamp, local-origin ignore, unknown-origin ignore, end-to-end
prune at 8d-old upstream.

**Operator recipe — verify the fix on a fleet box**:
```bash
# Pre-fix smoking gun: oldest == newest in /api/status.directory.
# Post-fix (after a collect cycle or two): oldest ages back to ~7d.
curl -s http://<box>:5000/api/status | jq '.directory | {oldest_last_seen, newest_last_seen, total}'
# Confirm divergence, then re-check after 24h: total should drop as
# external rows whose upstream stamps cross the 7d boundary get pruned.
```

**One-time cleanup of pre-fix bloat**: existing rows still carry
`last_seen ≈ NOW`, so the 7d tier won't catch up until they age out
naturally over the next week (or operators force a one-shot prune by
deleting rows where `last_seen > NOW - 60` for external origins, then
letting the next cycle repopulate with correct upstream stamps). Risky
on a busy DB — better to let the fix soak naturally; the hourly prune
+ 50k LRU cap keeps growth bounded in the meantime.


---

## Issue #51: Issue #50 wiring unreachable — meshcore parser emitted ISO-8601 string, not Unix epoch (2026-04-30)

**Symptom**: After fdee95e shipped Issue #50/F7 to the fleet, post-restart
verification showed 0% upstream-stamped rows on volcanoai. All 58,598
external-bulk rows had `last_seen ≈ NOW`. The 7d external-retention tier
still did not fire; the smoking-gun "oldest == newest" pattern persisted.

**Root cause**: `map.meshcore.dev/api/v1/nodes` returns `last_advert` as
ISO-8601 string (`'2026-04-27T19:45:54.000Z'`), not Unix epoch.
`_parse_meshcore_public_node` passed it through raw to
`properties.last_heard`. Then `_build_directory_row`'s `float(upstream)`
call raised `ValueError`, the bare `except (TypeError, ValueError)`
swallowed it, and `last_seen` silently fell back to `now`. The Issue #50
wiring was reachable in unit tests (which used already-normalized
numeric `time.time() - delta` fixtures) but unreachable in production
against the real upstream payload shape.

**Fix** (4a9985e): inline ISO-8601 → Unix epoch normalization in
`_parse_meshcore_public_node`, mirroring the existing pattern in
`_parse_worldmap_row` (`datetime.fromisoformat(...).timestamp()`).
Numeric pass-through preserves forward-compat. Failed parse →
`last_heard=0.0`, which `_build_directory_row` treats as "no credible
upstream stamp" → falls back to `now` (correct semantics for genuinely
unstamped rows).

**Tests**: 5 new in `TestMeshCorePublicCollector` covering real-shape
ISO-8601 with `.000Z` suffix, numeric pass-through (forward-compat),
invalid-string fallback to 0.0, missing field, and end-to-end round-trip
through `_build_directory_row` to confirm the F7 contract holds against
real upstream payload shape.

**Verification post-rollout** (volcanoai, 2026-04-30 22:50 UTC):
- 25.6% of meshcore_public rows are now upstream-stamped (`first_seen >
  last_seen`); the remaining 74.4% are pre-fix-NOW rows that will age
  out over 7d via the now-functional tier prune.
- last_seen range stretches from 56-year-old upstream stamps (1970-ish
  legitimate-or-zero entries upstream) to NOW.
- Next prune cycle is expected to evict tens of thousands of rows whose
  upstream `last_heard` is already > 7d old.

**Deployment cost** (per-box, observed): ~7 min warming on volcanoai
(480 MB WAL fsync on Pi-class SD). Other fleet boxes have
`enable_meshcore_public: false` and clear in 60-90s — they federate
meshcore_public rows from volcanoai instead of fetching independently.

**Prevention**: tests must use real upstream payload shape, not
synthetic already-normalized stand-ins. Audit other parsers for the
same gap when introducing analogous schema-aware flow logic. The
`TestMeshCorePublicCollector` round-trip pattern (parser → directory
row tuple) is the regression-prevention shape for similar future work.


---

## Issue #57: Gateway data-path watchdog — `bounded_call` over RNS RPC hot path (2026-05-17)

**Symptom (latent, not yet field-validated post-fix)**: The gateway's
hot-path RNS RPC calls (`RNS.Transport.has_path/request_path`,
`Identity.recall`, `LXMRouter.handle_outbound`, `LXMF.LXMessage()`
ctor) ran under `call_boundary()` which **logs slow calls but never
aborts them**. If rnsd's RPC listener wedged after init (the kernel
`unix_wait_for_peer` hang documented in
`project_rnsd_rpc_listener_wedge`), gateway threads hung silently
forever — no exception, downlinks just stopped, systemd reported
`active (running)`. Lab tracer survived this via
`_lab_common.bounded_block`; the actual production bridge didn't.

**Fix (PR-1 of the A+B+C arc, Plan
`fix-federation-persistent-issues-2026-05-17.md`)**:

- New `src/utils/wedge_events.py` — bounded `deque(maxlen=200)` +
  `publish/recent/subscribe` pub-sub. Forensic trail consumed by
  `bridge_cli` (live debug) and Fork B's recovery actor (future PR).
- New `src/gateway/bounded_rpc.py` — `bounded_call(label, fn, *args,
  target, timeout_s, threshold_s, on_wedge, exit_on_wedge, **kwargs)`.
  Composes `_lab_common.bounded_block` over `timed_boundary` so
  p50/p95/p99 metrics keep populating. Default `on_wedge` bumps
  `rns_call_wedge_total[label]` + publishes a `WedgeEvent`, then the
  watchdog `os._exit(2)`s — systemd restarts the gateway (strictly
  better than silent hang). Env-var per-label overrides
  (`MESHFORGE_BOUNDED_RPC_TIMEOUT_*`) for operator escape.
- `src/gateway/circuit_breaker.py` — added
  `CircuitBreaker.trip_open(reason)` + registry wrapper. Single-event
  fast-path to OPEN; idempotent on already-open. Used by the bridge's
  composite `on_wedge` so a wedged destination is shed before
  process abort.
- `src/gateway/rns_bridge.py` — 11 call sites migrated from
  `call_boundary` to `bounded_call` with per-kind budgets: `has_path`
  3 s, `request_path` 5 s, `Identity.recall` 3 s, `LXMessage()` ctor
  5 s, `handle_outbound` 15 s. Composite `on_wedge` hook trips the
  circuit breaker on the destination's hash before calling default
  publish-+-counter.
- `src/gateway/node_tracker.py` — `path_table` access wrapped in
  `bounded_call` (`rnsd.path_table`, 2 s) — the property has been
  observed to block under wedge.

**Tests** (42 new): `test_wedge_events.py` (17), `test_bounded_rpc.py`
(19), `test_circuit_breaker.py` (+6 for `trip_open`).

**Verify**: `ssh <box> 'pkill -STOP rnsd'` + gateway send → journal
shows WEDGED + process exit + systemd restart; release with `-CONT`.
PR-2 (Fork B) and PR-3 (Fork C) ship next on this substrate. Plan:
`~/.claude/plans/fix-federation-persistent-issues-2026-05-17.md`.


---

## Issue #12: RNS "Address Already in Use" (archived 2026-05-20)

**Rule**: Never call `RNS.Reticulum()` without `configdir=` when rnsd is running.

MeshForge creates a client-only config in `/tmp/meshforge_rns_client/` with
`share_instance = Yes` and no interface definitions, allowing connection to
rnsd without binding ports.

Location: `src/gateway/node_tracker.py` — `_init_rns_main_thread()`

Enforced by lint MF009 and regression test `TestRNSReticulumNoConfigdir`.

---

## Issue #22: Never Overwrite meshtasticd's config.yaml (archived 2026-05-20)

**Rule**: Check for existing valid config before touching it.

```
/etc/meshtasticd/
├── config.yaml     # PROVIDED BY meshtasticd — DO NOT OVERWRITE
├── available.d/    # HAT templates — PROVIDED BY meshtasticd — DO NOT CREATE
└── config.d/       # User's active HAT config — COPY from available.d/
```

Radio parameters (Bandwidth, SpreadFactor, TXpower) are set via
`meshtastic --set lora.modem_preset` and stored internally — **NEVER in yaml files**.

MeshForge's job: Help users SELECT HATs from meshtasticd's `available.d/`, COPY to
`config.d/`. Never overwrite `config.yaml` if it has a `Webserver:` section.

Superseded in part by Issue #58's HAT-overlay sanitizer (forbidden-keys list) that
catches the inverse failure: a HAT template smuggling `Webserver:` overrides into
`config.d/`.

---

## Issue #23: Post-Install Verification (archived 2026-05-20)

**Rule**: Never mark install "complete" until verification passes.

`scripts/verify_post_install.sh` checks: meshtasticd binary, config.yaml validity,
Webserver section, port 9443, radio detection, config.d/, rnsd, udev rules.
Also available via `meshforge --verify-install`.

---

## Issue #58: Upstream HAT template smuggled `Webserver: Port: 443` → :9443 silently moved (2026-05-18)

**Symptom**: moc3's dashboard showed `meshtasticd` as the active-but-
unreachable yellow ◐ surfaced by the new probe in commit `8b06ebd`.
Daemon reported `active (running)` for 18h, `:4403` was bound, but
nothing answered on `:9443`. Every MeshForge consumer that posts to
`https://127.0.0.1:9443/api/v1/toradio` (the gateway TX SSOT in
`meshtastic_protobuf_client.send_text_direct`) failed silently — moc3
couldn't bridge a single RNS→Mesh downlink the whole time.

**Root cause**: `/etc/meshtasticd/available.d/lora-MeshAdv-900M30S.yaml`
shipped by `chrismyers2000/MeshAdv-Pi-Hat` (vendored into meshtasticd
2.7.15) carries a stray `Webserver: Port: 443` block that has nothing
to do with the HAT's radio config. The standard activation flow —
`cp available.d/<hat>.yaml config.d/` — merges this overlay on top of
`/etc/meshtasticd/config.yaml`, where `Port: 9443` lives. Overlay wins.
Meshtasticd happily binds `:443` instead. The base config file is
untouched (Issue #22's invariant holds), so visual inspection of
`config.yaml` doesn't reveal the override; only checking the live
listening port catches it. moc and moc2 use the same HAT name but
installed earlier, before the upstream template gained this stray
block, so their `config.d/` copies are clean.

**Fix (code)**: `src/launcher_tui/handlers/meshtasticd_config.py` —
`_HAT_OVERLAY_FORBIDDEN_KEYS = {Webserver, TCP, Logging, MQTT,
Bluetooth, General}` plus `_sanitize_hat_overlay(text) -> (yaml,
stripped[])`. `activate_hardware_config` now reads the source, strips
forbidden top-level blocks, writes the cleaned text, and warns with
the stripped key list. YAML parse errors pass through untouched —
meshtasticd will surface them loudly rather than silently mangling
operator content.

**Fix (moc3)**: copied moc's clean `config.d/lora-MeshAdv-900M30S.yaml`
over the broken one, restarted meshtasticd. `:9443` rebound in <5s,
gateway HTTPS handshake + `/api/v1/fromradio` both returned 200, status
bar flipped from `'-'` (SYM_STOPPED) back to `'*'` (SYM_RUNNING).

**Tests** (`tests/test_hat_overlay_sanitizer.py`, 7 assertions):
the moc3-actual broken template content is pinned inline as
`MOC3_BROKEN_TEMPLATE`. `TestSanitizerStripsTheMoc3Webserver` asserts
(a) Webserver vanishes from the parsed output, (b) the literal byte
string `Port: 443` is nowhere in the sanitized text, (c) the Lora
block survives intact. `TestSanitizerLeavesCleanTemplatesAlone` keeps
the sanitizer from rewriting healthy templates. `TestSanitizerFailsSafe`
covers YAML parse error + non-mapping top-level (both pass through
unchanged). `TestForbiddenKeysContract::test_webserver_is_forbidden`
locks `Webserver` in the forbidden set so a future cleanup can't
silently drop it.

**Operator detection recipe** (works on any fleet box):
```bash
ssh <box> "ss -tnlp 2>/dev/null | grep meshtasticd"
# Healthy:    LISTEN ... 0.0.0.0:9443 + 0.0.0.0:4403
# Zombie:     LISTEN ... 0.0.0.0:443  + 0.0.0.0:4403   ← upstream template bit you
```

**Companion to Issue #8b06ebd** (status_bar/dashboard distinguishing
active-but-unreachable from running): the UI surfaces the zombie; the
sanitizer prevents it on first activation; the upstream issue to
`chrismyers2000/MeshAdv-Pi-Hat` will fix the source.




---

## Issue #59: Federation polls a permanently-failing peer every cycle — exponential backoff (2026-05-18)

**Symptom**: Operational survey of moc/moc1/moc2/moc3 showed every box's
`/api/status.federation.peer_status[]` had moc3 stuck at `ok=false,
last_error=Connection refused, consecutive_failures` climbing.
Reason: moc3 is gateway-only per the fleet topology — it has no
`meshforge-map.service`, no `:5000` listener. Federation kept hitting
it every 60s anyway, every cycle failed identically, the counter
climbed forever. The row drowned out genuine failures that operators
needed to spot in the rollup.

Broader pattern: any peer that's been unreachable for a while (a box
in a long reboot, a network partition, an intentionally-decommissioned
host that's still in fleet.json) produces the same noise — fixed-
interval polling has no way to step back.

**Root cause**: `FederationCollector.poll_once` polled every peer in
`self._peers` on every cycle, regardless of failure history. The
`consecutive_failures` counter was already tracked (Issue #54), but
nothing acted on it.

**Fix** (Option B per the 2026-05-18 lab-vs-handoff design call —
preferred over surgical roster cleanup because the lab is now a
handoff target for an external dev, and code-shape fixes beat
config-shape fixes when state drift across deployments is a risk):

`src/utils/map_federation.py`:
- New `FederationPeerStatus` fields: `in_backoff: bool`,
  `next_eligible_poll_ts: Optional[float]`, `backoff_multiplier: int`.
- New `FederationCollector` knobs (defaults exposed at module level):
  `backoff_threshold=3` (failures before engaging), `backoff_base=2`
  (exponential factor), `backoff_max_multiplier=10` (cap at 10×
  poll_interval). `time_fn` injected for testable clock control.
- New `_compute_backoff(consecutive_failures, now)` pure helper —
  shared by both branches, math pinned by `TestComputeBackoffPure`.
- `poll_once` now buckets peers into `due_peers` (next_eligible_poll_ts
  is None or ≤ now) and `skipped_peers`. Skipped peers carry forward
  their last status unchanged except for `peer_name` refresh, so
  `/api/status` shows the labeled row, not a phantom-absent peer.
- Engage/clear transitions log at INFO level once each so operators
  see the state change without log flooding.

`src/utils/map_http_handler.py`:
- `/api/status.federation.peer_status[]` now serializes `in_backoff`,
  `backoff_multiplier`, `next_eligible_poll_ts` per peer. Visibility
  per the design principle: "A failed system saying I'm failing in
  *this specific way* is worth more than a quiet one."

**Tests** (13 new in `tests/test_map_federation.py`):
- `TestBackoffEngages` (2): below-threshold stays active; threshold-th
  failure flips in_backoff with multiplier=1 and stamps next_eligible.
- `TestBackoffEscalates` (2): multiplier doubles per failure (1→2→4→8);
  capped at `max_multiplier` past the integer-overflow horizon.
- `TestBackoffSkipsPolls` (2): peer in active backoff window is NOT
  fetched (call_count unchanged); becomes eligible exactly when clock
  crosses next_eligible_poll_ts.
- `TestBackoffRecovery` (1): one successful poll clears all backoff
  state (multiplier=1, in_backoff=False, next_eligible=None,
  consecutive_failures=0).
- `TestBackoffMultiPeerIsolation` (1): healthy peer keeps getting
  polled while a separate peer is in backoff — the bad peer doesn't
  suppress the good one.
- `TestBackoffStateInCarriedSnapshot` (1): a skipped peer still has
  its row in `/api/status` with `in_backoff=True` (so the operator
  sees "labeled, paused" not "missing").
- `TestComputeBackoffPure` (3): the math helper is pinned in isolation
  — below-threshold, at-threshold, far-above (capped).

**Operator detection recipe**:
```bash
curl -s http://<box>:5000/api/status | \
  jq '.federation.peer_status[] | select(.in_backoff) |
      {peer_name, hostname, consecutive_failures, backoff_multiplier,
       next_eligible_poll_ts, last_error}'
# Empty output = no peers in backoff = federation is healthy
# Rows = peers the collector has self-quieted; check last_error to see why
```

**Companion to Issues #54 (peer_name correlation) and #55 (`/fleet/slo`
latency cliff)**: the federation triad — diagnostics (#54), raw budget
(#55), and now self-pacing (#59) — collectively turn "federation
persistent issues" from a recurring class into a closed loop. moc3's
roster cleanup (the design call deferred at the start of this turn)
is now moot: the system handles it.




---

## Issue #60: Systemd sandbox path drift class — preflight + audit (2026-05-18)

**Class**: A hardened systemd unit (``ProtectHome=read-only`` +
curated ``ReadWritePaths=``) drifts from the dirs the code actually
writes when a refactor moves state to a new bucket. The service stays
``active (running)`` while every write fails inside a callback
exception. Issue #58 was the canonical instance — commit ``a420829``
moved delivery_counters to ``~/.local/share/meshforge/`` but the unit
only whitelisted ``~/.config`` and ``~/.cache``. moc3 logged
``sqlite3.OperationalError: unable to open database file`` ~48/hr for
18h before detection — the entire "honest delivery counters" feature
non-functional in production.

**Why this class is dangerous**:
- Code change (the path move) and ops change (ReadWritePaths) live in
  separate files connected only by convention.
- Runtime failure is in an exception handler, not main loop — service
  reports `active`, monitoring doesn't fire.
- Unit tests run outside the sandbox, so they can't see the trap.
- Detection requires noticing the side-effect (empty table) or
  grepping journal for the silent exception.

**Surface audit (2026-05-18)**: Two MeshForge services run hardened
— ``meshforge-gateway.service`` (this repo) and
``meshforge-maps.service`` (sister :8808). Five SQLite DBs live in
``_meshforge_data_dir() = ~/.local/share/meshforge/``: ``node_history``,
``offline_sync``, ``traceroute_history``, ``presentation_capture``,
``delivery_counters``. Eleven more DBs and settings/fleet.json live in
``_meshforge_config_dir()``. The data-dir bucket is the newer addition
(Issue #29 / db_inventory) and the most likely to be missed by
predates-data-dir unit templates.

**Cure (this commit) — two layers**:

1. **Runtime preflight** (Option B). New
   ``src/utils/sandbox_check.py`` with ``meshforge_writable_paths()``,
   ``verify_writable_paths()``, and ``assert_writable_or_exit()``.
   Wired into ``src/gateway/bridge_cli.py:main()`` near the top, before
   any DB open. On drift, the gateway exits with code 2 and a precise
   operator-actionable error message naming the missing bucket and the
   ReadWritePaths line to add. Tests:
   ``tests/test_sandbox_check.py`` (15 assertions) including a verbatim
   reconstruction of the moc3 incident shape under
   ``TestIssue58ClassRegression``.

2. **CI audit** (Option A). New MF017 in ``scripts/lint.py`` walks
   ``contrib/systemd/*.service.in``; any unit with
   ``ProtectHome=read-only`` must include all three meshforge buckets
   in ``ReadWritePaths=``. Inline ``# audit-skip: <reason>`` comment
   opts out explicitly — the marker is the signal that the omission is
   deliberate, not drift. Tests: ``tests/test_lint_mf017.py`` (8
   assertions) including locking the real repo content via
   ``TestMF017RealRepoUnits::test_real_contrib_systemd_passes``.

**Latent risk closed in same turn**: moc1 and moc2's live
``meshforge-gateway.service`` units still had the pre-Issue-#58
ReadWritePaths shape (gateway is inactive on those boxes, so the
trap was dormant). Patched in place via ``sed`` + ``daemon-reload``
— now matches the repo template. The whole fleet is consistent.

**Operator detection recipe** (for the next instance of this class):
```bash
# On startup: gateway either runs cleanly or exits with a specific
# missing-path error. No more silent-callback-exception class.
sudo journalctl -u meshforge-gateway --since "5 min ago" --no-pager \
  | grep -E "sandbox writable-path check FAILED|ReadWritePaths"
# At PR time: MF017 audit refuses to merge a hardened unit that
# omits a required bucket without an # audit-skip: marker.
python3 scripts/lint.py --all
```

**Design note — why both layers**: A catches the gap at PR time so it
never ships; B catches it at install time on a fleet box whose unit
predates the audit. A's failure mode is "your PR fails CI"; B's is
"your service refuses to start with a precise error message." Two
cheap layers, neither expensive. The "lab today, deploys tomorrow"
framing (Issue #59's design call) drove the choice — the next operator
inheriting this codebase doesn't need to know which file to update; the
system either runs cleanly or tells them exactly what's wrong.


---

## Issue #61: `meshforge-map.service` daemon-mode SIGTERM deadlock (2026-05-18)

**Symptom**: `meshforge-map.service` stuck `deactivating` 5+ min on
moc2 during 2026-05-18 deploy. Sub-systems stopped cleanly at 10:55:05;
main thread refused to join (`futex_wait` per `/proc/PID/stack`); past
`TimeoutStopSec=300` → manual SIGKILL. Reliability backlog #3.

**Root cause**: stdlib `socketserver.BaseServer.shutdown()` invariant —
"must be called while serve_forever() is running in a different thread
otherwise it will deadlock." MeshForge's daemon path (`--daemon` →
`server.start()`) runs `serve_forever()` on the **main thread**
(`map_data_service.py`). Python routes signals to the main thread, so
the SIGTERM handler synchronously called `server.stop()` →
`_server.shutdown()` → blocked on `__is_shut_down.wait()`, which only
the `serve_forever` loop can set. Loop couldn't iterate because main
was inside `wait()`. Classic single-thread `socketserver` deadlock;
every restart since daemon-path introduction silently hit `TimeoutStopSec`
and got SIGKILL'd — operator only caught it during a watched deploy.

**Fix**: `_build_daemon_signal_handler()` (module-level, testable) —
handler spawns a daemon thread `map-shutdown` for `server.stop()`. Main
thread stays free to observe `__shutdown_request` next poll cycle and
exit `serve_forever()` naturally. Second signal during shutdown →
`os._exit(1)` so a wedged cleanup thread can't trap the process.

**Tests** (`tests/test_map_daemon_shutdown.py`, 6 assertions):
regression-pinning test deadlocks under pytest timeout if the handler
ever inlines `stop()` again; thread-shape lock (name `map-shutdown`,
daemon=True); escalation path; PID-file removal under both success
and exception; positive control proving cross-thread `ThreadingHTTPServer.shutdown()` works.

**Operator detection** (for the next instance of this class):
```bash
ssh <box> "ps -eLo pid,tid,comm | grep map-shutdown"
# Thread present during a hang → something else wedged.
# Thread absent during a hang → regression; re-run
# tests/test_map_daemon_shutdown.py.
```

**Fleet exposure**: every box running `meshforge-map.service` (moc,
moc1, moc2, moc3, volcanoai) was silently hitting this on every
restart. Post-fix expected shutdown <1s.


---

## Issue #62: Config-layering — saved defaults block future default bumps (2026-05-18)

**Symptom**: Issue #56's `DEFAULT_TIMEOUT` 5→30 bump never took effect
on the fleet — every box's `map_settings.json` had stale
`federation_timeout_seconds: 5` pinned. Required manual `jq` edits per
box on 2026-05-18 deploy. Same trap for every future default bump.
Reliability backlog #6.

**Root cause**: `SettingsManager.save()` persisted the **entire**
merged dict (`defaults | overrides`). First save() for any change made
every default a "saved value" — code-default bumps could never climb
over the stale persisted value. Secondary dual-default hazard at
`map_data_collector.py:330` (`.get(..., 5)` while SettingsManager
default was 30).

**Fix** (`src/utils/common.py`): `SettingsManager` now tracks
`_explicit_keys` — which keys are user-set vs default-derived.
`save()` only persists explicit keys, so defaults never get baked in.
Plus `stale_defaults={key: [old_value, ...]}` constructor param:
load() drops saved matches and reverts to current default, then
auto-rewrites the file once so the stale value is purged from disk
(no repeated log spam, no resurfacing). Dual-default cleanup aligns
the `.get()` fallback with the SettingsManager default.

**Live validation** against VolcanoAI's stale file (2026-05-18):
`federation_timeout_seconds`: 5 on-disk → 30 in-memory; on-disk key
removed; `selected_region=hawaii` preserved.

**Tests** (15): `TestExplicitKeyTrackingIssue62` (5),
`TestStaleDefaultsRegistryIssue62` (6) in `tests/test_common.py`;
`TestStaleFederationTimeoutMigrationIssue62` (3) in
`tests/test_map_collector_federation.py`; plus
`test_no_file_means_no_auto_save_on_fresh_install`.

**Going-forward recipe** for the next default bump:
1. Change the value in the `defaults={}` block.
2. Add `stale_defaults={"key": [OLD_VALUE]}` to the constructor
   (extend the list if there's already a stale history).
3. Next fleet pull → migrates automatically; operator does nothing.


---

## Issue #63: delivery_counters write-path canary — surface silent failures (2026-05-18)

**Symptom**: Issue #58 was "fixed" by patching the sandbox ReadWritePaths,
but verification was a synthetic write inside the systemd profile. If
something else broke the write path (mid-run permission change, schema
corruption, disk full), nothing surfaced until natural traffic flowed
hours later — Issue #58 itself burned 18h of silent `sqlite3.OperationalError`
warnings before detection. Reliability backlog #2.

**Root cause class**: `DeliveryCounters.record()` wraps `_persist()` in
`try/except sqlite3.Error: logger.warning(...)`. Operator visibility into
write-path failures required grep'ing journald — too slow when the
delivery counters are the operator's primary view into bridge behavior.

**Fix** (`src/gateway/delivery_counters.py`):
1. **Startup preflight** at `DeliveryCounters.__init__`: writes `meta.preflight_ts` + `meta.preflight_ok` and reads back. Failure logs at **ERROR** and surfaces in `snapshot()["health"]`. Catches Issue #58 class at construction, not 18h later.
2. **Runtime write-error tracking**: `record()` increments `consecutive_write_errors` on every failure, clears it on every success. First failure logs ERROR; subsequent throttle to DEBUG; recovery logs INFO with the prior failure count. snapshot surfaces `consecutive_write_errors`, `last_write_error_ts`, `last_write_error`.
3. **Cross-process visibility**: preflight result persists to the DB so the map daemon's reader-side `snapshot()` sees the gateway's writer-side preflight. `health.last_successful_write_ts` aliases `meta.last_event_ts` — the natural heartbeat for "writes are flowing."

**Health block shape** (returned in `/api/gateway/delivery.health`):
```json
{
  "db_path": "/home/<op>/.local/share/meshforge/delivery_counters.db",
  "preflight_ok": true,
  "preflight_ts": 1779148881.1,
  "preflight_error": null,
  "last_successful_write_ts": 1779148881.1,
  "consecutive_write_errors": 0,
  "last_write_error_ts": null,
  "last_write_error": null
}
```

**Tests** (11 new in `tests/test_delivery_counters.py`):
- `TestPreflightHealthy` (3) — preflight runs at construction, populates health block, persists for cross-process reads.
- `TestPreflightFailureSurfaces` (2) — failure logs at ERROR with the actual sqlite3 message; snapshot reflects `preflight_ok=False`.
- `TestRuntimeWriteErrorTracking` (4) — counter increments, recovery clears, first-failure ERROR throttling, recovery INFO log.
- `TestLastSuccessfulWriteTsHeartbeat` (2) — heartbeat aliases `last_event_ts`; doesn't advance on write failure (so stale heartbeat = real signal).

**Operator detection recipes**:
```bash
# Is the write path working right now on a fleet box?
curl -s http://<box>:5000/api/gateway/delivery \
  | jq '.health | {preflight_ok, consecutive_write_errors, last_write_error,
                   age_s: (now - .last_successful_write_ts)}'
# Healthy: preflight_ok=true, consecutive_write_errors=0,
#          last_write_error=null, age_s < expected traffic interval.

# Startup-time preflight failures:
sudo journalctl -u meshforge-gateway --since "5 min ago" \
  | grep -E "delivery_counters preflight (OK|FAILED)"
```

**Why not also a periodic heartbeat thread**: considered, deferred.
The combination of (1) startup preflight + (2) runtime error tracking
+ (3) last-successful-write heartbeat already catches every Issue #58
class. A dedicated heartbeat thread would catch the "process running,
zero natural traffic, write path silently fails" case — currently
unfalsifiable on a quiet fleet. If that case bites in practice, add a
thread that bumps `meta.heartbeat_ts` every 60s; the test harness
already handles instance state vs persisted state.



---

## Issue #64: `/api/nodes/directory` gzip negotiation + size-budget alarm (2026-05-18)

**Symptom**: `/api/nodes/directory` at 35 MB on moc; Issue #56 bumped
federation timeout 5→30s to fit; trajectory unbounded (~30× since the
1 MB original). Reliability backlog #5.

**Root cause**: `_serve_json()` already supported gzip when clients
sent `Accept-Encoding`, but `fetch_peer_directory` (`map_federation.py`)
never asked. urllib doesn't auto-decode like `requests` — needed
manual handling, so server-side gzip was wasted on the federation
hot path.

**Fix**:
- `map_federation.fetch_peer_directory` now sends
  `Accept-Encoding: gzip`, decodes via `gzip.decompress()`, with a
  `max_decompressed_bytes` cap (10× wire cap) for zip-bomb defense.
  Uncompressed responses still work for pre-fix peers.
- `node_history.record_directory_serialized_size()` called by
  `_serve_directory()` via a new `size_observer` callback on
  `_serve_json()`. `get_directory_stats()` returns
  `size_bytes_raw`/`_compressed`, `size_compression_ratio`,
  `size_alarm_threshold_bytes`, `size_alarm`. Threshold
  `DEFAULT_DIRECTORY_SIZE_ALARM_BYTES = 40 MB` (~80% of the federation
  client's 50 MB hard cap). Cache invalidates on record so operators
  see fresh bytes, not stale 5-min snapshots.

**Live measurement on moc** (2026-05-18): 35.7 MB raw → 4.7 MB on the
wire = **7.6× compression**. Federation poll wall-time well under the
60s cycle again.

**Tests** (15 new): `TestGzipNegotiationIssue64` (5) in
`tests/test_map_federation.py`; `TestDirectorySizeBudgetAlarmIssue64`
(6) in `tests/test_node_history.py`;
`TestServeJsonSizeObserverIssue64` (4) in
`tests/test_map_http_handler.py`.

**Operator recipes**:
```bash
# Wire savings:
curl -sv -H "Accept-Encoding: gzip" http://<box>:5000/api/nodes/directory \
  -o /dev/null 2>&1 | grep -E "Content-(Length|Encoding)"
# Size-budget gauge:
curl -s http://<box>:5000/api/status | jq '.directory | {size_bytes_raw,
  size_bytes_compressed, size_alarm, size_alarm_threshold_bytes}'
```

**Deferred**: cursor pagination + since-timestamp incremental sync
remain available if/when gzip's multi-year runway runs out.

---

## Issue #65: Two-tier federation backoff cap — long-outage cadence (2026-05-18)

**Class**: Issue #59 gave the federation collector exponential backoff
with a single `max_multiplier` (default 10× = 10 min between polls).
Operational survey on 2026-05-18 showed moc3 — a permanently gateway-
only box with no `/api/nodes/directory` listener — sitting at `cf=9
mult=10` within ~9 cycles and polling every 10 min forever (144
doomed polls/day). The same single value picks the *transient outage*
case (reboot/blip — needs ≤10 min recovery detection) and the
*permanent outage* case (gateway-only box, never coming back) — two
cases with different "right answers."

**Fix** (`src/utils/map_federation.py`): second-tier cap. New defaults
`DEFAULT_BACKOFF_EXTENDED_THRESHOLD=40` (failures past which tier-2
kicks in, ≈6 h continuous failure at tier-1 cap + default 60 s poll
interval) and `DEFAULT_BACKOFF_EXTENDED_MAX_MULTIPLIER=60` (≈1 h
between polls). `_compute_backoff` picks tier-2 cap when
`consecutive_failures ≥ extended_threshold`; tier-1 below. Exponential
ramp continues smoothly toward whichever cap is active. New
`backoff_extended_threshold` / `backoff_extended_max_multiplier`
constructor knobs; both clamp so tier-2 is always strictly past tier-1
(`threshold+1`, `≥ tier-1 cap`). Tier-2 entry logs at INFO exactly
once on the transition where prior multiplier ≤ tier-1 cap and new
multiplier > tier-1 cap — same one-shot pattern as the tier-1 engage
log. `backoff_multiplier=60` in `/api/status.federation.peer_status[]`
is the operator-visible signal "this peer has been gone for a long
time" — different shape from tier-1 `=10`.

**Why these numbers**: with default `poll_interval=60s` and tier-1 cap
of 10, a peer reaches the cap at cf≈7 (~30 min of continuous failure)
and then accumulates failures every 10 min. cf=40 corresponds to
about 6 hours of continuous failure — well past any reboot/network
blip, and the threshold above which "this is a real, long outage" is
a safe inference. Tier-2 cap of 60 (= 1 hr between polls) keeps the
peer in the rotation so genuine recovery is still detected, while
cutting wasted traffic 6× compared to tier-1 cap.

**Tests** (8 new in
`tests/test_map_federation.py::TestBackoffExtendedCapIssue65`):
below-extended-threshold uses tier-1 cap; at extended threshold steps
to tier-2 cap; far above stays at tier-2 cap; clamping (extended
threshold ≤ primary threshold ⇒ clamp; extended cap < tier-1 cap ⇒
clamp); recovery clears tier-2 state; tier-2 entry logs exactly once;
defaults lock test pinning the documented values. Existing
`test_far_above_threshold_caps_at_max` updated to set
`backoff_extended_threshold=10**6` so it still pins tier-1 behavior
in isolation.

**Operator detection recipe**:
```bash
curl -s http://<box>:5000/api/status | jq \
  '.federation.peer_status[] |
   select(.backoff_multiplier == 60) |
   {peer_name, hostname, consecutive_failures, last_error,
    next_eligible_poll_ts}'
# Empty = no peers in long-outage cadence.
# Rows = peers down ≥ ~6h continuous; check last_error/peer_name to
# decide if it's a known-gateway-only box vs an unexpected long outage.
```

**Closes the federation triad's last open knob** (reliability backlog
#1): Issues #54 (peer_name correlation), #55 (`/fleet/slo` budget),
#56 (timeout for big bodies), #59 (single-tier backoff), #64 (gzip +
size alarm), and now #65 (two-tier cap) collectively turn federation-
persistent-issues from a recurring class into a closed loop.


---

# Archived 2026-06-07 (MF012 trim — body moved verbatim from persistent_issues.md)

## Issue #68: rnsd hard-wedge → meshforge-map main thread silent-stuck in `unix_stream_connect` (2026-05-20)

**Symptom**: moc1's `meshforge-map.service` was `active (running)` for
56 min but never bound `:5000`. Background threads (WebSocket :5001,
MQTT) kept logging normally. No error, no traceback. Visible only via
federation peer_status showing moc1 unreachable.

**Root cause**: rnsd hard-wedged — `active (running)` per systemd,
but `rnstatus` timed out, journal silent, kernel showed `SYN-SENT`
piling up on `@rns/default`. `MapServer.start()`
(`src/utils/map_data_service.py:590`) calls `init_rns_singleton()`
(`src/utils/_map_collector_rns.py:259`) → `_RNS.Reticulum(configdir=...)`
which `connect()`s the shared-instance Unix socket uncapped. When
rnsd doesn't accept, the syscall blocks indefinitely. Main thread
wedged → HTTP bind never ran. Background threads were started before
RNS init, so they kept logging.

**Detection** — kernel signals are the only honest ones:
```bash
PID=$(systemctl show meshforge-map.service -p MainPID --value)
sudo cat /proc/$PID/task/$PID/stack   # unix_wait_for_peer / unix_stream_connect
timeout 5 rnstatus || echo "rnsd RPC wedged"
sudo ss -xnp | grep '@rns/' | grep -c SYN-SENT   # >0 = clients piled up
```

**Recovery** (deterministic):
```bash
sudo systemctl stop meshforge-map.service     # release blocked connect()
sudo systemctl restart rnsd.service           # may SIGKILL after TimeoutStopSec
sudo systemctl start meshforge-map.service    # binds :5000 in ~1.4s
```

**Class**: variant of "service-running-but-not-serving" (cf #58, #61,
#63). Novel shape: *main thread* stuck in a kernel syscall while
background threads keep logging — all userspace signals say healthy.

**Prevention (IMPLEMENTED 2026-05-29, RNS T2-isolate arc sub-arc C)**: the
deferred pre-flight is now real and central. `utils/rns_init.py::open_reticulum`
— the project-wide guarded RNS-init chokepoint — runs a bounded `socket.AF_UNIX`
connect probe (`_probe_shared_instance_connect`, default 5s) against
`@rns/<instance>` BEFORE constructing. `settimeout()` makes the connect
interruptible (unlike RNS's internal uninterruptible connect that hangs the
thread); on timeout it returns `None` (degrade) so the caller keeps serving its
other legs instead of hanging. A passive `/proc/net/unix` presence scan can't
tell "accepting" from "wedged" — only the active connect can. All in-process
callers (map `init_rns_singleton`, gateway `_rns_bridge_connection`,
`node_tracker`, `commands/rns`) route through it; raw construction is banned by
**lint MF019 + `TestRNSReticulumChokepoint`**. The construct still carries the
`os._exit` watchdog backstop for the rare "probe passed, then wedged" race.
See `.claude/plans/rns_t2_isolate_arc.md`.

**FIXED AT SOURCE (2026-05-30, fork `rns 1.2.5+mf.1`, `6fb9a9ec`)**: now an
in-library cure, not just a MeshForge guard. `LocalClientInterface.connect()`
brackets the shared-instance connect with `settimeout(5s, env
RNS_LOCAL_CONNECT_TIMEOUT)` → a wedged rnsd raises `socket.timeout` (reconnect
retries / falls back to standalone) instead of hanging in `unix_stream_connect`.
Fork test `tests/meshforge_local_connect.py` (4). The `rns_init.py` probe +
`os._exit` backstop STAY as defense-in-depth until soak-proven. See
[[project_rns_fork_shipped_2026_05_30]].




---

## Issue #69: Foreign daemon claims `@rns/<instance>` shared-instance listener — every RNS client EOFs (2026-05-20)

**Symptom**: VolcanoAI's `/fleet/lab-rollup` showed every fleet box's
tracer reporting **100% failure** to VolcanoAI for the previous hour
(5 rows of `meshforge-* -> VolcanoAI ... 100.0 timeout=6` / `no-route=6`).
The cross-fleet whole-of-rollup signal pointed at VolcanoAI as the
broken target — `<box> -> moc/moc1/moc2/moc3` pairs were all 0% failure,
only VolcanoAI as target was failing. Federation HTTP `/api/status`
between every box was healthy in parallel.

**Root cause**: `meshforge-tracer.service` on VolcanoAI crashed with
unhandled `EOFError` from `rpc_connection.recv()` deep in RNS's
`_used_destination_data()`:

```
File ".../RNS/Reticulum.py", line 1239, in _used_destination_data
    response = rpc_connection.recv()
File ".../multiprocessing/connection.py", line 399, in _recv
    raise EOFError
```

The `@rns/<volcano ai rns>` abstract Unix socket LISTEN owner was NOT
rnsd — it was `python3 /opt/meshanchor/src/daemon.py start --foreground`
(PID 129485, then 200825 after restart), running as root via
`meshanchor-daemon.service` which had been silently enabled+running on
VolcanoAI since 2026-05-17. Both MeshAnchor and rnsd register
`share_instance = Yes` against the same `instance_name`; whichever
starts first claims the listener. When MeshAnchor's daemon wins, its
RPC subprocess answers tracer's destination-lookup queries with EOF
(dialect mismatch with rnsd's RPC protocol), the EOF unwinds through
`RNS.Identity.recall()` to `run_trace()`, kills the process. The whole
fleet's `<*> -> VolcanoAI` lab-tracer rows go 100% failure because no
`lab-tracer (VolcanoAI)` destination is announced while the tracer is
crashing every fire.

The cross-tenant invariant: **only one RNS host per `instance_name`
per box**. Two daemons that both run RNS with `share_instance = Yes`
under the same name will collide; the loser is whoever's RPC dialect
the listener can't speak.

**Fix (operational, VolcanoAI)**: per [[meshanchor-server-deployment]]
the canonical MeshAnchor production host is `meshanchor-server`, not
VolcanoAI. VolcanoAI's `meshanchor-daemon` data dirs hadn't been
written since 2026-05-08 (12 days idle, bound only to localhost:8081).
Stopped + disabled the unit; restarted rnsd; tracer immediately turned
green with all 6 peers `result=ok` (RTTs 1-9s, normal). `/opt/meshanchor`
remains as a working clone for code/mirror work.

**Fix (code prevention)**: `src/lab/_lab_common.py`:
- `_parse_ss_listener_line(line, instance_name)` — extract `(pid, cmd)`
  from `ss -xnpl` output anchored on the `@rns/<instance>` token.
- `_read_instance_name_from_config(configdir)` — parse `instance_name =`
  out of the configdir's `config` file; returns None silently when
  absent (first-ever RNS init).
- `check_rns_listener_owner(instance_name)` — runs `ss -xnpl`, reads
  `/proc/<pid>/cmdline` for the full cmdline (ss reports binary
  basename only, so "python3" identifies nothing), raises `RuntimeError`
  with the offending PID + cmdline + `sudo kill <PID>` recovery
  command when the cmdline matches none of the narrow allowlist
  `_RNS_LISTENER_ALLOWED_PATTERNS = ("rnsd", "reticulum")`. Returns
  None when no listener exists (RNS will create one).
- `init_reticulum_with_watchdog()` calls the preflight before the
  `RNS.Reticulum()` constructor. On collision the constructor never
  runs — the calling service fails loud with the operator-actionable
  RuntimeError instead of the 30+-minute-to-debug EOFError stack.

Allowlist deliberately narrow ("rnsd"/"reticulum") — any foreign
RNS-hosting daemon gets caught.

**Boot-race addendum (2026-06-06, `84a79ca` + MA `9065d973`)**: same
class, NO foreign daemon needed — lab echo started 4s before rnsd at
boot, found no listener, boot-claimed; rnsd joined as interface-less
client → ALL destinations no-route (federator + moc2, same day). Two
chokepoint fixes: (a) listener absent + rnsd ENABLED → bounded wait
(30s) for rnsd; lab path fails loud, `open_reticulum` returns None
even when `require_listener=False`; (b) `ss` truncates spaced
instance names at the first space, so the owner guard was silently
DEAD on such boxes — parser now matches the truncated token. New
`service_check.is_service_enabled()`.

**Tests** (12 new in `tests/test_lab_common.py`):
- `test_parse_ss_listener_line_*` (3) — parser pins against real
  2026-05-20 `ss` output, including the rogue line.
- `test_preflight_passes_when_rnsd_owns_listener` — happy path.
- `test_preflight_raises_when_meshanchor_daemon_owns_listener` —
  pins the actual incident shape; asserts the error message includes
  `@rns/volcano`, the PID, `EOFError`, and a `sudo kill` recovery
  command.
- `test_preflight_passes_when_no_listener_present` — first-init.
- `test_preflight_handles_ss_missing` — container/minimal-environment
  fallback (skip silently, let RNS handle).
- `test_preflight_handles_process_vanished_between_ss_and_proc` —
  race window: ss saw the process but `/proc/<pid>/cmdline` reads
  fail because it exited. Still surfaces a diagnostic.
- `test_read_instance_name_from_config_*` (2) — config parsing.
- `test_init_reticulum_with_watchdog_invokes_preflight` — wire-up
  proof: the preflight is actually engaged in the prod init path.
- `test_init_reticulum_with_watchdog_propagates_preflight_failure`
  — preflight RuntimeError must NOT proceed to `RNS.Reticulum()`.

**Class**: 5th variant of "rnsd RPC fragility" — siblings #58
(HAT-overlay port hijack), #61 (single-thread socketserver deadlock),
#63 (delivery_counters write canary), #68 (unix_stream_connect main-
thread silent wedge). #69's distinguishing shape: not rnsd itself
malfunctioning, but a FOREIGN daemon hijacking the namespace rnsd
would have claimed.

**Operator detection recipe**:
```bash
# Who owns @rns/<instance> right now?
sudo ss -xnpl | grep "@rns/"
# Healthy: users:(("rnsd",pid=...))
# Hijacked: anything else — get the PID, then:
sudo cat /proc/<pid>/cmdline | tr '\0' ' '

# If a foreign daemon owns the listener, stop the foreign service,
# then `sudo systemctl restart rnsd.service` to reclaim, then restart
# the tracer (or whichever RNS client was crashing).
```

**Companion to fleet topology rule**: each box runs **one** RNS host
(rnsd). All RNS-using daemons on that box join as clients via
`share_instance = Yes` pointing at rnsd's `instance_name`. A box that
needs to host *both* MeshForge and MeshAnchor radio work (currently
not a supported topology) would need separate `instance_name`s and
careful coordination — but the canonical deployment is one project
per box.


---

## Issue #72: wedged rnsd RPC — rnstatus hangs though the socket accepts (2026-05-30)

**Class**: 6th variant of the rnsd-RPC fragility family (siblings #58,
#61, #63, #68, #69). The watchdog already had two RNS probes but a real
gap between them: `probe_rns_shared_instance_responsive` is a bare
`connect()` timer — it catches a connect that never completes (the #68
SYN-SENT pile-up) but returns **healthy the instant the socket
accepts**. `probe_rns_interface_down_peer_reachable` runs `rnstatus` but
**bails on any `parse_error`** (and its comment wrongly claimed
"shared-instance probes own that"). So the case where rnsd **accepts the
connection but the RPC round-trip hangs/EOFs** (`rpc_connection.recv()`
deep in `RNS.Reticulum`, the #69 mechanism) was unowned: `rnstatus`
itself times out, yet no probe surfaced it.

**Fix**: structured `RNSStatus.timed_out` flag set **only** on a
`run_rnstatus` subprocess TIMEOUT (`rns_status_parser.py`); `run_rnstatus`
gained a `timeout_s` arg (default 15s for existing callers). New
`probe_rns_rpc_responsive` (signal class `rns_rpc_unresponsive`,
severity wedge, subject `rnsd`, issue_ref 68) fires iff `timed_out` —
distinct from a fast error (binary missing / "no shared instance" /
refused), which leaves `timed_out` False so `service_inactive` owns
rnsd-down and RNS-less boxes never false-alarm. `run_all_probes` now
makes **one** bounded `run_rnstatus(timeout_s=8.0)` per tick and shares
the parsed result with both rnstatus-consuming probes (a wedged rnsd
can't stall the 30s tick with two long-timeout subprocesses).

**FIXED AT SOURCE (2026-05-30, fork `rns 1.2.5+mf.2`, `11227832`)**: the
watchdog above *detects* the wedge; the fork now *prevents* it. All 20
client-side RPC recvs route through `_rpc_recv()` → `poll(8s, env RNS_RPC_TIMEOUT)`
before `recv()`, so a wedged-but-accepting rnsd raises `TimeoutError` (EOF
fast-fails too) instead of blocking forever. Server `rpc_loop` recv untouched.
Fork test `tests/meshforge_rpc_timeout.py` (3); watchdog probe STAYS as
defense-in-depth. See [[project_rns_fork_shipped_2026_05_30]].

**Recovery**: `sudo systemctl restart rnsd.service`, then restart
RNS-using services (meshforge-map, meshforge-echo, tracer).

**Operator detection recipe**:
```bash
# rnstatus hangs but the listener still accepts? (the #72 shape)
timeout 8 rnstatus >/dev/null 2>&1 || echo "rnstatus RPC wedged"
sudo ss -xnpl | grep '@rns/'   # listener present + owned by rnsd
# Watchdog signal:
curl -s http://127.0.0.1:5000/api/status | jq \
  '.watchdog.signals[]? | select(.class=="rns_rpc_unresponsive")'
```

**Tests**: `TestProbeRnsRpcResponsive` in `tests/test_watchdog_probes.py`
(9): timed_out→wedge; healthy/binary-missing/clean-down→None; standalone
run_rnstatus path; plus parser-level timed_out flag + timeout_s plumbing.
The closed-enum gate `test_signal_classes_closed_enum_is_documented` was
bumped with the new class.


---

## Issue #73: meshforge-map fd-leak → [Errno 24] → :5000 wedge; + proactive fd probe (2026-05-31) — archived from persistent_issues 2026-06-09

**Symptom**: meshanchor-server `:5000` browser-spin; map `active`, rnsd healthy
(rnstatus OK, `@rns` owned by rnsd) — NOT the #68/#72 RNS class. Journal:
`[Errno 24] Too many open files`. The map process held **1024 fds (298 ESTAB to
`[::1]:1883`)** against the 1024 soft `RLIMIT_NOFILE` — `accept()` on `:5000`
couldn't get an fd, so even `/healthz` hung.

**Root cause**: shared `monitoring/mqtt_subscriber.py::_connect()` created a new
paho `Client` every call without tearing down the prior one; the reconnect loop
orphaned a client per cycle and `loop_start()` kept its socket alive. Fixed in
BOTH repos (MeshForge `5712b56`, MeshAnchor `6e1d2306`): `_connect()` calls
`_disconnect()` before re-creating; atexit registered once. Deployed fleet-wide
+ verified (mqtt socks back to 1, fds low). Tests `TestReconnectFdLeak` (2) in
each repo's `tests/test_mqtt_robustness.py`.

**Detection gap closed**: `http_local_unresponsive` (#61) caught the *symptom*
only AFTER `:5000` went dark, and pointed at thread stacks (wrong cause). New
**`probe_fd_exhaustion`** (signal class `fd_exhaustion`, issue_ref 73) is the
proactive companion: counts `/proc/<MainPID>/fd` vs the soft `Max open files`
from `/proc/<pid>/limits`, fires `degraded` ≥80% / `wedge` ≥95%, names the
fd-leak cause. Read-only, bounded, None on inactive/unreadable/unlimited. Wired
in `watchdog_runner` next to `probe_http_local` (gated on map expected-active).
Tests: 6 in `tests/test_watchdog_probes.py` (`test_fd_exhaustion_*`) + closed-
enum gate bumped.

**Operator recipe**:
```bash
curl -s http://127.0.0.1:5000/api/status | jq '.watchdog.signals[]? | select(.class=="fd_exhaustion")'
P=$(systemctl show meshforge-map.service -p MainPID --value)
sudo ls /proc/$P/fd | wc -l   # vs soft limit in /proc/$P/limits
```
Decision tell: `[Errno 24]`/climbing fds = fd leak (restart map, find leak);
`rnstatus` wedged = RNS class (restart rnsd).
---

## Issue #74: gateway health-check review — decorative breaker, dead canary branch, 2 new probes (2026-06-06)

Code review of the gateway health core found and fixed four honest-signal defects:
(1) **circuit breaker was write-only** — `can_send_to`/`record_send_*` had ZERO
callers; sends never gated, organic failures never fed threshold-OPEN; only
`trip_open` from the wedge hook touched it. Now both RNS send paths gate + record;
`_queue_send_rns` raises a retriable-pattern error ("temporarily unavailable") on
open circuit so RetryPolicy backs off; reconnect success `reset_all()`s stale OPEN
state. (2) **wall-clock recovery math** — `time.time()` froze OPEN circuits on
post-boot NTP backsteps; now `time.monotonic()` (+ HALF_OPEN off-by-one fixed: the
transitioning caller now takes the trial slot; `half_open_max_calls` clamped 1).
(3) **delivery_write_canary degraded branch was dead** — `consecutive_write_errors`
was writer-local; the map daemon serving `snapshot()` always read 0. Now persisted
to `meta.*` keys + merged `max(local, db)`. (4) Two probe-layer blind spots closed:
`probe_queue_backlog` (`queue_backlog`; depth ≥80%/95% of max + dead-letter GROWTH
per tick via new `/api/gateway/queue`; static piles never fire) and
`probe_delivery_confirmation_stall` (`delivery_confirmation_stall`; recent-ring
confirm rate ≤50%/≤10% with ≥20 ring sends; None at low/zero traffic — silence is
NOT failure here, inversion of `channel_feed_dark`). Also fixed: map handler
imported nonexistent `MessageQueue` symbol (queue endpoint was dead code) →
`PersistentMessageQueue`. Tests: `TestCircuitBreakerWiringIssue74` (8),
`TestMonotonicClockIssue74` (6), `TestCrossProcessWriteErrorTruthIssue74` (3),
probe tests (16) + closed-enum gate bump.

**FIX 2026-06-09: `probe_delivery_confirmation_stall` was measuring disjoint protocol
populations (false-alarmed on moc).** delivery_counters uses different lifecycle states
per protocol — RNS `queued→confirmed` (never `sent`), Meshtastic `queued→sent` (never
`confirmed`; no ACK consumption). So `confirmed/sent` was (RNS-confirmed ÷ Meshtastic-sent),
two different populations → ~50% on any mesh-heavy box (cumulative 181%). Rewrote to judge
ONLY confirmable protocols (those in `state_by_protocol.confirmed`; RNS today, Meshtastic
once step-4 ACK lands) comparing their REAL terminal outcomes — `confirmed` vs failed-delivery
`dropped` (`_DELIVERY_FAILURE_REASONS`; benign `dedup` excluded); `min_sent`→`min_terminal`;
no-confirmable / small-sample → None. Ported to MeshAnchor `check_delivery_confirmation_stall`
(same bug). ⚠️ residual: the `/api/gateway/delivery.confirmation_rate` DISPLAY metric is still
the cross-population ratio (181%) — operator-facing only, not a pager; separate slice. Real
completeness = Meshtastic ACK consumption (Thread-2 step 4). No new signal class.


---



---

## Issue #76: /json/* was NEVER served by meshtasticd — honest-absent probe; fromradio probe-leak killed (2026-06-07)

> Archived 2026-06-12 (MF012 trim). Resolution stable, upstream-verified, test-pinned.

Research verdict (firmware source): `/json/report`+`/json/nodes` are **ESP32-only**
(`ContentHandler.cpp`, HAS_WIFI-gated). meshtasticd's `PiWebServer.cpp` only ever
registered `/api/v1/fromradio|toradio` + a 404 static fallback — not a 2.7.24
regression; the HTTP leg was dead from day one (open FR: firmware#9164). Worse: the
old availability probe fell through to **GET /api/v1/fromradio on 404**, reporting
the dead API "available" forever AND consuming a PhoneAPI packet per 60s re-check
(#17 contention class); `PROBE_PORTS` also HTTP-probed :4403. Fix
(`meshtastic_http.py`): tri-state probe (`ok`/`absent`/`down`); alive-but-404 →
sticky `json_api_absent`, `is_available=False`, 1h recheck; fromradio probe deleted;
4403 depinned; `availability_reason` surfaces in `/api/status.radio_config`.
ESP32-over-WiFi hosts still work. Residual: `radio_failover` HTTP health polls never
worked against meshtasticd (needs a non-/json source if dual-radio failover revives);
moc5's `collect_cache_max_age_seconds: 290` stays (TCP leg is the only leg).
**Tests**: `TestJsonApiAbsentIssue76` (8) in `tests/test_meshtastic_http.py`.


---

## Issue #75: leaked TCPInterface starves :9443 web client — phoneapi_tcp_leak probe (2026-06-07)

> Archived 2026-06-12 (MF012 trim). Probe live + test-pinned; leak origin unfound (recurrence will be caught).

moc1's web client showed no inbound texts/ACKs while the radio journal proved RX
healthy ("waiting for delivery", bot replies invisible). Cause: the map service
held an UNACCOUNTED persistent TCP to meshtasticd :4403 (`/api/radio/status`
`persistent_owner: null`) — a leaked `TCPInterface` whose reader thread drained
the PhoneAPI stream (#17 contention class, leak form). Restarting meshforge-map
cured it instantly; leak origin not yet identified (recurrence will be caught).
Diagnosis trap that cost the evening: **json-journal greps cannot see
`via_mqtt`/downlinked traffic** (firmware loop guard) — the honest RX record is
`grep 'Received text msg'` router lines. New `probe_phoneapi_tcp_leak`
(`phoneapi_tcp_leak`, degraded, issue_ref 75): MainPID's socket inodes
(`/proc/<pid>/fd`) ∩ `/proc/net/tcp*` ESTAB-to-:4403, fires only when the SAME
inode persists across ticks (legit per-collect sockets live seconds) AND
persistent_owner is null; accounted owners (listener TCP fallback) and a dark
status endpoint stay silent. Read-only, sandbox-safe (no ss/sudo). Recovery:
`sudo systemctl restart meshforge-map.service`. Tests: 8 in
`tests/test_watchdog_probes.py` (`test_phoneapi_leak_*`) + closed-enum bump.
**False-alarm fix (2026-06-07)**: probe flapped NEW/CLEARED every 1-4 min on moc1 —
demand-collect TCP nodedb syncs live MINUTES (rotating inodes), so the 2-tick bar
was too low. Now consecutive-tick counts per inode; fires at ≥20 ticks (~10 min).
Legacy state loads as count 1. +2 tests (slow-collect silent, legacy format).


---

## kernel_reboot_pending probe — the 6.12.75-straggler guard (2026-06-09)

(Trimmed from persistent_issues.md 2026-06-15 for MF012 headroom.)

Version-updates arc: moc/moc1/moc3/meshanchor-server silently ran kernel
6.12.75 while 6.18.x sat installed or available (moc1 had 6.18.33 INSTALLED
but not running for days) — nothing paged. New `probe_kernel_reboot_pending`
(`kernel_reboot_pending`, degraded, no issue#): pending = `/var/run/reboot-required`
exists OR a newer SAME-FLAVOR kernel under `/lib/modules` than
`os.uname().release` — Pis install rpi-v8 AND rpi-2712 side by side, so never
compare across flavors. Read-only/no-sudo; indeterminate shapes (unreadable/
empty modules dir, unparseable release, no same-flavor sibling) stay silent
while the flag-file leg works independently; 2-tick debounce. Fix: schedule a
clean reboot (planned reboots through clean shutdown record boot_health
clean-exit). Routed in both role seeds; 12 tests (`test_kernel_reboot_*`).


---

## aredn_source_dark probe — the dormant-AREDN-organ guard (2026-06-12, Phase 0)

(Trimmed from persistent_issues.md 2026-06-15 for MF012 headroom.)

AREDN-arc Phase 0 found the AREDN-site box itself with its LOCAL AREDN organ
silently dormant: `aredn_node_ips` never configured, every map "AREDN" node
coming from the worldmap fallback — the loss was invisible. New
`probe_aredn_source_dark` (`aredn_source_dark`, degraded, no issue#): intent =
the map-service user's `map_settings.json` `aredn_node_ips` (sandboxed-root
direct read, never escalate); observation = local `/api/status`
`source_diagnostics.aredn`. Fires (2-tick debounce) on `unreachable` (node/LAN
dark) or `not_configured` REPORTED BY A RUNNING SERVICE while the file carries
IPs (service predates config — fix: restart meshforge-map). Self-guards None:
no IPs configured (inert on the 95%), status unreachable/diagnostics absent
(streak HELD — http_local owns the wedge; a status hiccup must not erase
confirmed-dark progress), `no_positions`/`yielded>0` = alive (reset). Runner-
gated on meshforge-map expected-active (moc3 never runs it). Routed in both
role seeds; 10 tests (`test_aredn_source_dark_*`).

**REFINED 2026-06-16 (MF `3c7fc09`) — slow-but-reachable ≠ unreachable (moc5 flap).**
moc5's probe flapped degraded↔clear overnight HST. Root cause (VERIFIED): every
FAILED AREDN collect pegged at exactly **3.007s = the old hardcoded `timeout=3`** on
the gate's plain `/a/sysinfo` GET in `_get_aredn_node_ip()`. The socket CONNECT
succeeded (0ms = REACHABLE) — the constrained hAP ac lite (mips_24kc) just generates
sysinfo slowly/variably, crossing 3s intermittently overnight (failures clustered
22:52→05:14 HST; **45 mislabels** one night, 0 the morning after the fix). The collector
recorded reachable-but-slow as `unreachable`, which the probe read as dark
(honest_failure_modes #1: a degraded state mapped to a wrong-but-valid value). **NOT
the 4.26 restart-firewall hook-wipe class** — the hAP had 55-day uptime, no reboot.
Secondary amplifier: the watchdog ticks 30s but `source_diagnostics` refreshes
per-collect (~290s), so one bad collect is re-read ~9× and the 2-tick debounce can't
ride it out. **Cure:** `_get_aredn_node_ip()` returns `(ip, status)` distinguishing
connect-fail (`unreachable`) from connect-ok-but-GET-timeout (`slow`); `_collect_aredn`
records new `reason="slow_sysinfo"` with a correct hint (reachable, slow — NOT
power/PoE/LAN); the probe treats `slow_sysinfo` as ALIVE (reset streak, never fire)
alongside `no_positions`/`yielded>0`; gate-read + client timeout 3s/5s→**8s** (SSOT
`AREDN_SYSINFO_*` in `utils.timeouts`), connect stays 2s (a slow connect IS down). A
typical overnight 3–8s sysinfo now just succeeds (live: a 5615ms collect succeeded
post-fix). +4 tests. **Residual (deferred):** the heavier link_info client-call timeout
still maps to `no_positions` (benign — probe treats as alive, no fire); a per-collect
debounce for the whole probe-reads-cached-diagnostic family was deferred. Decision tell:
aredn latency at the timeout ceiling + `none of configured IPs reachable` in the map
journal while the node's :8080 actually answers = slow, not down.


---

## Issue #77: mqtt_root_drift probe — the msh/US split guard (2026-06-07)

(Trimmed from persistent_issues.md 2026-06-16 for MF012 headroom.)

After the 06-06 fleet unification on explicit `mqtt.root msh` (moc2 was the last
holdout), the remaining hole: a zero-config radio join or factory reset silently
reintroduces a divergent root and consumers pinned to the declared root go
partially deaf — the dark-feed class, but with the CAUSE visible hours before
`channel_feed_dark` proves the symptom. New `probe_mqtt_root_drift`
(`mqtt_root_drift`, degraded, issue_ref 77): compares the radio's OBSERVED
publish root — parsed from meshtasticd's journal `JSON publish message to
<root>[/<region>]/2/json/<ch>/!<id>` lines (journal-only: never queries the
radio, which would open a PhoneAPI TCP connection — #17) — against the box's
DECLARED consumer root (`gateway.json mqtt_bridge.root_topic`; absent key →
the GatewayConfig default `msh`, the effective value). Local invariant only
(brokers are per-box islands — no fleet consensus needed). Self-guards None:
meshtasticd inactive, no json uplink in lookback (unobservable ≠ drift, the
RX-only case), gateway.json unreadable / service user unresolvable. 2-tick
debounce (parity-style streak file) rides out an operator mid-rotation. Fix:
`meshtastic --host localhost --set mqtt.root <declared>` (or correct
gateway.json if the radio is the intended truth). Tests: 9
(`test_mqtt_root_drift_*` + `test_read_declared_root_topic_*`) + closed-enum
gate bump. Journal line shape pinned live on moc 2026-06-07 01:25 HST.

---

## Issue #80: mini-dudeai honest-failure-modes review — one defect class, 18/18 confirmed (2026-06-09; archived from persistent_issues.md 2026-07-09)

Full-effort review of the engine: 18 candidates verified, 18 survived — ALL
one class: **a degraded internal state mapped to a valid-looking value**
(read error→empty ruleset→"nothing active"; source error→absent conditions→
"recovered"/false CLEARED; `{"rules": null}`→zero validation errors→promotion
wipes alerting; typo'd match key→extras filter→rule silently dead). Fixed in
one pass; pinned by `tests/test_mini_dudeai_honest_failure_modes.py` (30) +
seed-coverage gate. Key cures: unreadable rules / erroring sources now **HOLD
edge state** (last-good ruleset cache + per-source condition hold persisted in
`state.source_hold` — unobservable ≠ resolved); empty/null candidates can't
wipe canonical; `lint_rules_document` warns on non-structural match keys at
authoring+promotion; grace needs OBSERVED ticks (`pending_ticks`, NTP/restart
can't forge the span) + cooldown clamps backward clock steps + run() resets
streaks; single-instance flock (`--once` vs daemon race); `_util._atomic_write`
(mkstemp+fsync) + shared `append_jsonl` (torn-tail repair) across history/
audit/dreams; boot_health latches on kernel **boot_id**, definitive verdicts
immutable, `indeterminate` re-assessed post-NTP from STORED pre-boot facts
(catches the short-power-cut class the ±120s time key missed); **both role
seeds now route all 23 signal classes** (6 were firing into a void:
phoneapi_tcp_leak #75, mqtt_root_drift #77, cron_verdict_stale #78 + the 3 #79
self-probes) and `TestSeedCoversSignalClasses` FAILS on any future unrouted
class; probe fixes — `_ROLE_TO_MINI_SEED` covers collector/cloud-publisher,
history-stall baseline = `state.history_appends_total` (counts edge_downs),
memory-index limit imports the writer's constant; config-mode boot_health
plumbs `clean_exit_path` (reader/writer pair). **THE LESSON — apply at WRITE
time:** `.claude/rules/honest_failure_modes.md` (9-point checklist; every
`except`/`or []`/`.get(default)` must answer "what does the consumer SEE?").
**Residual closed (`1899261`, same day): seed-CONTENT drift.** `seed_provenance`
stamped in-document by `candidate.merge_seed_rules` (THE merge path); probe
gains a STALE leg via the writer's `rule_body_sha` (guarded import, no fallback
hasher): live==stamp but seed moved → fire; tuned/unstamped → exempt (stamps
ratchet in via merges; unstamped boxes can't false-alarm).

---

## Issue #81: mini paging honesty — failed-send retry + per-boot crash identity (2026-06-11)

> Trimmed from persistent_issues.md 2026-07-12 (MF012 headroom for the #10468 VSZ-leak entry).

Both real 06-11 crash pages were lost to one engine defect pair. (1) **Failed
sends were recorded honestly then never retried**: crash #4's [RED] ntfy died
in the boot+15s DNS race (2-for-2 on real crashes); the operator got only the
min-priority "cleared" notice. Cure: undelivered sends queue in rule state
(`pending_sends`), retried once per tick until delivered
(`send_retry_delivered`) or exhausted at 10 total attempts
(`send_retry_exhausted`, loud); retries bypass cooldown + never touch fire
bookkeeping; queue survives daemon restarts (a page queued just before a
second crash delivers from the next boot); per-state cap 4 drops OLDEST
loudly (`send_retry_dropped`); unknown-action-kind config errors not queued;
undelivered sends surface in the warm brief. (2) **Back-to-back
crashes coalesced**: edge state + cooldown key on (rule_id, subject) and the
subject was the bare hostname — crash #5 (18.5 min after #4, inside
`cooldown_s=3600`) produced no edge, no page, no digest record.
Cure: BootHealthSource subject is now `host@boot_id[:8]` from the LATCHED
assessment (fallback latched boot_time) — each crash boot is a fresh state
key, so neither `currently_active` nor cooldown carries across boots. Seeds
+ live rules all match `subject_glob "*"`; no rule changes. Tests:
10 send-retry + 5 per-boot identity incl. the end-to-end 06-11 double-crash
timeline (`test_back_to_back_crash_boots_both_fire`).

**LIVE-DRILL VERIFIED 06-11 10:33–10:35 HST** (production daemon, VolcanoAI):
ntfy.sh blocked via /etc/hosts (block A **and** AAAA — an IPv4-only entry
leaks through DNS on the AAAA lookup), temp min-priority rule promoted onto
moc3's steady backoff condition. edge_up ok=false → 3 held
attempts (state + brief witness) → unblock → `send_retry_delivered` attempt
4, ~90s after first failure; confirmed server-side via topic poll. fire_count
stayed 1; removed-while-active deactivated loudly, action not run; hosts/
ruleset/state/brief verified clean after.

---

## [Demoted 2026-07-14] Issue #73 addendum — the five watchdog probes of 2026-06-01→06-04 (full body)

Three watchdog probes added 2026-06-01 (audit-organ→Signal→mini pattern,
[[project_mini_scales_via_watchdog_probes_2026_06_01]]; all `degraded`; **recurring
trap: derive context from the SERVICE, not the root watchdog env**): `probe_foundation_drift`
(`/etc/reticulum` root:root under a non-root rnsd; fix `fleet_foundation.py apply`;
⚠️ INERT 06-01→06-09: `rns_tree_perms` hardcoded `sudo=True` stats, which NoNewPrivileges
blocks → fields None → never fired; fixed `09bc14a`/MA `91663edb` — never sudo when euid==0),
`probe_parity_drift` (MeshForge↔MeshAnchor `check_parity()` drift; self-guards if
`/opt/meshanchor` absent), `probe_rns_version_drift` (rns/lxmf off the `+mf.N` pin —
reads the rnsd user's `~/.local` site-packages directly, since the watchdog sandbox
NoNewPrivileges+RestrictSUIDSGID blocks sudo/runuser; fix reviewed `pip install -r
requirements/rns.txt`). 4th probe 2026-06-03: `probe_role_drift` (`role_drift`) — live
unit state vs the box's effective declared role via `provision_role.py`'s own dry-run
`plan()` (base role + deployment.json overrides; documented overrides honored — the moc2
legibility case, see `.claude/research/fleet_architecture_2026_06_03.md` §7-B); 2-tick
debounce; fix `provision_role.py --apply` or correct the declared role. 5th probe
2026-06-04: `probe_channel_feed_dark` (`channel_feed_dark`) — the .32 dark-feed /
PSK-rotation-canary lesson: **silence is the failure mode**. Watches meshtasticd's
MQTT-json uplink journal lines (`json/<name>/…"type":"text"` — by channel NAME since
2026-06-06: `"channel":N` is the box-LOCAL slot index and slot layouts differ, which
false-alarmed the federator for days; doesn't touch single-consumer `/api/v1/fromradio`,
#17); no fleet-channel text for ≥6h while the json pipeline is alive → `degraded`. Tell
for a missed PSK re-key
(decode gate = hash(name,psk)), deaf radio (`channel_utilization=0.0`), or dead uplink.
Self-guards None on boxes with no json uplink at all (unobservable ≠ dark — e.g. moc5);
busy gateways (moc) canary the channel for the whole fleet via mini's signal_class flow.

---

## [Demoted 2026-07-14] Issue #78: cron_verdict_stale probe — the silent-cron guard (full body)

`probe_cron_verdict_stale` (`cron_verdict_stale`, degraded, issue_ref 78): the
watchdog-LAYER alerter for the "silence is the failure mode" cron class. Origin:
**7 dead crons firing into a deleted `routine-bin/` undetected since ~May 21**
(`>/dev/null 2>&1`); the cron-verdict regime (`scripts/cron_verdict.sh`) recorded
verdicts but had no alerter. **Load-bearing design**: reads the operator crontab
spool (`/var/spool/cron/crontabs/<user>`) directly as root (no sudo — sandbox;
same pattern as `probe_rns_version_drift`/`probe_role_drift`), judges ONLY crons
WIRED to `cron_verdict.sh` (orphan verdicts ignored → no false-alarm), cadence
from the schedule (`_cron_max_interval × CADENCE_MULT=3`, 2h floor). Fires on a
wired cron that's FAIL/CONCERN, silent-past-threshold, or never-reported. **INERT
(None) when no crons wired** — opt-in regime. 2-tick debounce. Reuses
`_parse_crontab`/`_parse_cron_verdicts` from `fleet_snapshot`. Tests:
`TestCronVerdictStale` (11) + closed-enum gate bump.

**Addendum 2026-07-09 (QA audit): the "silent(never)" leg was FALSE until
07-10.** `cron_verdict.sh`'s GLOBAL log-cap retention truncated a daily cron's
verdicts out of the log faster than its cadence — manufacturing "never
reported" pages for healthy wired crons. Fix `d0254dae`: per-name retention
(each cron keeps its own newest verdicts). Post-07-10 a "silent(never)" page
is REAL — investigate the cron, don't suspect the probe. Tier-L eval case
`oracle-cron-silent-never-was-false` pins this lore.

---

## [Demoted 2026-07-14] Issue #79: mini-dudeai hardening + the deploy-restart gap class (full body)

Audit of mini-dudeai (MeshForge-OWNED rule-loop agent; no MA twin) found 1 defect +
risks, fixed in one pass. (1) **DEPLOY GAP** (defect):
nothing restarted the mini USER daemon after `git pull` (fleet_sync/update.sh restarted
only the 3 SYSTEM units) — added user-bus `sync_user_unit`/`sync_local_user_unit`, an
update.sh user-unit restart, and install_noc enrollment of all 3 mini user units.
**Extended 06-15 (the whole deploy-restart class):** MF `meshforge-echo` +
`nomadnet-silence-watch` wired into update.sh + fleet_sync; §3b-ii guard
`TestDeployRestartHook` pins it red-test-first. **MeshAnchor parity**: same fix + the
ported guard + MA's own #79 entry; MA `update.sh` restarts echo + SYSTEM
`meshanchor`/`-map` (CODE_CHANGED-gated, no MA fleet_sync). Arc: `honest_dev_env_arc.md`.
(2) **MEMORY.md over the ~24KB load limit** (defect): `check_index_size` warns (never
blocks) + `demote_memory` → MEMORY_ARCHIVE.md + `probe_memory_index_oversize`.
(3) unbounded append growth: `_rotate_if_needed` (atomic, keep-newest, valid JSONL) on
history/deltas/ledger (1/1/2 MB). (4) cadence pinned `--model`
(`MINI_DUDEAI_CADENCE_MODEL`, default opus). (5) observation-only invariant (no
subprocess/systemctl in engine+sources+actions) lint-pinned **MF021** + test-pinned.
(6) rules promotion writes a `.bak` + `probe_rules_seed_drift`. (8)
`probe_history_write_failure` (loop alive + fires advancing but history mtime frozen).
All 3 new probes wired in `run_all_probes`, classes in the closed enum (issue_ref 79).
(7) schema-vs-validator drift test pins the config schema to the validator. Tests:
+~90. ⚠️ Probes DEGRADED-only, self-guard None off-box; user-bus restart needs linger.


---

## synth_soak_degraded probe — the unwatched delivery canary (2026-06-15)

Gateway traffic-flow audit found the **hourly LXMF synth soak watched NOTHING**:
`meshforge-synth-soak.timer` exercises the gateway's real round-trip path + writes
a `pass_envelope` (0.95 ok-ratio), but the fire script **always `exit 0`** +
emitted no `cron_verdict` (FIXED 2026-06-27 `c68ed0c0`: now emits a `synth_soak`
OK/CONCERN/FAIL verdict on /fleet/slo via the orphan stale-gate; the probe still
owns alerting), and `probe_lxmf_process_wedge` checks the *process* not the
*result* — so an envelope regression OR a silent timer paged no one. New
`probe_synth_soak_degraded` (`synth_soak_degraded`, degraded, no issue#,
`watchdog_probes_gateway.py`), two legs: **SILENCE** (newest `synth-*.json` >~2.5
cadences old = exerciser stopped — silence IS the failure for a fixed-cadence
generator, inverse of `delivery_confirmation_stall`) + **ENVELOPE** (`pass_envelope`
false → ok_ratio + worst pair). Reads operator `~/.local/state/.../synth_soak`
direct (root-safe via `_find_operator_user`, never escalate). Self-guards: dir
absent → INERT; no file → held; unparseable newest → candidate but 2-tick debounce
rides a torn mid-write; `pass_envelope` absent → indeterminate (held, never reads
healthy). Both seeds (`synth_soak_degraded_any`); 9 tests + closed-enum bump.
Companion fix same day: the #74 `confirmation_rate` cross-population DISPLAY residual
(read 1.64) made honest — see the #74 row. Activation: `git pull --ff-only`
(soak-safe), then restart `meshforge-watchdog` + promote seeds (runbook).


---

_(demoted from persistent_issues.md 2026-07-21 for MF012 headroom)_


---

## node cache dropped `service_type` on load — the false "NEVER heard" page (2026-07-21)

Found live while adopting the LXMF propagation node (MF `e383547c`, MA
`87cae734` — identical twin defect). `node_models.to_dict()` has always written
`service_type`, but `node_tracker._load_cache()` restored 14 other fields and
silently dropped it — **honest_failure_modes #4, a writer with no reader**. So
every `meshforge-gateway` restart erased the RNS service type of every cached
node until that node announced again (up to 360 min for a propagation node).

**Why it bit:** `probe_lxmf_propagation_node_dark` matches the configured node
by `service_type`, so right after adoption it fired its UNHEARD leg — *"the
CONFIGURED node has NEVER been heard"*, i.e. the wrong-hash fault it exists to
catch. It was FALSE: that box had heard the node 7× in 25h and had delivered a
store-and-forward message through it 10 min earlier. **Adoption mandates a
restart, so the false page was structurally guaranteed by the procedure.**
Measured on moc 90s post-restart: **2 of 9,115** entries carried `service_type`,
the oldest stamped *after* the restart.

**Decision tell** — `lxmf_propagation_node_dark` UNHEARD within ~6h of a gateway
restart, while the node is otherwise demonstrably alive: suspect this cache gap,
NOT a wrong hash. Quick check on the box:
`python3 -c "import json,os;d=json.load(open(os.path.expanduser('~/.cache/meshforge/rns_nodes.json')));print(sum(1 for n in d['nodes'] if n.get('service_type')),'of',len(d['nodes']))"`
— a handful out of thousands means the cache is still repairing. Fixed going
forward, but on-disk entries only heal as each node re-announces.

Also silently degraded `probe_lxmf_propagation_unused` (same field): its "N
heard within 6h" was really "N heard since this process started" — undercount,
so it under-reported rather than false-paged, which is why it went unnoticed.

Prevention: `test_load_cache_restores_service_type` + a full save→load
round-trip test, both repos, so writer and reader now fail together.
⚠️ Companion trap from the same day: **`rnprobe lxmf.propagation` is NOT a
delivery test** — 100% loss against a healthy node (the propagation aspect
answers no probes). Controlled: a box that had just completed a full round-trip
through that node reported the same 100% loss. Prove delivery at the LXMF layer
(`.claude/plans/propagation_drill.py`), not with `rnprobe`.

---


---

## Issue #82: NomadNet boot-race gate hardcoded @rns/default — the #69-fix regression (2026-06-19)

The #69 boot-race gate (commit `121ac59a`) hardcoded `@rns/default` in the
nomadnet user-unit `ExecStartPre`. On every box whose rnsd `instance_name` ≠
`default` (VolcanoAI = `volcano ai rns` → rnsd binds `@rns/volcano`) the grep
matched nothing → gate timed out → `exit 75` → **crashloop, NRestarts=7842,
ExecStart never ran, UNDETECTED for 10 days**. The fix for #69 became a worse,
fleet-wide bug ("house of cards"). **Cure**: replace the brittle socket-grep with
the instance-agnostic `rnstatus` host-wait already proven by
`meshforge-map.service.d/10-wait-for-rnsd.conf` (fleet-stable since 2026-05-30),
fail-CLOSED (`exit 75`), 120s window + `TimeoutStartSec=180` so a slow-but-healthy
rnsd boot isn't parked by `StartLimitBurst`. Installer drops the stale
`10-wait-rnsd.conf` drop-in; `rns_interfaces.py` + `_port_detection.py`
de-hardcoded. Commits `96aa3d78` + `c3a62c01`; fleet-remediated all boxes (moc5
nomadnet intentionally disabled). **Prevention — 2 layers**: (1) lint/test guard
`TestNoHardcodedRnsDefaultSocket` (templates + src) blocks the CODE regression;
(2) **`probe_nomadnet_crashloop`** closes the 10-day-silent DETECTION gap —
`probe_service_inactive` is structurally blind to USER units, so it reads systemd
`restart counter is at N` lines under the `USER_UNIT=` journal field (root-direct,
no sudo), short live-window + newest-restart recency gate (post-fix history can't
false-page), INERT on disabled/unobservable, both seeds. **Bonus**: the
"multi-chunk RNS reply drops chunks 2..N" symptom was downstream of THIS — a
dest×chunk re-test proved the gateway delivers all 3 (LXMF-confirmed); the real
loss was the broken reading client (the box's own NomadNet), NOT the bridge.

---

_(demoted from persistent_issues.md 2026-07-21 for MF012 headroom)_


---

## Issue #83: TUI updates — apt truth, holds, mismatched repo, silent no-op (2026-07-10)

"meshtasticd update failed / CLI issues" audit. Causes: (a) stale
`Debian_Testing` OBS repo line published the SAME version string as
`Debian_13` but built vs libc6 2.42 → apt bound the candidate to the
uninstallable stanza ("held broken packages"); (b) update cmd `apt update &&
apt upgrade meshtasticd` (no -y → EOF-abort; upgrades everything; conffile
prompt hangs); (c) "latest" from GitHub firmware tags ≠ apt candidate; (d)
fleet-wide apt hold (deliberate pin) invisible; (e) success = exit 0 (kept-back
no-op read as done); (f) CLI: pip --user script SHADOWED the pipx shim →
`pipx upgrade` wrote a venv that never runs; writers overshot the reviewed
floor. Cure: `updates/meshtasticd_apt.py`
SSOT (candidate/hold/dry-run + guided repo repair w/ backup + verified upgrade:
unhold→only-upgrade noninteractive+confold→RE-READ version→re-hold);
floor-pinned owner-aware `pipx install --force meshtastic==<floor>` repairs the
shim; `diagnose_meshtastic_cli()`. ⚠️ apt dry-run banner "NOTE:" ends in 'E:' —
error match must be line-anchored (live-caught). MF `fb80819e`, MA `04581964`
(MA CLI-floor arc unported, queued). Quick check: `apt-get -s install
--only-upgrade meshtasticd`; `head -1 ~/.local/bin/meshtastic`. Tests:
`test_meshtasticd_apt.py` + updates-flow suites, both repos.

---

_(demoted from persistent_issues.md 2026-07-21 for MF012 headroom)_

## manager_deadman transient — NAT beat-delivery gap, NOT a dead manager (2026-07-16)

`manager_deadman` (peer, moc1) paged `MANAGER DARK` at 00:40 then self-cleared
(`MANAGER RECOVERED`) at 00:50 — a FALSE alarm: the manager (VolcanoAI) was up
the whole time (heartbeat cron OK its side; a manual beat lands in <0.2s). Root
cause: a transient ~2-beat gap on the manager→peer ssh push path. The manager
reaches the peer through a NAT hop (manager on the LAN → gateway NAT → peer on a
DHCP'd internal subnet), so a brief forwarding/DHCP hiccup let the manager's
`ssh peer "date > ~/.manager_heartbeat"` report exit 0 while the write did NOT
land on the peer the deadman watches. The peer file aged past `STALE_S` (25 min
= 2+ missed 10-min beats) → page. The staleness was REAL, not a clock artifact:
the peer's per-minute `power_capture` verdicts were monotonic across the window
(clock smooth), so beats logged OK manager-side genuinely didn't arrive. The
deadman behaved CORRECTLY — it pages on beat-loss regardless of cause (a
manager↔peer partition is page-worthy; the manager's own ssh paging could be
impaired too).

**Decision tell**: `manager_deadman FAIL` + manager box UP + a manual beat lands
live = transient delivery gap, self-heals next cycle (+10 min recovery page).
Distinguish from a REAL manager-down: box unreachable, `ssh <peer>` fails,
`manager_heartbeat` verdict FAIL manager-side. **Quick check** — peer:
`echo $(( $(date +%s) - $(stat -c %Y ~/.manager_heartbeat) ))` (age s; >1500 =
stale); manager: `manager_heartbeat` verdict OK + `ssh <peer> date` returns.

**Companion (the confusing part)**: the two MISSING peer deadman verdicts
(absent at 18:50 + 00:30 while the cron demonstrably ran) were a SEPARATE
defect — the `cron_verdict.sh` truncation read-modify-write race
(honest_failure_modes #8), FIXED 2026-07-16 (MF `2d34877d`, MA `a1f32f93`;
`tests/test_cron_verdict_retention.py::TestCronVerdictConcurrentWriters`):
append+truncate now serialized under an flock, every concurrent verdict
survives. No deadman code change — it worked as designed. If this recurs often,
the durable cure is DHCP reservations on the peer subnet / a steadier transport,
NOT a deadman threshold bump (that would slow detection of a REAL manager
death).

---

_(demoted from persistent_issues.md 2026-07-25 for MF012 headroom)_

---

## RNS fork `1.2.5+mf.1` → `+mf.5` patch history (demoted from persistent_issues 2026-07-26)

Superseded as the fleet baseline by the `1.3.8+mf.0` / `1.0.1+mf.1` roll
(2026-07-19). Kept because the *cures* were re-ported forward, not carried —
if a wedge class reappears on a future merge, this is what each patch did.

- **`+mf.1`** — #68 connect-hang: `LocalClientInterface.connect` settimeout.
- **`+mf.2`** — #72 RPC-hang: `_rpc_recv()` poll(8s) before recv. **NOT
  subsumed by 1.3.8** — re-ported onto the msgpack framing (21 sites).
- **`+mf.3`** — bounds `detach_interfaces()`. PARTIAL: a second shutdown-path
  wedge remained.
- **`+mf.4`** (2026-06-01) — root-cause cure for that second path:
  `logging_lock` Lock→RLock + signal handlers defer detach off signal
  context; canary-verified ~1s clean stop on moc1. The
  `rnsd.service.d/10-stop-timeout.conf` 15s cap + the mf.3 bound stayed as
  defense-in-depth. ⚠️ **On 1.3.8 the RLock flaked LOG_EXTREME** (A/B-proven)
  — re-ported as a plain Lock with the fallback re-log outside it.
- **`+mf.5`** (2026-06-09) — #69 stranded-client class: a wanted-host client
  (rnsd that lost the `@rns` bind race) exits **75** after ~24s when its host
  dies with NO listener remaining (`/proc/net/unix`; unknown ≠ absence) →
  systemd restarts it into the host role. OPT-IN via
  `RNS_EXIT_ON_HOST_LOSS=1`, rnsd unit drop-in `20-exit-on-host-loss.conf`
  ONLY; embedded clients keep stock reconnect-forever. Canary moc3:
  deliberate inversion self-healed in 29s. Live-fired again at the 1.3.8
  roll and self-healed the #69 drill race in ~30s.

⚠️ **Still live as an operating rule**: do NOT rapid-cycle rnsd restarts
fleet-wide. A 15s-hang+SIGKILL plus slow rebind opens the `@rns` race window;
mf.5 makes a stranding self-healing (~30s outage), but space the restarts and
verify host-binding before moving to the next box.

---

## Router-side DNS canNOT supersede the /etc/hosts block (demoted from persistent_issues 2026-07-27)

Measured 2026-07-26 — don't re-open. The cost is not in the zone, it's in m1's
DNS *proxy*: it strips the authority section from every relayed answer.
Controls — 1.1.1.1 and 8.8.8.8 both answer `nosuchbox.mf.internal` NXDOMAIN with
**SOA ttl=86400**; m1 relays the same query `ns=0, no SOA`, and so does
`example.com AAAA`, so it is universal, not mf.internal-specific. RFC 2308 needs
that SOA to derive a negative TTL, so **no negative answer through m1 is ever
cacheable** — what should cost one lookup per day costs one per call, forever.
No static-DNS/zone config changes this; admin access on m1 does not help.
(`type=NXDOMAIN` static entries would answer AAAA locally at ~1.2ms, but NXDOMAIN
caches per-NAME not per-type, so a resolver that honored it would suppress the A
too — it is "safe" only because the SOA-stripping disables the caching that would
break it. Building on a bug.) And a perfect router-side fix still leaves fleet
names coupled to m1 being up; the hosts block resolves with m1 AND the uplink
down, which is the point.

---

## Issue #81 (2026-06-11): mini paging honesty — RESOLVED, body in archive (trimmed 2026-07-12)

Both real 06-11 crash pages lost to one defect pair: failed sends never
retried (cure: `pending_sends` queue, retried per tick, 10-attempt cap, loud
exhaustion, survives restarts) + back-to-back crash boots coalesced by
cooldown (cure: subject = `host@boot_id[:8]` — each crash boot is a fresh
state key). LIVE-DRILL VERIFIED 06-11 (ntfy blocked → 3 held attempts →
delivered on unblock). Tests: 10 send-retry + 5 per-boot identity. Full body
+ drill transcript in `persistent_issues_archive.md`.

---

## Issue #83: TUI updates — apt truth, holds, mismatched repo — RESOLVED, body in archive (trimmed 2026-07-21)

"meshtasticd update failed" audit, 6 causes: stale `Debian_Testing` OBS repo
published the same version built against a newer libc (apt bound the candidate
to an uninstallable stanza → "held broken packages"); `apt upgrade` without
`-y`; GitHub firmware tags ≠ apt candidate; fleet-wide apt hold invisible;
exit 0 read as success when the package was kept back; and a pip `--user`
script SHADOWING the pipx shim. Cure: `updates/meshtasticd_apt.py` SSOT
(candidate/hold/dry-run, guided repo repair, verified upgrade with re-read) +
floor-pinned `pipx install --force`. ⚠️ apt dry-run banner "NOTE:" ends in
'E:' — error matching must be line-anchored. Quick check: `apt-get -s install
--only-upgrade meshtasticd`; `head -1 ~/.local/bin/meshtastic`. Full body in
`persistent_issues_archive.md`.

---

## Issue #75: leaked TCPInterface starves :9443 — RESOLVED, body in archive (trimmed 2026-06-12)

Map service held an UNACCOUNTED persistent TCP to :4403 — leaked `TCPInterface`
drained the PhoneAPI stream (#17 leak form); moc1's web client went deaf while
RX was healthy. `probe_phoneapi_tcp_leak` (same-inode ≥20 ticks + null
persistent_owner) catches recurrence; restart meshforge-map cures. ⚠️ Diagnosis
trap: json-journal greps can't see `via_mqtt`/downlinked traffic — honest RX
record is `grep 'Received text msg'`. Leak origin still unfound. Tests:
`test_phoneapi_leak_*` (10). Full body in `persistent_issues_archive.md`.

---

## Issue #76: /json/* NEVER served by meshtasticd — RESOLVED, body in archive (trimmed 2026-06-12)

`/json/report`+`/json/nodes` are ESP32-only; meshtasticd's HTTP leg was dead from
day one (firmware#9164), and the old availability probe fell through to GET
`/api/v1/fromradio` on 404 — "available" forever + a PhoneAPI packet eaten per
60s re-check (#17 class). Fix (`meshtastic_http.py`): tri-state `ok`/`absent`/
`down` probe, sticky `json_api_absent` + 1h recheck, fromradio probe deleted,
4403 depinned. Residual: `radio_failover` HTTP polls never worked vs meshtasticd.
Missed consumer fixed 2026-07-19 (`f07480d2`, MA `e89a516a` dormant): TUI
data-path check read `absent` as FAIL — now N/A via `_classify_http_unavailable`.
Tests: `TestJsonApiAbsentIssue76` (8) + `TestDataPathHttpTriState` (4). Full
body in `persistent_issues_archive.md`.

---

## Issue #73 (2026-05-31): meshforge-map fd-leak — RESOLVED, body in archive (trimmed 2026-06-09)

mqtt_subscriber `_connect()` leaked a paho Client per reconnect → 1024 fds →
`[Errno 24]` wedged `:5000` (NOT the RNS class). Fixed both repos (MF `5712b56`,
MA `6e1d2306`); proactive `probe_fd_exhaustion` (degraded ≥80% / wedge ≥95% of
soft RLIMIT_NOFILE). Decision tell: `[Errno 24]`/climbing fds = fd leak (restart
map, find leak); `rnstatus` wedged = RNS class (restart rnsd). Full body +
operator recipe in `persistent_issues_archive.md`.

Five watchdog probes 2026-06-01→06-04, all `degraded` (**trap: derive context
from the SERVICE, not the root watchdog env** — never sudo when euid==0):
`probe_foundation_drift`, `probe_parity_drift`, `probe_rns_version_drift`,
`probe_role_drift` (fix `provision_role.py --apply`), `probe_channel_feed_dark`
(match by channel NAME never slot index). Bodies in archive (07-14).

---

## Issue #72: wedged rnsd RPC — rnstatus hangs though the socket accepts (2026-05-30)

6th rnsd-RPC-fragility variant — rnsd **accepts the connection but the RPC round-trip hangs/EOFs**, a gap between the two existing RNS probes. Cure: `RNSStatus.timed_out` (set only on a `run_rnstatus` subprocess TIMEOUT) + `probe_rns_rpc_responsive` (`rns_rpc_unresponsive`, wedge), and **FIXED AT SOURCE** in fork `rns 1.2.5+mf.2` (`_rpc_recv()` poll(8s) before recv). Recovery: restart rnsd then RNS-using services. Quick check: `timeout 8 rnstatus >/dev/null 2>&1 || echo wedged`. **Full body + detection recipe + tests in `persistent_issues_archive.md`** (trimmed 2026-06-09 for MF012 headroom).

---

## synth_soak_degraded probe — RESOLVED, body in archive (trimmed 2026-07-21)

`probe_synth_soak_degraded` (degraded, no issue#): the hourly LXMF synth soak
exercised the gateway round-trip but **watched nothing** — fire script always
`exit 0`, no `cron_verdict` (fixed 2026-06-27 `c68ed0c0`), and
`probe_lxmf_process_wedge` checks the *process* not the *result*. Two legs:
**SILENCE** (newest `synth-*.json` >~2.5 cadences old — silence IS the failure
for a fixed-cadence generator) + **ENVELOPE** (`pass_envelope` false). Full
body + self-guards in `persistent_issues_archive.md`.

---

## Issue #79: mini-dudeai hardening + the deploy-restart gap class — RESOLVED, body in archive (trimmed 2026-07-14)

Headline = the **DEPLOY-RESTART GAP class**: nothing restarted USER daemons
after `git pull` (only the 3 SYSTEM units) → `sync_user_unit` in fleet_sync +
update.sh restarts + install_noc enrollment of all 3 mini user units; extended
06-15 to `meshforge-echo` + `nomadnet-silence-watch` (`TestDeployRestartHook`
pins red-test-first; MA parity same). Also shipped: MEMORY.md 24KB
warn+demote, JSONL rotation, **MF021** observation-only lint, rules `.bak` +
`probe_rules_seed_drift`, `probe_history_write_failure`, schema-vs-validator
pin. ⚠️ Probes self-guard None off-box; user-bus restart needs linger. Full
body in `persistent_issues_archive.md`.

---

## Issue #80: mini-dudeai honest-failure-modes review — RESOLVED, body in archive (trimmed 2026-07-09)

18/18 confirmed findings, ALL one class: **degraded internal state mapped to
a valid-looking value** (error reads as empty/recovered/valid). Cures pinned
by `tests/test_mini_dudeai_honest_failure_modes.py` (30) + seed-coverage
gate; key patterns: HOLD edge state on unobservable, observed-tick grace,
atomic writes + torn-tail repair, boot_id latching, all signal classes
seed-routed. **THE LESSON** = `.claude/rules/honest_failure_modes.md` (the
write-time checklist, now 10 points). Residual seed-CONTENT drift closed same
day (`1899261`). Full body + cure inventory in `persistent_issues_archive.md`.

---

## meshtasticd ABSENT read as INACTIVE — 4 classes blind by construction on meshanchor-server (2026-08-12) — RESOLVED `32a6998e`

`channel_feed_dark`, `mqtt_root_drift`, `meshtasticd_phoneapi_wedge` and
`meshtasticd_vsz_leak` all bailed with *"meshtasticd MainPID unresolved;
`service_inactive` owns that"*. On meshanchor-server that handoff pointed at
**nobody**: the box is MeshCore-primary with ZERO meshtasticd unit files
(`systemctl is-enabled` → `not-found`, no binary on PATH), and
`service_inactive` read `clean` the whole time — so all four sat
`indeterminate` permanently, *by construction*, not by outage.

**Collapse point**: `_resolve_main_pid` returned one `None` for absent,
inactive, timeout and unparseable alike; nine consumers each turned it into
the same wrong claim. **Discriminator** (measured live): `systemctl show`
exits 0 in ALL cases — rc carries no signal, `LoadState` does, and it rides
the SAME subprocess (no extra per-tick cost). Parse `KEY=value`, never
`--value`: systemd emits properties in its own canonical order, not the
requested one.

**Cure**: `_resolve_main_pid_status() -> (status, pid)`, status in
`absent|down|ok|unknown`; the flat form is now its shim. `absent` → `inert`;
`down`/`unknown` stay `indeterminate` — a systemctl we could not RUN says
nothing about whether the unit exists.

**All nine call sites converted, each judged** — the seven observers get
`absent → inert` (nothing hides: `systemctl is-active` answers `inactive`
for a nonexistent unit, so an expected-active missing unit still pages via
`service_inactive`); the three gateway-organ gates already said `inert` for
a flat None, which quietly swallowed "systemctl errored" too, and only that
`unknown` case moved, to `indeterminate`.

⚠️ **Stopping at the four reported classes was caught by a GATE, not by
memory.** `TestTriStateHelperContract` (written 08-07 for exactly this —
"a fix applied to one instance is not applied to the class", mechanised)
fired the moment the flat/status pair existed and named the four remaining
modules. Prior art on the same box, same class: 08-07's
`_read_deployment_declaration_status`, which tri-stated the deployment read
and did not look for the MainPID sibling.

**Verification**: pre/post PLANTING drill against a pre-fix worktree across
all three shapes — ABSENT flips 7 classes `indeterminate`→`inert`, DOWN is
unchanged everywhere, UNKNOWN unchanged except the two gateway gates it
un-hides. Live after the fleet roll: meshanchor-server's four flipped and
**zero** classes remain `indeterminate` there; every meshtasticd-enabled box
unchanged. Eval: `evals/local_brain/meshtasticd_absent_not_inactive_2026_08_12.jsonl`.

**Decision tell**: a probe's `indeterminate` reason names a systemd unit as
the culprit → check that unit EXISTS on that box before believing the
reason. `systemctl show -p MainPID -p LoadState <unit>` — `LoadState=not-found`
means the detector, not the daemon, is the defect.

---

## gateway_delivery_degraded counted CORRECT dedup as lost messages (2026-08-12) — RESOLVED

First fire in 14 days, and it was false. moc paged AMBER `RNS->Mesh delivered
8/22 (36%)` while the gateway was entirely healthy: `dropped=0`, no EROFS,
both legs `connected`. All 14 of the missing messages were **dual-path dedup
suppressions** — content the box's own `mesh_bridge` had already put on RF,
which `rns_bridge` then correctly refused to transmit a second time. True
delivery was **8/8**. Verified by counting the suppression witness in the
probe's exact window: exactly 14, all `[text]` hits (the strong evidence
form, not the weaker `cid`-only loss-exposure subset).

The counter knew. `rns_bridge.stats` has documented it since the dual-path
arc — *"attempted counts them; delivered/dropped do not — this counter
explains the gap"* — but `rns_to_mesh_dual_path_suppressed` had **no reader**:
the att/del/drop block `bridge_cli` prints (the probe's only input) omits it.
So on any box running BOTH bridges, every correct suppression looked like an
undelivered message and drove the ratio down without bound. honest_failure_modes
#9 inverted — the witness existed, nothing consumed it.

Cure (`watchdog_gateway_delivery_report.py`, split out under MF025): the probe
counts the suppression log line in the same window and excludes it from
RNS→Mesh *attempted*, with three guards — the count is **clamped to the
unexplained gap** (can never invent delivery), the volume gate re-applies to
the ADJUSTED count, and an **unobservable** suppression count beside a real
gap is `indeterminate` with the streak HELD, never a silent clean (reading
that blindness as 0 restores the exact false page). A mid-window gateway
restart makes the block's since-restart delta and the whole-window line count
non-comparable, so that direction is unjudgeable for one tick. Mutation-drilled:
disabling the exclusion kills 5 tests.

**Decision tell**: `gateway_delivery_degraded` with `dropped=0` and no EROFS =
suspect dedup accounting, not loss. ⚠️ **Not just the dual-bridge box** — the
first write-up of this said "2 bridges", and moc3 (single-bridge, `Gateway
Status: RUNNING` with no cross-preset leg) disproved it the same night: 3
suppressions in 24h. `RecentRfTxRegistry` registers on **RX as well as TX**, so
ANY gateway that hears content on RF and then receives a peer's RNS relay of it
suppresses the duplicate. moc is only the loudest — the shape is fleet-wide for
peered gateways, and moc3 sits below the volume gate rather than outside the
class. ⚠️ The log line says "already on RF via **mesh_bridge**" even where no
cross-preset mesh_bridge exists (the wording names a subsystem the box may not
run) — trust the registry hit, not the noun. **Quick check** — the gap must
equal the suppressions:
`journalctl -u meshforge-gateway --since -30min | grep -c 'already on RF via mesh_bridge'`
(mesh_bridge's mirror line says "via **rns_bridge**" and is a different counter
— do not count it). ⚠️ The right response to a false page is to fix the
DETECTOR; dismissing the class as `known_benign` is how blindness gets
memorialised. Eval:
`evals/local_brain/gateway_delivery_dedup_false_page_2026_08_12.jsonl`.

---

## The synth-soak timer gate had TWO un-ported siblings (2026-08-12) — RESOLVED

Found by asking, after the dedup false page above, *"are there other probes
keyed to a single box's shape?"* Box **names** were clean (0 executable
hardcodes across 21 watchdog modules) and the two previously-burned shapes are
cured at class level — `user_units.timer_wants_dirs` reads EVERY
`*.target.wants`, and the drift probes enumerate all five install layouts. But
the proxy-instead-of-declaration defect that cost `synth_soak_degraded` 78 days
(cured `2f426a62`, 08-09) had never been ported to the other two probes that
derive a staleness bar from a timer cadence:

| probe | applicability gate | consulted enrollment |
|---|---|---|
| `synth_soak_degraded` | state dir | yes (08-09) |
| `resource_canary_degraded` | state dir | **no** — same file, ~500 lines from the cure |
| `propagation_soak_degraded` | state dir | **no** |

Both fired a DARK/SILENCE verdict against a cadence they never established
applies here, and both told the operator to check a timer they had not verified
exists — the "names a culprit it cannot see" tell, in the same file as its own
fix. **Latent, not live**: verified on all 9 boxes that proxy and declaration
agreed (canary — moc both, 8 neither; propagation — moc+moc3 both, 7 neither).
One hand-run of either exerciser creates the state dir forever, which is
exactly how the synth_soak instance was born.

Cure (`3ebd6172`): both DARK legs consult `_timer_enrolled` — `False` → inert
with an accurate reason, `None` → indeterminate (held). The VERDICT/ENVELOPE
legs are deliberately NOT gated: a fresh failure is real however it was
produced, and gating it would cure a false alarm by muting a true one.

**The durable artifact is the class-level guard**, not the two fixes:
`TestCadenceProbesConsultEnrollment` asserts every `*_STALE_AFTER_S` constant in
the probe tree is registered AND that its consuming **probe function** calls
`_timer_enrolled`. ⚠️ Per-function on purpose — the first draft checked the
MODULE and would have passed on `watchdog_probes_gateway_flow` the entire time
the canary was broken, because synth_soak's cured call sat in the same file.
That was caught by drilling the guard, not by reading it.

**Decision tell**: when a probe's threshold is derived from a schedule
(`2.5 × cadence`), the leg that uses it must FIRST establish the schedule
applies to this box — and the establishing evidence must be the declaration
(the enable-symlink under any `*.target.wants`), never a state dir or artifact
that one manual run defeats forever. **Quick check**:
`ls ~/.config/systemd/user/*.target.wants/ | grep <timer>` beside
`ls ~/.local/state/meshforge/<organ>/` — if the artifacts exist and the symlink
does not, any staleness verdict about that organ is meaningless. Eval:
`evals/local_brain/cadence_bar_needs_enrollment_2026_08_12.jsonl`.

---

---

## `parity_drift` measured the WORKING TREE while claiming COMMITTED port debt (2026-09-01) — RESOLVED

`probe_parity_drift` consumed `scripts/parity_check.py`, whose `check_parity`
hashes files **off disk** (`_sha256(os.path.join(mf, rel))`) — so it compared two
**working trees**. Its claim, though, is about **committed** state: "someone edits
one repo and forgets to port." The only box that can run it is the one holding
both clones — i.e. the **authoring** box, whose working tree is dirty by design
during every session. So the probe reported the interval between editing one twin
and editing the other as port debt.

**Measured over the 92 days to 2026-09-01** (mini history + git):

- **48 episodes, 46 of them authoring windows** — drift opened *before* the
  MeshForge commit that changed the file, and closed once the MeshAnchor copy was
  edited. The other 2 carried no parseable filename.
- **0 genuine forgotten ports.** Every episode self-cleared; none stayed open.
- Duty cycle 0.43% (9.5h total), median episode ~6 min, longest 3.5h
  (`cadence_fallback.py`, 08-04).
- MeshForge-commit → MeshAnchor-port lag on these files is **26–82 seconds** —
  effectively simultaneous. There was never any lag to detect.
- `fleet_truth.py` was only the most recent subject; the same oscillation hit
  `cadence_fallback.py`, `brief.py`, `warmstart.py`, `calibration_ledger.py`,
  `dreams.py`, `engine.py`, `rns_init.py`, `canonical_message.py`.

⚠️ **The dismissals became the policy.** All **20** dream proposals it raised were
rejected as benign / already-fixed, several labelled "REAL lead-repo port-lag that
has ALREADY RESOLVED" — a mislabel, since the port was never late — and the later
rejections cited the earlier ones as warrant. That is the exact anti-pattern this
file names: *a rejection may not cite a prior rejection as its warrant*. A detector
whose every fire is noise trains the reader to dismiss the one that isn't.

⚠️ **Seven unit tests stayed green throughout**, because all seven injected
`check_fn` — the mock stood in for the exact layer that was wrong. Same shape as
the 07-25 `gen_fleet_hosts` case (13 tests passing over a self-confirming
checker). Only a drill against **real git repos** can pin this layer.

**Cure — a retarget, not a mute** (`src/utils/watchdog_probes_parity.py`, split
out of `watchdog_probes_drift.py` for MF025). The probe now asks git which side is
merely mid-edit, and the two states no longer share a value
(honest_failure_modes #1):

- drifted file **dirty in either repo** → authoring window → `indeterminate`, no
  fire, and the committed streak stays at 0;
- both copies **clean at HEAD and still diverging** → real port debt → fires
  after `debounce_ticks` consecutive **committed** ticks (default 6 ≈ 3 min at the
  30s cadence, sized off the measured 26–82s port lag);
- **git cannot answer** → `indeterminate` with the failing leg named. Never
  "clean" — a failed query answering "nothing is dirty" would put every authoring
  window straight back on the wire.
- an uncommitted parity edit **parked past 24h** still fires, as
  `mode="uncommitted_parked"` — without that leg the fix would trade a noisy
  detector for a blind one, which is the other half of the same class.

Clock handling: the parked window re-anchors on a backward step or an implausible
age (honest_failure_modes #6), and on a change of drifted-file set.

**Decision tell**: a detector that fires only on the box where the thing it
watches is *edited*, and always self-clears, is probably reading in-flight state
and calling it a committed fact. Ask what input would make the detector and its
subject disagree — here, a file committed in one repo and not the other, which in
92 days never once happened.

**Quick check**: `git -C /opt/meshforge status --porcelain -- <drifted file>` —
output means authoring window, empty in *both* repos means real port debt.

⚠️ **The end-of-session drill on the LIVE unit immediately found a second
defect the fix had introduced** (2026-09-01, same day): the watchdog is a
**root** systemd unit reading operator-owned clones, so git's dubious-ownership
check applies — and root's gitconfig on this box trusted `/opt/meshforge` but
not `/opt/meshanchor`. The live daemon read
`indeterminate — git could not say (mf=ok ma=unavailable)` and was **blind on
the one box that can see this class**. The identical call run as the operator
user answered `ok` for both, so no proxy-verification could have caught it
(calibrated_claims #7). Cure: the query carries
`-c safe.directory=<the root being queried>`, so a new box is correct on
arrival instead of needing per-box operator gitconfig. Pinned by
`test_git_dirty_paths_survives_dubious_ownership`, which reproduces the
condition with git's own `GIT_TEST_ASSUME_DIFFERENT_OWNER` hook and asserts the
condition really bites before asserting the probe survives it.

**Second decision tell**: a probe that reads a repo, a socket, or a config file
must be exercised as the USER THAT HOSTS IT. `unavailable` from a root daemon
and `ok` from your shell are the same command.

⚠️ **CORRECTION, same night (2026-09-01 22:2x): the dubious-ownership root
cause above is NOT SUPPORTED.** The end-of-session drill tried to prove the
counterfactual and could not. Re-tested three ways on the box it happened on:

* `sudo env HOME=/root git -C /opt/meshanchor rev-parse` — **works without the
  flag**;
* the exact probe call (`git status --porcelain -z -- <path>`) run **inside the
  live watchdog's own mount namespace** via `nsenter` — **rc=0, no flag**;
* root's gitconfig still lists only `/opt/meshforge`, and `/opt/meshanchor` is
  still `wh6gxz`-owned — i.e. the conditions are unchanged since the failure.

So git-as-root reads that repo fine, and always may have. What is OBSERVED and
still true: at 17:35 the live watchdog reported `ma=unavailable`, and after the
`safe.directory` commit + restart it reported success. What is NOT established
is that the flag caused the change. A likelier confound: my own `git commit` /
`git pull` in `/opt/meshanchor` at **19:50** refreshed that repo's index between
the two observations, and a `git status` on a long-stale index has to WRITE
(the unit runs `ProtectSystem=strict`). That fits the timeline but is
unproven — reproducing it means re-staling the index, which was not worth doing
at session end.

**The flag STAYS**: scoping `safe.directory` to the queried root is correct for
a root daemon reading operator-owned clones, and is real defense-in-depth on
any box whose root gitconfig differs from this one's. But it is defense, not a
demonstrated cure, and the commit message for `9786ad3e` overstates it.

**The lesson is the one directly above, turned on itself.** I verified the
consumer-of-record (good) and then asserted a MECHANISM I had not tested (bad).
Observing that a symptom disappeared after a change is not evidence the change
caused it — the counterfactual is the evidence, and I only ran it hours later
because the end-of-session drill made me. It is the third mechanism claim I
over-stated in one session (the others: the RSSI `-0` precision-masking theory,
disproved by an unmasked real position; "GPS is broken on POE", when POE simply
has no GPS).

Tests: `test_parity_drift_*`, `test_git_dirty_paths_live_reports_status_honestly`
and `test_git_dirty_paths_survives_dubious_ownership` in
`tests/test_watchdog_probes.py`, including three live-git drills.
Eval: `evals/local_brain/parity_drift_working_tree_vs_committed_2026_09_01.jsonl`.

---

## Resolved-issue INDEX (moved out of the hot file 2026-08-05, MF012)

This is the chronological index of fully-resolved issues. It lived in
`persistent_issues.md` until it reached 17,534 bytes — 44% of a file that
is `@`-included into EVERY conversation turn — while describing only work
already fixed and guarded by lint rules and regression tests.

Nothing was lost: grep `persistent_issues*.md` (the glob the tier-L corpus
and every 'see persistent_issues.md Issue #N' comment already resolve
through) and the bodies are further down this same file.

## Archived / Fully Resolved Issues

The following are **RESOLVED** with automated prevention (linter + regression tests).
Full history in `persistent_issues_archive.md`.

| Issue | Summary | Prevention |
|-------|---------|------------|
| Health Check Reconciliation | C1-C5, H1 all fixed (2026-02-20) | — |
| Handler Registry Migration | 49 mixins → 60 handler files (2026-02-28) | — |
| #1 Path.home() | Use `get_real_user_home()` | Lint MF001 + regression test |
| #5 Duplicate Utilities | `safe_import` for external deps only | Direct imports for first-party |
| #7 Missing File References | Create scripts before referencing them | — |
| #8 Outdated Fallback Versions | Search hardcoded versions on bump | `grep -rn "0\.[0-9]\.[0-9]" src/` |
| #9 Broad Exception Swallowing | 28/30 fixed; 2 benign by design | `grep except.*:.*pass` |
| #10 Map Scrollbar Overlap | Thin dark-themed scrollbar CSS | — |
| #4 Silent Debug Logging | ERROR/WARNING/INFO/DEBUG level guidance | Behavioral pattern |
| #16 Best-Effort Delivery | SQLite retry queue + "Sent (not guaranteed)" UI wording | Behavioral pattern |
| #17 TCP Connection Contention | Connection manager + `send_text_direct()` | Lint MF007 + `TestTCPConnectionContract` + `TestFromradioContract` |
| #18 Auto-Reconnect | Health monitor + exp. backoff in `rns_bridge.py` | Behavioral pattern |
| #19 RNS path_table discovery | `path_table` (not `destinations`), delayed re-checks | Implementation stable |
| #20 Service Detection / Status | systemctl-only SSOT; state vs. capability separation | Lint MF008 + `TestServiceCheckContract` + `TestKnownServicesConsistency` |
| #24 Python Env Mismatch (rnsd) | Install `meshtastic` module where rnsd's Python finds it | Upstream fix, stable |
| #25, #26, #28 | rnsd ratchets, ReticulumPaths copies, API proxy | — |
| #27 rnsd is OPTIONAL | Two independent transports (MQTT, RNS); preset bridging needs only mosquitto | Design principle |
| #30 NomadNet RPC ConnectionRefusedError | Pre-launch check in `_nomadnet_rns_checks.py`; auto-restart rnsd | Upstream-aware preflight |
| #31 Silent persistent startup changes | `auto_lock_port()` removed; explicit user action only | Design principle |
| #32 NomadNet "enabled but disconnected" | `/proc/cmdline` pgrep verify + shared-instance explicit check | Behavioral pattern |
| #33 Gateway first green end-to-end (2026-04-18) | RX field-validated; 5 install-path gotchas (LXMF pip, uplink default off, topic shape, local TX uplink, traffic.log perms) | Superseded by #34/#40 |
| #34 MQTT topic shape mismatch | Subscribe to `{root}/+/2/json/{ch}/#` AND `{root}/2/json/{ch}/#`; `region=""` default | Code `be6f411` |
| #36 Meshtastic_Interface plugin | Keep rnsd's plugin disabled; MeshForge gateway owns text-bridging | Decision record |
| #37 rnsd AuthenticationError on startup | Authkey derives from identity; `systemctl restart rnsd` after `/etc/reticulum/config` changes | Wrapper catch + Issue #41 pin |
| #38 NomadNet single-identity consolidation | One `~/.nomadnetwork/` per box; tmux-wrapped `nomadnet.service` systemd-user unit | `templates/systemd/nomadnet-user.service` |
| #39 Gateway bridge identifying + directable (2026-04-21) | Mesh→RNS shows long_name in subject; `@id`/`@short_name` parses for directed downlink; `meshforge_*` LXMF fields namespace | Body in archive |
| #3 Services Not Started/Verified | `check_service()` before connect; advisory (daemons) vs blocking (TUI). Body in archive | — |
| #6 Large Files — all under 1,500-line threshold | `knowledge_content.py` (1,993) is the only acceptable exception. Body in archive | — |
| #21 Meshtastic CLI Preset Bug (upstream) | Not a MeshForge bug; verify presets in `:9443` browser after CLI. Body in archive | — |
| GTK Issues (#2, #11, #13–#15) | GTK4 removed in v0.5.x | — |
| #35 Gateway LXMF indexing (2026-04-20) | Bridged messages aggregate under gateway's source hash, prefixed `[Mesh:xxxx]`. Body in archive | TUI Delivery Audit menu |
| #43 MeshCore + AREDN visibility on :5000 (2026-04-22) | Position filter ≠ protocol filter; `_record_diagnostic` taxonomy + operator position promotion. Body in archive | `tests/test_map_data_collector_diagnostics.py` (19 tests) |
| #44 Map server threading — RNS main-thread invariant (2026-04-22) | Pre-warm RNS on main thread; `get_instance()` not name-mangled attr; `_collect_lock` serializes. Body in archive | `TestCollectIsThreadSafe` + lint MF009 |
| #45 NomadNet TUI tmux-wrapped service first-class (2026-04-23) | SSOT `_nomadnet_service_state()`; never `pkill` supervised processes; unified logs. Body in archive | 33 assertions in `tests/test_nomadnet_handler.py` |
| #46 Fleet-wide RNS config alignment + canonical NomadNet installer (2026-04-25) | `rns_alignment.py audit/normalize`; pipx-first idempotent installer; wrapper v8 refuses-loud. Body in archive | `TestPlanNormalize::test_idempotent_on_already_normalized` |
| #54 Federation peer_name correlation (2026-05-17) | `FederationPeerStatus.peer_name` plumbed end-to-end so `/api/status.federation` rows line up with MA `/fleet/rollup` + tracer leaderboard. Body in archive | `TestPeerNamePlumbing` (6 tests) |
| #55 `/fleet/slo` latency cliff (2026-05-17) | TTL-cached + parallel `_systemctl_state` probes; cold call 2.4s → 400ms, well under MA's 3s peer-fetch budget. Body in archive | `tests/test_fleet_snapshot.py` (10 tests) |
| #56 Federation directory timeout (2026-05-17) | `DEFAULT_TIMEOUT` 5s→30s in `map_federation`; 35 MB `/api/nodes/directory` couldn't fit the old budget. Body in archive | `TestDefaultTimeout` (3 tests) |
| #47 NomadNet two-conversations UX (2026-04-25) | Known Nodes vs Conversations panel distinction; gateway thread vs peer LXMF thread. Operator seeding flow. Body in archive | UX/documentation |
| #53 meshforge-map stale daemon (2026-05-02) | fleet_sync.sh now restarts `meshforge-map.service` alongside `meshforge` + `meshforge-maps`. Body in archive | `scripts/fleet_sync.sh` (commit `660f26f`) |
| #40 RNS→Mesh bridge bytes-payload + MQTT topic (2026-04-21) | Decode bytes→str at `_process_rns_to_mesh()` entry; reroute MQTT-bridge enqueue to `destination="meshtastic"` (HTTP `/api/v1/toradio` SSOT). Body in archive | `tests/test_rns_bridge.py` (5 tests) |
| #41 rpc_key pinning for gateway inbound (2026-04-21) | Propagate rnsd's `rpc_key` into MeshForge's 3 client-only RNS configs (`paths.ReticulumPaths.get_shared_rpc_key()`); RNS 1.1.x literal `rpc_key`. Body in archive | — |
| #48 Phase-2 migration inherits WAL → cold-start stall (2026-04-27) | `PRAGMA wal_checkpoint(TRUNCATE)` on source DB before cp; new service first-open is fast. Body in archive | `tests/test_migrate_map_service.py` (6 assertions) |
| #49 Lean node directory (2026-04-28) | Persistent `nodes` table split from time-series; tiered retention (local 30d / external 7d) + 50k LRU cap; sticky source-origin promotion. Body in archive | `tests/test_node_history.py` (17) + diagnostics (3) |
| #50 Directory tier retention defeated by UPSERT `last_seen=now` (2026-04-30) | Fix: upstream `last_heard` + `MAX(nodes.last_seen, excluded.last_seen)` ON CONFLICT. Body in archive | `TestDirectoryUpstreamTimestamp` in `tests/test_node_history.py` (9 tests) |
| #51 meshcore parser emitted ISO-8601 not Unix epoch (2026-04-30) | Inline ISO→epoch normalization in `_parse_meshcore_public_node`. Body in archive | 5 new in `TestMeshCorePublicCollector` |
| #57 Gateway data-path watchdog (2026-05-17) | `bounded_call` wraps 11 RNS RPC sites; wedged peer trips breaker + `os._exit(2)` → systemd restart. Body in archive | `test_wedge_events.py` (17) + `test_bounded_rpc.py` (19) + `test_circuit_breaker.py` (+6) |
| kernel_reboot_pending probe (2026-06-09) | Newer same-flavor kernel under `/lib/modules` than running `os.uname()`, OR `/var/run/reboot-required`. Flavor-aware (rpi-v8 ≠ rpi-2712), read-only, 2-tick debounce, both seeds. Body in archive; row demoted 2026-07-27 (MF012). | 12 tests |
| aredn_source_dark probe (2026-06-12) | Intent = map-user `map_settings.json` `aredn_node_ips` vs observation = local `/api/status` `source_diagnostics.aredn`; fires 2-tick on `unreachable`/`not_configured` by a running service with IPs (fix: restart meshforge-map). Body in archive; row demoted 2026-07-27 (MF012). | 10 tests |
| #81 paging honesty (2026-06-11) | Failed ntfy sends never retried + back-to-back crash boots coalesced by cooldown. Cure: `pending_sends` queue (10-attempt cap, survives restarts) + subject `host@boot_id[:8]`. LIVE-DRILL verified. Body in archive. | 10 send-retry + 5 per-boot tests |
| #83 TUI updates (2026-07-21) | 6 causes incl. stale OBS repo pinning an uninstallable candidate ('held broken packages') + a pip `--user` script SHADOWING the pipx shim. SSOT `updates/meshtasticd_apt.py`. ⚠️ apt dry-run banner 'NOTE:' ends in 'E:' — match line-anchored. Body in archive. | — |
| #75 leaked TCPInterface starves :9443 (2026-06-12) | Map held an unaccounted persistent TCP to :4403, draining the PhoneAPI stream (#17 leak form); web client went deaf while RX was healthy. Cure: restart meshforge-map. ⚠️ honest RX record is `grep 'Received text msg'` (json-journal greps miss `via_mqtt`). Body in archive. | `probe_phoneapi_tcp_leak` + `test_phoneapi_leak_*` (10) |
| #76 /json/* NEVER served by meshtasticd (2026-06-12) | ESP32-only (firmware#9164); old probe fell through to GET `/api/v1/fromradio` on 404 — "available" forever + a PhoneAPI packet eaten per re-check. Fix: tri-state `ok`/`absent`/`down`. Body in archive. | `TestJsonApiAbsentIssue76` (8) + `TestDataPathHttpTriState` (4) |
| #73 meshforge-map fd-leak (2026-05-31) | mqtt_subscriber `_connect()` leaked a paho Client per reconnect → 1024 fds → `[Errno 24]` wedged `:5000` (NOT the RNS class). **Decision tell**: `[Errno 24]`/climbing fds = fd leak (restart map, find leak); `rnstatus` wedged = RNS class (restart rnsd). Body in archive. | `probe_fd_exhaustion` (degraded ≥80% / wedge ≥95% of soft RLIMIT_NOFILE) |
| #72 wedged rnsd RPC (2026-05-30) | rnsd ACCEPTS the connection but the RPC round-trip hangs — the gap between the two other RNS probes. Fixed at source in fork `1.2.5+mf.2`. **Quick check**: `timeout 8 rnstatus >/dev/null 2>&1 \|\| echo wedged`; recovery = restart rnsd then RNS-using services. Body in archive. | `rns_rpc_unresponsive` |
| synth_soak_degraded (2026-06-15) | The hourly LXMF synth soak exercised the gateway round-trip but WATCHED nothing (fire script always exit 0). Legs: SILENCE (newest `synth-*.json` >~2.5 cadences old) + ENVELOPE (`pass_envelope` false). Body in archive. | `probe_synth_soak_degraded` |
| tests wrote the operator's delivery DB (2026-08-05) | `delivery_counters` is SQLite under `~/.local/share/meshforge/`, and the coupling is INDIRECT — a test builds a queue/bridge and lifecycle events flow through — so per-file fixtures kept missing it. The manager box held **252k queued events from suite runs since May**, indistinguishable from real telemetry and briefly reasoned about AS evidence. **Tell**: 3 bursts in a 500-event ring, two during that session's own pytest runs. Cure: suite-wide autouse fixture in `conftest.py`, 3 env seams. | full-suite mtime guard |
| #79 mini hardening + DEPLOY-RESTART GAP (2026-07-14) | Nothing restarted USER daemons after `git pull` (only the 3 SYSTEM units). Cure: `sync_user_unit` in fleet_sync + update.sh restarts + enrollment of all mini user units. Also MF021 observation-only lint, rules `.bak`. ⚠️ user-bus restart needs linger. Body in archive. | `TestDeployRestartHook` |
| #80 mini honest-failure-modes review (2026-07-09) | 18/18 findings, ALL one class: degraded state mapped to a valid-looking value. Cures: HOLD edge state on unobservable, observed-tick grace, atomic writes + torn-tail repair, boot_id latching. **THE LESSON = `.claude/rules/honest_failure_modes.md`.** Body in archive. | `test_mini_dudeai_honest_failure_modes.py` (30) + seed-coverage gate |
| #12, #22, #23 | RNS configdir= (#12, lint MF009), don't overwrite meshtasticd `config.yaml` (#22, inverse companion of #58), post-install verification via `scripts/verify_post_install.sh` (#23). Bodies in archive. | — |
| #58 (2026-05-18) | Upstream HAT template `Webserver: Port: 443` smuggled into `config.d/`, silently moved meshtasticd off `:9443`. `_sanitize_hat_overlay` strips forbidden top-level blocks; 7 tests pin the moc3-actual broken template. Body in archive. | `tests/test_hat_overlay_sanitizer.py` |
| #59 (2026-05-18) | Federation per-peer exponential backoff (`backoff_threshold=3`, cap `10×poll_interval`); `/api/status` exposes backoff fields; tier-2 cap in #65. Body in archive. | `TestBackoff*` in `tests/test_map_federation.py` |
| #60 (2026-05-18) | Systemd sandbox path drift — `ReadWritePaths=` drifts from where code writes; writes silently fail while the service stays `active`. Cure: runtime preflight (`sandbox_check.py` + `assert_writable_or_exit`) + MF017 lint audit. Body in archive. | `tests/test_sandbox_check.py` (15) + `tests/test_lint_mf017.py` (8) |
| #61 (2026-05-18) | `meshforge-map` daemon-mode SIGTERM deadlock — `socketserver.BaseServer.shutdown()` invariant broken because `serve_forever()` ran on the main thread (signal target). Fix: signal handler spawns `map-shutdown` daemon thread; main thread observes `__shutdown_request` naturally. Body in archive. | `tests/test_map_daemon_shutdown.py` (6) |
| #62 (2026-05-18) | `SettingsManager.save()` baked every default as a saved value, blocking code-default bumps (#56 timeout bump didn't take). Fix: `_explicit_keys` tracking + `stale_defaults={"k": [OLD]}` migration registry. Body in archive. | `TestExplicitKeyTrackingIssue62` (5) + `TestStaleDefaultsRegistryIssue62` (6) + `TestStaleFederationTimeoutMigrationIssue62` (3) in `tests/test_common.py` + `tests/test_map_collector_federation.py` |
| #63 (2026-05-18) | `delivery_counters` silent write-path failures (Issue #58 burned 18h before detection). Cure: startup preflight at `__init__` writes/reads `meta.preflight_*` and surfaces via `snapshot()["health"]`; runtime `consecutive_write_errors` counter; ERROR-throttle on first fail, INFO on recovery. Body in archive. | `tests/test_delivery_counters.py` (11): `TestPreflightHealthy` (3), `TestPreflightFailureSurfaces` (2), `TestRuntimeWriteErrorTracking` (4), `TestLastSuccessfulWriteTsHeartbeat` (2) |
| #64 + #65 (2026-05-18) | Federation directory gzip (35→4.7 MB wire, `size_alarm`) + two-tier backoff cap (`backoff_multiplier=60` = permanent-outage tell). Bodies in archive | `TestGzipNegotiationIssue64` + `TestBackoffExtendedCapIssue65` |
| #70 (2026-05-22) | `meshforge-map` `http_local_unresponsive` wedges every few hours: `/api/nodes/directory`'s 35 MB `json.dumps`+`gzip.compress` hold the GIL ~6-10 s, federation polls pile up, `/healthz` stalls past the watchdog's 2 s probe. Fix: short-TTL `DirectoryResponseCache` (5 s) with single-flight rebuild; hits skip dumps+gzip. Stats at `/api/status.directory.cache`. Body in archive. | `tests/test_directory_response_cache.py` (13) + `TestDirectoryHandlerCacheIssue70` (5) + `TestStatusExposesDirectoryCache` (2) |
| #71 (2026-05-22, GitHub #1168) | Same GIL-bound serialization wedge class, last two instances. `DirectoryResponseCache` → `ResponseByteCache`; `_geojson_response_cache` (TTL 2 s, keyed by `(bbox, region, preset)`) wraps `/api/nodes/geojson` (47 MB, ~35 s cold); `_topology_response_cache` (TTL 5 s) wraps `/api/network/topology` (24 MB). **Decision tell: any future `http_local_unresponsive` is a NEW class.** `7d0b8e5` + `000201f`. Body in archive. | `tests/test_response_byte_cache.py` (32) + `TestGeojsonHandlerCacheIssue71` (5) + `TestTopologyHandlerCacheIssue71` (5) + status-cache (4) |
| #68 (2026-05-20) | rnsd hard-wedge → map main thread silent-stuck in `unix_stream_connect`; bg threads kept logging, `:5000` never bound. Cure: bounded AF_UNIX probe in `open_reticulum()` chokepoint (MF019) + FIXED AT SOURCE in fork `rns 1.2.5+mf.1` (`LocalClientInterface.connect` settimeout). Detection/recovery recipes + body in archive. | `TestRNSReticulumChokepoint` + fork test `meshforge_local_connect.py` (4) |
| manager_deadman transient (2026-07-16) | FALSE `MANAGER DARK`, self-cleared in 10 min: a transient manager→peer ssh gap let the beat write exit 0 without landing. Staleness was REAL; the deadman was CORRECT. **Tell**: FAIL + manager box UP + a manual beat lands live = delivery gap, self-heals. Cure = DHCP reservations, not a threshold bump. Body in archive (demoted 07-27). | `cron_verdict.sh` truncation race fixed (MF `2d34877d`, MA `a1f32f93`) |
| #74 (2026-06-06, stall-probe fix 06-09) | Gateway health core: write-only circuit breaker, NTP-backstep recovery freeze (→`time.monotonic()`), dead write-canary branch, 2 probes (`queue_backlog`, `delivery_confirmation_stall`); 06-09 stall probe stopped comparing disjoint protocol populations. Body in archive. DISPLAY residual FIXED 2026-06-15: `confirmation_rate` was cross-population (`confirmed/sent`, read 1.64=">164%" while mesh had zero proof) → now `confirmed/(confirmed+failures)` over the confirmable pop (bounded, live 0.99) + `unconfirmable_sent` surfaces the mesh blind spot (`compute_confirmation_view`; snapshot+pulse fallback; failure-set pinned to watchdog). Real mesh-completeness still = ACK consumption (T2 step 4). | `TestComputeConfirmationView` + `TestConfirmationRate` (rewritten) + `TestDeliveryFailureReasonsParity` + circuit/probe tests |


## nomadnet-silence-watch rendered "no logfile" as 56.7 years of silence (2026-09-02) — RESOLVED

`probe()` asked each box `expr $(date +%s) - $(stat -c %Y ~/.nomadnetwork/logfile
2>/dev/null || echo 0)`. **`|| echo 0`** — a box with no NomadNet logfile got
mtime 0, so its "age" was seconds since the epoch:

    TRANSITION  moc4: unknown -> quiet (last activity 29806174 min ago)

29,806,174 minutes is 56.7 years. honest_failure_modes #1 exactly: a degraded
state (file absent) mapped to a valid-looking value (a duration), which
downstream logic converted into a real-world claim — and the claim landed in
the **alarm** state, `quiet`, the one an operator is meant to act on.

**The latch is worse than the wrong number.** Those boxes reach `quiet` on the
first poll and `state[box]` never changes again, so a REAL NomadNet silence on
moc4/kiai/lehua could never fire a TRANSITION line. The detector was loudest
exactly where it was blind, and its noise buried the two genuine findings in
the same heartbeat: **moc5 at 401,559 min (279 days)** of actually-dead logfile
and meshanchor-server at 5.6 days.

**Cure** (`366b435d`): `probe()` returns THREE answers, not two — a real age,
`NO_LOGFILE` (the box answered; NomadNet never ran here — INERT), or `None`
(the probe itself failed — UNOBSERVABLE). The absent-file token is deliberately
**non-numeric**: `0` and `-1` are both values a real mtime delta can take, so a
numeric sentinel re-creates the collapse. `classify()` names four states,
splitting out `clock-skew` — a future-dated mtime used to fall through to `ok`,
and RTC-less Pis produce those after a fake-hwclock restore (hfm #6). The
heartbeat gained a separate `not observed:` clause so blindness is never folded
into the quiet list (hfm #2).

**Found by accident**, which is the part worth carrying: the unit was being
restarted for 13d code skew, and the fix it had been missing was not in the
gap — it was in the line it had been running all along. The restart also
revealed the 13-day-old process was watching **9** boxes while the fleet had
**10**; `lehua` was unwatched entirely.

**Decision tell**: any detector age in the millions of minutes is a sentinel,
not a measurement. Look at the probe's fallback branch, not at the subject.

**Guard**: `tests/test_nomadnet_silence_watch.py` (17 assertions). Drilled both
ways — planting `|| echo 0` back fails 4 of them including
`test_absent_logfile_is_not_quiet`. Eval:
`evals/local_brain/absurd_duration_sentinel_2026_09_02.jsonl`.

---

## The auto-preset rule existed TWICE; only one copy got fixed (2026-09-14) — RESOLVED

`probe_mini_watchdog_source_unwired` read `indeterminate — no fleet-preset mini
process is running` on moc5 while that box's mini ticked every 30s (pid 760929,
70 rules, fresh in the rollup). The probe was NOT blind to `--preset auto`; it
carried its **own copy** of how to resolve it, and the copy was the rule the
daemon had already abandoned:

    daemon.py  (fixed 2026-09-12)  no hosts, no NATS -> meshforge_fleet
    probe      (never updated)     no hosts          -> "standalone" -> pid skipped

**How it got there** — the useful part, and a textbook half-build:

1. **2026-07-18 `ee0377d1`** ships `--preset auto` in the unit template,
   resolving membership through the `fleet_hosts` SSOT.
2. `fleet_hosts` is a **MANAGER-SIDE artifact** — member boxes carry none — so
   on almost every box that lookup is legitimately EMPTY. **An empty list is
   falsy**, so "I found no hosts" and "this box is standalone" became the same
   value: hfm #1, inside a file that warns about that exact collapse three
   separate times.
3. **Latent 8 weeks**: every DEPLOYED unit was a May-era file pinning an
   explicit preset, so nothing ever took the `auto` branch.
4. **2026-09-12** moc5's reflash regenerates its unit from the template — the
   first box to actually run `auto`. It resolved to standalone and never
   ticked; a session fixed the **daemon** (standalone provably cannot start
   without NATS, so `auto` refuses to choose it). The probe's copy of that same
   rule was not part of the fix.

So daemon and probe disagreed about the SAME pid and neither could notice: a
copy is a claim of equivalence that decays silently. The probe's docstring even
SAID "resolved the way the daemon resolves it" — true when written, false after
09-12, and untestable either way. **A comment is dogma; a test-pin is a claim
that can fail.**

**Cure** (`49a5b630`): delete the copy, don't patch it. `_resolve_preset_name`
grows an `env` parameter (whose environment to resolve against; `None` = this
process's) plus `announce`, so the probe keeps asking with the RUNNING
process's own environ — never the watchdog's root view (calibrated_claims #7) —
while there is exactly ONE rule. Daemon behaviour unchanged.

⚠️ **Armed on all 9 boxes, not just moc5.** The other eight are correct only
because their unit files are four months stale; the next box regenerated from
the template would have gone blind identically. The reflash did not cause this
bug, it stopped hiding it.

**Decision tell**: a probe that disagrees with a live check of its own subject
— especially one whose comment claims to follow another module — means **grep
for a second copy of the rule**, not a bug in the subject. `hfm #5` in its most
expensive form.

**Guards**: `tests/test_probe_mini_watchdog_source_unwired.py` — the test that
had PINNED the stale rule is corrected rather than deleted
(`test_preset_auto_with_no_hosts_and_no_nats_is_STILL_a_consumer`), and the
negative branch it was guarding gets a test that actually reaches it (NATS
configured -> standalone -> not a consumer).

**Live proof**: moc5 `indeterminate` -> `clean | pid 760929` after the watchdog
restart, with mini's pid unchanged throughout.


---

# Demoted from persistent_issues.md — 2026-09-14 (MF012 headroom)

The five sections below were fully RESOLVED and guarded by lint rules and
regression tests; per that file's growth rule they are history, not
value-per-turn. Their terminal decision tells were kept there as compact
rows in the quick-tells table; the bodies live here.
## Issue #69: Foreign daemon / boot race claims `@rns/<instance>` — RESOLVED, body in archive (trimmed 2026-06-07)

5th rnsd-RPC-fragility variant. MeshAnchor daemon hijacked VolcanoAI's `@rns`
listener (every RNS client EOF'd, fleet tracer 100% fail to VolcanoAI); boot-race
addendum (06-06, `84a79ca`): a client starting before rnsd boot-claims the
listener — chokepoint now waits for enabled rnsd + the spaced-instance ss-
truncation parser fix. Prevention: `check_rns_listener_owner` preflight in
`_lab_common.py` (allowlist rnsd/reticulum, fail-loud RuntimeError), 12 tests
in `tests/test_lab_common.py`. Detection recipe + invariant (one RNS host per
instance_name per box) in `persistent_issues_archive.md`.
Quick check: `sudo ss -xnpl | grep "@rns/"` — owner must be rnsd.
---

## #77 + #78 — row summaries (demoted 2026-07-31, MF012)

**#77 mqtt_root_drift** (2026-06-07): OBSERVED radio publish root (meshtasticd
journal, never queries the radio #17) vs DECLARED `gateway.json
mqtt_bridge.root_topic`; 2-tick; fix `meshtastic --host localhost --set
mqtt.root <declared>`. **#78 cron_verdict_stale** (2026-06-07): alerter for
wired-cron silence/FAIL (judges only `cron_verdict.sh`-wired crons; cadence
×3, 2h floor; INERT when none). ⚠️ post-07-10 a silent(never) page is REAL
(the pre-07-10 log-cap false leg is fixed, `d0254dae`); eval
`oracle-cron-silent-never-was-false`. Bodies in `persistent_issues_archive.md`.

---

## Delivery probes blind on the gateway-only box shape — RESOLVED (2026-07-31)

`delivery_confirmation_stall` + `delivery_write_canary` read ONLY the map's
`:5000` relay of `/api/gateway/delivery`, so on moc3 (role gateway-only, map
disabled BY DESIGN) they sat permanently `detector_blind_any` while the
gateway's truth was on disk the whole time. ⚠️ **NEVER cure this by starting
the map** — that re-runs the 07-24 deploy incident.
Cure: the gateway publishes full `snapshot()` to
`~/.local/share/meshforge/delivery_snapshot.json` (atomic, ts-stamped, rides
the 60s content_id_view throttle in `rns_bridge`); `_fetch_delivery_payload`
falls back to the file when :5000 is unreachable, refusing stale (>300s) /
misshaped / future-stamped corpses as indeterminate with the failing leg
named. Never the SQLite DB from root (#60 WAL-strand trap). Same-day port:
`probe_queue_backlog` falls back to `queue_stats.json` (writer in
`message_queue.py`, same guards). LXMF propagation probes split to
`watchdog_probes_gateway_lxmf.py` (MF025). Tests: the two
`*FileFallback` classes (16). Eval:
`detector_blind_gateway_only_2026_07_31.jsonl`.

---

## Issue #82: NomadNet boot-race gate hardcoded `@rns/default` — RESOLVED, body in archive (trimmed 2026-07-21)

The #69 fix became a worse fleet-wide bug: the nomadnet user-unit `ExecStartPre`
hardcoded `@rns/default`, so every box whose rnsd `instance_name` differs
crashlooped (NRestarts=7842, ExecStart never ran, **UNDETECTED 10 days**). Cure:
instance-agnostic `rnstatus` host-wait, fail-CLOSED `exit 75`, 120s window (MF
`96aa3d78` + `c3a62c01`). Prevention, 2 layers: `TestNoHardcodedRnsDefaultSocket`
blocks the CODE regression, and **`probe_nomadnet_crashloop`** closes the
DETECTION gap (`probe_service_inactive` is structurally blind to USER units).
Bonus: the "multi-chunk RNS reply drops chunks" symptom was downstream of this —
the bridge was fine, the box's own NomadNet was the broken reader. Full body +
detection recipe in `persistent_issues_archive.md`.

---

## node cache dropped `service_type` on load (2026-07-21) — row summary; full body in archive

Writer-with-no-reader (#4): `to_dict()` wrote `service_type`, `_load_cache()`
dropped it → false UNHEARD page vs a node heard 7x/25h. Three defects, all
needed (loader drop; `_merge_node` never refreshing `service_*`; once-recorded
name PERMANENT). **Tell**: UNHEARD + node otherwise alive = this cache gap.
⚠️ `rnprobe lxmf.propagation` is NOT a delivery test. MF `e383547c`/`48f5497d`,
MA `87cae734`/`0657c993`. Full body: `persistent_issues_archive.md`.

---

---

# Demoted from persistent_issues.md 2026-09-15 (MF012 headroom pass)

Both sections below were RESOLVED narratives. Their terminal tells stay in the
live file as compact table rows — the wrong-NAME tell was ALREADY a row (it was
duplicated here in full), and the self-confirming-checker rule got one on the way
out. Nothing is deleted, only relocated:
`grep -n "self-confirming" .claude/foundations/persistent_issues*.md`

## A detector that reads what it audits is self-confirming (2026-07-25)

The `gen_fleet_hosts.py --check` drift detector used `socket.getaddrinfo()`
to fetch "what DNS says". But nss consults `files` (`/etc/hosts`) **before**
`dns`, and systemd-resolved also answers from `/etc/hosts` — so the check
compared the generated block **against itself**. A deliberately corrupted
entry reported `in sync` (rc=0), and `--apply` then said "already current"
and **refused to heal it**, because the corrupted file WAS the notion of
truth. It could never detect, nor repair, the one thing it exists to catch.

13 unit tests passed throughout: they mocked `resolve_a`, so the mock stood
in for the exact layer that was broken. **Only a live drill — corrupt a real
entry, run the real check — exposed it.**

Cure: query the upstream server DIRECTLY over UDP (servers discovered from
the resolved drop-in, never hardcoded — MF014), bypassing NSS. A silent
server is UNKNOWN and falls through, never NXDOMAIN. The test that had
**pinned the broken behaviour** now asserts the opposite: calling
`getaddrinfo` at all is a failure.

**The general rule** (calibrated_claims #7, in checker form): *a checker must
not consume the artifact it validates.* Ask what input would make the
detector and the thing it watches disagree — then feed it that input.

---

## A detector keyed to the wrong NAME reads healthy, not broken (2026-08-05)

Second instance of the rule above, from the other side: the checker did not
consume what it audits — it audited **something that did not exist**.

Both RNS probes build `@rns/<instance_name>`. The federator box's watchdog got
a name nothing served, so for **8.8 days** `rns_shared_instance_unresponsive`
sat `indeterminate` *blaming rnsd* while `rns_namespace_collision` reported an
affirmative **`clean`** — the #69 detector blind and green on the very box #69
happened to. rnsd was fine. Three defects, each enough to hide the others: (1) the name came from `~/.reticulum` via `get_real_user_home()`,
which under a **ROOT service is `/root`** — a stale root config beat rnsd's own
`--config /etc/reticulum`; (2) Linux answers a nonexistent **abstract** socket
with `ECONNREFUSED`, never `ENOENT`, so permanent misconfiguration was
indistinguishable from a transient rnsd shutdown; (3) `namespace_collision`
noted `clean` after matching **zero** listeners. New class
`rns_instance_name_mismatch` (degraded). Second leg: an **omitted**
`instance_name` left probes silently `inert` — RNS resolves the omission to
`default` itself, so absence is knowledge. Full account: that class's
`SIGNAL_CLASSES` comment.

**Decision tell**: an RNS probe `indeterminate`/`clean` while `rnstatus` is
plainly healthy = check the NAME first. **Quick check**:
`sudo ss -xnpl | grep @rns/` must match the watchdog's
`instance_name resolved to` log line.

⚠️ mini escalated this the whole time (`detector_blind_any` + three
`persistent_active` proposals at 70m/170h/170h), all rejected **`known_benign`**
— ⚠️ *corrected 2026-08-10; this line said "unspecified" and that was wrong.*
The rejections carried long, live-verified notes that proved **rnsd** healthy
(true) and concluded the **blindness** was benign — one even NAMED the broken
`~/.reticulum` probe path and filed it under "structural". Worse, the 08-02
rejection cited the 07-26 one as its warrant, so a wrong benign call became
memory and the memory re-justified the dismissal. **`known_benign` on a
`detector_blind` subject asserts "this detector cannot see and that is fine" —
which is only true if the organ is absent BY DESIGN, and then the probe must say
`inert`. A rejection may not cite a prior rejection as its warrant.**
The witness worked; the READ failed. A long-running `detector_blind` is a
finding, not furniture.

**Same day, same class, three more legs** (the other two long-blind
detectors). `delivery_confirmation_stall` never asked whether a gateway runs
here, so every non-gateway box fell through to "no confirmable protocol
recorded" forever — while its sibling `gateway_delivery_degraded` had always
said `inert`. `mqtt_root_drift` collapsed *no gateway.json at all* (nothing
here CAN be deaf → inert) into the same None as *unreadable* (indeterminate),
and separately treated journal silence as unobservable without ever checking
the journal WORKED — leaving four RX-only boxes permanently indeterminate.
**And the hole under the first**: `if not confirmable: return None` meant a box
that had NEVER confirmed could not trip the detector at all — a TOTAL collapse
read as nothing-to-judge while a partial one fired. Real gateways confirm
heavily (moc 16,759 RNS, moc3 26,732), so an empty `confirmed` bucket beside
live RNS traffic is a wiring fact. ⚠️ The federator box's "zero ever" that
prompted this was **test pollution, not telemetry** — (the row that detail pointed at was itself demoted in an earlier pass, so this pointer was ALREADY dangling before this section moved; `grep -rn "confirmation_rate" .claude/` for the live account); the
leg's logic stands, its motivating example did not. **Rule**: `inert` and `indeterminate` are different
claims — an organ that is absent by design must never be reported as an
observation that failed, or the real failures have nowhere to stand out.


---

<!-- DEMOTED from persistent_issues.md 2026-09-19 (MF012 cap). Fully
resolved + self-healing since 07-27 and applied/verified on all 8 cloud-init
boxes; the live tell survives as a row in the Quick-diagnostic-tells table. -->

## mf.internal AAAA forwards to the WAN — the 900ms fleet-name tax (2026-07-25)

m1 answers only exact `(name, type)` static matches locally and **forwards
everything else to its WAN upstream**. Fleet names carry A records only, so
every AAAA for `<name>.mf.internal` goes to the internet and returns
NODATA — **with no SOA, so systemd-resolved cannot negatively cache it** and
pays that round trip forever. Every real tool (ssh, curl, urllib, getent)
uses `getaddrinfo` AF_UNSPEC and asks both families:

    m1  moc.mf.internal A     1.1ms      (local static entry)
    m1  moc.mf.internal AAAA 75.5ms      (forwarded; WAN baseline 75.8ms)
    12-host sweep  AF_UNSPEC 902ms  vs  AF_INET 1.7ms

So resolution was **coupled to internet reachability** — a WAN hiccup makes
healthy boxes look dead. Cure: `scripts/gen_fleet_hosts.py --apply` writes a
delimited `/etc/hosts` block (nss `files` precedes `dns`), all 9 boxes; 902ms
→ 4ms, and names resolve with DNS or the uplink down. Hourly per-box
`fleet_hosts_drift` cron, **self-healing since 07-27**
(`scripts/fleet_hosts_selfheal.sh`): drift → `--apply` → re-check the file.
A heal reports **CONCERN** naming what moved and self-clears next run — never
OK, or an hourly-churning box would look identical to a stable one.
UNOBSERVABLE never heals: blindness is not drift, and this file shadows DNS.

**Decision tell**: fleet-wide ~75-90ms per name lookup with A at ~1ms = this,
not a sick resolver. **Quick check**: compare
`getaddrinfo(name, AF_INET)` vs `AF_UNSPEC` timing — a ~75ms gap is the AAAA
leg. ⚠️ `/etc/hosts` SHADOWS DNS, so the block is seeded from **live DNS**,
never from the registry's `ip_fallback` snapshot (that would bake in a stale
copy and shadow the truth — the moc5 reshuffle class).

**Router-side DNS canNOT supersede this — measured 2026-07-26, don't re-open.**
m1's DNS proxy strips the authority section from every relayed answer, so no
negative answer through it is ever cacheable (RFC 2308 needs the SOA). Universal,
not mf.internal-specific; admin access on m1 does not help. And a router-side fix
would still couple fleet names to m1 being up. Full measurement in the archive.

**⚠️ cloud-init owns /etc/hosts too — it wipes the block on EVERY boot
(2026-07-27).** Boot-partition NoCloud user-data sets `manage_etc_hosts: true`
and `update_etc_hosts` runs at frequency **always**. moc5 rebooted 07-27 10:18
and lost all 12 names (`fleet_hosts_drift` caught it in 15 min); proven from
cloud-init's log — read 1214 bytes, wrote 545, byte-identical to
`/etc/hosts.bak-meshforge`. **Latent on all 8 cloud-init boxes**; moc5 was just
the first to reboot. Honest-failure-modes #8 — a writer shipped without
excluding the artifact's other owner.

Cure: `manage_etc_hosts: localhost` in **`/boot/firmware/user-data`** (keeps the
127.0.1.1 entry managed, stops the template render). ⚠️ **A
`/etc/cloud/cloud.cfg.d/` drop-in does NOT work** — user-data merges *over*
cloud.cfg.d; measured, block still wiped 1214→545. Applied + verified on all 8
cloud-init boxes 07-27. **Test without rebooting**: `sudo cloud-init single --name
update_etc_hosts --frequency always` — runs the real consumer-of-record rather
than trusting the config (calibrated_claims #7).

## A loss/rate detector firing at EXACTLY its threshold — wan_path sampling floor + max() aggregation (2026-09-15 → 09-18) — RESOLVED, demoted 2026-09-20

> Demoted from `persistent_issues.md` for headroom (the file sat 147 B under the MF012 cap). Both cures shipped and held (`dfb299dc`, `8c0eaed2`); the tells below are the row verbatim.

**Symptom**: a loss/rate detector fires constantly at EXACTLY its threshold value, and its lower severity rung has NEVER once been seen

**Class / first move**: the alarm bar is sitting ON the SAMPLING FLOOR (2026-09-15) — `wan_path` pinged `PING_COUNT=20` with `LOSS_FAIL_PCT=5.0`, so the smallest observable loss (1 packet = 5%) WAS the fail bar and `concern` was unreachable by construction: 1008 samples/7d = 33 FAIL, **0 concern**, on far loss of 0.00–0.20%/day (10 packets of 8,640 — a clean link). **Quick check**: are the recorded values all multiples of `100/N`? then N is your resolution and any threshold ≤ it is a one-event hair trigger. ⚠️ the dead rung had a PASSING test — it fed 2.0%, which 20 packets cannot produce. ⚠️ severity also COLLAPSES: 20 pings per 600 s is a **3.3% duty cycle**, so a total WAN blackout (the 03:02 Starlink firmware reboot) rendered as the same one-packet shape it alarmed on. Cured `dfb299dc`: fail 10%/concern 5%, `unclean_streak` derived from the EXISTING history (not a new streak file — that class freezes below threshold when the dir is unwritable), persistence asked of `concern` only, never `fail`/`unknown`. ⚠️ it had a TWIN one grep away — `path_trace.py` `LOSS_FLOOR_PCT=10.0` vs `DEFAULT_PROBES=10`, where the hop walk then blamed a NAMED router on one dropped probe (`1e69df92`). Fix a threshold, grep for its copies. ⚠️ **the bar was NOT the whole defect (2026-09-18)**: 80 h later the cure held (FAIL/day 9→1, `concern` reachable at last) yet **4 of the 6 remaining FAILs were ONE far target losing beside two reading 0.0%** — `classify` took `max()` over three INDEPENDENT endpoints (EU VPS, GitHub, Fastly CDN), so one host's blip claimed "loss beyond the ISP". Right quantity, wrong AGGREGATION; raising a threshold moves a hair trigger, it does not remove one. Cured `8c0eaed2`: a path verdict now needs far-target **agreement** — all measured losing = `transit`, some clean = new cause `endpoint` (named, `concern`, persistence-gated, traced), and `wan_autotrace.TRACEABLE_CAUSES` grew `endpoint` in the SAME commit (hfm #7). ⚠️ **the old test PINNED the false fire** — `far=(10.0, 0.0)` asserting FAIL/transit. **Quick check**: does the alarm aggregate INDEPENDENT sources a real fault would hit together? then `max()` is a single-source claim wearing a population's name

## Demoted from persistent_issues.md quick-tells — 2026-09-22

> Resolved 2026-07-21 (#4), guarded; body already indexed here. Demoted to keep the
> live file under MF012's cap when the install-audit blind-spot row landed.

| Symptom | Class / first move |
|---|---|
| a Meshtastic node reads UNHEARD while it is plainly alive | node-cache gap, not radio silence (#4, 2026-07-21) — `to_dict()` wrote `service_type`, `_load_cache()` dropped it; false UNHEARD against a node heard 7x/25h. Three defects were all needed (loader drop, `_merge_node` never refreshing `service_*`, once-recorded name PERMANENT). ⚠️ `rnprobe lxmf.propagation` is NOT a delivery test. Body in the archive |
| a mesh_bridge leg's radio is unplugged / renamed and nothing notices, while the gateway journal keeps printing `<PRESET>: connected` | the serial leg never subscribed to `meshtastic.connection.lost`, so its flag stayed True on a dead handle and the loop never reconnected (2026-09-27 operator DRILL: moc's SHORT_TURBO V3 pulled 08:36, first error 14:19, no page). Fixed in `gateway.mesh_bridge` (leg drops + WARNING `serial link LOST` + stats `link_lost` + 10 s reconnect backoff) and watched by `bridge_leg_down` (declared leg disconnected in every status block for 5 min). ⚠️ the probe only reads the gateway's line — against the PRE-fix gateway it read `clean` live; deploy both together. Quick check: `sudo journalctl -u meshforge-gateway \| grep -E 'serial link LOST\|Failed to forward to secondary'`. Prefer `/dev/serial/by-id/` for `serial_device` |
| a Meshtastic box's on-disk `nodes.proto` is days/weeks old and its nodes read "never heard", while the radio is plainly working | firmware autosave is CHANGE-driven, not time-driven (2026-09-27, moc2/moc3 frozen since 09-05): the journal says `Autosave skipped, no change(s) to save` — a node merely being heard again is not a change; only a NEW node/user is. Busy LongFast boxes add strangers hourly and save constantly; a quiet segment (SHORT_TURBO, ~7 nodes) never saves. The file is not a live picture — read the LIVE DB through the locked `MeshtasticConnection` (read-only), or the journal. ⚠️ A census of that file counts EMPTY SLOTS as "never heard" (1.1 KB for "200 nodes"). Stale fleet NAMES live in the busy boxes' DBs instead: a node that changes preset is never heard again there — remove it by id (`localNode.removeNode`), don't reset the DB (PKI keys + favorites) |
| a USB Heltec V3 fails `open()` with `EIO` / `cp210x_open - Unable to enable UART` (-110), then stops enumerating (`device not accepting address, error -71`, xHCI `invalid context state`), while USB V4s on the same host are clean | **a LiPo still attached to the V3** (2026-10-19, C21 lab box, operator-diagnosed): battery + USB power through an unreliable connection made the CP2102 path intermittent — 5 hangs across 2 V3s in one day, worsening to enumeration failure, `vcgencmd get_throttled`=0x0 throughout (blind to it). **First move**: pull the batteries, THEN reboot the host — the misbehaving device leaves the xHCI controller in a bad state that a replug alone did not clear. Both were done together, so which one cured it is not separated; the 24 h run is the soak |
| a radio's readback AGREES with a just-written config, yet it behaves as if on the old settings (deaf to its peer both ways) and is back on the old values after a restart | **the settings lived in RAM only** (2026-10-19, mpv4 / Heltec V4): a readback proves what the radio HOLDS, not what it RUNS or KEEPS — same class as the live "a radio setting REVERTS on restart" row. **Check**: restart the radio, read back again. `scripts/c21_bridge_run.py configure` now does readback → reboot → readback (`confirm_persisted`) |

### Demoted 2026-10-28 from the live tells (cured, to fit the Heltec v3 IA tell)

| Symptom | Class / first move |
|---|---|
| a MeshCore channel filter refuses EVERYTHING, every channel message reads as slot 0, or a message sent on Public logs as the private channel | **the wire's slot index is `channel_idx`; `from_meshcore` read `channel`, a key the library never sends** (2026-09-18; root cause found by the adversarial review, VERIFIED against the twin's live venv, meshcore_py 2.3.7 `reader.py`: CHANNEL_MSG_RECV sets `channel_idx` + `type` 'CHAN'/'PRIV', never `channel`/`is_channel`/`destination`). So `metadata['channel']` was ALWAYS 0 → the 09-18 index guard refused 100% (`8e9ac049` revert) — and the diagnosis that followed, "the channel is a NAME in the TEXT", was the FOURTH wrong assumption about this field: the text header is the sending node's NAME (`meshanchor p4: wx` from node "meshanchor p4"), which is why two cmds sent on PUBLIC logged `[ch:meshanchor]`. Cured MF `3bcc31b0` / MA `8540d7ec`: read `channel_idx`, `None` when absent (absent is unknown, never Public), ingress INFO line `MeshCore channel rx idx=<n> keys=[…]`, bridge tag `[ch:<idx>]`. ⚠️ **Do NOT revert MF's guard `8c5b5fee`** — an earlier version of this row said to, and named `8910c156`, which IS the ChannelPath seam it said to keep; the guard works once the index is real (inert on the 9 boxes only via `meshcore.enabled:false`). ⚠️ A fixture that fabricates `channel`/`is_channel` pins the author, not the wire — feed `reader.py`'s keys. **Quick check**: the daemon journal's `MeshCore channel rx idx=` line, or `grep -n channel_idx <venv>/meshcore/reader.py`. ⚠️ The oracle gate moved to the slot index in the same cure (MA `8457062e`; live-verified 09-20: Public refused) — a 09-20 note saying STILL OPEN was carried, not re-measured. Channel rx carries NO sender pubkey (a name is only a cooldown key); DMs carry `pubkey_prefix` |

---

## Tell rows — verbatim before the 2026-10-29 trim

> **Historical snapshot — SUPERSEDED by the live file.** Context trim phase 2c:
> the live table keeps symptom | class | quick check | trap; below is the WHOLE
> of `persistent_issues.md` as of `153cca7f`, byte for byte inside the `~~~~`
> fence, so every story, date and count the trim removed is still here. Facts in
> it (the fork baseline, the 40,000 cap) were true on that date only — for
> current state read the live file. Pinned by sha256 in
> `tests/test_persistent_issues_tells.py`.

~~~~markdown
# MeshForge Persistent Issues & Resolution Patterns

> **Purpose**: what is still LIVE, and the decision tells worth carrying in
> every conversation. NOT the history of what we fixed — that is the
> resolved-issue index in `persistent_issues_archive.md`.
> **Last audited**: 2026-08-05 — restructured; see the growth rule below.
>
> **Bloat guard**: lint rule MF012 (`scripts/lint.py --all`) fails when this
> file exceeds 40,000 chars. DO NOT raise the limit — the cap exists because
> this file is `@`-included into CLAUDE.md, so its cost is paid on EVERY
> conversation turn, forever, by every session.
>
> **Growth rule (2026-08-05, the structural fix).** This file is bounded by
> VALUE-PER-TURN, not by chronology. A newly-RESOLVED issue goes straight to
> the archive index — it does not land here first and get demoted later. Only
> two things earn a place here:
>   1. something still LIVE (unresolved, or a standing operating rule), or
>   2. a decision tell an operator would reach for at a terminal.
>
> Why the rule exists: the old model was "add here, demote the oldest when it
> trips", and it converged on a permanently-full file. On 2026-08-05 landing
> THREE entries required demoting NINE sections, and the resolved-issue index
> had grown to 17,534 chars — 44% of the file — describing only work that was
> already fixed AND guarded by lint rules and regression tests. Moving it out
> took the file from 48 chars of headroom to ~15,000. If you find yourself
> demoting to make room, the thing you are adding probably belongs in the
> archive too.
>
> **Nothing is deleted, only relocated**: `grep -n "#43"
> .claude/foundations/persistent_issues*.md` spans both files, and that glob
> is what tier-L's corpus indexes and what every "see persistent_issues.md
> Issue #N" comment in the tree resolves through.

---

## RNS / LXMF are MeshForge-owned forks (SSOT, 2026-05-30)

RNS and LXMF are now **hard forks owned by MeshForge** (`Nursedude/reticulum`,
`Nursedude/lxmf`), pinned in `requirements/rns.txt` by tag **and** SHA with a
`# MF-FORK-PIN` SSOT line; `scripts/rns_version_check.py` gates the fleet on the
`+mf.N` marker. Fleet baseline: **rns `1.3.8+mf.0` / lxmf `1.0.1+mf.1`** (rolled
2026-07-19, all 7 MeshForge boxes; the prior `1.2.5+mf.5`/`0.9.4+mf.0` baseline
rolled 2026-06-09). This is the meta-resolution for the entire
**rnsd-RPC fragility class** (#58/#61/#63/#68/#69/#72): fragility we used to work
*around* in `utils/rns_init.py` is now fixed *at the source*. The `+mf.1`→`+mf.5`
patch history (what each cure did, and which ones had to be RE-PORTED onto 1.3.8
rather than carried) is demoted to `persistent_issues_archive.md`.
⚠️ **Still a live operating rule**: do NOT rapid-cycle rnsd restarts fleet-wide —
a 15s-hang+SIGKILL plus slow rebind opens the `@rns` race window; mf.5 makes a
stranding self-healing (~30s outage), but space restarts and verify host-binding
before the next box anyway.

- **Wire-compat invariant (non-negotiable)**: never change crypto primitives
  (Ed25519/X25519/AES-256-CBC/Fernet) or the packet/announce/path-table wire
  format — that forks the *network*, not the code. Fork = maintenance + isolation.
- **Upstream tracking**: stock RNS ships off-GitHub now (Carrier Switch). To adopt
  a future release: `git merge <upstream-tag>` into `meshforge`, re-run Phase-1
  parity (version marker, rnsd ownership, gateway/map/tracer, **public-net interop
  proof**), canary one box, then fleet-roll. Full procedure in each fork's
  `FORK.md`; governance triggers (CVE-no-upstream / wire break / activity ceases)
  in [[project_upstream_dependency_governance_2026_05_29]].
- **1.3.8 / 1.0.1 merge arc — COMPLETE + FLEET-ROLLED 2026-07-19** (`50213071`
  roll, `72acf61e` SSOT bump). Full record:
  `.claude/research/rns_138_merge_eval_2026_07_16.md`. moc3 canary 07-17 →
  soak → per-box roll → SSOT bumped; all 7 boxes verified at the pin, both
  deliberate soak markers (moc3 `rns_version_drift`, moc4 `service_inactive
  rnsd`) cleared. Interop PROVEN 07-17 (cross-version LXMF round-trips:
  direct, public-transport-node, real-net tracer).
  **Findings worth carrying: (1) #72 NOT subsumed** — `_rpc_recv` re-ported
  onto the msgpack framing (21 sites). **(2) mf.4 re-ported, not carried** —
  RLock flaked LOG_EXTREME (A/B-proven; plain Lock, fallback re-log outside
  it). LXMF byte-identical, MF↔MA lockstep safe. **(3) A box has more RNS
  envs than the drift probe can see** — user site + root dist-packages +
  pipx venvs (nomadnet's was silently stock 1.1.4; kiai added a fifth class,
  root user-site). Roll EVERY env per box, together with rnsd.
- **MeshForge-side guards STAY** (`rns_init.py` probe, MF009/MF019 lint, watchdog
  `os._exit` backstop) as defense-in-depth — remove a backstop only after its
  in-library fix has held over a long soak.

See [[project_rns_fork_shipped_2026_05_30]] and
`.claude/plans/do-some-deep-research-delightful-dongarra.md`.

---

## Resolved issues — index moved to the archive (2026-08-05)

The chronological index of ~72 fully-resolved issues now lives in
`persistent_issues_archive.md`, beside the bodies it points at. It was 44% of
this file while describing only work already fixed AND guarded by lint rules +
regression tests — the lowest per-turn value in a file that loads every turn.

**Look one up**: `grep -n "#43" .claude/foundations/persistent_issues*.md`
(the glob covers both files, is what tier-L's corpus already indexes, and is
what every `see persistent_issues.md Issue #N` comment in the tree resolves
through).

### Quick diagnostic tells — the part worth loading every turn

Symptom you can see at a terminal → which class it is. Full bodies in the archive.

| Symptom | Class / first move |
|---|---|
| `[Errno 24]` or climbing fds on `:5000` | fd leak (#73) — restart `meshforge-map`, then find the leak |
| `rnstatus` hangs but the socket accepts | rnsd RPC wedge (#72) — `timeout 8 rnstatus >/dev/null \|\| echo wedged`; restart rnsd THEN its clients |
| `@rns/` listener owned by a non-rnsd process | namespace collision (#69) — `sudo ss -xnpl \| grep "@rns/"`; owner must be rnsd |
| RNS probe `indeterminate`/`clean` while `rnstatus` is healthy | probing a name this box doesn't serve (2026-08-05) — the ss owner must MATCH the watchdog's `instance_name resolved to` line |
| a disposition-collapse fix landed and the fleet went quiet | grep EVERY branch that reaches the same return, not just the one the incident came through (2026-08-09) — the 07-28 dups fix taught the *payload* branch to read the collector-cron declaration, curing every box that ANSWERS on `:5000`; the *transport* branch one line above kept the collapse, so moc3 (gateway-only, no map by design) stayed blind 12 more days. 7 of 8 boxes sharing a shape makes a partial fix look complete |
| a probe is blind on ONE box, clean on the other seven | ask what's DIFFERENT about that box's shape, not what's BROKEN on it (2026-08-09) — `rns_version_drift` blamed "service-user env unreadable" on moc4 for 12.3 days; moc4 is the one box with no `~/.local` (installs to `/usr/local/lib/python3.11/dist-packages`) and was sitting exactly ON the pin. Grep the probe's SIBLINGS: `probe_rns_env_coherence` had listed dist-packages all along and read `clean` on that box the whole time |
| a box pages `DOWN` but its own `uptime` says it never rebooted | you observed a PATH, not a box (2026-08-11) — ask what that box's ONLY route runs through, and whether it was being worked on. kiai reaches the manager solely via the tunnel alaula pins, so the 08-10 T1 drill's factory-reset of alaula produced 54 min of "Fleet box DOWN: kiai" about a box up 17 days. `fleet_offline_check.sh` now takes a per-box `via` dependency and pages **UNOBSERVABLE — state UNKNOWN** when the path is down too. ⚠️ Neither excuse nor exclude by default: a dependency that ANSWERS leaves the box implicated, and that page is real |
| a probe tells you to check a systemd unit, or blames another probe that "owns" it | check that unit EXISTS here FIRST (2026-08-09) — `synth_soak_degraded` said "check meshforge-synth-soak.timer" for 78 days on a box that has never had one; the artifacts were hand-fired lab runs. `systemctl --user status <unit>` → `could not be found`. Probe-side twin (2026-08-12, `32a6998e`): four classes sat `indeterminate` on meshanchor-server blaming "`service_inactive` owns that" for a meshtasticd with **no unit file** — nothing owned them, blind by construction, while `service_inactive` read `clean`. `systemctl show -p MainPID -p LoadState <unit>`: `LoadState=not-found` means the DETECTOR is the defect, and `absent` must read `inert`, never `indeterminate` |
| `systemctl --user is-enabled` says `enabled` but the unit isn't in `timers.target.wants` | enablement is a symlink under **ANY** `*.target.wants` (2026-08-09) — `meshanchor-map-restart.timer` lives in `default.target.wants` while declaring `WantedBy=timers.target`. A reader that opens one dir calls a live timer disabled. `ls ~/.config/systemd/user/*.target.wants/` |
| `:9443` web client deaf while RX is healthy | leaked `TCPInterface` starving PhoneAPI (#17/#75) — restart the map; honest RX record is `grep 'Received text msg'` |
| meshtasticd `/json/report` or `/json/nodes` 404 | ESP32-only, NEVER served by meshtasticd (#76) — not a fault |
| a NEW `http_local_unresponsive` | a NEW class — the GIL-serialization family (#70/#71) is closed by response caches |
| service `active` but its writes vanish | systemd sandbox path drift (#60) — check `ReadWritePaths=` vs where the code writes |
| meshtasticd moved off `:9443` after a HAT change | upstream overlay smuggled `Webserver: Port:` (#58) |
| a probe reports `indeterminate` for DAYS | it is a FINDING, not weather — and `inert` (absent by design) is a different claim (2026-08-05) |
| service crashloops after power loss with `OSError`/`InsufficientDataException` on a state file | zero-byte power-loss truncation (2026-08-27: 13 corpses fleet-wide post-Lala — 12 LXMF `*.ratchets`, 2 NUL jsonl lines). Quarantine the corpse, restart, announce. ⚠️ the gateway's steady-state error is `already registered destination` — scroll the journal to the FIRST failure after start; `quarantine_corrupt_ratchets()` self-heals the LXMF leg since `_rns_bridge_connection.py` 2026-08-27 |
| meshtasticd crashloops in ~300ms with `gpiod_line_request_reconfigure_lines: Assertion 'request' failed` right after "Final Tx power" | the SPI-HAT overlay claims a line the KERNEL already owns (2026-08-29 lehua/trixie: `CS: 8` vs spi0's CS0=GPIO8). Drop the CS line — spidev manages CS; check `/sys/kernel/debug/gpio` for the double-claim |
| a detector reports an age in the MILLIONS of minutes (29,806,174 min = 56.7 yr) | an absent-value sentinel leaked into the measurement domain (2026-09-02) — that number is `now - 0`, i.e. epoch. Go to the probe's fallback branch, not the subject: `nomadnet_silence_watch.py` ran `stat -c %Y <file> \|\| echo 0`, so "no logfile here" and "NomadNet died" rendered identically, and BOTH landed in the alarm state. ⚠️ the latch is worse than the number — those boxes never left `quiet`, so a REAL silence could no longer fire a transition. Absent-by-design must read `inert`, never the alarm |
| `uptime` disagrees with wtmp/`who -b`, or crons barely fire while cron is `active` | the clock ran days-stale through a WAN outage (RTC-less Pi: fake-hwclock restores stale time, NTP unreachable can't step it; moc4 ran ~8 days behind, 5 cron fires in 4 days). Wall-clock instruments (cron, verdict freshness, wtmp) all lie together; trust monotonic `uptime`. Fix class = LAN-internal NTP (see Starlink-resilience notes 2026-08-27) |
| a debounced probe reads `held by debounce` / `first sighting recorded` on EVERY tick for days while its condition is plainly present | its streak/baseline saver cannot WRITE (2026-09-02, falsifiability phase 2) — `/var/lib/meshforge` unwritable (#60 sandbox class) froze the streak at 1 below a debounce of 2, so `propagation_soak_degraded`, `synth_soak_degraded` and `history_write_stalled` could never fire; the reason named the symptom and hid the cause. THREE copies of one saver existed and only the parity copy had been cured (07-26) — when a mechanism is fixed, `grep` for its copies (hfm #5). Check the state path, not the subject: `sudo touch /var/lib/meshforge/.w && sudo rm /var/lib/meshforge/.w`. ⚠️ the measured half of that audit is `scripts/falsifiability_drill.py` — it kills each probe and reports which classes the suite would let die silently; re-run it, never carry its number |
| an advisory sweep says an apt-managed box carries N advisories, or `dpkg -l` shows a `+deb12uN` / `+deb13uN` / `ubuntuN.M` suffix | the distro backported the CVE without bumping the upstream version (2026-09-06: moc4 `urllib3 1.26.12-1+deb12u4` read as 8 advisories, 5 high — seven were in `changelog.Debian.gz`, the eighth Debian had triaged `ignored`). **Never pip over apt** — that is how the manager grew three cryptography dist-infos; the cure is apt + `unattended-upgrades` (ABSENT on 9 of 10 boxes that day, 35 pending security updates per trixie box). `dep_advisory_check.py` now tags `[apt <ver>]`, credits `distro-patched`, and takes an EXPIRING accept list for what the distro declines. ⚠️ the advisory DB does not normalise `_`→`-` (PyPI does): `prometheus_client` would read clean forever — canonicalise before asking |
| an RNS/RPC alarm (`rns_rpc_unresponsive`, cascade `rns_rpc_wedge`) fires and self-CLEARS inside one tick, or repeats at a FIXED minute past the hour | the detector timed a SUBPROCESS and named the SUBJECT (2026-09-08) — `rnstatus` is a fresh interpreter that imports RNS before it speaks one byte of RPC, so its wall time measures the BOX's CPU headroom. moc3: apt-daily-upgrade (61s CPU, 273 MB, 35 MB swap) tripped it while the gateway logged `rpc[rnsd.path_table_read] ok 0.000s` every 10s straight THROUGH the "wedge". moc: fired only at :07:51-:08:34, 50-72s after the `7 * * * *` kilo-matrix cron, 9x in 7 days, while the direct rnstatus probe fired ZERO times on that box. rnsd listens with a **zero-length accept backlog** (`Send-Q 0` on the `@rns/*/rpc` LISTEN row), so a concurrent connect queues in SYN-SENT correctly. **Quick check before touching rnsd**: `uptime` + `journalctl \| grep 'rpc\[rnsd\.'` during the alarm; sub-ms round trips = healthy. ⚠️ a wedge does NOT heal without a restart — self-clearing IS the tell. Cured `eb8a6529`/`a2827005` (MA `4a24b939`): N consecutive timeouts required (default 3, `MESHFORGE_RNS_RPC_CONFIRM_TICKS`), same-inode 0.4s re-sample for the SYN-SENT sampler, loadavg+PSI on the page. ⚠️ the false page's cure text was "restart rnsd" — the #69 race trigger |
| `ssh <name>` gets Permission denied and an unfamiliar host key, while a sibling name to the same address works | two NAMES sharing one NAT front, not one box with a broken config (2026-09-10, hap/moc1). **Quick check**: `ssh-keyscan -t ed25519 <a> <b>` — no auth attempted; an IDENTICAL fingerprint means one sshd, so the names are one endpoint. hap:22 and moc1:22 match (the front forwards :22 to moc1); hap:2222 is the hAP itself. ⚠️ Do NOT declare `via:` between them — the via probe is `ssh <via> true`, so it would consume the box it excuses and turn a real outage into UNOBSERVABLE forever (the 07-25 self-confirming class) |
| a condition reads RESOLVED while a live check says it is present — classically, N boxes show it active and one does not | the watcher's rate limiter ate the OBSERVATION (2026-09-02) — mini's engine `continue`d on cooldown BEFORE setting `currently_active`, with the key already in `matched_keys`, so a live condition returning inside its own cooldown sat matched-but-inactive; `brief.py`, `rollup.py` and `dreams.detect_persistent_active` all gate on that flag and read it RESOLVED for up to a full cooldown. Measured: moc3's federation backoff live and invisible on the federator for 14h under `cooldown_s=86400` while moc/moc1/moc2 showed it active. **Tell**: a same-condition disagreement BETWEEN boxes is per-box rule TIMING, not the subject — compare `last_fired_ts` against `cooldown_s`; do NOT restart the subject (moc3 is `role=gateway-only`, its map is off BY DESIGN, and starting it re-runs the 07-24 incident). 88 of 144 seeded rules carry cooldown ≥1h, four at 24h including `detector_blind_any`. Cured: cooldown rate-limits the ACTION only; an activation recorded under suppression is `announced=False`, emits `edge_up_suppressed`/`edge_down_suppressed` witnesses, and never pages a CLEAR for an alarm never raised. ⚠️ LIVE on every box whose mini is not yet rolled |
| a checker reports `in sync` / `clean` and its `--apply` then refuses to heal a corruption you PLANTED | it consumes the artifact it validates (2026-07-25, `gen_fleet_hosts.py --check`) — it read "what DNS says" via `getaddrinfo`, but nss answers from `/etc/hosts` FIRST, so it compared the generated block against ITSELF and the corrupt file WAS its notion of truth. ⚠️ 13 unit tests passed throughout: they mocked the exact layer that was broken, so only a LIVE drill exposed it. **Rule** (calibrated_claims #7 in checker form): *a checker must not consume the artifact it validates* — ask what input would make the detector and its subject DISAGREE, then feed it that. Recurs constantly: 2026-09-15 alone, a drift guard comparing two hardcodes it also declared, and a `pgrep -f pytest` preflight that counted itself |
| a fleet name resolves fine, matches the registry, and reaches the WRONG BOX | an AREDN front got REASSIGNED to a different node of ours (2026-09-11: bi-ecom vacated `.249`, volcano-hi-hap took it ~20 min later). `/etc/hosts` SHADOWS DNS, so the name is not unreachable — it is confidently wrong. `fleet_naming_drift_check` was structurally blind: its two inputs are `/etc/hosts` (getaddrinfo — nss `files` precedes `dns`) and the registry's `ip_fallback`, and BOTH went stale in the same event, so they agreed and it printed `OK: 14 hosts resolve+match registry`. **Quick check**: ask the address who it is — `curl -s http://<ip>:8080/a/status \| grep -oE 'WH6GXZ-6-[A-Z-]+'` — and match host keys; "it answers" is not "it is ours". Cured 2026-09-11: registry `ssh_port` + `expect_hostkey`, `fleet_naming_drift_check --verify-identity` hourly on the manager, seeded by `scripts/fleet_hostkey_stamp.py`. ⚠️ **`<alias>:22` is NOT the alias's own sshd on a shared front** — the stamper's collision guard caught TWO pairs live (hap↔moc1, lehua↔trdev); stamping without `ssh_port` records the neighbour's identity. Proof it can fail: `scripts/fleet_identity_drill.py` |
| a whole subnet of boxes reads unreachable after a router/uplink change, while each box's own uptime is days | the MANAGEMENT plane broke, not the boxes (2026-09-12). A router moved to BRIDGE keeps passing frames but stops ANSWERING, so every box holding that subnet's lease kept a valid-looking default route to a gateway that no longer exists — internet and federation dead, rnsd FINE. Two DHCP servers then shared one L2 domain and raced every lease, waking a box on the wrong subnet from its own fleet. **Quick check, ON the box**: `ping $(ip route show default \| awk '{print $3}')` — a dead gateway beside live on-wire neighbours is "no router", never "box down". ⚠️ `/etc/hosts` and DNS went stale in the SAME event so they AGREED; `gen_fleet_hosts.py --apply` would have re-baked the dead map and reported success (09-11's blindness at fleet scale). **What worked when every IPv4 assumption failed: IPv6 link-local** — `ping -6 -c4 -i 1 ff02::1%eth0`, then `ssh user@fe80::...%eth0` identifies a box with no DHCP, no router and no DNS. ⚠️ incomplete alone (one box ignored multicast; the ARP sweep caught it) — use both. The data plane is identity-addressed and survived; every observer we own speaks IP and lied at once. ⚠️ **The cure is ON the box, not in the other DHCP server** (09-13: moc4 taken by the rogue scope ONLY after its .86 renewal went UNANSWERED — a squatter fills a vacuum) — pin the registry address with `nmcli con mod ... ipv4.method manual`, mirroring a working box on that L2 for gateway/DNS. NM then persists a profile to `/etc/NetworkManager/system-connections/`, which is EMPTY while the box is on DHCP. Confirm from a box ON that segment and match `expect_hostkey` — reachable is not ours |
| meshtasticd cycles on `SX126x init result -2` / `No sx1262 radio`, intermittently, on a HAT that worked before | the 40-pin header is a MECHANICAL POWER contact, not a software fault (2026-09-14 lehua, 5 incidents/10 d; operator: *\"power was not adequately supplied to the hat, the slightest change tripped it\"* — failed standoff, cocked cantilever). **Discriminator**: a warm reboot NEVER helps (rails never drop) while a cold cut sometimes does, and it can recover unattended minutes after boot as the Pi warms. ⚠️ `vcgencmd get_throttled`=`0x0` is BLIND to the HAT's rail — it read clean through the failing boot; never rule power out with it. ⚠️ `is-active` is a FALSE GREEN while the unit cycles — read `NRestarts` + the init line. ⚠️ the antenna is a LEVER on that header: re-aiming it is a mounting event, re-verify `init result 0` after. Give the software layer ONE pass (spidev, bus, `CS:` line, GPIO claims), then go physical |
| an RNode's `rnstatus` `Rate` is not what its config's SF/BW give (SF7/250 kHz = 10.94 kbps), or TX grows while RX is flat at BOTH ends of one link | the radio reverted to its STORED defaults and rnsd never re-checks (2026-09-22 VolcanoAI: 585.94 bps = SF12 vs config SF7; moc3 deaf ~2 h). rnsd validates radio params only when it (re)opens the port. **Fix**: restart rnsd on that box, then check the `@rns/` owner; proof = the peer's RX rises by exactly this box's TX. ⚠️ `rf_leg_silent`'s cure text names only promiscuous. OPEN: what resets the board (4 serial drops 09-16→21, no USB event; reads `Battery … discharging`) |
| a Heltec **v3** RNode reads a steady `Intrfrnc −71 dBm` and its TX is slow or LOST while a v4 beside it is clean | **the v3 itself generates the −71; firmware interference-avoidance then holds its TX** (2026-10-28, two v3 units, bench A/B: IA on 9/20 delivered + delays to 26.7 s, IA off 20/20 ≤0.41 s; moc5's Airspy inches away saw 0.0% busy, no carriers). Upstream firmware applies the generic `rssi > floor+11` rule to the v3 and never re-learns a level above −83 dBm; only the v4 has an LNA branch. **Fix**: `rnodeconf <port> --config` → if `Interference avoidance : Enabled`, `rnodeconf <port> -X` (port free: stop rnsd via the ordered restart). LoRa DCD still applies. **Firmware fix** (bounded hold, IA can stay ON): `Nursedude/RNode_Firmware` `meshforge` `11d51d7`, accepted 40/40 on the portable v3. ⚠️ a fresh autoinstall reads Disabled (erased EEPROM); a once-configured v3 reads Enabled — read each unit, never assume. ⚠️ `Intrfrnc … N ago` is LAST-SEEN and survives a USB power cycle — filter by age |
| every node offline while meshtasticd logs RX (`num_online_nodes=0`) | started before NTP sync → clock rated Device, rx_time 0, lastHeard frozen (10-02 moc4, moc2). Restart once synced; gate `20-wait-for-ntp-sync.conf` |
| a radio's owner name is ANOTHER node's name — often a default like `Meshtastic 8d30` — with a `",` fragment, and the short name is that node's too | **the TUI "Set Owner/Node Name" dialog wrote it** (root-caused 2026-09-20): its pre-fill scanned the whole `meshtastic --info` output for any `longName` line, kept the LAST one (a stranger in the node list) and `strip('"')`-ed it, leaving `",`; one Enter on the "current" name sent it with `--set-owner`. The desktop box's radio lost its real name this way more than once; the fleet's node histories still show the aliases. Fixed: parse only the `Owner: <long> (<short>)` line, blank if absent, refuse a `"`. **Quick check**: `journalctl -u meshtasticd \| grep "Send owner"` — the name it announces; `/root/.portduino/default/prefs/device.proto` mtime = when the owner was last written |
| `meshtastic_install_audit.py` says OK while the watchdog pages `dep_install_fragmented` on the same box | **the audit sees only what its CALLER can read** (2026-09-22): run as the operator it cannot enumerate `/root/.local` (root's pipx venv / root user-site), while the watchdog runs as root and can. `sudo python3 scripts/meshtastic_install_audit.py` is the honest form; a roll script run as the operator misses the same class — roll root's copies with `sudo pipx` / `sudo pip --break-system-packages`. Also: the audit reads OK for copies ABOVE the floor, so upward drift (4 boxes carried unrecorded 2.7.10/2.7.11) is invisible to it |
| a radio setting REVERTS on restart | uncommitted edit txn (web client): TUI TX Power Truth → PENDING |
| our tooling says `Timeout while stopping <unit>` and the unit later reads `failed` and stays down | **the systemctl CLIENT timed out; the stop JOB outlived it and landed** (2026-09-29 F1: a 30 s client wait vs TimeoutStopSec 90 s/5 min). A client timeout is not the unit's state — `is-active` AFTER; an explicit stop during `deactivating` cancels `Restart=`. Cured in `hold_rns_clients`: wait the unit's own `TimeoutStopUSec`, re-ask, `release.ok` refuses while `not_stopped` |
| the radio publishes to an MQTT root nobody declared | `mqtt_root_drift` (#77) — compares the OBSERVED root in the meshtasticd journal (never queries the radio, #17) against `gateway.json` `mqtt_bridge.root_topic`; 2-tick. Fix: `meshtastic --host localhost --set mqtt.root <declared>` |
| `cron_verdict_stale` says a cron has been silent FOREVER (never ran) | since 2026-07-10 that page is REAL — the old log-cap false leg is fixed (`d0254dae`). It judges only `cron_verdict.sh`-wired crons (cadence x3, 2h floor) and reads `inert` when none are wired (#78) |
| a USER systemd unit crashloops and no probe ever says so | `probe_service_inactive` is structurally BLIND to user units (#82, 2026-07-21 — nomadnet crashlooped `NRestarts=7842` for 10 days, undetected). Check user units with `systemctl --user`, never plain `systemctl`; `probe_nomadnet_crashloop` closes that one gap, not the class |
| a boot-time unit dies on a network op while its OWN `ExecStartPre` guard reported `status=0/SUCCESS` | the guard gates on a NAME but the failure moved to ROUTABILITY (2026-09-17) — a 07-21 `getent hosts` bounded wait was silently DISARMED by the 07-25 `/etc/hosts` fleet block: `nsswitch` is `hosts: files ... dns`, so `getent` now succeeds **from a flat file with the NIC down**. It passed in ZERO seconds while ssh died the same second on `Network is unreachable` (was `Could not resolve hostname` in 07-21). **Tell**: a boot guard gating on a NAME is inert on any box carrying a static hosts block — gate on a TCP connect to the real peer instead. ⚠️ TWO CORRECT fixes disarmed each other, so neither commit looks wrong in isolation; ask at write time *what would still pass this check if the feature were dead?* |
| `@rns/<instance>` owned by a **non-rnsd pid** after a reboot | **#69 boot race — root-caused + cured 2026-09-19.** The readiness wait fired correctly and still lost, because it returned on the socket being **PRESENT, owned by anyone**: `check_rns_listener_owner` runs BEFORE the wait — at the one moment the socket is absent and the check is trivially satisfied — and nothing re-asked after. moc5: rnsd started 2.1s AFTER echo, **died on startup** (`status=255`; journal empty, traceback in `/etc/reticulum/logfile`) and was dead 08:17:51.98→08:17:57.15; both lab daemons resumed at 08:17:56 INSIDE that window and **satisfied each other's wait** — whichever RNS host-fallback put on the socket made the other log `listener appeared — joining as client`. 42 min, no RNS. Cure: the wait polls `_listener_owner_acceptable()` (present AND owner passes), so a transient squatter no longer ends it. ⚠️ **Check ownership AFTER the wait, not only before — a guard that verifies at the one moment the answer cannot be wrong verifies nothing.** ⚠️ **Read user-unit logs with `sudo journalctl _SYSTEMD_USER_UNIT=<unit>`** — plain `journalctl --user` returns "No journal files were found" and reads as data loss; that wrong method cost the first (wrong) root cause. **Check**: `sudo ss -xnpl \| grep "@rns/"` — owner MUST be `rnsd`. ⚠️ **Repair ORDER**: stop squatter → restart rnsd → start squatter. **The 255 = AutoInterface binding a still-`tentative` link-local** (`Errno 99`), root-caused 09-10 `becd34cb`; cure = drop-in `10-wait-for-ipv6-ll.conf`, which NO deploy script installs — VolcanoAI lacked it and crashed 09-26. Check: `ls /etc/systemd/system/rnsd.service.d/`. Fork layer: rns `1.3.8+mf.1` (tagged, not rolled). |
| Config Doctor / drift check says rnsd's configdir is "not determinable; assuming default resolution matches" | **the detector was blind to a NON-ROOT rnsd, not the box** (2026-09-28, meshanchor-server: unit `rnsd --service` + `User=` drop-in). An earlier row here said that rnsd "NEVER READ" `/etc/reticulum` and to add `--config` — FALSE: RNS (fork `Reticulum.py:257`) resolves `/etc/reticulum` FIRST for ANY uid when `/etc/reticulum/config` exists, then the SERVICE user's home. `_get_rnsd_effective_config` resolved only uid 0, so it ASSERTED a match instead of measuring one. Cured MF+MA (same commit pair): resolve RNS's order for rnsd's own uid; live on meshanchor-server `rnsd_default_unknown` → `rnsd_default /etc/reticulum aligned`. **Quick check**: `systemctl show rnsd -p ExecStart -p User` + `ls /etc/reticulum/config`. A missing `--config` is only a hazard if `/etc/reticulum/config` is absent |
| CI red on a commit that CANNOT have caused it (docs/comments only), or one interpreter leg failing alone | **re-run the LAST GREEN commit unchanged before believing it was you** (2026-09-20): `cfad33b2` green 21:46 → RED 04:55 on the 3.9 leg, byte-identical code, because the jobs installed BARE package names and pip resolved whatever was newest that minute. ⚠️ **the tell it is not one test's bug is that the VICTIM MOVES** — a constant failing CLASS with a changing member is a shared resource being stolen. Here `patch("utils.cascade_fingerprints.subprocess.run")` READS scoped and is not (`cfp.subprocess is subprocess` → True; a bare `import subprocess` patches the SHARED module object), and the probe holds it open across a 0.4s `ev.wait()`, so any other thread's `subprocess.run` ate a sample → `StopIteration`. ⚠️ **capture the baseline BEFORE re-running anything — a rerun REPLACES the prior attempt's log**; I destroyed the green baseline I was trying to diff against. Cured `d4cffeee` (thread-owned sampler) + `3fb72979` (`requirements/ci.txt`, one constant for three jobs, dry-run on MIN_PY). Transitive deps still float |
| fleet-wide name lookups ~75-90ms while an A-only query is ~1ms | the AAAA leg forwarding to the WAN (2026-07-25) — fleet names had NO AAAA and the upstream returns NODATA with no SOA, so resolved can never negative-cache it; resolution was coupled to internet reachability. Cured by the `/etc/hosts` block (`gen_fleet_hosts.py --apply`, hourly `fleet_hosts_drift` self-heal). ⚠️ cloud-init owns that file too and re-wipes the block on EVERY boot unless `manage_etc_hosts: localhost` is in **`/boot/firmware/user-data`** — a `cloud.cfg.d/` drop-in does NOT work. ⚠️ seed from live DNS, never the registry snapshot: this file SHADOWS DNS. Router-side DNS cannot supersede it (measured 07-26, don't re-open). Body in the archive |

⚠️ **Growth rule (this is the structural fix, 2026-08-05).** This file is
bounded by VALUE-PER-TURN, not chronology. A newly-resolved issue goes
STRAIGHT to the archive index — it does not land here first and get demoted
later. Only two things earn a place here: something still LIVE, or a decision
tell an operator would reach for at a terminal. Nine sections had to be demoted
in one day to land three entries before this rule existed.

---

## Development Checklist

Before committing, verify:

- [ ] No `Path.home()` — use `get_real_user_home()`
- [ ] Actionable error messages, appropriate log levels
- [ ] Services verified with `check_service()` before use
- [ ] `subprocess` calls have `timeout=` (MF004)
- [ ] Utilities from central location, not duplicated
- [ ] `safe_import` for external deps only; direct imports for first-party

---

## Quick Reference: Import Patterns

```python
# Paths
from utils.paths import get_real_user_home, get_real_username, MeshForgePaths, ReticulumPaths

# Settings / Logging
from utils.common import SettingsManager, CONFIG_DIR
from utils.logging_config import get_logger

# Service checks
from utils.service_check import check_service, check_port, ServiceState

# External deps (safe_import)
from utils.safe_import import safe_import
RNS, _HAS_RNS = safe_import('RNS')
_pub, _HAS_PUBSUB = safe_import('pubsub', 'pub')

# First-party — ALWAYS direct import
from utils.service_check import check_service
from utils.event_bus import emit_message
from gateway.rns_bridge import RNSMeshtasticBridge
```

**Test patching**: Patch `_HAS_*` flags directly, not `sys.modules`:
```python
@patch('gateway.rns_bridge._HAS_RNS', True)  # CORRECT
def test_rns(self): ...
```

---

## Issue #29: Regression Prevention System — ACTIVE

100+ hours of circular regressions led to this 4-layer prevention system.

### Layer 1: Lint Rules (`scripts/lint.py`)
| Rule | Catches |
|------|---------|
| MF007 | Direct `TCPInterface()` outside connection infrastructure |
| MF008 | Raw `systemctl` for service state (use `service_check`) |
| MF009 | `RNS.Reticulum()` without `configdir=` |
| MF010 | `time.sleep()` in daemon loops |
| MF014 | Operator-specific values (hostnames, personal email, `/home/<user>/`) — break repo portability |
| MF019 | `RNS.Reticulum()` constructed outside the chokepoint (use `open_reticulum()` from `utils.rns_init`; #68/#69) |
| MF021 | `subprocess`/`systemctl`/`os.system`/`Popen`/`shell=True` in mini-dudeai engine + built-in sources/actions (observation-only invariant; #79) |
| MF027 | `probe_*` except-handler returning None with no `note_disposition` witness — fail-dark, THE #80 class (build:fix doctrine 2026-07-29); pre-commit also prints the honest_failure_modes checklist when a commit adds `except` lines to monitor code |

### Layer 2: Regression Guard Tests (`tests/test_regression_guards.py`)
- `TestTCPConnectionContract` — No new direct TCPInterface
- `TestFromradioContract` — TX uses `send_text_direct()`
- `TestServiceCheckContract` — Service state via `check_service()` only
- `TestPathHomeContract` — No `Path.home()` violations
- `TestNoShellTrue` — No `shell=True` in subprocess
- `TestKnownServicesConsistency` — KNOWN_SERVICES stays correct
- `TestOperatorValueContract` — No operator-specific values in source/templates/scripts/docs (MF014)
- `TestRNSReticulumChokepoint` — `RNS.Reticulum()` constructed only in `utils/rns_init.py` (MF019; #68 fail-open / #69 fail-loud)

### Layer 3: Pre-Commit Hook (`.githooks/pre-commit`)
Setup: `git config core.hooksPath .githooks`

### Working With This System

**New file needs meshtasticd TCP:**
```python
# Short-lived:
from utils.connection_manager import MeshtasticConnection
with MeshtasticConnection() as conn:
    if conn: nodes = conn.nodes

# Long-lived:
from utils.meshtastic_connection import MESHTASTIC_CONNECTION_LOCK, wait_for_cooldown
if MESHTASTIC_CONNECTION_LOCK.acquire(timeout=10):
    wait_for_cooldown()
    interface = TCPInterface(hostname='localhost')
```

**Adding legitimate TCPInterface creation:**
1. Add to `ALLOWLISTED` in `TestTCPConnectionContract`
2. Add to `lock_aware_files` in lint.py MF007
3. Acquire `MESHTASTIC_CONNECTION_LOCK` before creating

---


## meshtasticd VSZ leak (firmware#10468) — pthread stacks stranded, USB-radio boxes only (2026-07-10)

Symptom: hundreds of GB of **virtual memory** (VSZ) with normal RSS — tens of
thousands of paired 8MB+64KB **anonymous mappings** in `/proc/<pid>/maps`.
Portduino meshtasticd on a **USB (CH341) radio** leaks one joinable 8 MB
pthread **thread stack** per interrupt cycle (~9/min): the CH341 poll thread
runs the RadioLib ISR on ITSELF, so `pinedio_deattach_interrupt`'s self-join
guard SKIPS the join and the stack strands (`pine64/libch341-spi-userspace`;
strace/gdb-pinned 07-10). Live: ~561 GB VSZ / 71k anon maps @ day 5 (Pi5+USB);
SPI-radio boxes clean. **FIXED UPSTREAM, NOT RELEASED (re-verified AT
SOURCE 2026-09-30).** Our `meshtastic/libch341-spi-userspace#2` MERGED
09-17 (+#3, #4); firmware `develop` pins `d85aceb7` (`pthread_detach` ×2)
since 09-19. No release carries it: `2.8.0.47db0e3` (09-01) pins `03bf505d`
(×0) and `master` pins pine64 `2e5ff751` (×0, one behind `b0694ec8`) — a
stock roll today REGRESSES the 4 USB boxes. Next release from `develop`:
grep its portduino.ini ch341 ref's `libpinedio-usb.c` for the detach first.
⚠️ **Do not roll meshtasticd**: 2.7.26.54e0d8d is STILL upstream `Latest`
(2026-06-24); the only newer build is a 2.8.0 *alpha* whose predecessor
`2.8.0.7239fe8` was **revoked** 08-30. meshtasticd is `apt-mark hold`ed on
all 9 boxes (re-verified 09-30). The OBS alpha repo (hand-added on 5 boxes;
MeshForge installs beta only) was disabled 09-30 → `*.disabled-20260930`, so
apt's candidate = the installed beta. Keep the hold anyway: beta moves too.

History: pine64 merged our detach as `b0694ec8` 07-19, but firmware had
moved to its OWN fork two days earlier (07-17), so it never carried over —
hence the port as fork PR#2. **Read the pinned source, never the version
string** — "2.8 is newer" is not "2.8 is fixed".

Cures: (1) patched builds on all 4 USB boxes (VolcanoAI/moc1/moc5/kiai) via
`/usr/local/sbin/meshtasticd-patched` + `50-canary-pinedio-fix.conf` drop-in;
rebuilt at 2.7.26 on 07-27, now pinning pine64 main `b0694ec8` (our fork no
longer needed). Recipe: `~/mtd-build/firmware` @ the release tag, swap the
portduino.ini ch341 pin, `pio run -e native` (~7 min Pi5 / ~26 min Pi4).
⚠️ **Two builds** — trixie links `libgpiod.so.3`, noble lacks it. ⚠️ **STASH
`.pio/libdeps/native/Pine libch341-spi Userspace library` first** — a stale
cache silently overrides the pin (07-27 it held the unsoaked PR#11 refactor);
verify by diffing the fetched source, then confirm `pthread_detach` inside
`pinedio_deattach_interrupt` via `objdump -d` BEFORE deploying.
(2) **weekly restart** band-aid `meshtasticd-restart.timer` STAYS until soak
proven (backstop-outlives-fix); (3) `probe_meshtasticd_vsz_leak` fires only
past the 768 GB weekly-restart envelope (leaking-but-managed stays silent).
Quick check: `wc -l /proc/<pid>/maps` — climbing over 30 min = leaking, flat
(≈8 stack pairs) = patched. ⚠️ `pgrep -x meshtasticd` MISSES the patched boxes
(comm is `meshtasticd-patched`); use `pgrep -f`. Detail:
[[project_updates_design_arc_2026_07_10]].

~~~~

## Row trimmed 2026-12-22, kept verbatim

| `memory_cap_engaged` on user-1000.slice: "UNRECLAIMABLE memory dominates" (anon+shmem) with PSI ~0 | **tmpfs `/tmp` is RAM** — session leftovers pin shmem (11-19: a dead review session's 2.07 GB of tree exports + mutant copies was the floor under 6 fires/day). **Check**: `du -xsm /tmp/* \| sort -rn \| head` (writers), then `/warmstart`'s 🧹 block (per-session breakdown; measures, never prescribes). ⚠️ the watchdog runs PrivateTmp — it can total /tmp, never list it. ⚠️ OPEN 11-19: 3,469 `/tmp/mf-host-fence-*` (789 MB, conftest sudo fence) still leak on some exit path — normal/`-x`/rc4/rc5/scratch-HOME runs do NOT reproduce <!-- tell: "UNRECLAIMABLE memory dominates" --> |
| a Heltec **v3** RNode reads a steady `Intrfrnc −71 dBm` and its TX is slow or LOST while a v4 beside it is clean | **the v3 itself makes the −71; interference avoidance then holds its TX** (10-28 bench: IA on 9/20 delivered, off 20/20). **Fix**: `rnodeconf <port> --config` → if `Interference avoidance : Enabled`, `rnodeconf <port> -X` (stop rnsd via the ordered restart first). Firmware fix (bounded hold, IA can stay on): `Nursedude/RNode_Firmware` `meshforge` `11d51d7`, accepted 40/40 and 60/60 (max = the 5 s cap, `5296b02c`). ⚠️ read each unit — a once-configured v3 reads Enabled. ⚠️ `Intrfrnc … N ago` is LAST-SEEN — filter by age <!-- tell: "Intrfrnc" --> |
| `ssh <name>` gets Permission denied and an unfamiliar host key, while a sibling name to the same address works | two NAMES sharing one NAT front, not one box with a broken config (2026-09-10, hap/moc1). **Quick check**: `ssh-keyscan -t ed25519 <a> <b>` — no auth attempted; an IDENTICAL fingerprint means one sshd, so the names are one endpoint. hap:22 and moc1:22 match (the front forwards :22 to moc1); hap:2222 is the hAP itself. ⚠️ Do NOT declare `via:` between them — the via probe is `ssh <via> true`, so it would consume the box it excuses and turn a real outage into UNOBSERVABLE forever (the 07-25 self-confirming class) <!-- tell: "REMOTE HOST IDENTIFICATION HAS CHANGED" --> |

## A private RNS message went out as a broadcast while the mesh radio was down (fixed 2026-12-23)

**Symptom**: a message an RNS user addressed to ONE mesh node (`@!aabbccdd …`, `@name …`, or a routed reply) reaches everyone on
the channel, raw, with no `[RNS:xxxx]` tag. **When**: it arrived while the meshtastic subsystem was marked down, or the send raised.
**Root cause**: both paths queued the RAW text (`_requeue_failed_message(msg, "meshtastic")`) before the receiver was worked out; the
row had no `destination`, and the radio sender reads no destination as everyone. Long messages were also cut, and an error after a send
that worked sent it again. **Fix**: work out the receiver first, then queue the chunks with it (`_process_rns_to_mesh(radio_down=True)`,
`_requeue_failed_chunks`); an error before the receiver is known is NOT retried and reads failed. Last step before the radio: a queued row with no
`destination` key, or a node id that cannot be read, is refused instead of sent to everyone. **Guard**:
`tests/test_rns_dm_stays_private.py` (incl. an AST scan: nothing may queue a raw message for the radio).
**Seen live?** moc + moc3 on 2026-12-23: 0 such rows in the queue, 0 send errors in 14 days of journal.
**Same shape, not reachable on MeshForge today**: an RNS message for one mesh node is also handed to MeshCore, which has no private
send here; MeshForge's MeshCore handler refuses to broadcast on a real radio. Check it in the MeshAnchor port.
**Known, small, left as is**: a queue write that raises part way through a long message lets the later parts go out before the first;
an error after the receiver is known but before the text is split is not retried; a full queue that takes only some parts still counts
as queued (the message itself reads failed); a decimal node id is read as hex.

## A mesh message sent twice within 2 minutes crosses to RNS only once (shown since 2026-12-23, still dropped)

**Symptom**: a person repeats a message ("Live aloha", 43 s apart, operator's live drill); the second never reaches RNS and, before
this fix, left no entry. **Root cause**: every broadcast bridged mesh→RNS arms the echo guard (`true_origin_loop_guard_window_sec`,
120 s) with sender + text, so a peer's untagged copy is not bridged again. A person repeating themselves looks the same.
**Now**: its own entry on Bridged messages ("not sent: same text from this sender N s ago"), stat `mesh_repeat_not_bridged`, and an
INFO line `Not bridged: same text from …`, without the text. **Guard**: `tests/test_repeat_is_shown.py`.
**Owed**: let real repeats through. Measure N for real echoes first (`journalctl -u meshforge-gateway | grep 'Not bridged: same text'`),
then shorten the window to cover them. A guessed shorter window can bring loops back.
**Known, small, left as is**: a node repeating one text without pause can push older entries off the screen (40 shown, 200 kept);
a locked delivery database holds the receive thread for up to 60 s per repeat; this box's own delivery heard back inside the window
of an earlier hand-off reads as a repeat; a packet delivered twice more than 60 s apart does too.
