# CM5 enclosure: design brief (operator asked 12-28). Not started. After the v0.8.0 tag.
**CHANGED 2026-12-30 (operator): "cm5 is out - i want to keep that as build for a cyberdeck".** The CM5 is NOT moc3's replacement
and is not the stranger box. The DECIDED section below is history on that point; the parts research still helps a cyberdeck.
moc4 may take moc3's job: `os_moc4_trixie_2026_12_28.md`.
CM5 8 GB Lite (no eMMC, boots from microSD). Jobs PROPOSED: stranger box first, then moc3's replacement.

## Carrier (from product pages 12-28, nothing measured by us)
- PICK, unproven: Waveshare CM5-IO-BASE-A. 85x56 mm, microSD for Lite, gigabit, 2x USB3 + 2x USB2 by ribbon, 40-pin, fan header,
  RTC holder ML/CR1220, 5V 5A. $19.99 board only to $37.99 with metal case + supply. USB total limited to 2 A. No PoE stated.
  Pages: waveshare.com/cm5-io-base-a.htm, waveshare.com/wiki/CM5-IO-BASE-A (schematic, 3D zip, size drawing).
- FALLBACK: Raspberry Pi CM5 IO Board, 160x90 mm, "40-pin GPIO HAT footprint", M.2, PoE header, RTC. Its own case is 170x94x28 mm: no source shows a LoRa HAT fits.
- Coolers: official passive 56x41x12.7 mm; EDATEC active 56.5x41x14.1 mm, 57.6 C under load at 25 C (Tom's Hardware).
- Size reference: RAK's WisMesh Station (Pi 4B + RAK6421) is 92x68.3x57.5 mm.

## UNKNOWN, measure on the bench
Which side the CM5 sits on; does the cooler clear a HAT; hole pattern; HAT mm; CM5 with or without Wi-Fi; does each HAT work (MeshAdv: CS21 IRQ16 Busy20 Rst18).

## Order
1 board + cooler + one HAT open on the bench. 2 load test, open. 3 calipers + drawing, cardboard mock-up. 4 print v1, indoor. 5 same load test, closed.
Accept: no throttling closed, for an hour, at the room's real temperature; radio init result 0; SNR of a known neighbour within 1 dB of open; card changed without opening it.

## Rules
Antenna outside, on a bulkhead SMA. Never power a LoRa module without its antenna. Outdoor is a different case (vog, water, heat). Axiometa = the sensor test rig, not the case.

## Round 2 (12-28, operator: indoors; send the print out or buy one that fits; also wants an OUTSIDE build; Wi-Fi to be checked by them)
- Midwest Gadgets = NFC/RFID tools, M5Stack = ESP32 kits: no CM5 part or case on the pages read (3 M5Stack collection pages refused us, UNREAD).
- Hackberry Pi CM5 (operator's idea, = the lost uConsole's job): 143.5 x 91.8 x 17.6 mm, microSD, M.2 2242, RTC battery; Elecrow from $168 and recommends the LITE. No source confirms a 40-pin header or LoRa: read github.com/ZitaoTech/HackberryPiCM5 before buying.
- Pi 5 cases that take a HAT: KKSB Tall Dual HAT (stacking header, cooler clearance), HighPi Pro 5H (removable microSD cover), Waveshare Pi5 Case D (antenna holes). UNKNOWN whether the IO-BASE-A's ports and holes match a Pi 5: compare its size drawing first.
- OUTSIDE = a separate small node, not the CM5. RAK Unify 150x100x45 mm IP67 (listings disagree IP65/IP67; RP-SMA connector, check against our SMA antennas).

## DECIDED (operator 12-28)
- CM5 = moc3's REPLACEMENT, indoors (closes deferred `moc3-move-to-stronger-pi-2026-11-19`). Handheld: not now. Its first install is done by the public guide, so it also counts as a stranger run (Pi 5 class).
- moc3 = Pi 3B, 1 GB, gateway. moc1 = Pi 5B, 4 GB (map 12-26). The operator thought it was moc1: confirm which box they mean before any hardware is touched.
- OUTSIDE: buy nothing. Operator owns outdoor nodes, two Station G2, a 1 W RAK, a few Picos, a Pi Zero 2 W. Inventory (what, where, on air, firmware) is OWED, from the operator.
- **LOCATION (operator 12-28): moc3 is right next to moc1.** So the operator means moc3 (3B); "different building" is wrong wherever we wrote it: check fleet map + memory after the deploy.
- ASKED: could the new moc3 take moc1's job too? ANSWER GIVEN: capacity yes, advised NO: keep two boxes (gateway apart from manager_deadman, volcanoai_backup, cloud publishing). Measured 12-28 20:23: moc1 Pi 5 1.4 of 4 GB used, 36 C, not throttled; moc3 591 of 904 MB used, 42 C, throttled=0x20000 (frequency capped at some time since boot 17 d ago).
- IO-BASE-A USB total is 2 A: measure MeshToad + RNode + SDR draw before putting them all on it. Emergency stand-in if moc3 dies first: moc1 (HAT + RNode moved over).
- AGREED (operator 12-28): moc1 and moc3 stay two boxes.
- OLD moc3 BOARD (Pi 3B), PROPOSED, no answer yet: 30 days as cold spare, then "the patient": a box we may break on purpose (power pull, full card, wrong clock, dead rnsd, lost network), no real radio, NEW card and NEW identity, off the fleet list, Watchkeeper beside it as the independent witness. Feeds EVAL-PF, WATCH-1, gate 8. NEVER boot the old card while the CM5 runs moc3's identities.
