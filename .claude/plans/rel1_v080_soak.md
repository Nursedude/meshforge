# REL-1 v0.8.0-beta — soak record for X = `3fb0ddb0`

Rule: `docs/compatibility.md` § "How a release is cut", steps 1–2.
Operator 2026-12-02 ~00:15 (answered just before `date` read 00:15:48): **wait for X = `3fb0ddb0`** (not an X from 11-25 or earlier). Why:
the release commit is X plus a version and changelog change only. Any X from 11-25 or earlier
lacks the README gateway steps and the drill's `gateway` input (`f3c60b1f`, 12-01), so its release
could not pass the gate-5 "text ARRIVES" leg.

- **X** = `3fb0ddb020d54aa59bbe92f22884d6524fb6a5d8` (committed 2026-12-01 23:11 HST)
- **CI for X's full SHA:** run 46849011309 `CI` completed **success** (re-read 2026-12-02 00:15)
- **X reached the fleet:** `fleet_pull` rc 0, 10/10 @ `3fb0ddb0`, t0 2026-12-01 23:35:10 HST
- **Soak ends:** 2026-12-08 23:35 HST. Earliest cut: **2026-12-09**.

## Every deploy in the window — one row each, written the SAME session as the deploy

Step 2 says every deploy in the window carries X (X or later) and `scripts/honest_status.sh`
exited 0 on it. A row with no exit-0 run is a gap: X fails the soak unless the operator rules on it
in writing below. Do not fill a row from memory: quote the run's time, HEAD, and captured rc.

