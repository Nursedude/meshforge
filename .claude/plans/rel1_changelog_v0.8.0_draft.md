# v0.8.0-beta — DRAFT (not tagged; X = `2956c6a6`, soak to 12-31 00:49 HST, cut ≥ 12-31 — `rel1_v080_soak.md`)

⚠️ 2026-12-24: X is now `2956c6a6` (operator; soak to 12-31, `rel1_v080_soak.md`). Everything below still stops at the OLD X `3fb0ddb0`: extend it over `3fb0ddb0..2956c6a6`. "Security" and "Security gaps" were re-checked against it 12-24, and again 12-25 for the fixes made after it.

Source: `git log v0.7.0-beta..3fb0ddb0` feat/fix/security on product paths = 221 commits
(10-15 → 11-16; extended 11-25 through `94ee48f2`, 11-16 → 11-24; extended 12-02 through
X = `3fb0ddb0`, 11-25 → 12-01: 110 commits, 73 feat/fix/security, test/harness-only ones left out).
Every line below names its commit so the release page can be re-derived.
"Known issues in this release" is NOT hand-written: cut day runs
`scripts/release_known_issues.py 3fb0ddb0` and pastes its output (5ecbd557).
Every cited commit is an ancestor of X (84/84, `git merge-base --is-ancestor`, 12-08 01:1x);
a post-X fix belongs ONLY under "Security gaps" / "Known issues", never as a shipped change
(12-08: a SEC-3/A "no longer 0666" bullet from 414fd292 had been added here — v0.8.0 does not carry it).
2026-12-24: that bullet is BACK, correctly: 414fd292 is an ancestor of the new X (`git merge-base --is-ancestor`).
⚠️ Draft for the operator's edit — wording is mine, facts are from commit subjects only
(BELIEVED until each is re-checked against the shipped behaviour).

## What you'll notice

- **The inbox tells you who heard your message.** Send a broadcast from the web
  inbox (phone or laptop) and each send shows which of your own fleet radios
  decoded it — "heard by moc, kiai, lehua …" — and which ones MeshForge cannot see
  right now. It never says "delivered": a broadcast has no acknowledgement, so it
  only reports what radios actually heard. (a568fbd5, 0f83ead6, f97e053f, 2da1bfe9)
- **No more duplicate inbox rows.** A message your own radio echoes back now shows
  once, matched on the radio's packet id, never on matching text. (c9c00b61, 926df069)
- **Phones stay logged in.** Using the web pages from a phone no longer logs you out
  30 days after pairing; the login renews while you use it. (64d76031)
- **"Blind" is shown, not hidden.** A channel this box can't hear (no MQTT uplink)
  says so instead of looking like a quiet channel. (e09a8d87)
- **Delivery legs.** The TUI has a "Delivery legs" pane: per-route message counts
  over 15 min / 1 h / 24 h, including expired queue entries. (c808b2df, 3d835e90, 5575b41d)
- **How-to guides, offline.** About → How-to Guides: four guides that work with no
  internet. (73b2cb3f)
- **MQTT settings have one owner.** The TUI and broker profiles edit one settings
  file instead of overwriting each other. (3248408f, 0cfef4d7)

- **"Heard by" is honest about what it cannot see.** A send that no fleet radio
  could judge says why, per send — "this box cannot see hearings" on a one-box
  install, a radio on the other preset "cannot hear" it, and hearings already
  recorded stay shown (marked "kept") when a later read goes blind. The inbox also
  says when the radio heard traffic the inbox cannot show. (87f3a192, 638e422c,
  69bd53ad, a72ebe1e, 8137020d)
- **Pair a browser from the TUI.** About → Web Login → Pair a browser shows a code
  and the clock time it expires; on a phone the code box opens in capitals.
  (1a7abd31, 98a788aa, a3bccf0f)
- **The map stops drawing what nobody measured.** A message line is drawn only for
  a packet heard direct; a relayed or unknown-hop packet says "N hops — path not
  measured" instead of a straight line. Every source dark reads BLIND, never "ok,
  0 nodes". A node heard here without GPS keeps its own record; a peer box's
  position for it is shown as borrowed. (e68094df, 044efb13, e8c82d8d, 49083cb7)
- **RNS diagnostics show filtered traffic.** Per interface: packets accepted vs
  FILTERED, and a Down interface is listed as an issue. (14e6e9ac, 6b8eb5f4)

