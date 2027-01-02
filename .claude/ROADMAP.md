# MeshForge Roadmap — SSOT

> **Read this first if you are a new session.** This is the one roadmap. Per-box
> session notes (`~/.claude/plans/gateway-session-notes-*.md`) say what the last
> session was doing on that box. This file says where the domain is going and why.
> Owner: WH6GXZ (operator). Update it when a direction changes, not when a task ends.
> Last set: 2027-01-01: one domain, its projects, the village = `foundations/meshforge_ecosystem.md`. Niche: 11-13.

## What we are

**Purpose** (operator 2026-11-04): MeshForge is the honest seam between networks
that can't hear each other (Meshtastic, MeshCore, RNS, AREDN, MQTT, IP),
for community mesh operators, starting with Hawaiʻi. Every edge it bridges declares
what it keeps, loses and translates. Every message it carries ends as delivered,
dropped where and why, or unknown, never a silent "sent." Edges are added only
when they can meet that bar. A ham can run it without AI, and every AI that builds
it is held to the same truth.

**Direction** (operator 2026-11-11, adopted 11-13): "I don't want mass adoption …
I'm comfortable as a niche. I want to be best of class and it just works."
Stars, strangers and release cadence are not the yardstick. The stranger test
stays, with two subjects: a fresh model and a ham with no AI. The harness is a
deliberate second purpose. The niche is 1+1=2 (operator 11-13): one ham and an AI,
never a team of AIs and engineers.
Operator 2027-01-02: "it's just us - you, axio and me - our ui is what we have and the goal is to make it best in class ... being unique - this is the way".

- **RNS is the network stack and the hub.** Cross-mesh traffic goes RNS-first.
  Pairwise radio-to-radio bridges multiply into duplicates and false information.
- **One box with N radios is its own hub** (D1, 2026-10-18). On a single box the
  bridge holds one dedup table (no airtime budget yet), so radio-to-radio on that
  box does not multiply. This is the STANDALONE Meshtastic router and needs no
  RNS (`requirements/core.txt` carries none; `mesh_bridge.py` imports none).
  Across boxes or protocols, traffic stays RNS-first. Build it on
  `src/gateway/mesh_bridge.py`; the research prototype `mt_router` re-solves the
  loop guard, dedup, DMs and identity worse (review_provenance 2026-10-18).
  We own the RNS/LXMF forks (`requirements/rns.txt`, `MF-FORK-PIN`).
- **The bridge contract is `.claude/foundations/bridge_contract_matrix.md`**
  (2026-10-16): per edge, what is kept / lost / translated, and the test that
  pins it. Upstream versions are variables; that matrix is the constant.
  `CanonicalMessage` (`src/gateway/canonical_message.py`, byte-identical with
  MeshAnchor) is its shared type, but today only the MeshCore edges build it
  (matrix F8).
- **What it is, in four parts** (operator 11-13): STANDALONE (one box, one ham),
  FLEET (many boxes operated as one; ours: 11, read 11-13), an AI CO-PILOT (the
  harness that builds it; optional to every user) and OPEN SOURCE (GPL-3.0). The **ECOMM kit** (alaula router + kiai NOC) is the
  fleet folded into a box that runs with no WAN.
- **Built by a ham, for hams, engineers and off-grid builders.** Field-tested on our own
  fleet, through storms and WAN outages.
- **The END** a change must serve: *a message arrives*, or *the truth is told
  in-app*. Harness work names its END too (second purpose, 11-11).

## Why we win (be unique, not a feature list)

Competitor table: `research/landscape_2026_11_09.md` appendix (stale in parts — re-measure before quoting).