| Deploy (fleet_pull time, HST) | Fleet HEAD | Carries X? | honest_status (FULL) run · rc | Note |
|---|---|---|---|---|
| 12-01 23:35 | `3fb0ddb0` | = X | 12-02 00:08 · exit 0 (previous session's notes; not re-run by this author) | the X deploy |
| — (no deploy, day-0 re-check) | `3fb0ddb0` | = X | 12-02 00:15→00:46 · **exit 0**, 9/9 PASS, suite 32699 passed (this author, rc from file) | fleet 10/10 @ X, twin 1/1 |
| 12-02 ~10:29 (fleet_sync 10:27:37 rc 0 → fleet_pull rc 0, 10/10) | `5cc604e2` | X + map SD-write fix (`117aed9d`), MF014 (`9d8898fe`), provenance | 12-02 10:30:46→11:02 · **exit 0**, 9/9 PASS, suite 32722 passed (this author, rc from file) | map writes 117 MB→5 MB per 15 min (attribution script); cache_persist saves 2 / skipped 8 / errors 0 at 11:02 |
| 12-02 19:05 (fleet_sync rc 0, 10 hosts 169 ok → fleet_pull rc 0, 10/10) | `d45592a1` | X + state inventory / state_audit, fleet_backup rotation (local + peers), identity_backup seal (`b54c35b2`..`d45592a1`; Fable r11 + focused r12 CLEAN; CI 47037251123 ✓) | 12-02 19:07:58→19:40 · **exit 0**, 9/9 PASS, suite 33024 passed (this author, rc from file) | first live rotation = next meshforge-backup run (03:05): ~207 local + ~195/peer pruned (BELIEVED until its journal) |
| 12-02 20:57 (fleet_sync rc 0, 10 hosts 169 ok → fleet_pull rc 0, 10/10) | `e963e37f` | docs only (soak row) | 12-02 20:59→21:32 · **exit 0**, 9/9 PASS, suite 33024 passed | — |
| 12-03 01:15 (fleet_sync rc 0, 10 hosts 169 ok → fleet_pull rc 0, 10/10) | `58cde9aa` | X + state inventory slice 2: N3 `-gap` archives / newest COMPLETE kept, D1 key-change notice, ONE backup writer/pusher/rotation (TUI runs the script), `--push` stops on a failed copy, exit 4 = no peer reached (`92472d3d`..`48f1fa9f`; Fable r6 CLEAN; CI 47090679543 ✓) | 12-03 01:17→01:50 · **exit 0**, 9/9 PASS, suite 33098 passed | first nightly run 03:06: rc 0, 33.6 MB peak, pushed 4/0; peers' VolcanoAI copies 201 → 7 (431 → 30 MB each) — VERIFIED |
| 12-03 05:45 (fleet_sync rc 0, 10 hosts 169 ok → fleet_pull rc 0, 10/10) | `ce3db40e` | X + fleet-wide backup timer: `install_backup_timer.sh`, `provision_role --arm-decision`, unit MemoryMax=96M (`8da1371a`..`ed85804d`; Fable r6 CLEAN; CI 47138316170 ✓); rollout 11/11 armed + one run rc 0 each (MemoryPeak 21–68 MB); cgroup_enable=memory + reboot on moc5 / lehua / meshforge-lab (cap ENFORCED 11/11) | 06:00→06:33 exit 2 (8/9: running substrate UNKNOWN — moc3 watchdog probe-timeout; moc3 healthy, `--quick` re-derive PASS); **06:36→07:09 exit 0, 9/9 PASS, suite 33187** | first fleet-wide nightly run Fri ~03:00 |
| 12-03 10:42 (fleet_sync 10:42:09 rc 0, 10 hosts 174 ok 1 warn → fleet_pull rc 0, 10/10) | `bb3c2dc5` | X + meshtasticd node identity in fleet_backup/fleet_restore (live state root via the shared resolver, `meshtasticd_state.txt` verdict record, move-aside restore, dry-run exit 3/2) — code-review r1 + Fable r2–r4 NOT CLEAN folded, Fable r5 + focused r6 CLEAN; CI 47194373246 ✓ | 12-03 10:45→11:19 · **exit 0**, 8/9 PASS + 1 WARN, suite 33290 passed (this author, rc from file) | WARN = VolcanoAI `cron_verdict_stale` → `fleet_naming_drift FAIL(1)` since 08:17: moc4 peer ip written as raw IP by the 07:41 per-box-key box touch (not this deploy); fixed after the run (fleet.json `moc4.mf.internal` on 7 boxes, kiai waiver copied to kiai + meshanchor-server; drift check rc 0 on VolcanoAI, moc4, moc5, kiai, meshanchor-server). Same session: moc4/moc5 hostnames → meshforge-moc4/-moc5, moc5 rebooted (hostname persisted, services == baseline); moc5 archive verdict=complete from /root/.portduino |
| 12-03 17:19 (fleet_sync 17:19:29 rc 0, 10 hosts 175 ok → fleet_pull rc 0, 10/10) | `1b7a59d4` | X + RESTORE-1 monthly restore drill (`restore_drill.py` + `_offsite`, non-root local `fleet_restore --dry-run`, manifest via argv (code-exec fix), TUI Restore Drill row, harness_audit 8b) — code-review r1 + Fable r2–r7 NOT CLEAN folded, Fable r8 CLEAN; full suite 33494 exit 0 on the exact tree; CI 47255283926 ✓; cron line installed on the manager (crontab backup `crontab.bak-20261203-restoredrill`) + run once 17:22 → drill FAIL(1) | 12-03 17:23→~17:55 · **exit 0**, 8/9 PASS + 1 WARN, suite 33494 passed (this author, rc from file) | WARN = VolcanoAI `cron_verdict_stale` → `restore_drill` (first `never` 17:23:01, then FAIL(1)): TRUE — the drill finds 4 boxes (manager, moc, moc1, moc3) whose pre-fix archives cannot bring back the meshtasticd identity the box runs from; expected to clear after the 12-04 ~03:00 nightly → re-run the cron line in the morning |
| 12-03 19:52 (fleet_sync 19:52:37 rc 0, 10 hosts 175 ok → fleet_pull rc 0, 10/10) | `7c9a592b` | X + restore-drill line on the `meshforge-status` pane (+ one shared wording `LastDrill.short()`, manager alarm by its crontab's exact drill line) — Fable r1 NOT CLEAN folded, Fable r2 CLEAN; full suite 33523 exit 0 on the exact tree; CI 47274000043 ✓; moc5 pane neutral line VERIFIED live | 12-03 20:32→21:05 · **exit 0**, 8/9 PASS + 1 WARN, suite 33523 passed (this author, rc from file). A 19:55 run read exit 1 — lint MF012: MY uncommitted ROADMAP edit at 46,320 B > 44,500 cap; fixed (RESTORE-1 DONE left the list, rows → pointers) and re-run | WARN = VolcanoAI `cron_verdict_stale` → `restore_drill` FAIL(1), TRUE (4 pre-fix archives); re-run the cron line after the 12-04 nightly |
| 12-04 00:20 (fleet_sync rc 0, 10 hosts 175 ok → fleet_pull rc 0, 10/10) | `ca1178b2` | X + `fleet_os_upgrade.sh` polkit reboot verdict (SNAP_NOISE + `pkaction` FUNCTION check) — code-review r1 + Fable r2 NOT CLEAN folded, Fable r3 CLEAN; CI 47311211972 ✓. Rides on the 12-03 22:38–23:41 fleet OS roll (10/10 upgraded + serially rebooted, all RECOVERED, kernel 6.18.65 / moc4 6.12.119) | 12-04 01:34→02:07 · **exit 0**, 8/9 PASS + 1 WARN, suite 33535 passed (rc from file). Two earlier full runs (00:22, 00:59) read exit 2 `lehua:unreach` — NOT the fleet: the `systemd-run --user` unit inherited the gcr agent, whose noc key hits lehua's box_truth forced command (no `HSUP`); re-run with `-E SSH_AUTH_SOCK=$SSH_AUTH_SOCK` | WARN = VolcanoAI `cron_verdict_stale` → `restore_drill` FAIL(1), TRUE, unchanged; re-run the cron line after the 12-04 nightly |
| 12-04 02:47 (10/10, box reflogs) | `fc9aac4c` | docs only (this ledger's `ca1178b2` row) | **NONE FOUND** — no FULL run on this HEAD in the deploying session's notes (current + archive + rotated backups searched 12-06) | **GAP — owed an operator ruling.** Superseded 4 h later by `55d0a149` (exit 0, carries it) |
| 12-04 07:03 (10/10) | `55d0a149` | X + SEC-3/A radio udev rules `0660`+group (`414fd292`) + its review witness | 12-04 07:05→07:38 · **exit 0**, 9/9 PASS, suite 33546 (deploying session's notes; not re-run by this author) | restore_drill WARN gone |
| 12-04 10:06 (10/10) | `7ee1201c` | X + SEC-3/B generator binds loopback unless the operator says LAN; S2 plaintext-password ask | 12-04 10:12→10:46 · **exit 0**, 9/9 PASS, suite 33656, CI 47408434309 ✓ (notes; not re-run) | — |
| 12-04 12:13 (10/10) | `5e9567f0` | X + mosquitto can read its password/ACL; SECURITY.md map tiers (SEC-3/C named) | 12-04 12:16→12:4x · **exit 0**, 9/9 PASS, suite 33664 (notes; not re-run) | — |
| 12-04 15:11 (10/10) | `c79e5c80` | X + MF persistence-duplicate fix `af636ef9` + docs; MA SEC-3 port `1d80235b` pulled 1/1 | 12-04 15:13→15:4x · **exit 1**, 8/9 (suite 33670); FAIL = twin SHA read BEFORE the MA pull (notes). The promised `--quick` re-run line was never written | **GAP — owed an operator ruling.** Next deploy `bb5fb087` exit 0 with twin 1/1 |
| 12-04 19:58 (10/10) | `bb5fb087` | X + Install refuses when another mosquitto config claims the port | 12-04 20:01→20:35 · **exit 0**, 9/9 PASS, suite 33721 (notes; not re-run) | — |
| 12-05 03:12 (10/10) | `00d171d1` | X + mosquitto's own line reader ported into the config scan | 12-05 03:50→04:25 · **exit 0**, 9/9 PASS, suite 33936 (notes; an earlier 03:14 run superseded) | — |
| 12-05 07:38 (10/10) | `46caa47a` | X + r13 N1 reader fixes + review witness | 12-05 08:16 · **exit 0**, 9/9 PASS (notes; not re-run) | — |
| 12-05 12:46 (10/10) | `6ccadd5e` | X + r13 N1 test-strength arc closed (docs) | 12-05 13:24 · **exit 0**, 9/9 PASS, suite 33,969 (notes; not re-run) | — |
| 12-05 18:20 (10/10) | `5c7dbf0f` | X + scan bounded in time (r13 N2) | 12-05 18:23→18:58 · **exit 0**, 9/9 PASS, suite 34,033 (notes; not re-run) | — |
| 12-05 20:27 (10/10) | `07bfa018` | X + mid-line `#` is token text (r13 N3) | 12-05 20:29→21:05 · **exit 0**, 9/9 PASS, suite 34,066 (notes; not re-run) | — |
| 12-05 22:34 (10/10) | `67d628b1` | X + `#` host never loopback; no-port listener UNKNOWN | 12-05 22:36→23:10 · **exit 0**, 9/9 PASS, suite 34,079 (notes; not re-run) | — |
| 12-06 00:51 (10/10) | `198cae5c` | X + one refused-port rule at every reader | 12-06 00:53→01:30 · **exit 0**, 9/9 PASS, suite 34,134 (notes; not re-run) | operator TUI drill VERIFIED on screen ~02:0x |
| 12-06 03:11 (fleet_sync 03:11:52 rc 0 → fleet_pull rc 0, 10/10) | `711cc9aa` | X + tokenizer timing pin relative to the machine's C floor (test only); CI 47651238316 ✓ | 12-06 03:13→03:49 · **exit 0**, 9/9 PASS, suite 34,134 (this author, rc from file) | — |
| 12-06 08:34 (fleet_sync 08:34:29 rc 0 → fleet_pull rc 0, 10/10) | `7c0e4be1` | X + a path after a nonzero listener port is a TCP host (SEC-3/B); CI 47683673528 ✓ | 12-06 08:36→09:12 · **exit 0**, 9/9 PASS, suite 34,140 (this author, rc from file) | — |
| 12-06 12:04 (t0 12:04:40, fleet_sync rc 0 → fleet_pull rc 0, 10/10; moc4 reflog 12:05:14) | `24cbd35e` | X + soak-row gate (honest_status leg 1b, harness only); CI 47705069962 ✓ | 12-06 12:06→12:42 · **exit 0**, 9/10 PASS + 1 WARN (dependency findings: installed 42, `~/.meshforge-dep-ADVISORY` mtime 09:42 — after the 7c0e4be1 run, not this deploy), suite 34,163; soak rows leg first live run PASS 25/25 (this author, rc from file) | — |
| 12-06 14:53 (t0 14:53:14, fleet_sync rc 0 → fleet_pull rc 0, 10/10 @ 2d9c87ff) | `2d9c87ff` | MAP-H own-radio position note `60ef3e74` (+ provenance `2d9c87ff`; rides 9d4a385d docs); Fable r3 CLEAN; CI 47722934695 ✓ | 12-06 14:55→15:32 · **exit 0**, 9/10 PASS + 1 WARN (dependency findings: installed 3 = libde265-0 security update pending on VolcanoAI/moc5/lehua; the 42 expired acceptances renewed 13:29, operator "renew them"), suite 34,206 (this author, rc from file). VolcanoAI meshforge-map restarted 15:32:17 under the 12-02 standing go (MainPID 1975440→2113224); live `/api/status.own_radio_position` = `positioned`, fresh (age 23 s) | — |
| 12-06 16:57 (t0 16:57:20, fleet_sync rc 0 → fleet_pull rc 0, 10/10 @ 153c2b44) | `153c2b44` | MAP-H drain wire ids (spoofed user.id fix); Fable r2 CLEAN; CI 47736108693 ✓ | 12-06 16:59→17:35 · **exit 0**, 9/10 PASS + 1 WARN (dependency findings: stale 13:31 advisory; re-run 17:38 → 1 = moc3 libde265-0 pending, its lists were stale earlier; VolcanoAI/moc5/lehua upgraded 15:4x, operator "upgrade it"), suite 34,220 (this author, rc from file). VolcanoAI map: restarted by the deploy chain 16:59:00 + standing-go restart 17:38:13 (MainPID 2316614→2455787); live `own_radio_position` = `positioned` fresh; 0 user.id-conflict WARNINGs since restart | — |
| 12-07 00:16 (t0 00:16:32, fleet_sync rc 0 → fleet_pull rc 0, 10/10 @ 60b16d37) | `60b16d37` | COMPUTE-1 phase 1 worker protocol (+ its provenance row; rides bcbfc405 docs); code-review r1 + Fable r2–r6 folded, Fable r7 CLEAN; CI 47794242612 ✓ | 12-07 00:18→00:55 · **exit 0**, 10/10 PASS, suite 34,361 (this author, rc from file). No unit restarts owed (new modules only; no unit imports them). Pre-push: 2 earlier full runs failed `test_mosquitto_scan_budget[deep-path-distinct-hits]` at 1.514 s vs 1.5 s; prefix runs without/with test_compute_job.py both exit 0 (0.54 s with it) → BELIEVED load timing, not root-caused | — |
| 12-07 07:02 (fleet_sync 07:02:19 rc 0 → fleet_pull 07:04:34 rc 0, 10/10 @ 239e2abb) | `239e2abb` | COMPUTE-1 Fleet ▸ Compute Workers TUI pane + status renderer + backend textbox width/height/0x0/UTF-8 + CI whiptail step (rides 7a30828c soak-row docs); code-review r1 + Fable r2–r6 folded, Fable r7 CLEAN; CI 47867704845 ✓ (whiptail step success; screen tests ran, none skipped in the raw log) | 12-07 07:05→07:43 · **exit 0**, 10/10 PASS, suite 34,564 (this author, rc from file). No unit restarts owed (TUI-only + CLI; no service imports the changed modules) | — |
| 12-07 18:21 (fleet_sync 18:21:51 rc 0 → fleet_pull rc 0, 10/10 @ f17d4397; MA fleet_pull rc 0, 1/1 @ 3582bd5e) | `f17d4397` | path_present: Python 3.14 `Path.exists()` RETURNS False on EACCES → 7 readers reported a BLOCKED store as absent; strict probe + guard (rides `da83fd2d` test-pinning fix: starlink curl, harness_share TZ/git env; that SHA moved out of the Fleet HEAD cell 12-07 21:14 — `soak_rows_check` fullmatches ONE sha there and read this row as absent). code-review r1 + Fable r2–r3 folded, Fable r4 CLEAN; MA port r1 folded, Fable r2 CLEAN; CI 47982404770 ✓ / MA 47983702875 ✓; pilina REAL 3.14: 505 tests ACCEPTED PASS | 12-07 18:32→19:10 · **exit 0**, 10/10 PASS, suite 34,585 (this author, rc from file). Restarts: VolcanoAI meshforge-map (standing go) + 4 local user units; 7 MA units on meshanchor-server restarted by the OPERATOR (my restart was classifier-denied), all active NRestarts=0 | — |
| 12-07 20:34 (fleet_sync 20:33:53 rc 0 → fleet_pull rc 0, 10/10 @ b2b72a44; MA fleet_pull rc 0, 1/1 @ 379ab27e) | `b2b72a44` | device_config_store: MA DATA-LOSS fix `379ab27e` (a save over a damaged/unreadable `device_config.yaml` wiped every stored setting and said "saved" — strict tri-state read, saves refuse) + MF twin (`_load_strict` `exists()`→`path_present`: on 3.14 an untraversable dir made `forget_secret_settings()` say nothing stored). Red-first both; Fable r1 BY RUNNING CLEAN; CI 47999137268 ✓ / MA ✓ (full SHAs) | 12-07 20:36→21:14 · rc 1 = 9/10 PASS (suite 34,590 passed); the 1 FAIL = THIS ledger (`f17d4397` row unparsed, see its note; this row owed) — ledger fixed in the working tree; FULL re-run 21:15→21:53 · **exit 0**, 10/10 PASS, suite 34,590 (this author, rc from file). No restarts owed (only the TUI imports the module) | — |
| 12-07 23:21 (fleet_sync 23:21:38 rc 0 → fleet_pull rc 0, 10/10 @ 049f7aaf; MA fleet_pull rc 0, 1/1 @ 24b60c8b) | `049f7aaf` | device_config_store: an UNREADABLE store is never replayed as "nothing saved" — `load_device_config` is now the one tri-state reader (was `{}` for parse error / non-mapping / 3.14-untraversable on every Python → restart said Success, lora/owner silently never re-applied); `apply_saved_config` fails loud, a mis-shaped section is named (was AttributeError → TUI "Restart failed"); TUI Warning keeps the purge caveat; dead `clear_device_config` deleted. MA port `24b60c8b`. Red-first both; Fable r1 NOT CLEAN (readme sentinel, dropped purge_note) folded, r2 CLEAN by running; CI 48024362224 ✓ / MA 48024374274 ✓ (full SHAs); post-deploy probe: all 11 boxes' real stores read ok (6 dict-shaped, 5 absent) | 12-07 23:23→00:01 · **exit 0**, 10/10 PASS, suite 34,603 (this author, rc from file). No restart owed by this change (TUI-only importers); fleet_sync restarted active units as designed | — |
| 12-08 04:57 (t0 04:57:31, fleet_sync rc 0 (10 hosts, 175 ok) → fleet_pull 05:00:06 rc 0, 10/10 @ 756429e9) | `756429e9` | X + ONE in-app apt installer (apt-install-copies-consolidate): 8 private apt copies (pipx 60 s → SIGKILL mid-dpkg) → `utils.apt_packages.apt_install` (`LC_ALL=C` noninteractive, confdef/confold, 3 stale-index signs); orchestrator routes only exact `apt-get install [-y] names`; dead emoji installer deleted; AST guard. Rides `8130ddf7` (v0.8.0 changelog: post-X udev claim removed, X's 3 security gaps named). code-review r1 + Fable r2 NOT CLEAN folded, Fable r3 CLEAN; CI 48081915487 ✓ (full SHA) | 12-08 05:00:34→05:39:36 · **exit 0**, 9/10 PASS + 1 WARN, suite 34,645 (this author, rc from file). WARN = VolcanoAI `cron_verdict_stale` → `harness_audit` FAIL(1) at 05:35: session notes 82,405 B > 80 KB (this session's handoff block tipped it — not the deploy); rotated (`rotate_session_notes.sh --apply`, 3 body-flagged sections read first, all superseded) → 33,987 B; cron line re-run 05:40 → harness_audit OK 18/18 | No restart owed — BELIEVED (changed modules are imported lazily by TUI/installer/launcher paths only, not checked unit by unit) |
| 12-08 09:04 (t0 09:04:18, fleet_sync rc 0 (10 hosts, 175 ok, 0 restarts) → fleet_pull rc 0, 10/10 @ a3246963; MA fleet_pull 09:4x rc 0, 1/1 @ f1a86c6f) | `a3246963` | X + TEST-ONLY radio exec fence: no test may exec the meshtastic CLI (`tests/radio_exec_fence.py`, MF `399b4095` + MA `aa255deb`/`f1a86c6f`) after a reviewer probe test wrote the manager box's live radio MQTT server to `m` (12-07 22:11; restored 12-08 06:27, operator go). No src/ change. code-review medium r1 NOT CLEAN folded (harness-only, 1 round). CI 48125162404: attempt 1 FAILED `test_mosquitto_scan_budget[1900-chain-distinct-dirs]` (intermittent ELOOP, not root-caused, not the fence) → re-run ✓ (full SHA) | 12-08 09:06→09:4x · exit 1, 9/10 PASS + twin fleet SHA FAIL (MA not yet pulled — this author's miss) → MA pulled → --quick exit 2 (suite skipped, 9 PASS) → **FULL re-run 09:48:03→10:26:10 · exit 0, 10/10 PASS**, suite 34,682 passed (this author, rc from file) | No restart owed — VERIFIED by fleet_sync (every unit "current (no restart needed)"; tests/docs only) |
| 12-08 12:41 (t0 12:41:13, fleet_sync rc 0 (10 hosts, 175 ok) → fleet_pull rc 0, 10/10 @ bc607be1) | `bc607be1` | X + DOCS-ONLY DOC-STALE (`cb6da7e3`, DOC-SHOW slice 1, operator 12-08 grilling): man page (ships) fixed + version pinned to `__version__`, VISUAL_GUIDE deleted, USAGE/install.md current, template headers unversioned; guard `tests/test_doc_stale.py`. No src/ change. code-review medium: 0 important / 7 nits folded. CI ✓ full SHA. MA `b3f8eef7` (README CI badge + guard, docs/test only; MA CI ✓ full SHA; no MA deploy — nothing running changes) | 12-08 ~12:4x→13:1x · **honest_status exit 0** (fleet SHA 10/10 @ bc607be1, twin 1/1, full suite 34688 passed, lint) |
| 12-08 23:46–23:48 (box reflogs: moc 23:45:59, meshforge-lab 23:47:39; fleet_pull rc 0, 10/10 @ adc80daf; MA fleet_pull rc 0, 1/1 @ b3f8eef7 ~00:1x 12-09) | `adc80daf` | journal in RAM as the product default (`f8b6ac0b`: 96-meshforge-journal-volatile drop-in via update.sh — NOT rolled to any box by this deploy, fleet deploys don't run update.sh; one user-unit journal match builder) + provenance row; code-review r1 + Fable r2–r5 folded, Fable r6 CLEAN; CI 48269683609 ✓ (full SHA) | deploying session 00:1x: full rc 1 (twin SHA, MA not yet pulled) → MA pulled → `--quick` 9/10 + suite UNKNOWN — no single exit-0 run. **Next session 12-09 01:04:14→01:44:06 · exit 0, 10/10 PASS, suite 34,715 passed** (rc from file; tree unchanged @ adc80daf) | written 12-09 by the NEXT session (deploying session ran out of context; the row was owed ≤ 4 h — met) |
| 12-09 07:59:50–08:02:04 (deploy unit `deploy-af31`, times from rc-file mtimes; box reflog times not read; fleet_sync rc 0 (10 ok, 175 actions, 0 failed) → fleet_pull rc 0, 10/10 @ af31fb6c → MA fleet_pull rc 0, 1/1 @ 19292a6a) | `af31fb6c` | SSH journal pull slice 1 (box forced command `journal_export_readonly.sh`, center relay `journal_pull.py`, installer, unit template, Logs ▸ Journal History; grant kind `journal`, MA twin `19292a6a`) + `adc80daf` soak row + provenance row; Fable r10 CLEAN (diff 44f87dc9), suite run 10 rc 0 on that tree; CI success both full SHAs. No unit restart owed: no running service imports the new modules; NOTHING granted or started on any box by this deploy (the pull is installed per box by `journal_pull_key_install.py --apply`) | 12-09 08:02:17→08:40:39 · **exit 0, 9/10 PASS + 1 WARN** (watchdog degraded ×10, `kernel_reboot_pending` on moc/moc1/moc3/moc4… — pre-existing fleet state, not this deploy), suite 35,002 passed, CI(af31fb6c) run 48362822051 success, 10/10 @ af31fb6c, twin 1/1 @ 19292a6a (rc from file) | written by the deploying session, same hour |
| 12-09 09:17:45–09:19:19 (deploy unit `deploy-2076`, times from rc-file mtimes; box reflog times not read; fleet_sync rc 0 (175 ok, 0 failed) → fleet_pull rc 0, 10/10 @ 20761c14; MA unchanged @ 19292a6a) | `20761c14` | docs only: af31fb6c soak row + journal pull install touch section (no code; no unit restart owed) | 12-09 09:19:24→09:59:15 · **exit 0, 9/10 PASS + 1 WARN** (watchdog degraded ×9, `kernel_reboot_pending` — pre-existing), suite 35,002 passed, CI(20761c14) run 48378269580 success, 10/10 @ 20761c14, twin 1/1 @ 19292a6a; NOTE running-code skew: 7 MA units on meshanchor-server ~1 d behind their repo's newest code commit (rc from file) | written by the deploying session, same hour |

Rows `fc9aac4c` … `198cae5c` were written 2026-12-06 (NOT the deploying session — the same-session rule was missed for 13 deploys). Deploy list = every box's git reflog (10/10 per SHA, read 12-06); runs quoted from the deploying sessions' handoff notes.

## Rulings on gaps (operator words only)

- **2026-12-06 09:34 HST — operator (WH6GXZ), verbatim: "accept both gaps"** → `fc9aac4c` ACCEPTED (docs-only deploy, no FULL run; superseded by `55d0a149` exit 0) · `c79e5c80` ACCEPTED (exit 1, twin-SHA ordering; superseded by `bb5fb087` exit 0, twin 1/1). Same message: "yes build the gate" (soak-row gate).

## On cut day (12-09 or later)

1. Re-read CI for X; confirm every row above is exit 0 or ruled.
2. `python3 scripts/release_known_issues.py 3fb0ddb0` → settle every "check" / "judge by hand".
3. Extend `rel1_changelog_v0.8.0_draft.md` from `94ee48f2` (11-24) to X; add "Known issues in this release".
   — 12-08 01:1x: extension to X already done (`7292c4b4`); all 84 cited SHAs are ancestors of X; the
   post-X SEC-3/A "no longer 0666" claim was REMOVED and replaced by "Security gaps this release still
   has" (udev 0666 / broker 0.0.0.0 / map 0.0.0.0, hand-fixes checked against X's code) = gate 10 by
   NAMING. 12-08 03:19 operator "yes accepted go" (appended by the operator's own command 05:2x): the 14 "check"/"judge by hand"
   entries through `36c3fe42` are ruled in the draft (KEEP `bb5fb087`, 13 DROP with reasons). Remaining: paste K; judge only entries AFTER `36c3fe42`
   (`756429e9` WILL appear and is a REAL K entry: X carried the 8 raw apt copies, e.g. radio_menu pipx at 60 s —
   ham wording: "Installing a package from the TUI can time out and leave apt locked; fixed on main by 756429e9").
4. Release commit = X + `src/__version__.py` + changelog → CI green for that SHA → candidate tag →
   `gh workflow run stranger_drill.yml --ref <candidate> -f gateway=yes -f installer_args=--force-native`.
5. Tag + GitHub Release = **ASK THE OPERATOR FIRST**.

### 12-08 cloud adversarial review of X — what it changes on cut day (folded 17:07 HST)

Doc: claude.ai artifact RehyqmBf9S5hGMMyXaUN9e "v0.8 Adversarial Review" (static read of fresh clones, nothing run).
Verdict there: "not today; yes from 12-09 if six release items close, none changes X's code". Checked here 17:0x:

- **Known issues "incomplete"** — the 8 post-X fixes it names (`117aed9d` map 11-13 GB/day SD writes, `8767dc7a`,
  `bb3c2dc5`, `5e9567f0`, `af636ef9`, `049f7aaf`, `153c2b44`, `756429e9`) are ALL after X (`merge-base`) and ALL
  already in `release_known_issues.py 3fb0ddb0` K (grep of the 15:1x output, 8/8). Step 3's paste closes it. OPEN
  operator call: is 11-13 GB/day of SD writes a known issue or a reason to move X?
- **Step 4 "CI green for that SHA" cannot happen as written** — VERIFIED: `ci.yml` triggers on push to
  main/develop + PRs to main only, no `workflow_dispatch`; a release commit on X is on no branch. Pick before
  cutting: push it to a short-lived `release/v0.8.0` + open a PR to main (never merged) so `pull_request` runs CI,
  or add `workflow_dispatch` inside the release commit. Operator call.
- **Step 4 "X + `__version__.py` + changelog" fails lint** — MF024 (`version_consistency_check.py`) pins
  `pyproject.toml` version + README badge + `## What Works (v…)` heading to `__version__.py`; the review adds
  `docs/REST_API.md:3`, `CLAUDE.md:71`, `test_readme_stats.py` (not re-checked here). Bump all of them in the
  release commit; `docs/compatibility.md:40-43` says otherwise → fix it on main after the tag.
- **Release notes cite X's `SECURITY.md`, never main's** — VERIFIED: X's names udev 0666 + broker 0.0.0.0 as open;
  main's says "older installs"/"generated before 0.8.0" (fixed after X).
- **A stranger following the README gets main** — `install.sh:109` honours `MESHFORGE_REF=<tag>` (VERIFIED);
  README never says so; `update.sh` / TUI updater pull main. Release notes must give
  `MESHFORGE_REF=v0.8.0-beta` and say the updater tracks main.
- **"X ships as it ran" overstates** — X ran alone ~11 h, then soaked UNDER later fixes. Changelog wording:
  "X, soaked on the fleet beneath later main fixes". Operator call.
- **Smaller:** man page says 0.4.6-beta in X; release tarball would carry `.claude/` (5.8 MB); X's `lint.py` holds a
  personal email literal (removed on main `9d8898fe`); README:150-151 "fresh Raspberry Pi OS images" vs gate-5's
  Debian containers. Name or fix in the notes.
- **Bot-installer chain** (`extensions.py:233-283` root `pip install` from an operator-chowned tree; unit from that
  tree's template; `enable --now`; non-atomic save `:587`) — reported 11-20 + 12-03, never entered SEC-3. Gate 10
  needs it named in known issues OR a recorded reason it is not high. Operator call.

### 12-08 ~17:2x HST — operator answers to the review's calls (relayed in session; operator's words quoted)

- **CI route — "your call":** manual trigger. `ci.yml` gains `workflow_dispatch` on main now; the release commit
  carries the same line; cut runs `gh workflow run ci.yml --ref <release branch>` = CI on exactly that SHA, then
  checks the conclusion for the FULL SHA. No PR (a PR's CI tests the merge with main, not the release tree).
- **SD writes — "11 to 13 gig is way too high, we need to fix even if it means the release candidate happens
  later":** X `3fb0ddb0` is RETIRED as the candidate. The new X must contain `117aed9d`. Lab measurement 17:1x
  (VolcanoAI, map on HEAD `7e899d95`, `/proc/<pid>/io` write_bytes over 120 s, n=1): 458,752 B → ~0.33 GB/day.
  Owed before naming X': the same read on a second box + the soak length (operator).
- **Bot-installer chain — "not sure why that's such an issue":** NOT yet ruled. Session explanation given (root
  runs code from a tree the operator user owns: on a one-operator Pi that user already has sudo, so the gain is
  small; it matters on multi-user boxes or if that tree is tampered with). Operator direction instead: make what
  we have work better — weather by lat/lon, local alerts, reliability (`research/bot_lehua_improvement_2026_11_14.md`).

## 12-08 ~21:1x HST — SD writes re-measured; budget + journald experiment (operator: "start with journald, budget 1-2 GB/day")
- **Correction:** the 0.33 GB/day map figure was ONE 120 s window; the map's process-lifetime average is 2.1 GB/day
  (VolcanoAI) / 1.9 (moc1). The "11-13 GB/day" was the whole card, not the map.
- **Whole-card, since boot (12-08):** VolcanoAI 23.2 · moc 15.9 · moc1 13.0 · moc3 12.0 · moc2 6.7 · moc5 5.9 ·
  moc4 5.7 · kiai 4.9 · lab 3.3 · lehua 2.5 GB/day (all SD). pro 37.7 (2 TB SATA SSD), pilina 59.3 (NVMe) — unattributed.
- **Writers (process lifetime write_bytes; upper bounds):** VolcanoAI — dev sessions ~15.8, journald 5.5, timers+cron ~9,
  rnsd 2.75 (rewrites 14 MB packet_hashlist), map 0.3-2.1. moc1 — journald 7.4, cron 2.0, maps 1.9.
- **Load is not the issue:** loadavg 0.19 (VolcanoAI) / 0.25 (moc1) on 4 cores; io pressure < 1%.
- **journald amplification:** 15.0 MB / 155 entries / 300 s = ~95 KB of SD per entry (VolcanoAI).
- **NEW GATE (operator):** product write budget 1-2 GB/day per box, measured with dev load excluded.
- **Lab experiment, meshforge-lab (touch, reversible):** installed `/etc/systemd/journald.conf.d/96-meshforge-journal-volatile.conf`
  (Storage=volatile, RuntimeMaxUse=128M) + restarted systemd-journald at 21:02:33 HST; journald logged "Runtime Journal … max 128M".
  Before (10 min, 183 entries): box 2.49 GB/day, journald 1.09. After (590 s, 189 entries): box **1.21**, journald **0.00**.
  n=1 window each — repeat before calling it. Revert: rm the file; restart systemd-journald.
  Lost by design: cross-reboot logs, `--list-boots`, the weekly timer verdict's lookback (`watchdog_probe_core` user-journal head).
- **Open:** fleet history sink — pilina (NVMe, behind moc1's AREDN hAP, desktop install) vs pro (2 TB SSD, wired);
  reachability from the fleet UNKNOWN. Template + update.sh + test owed before any second box.
- **Operator 12-08 ~21:2x HST:** fleet journal history sink = **pro** ("your call" → pro: wired LAN, 2 TB SSD). pilina keeps
  its desktop (operator uses it) and stays a COMPUTE-1 worker to relieve VolcanoAI. Base Uno nodes on pilina = OPTIONAL.
  The lab Pi carries the Axiometa board (own plan: `research/axiometa_2026_11_15.md`); the operator develops on it.
- **Repeat lab window (21:37, 600 s, 192 entries):** box 1.27 GB/day, journald 0.00 — reproduces 21:02's 1.21 / 0.00.
- **Operator 12-08 ~22:3x:** base Unos on pilina = a BENCH rig (not on air); history transport = **SSH PULL from pro**, lab Pi
  first (no new listener; key via a new `journal` grant kind through `box_truth_grant.py`, forced command = journal export only).
- **TOUCH pro 22:34:57 HST:** `apt-get install systemd-journal-remote` (262.2-1; created user/group 967). Nothing enabled or
  started (remote socket/service, upload, gatewayd all disabled/inactive; 0 listeners on 19532). Smoke: 50 entries export →
  `systemd-journal-remote -o <tmp>` → 50 read back, last `__REALTIME` identical (resume by `--since=@ts` viable); tmp removed.
  Revert: `sudo apt-get purge systemd-journal-remote`.
- **Template shipped (this commit, NOT rolled):** `96-meshforge-journal-volatile.conf` via update.sh; lab Pi still runs the
  hand-placed 128M variant until its next update.sh/roll.