- **Every DM you send says what happened to it.** Each direct message row in the
  inbox (web and TUI → Messaging → DM Delivery) shows one state: delivered,
  failed (with the reason and who refused it), left unconfirmed, waiting, or no
  acknowledgement seen (and why). Only a real acknowledgement reads "delivered";
  a DM to your own radio never does. A settled answer survives a restart.
  (68e8c421, f9a23a48, d01fafa2 … 044db71c)
- **Tell MeshForge your radio's id.** TUI → Messaging → Own Radio ID. MeshForge
  also reads the id from the live radio connection. If the two disagree (for
  example after a radio swap), it says so and judges the DM from the packet alone.
  (7a8b185a, da1e1109, 0e2899dc, fc391341)
- **Your own channels open in the inbox.** Channel texts on a channel your radio
  holds under its own key are now opened with that key — kept in memory only,
  never logged or exported — with MQTT JSON on or off. Each message shows once.
  (7bd1c95d, 0fc04d66)
- **DMs sent TO your radio are accounted for.** One line per box says how many
  arrived and how many it could read. It names the MQTT JSON setting (and its
  privacy cost) only when that setting is measured to be the cause.
  (93936c02, 05351bc1)
- **"Key not held" only when it's true.** A channel the inbox could not open says
  whether your key was actually tried and failed, or whether this box simply
  can't judge it. (35dcbd79 … 00f978e4, f9ffaba0)
- **Bridge your mesh to Reticulum from the README.** A new README section walks
  through setting up the gateway (NomadNet, your own channel, the service). A test
  on fresh Debian (bookworm + trixie) follows those exact steps and checks that a
  text actually ARRIVES at NomadNet. (f3c60b1f)
- **TUI sends no longer duplicate in the inbox.** A message sent from TUI →
  Messaging → Send now folds with the radio's echo, every chunk of a long message
  is marked sent, and nothing about what goes on the air changed. (e92c3a12)
- **AREDN: "unknown" is not "no neighbours."** A failed or partial node read says
  "Could not read neighbors (why)"; a field the node didn't send prints "?", never 0.
  (f1072283)
- **RNS traceroute timeouts name the leg.** When a probe times out, the record shows
  what rnsd itself held for that destination (hops, next hop, interface, age) at
  that moment. (beab6fce, 77519774, 1eb6acb0)

## Reliability

- Gateway queue: during an outage, messages wait (up to 24 h) instead of being
  counted as failed. (3c10f362)
- Map: one overall collection deadline — a slow source is marked late, the rest
  still draw. (7ad440fe)
- Downlink: every injected message's outcome is counted and stalls are witnessed in
  the gateway status and the TUI. (0f53e80b)
- Bridge, MQTT, gateway, watchdog: ~100 smaller fixes (mqtt 19, gateway 16,
  watchdog 15, map 13, mesh_bridge 11, delivery 11, downlink 9, bridge 9).

- A radio's USB port being present no longer reads as "radio connected"; the
  process holding it decides. (0d7b0295)
- Opening the TUI no longer restarts a service you stopped this boot. (195f52a7)
- Bridged messages name the sender from the packet itself, never from its text. (bbae6ee8)
- rnsd config checks read the config file the way rnsd does — one reader, as
  rnsd's user; "can't tell" is reported as unknown, not as broken. (918d1412 … 5e662c30)

- Gateway notices a dead radio link. A link the meshtastic library gave up on was
  previously still treated as connected; now it is detected after 30 s. (ba6caed2)
- Fresh installs: a new user account no longer hits "Permission denied" on
  `~/.config/meshforge` after the README install. (86c7f05d)
- In-app config edits keep the file's owner, mode and symlink. (4ae612a9)
- Watchdog: a setting it ignored is shown on every surface (status, fleet view)
  until corrected. (ac7b25cd … c716f159)
- Fleet/peer status: an unreadable or future-dated timestamp from another box
  reads "unobservable", never "all quiet". (083b3deb, 953cd717, d4b2cc3a … 75e2f897)
- Un-acknowledged fleet alerts are re-sent daily, so the ack button is still
  there on the ntfy page. (649b400e)

## Changed

- **Background telemetry polling is retired.** It opened a second client on
  meshtasticd every 30 min. Telemetry is now a manual request that reports what
  came back: reply, no reply, or refused. `telemetry: true` in daemon.yaml logs a
  warning and shows as RETIRED in the TUI. (bb14b40e)

## Security

