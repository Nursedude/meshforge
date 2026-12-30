# REAL-PI-1 checklist: expected results, written BEFORE the test

**Status 2026-12-29:** operator: this test WAITS for the new release commit X (after BIC-4 and SEND-2). `c5655659` is
retired and there is no X now. The dates and the X below are from 12-28 and no longer hold.

Plan and rules: `moc4_real_pi_test_2026_12_28.md`. Drafted 2026-12-28, not dry-run yet (dry-run: 12-30, on a drill box).
Do not edit an expected result after its stage starts. A wrong expectation is a result: write what happened beside it.

**X** = the release commit recorded on 12-29. If X is not recorded by then, do not start.
**Basis of each expectation:** `R` = read in our code or guide · `D` = seen in a drill with a simulated radio · `M` = measured on moc4 on 12-28 · `G` = a guess.
**Results allowed:** YES / NO / COULD NOT TELL. The third is never a pass.

## Settle before the day
1. **Spare HAT?** The 10-30 plan had a factory-new spare RAK HAT and a RAK Base Duo "never on air". If the HAT is still free, fit it on moc4
   for stages B to D: probably no second node with moc4's number. It adds a header re-fit each way, so check the radio's init line after each. Only the operator knows. Default: moc4's own HAT.
2. **Spare Pi 4: NO** (operator 12-28). So moc4 is the board and is off the fleet during the test. Only the spare HAT is still a question.
3. **The rest of the operator's list** of how fresh installs fail ("there's more").
4. **Region.** The gateway test sends nothing by radio, so it runs with the region UNSET. A radio-to-radio message needs the region set
   AND the real identity. That is stage 5 only, on the old card. On the new card "a message arrives" means the Reticulum half, and we say so.

