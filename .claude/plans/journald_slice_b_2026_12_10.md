# journald redo — SLICE B plan (2026-12-10, rewritten same day)

> Slice A (`b7358410`, deployed) gave ONE contiguity reader:
> `utils/journal_coverage.py`. Slice B was first planned as a per-box
> rate-forecasting gate (4 verbs, hysteresis, generated 97 drop-in). The
> operator asked for my critical opinion; my call, accepted 12-10: that gate
> is more machinery than the problem needs. This file is the replacement.

## Why the forecasting gate was cut

- A cap sized on the CALM rate fails exactly when the journal is needed: an
  incident is a log burst, and a burst shrinks the RAM window.
- The honesty guarantee already exists: since Slice A every consumer says
  "cannot judge: journal unbroken for only X h" instead of a false dark.
- So sizing is capacity planning, not truth — it earns a static rule plus a
  MEASURED witness, not a predictor.
- The first forecast was wrong in the field: moc read "~9.2 MiB/h → ~6.6 h,
  below the floor" at 12:33 (`du` of preallocated chunks + the post-boot
  burst); MEASURED 14:25: 4.2 MiB/h since 12:33, retention = whole boot
  (7.06 h), nothing rotated out yet.

## Slice B (what to build)

1. **Static cap by box class.** /run ≈ 760 MiB boxes (4 GB Pis):
   `RuntimeMaxUse=160M` beside the 96 drop-in (≈14 h at moc's measured
   rate). Small-/run boxes (moc3 181 MiB, lehua 83 MiB) stay on the SD
   journal (operator 12-09 hold). Rule lives in update.sh + a test;
   the 7 h floor is a literal in the cap test (160M x 0.8 / 9.2 MiB/h >= 7).
2. **Measured retention witness (the instrument).** A watchdog read of the
   RAM journal's OLDEST retained entry vs now, judged only once journald
   has reached its cap (before that, retention = boot age, not a capacity
   reading — said as such). Below 7 h → a named WARNING with the real
   number. Observe before alarm: counters/soak first (feedback 09-30).
3. **Deferred (behind product):** B2 = fold `watchdog_probe_core.
   _journal_head_ts` onto `journal_coverage` (LIVE-RESTART file — own
   commit, Fable CLEAN + full suite first, capture MainPIDs, verify after).

## moc (operator: "fix moc as soon as B1 deploys")

Held on a MEASUREMENT, not the forecast: read moc's oldest retained RAM
entry once its journal reaches the 75.9 MiB cap (projected ~19:00 HST
12-10 at 4.2 MiB/h). If retention < 7 h → the one-line cap drop-in on moc
(backup + touch line), ahead of the class rule. If ≥ 7 h → nothing owed.

## Not achieved by this slice

The deploy chain does not run update.sh's journald block (verified 12-09),
so no box changes until an operator-go roll. moc3 / lehua stay HELD.
moc1: operator go 2026-12-24, log moved to memory 17:22 HST (card writes 87 -> 15 KB/s,
60 s each side, n=1; re-measure 12-25).
