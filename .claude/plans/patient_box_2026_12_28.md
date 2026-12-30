# PATIENT-1, `kumu`: a box we may break on purpose (operator 2026-12-28: "yes on the patient idea - add it to the roadmap")
Not started. After the v0.8.0 tag and after another board has replaced moc3 (12-30: not the CM5; maybe moc4). Name: **kumu** (operator 2026-12-28; Hawaiian: teacher, source). Second choice `ola` if a Hawaiian speaker says kumu does not sit right. The new board keeps "moc3".

**Why:** every fleet box must stay well, so none can show whether our warnings work. Here we cause the fault, so the right answer is known first.
**END:** for each planted fault the app tells the truth in-app, seen by someone without the assistant.

| Cause | The app should say |
|---|---|
| power pulled | it was gone, and since when |
| wrong clock | the time cannot be trusted |
| full card | a warning before anything fails |
| rnsd stopped | Reticulum is down, never green |
| network cut | "cannot see", never "all fine" |
| nothing (control) | nothing. A page here is a false alarm |

**Board:** moc3's Pi 3B, 1 GB. **Witness:** Watchkeeper, which shares nothing with the app.
**Rules:** 30 days cold spare first. New card, new identity, no real radio, not in fleet_hosts / roles / registry.
NEVER boot the old card while the new board runs moc3's identities. Expected result written before each fault. One fault at a time.
Limits: a Pi 3B is not on the supported list, so a slow or out-of-memory result is about the board until a Pi 4 shows it too.
Feeds EVAL-PF (planted faults), WATCH-1 (first real job), gate 8 (smallest box).