## Safety, in this order
- [ ] No deploy that day, and the 12-29 deploy has its full honest_status exit 0.
- [ ] Declare it (operator's word, manager box): `python3 scripts/fleet_posture.py declare moc4 detached --until +12h --reason "REAL-PI-1"`
      Expected: honest_status leaves moc4 out of its counts and prints `moc4:detached` or `moc4:dormant` (R). It covers 10 boxes that day, not 11.
- [ ] Write in the soak record: moc4 was off X from HH:MM to HH:MM. The soak claim is then "10 boxes without a break, moc4 with one".
- [ ] `sudo poweroff`, wait for the green light to stop, pull the power, THEN swap cards. Old card in a labelled bag.
- [ ] In Raspberry Pi Imager use the name `moc4-test`, a NEW user and a NEW ssh key made for this test. Never the fleet key: the board gets
      the same network address, and with the fleet key our own jobs could log in and change the test box.
- [ ] Watch it with its own known-hosts file, and never accept the new key under the name moc4:
      `ssh -i <test key> -o UserKnownHostsFile=~/.ssh/known_hosts_moc4test <user>@<address>`
- [ ] Expect "declared off but answering" and identity notices about moc4. They are ours, not faults.

## Stages
| Stage | Card | What is done | Who types |
|---|---|---|---|
| A control | old | nothing, only measure | model, read-only |
| B fresh | new, OS 13 | README + `docs/install.md`: Fresh Install, then the README gateway steps | operator, guide only |
| C old release | same, wiped, OS 12 | the v0.7.0-beta README; then the gateway steps | operator, guide only |
| D upgrade | same | `docs/install.md` "Upgrade / Reinstall", Option 1 | operator, guide only |
| E control | old | nothing, only measure | model, read-only |

- **B:** the guide clones `main`, not X. Write down `git rev-parse HEAD`. If it is not X, list what differs; tests, drills and docs only = go on.
- **C:** clone, then `git checkout -B main v0.7.0-beta` BEFORE the installer. This is the one step that is not in a guide. A user of that
  release had `main` there, and the updater must be able to move `main` forward.
- The model stays silent in B to D unless there is a danger. Each place the operator stops to think gets a line with the time.

## Checks and expected results
A and E columns = moc4 on 12-28 19:05. "same" = same as A.

| # | Question, and where the answer comes from | A, E | B fresh X on 13 | C v0.7.0 on 12 | D upgraded |
|---|---|---|---|---|---|
| 1 | **Install** ends and says what failed. Screen + its log | n/a | exit 0, no hidden question (D) | may stop on a keep-or-replace question about `config.yaml`: press Enter (D) | exit 0 twice (D) |
| 2 | **HAT menu** offers this board | n/a | **likely NO clear name** (R): our names cover RAK6421 with the 13300 only; this module is a 13302. It may show as a raw file name | same as B (R) | not asked |
| 3 | **Radio loads:** `journalctl -u meshtasticd -b`, "init result 0", not "sim" | YES, `lora-RAK6421-13302-slot2.yaml` (M: file only; init line not read) | YES if the 13302 slot 2 file is picked; NO with 13300 or `auto` (G) | same as B (G) | YES, same file, untouched (R) |
| 4 | **Nothing is sent** while the region is UNSET. Our SDR + a neighbour's log, 15 min | n/a | nothing from this node (G) | same | same |
| 5 | **Another node is heard:** a node in the list, newer than this boot | YES (G) | COULD NOT TELL is likely: we do not know if it listens with no region (G) | same | same |
| 6 | **Guide says how to set the region** | n/a | only the installer's last screen says it; README and install.md do not (R) | not read | same as B |
| 7 | **Services** running, none failed: `systemctl --failed` | map, watchdog, meshtasticd, rnsd, mosquitto running; none failed (M) | meshtasticd, rnsd, map, mosquitto; none failed (R). **Watchdog probably missing** (R, INST-1) | meshtasticd and rnsd; the rest unknown | no fewer than C, none failed (D) |
| 8 | **Map page** opened on the phone, `http://<address>:5000/` | port open (M); page not opened | opens, and shows a node or says why it cannot (G) | unknown | same as B; browser reloaded once (G) |
| 9 | **Logs:** a new line from each service since its start; a new line in `~/.config/meshforge/logs` after opening the app | not read | YES, file owned by the user, not root (G) | the folder may be owned by root (D) | the guide's `chown` cures it if so (R) |
| 10 | **Versions:** app commit, rns, lxmf, meshtasticd | commit `c5655659` on 12-28; meshtasticd 2.7.26 (M) | X; rns 1.3.9+mf.1, lxmf 1.0.1+mf.15 (R); meshtasticd NEWER than ours, whatever the repository serves (G) | v0.7.0-beta; rns 1.3.8+mf.5, lxmf 1.0.1+mf.8 (R) | app env as B. **rnsd's own copy stays old** (D): compare BOTH |
| 11 | **Reticulum answers:** `rnstatus` as the user, in 30 s | rnsd running (M); not asked | YES (D) | YES (D) | YES, and the SAME address as in C (D) |
| 12 | **A message ARRIVES** (Reticulum half): stop NomadNet, `python3 scripts/validate_mesh_to_rns.py --timeout 300`, exit 0 | n/a, not a gateway | ARRIVED; seconds (D) | ARRIVED but slow, up to 15 min; the script is not in v0.7.0, bring it from X and use `--timeout 900` (D) | ARRIVED; seconds, once the stamp step is done (D) |
| 13 | **After a reboot** 3, 7, 8, 11 and 12 again | E: a boot by itself | same answers (G) | skip | same answers (G) |
| 14 | **The app tells the truth:** its dashboard against 3, 7, 8, 11 | agrees (G) | agrees (G) | not judged, old | agrees (G) |
| 15 | **`verify_post_install.sh`** agrees with 3 to 12 | n/a | agrees; anything it passes and we saw fail is a finding (G) | n/a | same |
| 16 | **Message by radio,** both ways, with another fleet node | E only: YES both ways (G) | NOT TESTED, region unset | NOT TESTED | NOT TESTED |
| 17 | **A NEW NomadNet user** (operator yes 12-30): NomadNet with a new identity, on no list, finds the gateway and writes to it by the guide alone. Can they say what happened to it, without a log? | n/a, not a gateway | sent: YES, a new install lets every sender in (R). Answer comes back: NO until their address is in `rns.default_lxmf_destination` by hand, and nothing says so (R). "Can they tell?" NO (G) | not judged, old | same as B |

Row 17: the region is UNSET on the new card, so no radio node and no bot can answer. Use the drill's stand-in for the mesh side; the
bot itself is NOT TESTED here. The guide has no such steps yet: write them (who may send, who gets answers) before the day.

Row 10, meshtasticd: also run `objdump -T "$(command -v meshtasticd)" | grep -c pthread_detach` and record it. On the new card we record what
a stranger gets and do not hold or swap it. The fleet rule about holding the package still stands for the old card.

## When to stop
- It transmits with no region set → power off at once.
- A message to the wrong place, lost user data, or a security hole → stop, record, tell the operator. Only these can move X.
- Anything else → record first, finish the stage if possible, then fix. It goes to known issues.
- E differs from A → the test changed moc4 or the site changed. No result from B to D counts until that is explained.

## After
- [ ] Old card in, `fleet_posture.py clear moc4`, E measured, moc4 on the same commit as the fleet.
- [ ] One row per check in the results sheet, with the evidence line. n = 1 is said in the summary.
- [ ] Each NO becomes a drill check, a fix or a known issue, the same day.

## What this test cannot show
USB radios, a Pi 5, other HATs, `reinstall.sh` on a real radio, weeks of running, and a user who has never seen MeshForge: the operator knows it.
Radio to Reticulum in one piece is not shown on the new card.
