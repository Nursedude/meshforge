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

## Rulings on gaps (operator words only)

_None yet._

## On cut day (12-09 or later)

1. Re-read CI for X; confirm every row above is exit 0 or ruled.
2. `python3 scripts/release_known_issues.py 3fb0ddb0` → settle every "check" / "judge by hand".
3. Extend `rel1_changelog_v0.8.0_draft.md` from `94ee48f2` (11-24) to X; add "Known issues in this release".
4. Release commit = X + `src/__version__.py` + changelog → CI green for that SHA → candidate tag →
   `gh workflow run stranger_drill.yml --ref <candidate> -f gateway=yes -f installer_args=--force-native`.
5. Tag + GitHub Release = **ASK THE OPERATOR FIRST**.
