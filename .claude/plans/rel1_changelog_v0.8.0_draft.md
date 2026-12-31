# v0.8.0-beta — DRAFT (not tagged; X = `2956c6a6`, soak to 12-31 00:49 HST, cut ≥ 12-31 — `rel1_v080_soak.md`)

2026-12-24: X is now `2956c6a6` (operator; soak to 12-31, `rel1_v080_soak.md`).
2026-12-25: this draft was extended over `3fb0ddb0..2956c6a6` (300 commits, 139 feat/fix/security/perf
on product paths; test-, harness- and fleet-only ones left out). "Security" and "Security gaps" were
checked against X on 12-24, and again 12-25 for the fixes made after it.

Source: `git log v0.7.0-beta..2956c6a6`. Every line names its commit so the release page can be re-derived.
Every cited commit is an ancestor of X, except the ones marked "fixed on `main`" under "Security gaps"
and the README numbers under "Known issues to add by hand".
A post-X fix belongs ONLY under "Security gaps" / "Known issues", never as a shipped change.
"Known issues in this release" is NOT hand-written: cut day runs
`scripts/release_known_issues.py 2956c6a6` and pastes its output (5ecbd557), then adds
"Known issues to add by hand".
⚠️ Draft for the operator's edit — wording is mine. Lines up to the old X are from commit
subjects; the 12-25 lines are from the full commit messages, then checked against X's
code by a non-author reviewer (Fable subagent, 12-25: r1 6 important, r2 3 more in the fixes,
all folded; the r2 folds use the reviewer's wording or less, no r3).
⚠️ OWED before publishing: drill the Reticulum move under "Changed" on one box still at the
v0.7.0-beta pin. Until then the notes say it is untested for a one-box install.

## What you'll notice

- **See what happened to each bridged message.** Dashboard → Bridged messages has one
  entry per message the gateway took in, and one state for each place it was for:
  delivered (only on that receiver's own proof), failed, queued, sent but not
  confirmed, not sent, or unknown, with the reason. It shows the newest 40.
  (f32d97f0)
- **A private message from Reticulum stays private.** `@NAME text` goes to that one
  Meshtastic node or to nobody. Before, an unknown name, a name two nodes share, or a
  radio that was down could put the text on the public channel. Now it is refused, and
  a sender whose identity is proven is told why. To mention someone in public, put a word
  before the `@`. (1a5578b7, 1ae08230, 51612af6, 33ffb95b)
- **Say which network you mean.** `@mt:NAME text` from Reticulum goes to one
  Meshtastic node. `@mc:` and `@rns:` are refused with an explanation: this gateway
  cannot address one person there. (7c9f4d07)
- **The map shows a node online only if it was really heard.** Batteries say how old
  the reading is, and a "101 %" battery reads "Powered or full". An unknown hop count
  is never drawn as a direct link. The map says so when your own radio reports no
  position. (2a094c5f, 03c8e9fc, 3c434d53, 60ef3e74)
- **A map marker cannot borrow another node's id.** (153c2b44)
- **Share the Pi's GPS with the radio.** `meshtasticd` before 2.8.3 cannot read `gpsd`, so
  a box with a GPS sent no position. With `gpsd` running, Quick Actions → GPS position
  offers a bridge. It is off until you say yes, and then your radio broadcasts where the
  box is. (baa464c9, 13c5d6cd)
- **Traffic Inspector stores live Meshtastic packets.** It said ACTIVE and stored
  none. Packets it cannot store are counted. (a0e63d9d, 93af2a97)
- **A DM your own radio refused says so:** "failed — no public key". (85d9d160)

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

- **Far fewer writes to the SD card.** The map's saved nodes, the gateway's node list,
  the message queues, packet capture and Reticulum's packet list were rewritten again
  and again. On boxes with enough memory, `update.sh` also keeps the system log in
  memory (see "Changed"). Still not at our target: see "Known issues to add by hand".
  (117aed9d, 9b480ea1, 372ad124, 4e453649, 15f3963b, 7cd5c9ae, 3075baef, 17d6f49b, 6e277a0e, f8b6ac0b)
- **The radio's clock heals itself.** A radio service that starts before the Pi knows
  the time can show every node offline, for days. It is now restarted once, after the
  clock is right. (e0cf00b8)
- **Saved radio settings are never skipped in silence.** If the file cannot be read,
  the TUI warns instead of saying Success. (049f7aaf)
- **Backups hold the radio's real identity, and all of each database.** On some boxes the
  node's identity was missing or old in the archive, and the newest rows could be too.
  (90035403, dec1c016, bb3c2dc5)
- Received messages are stored once, not twice, on boxes that also use MQTT. (6ee522d2)
- The latency screen no longer connects to the radio's app port, which could cut off
  the gateway. (1ccbfaab)
- A slow public map source can no longer hold a map refresh past its limit. (cbbf0c3b)
- Installing the Mosquitto config no longer stops a working broker from starting.
  (af636ef9, 5e9567f0)
- A MeshCore DM goes only to an exact match; an unclear address is refused. (ee5b6b33)
- TUI dialogs draw correctly when the terminal's language settings are wrong. (a31c9200)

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

- **The system log moves to memory on boxes with room** (`/run` of 640 MB or more, for
  example a 4 GB Pi) when `update.sh` runs. This saves the card, but **logs are lost at a
  reboot**. Smaller boxes keep the log on the card. Update Readiness shows how far back
  the log reaches. (f8b6ac0b, c9220cb6, 9f2d0b49, ce78c35a)
- **`update.sh` turns on a nightly backup** at 03:00, in `~/.meshforge-fleet-backups`. It
  holds this box's radio and Reticulum identities, so treat it like a key. Old copies are
  removed. The first update turns the timer on **even if you had disabled it**. To keep it
  off, update first, then run `sudo systemctl disable --now meshforge-backup.timer`. Later
  updates keep that choice. (8da1371a, a6edec15, 3b3496b1)
- **Reticulum moves to our fork's rns 1.3.9+mf.1 and lxmf 1.0.1+mf.15.** A fresh install
  gets them. `update.sh` does **not** change a Reticulum you already have, so an updated
  box also misses that part of the SD card savings. To see what you have, run
  `cd /opt/meshforge && python3 scripts/rns_version_check.py`. Do not paste the `pip` line
  it prints: it needs root and can replace other packages. The tool for the move is
  `scripts/fork_roll_install.py`, which only shows its plan until you add `--apply`. We
  have used it on our own fleet, not on a one-box install. (4e453649)
- **Restart MeshForge's services yourself after updating.** `update.sh` does not restart
  the gateway or the map. Run `sudo systemctl try-restart 'meshforge-*.service'`, then
  close and reopen the TUI. Keep the hyphen: that restarts only MeshForge services that
  are running, and leaves the radio and `rnsd` alone. If you run the `meshforge` service
  itself, reboot instead. Nodes read from an old file show as offline until they are heard
  again. (2a094c5f)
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
  **An older install keeps its old file, which listens on every interface.** Check with
  `grep -n '^listener' /etc/mosquitto/conf.d/meshforge.conf`; a line with only a port
  means every interface. Fix: run Install Mosquitto Config again, then restart mosquitto.
  If other boxes use this broker, choose the LAN listener and set a username and password,
  or they will be cut off.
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
- **The radio service can run as root.** The installer, and the TUI's radio install or
  repair, can write a `meshtasticd` service that runs as root and listens on the network. Check
  with `systemctl show meshtasticd -p User`: empty or `root` means root. On `main`, new
  installs use the `meshtasticd` account, and System > Radio Off Root moves an older radio
  without losing its node. (fixed on `main`: 22fabfc8, 9c0ba2d7)
- **Radio Info shows the radio's private key.** Anyone who has it can read that radio's
  direct messages. The screen also shows your channel keys. Do not share a screenshot or a
  copy of it. (the private key is hidden on `main`: 6e9f3a4b; channel keys still show)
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
- `scripts/restore_drill.py` proves that backups can be restored. Nothing runs it for you:
  `--cron-line` prints a monthly cron line to add. `meshforge-status` shows the last
  verdict. (1b7a59d4, 7c9a592b)
- Boxes that log to memory can be copied to one log box, with message text removed
  first, and an alert if the copying stops. (af31fb6c, a0a2354f, ee519ea6)
- "Reboot pending" names the package that asked for it. (e6c7a4d3, 924c705d)
- Fleet → Compute Workers shows each test worker's last verdict. (239e2abb)

## Known limits (say them)

- "Heard by" covers broadcasts heard by YOUR fleet's radios. DMs and
  bridged messages each show their own state (above).
- "Bridged messages" covers the MeshForge gateway. MeshAnchor's release does not have it.
- Only if you turned on `rns.true_origin_downlink_enabled` in `gateway.json` (off by
  default): a repeat of the same text by the same sender within 120 s is not bridged, and
  is listed as "not sent". (92dcb02d)
- A private message by name needs a node this gateway knows. If only another gateway
  knows the name, use the node's id. (1ae08230)
- We have not yet seen the clock restart happen on a real boot, only in tests. (e0cf00b8)
- A DM's "waiting" window (60 s) is an assumption, not a measured value; a late
  acknowledgement still flips it. (68e8c421)
- The gateway's 30 s dead-link grace is assumed, not measured. (ba6caed2)
- On a one-box install, "heard by" says it cannot see hearings — it needs other
  fleet boxes listening.
- "Heard by" says WHEN each box heard a send, not how well (no SNR or hops recorded).

## Known issues to add by hand (X = `2956c6a6`)

- **MeshForge still writes a lot to the SD card.** Our own boxes, read 2026-12-24. Each number is that box's average since
  it started, about 13 days, with our frequent updates in it, so you may see less:

  | Board | What it runs | Written to the SD card |
  |---|---|---|
  | Pi Zero 2 W (512 MB) | radio, bot, small watcher; not the NOC | 2.5 GB a day |
  | Pi 3B (1 GB) | radio, gateway, watchdog; no map | 6.7 GB a day |
  | Pi 4 (4 GB) | radio, live map, watchdog | 2.2 GB a day |
  | Pi 4 (4 GB) | radio, gateway, both maps, watchdog | 6.6 GB a day |
  | Pi 5 (4 GB) | radio, both maps, watchdog | 10.4 GB a day |

  What a box runs matters, not only the board: see the two Pi 4s. Memory use is in the README ("What it costs your Pi").
  Our target is 1 to 2 GB a day, planned for v0.8.1. For a box that must last, use an SSD or a high-endurance card.
  (operator 12-30, publish the whole table: "geeks like real data and seeing how their hardware matches up with our tests";
  before the tag: new readings for ALL rows on one day, here and in the README together)
  (operator 12-20: ship with the measured rate; numbers: README on `main`, `fa266ddf`)

**Operator 2026-12-30: "yes agreed, list both and fix them first after release" (roadmap REPLY-1). For any X that does not have the fix:**

- **A plain message from NomadNet or Sideband can go to one person instead of the channel, and nothing tells you.** This
  happens when `reply_routing_enabled` is on: the gateway treats it as a private reply to whoever on the mesh last
  reached you, for up to 24 hours. To choose who gets it, start with `@!` and their node id, for example `@!1234abcd hello`.
- **The "Meshtastic Broadcast" address ignores words it does not know.** It understands `subscribe`, `unsubscribe`,
  `channels` and `help`. Anything else shows as delivered, but goes nowhere and gets no answer.
- **Sending the same text again within a minute does nothing.** The gateway takes it for a copy and drops it, while
  NomadNet shows it as delivered. Wait a minute, or change a word. (Added by the session 12-30, same REPLY-1 fix.)

**Operator 2026-12-30: "lets go with your recommendations" (list both, fix after the release; `plans/off_root_2026_12_25.md`).
Under "Security gaps":**

- **On an older install, Reticulum (rnsd) may still run as root.** New installs run it as your normal user; an update does
  not change an old one. To see it, open **System > Security Check** in the app. Do not change the user by hand: with the
  wrong file owners, rnsd can come back with a new identity. A safe switch in the app is planned after this release.
- **The main service (`meshforge` or `meshanchor`) runs as root,** also on a new install, because it starts and stops the
  radio and Reticulum services. Narrower rights are planned after this release.

## NEW SINCE X = `2956c6a6`, for the next X (session 2026-12-30, from commit titles + records; no reviewer yet)

Fold into the sections above once the new X is named. All of these are fixes the old X does not have.

- **A new NomadNet user can talk to the gateway.** We install a NomadNet version that hears it, and the setup turns off the
  puzzle that made each message take minutes. A guide: `docs/howto/nomadnet_user.md`. (c3653ca5, 0c8ba75a, bcdee1ac)
- **A lost radio reply is "unknown",** never sent twice and never called "not sent". (71fa1900)
- **A mistyped destination, or Cancel, no longer sends a private message to everyone.** (325cd657)
- **The map draws with no internet,** with a coastline, and maps saved to a file open offline. (ae7e3147, 7d4fdca2, 199306ea)
- **The map says "blind" when nothing feeds it,** and no longer when its broker is fine. (951b8ce9, 53833fc6)
- **Space weather, DX, AREDN, callsign and VOACAP screens show what the source really said.** (b3b4a3a7, af1460f1, 121877bd)
- **Repair and reinstall really repair,** and no install stops on a hidden question. (d9efea5a, c95bec19, dc4a97e6)
- **Security Check:** which services run as root and what the network can reach. New installs no longer run the radio
  service as root. (cb311de4, 9c0ba2d7, 22fabfc8)
- **Channel and radio screens no longer show another channel, or the radio's private key.** (fc31cd2c, 6e9f3a4b, d4214dc1)
- **The backup carries Reticulum 1.6's address book.** (e88829d9)

**Written, not committed (patch `next-after-deploy-20261230.patch`): the gateway setup switches the radio's MQTT on.** A new
radio has it off, and then nothing from the mesh reaches NomadNet. If the new X does NOT have it, this is a known issue:
- **Messages from the mesh may never reach NomadNet on a new radio.** Run `meshtastic --host localhost --get mqtt.enabled`. If it
  says `False`, run `meshtastic --host localhost --set mqtt.address localhost --set mqtt.json_enabled true --set mqtt.enabled true`.
  An UPDATE does not change the radio either, so this line belongs in the upgrade notes in both cases.

**Security fixes, for v0.8.0 (operator 2026-12-30: "yes, fix all five before v0.8.0", then "yes" to the radio pages in MeshAnchor
and MeshForge). Written, tested, reviewed by a non-author; full suites, CI and soak still to come. Commit ids: add at landing.
They count only if the new X contains them. Words for "Security":**

- **The map shows names and messages as plain text.** A node name written as web code could run in your browser when you
  used Network Resilience or the simulator. In MeshAnchor a received message could do it too, with no click. Reload any
  map page you have open after the update.
- **The settings service on port 8081 answers only you and root,** and never a web page. Before, any account on the box
  could read and change the gateway's settings, passwords included. If `curl` to it says "refused", use the account that
  runs MeshForge, or `sudo`.
- **The map's radio pages (`/api/radio/...`) answer only the box and its own LAN.** Each read could throw another program
  off the radio. To read them from another of your networks, add that network to `/etc/meshforge/trusted_networks`.
- **A backup is no longer sent to a box whose SSH key changed.** The backup holds this box's identity keys, unencrypted.

For the upgrade notes (only if you back up to other boxes):
- **If you reinstalled one of those boxes, backups to it stop after this update,** and the backup log says `REFUSED` and names
  the box. Make sure it is really your box, then run the `ssh-keygen -R` line from that message as the account it names.
  For the nightly backup that is root, so put `sudo` in front.

For MeshAnchor's own notes: the same map, port 8081 and radio page fixes, and message text on the map page (port 5002) now
answers only the box and its own LAN. Its trust file is `/etc/meshanchor/trusted_networks`.

**More known issues, same REPLY-1 (found by a test 2026-12-30):** two wrong names within a minute: only the first gets a
"Not sent". `@ NAME hello`, with a space after the `@`, goes to everyone (on purpose; the guide says so now).

### The shorter known-issues list for the new X (session 2026-12-30, for the operator's ruling; no reviewer yet)

Method: each fix named in the 12-26 rulings and under "Security gaps" was tested with `git merge-base --is-ancestor <fix>
f351b59a`. All 17 are in it, none is in the old X. So these old entries GO: 1, 6, 7, 8, 9, 10, 11, 12 of the rulings; the six
"as the script prints them"; and the first four security gaps (bot under your account, root radio service, private key in
Radio Info, wifi password in View Channel). If the new X is a later commit, this still holds.

**What is left for a new user to know:**

| # | Known issue | Where its words are |
|---|---|---|
| 1 | A lot is written to the SD card (table) | "Known issues to add by hand" |
| 2 | A plain message to the gateway can go to one person | same, REPLY-1 |
| 3 | The broadcast address ignores words it does not know | same |
| 4 | The same text within a minute does nothing | same |
| 5 | Two wrong names within a minute: only the first is answered; `@ NAME`, with a space, is public | above |
| 6 | A MeshCore message whose radio reply was lost reads "refused", though it may have gone out (SEND-3) | new, one line |
| 7 | A gateway that is killed between sending and noting it can send that message again | new, one line (SEND-2 limits) |

**Security gaps that stay:** the map answers on the whole LAN (by design); a gateway's own log holds message text; Radio Info
still shows the channel keys; an old root `rnsd` stays root on a box updated from an older version; the main service runs as root.
Added 2026-12-30 by the security review (SECURITY.md has the checks): the optional daemon and `lxmd` also run as root; backups are
not encrypted; the optional passwordless sudo rule equals full root; opening the map can start a node collection that uses the
radio, at most once in 30 seconds. Without the security fixes above in the new X, each of them is a known issue instead: rule on
that first, and publish no details of an unfixed hole.

**Belongs in the upgrade notes, not here:** things an UPDATE does not change on an existing box: a radio service that already
runs as root (System > Radio Off Root), a bot under your account (Secure the Bot), an old Mosquitto file that listens on
every interface, the radio's MQTT switch. Added 2026-12-31 (upgrade drill 53025496247, 4 of 4 boxes):
- **After an update, NomadNet may stop hearing the gateway.** This is so when NomadNet carries a plain Reticulum 1.6.2 of its
  own (NomadNet 1.5.2 does). An update does not touch NomadNet. In MeshForge: NomadNet Client > Service Control > Reinstall
  NomadNet, then **Full** if it asks (its "Repair" does not cure it). If it asks for "Repair RNS alignment" first, do that, then
  come back. Your address and conversations stay. (Goes away once BIC-4 is in the pins.)

**Depends on what the new X contains** (written, not committed; my advice: put both in):
- Without the MQTT-on fix: "messages from the mesh may never reach NomadNet on a new radio" (words above).
- Without CFG-VERIFY (patch `cfg-verify-inst-1-20261230.patch`): **a screen can say "Success" for a radio setting the radio did
  not take,** and an MQTT password that reads as a number, or as yes or no, is stored changed (`007` becomes `7`). Look at
  the setting again after saving, and choose a password with letters in it.

**NEEDS THE OPERATOR'S RULING before the tag:**
1. The new X: which commit, after moc2's night and the fleet's move to the new Reticulum. Then the 7-day soak starts again.
2. The nine old rulings were for X = `2956c6a6`. Most named faults are fixed since: rule again on the new, shorter list.
3. MQTT-on fix: in the new X (my advice: yes, every new gateway user meets it), or a known issue?
4. PUB-TEST: when one isolated test client may join a public Reticulum network.
5. ANSWERED 12-30: publish the whole table, per board.

### The 12-08 rulings below were for the OLD X. Do not paste them.

Checked 2026-12-25 with `git merge-base --is-ancestor <fix> 2956c6a6`: all four KEEP
entries are FIXED in the new X.

| 12-08 KEEP entry | Fixed in X by |
|---|---|
| Broker setup can pick a port in use | `bb5fb087` |
| A DM you send also opens a conversation with your own radio | `85d9d160` |
| A DM your radio refused shows "no ack seen" | `85d9d160` |
| A slow map source can hold a refresh for minutes | `cbbf0c3b` |

The DROP list is moot too: it judged fixes made after the old X. On cut day, judge every
"check" / "judge by hand" entry from the new run, not only those after `36c3fe42`.

## HISTORY (old X) — operator rulings on the "check" / "judge by hand" entries (through `36c3fe42`)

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

## RULINGS for X = `2956c6a6` (operator, 2026-12-26)

**Operator (WH6GXZ), verbatim:** "yes to all nine, run the reviewer check first? do you agree?" (rulings 1 to 9), then,
after the check changed 7 and 8 and added 10 to 12: "yes to all five, write the Repair RNS fix now - what say you?"
(7, 8, 10, 11, 12). Proposed by Opus 5.6 from `release_known_issues.py 2956c6a6 --until 390f56b1`; texts checked against
X's code by a non-author (Fable subagent). Page read by the operator: <https://claude.ai/artifact/U9Yhava2vCJtoAkxHzRahP>.
Cut day judges only fixes after `390f56b1`, and reads each commit's body, not only its title.
Exception, ruled here: ruling 7's second paragraph names `c95bec19`.

**LEAVE OUT of the script's list** (X does not have the fault): `5f2dbfb7` (3), `39fde354` (4), `8328bdc1`, `bcdd7ea0`,
`d3c60682` (5). **Do not repeat:** `22fabfc8` (2), named under "Security gaps" already.

**KEEP, in these words instead of the script's title, under "Known issues":**

- (1, `377cb691`) On many ssh terminals the "working, please wait" notice is wiped as it is drawn, so the screen is
  blank until the work ends. A blank screen there does not by itself mean it has hung; give it a few minutes.
- (6, `5711bc83`) For developers: a full test run writes about 1.1 GB to `/tmp`, which is memory on many systems. On a
  small Pi, set `MF_SUITE_TMP_BASE=/var/tmp` before `scripts/run_suite.sh`.
- (10, `9c0ba2d7`) **A second radio set up from the app can take the first radio's identity.** The mesh may then see two
  radios as one node. Do not use Deploy Secondary on this release.
- (11, `39a6faa7`) **With MeshCore turned on, a retried message can read "sent" before the MeshCore radio has sent it.**
  If the gateway restarts at that moment, the message is lost and still reads "sent".
- (12, `bd44393a`) **On a busy box, the GPS bridge can say the radio is reading the GPS when it is not.** If the bridge
  says UP but the radio shows no position, believe the radio.

**KEEP, under "Security gaps":**

- (7, `e1cf441a`) **Updating can put rnsd back to root.** Before you run `update.sh`, run
  `grep StartLimitBurst /etc/systemd/system/rnsd.service`. If the file exists and the command prints nothing, add the
  line `StartLimitBurst=5` under `[Unit]` in it. The updater then leaves the file alone.
  **"Repair RNS" in the app can do the same** (fixed on `main`: `c95bec19`). After an update or a repair, run
  `systemctl show -p LoadState -p User rnsd`. If it says `LoadState=loaded` and `User=` is empty or `root`, rnsd is set
  to run as root. `LoadState=not-found` means this box has no rnsd system service, so this does not apply.
- (8, `b09914d5`) **A password on the MQTT broker may not protect it.** Another config file can still let everyone in,
  and no screen warns you. Run `sudo grep -rn allow_anonymous /etc/mosquitto/`. If you gave this broker a password, and
  a line that does not start with `#` says `true`, change it to `false` and run `sudo systemctl restart mosquitto`.
  Anything that connects without the password is then refused, your radio included. If this broker has no password and
  listens on this box only, `true` is correct: leave it.
- (9, `d4214dc1`) **Do not trust the channel list to tell you a channel is private.** It can show the wrong name, role
  or key state, and a radio that did not answer shows as eight disabled channels. Check the channel in the Meshtastic app.

**As the script prints them:** `cf980cea`, `63c6ab14`, `6e9f3a4b`, `fc31cd2c`, `46051e5d`, `f38e8e1c`.
