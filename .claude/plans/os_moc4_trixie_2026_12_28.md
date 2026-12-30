# OS-MOC4: moc4 from bookworm to trixie

Operator 2026-12-28: "add the moc4 trixie move to the roadmap". Not started. After the v0.8.0 tag, by 2027-03-31.

**DIRECTION, operator 2026-12-30: "moc4 is on the low end of utilization - it should run the gateway moc3 runs".** One fresh trixie
card does both: the OS move and moc3's replacement. After REAL-PI-1 and the v0.8.0 tag, never on the same day; the operator picks the day.

Measured 12-30 about noon (one sample; CPU over 20 s):

| | moc3, Pi 3B | moc4, Pi 4 | moc, Pi 4 |
|---|---|---|---|
| job | gateway | map, collector | gateway and maps |
| memory available | 344 of 904 MB | 2,942 of 3,796 | 2,335 of 3,795 |
| swap used | 357 MB | 0 | 0 |
| CPU busy | 2% | 2% | 8% |

Memory is moc3's limit. moc shows a 4 GB Pi 4 carries gateway + maps, so moc4 KEEPS its map. Numbers also belong in DOC-HW-SIZE.

**moc4's hardware (operator 12-30):** "needs a fan - it's a rak hat and has sensors and a 5dbi alpha att" (read as: a 5 dBi Alfa antenna attached).
- Radio choice, PROPOSED: keep the RAK HAT, sensors and antenna on moc4 and set it to moc3's preset, instead of moving moc3's MeshAdv HAT.
  Only the USB RNode moves. Then moc3 stays whole as the way back. Check first: transmit power of both HATs and the link moc2 <-> new box,
  measured at BOTH ends before and after. moc4's own LongFast node ends either way.
- Fan before the move: a gateway sends more, and the HAT covers the processor. 41 C today, not throttled. The HAT may take the 5 V pins: check
  where the fan gets power. Read temperature before and after; the HAT's own sensors may read the board's heat.
- Location SETTLED (operator 12-30): moc4 stands about 48 inches (1.2 m) from moc3, so it can stay.
- Compare BEFORE the move, side by side: moc4's radio on moc3's preset for a while, both hear the same messages from moc2, compare SNR and
  how many each got, then the other direction. Leave out messages sent while the neighbour transmits: at 1.2 m one probably deafens the
  other (CALCULATED about +4 dBm at the antenna if 1 W and 5 + 2 dBi; real power of both unknown). Never two boxes with moc3's identity.
- Sensors, READ from meshtasticd's own log 12-30 (no radio connection): BME680 at 0x76 (temperature, humidity, pressure, gas) and an
  ADS1115 ADC at 0x48, found but read by nothing in stock meshtasticd (`field_ecomm_and_dutycycle_fleet.md`). 178 temperature readings in
  24 h: 24.8 to 34.7 C, mean 28.4; the processor was 45 C. How much of that is the board's own heat is UNKNOWN: compare before and after the fan.
  Keep `/dev/i2c-1` in config.yaml on the new card. GAP: no TUI or map screen found that shows a box's own sensors (grep).
- Fan: the operator has a few ("its what works"). Advice given: a 5 V fan on USB power first (no HAT pins), blowing ACROSS under the HAT from
  the sensor side. Pass: processor clearly below its before-value over the same hours, never throttled, radio reception no worse.
- Still to settle: case, moc3's name and RNS identities move
  (deferred `moc3-move-to-stronger-pi-2026-11-19`). The old moc3 card never boots beside the new one; 30 days in a drawer, then `kumu`.

**Why:** moc4 is the only bookworm box. Trixie has the fix for 8 of the 20 advisories accepted on 12-28
(4 requests/flask that moc4 really loads, 4 cryptography/pyopenssl that it does not). Those acceptances lapse 2027-03-31.

**END:** a message crosses moc4 in both directions on trixie, and `dep_advisory_check.py` no longer lists the 8.

**Measured 12-28:** Pi 4B Rev 1.5, 4 GB, arm64, 29 GB SD card (41% used), Python 3.11, meshtasticd 2.7.26 on hold.

**Shape (proposed):**
1. Fresh trixie on a NEW card. The old card stays untouched as the way back. Swapping it needs the operator's hands.
2. Back up and prove the restore first: radio config and node identity, RNS identity, MeshForge config, box settings.
3. Install by the README, so the move is also a physical gate 5 run on a Pi 4.
4. meshtasticd stays on hold, at a build with `pthread_detach` (check with `objdump -T` before installing).
5. Virtual environments are rebuilt, not copied: Python goes from 3.11 to 3.13.
6. Then drop the 8 acceptances from the accept file.

**What we lose:** gate 6 lists bookworm as supported. After this no fleet box runs it, only the container drill does.
Decide then: keep bookworm on the list on the drill alone, or say so in the README. The old card can serve as a bookworm test.
