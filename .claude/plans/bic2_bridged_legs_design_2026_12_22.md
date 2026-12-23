# BIC-2 bridged legs — per-message truth across mesh ↔ RNS: groundwork + proposed design

> **ACCEPTED by the operator 2026-12-22 ("yes, accept the wording and test, start building"); built the same night.**
> Original status, kept for the record: PROPOSED 2026-12-22 21:01 HST (Opus 5.6), NOT BUILT. Waiting on the operator for the acceptance sentence (§3).**
> Novel design on a non-frontier session: Fable review BY RUNNING before the first deploy.

## 1. What was already done (the ROADMAP line was stale)

- DM view: refused / delivered / unanswered all END-verified on the operator's screen 12-08 + 12-10 (provenance).
- MeshAnchor twin: 1a-1d shipped + drilled 12-11..12-12 (MA provenance).
- Ack window RE-MEASURED 12-22, read-only from `dm_kept` on 8 boxes: 10 kept deliveries, 1.8-43.2 s, median 3.0 s,
  0 past 60 s. **Keep WAITING_S = 60.** Limit: all 10 from ONE sender box (the other 7 have sent no stamped DM).
  The `dm_delivery.py` comment (n=6, max 24 s) is updated with the build.

## 2. Measured gap (moc, live `/api/gateway/delivery`, newest 200 events)

- Per-leg COUNTS exist (`leg_buckets`); per-MESSAGE does not.
- `content_id` sits only on RNS `confirmed` rows (43 of 43). Every sent / queued row, and all 62 mesh-bound rows, carry none:
  a peer that stayed silent cannot be tied to its message.
- mesh-bound rows end at `sent` (31 of 31): a broadcast has no ack, so "sent" is the ceiling.
- From reading, not run: a live send that fails before hand-off (`no_path`) writes no event; only its requeue does.

**Two traps — do NOT "just stamp content_id everywhere":**
1. The mesh queue payload's `content_id` is the LOOP-GUARD key (`mesh_origin_content_id`): it SUPPRESSES sends and is
   '' for RNS-born messages. It is not `msg.content_id`.
2. `content_id` has no clock by design: the same sender's second "test" shares the id, so the first one's
   confirmation would cover the second one's silence = a false "delivered".

## 3. Proposed acceptance sentence

For every message the gateway ACCEPTS, the Delivery screen shows one entry naming where it came from and, for each
place it was sent, exactly ONE of: **delivered** (that peer's LXMF proof, or that node's own ack) · **failed: <reason>** ·
**queued** · **sent, cannot be confirmed** (a mesh broadcast) · **sent, no proof seen** · **unknown: <why>**.
Never "delivered" from another copy of the same text.
END: one mesh message with one RNS peer up and one peer off reads *delivered* for the first and never for the second;
the same text sent twice shows two entries.

## 4. Proposed decisions

| # | Decision | Why |
|---|---|---|
| D1 | A `trace_id` minted ONCE at bridge ingress, its own column and payload key; no dedup, hash or loop guard reads it | both traps in §2 |
| D2 | One small bounded `traces` row at acceptance (ts, origin transport, trace_id; no text) | a message that produced no event must show as unknown, not vanish |
| D3 | Ambient trace around the two process functions + the queue worker (payload-carried); `record()` and `enqueue()` read it. Async acks join by event id | ~20 send sites; a hand-threaded argument gets forgotten at one |
| D4 | Judge in ONE pure function, closed enum, test-pinned consumers | hfm #5, #7 |
| D5 | Surface order: Delivery screen + `/api/gateway/delivery` on the gateway box FIRST; `/inbox` rows on other boxes = next slice (needs a fleet join) | finish one END before the next |
| D6 | No text and no names in the record; no alarm, no rate | observe before alarm |
| D7 | MeshForge first, MeshAnchor after acceptance | twin rule |

## 5. Build notes

- Code: `src/gateway/bridge_trace.py` (mint, carry, marks, judge), `src/utils/delivery_messages_view.py`, TUI "Bridged messages", `tests/test_bridge_trace.py`.
- MARKS table: a send that failed before hand-off, a refused private DM and a true-origin delivery left NO event. They are
  marks, not extra DROPPED events, so the confirmation rate the stall probe judges does not move.