- Grafana removed (dashboards, installer, wildcard CORS endpoints). (fc1fbbdd)
- RNS storage handed to rnsd's own user, symlink-safe — no more 0777/0666. (1377d17c, 5503d7da, e5154e0f)
- MPTCP disabled via a sysctl drop-in installed by update.sh. (ba1ce93e)

- **USB and SPI radios are no longer open to every local user.** New installs write
  `MODE="0660"` with a group. An older install keeps its old rule: check and fix it with
  the steps in SECURITY.md "Known gaps". (414fd292)
- **A generated Mosquitto config listens on this box only**, unless you choose LAN, which
  needs a username and password. Install refuses a port another config already uses.
  (7ee1201c, bb5fb087)
- **Every in-app apt install goes through one hardened installer.** (756429e9)

### Security gaps this release still has (read before installing)

This release is X exactly as the fleet ran it, so a fix made after X is not in it
(roadmap SEC-3 = 1.0 gate 10: named here, fixed on `main`).
Re-measured against `2956c6a6` on 2026-12-24:

- **The mesh bot is installed under your own account.** On most Pis that account has
  sudo, so a flaw in the bot could reach the whole box. Leave the bot out, or use `main`,
  where new installs get a locked-down `meshbot` account and an installed bot can be
  moved with "Secure the Bot". (fixed on `main`: cc3a0789, cf980cea)
- **The radio service can run as root.** On a new install this release may write a
  `meshtasticd` service that runs as root, and that service listens on the network. Check
  with `systemctl show meshtasticd -p User`: empty or `root` means root. On `main`, new
  installs use the `meshtasticd` account, and System > Radio Off Root moves an older radio
  without losing its node. (fixed on `main`: 22fabfc8, 9c0ba2d7)
- **Radio Info shows the radio's private key.** Anyone who has it can read that radio's
  direct messages. Do not share a screenshot or a copy of that screen.
  (fixed on `main`: 6e9f3a4b)
- **View Channel can show the wifi password.** It prints the first part of the radio's
  whole info output, not only the channel. Do not share that screen either.
  (fixed on `main`: fc31cd2c)
- **The map listens on every interface, and part of it answers without a login**
  (port 5000, and its live-message socket on 5001). Transmit and settings are limited
  to this box and its own /24. Kept by design for a LAN map: run it on a LAN you trust,
  or set `--host 127.0.0.1` in the unit.
- **A gateway's own system log holds message text.** Root and members of `adm` on that
  box can read it. The copies made for our log box have the text removed.

- **Passwords are typed masked and never shown.** Every MQTT password, broker
  setup and custom channel key prompt shows stars; MeshForge keeps no stored copy
  of a secret; backup restore never prints a password or channel URL. Radio Info
  hides passwords, but not the radio's private key (see "Security gaps"). Each menu that must pass a key to a command says so once, in one line.
  (52847ae5, d0f0b490, 31016d35, 4d0cb1ec, 94ee48f2)
- Login: wrong-code limits count per code, under one lock — racing clients can't
  burn or stretch a pairing code. (ceb5bc6b, 1cd92808)

## For operators

- `rnsd_ordered_restart.py` — the safe rnsd restart order as a tested command. (e8399b1d)
- New `lab` role for a radio-less bench box. (85e712e3)

## Known limits (say them)

- "Heard by" covers broadcasts heard by YOUR fleet's radios. DMs show one delivery
  state (above); bridged legs (mesh ↔ RNS) do not yet show per-leg delivery.
- A DM's "waiting" window (60 s) is an assumption, not a measured value; a late
  acknowledgement still flips it. (68e8c421)
- The gateway's 30 s dead-link grace is assumed, not measured. (ba6caed2)
- On a one-box install, "heard by" says it cannot see hearings — it needs other
  fleet boxes listening.
- "Heard by" says WHEN each box heard a send, not how well (no SNR or hops recorded).

## Known issues — operator rulings on the "check" / "judge by hand" entries (through `36c3fe42`)

**2026-12-08 03:19 HST — operator (WH6GXZ), verbatim: "yes accepted go"** — on the proposed rulings below
(proposed by Opus 5.5 from the `release_known_issues.py 3fb0ddb0` run at 01:0x). Cut day judges only
entries AFTER `36c3fe42`. Method: plain `git blame -w` (no -M/-C) of each fix's removed lines on its
parent, each blamed commit tested `merge-base --is-ancestor <c> 3fb0ddb0`; files `git cat-file -e 3fb0ddb0:<f>`.

