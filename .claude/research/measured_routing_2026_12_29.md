# Who else measures route choice across mesh links (read 2026-12-29)
For BIC-2 / BIC-6. Context, not a plan: the plan is ROADMAP BIC-6.
Read by me: HERMES formula, testbed, limits; Long Moderate section. Read by a subagent: the rest.

1. HERMES (Network 2026, 6(3):64, strathprints.strath.ac.uk/96940): closest design to BIC-6.
   cost = RTT + fixed penalty per transport + risk; risk = 10 ms per second of staleness + 1000 ms x share of the last 10 messages with no ACK; edge dropped at 60 s.
   Penalties are asserted ("not derived from first principles"). HTTP / BLE / store-and-forward. No LoRa.
   Testbed = 5 processes on ONE Linux host, BLE emulated; the rest is NS-3. No real radio.
   Their limit = our creed: a relay that ACKs and then drops keeps failure at zero, so per-hop ACK is not delivery; they call for signed end-to-end ACKs.
   Differs from us on purpose: they resend and accept duplicates. SEND-2 does not (shared LoRa airtime).
2. Zurich, Meshtastic, up to 10 nodes (arXiv 2509.22568v2): 868 LongFast 92.00 % PDR, max 1274 m (table 3; text also says about 85 % to 1250 m). ShortFast 58.57 %. No collisions, load, hops or ACK loss measured. PDR = received / highest sequence seen at the farthest node, so the tail is not counted (reader's inference).
3. Meshtastic presets on a calibrated attenuator, 915 MHz (arXiv 2605.17063): LongFast holds to 155 dB; links fail abruptly; below the noise SNR is the usable metric, RSSI is flat. Long Moderate fails near 80 dB while SNR is still +10 dB; they SUSPECT firmware (CAD/timeout), no version given. We run LongFast + SHORT_TURBO.
4. Bridges: MTMC-Bridge (MeshCore/Meshtastic, public channel, beta), Mesh-Bridge (IceNet-01, Meshtastic only, shows "confirmed" / "not confirmed"), MeshCore discussion 1736 (RNS backhaul, proposal), MEDRE (MeshCore + LXMF, named by the Matrix relay, NOT read). None published delivery measurements on the pages read.
GAP nobody read tonight fills: delivery per leg, on real radios, across different kinds of link, with lost replies counted as unknown. That is BIC-2's data.

## What we take for BIC-6 (operator + session, 2026-12-29)
- Take: one score for every kind of link; trust fades with silence; the last results count.
- Change: airtime is a cost (LoRa's scarce thing); measure to the far end, not the next hop; UNKNOWN is not FAILED; staleness limit from our own data (their 60 s would drop a quiet, healthy LoRa leg).
- Leave: resending when unsure. Do not copy their weights (asserted by them).
- Where it comes from: GTE kept 4 paths behind one phone; BIG-IP pools take a member out on a failed SERVICE check. Paths count only if they fail independently: radios on one channel, mast and battery are one path.
- Hidden nodes and collisions rise with load, so automatic resends make a busy channel worse; that is why UNKNOWN stops.
- Step 1 changes no routing: log the leg the score would pick, compare with what was delivered. Only then let it route.
- One contract per leg: can you send, what happened, are you healthy, what do you cost. A new transport plugs in without touching the router.