**What best in class means here:** the most honest multi-radio router: every
message accounted for, airtime respected, the truth told when we cannot see.
Not the best dashboard — MeshMonitor and MeshDash are ahead there, and we do
not compete on UI, SSO or API size. (Rows above from their own READMEs,
2026-10-18; re-check before quoting.) **The ONE thing (operator 11-10):** two
meshes that can't hear each other, joined, with the truth about each message.
Lead with that; RNS second, as how it scales across boxes. One sentence made
true, one screen (a message's life), one release. STOP: dashboard breadth, new
detectors without a product defect, new edges before the 2-leg bridge is honest
(`research/landscape_2026_11_04.md`, `landscape_2026_11_09.md`).

Our moat is **months of mesh operations**: real failures root-caused on real
radios and compiled into guards (`persistent_issues.md`). Source: research
artifact rev 4.4, <https://claude.ai/artifact/5wKgtARxZTss7Dsgwrh6Ep>.

## The central architecture gap — best available route

Measured 2026-10-01:
- `MessageRouter` (`src/gateway/message_routing.py`) decides by **rules and
  direction**, not by path quality.
- `utils/link_quality.py` scores links (SNR, RSSI, hops, age, loss), but **only
  the TUI reads it**.
- RNS takes the **newest announce, even over more hops, and its first copy heard**; link quality plays no part (source, 2027-01-02).
- R2c showed the cost: the moc3↔VolcanoAI RNode leg dies both ways during
  915 MHz interference bursts, and nothing upstream knows.

So the hub must **measure its legs** and choose among them. Link quality is one
input to best-available-route, not the goal by itself.

## 1.0 = these checks pass (set 2026-10-04, operator grilling)

**What 1.0 promises:** a stable contract AND a product a stranger (a fresh
model, or a ham with no AI) can run without us. **What it does NOT mean** (carried from the superseded 2026-01
`v1.0_roadmap.md`, still true): feature-complete (features come in 1.x),
bug-free (bugs get 1.0.x patches), or final (2.0 may break the contract). It covers the **STANDALONE** offering only. FLEET (and the ECOMM
kit) is the lab that produces the evidence; it gets its own milestone later.

**Why the gates look like this (measured 2026-10-04):** 22 stars, 0 forks, 21
unique human viewers in 14 days, **0 issues ever opened by anyone but the
operator**. Clone counts (5,071 / 985 unique in 14 d) are mostly our own CI and
cannot be separated. That is this repo: 3 people opened 6 on MeshAnchor. The
fleet and the lab are the only physical reality we have, and they are full of
our own config. So the gates make the lab stand in for the silent stranger.

**Path:** `1.0.0-rc1` when every gate below passes except the soak → the 30-day
soak runs ON rc1 → `1.0.0`. **No date.** Progress = N of 10 gates passing, each
by its check. This table is the record. Status is measured, never carried: re-run
the check before changing a cell.

**Release cadence (operator 2026-12-24):** when ready (~quarterly); deploys ~1/day, no gate. Tag X once fleet
ran X + later commits 7 days green; X ships as it ran + a "known
issues" list (12-01; 11-28 cherry-picks measured infeasible) — never HEAD; none → no release. Steps: `docs/compatibility.md`.

| # | Gate | Passes when | Check | Status (re-checked 11-14: 0 of 10) |
|---|---|---|---|---|
| 1 | **Contract frozen** | `CanonicalMessage` v1 (jointly with MeshAnchor), config formats, CLI entry points (`meshforge-launcher.sh`, `--profile`, `standalone.py`), and the REST endpoints our own consumers use are frozen. The REST doc is regenerated from code and test-pinned. NOT frozen: Python internals, TUI layout (the TUI is a surface, not an API). | `python3 scripts/parity_check.py` (exists) + `python3 scripts/rest_doc.py --check` / `tests/test_rest_doc.py` (exists, 10-22) | PARTIAL (10-22): parity enforced; REST index GENERATED + test-pinned (`6d6b4a0e`, 29 ghost endpoints removed). OWED: declaring the freeze itself (CanonicalMessage v1 with MA, config formats, CLI). 11-14: both checks rc 0 |
| 2 | **Config upgrades** | Auto-migrate with a backup; refuse LOUDLY on a config written by a newer version. Never silently reinterpret a file it does not understand. | migration test incl. a newer-version fixture (owed) | PARTIAL (10-05): **`gateway.json` MET** — `schema_version` stamped on save, newer/non-integer refused via `load_error` (save refuses, file untouched), first save over a legacy file keeps `gateway.json.pre-v1`; `tests/test_gateway_config_schema_version.py`. MeshAnchor twin MET (`1ca766af`). OWED: other config files (`deployment.json`, `noc.yaml`, settings) |
| 3 | **Per-leg delivery truth** (BIC-2) | No silent loss: every accepted message ends delivered, queued, or shown failed in-app. No false green: a leg-kill drill shows the leg down within N min (N from the detector cadence). 30-day soak on rc1. Rates are SHOWN, not gated (a rate measures RF weather, not software). | leg-kill drill (ran 10-31, PASS w/ deviation) + soak ledger (owed) | NOT MET (11-17): per-message view + rc1 soak owed |
| 4 | **No AI required** | Every gate passes with no API key and no Claude Code. AI features say plainly that they are not configured. | one stranger-drill run with no AI anywhere | PARTIAL 10-31 drill: says `no_key`; offline answers |
| 5 | **Stranger install drill** | VIRTUAL, every release: fresh image, README commands only, no dotfiles / hosts block / registry / AI. PHYSICAL, at rc1: one existing fleet board per supported type, clean user account + separate checkout (no wipe). Pass = the domain END (a message crosses mesh↔RNS and arrives; truth panes honest, incl. UNKNOWN), never "installer exit 0". | VIRTUAL: `gh workflow run stranger_drill.yml [-f installer_args=--client-only]` (observe mode); PHYSICAL: bare Pi 4 procedure (owed) | NOT MET (physical leg owed). VIRTUAL 12-01 HST: README gateway steps + mesh→RNS END **ARRIVED** bookworm + trixie (runs `46824852490`, `46826364412`; `validate_mesh_to_rns.py`; sim-radio + login stand-ins). RNS→mesh: fleet-run, NOT drilled |
| 6 | **Supported list = what gate 5 passed** | Pi 4 + Pi 5, Raspberry Pi OS bookworm / trixie 64-bit. Zero 2 W, Pi 3B, CM5 listed only if measured. Everything else "may work, untested", said so. | gate 5 results | NOT MET: boards are fleet-run, not installed from scratch (physical gate 5 owed); README + install.md now say so (DOC-HW, 11-04). Ubuntu 22.04 claim gone since `fd4617f0` |
| 7 | **No-radio `monitor` deployment** | A plain VM or non-Pi Debian host runs the `monitor` profile (MQTT + RNS over TCP, no LoRa) from the README alone. **No shipped container image** (D2, operator "your call — watch our overhead", 2026-10-18): an image is a second product (base-image CVEs, systemd + rnsd in a container, a second install path that drifts). Gateway / radio profiles stay hardware-only. | gate 5 virtual leg, run without a radio (the drill's throwaway systemd box stands in for the VM) | PARTIAL 10-31: installs; MQTT connects; traffic unproven |
| 8 | **Resource budget** | RAM + SD writes per day, per profile, on the smallest supported box: baseline recorded now, "no worse than baseline" at rc1. The hardware we have is the hardware for ~a year. | `scripts/resource_baseline.py` (10-31) | STALLED: t0 10-31, t1 11-01 13:05; no capture since (11-14) |
| 9 | **"Report a problem"** | TUI action writes a redacted diagnostic bundle (versions, service states, last errors; no keys, no IPs per MF015) + an issue template it points to. The only way a silent stranger's broken install becomes evidence. | redaction test that plants a key/IP and proves it absent (owed) | NOT MET |
| 10 | **Security** | Frontier pass: design-level NOW on the new surfaces (gate 9 redaction, gate 7 radio-less host exposure); full pass at rc1 on the shipping build. Zero open high findings at tag. | review_provenance row | NOT MET |

**Context, recorded not gated:** hardware supply is constrained and prices are
rising; the fleet's hardware is unlikely to change for ~a year, so virtual,
cloud and local deployment work matters more. The uConsole was lost in
shipping; **kiai** is the build-our-own alternative; the CM5 8 GB is
kept for a cyberdeck (op 12-30). When prices improve the operator will invest —
new boards join gate 6 only by passing gate 5.
**Bare-metal stranger box:** NO spare Pi 4 is on hand (operator 2026-12-28). Gate 5's
PHYSICAL leg is moc4 on a clean card (`plans/moc4_real_pi_test_2026_12_28.md`).
A stranger box stays off the fleet list, README-only.

**`malihini`** (operator 2026-10-04): the bare-metal stranger box — where, hardware, answer key, two install paths: `plans/malihini_stranger_box_2026_10_04.md`.

## Now / Next / Later

**How this list works** (roadmap cohesion, decided 2026-10-19 — Q-numbers in
`plans/roadmap_cohesion_proposal_2026_10_19.md`). This is the domain's ONLY list
of future work, for every repo. One line per item:
`- **ID** [repos] S|F|S+F [twin→MA|twin→MF] [maps:both] — title`, details
indented under it. IDs are stable and never reused. **Done leaves the list the
same day** as one provenance line `<ID> DONE <sha> — verdict`. **NOW is the
operator's**: only the operator moves items in or out; sessions may ADD to
NEXT / LATER with a reason and say so in the handoff. A "won't do" is proposed
with a reason and stays until the operator confirms. An item with `public:` +
`status:` appears in `docs/roadmap.md`, generated by `scripts/roadmap.py`
(`--check` is CI-pinned by `tests/test_roadmap.py`). Repos: MF meshforge ·
MA meshanchor · maps meshforge-maps · bot meshing_around_meshforge (the
companion client; no fleet box runs it) · meshbot the `Nursedude/meshing-around`
fork, branch `meshforge` (the LIVE routing bot on lehua; added 10-22) · fork
the RNS/LXMF forks. Offering: S standalone · F fleet.

### NOW

Operator's order. **Cut 12-16 until the v0.8.0 tag** (MAP-H back 12-21). Product share ≥ 50 % (`harness_share.py
--days 7`, logged in each handoff; a measure, not a gate; operator 11-14).

- **BIC-4** [MF][fork] S+F — our patches onto RNS 1.6.2, so current stock clients hear us, both ways. Gates v0.8.0 (op 12-29: first)
  Stock 1.6.2 cannot hear our 1.3.9. Provenance 12-29.
  On 1.6.2, nights PASS: moc5, moc2, moc4, kiai (01-02). NEXT: moc1, meshanchor-server, VolcanoAI, moc3, moc last; then pins (written, held) + tags, PUB-TEST.
  public: Prove MeshForge's pinned Reticulum talks to stock Reticulum in both directions on real radios.
  status: planned
- **REL-1** [MF] S — a release when ready (~quarterly): tag + a changelog a ham can read; each runs the gate-5 virtual drill (brief 42fbS7, 10-27)
  v0.8.0-beta = first GitHub Release (rule 3). No X now: `c5655659` retired (op 12-29). New X after BIC-4, then 7 days: `plans/rel1_v080_soak.md`.
  SD (op 12-20): v0.8.0-beta ships with the MEASURED SD write rate in known issues; 1-2 GB/day/box gates v0.8.1. Provenance 12-20.
  NEXT (op 12-17, after 3075baef re-trace): moc3 card-swap drill — clone→HE card, same-box check + runbook.
- **REAL-PI-1** [MF] S — a new user's install + upgrade on moc4, real radio, clean card, by the guide alone (op 12-28). Waits for the new X
  `plans/moc4_real_pi_test_2026_12_28.md` + `plans/moc4_real_pi_checklist_2026_12_28.md`
- **SEC-3** [MF][MA] S+F twin→MA — security slice gating REL-1's v0.8.0 tag (= gate 10): every high finding fixed or named in known issues
  Op 12-03 "go with your take in order"; absorbs SEC-2 + MQTT-SEC. Findings, order A→B→C: provenance 12-03.
  Bot chain DONE 12-24 (provenance 12-20). Security screen + radio off root DONE + drilled 12-25. Left: old root rnsd, orchestrator: `plans/off_root_2026_12_25.md`.
- **BIC-2** [MF][MA] S+F twin→MA — per-leg delivery truth, shown per message, UNKNOWN first-class (= 1.0 gate 3)
  Left: rc1 30-day soak. MA bridged legs deployed, live drill passed 12-26 (provenance). 11-10 scope: provenance § BIC-2.
  Observe before alarming: counters first, then a soak baseline (pass rule: gate 3).
  Counters, twin-fix list, INBOX-2 (folded 11-14, heard-by live 11-15), queue: provenance § BIC-2 / 11-16. Accept on the operator's phone, never on tests alone.
  12-20 folds: source label per field (Reported/Observed/Inferred/Unknown; heard by 0 = Unknown) + per-leg exporter counters (PROM-LEG). Provenance 12-20.
  public: For every message, MeshForge will say which network legs it crossed and whether each one delivered, failed, or cannot be seen.
  status: planned
- **MAP-H** [MF][MA] S+F twin→MA — map never draws healthy when blind; MA + maps catch up to MF
  MA exit drill passed 12-26 (provenance). Left: rnsd stop not drilled (#69), the maps repo; `plans/maps_audit_2026_11_06.md` § 12-21.

### NEXT

Cut from 60 rows to 21 (op 12-30). A new row takes the place of one; else it goes to LATER.

**Before the v0.8.0 tag**

- **PUB-TEST** [MF] F — one isolated client on a public RNS network, messages both ways with a stock client we do not run. BEFORE the v0.8.0 tag, after the whole fleet is on 1.6.2; ask before connecting (op 12-30); provenance 12-30
- **DRILL-END** [MF] S — both drills judge the map page and the logs, not "service active"; a planted failure each (op 12-28)
  Arrival judged since 12-29; map + logs judged since 12-30 (`scripts/drill_end.py`). Left: upgrade drill; reply direction; control tied to the first nonce.
- **REV-SEC** [MF][MA] S+F — non-author reads owed (security-relevant): BIC-3 N1–N3 (MF `security(web): BIC-3 non-author N1-N3` + MA); the 10-07 identity arc fixes (MF `fix(identity)` + MA); the :4403 LISTEN fix (MF `fix(radio)`; MA port decision open)
  Provenance § QUEUED 2026-10-15 ×3. `code-review medium <range>` from the main session.
- **SEC-KRN** [MF] F — kernel CVE-2026-98432 roll 2/9; order: provenance 11-13. Session-added.

**First after the tag: what a person at the keyboard notices**

- **REPLY-1** [MF][MA] S+F — FIRST after v0.8.0 (op 12-30): a broadcast never turns the next plain RNS message private unseen; the broadcast address answers unknown words; one TUI action allows an RNS sender both ways. Provenance 12-30
  Step 2, the next design after v0.8.0 (op 12-30), paper before code: the channel and private messages are separate conversations in NomadNet,
  one address each, so where you type decides who sees it. Same for a MeshCore channel. Open: two gateways must not show it twice; how users move over.
- **CFG-VERIFY** [MF] S — config saves read back what the radio stored. BUILT 12-30 (`utils/radio_config_write.py`): MQTT, broker apply, region, power, preset, template, replay. LEFT, named in `UNREAD_WRITERS`: channel name+key+role, owner, restore, old wizard; MA twin
- **INBOX-T** [MF] S+F — `/inbox` + leg-counter truth, F1–F13 (echo fold hides a stranger's row; one id in two terminal buckets): same doc §C–D. Before BIC-2's view. Session-added.
- **SD-SHOW** [MF][MA] S — the app shows this box's GB a day written, beside our measured figure for the same board. After v0.8.0 (op 12-30)
- **LOG-309** [MF] S — ICS-309 radio log from the inbox: each message received, delivered, failed or unknown. After v0.8.0 (op 12-30); provenance 12-30
- **WATCH-1** [MF] S+F — Watchkeeper + its web app Genesis Bench (the lab session builds both; we review releases) shown in MF: TUI pane + fleet line, then its GPS clock used (REACH-1). After LOG-309 (op 12-31, order agreed)
  Slices: `plans/watch1_bench_in_meshforge_2026_12_31.md`. No call for testers until stable (op 12-29)
  public: Watchkeeper, a small separate instrument that records time, power and climate, built to say what is missing rather than guess. The code is public; we are still testing it ourselves before asking others to build one: github.com/Nursedude/watchkeeper-genesis
  status: planned
- **REACH-1** [MF] S — who can I reach, and how do I know: last proven message per person, on the map; one storm check. After LOG-309 (op 12-30); provenance 12-30
- **NN-PRUNE** [MF] S+F — old gateway chats make NomadNet slow: delete after 30 days, automatically, and on demand in its menu; never chats with people. After v0.8.0 (op 12-31). Provenance 12-31
- **DOC-1** [MF][MA] S twin→MA — in-app how-tos, risky flows first
  `plans/doc1_in_app_howtos_2026_11_03.md`
  + provenance 12-21 GS-AUDIT
- **TUI-OWES** [MF][MA] S+F twin→MA — the TUI must not fall behind what we can do (hfm #11; operator 10-03). Open rows:
  #4 SDR, #6 RNS ingress pane (highest value) … #14: `plans/tui_owes_open_rows.md`. Read-only, local-box-only, 2 reviewers before first deploy.

**The bigger steps**

- **MOVE-1** [MF][MA] S+F — an old version that cannot be upgraded says so first; export, fresh install, import, same identities. After v0.8.0 (op 12-30): `plans/move1_comp1_2026_12_30.md`
- **MIG-1** [MF][MA] S+F — node identity on the PUBLIC KEY, not the node number (fw 2.8): census of stores keyed on node num. Op order 3, 12-03
- **BIC-6** [MF] S+F — best-available-route: the router uses measured leg health so a flaky RF leg cannot own paths (1.1, not a 1.0 gate)
  Breaker on the hand-off witness first (an rnsd wedge kills all cross-mesh traffic). Needs BIC-2's measurements.
  Design: `research/measured_routing_2026_12_29.md`. Step 1 only logs.
  public: Pick the best working route between meshes from measured link health, not from whichever announcement arrived first.
  status: planned
- **MON-1** [MF] S+F — fleet monitor `/monitor`, live 01-01 (op 01-01: in R8's place). Then: did messages arrive, dish history (UPL-1), R8's RF leg, WATCH-1's projects. List: `foundations/web_ui.md`.
  public: One web page that says in plain words how your boxes are, what it cannot see, and whether the radio link carries traffic.
  status: planned
- **Q-CLAIM** [MF][MA] S+F twin→MA — persistent-queue claim races (late `mark_failed`/`mark_delivered` resolve a row they no longer own); cure = per-claim token, grill first. `plans/q_claim_2026_10_23.md`
- **SEC-POS** [MF] S+F — security posture (op 12-02). `plans/restore1_secpos_2026_12_02.md`
- **OS-MOC4** [MF] F — moc4 bookworm → trixie, maybe as the new moc3, after the v0.8.0 tag, by 2027-03-31 (op 12-28): closes 8 advisories. `plans/os_moc4_trixie_2026_12_28.md`

### LATER

FROM NEXT 12-30 (operator "yes"; back only by taking a place there):

- **MAP-OFF** [MF][MA][maps] S+F twin→MA maps:both — the live map draws pins with no internet
  Slices 1 (libraries), 2 (coastline), 3 (maps saved to a file), 4 (line-of-sight notice, saved maps name gaps), 5 (page policy, 12-28), MF + MA. Left: maps repo; provenance 12-27, 12-28.
- **COMPUTE-1** [MF] S+F — distribute compute: VolcanoAI coordinates, radio-less workers compute, radios stay production; a result counts only for its tree + env (op 12-06)
  Phases 0-4, failover drill = END, evidence: provenance 12-06 COMPUTE-1.
  `compute_job.py suite`, both repos, on the TUI: built 12-25.
- **EVAL-PF** [MF][MA] F — planted-fault benchmark per model, END-graded: the evidence for the harness's second purpose (README "How it's built")
  CAPPED at slice 1 (op 11-14). ACCEPT + grilling: provenance 12-16 EVAL-PF (moved verbatim, MF012).
- **DOC-SHOW** [MF][MA] S twin→MA — README shows the product `plans/doc_show_grilling_2026_12_08.md`
- **DOC-HW-SIZE** [MF] S — Pi sizing, measured: `plans/doc_show_2026_11_30.md`
- **BOT-PLUGIN** [MF] S — bot plugin clones upstream, not our fork
- **MA-DIAG** [MA] S+F — MA meshcore public collect: failed ≠ empty `plans/ma_bread_2026_12_08.md`
- **BR-T2** [MF][MA] S+F twin→MA — `mesh_bridge` residuals after BR-T: provenance 12-21 BR-T2 (moved verbatim, MF012)
- **CATCHUP-1** [MF][MA] S+F — store-and-forward per box, set in the TUI: Meshtastic S&F (meshtasticd builds it, fw 2.8.3), MeshCore room server, LXMF propagation; digest for a returning node. OPEN operator call vs shelved propagation; BR-T2 #3 first. Provenance 12-08
- **AUTO-1** [MF] S — set Meshtastic `is_automation` on every bot, alert and Pilina send (MeshMonitor ignores flagged senders on new rules). Provenance 12-08
- **MC-119** [MA] S+F — MeshCore fw 1.19.0 vs MA's pinned `meshcore==2.3.7` (PyPI 2.3.24): read companion-protocol changes, parity vs a stock 1.19 companion. Provenance 12-08
- **R2** [MF][MA] F — moc3 antenna baseline → swap (it stays SMALL) → repeat R2 with n≥5 per size, interference logged on every run
  RNode pair moc3↔VolcanoAI, RNode-only path, operator present, baseline first, a control that can fail. Method: provenance 12-30. Reminder `rnode-pair-measure-r2`. Feeds R8.
- **BIC-15** [MF][MA] S+F twin→MA — operator line: an LXMF address with an allowlisted read-only oracle + pages over RNS
  CODE LANDED 10-14, OFF everywhere (unreadable identity quarantined, never recreated). Gate-10 PASS `578bcbdf`; pane read PASS-with-notes `bd5141d3`. OWED before any box enables it: those notes + 4-leg live acceptance on one box. Spec `.claude/plans/bic15_operator_line_2026_10_14.md`.
- **POS-4** [MF] F — fleet posture P4: UPS auto-trigger (posture by REASON, `plans/fleet_posture_controls_2026_10_05.md`)
  Waits for cabling (operator 10-05). Physics + power map: provenance 2026-11-14 (moved verbatim, MF012).
- **NRG** [MF][MA] S+F twin→MA — NOC read grant + `box_truth/v1` export: any center reads any box once the box GRANTS it a restricted ssh key (`restrict,command=<export>`)
  Spec `plans/noc_read_grant_2026_10_13.md` (grilled Q1–Q18). NEXT = non-author pass on step 2, then 3–8; then MA port + TUI both apps, minor bump BOTH. Adds `box_truth/v1` to gate 1. Accept: MA `/fleet` 8/8 with moc3 `ssh_spool`; `ssh -i <noc key> moc3 bash` returns JSON, never a shell.
  public: A central MeshForge or MeshAnchor can read the status of any box you grant, through a key that can only export status, never open a shell.
  status: planned
- **R4** [MA][MF] S+F twin→MF — RNS over MeshCore (R3 decided GO 10-05): radio ownership solved in the MA supervisor, then the SMCI transport
  Candidate `afit21/Reticulum-Smart-MeshCore-Interface` 1.0.0; lands MA-first (its radio), contract shared; R5 containment BEFORE it ships to anyone. Reminder `smci-gates-r4-r5` (paused to 12-14; decide by a WRITTEN test: GO only with a named adopter or a live SMCI upstream, else park R3/R4/R6).
- **ORC-1** [MF] S+F — oracle-leg residuals: (1) id-less fallback dedup — decide from the gateway journal (recipe: provenance 2026-11-14, moved verbatim, MF012); (3) reply channel by name (low); a real multi-hop query via moc3's tap after a reconnect is unwitnessed. Reminder `oracle-leg-hardening-arc-2026-07-05`. (4) tap is fromId-first → `wire_ids`.
- **ECOMM** [MF] F — ECOMM kit (OpenWrt One + USB MeshToad + Starlink Mini) hot-swap made real (operator 09-15: in and out of the fleet). Reminder `ecomm-kit-hotswap-posture`.
- **REMOTE-1** [MF][MA] S+F twin→MA — optional remote access, own devices only, OFF by default, the TUI says on or off. After v0.8.0 (op 12-31). Provenance 12-31
- **DET-WEDGE** [MF] F — `probe_lxmf_process_wedge` (`watchdog_probes_rns.py`) calls a lab load-run's own transient `unix_wait_for_peer` an rnsd wedge, and its cure text says "restart rnsd" (the #69 race; 10-22, moc); cure: same appendix.
  OWED: no `main_thread_wedge` fire at moc :08 / moc3 :x0 through 10-30; the unit leg `probe_main_thread_wedge` still judges one snapshot.
- **GATE-REPLAY** [MF] S — every PreToolUse gate replays real traffic before/after through ONE harness (`bench_guard_replay` generalised, not copied; loop_gate, privacy, provenance check join it); counts first, alert after a soak. REPLACES per-gate replay tools (op 11-18)
- **CS-1** [MA][MF] S+F twin→MF — MeshCore observer on meshanchor-server: companion 0x88 → meshcoretomqtt shape → local mosquitto → OUR CoreScope (upstream image, pinned) AND corescope.hawaiimesh.net (outward leg default OFF, TUI-switched); MOC reads CoreScope's API, never rebuilds its UI; MA TUI add/remove (op 11-18: both, no co-dependence). Replaces MC-OBS/HI-OBS/CS-READ (`research/landscape_2026_11_04.md`)
- **LOG-1** [MF][MA] S+F — the first `get_logger()` in a process clears root handlers a host configured another way (`setup_logging` `_initialized` guard). Provenance § QUEUED 2026-10-18.
- **SEC-URL3** [MF] F — urllib3 GHSA-vxq7/8988, apt copies (moc2, lehua, moc4): ACCEPTED to 2027-01-31 (`dep_advisory_accepted`).
- **PARITY-1** [MF][MA] S+F — copy, then match or beat (operator 11-11): each copied feature ships with a parity test against the reference, on the SAME radios + traffic. References run in the lab only. List: provenance 12-30
- **TRUTH-1** [MF][MA][maps][bot] S+F maps:both — claimed / wired / proven per capability, every part. Unproven = says so in-app. Grill first. First slice = the half-done fence (operator 11-14): an in-app "unproven" label from `capability_index`. Detail: provenance 12-30
  + provenance 12-21 GS-AUDIT
- **BT-USER** [MF][MA] F — `box_truth` reads SYSTEM units only (`systemctl show meshforge-*.service`, no `--user`): a user-scope unit (mini, dream, echo) is invisible to every NOC read. Session-added 11-13 (EVAL-PF Q14).
- **PUB-LINK** [MF] S+F — optional link to a public RNS network, OFF by default, one border box. After v0.8.0, once sender rules + an announce filter are tested (op 12-30); provenance 12-30
- **TRH-1** [MF] S — traceroute history on the web map: the data is in `traceroute_history.db`, TUI-only today (capabilities: Live NOC map)
- **BASE-1** [MF][MA] S+F — ONE repo, MeshAnchor = an install profile (end-state (b), operator 11-14; was "shared base, two repos")
  Stage 1 `app_identity` twin; 2 HAM+BOT flags; 3+ after v0.8.0-beta, gateway last; merge needs operator words. Evidence + open Qs: `plans/base1_one_repo_2026_11_14.md`
- **DAI-0** [MF] S — `offline_oracle.py` corpus reads the operator's `~/.claude/.../memory` (VERIFIED 11-11): a public corpus first
- **CLAW-1** [MF] S+F — DudeClaw: honest 24/7 RF witnesses, fleet then one ham: `plans/claw1_grilling_2026_11_11.md`
- **PATIENT-1** [MF] S+F — `kumu`, the patient: moc3's old Pi 3B, broken on purpose, Watchkeeper as witness (op 12-28 "yes"). After the tag + moc3 swap. `plans/patient_box_2026_12_28.md`
- **MQTT-ARCH** [MF] S+F — local broker per box, kiai the one public uplink (op 11-17): `plans/mqtt_arch_2026_11_17.md`
- **SRC-1** [MF] S — repo is SoT, pages are the library's dated views (op 11-16/11-18): extend loop_gate TOPIC — source@sha + stale check, generated pages, catalog, `library_publish.py`. `plans/src1_library_2026_11_18.md`
  +11-17 (op): stamps both ways, stale derived from the sha; each page finding gets adopt/refute/drop. `audits/artifact_audit_2026_11_17.md`
- **CI-2** [MF] S — shard the suite ONLY if `Test Suite` > 30 min again (26.7 after CI-1); add the missing 3.13 leg; never a cap raise. `plans/ci_suite_cost_2026_11_18.md`
- **CLK-1** [MF] S+F — meshtasticd re-rates its clock after a fail-open boot, no human (4 hits in 47 d)
  Shipped `e0cf00b8`, armed on 9/9 radios 12-25. Left: one real late-clock boot seen cured. `plans/clk1_ntp_rerate_2026_11_18.md`
  public: After a boot without network time, MeshForge restarts the radio service once the clock syncs, so the node list never freezes.
  status: planned
- **FW28-0** [MF] S — 2 m / fw 2.8 / sensors Phase 0, no new edge (artifact S3q4BVaULGGQbRFYvsaWAV): amateur band view hides 2 m; slot formula lacks ham padding. Red first. ⚠️ Never roll 2.8.2 without upstream #12337. Library held below 2.8 since 12-30 (`requirements/core.txt`). Rest: provenance 12-30
- **INST-1** [MF] S — the installer reads the box's role. BUILT 12-30 (`install_noc.sh --role`, or the saved one): map, mosquitto, watchdog, meshtasticd, RNS; no role = as before. No role = no watchdog, it runs as root (12-30); look again once it does not
  + journald drop-in only via `update.sh` (10-22): provenance 12-08 (moved verbatim).
- **COMP-1** [MF][MA] F — one small part in compiled code, beside the Python one, for a measured gain. After MOVE-1 (op 12-30); same plan

- **STABLE-1** [MF] S — a stable branch that moves only at releases, after v0.8.0 (op 12-28)
- **SER-TX** [MF] S+F — RNS→mesh via a meshtasticd-less USB node on mesh_bridge's serial leg; why/END: provenance 12-19

PRUNED from NEXT 11-14 (operator: no ID-named commit ≥30 d; revisit 12-04):

- **TK-1** [MF][MA] S+F twin→MA — typed tri-state on the truth path: `Seen | Unobservable | Failed`, no default collapse, mypy-exhaustive
  ADR `plans/adr_truth_kernel_2026_10_02.md` (measured: 23% of 128 incidents, κ 0.91). First `hs_substrate_skew`, `watchdog_probe_core`, `rns_init`, `service_check`. Every truth-path check also ships one test that feeds an input where check and subject DISAGREE (F_SHARED = 27%). Compiled rewrite REJECTED (2%); compiled kernel not now (scope 10/23).
- **PQ-1** [MF][MA] S+F — crypto inventory (a MIG-1 column) + IP-side checks: SSH kex per box, MQTT/cloud TLS groups, backup cipher, channel key lengths, signed tags (NIST IR 8547). Provenance 12-08
- **POS-5** [MF] F — dormant posture: the remaining consumers. Reminder `dormant-posture-consumers-remaining`.
- **ADDR-1** [MF][MA] S+F twin→MA — Mesh→RNS `@address`: a mesh user can START a private conversation (GRILL before build)
  A DM to the gateway starting `@<name|hash-prefix> <text>` resolves to EXACTLY ONE RNS destination and goes as one private LXMF send that opens the session; no match / ambiguous → refuse + on-air notice, never a fan-out. Open: name source + collision rule; syntax clash with MeshCore's `@contact` and the bridged-text `@` parse; peer-GATEWAY hashes addressable (default no); 200-byte budget; MA parity. Accept: handheld DM `@<known name> hi` → arrives at exactly that inbox, reply comes back as a DM; `@<unknown>` → notice, nothing sent.
  public: Let a mesh radio user start a private conversation with someone on Reticulum by name.
  status: planned
- **DEDUP-SUB** [MF][MA] F twin→MA — cross-gateway coordination-substrate suppression (the arc that actually SUPPRESSES the live cross-gateway dup that dedup STEP 6 proved). Reminder `dedup-coordination-substrate-arc` (blocked, 10-30).
- **RPCK** [MF] F — rpc_key wizard live break-and-recover on moc4 (operator present, no roll in flight, space rnsd restarts #69). Reminder `rpc-key-break-test`.
- **PULSE** [MF][MA] S+F twin→MA — traffic_pulse residual defects #4, #6 to #11 (reviewer B, tri-state adopter #3): stale or unseen data drawn as fresh. List: provenance 12-30
- **UNIT-1** [MF][MA] S+F twin→MA — unit-file follow-ups from the 10-21 trap fix and four review rounds
  Detail: provenance 12-08 (moved verbatim, MF012).
- **ENR-1** [MF] F — `fleet_sync` mini enrollment: a box whose mini never ran gets no `mini_dudeai.env` and no live rules file (seeded by hand on the lab). One enrollment script, test-first.
- **MC-Q** [MA] S+F — MeshCore ingress `queue.Full` paths (meshcore_handler ~708/~879) WARN per message, uncounted — MA sibling of MF `ff94052a`.
- **GIT-OWN** [MA] F — find the writer that leaves root-owned objects in meshanchor-server's `/opt/meshanchor/.git` (fleet_pull `HEALED(46)` after 10-19 — re-poisoned every deploy is not clean).
- **CRONF** [MF] F — `cron_verdict_freshness.sh` reader passes: still open — the operator's call on #5 (an unanswered remote box under OK). Reminder `cron-freshness-fourth-pass` (11-03).
- **MAPS-AUD** [MF] S+F — deferred findings from the 07-05 maps-domain QA audit (44 found, ~30 fixed). Reminder `maps-audit-hardening-2026-07-05` (10-28).
- **FLEET-S1** [MF][MA] S+F twin→MA — `/fleet` slice 1 + witness-test residuals, "not fixed, by choice" across review rounds 1–6 (10-20/21)
  Detail: provenance 12-08 (moved verbatim, MF012).
- **CONNECT-1** [MF] S+F — "How to connect" card (TUI + /fleet): our RNS TCP transport endpoint, network name, propagation-node address, allowlist posture — what a new Sideband / MeshChatX / NomadNet user needs (operator 10-21 "queue 1")
  public: A screen that tells a new Reticulum user exactly how to connect to your node.
  status: planned
  + provenance 12-21 GS-AUDIT
- **DET-CFD** [MF][MA] S+F twin→MA — `channel_feed_dark` reads "dark" for a channel that was never uplinked — fix test-first (detector finding 10-14)
- **CAP-1** [MF][MA] S+F twin→MA — capture / topology truth residuals (09-26): dead TUI Export, unproven dedupe, a flaky wall-clock test, MA twin gaps. List: provenance 12-30
  Provenance § QUEUED 2026-09-26 ×4.
- **MAPV-1** [MF][MA] S+F — operator call (09-26): meshanchor-server `/api/nodes/directory` serves ~50k world MeshCore features and the dev box federates them into a 29.8 MB `/api/nodes/geojson` (46 in Hawaii) — region-filter at the source or at federation
- **REV-0925** [MF][MA][maps] S+F maps:both — finish the non-author read of the 09-25 messaging/RNS/map range; ranges + what is read: provenance § QUEUED 2026-09-25 / 12-20.
- **M2R-MA** [MA] S+F — MA port of M→R accounting (no attempted/delivered/dropped triplet in MA) + the monotonic dedup (mesh_bridge :358/:772/:1077, mqtt_bridge_handler :1024; heartbeat/EAS twins unchecked); MF leads
- **AUDIT-1018** [MF][MA][maps] S+F maps:both — domain-audit residuals (10-18): 3 OPERATOR decisions (Substack link, moc5+kiai maps unit, #151 F4) + 2 design tasks (MeshCore udev rule, maps `/api/core-health` surface): provenance 12-20.

- **BIC-13** [MF] S+F — HOLD per-box CA + `wss://` (13b/c)
  A CA install per phone, an unexplained wss handshake stall, a large surface. Revisit only when outside users (BIC-14) ask for an installed app.
- **M1** [MF] S — mesh-issue rules for the *user's* mesh (MeshMonitor M1), with one thresholds file and a test that forbids harmful advice
  LATER: thresholds must be MEASURED first (BIC-2 soak, 25% knee). Candidates 12-20: LOC-TRUST, FOREIGN-LORA, TRH-1; provenance 12-20.
  public: Plain-language advice about problems on your own mesh, from one reviewed set of rules.
  status: planned
- **M5** [MF] S — the no-radio `monitor` profile on a plain VM / Debian host (= 1.0 gate 7; a VM install, NOT a container — D2, 2026-10-18); an OpenAPI spec over the map service
  public: Run MeshForge's monitoring on a plain Debian machine or VM with no radio attached.
  status: planned
- **M2** [MF][MA] S+F — virtual-node / one-owner-many-clients for the radio (R3 is GO)
- **R5** [MF][MA][fork] S+F twin→MA — contain rnsd plugins regardless of R3: a deploy-time manifest of what rnsd auto-loads from `interfaces/`, and an import failure must not kill rnsd (the moc3 zombie-plugin class). Reminder `smci-gates-r4-r5`.
- **R7** [MF][MA] S+F — RF-window capture header: every RF measurement window starts with an effective-settings snapshot (rate, SF/BW/CR, noise, interference) — the 09-22 stored-params reversion would have shown in one. Rides R8.
- **M4** [MF][MA] S+F — bots back off on a busy channel: oracle/echo responders gate on the radio's reported channel utilisation
  public: Automatic responders wait when the radio channel is busy.
  status: planned
- **M6** [MF][MA] S+F — pin wire formats to real bytes: fixtures generated from the installed library, never hand-written keys (the 09-18 `channel_idx` class)
- **R6** [fork] S offer-back — to SMCI: findings, operator reports.
- **RNS-UP** [fork] S offer-back — 3 fixes stock 1.5.7 lacks (mf.2 gateway KeyError, mf.3/4 `@rns` detach, mf.11 `rpc_listener`) + RNode v3 IA hold: findings, operator reports (no AI code)
- **M2R-WAKE** [MF][MA] S+F twin→MA — wake-on-announce: make a returning peer's deferred M→R rows due at once — only if the 6f soak shows the ≤5 min cap matters. Provenance 12-29.
- **JSONL** [MF][MA] S+F twin→MA — ONE append-only JSONL posture, `utils/jsonl_io.py`; move every copy onto it (`mini_dudeai/history.py`, `scripts/sdr_interference.py`, …) (operator 09-24 "queue B").
- **HX-INERT** [MF][MA] S+F twin→MA — the inert-tier CUT (operator 10-22 "your call": keep, reframed): measure every detector class's disposition on every box; a class `inert` on ALL boxes is cut (with its tests + docs), a class `clean` anywhere is kept — the footprint rule (`clean` everywhere = KEEP, `inert` everywhere = CUT); removal only, never a new instrument
- **BOT-HW** [bot] S — verify the companion client on real radios: serial (USB disconnect/reconnect, T-Beam / T-Echo / Heltec, baud detection), TCP to meshtasticd (local + remote), MQTT (public-broker flow end to end, topic parsing, custom brokers), BLE (Linux + Pi discovery, pairing lifecycle, several devices)
  public: The meshing_around_meshforge companion client (terminal UI over USB, TCP, MQTT or Bluetooth) needs testing on real radios.
  status: testing
  help: any Meshtastic radio over USB, TCP, MQTT or Bluetooth — connect the client, then unplug and replug or drop the network, and report what it showed
- **BOT-DATA** [bot] S — client data-model checks owed. Detail: provenance 12-29
- **BOT-TUI** [bot] S — client TUI checks owed. Detail: provenance 12-29
- **BOT-NOTIFY** [bot] S — notification checks owed (code exists): Gmail + custom SMTP, rate limiting, quiet hours, SMS via email gateways / Twilio / HTTP gateway, phone-number validation — needs accounts we do not run
  public: Email and SMS alerts from the companion client need testing with real mail and SMS providers.
  status: testing
  help: an SMTP account or an SMS gateway you already use — send a test alert, check rate limiting and quiet hours, and report what arrived
- **BOT-CFG** [bot] S — client config checks owed. Detail: provenance 12-29
- **BOT-UP** [bot] S — upstream parity. Detail: provenance 12-29
- **HX-UNIT** [MF][MA] F — the unit-file divergence layer (queued 10-06): option B (`fleet_sync` REPORTS effective `systemctl show` vs the template's key directives, changes nothing). Partly answered by the 10-21 per-unit-name audit + TUI pane; remaining = the effective-directive diff.
- **MOB-1** [MF] S — the phone BROWSER is the client (no app; Sideband is Android-only): iPhone Safari pass on every user surface (`/inbox` OK 10-21)
- **ALERT-1** [MF] S — Apprise as an optional alert sink beside ntfy (`safe_import`, never required)
- **CONTRIB-1** [MF] S — CONTRIBUTING.md + good-first-issue labels (issue templates exist); pairs with gate 9 + CONNECT-1
- **MESHSAT-1** [MF] F — PARKED 10-28: MeshSat v0.3. Hub seats, no modem = no new leg. Reopen: modem AND MeshSat 1.0.
- **PILINA** [bot] S — Pilina (DM a node, get notices with receipts): a profile of the meshing-around bot, not a new repo (11-13, artifact 13a9roa) — not before REL-1 ships (operator 11-10)
  DECIDED 11-14 (operator): Pilina is built IN the fork (`meshing-around@meshforge`, lehua) — supersedes 11-13's companion; a TUI choice in MF (exists) + MA (none yet). The bot is our syn/ack proof. Bot first: ACK truth (own-radio ack = relayed, not delivered), byte-sized chunks, reply off the receive thread, tri-state alerts — `research/bot_lehua_improvement_2026_11_14.md`. Hawaiʻi has no public police/fire/power feed; power + internet stay mesh-measured.
  +Bot Contract v1 (op order 5): key-gated JSON /health /events /alerts, after the admin-by-node-number fix.
- **LAND-1** [MF] S — monthly landscape check: peer repos' commits/releases/top issues + PyPI rns, diffed month to month; settle footprint before build

IDEAS 12-16 (deferred ledger, batch D):

- **SEND-3** [MF][MA] S — MeshCore: a lost reply is recorded "refused"; make it UNKNOWN. After the tag
- **BOT-IDEAS** [meshbot] S — operator 11-14 bot ideas
- **BOT-LLMWIKI** [meshbot] S — llm.py wiki filter precedence bug
- **FW28-READY** [MF][MA] S+F — fw 2.8 readiness drill (NodeNum re-key)
- **TRAFFIC-MT** [MF] S — Traffic Inspector hears Meshtastic

## Rules that shape the roadmap

- **Purpose test (2026-10-18), the anti-bloat rule.** Every piece of work names
  (1) its END — a message arrives, or the truth is told in-app; (2) the 1.0 gate
  or NEXT item it moves; (3) the row it changes in
  `.claude/foundations/bridge_contract_matrix.md` or `docs/capabilities.md`.
  Work that cannot name all three is bloat. A test, not a freeze.
- **The biggest bloat is duplication between the twins** — the cure is `BASE-1`.
- **No harness freeze**: judge every change by its END; harness work is welcome
  when it fixes a detector that is loud, blind, or aimed at the wrong quantity
  (`scripts/harness_share.py`; `plans/post_freeze_harness_budget_2026_10_09.md` §8).
- **Fresh data.** A number carries date, n, place; re-measure on change;
  an item names the number it moves.
- RNS-substrate changes land in MeshForge first, then port to MeshAnchor
  (`scripts/parity_check.py`).
- Batch commits: one docs commit per session, code fixes grouped by logical
  change, at most one fleet deploy per session.
