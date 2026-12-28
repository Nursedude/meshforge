# OS-MOC4: moc4 from bookworm to trixie

Operator 2026-12-28: "add the moc4 trixie move to the roadmap". Not started. After the v0.8.0 tag, by 2027-03-31.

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
