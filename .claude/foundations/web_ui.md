# Our screens: one look, one list

The project file for everything a person looks at. Read it before touching any page.
Operator, 2026-12-31: "big status up top, red only when it mattered", "we are going to have our own style",
"i need to be a better steward of our UI env". Menus and the TUI: `ui_design_decisions.md`.

**Look at it in the browser, do it in the TUI.** Pages show. Settings, radio setup and repairs stay in the TUI.

## The look (agreed on the fleet draft: "nice i do like the feel")

Draft, private, sample names: <https://claude.ai/artifact/We5HxxGp4TK5ScqLzo8Vnt>. Copy: `~/.local/share/meshforge/drafts/`.

1. **One big sentence on top** says how things are. It must be readable across a room.
2. **Quiet when well.** The bright red appears only for something broken. If everything is coloured, nobody looks.
3. **Four states, never two alike:** well (calm green), broken (red, with a cross), **cannot see it (hatched)**, not on this box
   (dashed outline). Shape as well as colour. Unknown never looks like healthy; switched off says "off".
4. **Every reading shows its age**, and the age is that of the last good reading.
5. **Overview first, detail on a tap.** The same panel everywhere: checks, paths, network, logs.
6. **Compare with normal:** show the usual range, not just a number.
7. **Draw only what was measured.** A Meshtastic packet does not carry its route, so no invented routes. Dotted = not known.
   Ask what a curve is OF: "nodes heard" was dropped because its spikes were our own hourly save.
8. **Plain words.** "We cannot see it", not "indeterminate".
9. **Works on a phone, on a TV, in light and dark, and with no internet:** no outside fonts, scripts or styles.
10. **Nothing private on a page that leaves the house.** Public files are built by allowlist, home left out
    (`scripts/cloud/public_snapshot.py`).

| | Dark | Light |
|---|---|---|
| ground / panel | `#15120f` / `#1f1b17` | `#f4efe6` / `#ebe4d7` |
| text / quiet text | `#f5ede1` / `#b5a897` | `#1d1814` / `#5d5348` |
| well, and text on it | `#35594d`, `#d4efe2` | `#b9d3c6`, `#173a2e` |
| broken | `#ff5b3a` | `#d8391b` |
| look at this, selected | `#f0c56a` | `#8a5a00` |
| hatching | `#8b7f71` | `#8d8171` |

## Every screen we have (counted 2026-12-31)

| Screen | File | Who sees it | Plan |
|---|---|---|---|
| Fleet page | `web/fleet.html`, 1,378 lines, 24 colours | us, a NOC | FIRST. Board, live map, rewind, popups, wall screen |
| **Fleet monitor** (2027-01-01) | `web/monitor.html`, opened as `/monitor` | us, a NOC | the new look with real data, beside the fleet page until it can replace it. Has: board, waterfall, claws, Starlink, underneath. Not yet: live map, rewind, wall screen, claw details, dish history |
| The map | `web/node_map.html`, 6,335 lines, 60 colours | us, hams | LAST: biggest, easiest to break. Colours first, nothing else |
| Inbox | `web/inbox.html`, 425 lines | the operator, on a phone | after the fleet page |
| Line of sight | `web/los_visualization.html`, 878 lines | hams | with the map |
| Public map | `web/cloud/index.html`, 539 lines | the world | after the fleet page; library from our own server |
| Saved maps | `src/utils/saved_page.py` | anyone you send one to | takes the colours with the map |
| Login, radio pages | `src/utils/_map_auth_endpoints.py`, `_map_radio_endpoints.py` | the operator | takes the colours |
| MeshAnchor | its own `web/`: two fleet pages (2,647 and 955 lines), map, line of sight | MeshCore users | follows each page here; decide if it needs two |
| meshforge-maps | `web/meshforge_maps.html` + its stylesheet | map users | shares the colours |
| Genesis Bench | the lab session's repository | us, builders | theirs to build; already hatches what it cannot hear |
| TUI | `src/launcher_tui/` | everybody | stays as it is: whiptail has its own look |
| README pictures | `docs/img/readme/`: three of the fleet monitor (drawn by `scripts/readme_monitor_sample.py`, invented fleet), two of the fleet page, three of the map | new users | redrawn in the SAME change as the page they show |

Removed 2026-12-31 (operator: "read like never used remove?"): three calculator pages in `artifacts/`, here and in MeshAnchor. The TUI does
the same: RF tools, amateur radio. They are in git history.

