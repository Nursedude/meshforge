# WATCH-1: Watchkeeper and Genesis Bench inside MeshForge (2026-12-31)

**Operator 2026-12-31:** "i want meshforge to utilize this env so we need a tui features for this that would integrate the capabilities and have the fleet mon utilize the dat from the app - this should be done in a prioritized way we have a big road map and this work will need to fall in place in due process"

**Status:** ORDER AGREED (operator 2026-12-31: "yes, that order is right"). No MeshForge code before the v0.8.0 tag.
**The bench app itself:** Genesis Bench, a standalone web app on the lab box. Its plan, and the operator's ticked decisions, are the cloud doc <https://claude.ai/artifact/PUdUqSwsXkKk2rVQeMK9de>. The lab session builds it. MeshForge never opens the board's USB port and never copies the web UI.

**END:** the operator learns in MeshForge whether the bench is well, and MeshForge knows something from it that it could not know alone: what an instrument that shares no clock, no power and no network with the fleet has seen.

## Order

| Slice | What a person sees | Where it goes | Starts when |
|---|---|---|---|
| 0. The contract | nothing yet | one small JSON status, its fields and version agreed with the lab session; a sample file from a real run in our tests | the app has run on the real board (doc, step 1) |
| 1. TUI pane "Bench" | well, needs a look, or unknown, and why; each reading with its age; the address of the web page and how to open it | new read-only handler, on the box that runs the app | after the tag, after REPLY-1 and LOG-309 |
| 2. Fleet monitor | one line for the bench under its box, in Fleet Watchers and on the fleet page | the SSH report the fleet pane already makes, the way the SDR line does it | with slice 1: one reader, two views |
| 3. The data is used | "this box's clock is off", said by GPS and not by the internet; the board's room temperature beside the box's own | first consumer: the storm check in REACH-1; then PATIENT-1's witness | slice 2 has run 7 days, counts only |
| 4. Alerts | a page when the bench goes quiet or a clock is wrong | mini rule, after a baseline | slice 3 has 14 quiet days |
| 5. Doing, not only seeing | status light shows the fleet's state; light buttons in the TUI; "start a build" opens the web page's Build tab | through the app's own interface | the operator asks: today's decision is read-only views |

Slices 1 and 2 stand before REACH-1 because its storm check needs a clock that does not come from the internet.

## Rules for every slice

- Quiet is UNKNOWN, never green. The age shown is the age of the last good reading, not of the file.
- An old or unknown contract version says so; it never guesses a field.
- No app on a box = no line, no alarm. Most users will never own the board: the pane is hidden or says "no bench here".
- A trial or a planted fault on the bench must not page: the status says "trial running" and the fleet line repeats it.
- Power: volts are shown as volts. No "hours left" until the power monitor has been measured on a real supply.
- One wording for each state, taken from the app's own `view.py`, so TUI, fleet line and web page cannot disagree.

## More than one project, each switched on or off (operator, 2026-12-31 evening)

"having a pane for axio data - watchkeeper - maybe to be able to enable turn the pane on and off when there's another prototype project". Folded into slices 1 and 2, no new slice:

- The pane is called **Projects**. Watchkeeper is the first entry; the next prototype is a second entry, not a second pane.
- **One contract for all:** each project writes its own `/run/user/<uid>/<project>/status.json` in the same form. A new project that does so appears without new MeshForge code. An unknown reading is shown by its name, state and age.
- **On or off per project, set in the TUI.** A project seen for the first time is offered, not switched on by itself.
- **Off is a choice and is said as one:** no pane content, no fleet line, no alarm; the switch list still shows "off". On and silent = UNKNOWN. The two never look alike.
- Off hides it in MeshForge only. It never stops the project's app or touches its board.
- When a board moves to the next project, the old entry is switched off; its settings stay.
- **Needs in the contract (ask the lab session):** a short project name and a title for people, next to `app`.

## Needs from the lab session (no hurry, before slice 1)

1. The app writes its status to one file, whole or not at all (write aside, then rename), at a fixed path.
2. In it: contract version, time written, uptime counter that does not depend on the clock, state + reason, each reading with ok / stale / missing and its age, trial running or not, app and firmware version, the local address.
3. No location, no key, no network name in it: the fleet report copies it to other boxes.

**Lab session's answer, same day:** yes to all three, as a draft (`for-meshforge/bench-status-file.md` in its private repo); nothing built yet. It added: the file lives in memory (`/run/user/<uid>/genesis-bench/`), not on the SD card; it carries the boot id; a trial says only running or not, never its text, so a blind trial stays blind.

For our reader: age = this boot's uptime now minus the uptime in the file, and only when the boot id matches, so no clock is trusted. The TUI usually runs under sudo, so `<uid>` is the operator's (`SUDO_USER`), never root's. The folder is gone when that user has no session and no linger: absent = unknown on a box that is known to run the app, silent elsewhere.

## Not decided (operator)

- Slice 5, controls from the TUI: only when wanted.
- Slice 3, which use comes first. Recommended: the clock check.
