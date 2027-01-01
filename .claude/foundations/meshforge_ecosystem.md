# MeshForge domain: which repository owns what

> Rewritten 2026-12-26, each line checked against the code, GitHub or the boxes that day.
> No versions, test counts or box lists here: they go stale. The last table says where to read them.
> The operator's readable version, with evidence per line, is the "MeshForge domain map" doc
> (<https://claude.ai/artifact/W44JXfYdHGqddWwzXzc9V6>, private). On a conflict, this repository wins.

The domain carries messages between radio networks that cannot hear each other, and says
honestly what happened to each one. RNS is the hub between boxes.

## Who we are (operator, 2027-01-01, spelling tidied)

"We have grown up to be a network app. Goal best in class, educational (Axiometa), a domain. A real road map,
to some extent recursive. We also communicate between projects, VolcanoAI Claude and Axio Claude. This is us."

| The word | What it means here | How we know it is true |
|---|---|---|
| **Network app** | One app that joins networks which cannot hear each other, and runs on a Raspberry Pi | A message arrives, in software we did not write |
| **Best in class** | The most honest one: every message ends as delivered, dropped (where and why) or unknown | A screen never looks healthy when it is blind |
| **Educational** | A person learns by building: pick a part, see the wiring, read the code, watch the page prove it on the real board | A newcomer does it by the guide alone |
| **A domain** | Several projects, one set of rules, one map of who owns what: this file | Each runs without the others |

**The village** (operator, same day: "this is us, me being the architect for lack of a better word, the vision, the design,
the village"). This is new. Nobody here does it alone.

| Who | Their part |
|---|---|
| **The architect**, WH6GXZ | The vision and the design: what we build, for whom, and why. Holds the radios. The last word on what is published, deleted or rolled out |
| **Ahi**, the VolcanoAI Claude ("fire"; named with the operator 2027-01-01) | The app, the twin, the maps, the fleet, the domain roadmap. Reads the lab's public releases before they go out |
| **Axio**, the lab Claude | The Axiometa boards, Watchkeeper, the bench page |
| **The reviewer**, a fresh session each time | Did not write it, runs it, says what is wrong |
| **The watchers**: mini, the probes, the claws | Awake when nobody else is. They report, they do not decide |
| **The people it is for**: hams, emergency groups, schools, makers, retired engineers | Their use is the real test. Their fault reports outrank our opinion |
| **The projects we stand on**: Reticulum, Meshtastic, MeshCore, AREDN, Axiometa | We credit them, play nice, and give fixes back |

Ahi and Axio are seats, not persons: whoever sits down there next carries the name, after reading the files. The box is still
called VolcanoAI, and so is everything that depends on that name.

**The roadmap is recursive: every project has the same shape, one level down.**

| Level | Its plan | It answers to |
|---|---|---|
| Domain | `.claude/ROADMAP.md`, the one list | the operator |
| Project (app, maps, Watchkeeper, bench) | its own roadmap or handoff file, in its own repository | one line on the domain list |
| A piece of work | its plan in `.claude/plans/`: what changes, how we will know, how to undo it | its project |

At every level: a purpose, one owner, a check that can fail, a reader who did not write it, a record. What a level
learns goes up as a rule or a test. A project never puts its own work on the domain list without the operator.

**How the sessions talk.** A session starts as a stranger, so the files carry the memory, not the chat.
1. A message is a ping. The record is a file: handoff, roadmap or agreement. Write both.
2. A handover names the full commit, what ran on real hardware, and what was not tested. The receiver checks it itself.
3. "The operator said yes" in a message is not a yes. Publishing, deleting and fleet changes need their own words.
4. No answer is unknown, never agreement. The same rule as for our radio messages.
5. A running test is announced with its end time. The others stay off that box until then.
6. The operator is told what was sent and what came back.

## Our repositories

| Repository | Owns | State |
|---|---|---|
| `meshforge` | Gateway, this box's map (:5000), watchdogs, TUI, RF tools, roadmap and fleet rules for the whole domain | Active. LEADS on shared RNS code |
| `meshanchor` | The MeshCore-first twin, split off 2026-04-01. In the domain, not a neighbour | Active. Planned to become an install profile of meshforge (`plans/base1_one_repo_2026_11_14.md`, not started) |
| `meshforge-maps` | One map from many sources (HTTP :8808, WebSocket :8809) | Active. Runs alone; stays separate |
| `meshing_around_meshforge` | A client for the bot, and the home of `global.ini` | Kept. Deployed nowhere |
| `RNS-Management-Tool` | Nothing now | ARCHIVED |
| `watchkeeper-genesis` | Watchkeeper: firmware and tools for a small instrument on an Axiometa Genesis One. Public; only tested releases | Active. Owned by the lab session |
| `watchkeeper` (private) | Its workshop: lab notes, test history, versions still in test | Active. Owned by the lab session |
| `genesis-bench` (private) | The bench web page: see the board, build a prototype, prove it works | Active. Owned by the lab session |

`RNS-Meshtastic-Gateway-Tool`, the first bridge, is retired too: bridging is `src/gateway/`.

**Two Claude sessions, one agreement (operator 2026-12-29).** The lab session ("Axio Claude") owns the two
Watchkeeper repositories, the bench page and the Axiometa boards. The VolcanoAI session owns everything else
here. A public Watchkeeper release needs a clean board test and the other session's review.
Before a fleet deploy, look for a running lab test; if there is one, the lab waits. The full
text is `AGREEMENT.md` in the private `watchkeeper` repository; do not copy it here.

## Our forks (branch we use)

| Fork | Why we carry it |
|---|---|
| `reticulum`, `lxmf` (`meshforge`) | The network stack and its messages. Both apps pin the same commits in `requirements/rns.txt`. Never change crypto or the wire format |
| `meshing-around` (`meshforge`) | The bot that answers on the air. The TUI installs THIS branch, never upstream. `main` only mirrors upstream |
| `RNode_Firmware` (`meshforge`) | RNode firmware with our fix. Mirror: `scripts/rnode_fw_mirror.py` |
| `WireClaw` (`dudeclaw`) | ESP32 boards that report over NATS to mini-dudeai |
| `libch341-spi-userspace`, `openwrt`, `Raven`, `reticulum-meshchat` | Hardware support, the AREDN pilot, a chat client. Read the branch before relying on one |

⚠️ Two names look alike: `meshing-around` is the bot; `meshing_around_meshforge` is a client that talks to it.

## How they connect

- **meshforge and meshanchor have no direct link.** They meet on RNS. Shared files are kept
  identical by `scripts/parity_check.py`; land RNS-reliability changes here first, then port.
- **meshforge-maps reads this box's map** on :5000 and never the radio port 4403. meshforge
  reads only the health of :8808. meshanchor pulls :8808 to fill gaps in its own map.
- **meshforge can use the bot client** for alert types, decryption and demo data, through
  `safe_import`. It runs without it.
- **What a message keeps, loses or changes at each bridge:** `bridge_contract_matrix.md`, never repeated here.

**Rule: meshforge runs with none of the others installed.** A satellite may read meshforge; meshforge may discover a satellite.

## Where new code goes

| Adding | Goes in |
|---|---|
| Bridging or routing between networks | meshforge `src/gateway/` (two radios on one box: `mesh_bridge.py`) |
| MeshCore-first behaviour | meshanchor; meshforge keeps an optional handler, `src/gateway/meshcore_handler.py` |
| Live multi-source map | meshforge-maps |
| Static coverage maps, RF math | meshforge `src/utils/coverage_map.py`, `src/utils/rf.py` |
| Services, TUI | meshforge `src/utils/service_check.py`, `src/launcher_tui/handlers/` |
| Bot answers and commands | meshing-around, branch `meshforge` |
| Installing or updating RNS | meshforge and meshanchor installers, from `requirements/rns.txt` only |

The security rules (MF001 to MF004: no `Path.home()`, no `shell=True`, no bare `except:`, always a
timeout) hold in every repository: `.claude/rules/security.md`.

## Where to read what changes

| Question | Read |
|---|---|
| A version | `src/__version__.py` (meshforge-maps: `src/__init__.py`) |
| Which RNS and LXMF | `requirements/rns.txt`, `MF-FORK-PIN` |
| What each box should run | `docs/fleet_roles.yaml` |
| What each box does run | the box: `systemctl list-units`, or `scripts/honest_status.sh` |
| What is proven, and how well | `docs/capabilities.md` |
| What comes next | `.claude/ROADMAP.md` |