## What no page shows together yet (operator, 2026-12-31: "we have cron, mini dudeai, claws, a few subnets, m1, routers...")

Counted that evening on the manager box: 42 cron jobs, 25 timers, 16 named hosts on 6 networks. One more view beside Board and
Live map, working name **Underneath**: what everything else stands on, from the ground up.

| Layer | The question it answers | Where the data is |
|---|---|---|
| Networks and routers | can the boxes reach each other, and which router is in the way? | `fleet_naming.json`, the router checks, `/fleet/wan`. No addresses on the page |
| Jobs | did last night's work get done? Late or silent counts as unknown | cron verdicts, `/fleet/slo` |
| Mini | is the watcher itself awake on every box? | `mini_dudeai.rollup` |
| Claws | does each small sensor answer, each on its own? | `/api/fleet/truth` |

A fault low down explains many above it: say the router, not the eight boxes behind it.

## Three views added to the draft (operator, 2027-01-01: a waterfall for the SDR, "future waterfall could be used for HF and other metrics which is a cornerstone of this mon", claw data, "everything has a place a role", Starlink like its app)

| View | What it shows | Data we have | Missing before code |
|---|---|---|---|
| Airwaves | ONE waterfall, any source: radio band, round trips, HF later. Tap a moment, the whole page goes there | `sdr/interference.jsonl`: share of time in use per channel, every 5 min | written 2027-01-01: `utils/sdr_spectrum.py` keeps one row of levels per run, `/fleet/spectrum` collects them. HF: no receiver yet |
| Claws | each claw's own health, and who hears whom: a second opinion on a box we cannot reach | `/api/status` `claw` on the claw box: battery, memory, WiFi, per node level and age | only the last reading is kept, so no rewind |
| Starlink | online share and round trip large, 24 hours of interruptions, the sky as a dome of dots to turn | `/fleet/uplink`: sky map, latency, speeds, warnings | power draw, interruption list and history are not read from the dish |

Starlink's own app (reported late 2026): the same two numbers, an events line over 24 hours, a dome of dots with a compass. Our colours, not theirs.

## Order of work

1. **Shared colours** in one file that every page reads, with a test that a page adds no colour of its own. MeshAnchor: byte-identical.
2. **Fleet page**, in slices: sentence and board; popups; Starlink; claws; airwaves; live map; wall screen; rewind.
3. Inbox and public map. 4. The map and line of sight. 5. MeshAnchor after each.

Each slice: its data first, tests, a non-author review, looked at on a phone and a big screen, README pictures, then a planned deploy.

## Open before code

- **Popups:** each box serves only its own history (`/fleet/tracer-fires`, `/api/network/rns/paths`, `/fleet/logs`). The page needs a
  safe way to ask another box. Logs need a login.
- **Rewind:** mini keeps every change, nothing keeps the whole board. Needs a small record every few minutes; size it for SD cards.
- **Live map:** which legs of a message are really recorded (`trace_marks` on a gateway box): read that first.
- **Roadmap row:** MON-1.

## The monitor: done and next (operator "agreed", 2027-01-01)

1. DONE 2027-01-01: board, waterfall (round trips, internet path), claws, Starlink, underneath; the radio band's feed and recorder.
2. A day or two of use before any new view. The operator tries to break it.
3. DONE 2027-01-01: the names of the checks above the board on a phone, in view while scrolling; the link to `/fleet` says it is the older page.
4. **Did messages arrive:** the gateways' delivery record on this page, seen from any box. The heart of it.
5. **Radio leg (was R8):** airtime used against its budget, success per hop (never averaged), dead-hop events, so nobody leaves the
   app to learn whether the radio carries Reticulum. With R7, the capture header. In the TUI as well.
6. **Projects (WATCH-1):** Watchkeeper and the Genesis Bench, one switch per project, off says "off". From the bench's status file
   (contract 1, the lab session's); a file that is old or from another start reads as "cannot see". Never a position, never trial text.
7. Claw details (who hears whom), dish history and power (was UPL-1: the dish's own `get_history`, peak and p95 beside the current line, read only).
8. Live map, rewind, wall screen.

Tests that replay every failure a reviewer found: `tests/test_fleet_page.py` pins the rules; the invented fleet is `scripts/readme_monitor_sample.py`.
