# TUI-OWES — open rows (the TUI must not fall behind what we can do)

Moved verbatim from `.claude/ROADMAP.md` 2026-11-18 (MF012 size trim, operator
"yes, move TUI-OWES line and add the rows"). The roadmap row points here; this is
the live list — edit rows HERE, close them with a provenance line.

#4 SDR slot occupancy; #4b delivery above vs below the 25% knee; Channel Load follow-ups (per-module knee, duration estimate, sample-set bias); TX Power Truth admin-shutdown note; audit follow-ups; #6 RNS ingress pane (highest value); #7 gateway posture sentence in-app; #8 field-kit uplink row; #9 SDR receiver-blind reason; #10 paging-health row; #11 View Alerts mesh = the box's running watchers, never its own feed (op); #12 Data Path/Quick Status: no radio session by default, absent radio says absent, "ask the radio" opt-in; #13 Diagnostics: 1 pause. Read-only, local-box-only, two contextless reviewers before first deploy.

**#14 This box's own sensors** (operator yes 2026-12-30, after v0.8.0). moc4 has carried a BME680 since 08-28 and the app shows it nowhere; the
session itself asked the operator which sensors it had, then found them in meshtasticd's log. One read-only line: "This box's sensors:
30.7 C, 39 %, 901 hPa, 1 min ago". A chip that is found but unused (moc4's ADS1115) says so; no reading = "can't tell", never 0. Beware: the
log prints 0.000 for every field the chip does not have (soil, wind, light). END: the line matches the radio's own log on moc4, and a box with
no sensor says "none found".