- ADDED to the accepted wording, operator AGREED 2026-12-22: **not sent: <why>**, only ever a deliberate choice, always with the reason, for a deliberate skip (a duplicate already
  queued, a copy already on the radio by the other path, internet traffic toward MeshCore). Calling those "failed" would be false.
- D6 widened: the entry carries the origin NODE ID / hash (not a name), or two entries could not be told apart.
- A copy suppressed at dispatch was recorded `sent`; the entry now says "not sent". The leg COUNTS still count it `sent`.
- Limits: the message is accepted when the bridge picks it up, so one lost in memory at a restart has no entry. MeshCore's
  result is not traced (entry says so). Ring-bounded: older messages are counted as hidden, never judged on missing evidence.
- Review r1 (Fable BY RUNNING): NOT CLEAN, 5 important, 0 false delivered from another copy. Folded red-first (10 tests failed on the
  reviewed code): queue drops use the ROW's trace, not the caller's; ring completeness by ROWID, not clock; receivers never tried
  after a mid-fan-out error are marked failed; hidden or lost records never read as quiet; writes the DB could not count are counted.
- Left: an `rns_xform` row queued by the previous build replays with no entry (upgrade moment only). A map daemon newer than its
  gateway serves an empty `traces` on `/api/gateway/delivery`; the screen reads the gateway's own file and says UNKNOWN.
- Review r2 (Fable BY RUNNING): NOT CLEAN, 2 important, same class as r1 (a receiver missing beside a delivered one). Seam, not patches:
  the PLAN is written before the first send; a planned place with no verdict reads unknown. Lost delivery events are counted too.
- Recorded, not folded: an LXMF build that runs its failed callback inline would charge another message (not the installed fork);
  each trace write can wait the DB busy timeout on the bridge thread, as every delivery event already does.
- FOUND, older than this work, own fix owed: an RNS DM requeued because the radio is DOWN loses its target and goes out as a broadcast.
- Review r3 (Fable BY RUNNING): NOT CLEAN, 1 important: the plan did not cover the MeshCore hand-off. Folded, with internet traffic
  kept off MeshCore now marked, and the lost-write count saved without holding its lock.
- Recorded nits: a duplicated chunk shows only in the "n of m parts" count; the TCP handler's CLI fallback records no send, so it
  reads unknown.
- Review r4 (Fable BY RUNNING): NOT CLEAN, 1 important, the same class a fourth time: the peer-gateway relay loop had no plan. Folded
  WITH a guard test that scans `src/gateway` and fails any loop that sends to RNS receivers without a plan written before it.
- Review r5 (Fable BY RUNNING): NOT CLEAN, 1 important, same class: when the local radio send does not go through, the peer relay never
  runs and the peers were not on the entry. Folded for EVERY way out at once (`_peer_relay.py`, `_peer_relay_owed`): owed peers are
  planned before the message is handled; one never tried reads failed; a duplicate or a copy already on the radio reads not sent.
  What is relayed did not change. Radio down (the bridge loop never entered the send code) was found while folding.
- Recorded nit: relay warnings about bad config entries now print before the first relay, hashes in lower case.
- Review r6 (Fable BY RUNNING): sending old vs new, 428 scenarios, 0 differences; 1 borderline important (an empty message read as a
  duplicate), folded with two reason texts; re-read of that fold CLEAN.
- Recorded nits: an internal error right after a send that worked can read failed; an error escaping the RNS→mesh step skips the
  MeshCore fan-out, so its line can be missing.

## Live drill 2026-12-23 05:52 (operator's iPhone; VolcanoAI's NomadNet switched off)

- PASS: the receiver that was off read "no proof seen", then failed, never delivered (9 of 9); the other three read delivered.
- NOT MET: "the same text sent twice shows two entries". The repeat 43 s later was dropped by the echo guard before the trace began.
  Now it gets its own entry, "not sent: same text from this sender 43 s ago". Letting real repeats cross waits for measured echo ages.
