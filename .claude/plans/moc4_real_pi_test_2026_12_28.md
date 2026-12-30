# REAL-PI-1: a new user's install and upgrade, on moc4 with a real radio

**Status 2026-12-29:** operator: this test WAITS for the new release commit X (after BIC-4 and SEND-2). `c5655659` is
retired and there is no X now. The dates and the X below are from 12-28 and no longer hold.

Agreed with the operator 2026-12-28 ("yes, plan it that way", "it's science ala best practices").
**Expected results (step 0): `moc4_real_pi_checklist_2026_12_28.md`, drafted 12-28.** Earlier versions of this test: `malihini` (10-04, .claude/plans/malihini_stranger_box_2026_10_04.md) and the lab card swap (10-30, notes archive line 930).
Not started. No date until the new X, then before the v0.8.0 tag; the operator picks a day with no deploy.
The real move of moc4 to trixie is separate, after the tag: `.claude/plans/os_moc4_trixie_2026_12_28.md`.

**Question:** does MeshForge install and upgrade on a clean Pi with a real LoRa HAT, by the written guide alone?
**Why:** the drills use a simulated radio, and our own boxes carry old settings that hide what a new user meets.

**Board:** Pi 4B Rev 1.5, 4 GB, RAK6421 + 13302 HAT, not a gateway. ONE spare SD card. The old card is never written.

**Results sheet (private page, operator taps on the phone):** https://claude.ai/artifact/CE8UtWQJz3xdENd51NVSqc . Read it with db_list on slug 5ae9cdf3-554c-4b84-8162-4fc3f06f0437, collections `results` and `notes`. Source: `~/.claude/plans/moc4_real_pi_test_page/index.html`.

## Order
0. Write the expected result of every step first.
1. CONTROL: measure moc4 on its old card.
2. New card: Raspberry Pi OS 13, fresh install of the release commit. Measure.
3. Same card wiped: Raspberry Pi OS 12, v0.7.0-beta. Measure.
4. Upgrade by `docs/install.md` only. Measure.
5. CONTROL again: old card back in, same measurements.

## Checklist, the same every time (each line ends at the thing itself)
From the operator's list of how fresh installs fail: silent failure, environment, LoRa node not loading, wrong or
outdated versions, "says it works when it doesn't", logging, maps, RNS (the biggest), "there's more" (ASK for the rest).
- radio: the HAT loads, and another node is heard
- map: the page opens and shows a node, or says why not
- logs: a new line from each service since its start, and the app's own log file
- versions: installed against pinned, radio software included
- Reticulum: rnsd answers, keeps its identity, and a message ARRIVES
- every place the tester had to stop and think (the operator follows only the guide)

## Rules
One change at a time. Record before fixing. "Could not tell" is never a pass. One run is one run.
A finding moves the release commit only for wrong delivery, data loss or a security hole; else it is a known issue.

## Care
- A new card is probably the same node number with a new key. Check that nothing is sent while the region is UNSET, and
  leave it unset. Restore the real identity from backup before any over-the-air test.
- Declare moc4 offline first (`scripts/fleet_posture.py`) and check what `honest_status` does with that.
- meshtasticd: `objdump -T` for `pthread_detach` before installing (fleet rule).

## Before the day (12-30)
Add the map and logging checks to both drills, each with a planted failure. Write the short steps for the operator.
Dry-run the checklist on a drill box.