**KEEP (X carried it):**
- `bb5fb087` — Broker setup can pick a port another mosquitto config already uses; mosquitto then fails
  to start. Check `grep -r listener /etc/mosquitto/` before installing. (X writes `listener <port>` to
  `conf.d/meshforge.conf` unchecked; MA saw it live 12-04; BELIEVED for MF X, not reproduced on an X tree.)

**DROP (written reasons):**
- `6fdefbb5` ("check") — X's TUI rotation used the SAME keep-N-by-mtime policy as X's `do_rotate`
  (`ls -t`) and skipped `latest`; the `-gap`/complete-archive semantics it broke are post-X
  (`8767dc7a`..`40b16242`). Residual NOT this fix: mtime order forgeable on RTC-less Pis (hfm #6).
- `a6edec15` ("check") — plain blame 0 X lines / 11 post-X; `-C10` matched copies of short X lines.
- `d1678de2` — 0 X lines / 26 post-X (`--arm-decision`, `install_backup_timer.sh` post-X).
- `92472d3d` — insertion-only; X has no `-gap` archives / exit 2.
- `43c497f3`, `36aeb57c`, `75d77f34`, `e7cd9a27`, `31f8f42f` — touch only files absent from X.
- `617e88eb`, `5c7dbf0f`, `07bfa018`, `67d628b1` — touch only `mosquitto_conf_scan.py` (absent from X;
  X's `broker_profiles.py` has no config scan).

The 27 auto-listed entries stay as the script prints them.

**2026-12-08 09:24 HST — operator (WH6GXZ), verbatim: "yes, add it as a known issue"** — found live in the BIC-2 DM phone drill (send 09:21, packet `0xc068375a` to kiai, delivered + acked 2.0 s, phone-accepted).

**KEEP (X carried it — DM slice 1 `044db71c` is an ancestor of X; the phantom itself BELIEVED for X, not reproduced on an X tree):**
- A DM you send from `/inbox` can also appear as a separate conversation with YOUR OWN radio (its node id) — the radio's uplink copy of your own send, stored as an incoming DM. The sent row in the real conversation is correct and its delivery state is unaffected; ignore the own-radio thread. Fix queued after v0.8.0 (fold the DM echo by the radio's own packet id, as broadcasts already are).

**2026-12-08 09:25 HST — operator (WH6GXZ): "yes, stage the no-ack-seen one too"** — found live in the same BIC-2 DM drill: two DMs to a SHORT_TURBO node from a LongFast box (06:50 `0xc0683757`, 08:42 `0xc0683759`) were refused by the sender's own radio; 4 such refusals on that box since 11-20 (journal count).

**KEEP (X carried it — DM slice 1 `044db71c` is an ancestor of X):**
- A DM to a node your radio has never heard directly (for example one on another preset, reached only through a bridge) is refused by your own radio — it has no public key to encrypt to — but `/inbox` shows "no ack seen", as if it went out unanswered. Check: `journalctl -u meshtasticd | grep 'refusing to send legacy DM'`. Workaround: DM nodes your radio hears on its own preset; channel messages still cross the bridge. Fix queued after v0.8.0 (the row reads the radio's refusal by packet id and says "failed — no public key").

**2026-12-08 15:10 HST — operator (WH6GXZ), verbatim: "yes add it to the known issues - what matters here is keeping up with the issue to have a eventual solution"** — found by Fable review r1 of MA-BREAD (12-08), measured on a real `HTTPResponse` over a local socketpair (no network).

**KEEP (X carried it — `3da5b40b` is an ancestor of X; `3fb0ddb0:src/utils/_bounded_read.py:49` is the blocking `resp.read(chunk)`; 4 callers in `_map_collector_meshcore.py` + `_map_collector_public.py`):**
- A public map source that sends data very slowly (but never stops) can hold one map refresh well past its 30 s limit — about 4 minutes at 1 KB/s — because the limit is only checked between 256 KB pieces. The map keeps serving its last data meanwhile; nothing crashes. A normal-speed source is unaffected. Fix written + reviewed (Fable r2 CLEAN), held for after the tag: `read1` (one network receive per check) — tracked as roadmap MA-BREAD, `plans/ma_bread_2026_12_08.md`, patch `~/.local/share/meshforge/held_patches/ma_bread_mf_2026_12_08.patch`.
