# Reticulum (RNS) and LXMF: what a MeshForge session needs to know

> Rewritten 2027-01-02. Replaces the 2026-01/02 versions of this file and `rns_complete.md` (git history has both).
> They taught code that our rules now forbid, `pip install rns`, and a bridge design we no longer run.
> Limits below were read from the stock source of **rns 1.6.2 / lxmf 1.3.2** on 2027-01-02. Read the source again before quoting them for another version.

## Do not copy these from old notes or from upstream examples

| Upstream example | Here | Why |
|---|---|---|
| `RNS.Reticulum()` | `open_reticulum(configdir=...)` from `utils.rns_init` | hangs on a wedged rnsd (#68), foreign socket owner (#69), EADDRINUSE; lint MF019, MF009 |
| `TCPInterface(hostname=...)` | `MeshtasticConnection` from `connection_manager.py` | the radio has one owner; lint MF007 |
| `while not has_path(): sleep()` | a bounded wait on `_stop_event` | an absent peer would block the thread for ever |
| `pip install rns lxmf` | the pins in `requirements/rns.txt` | we run our own forks, one version per box |
| `~/.reticulum/config` | `utils.paths.ReticulumPaths` | on a fleet box it is `/etc/reticulum` |

## Which version runs where

- The pin for new installs is the `MF-FORK-PIN` block in `requirements/rns.txt`; check with `python3 scripts/rns_version_check.py`.
- The fleet is moving from `1.3.9+mf.1` to `1.6.2+mf.0` box by box. State: ROADMAP `BIC-4`. Record: provenance 12-29 onward.
- **Stock 1.6.2 does not hear our 1.3.9 fork.** A 1.6 node drops an announce without a stamp.

## What changed in 1.6, as far as it bit us

- **Announces carry a proof of work (a stamp).** It is made once per address and saved (made again if the price goes up). A client that uses a throwaway
  config folder would make it again at every start; `rns_init.keep_stamps_across_starts` prevents that.
  Until a box has its first stamp, nobody hears it: run `scripts/rns_prestamp.py` before the switch.
- **Every new link costs a small proof of work too.** A far end that announces no price gets the default of 12.5
  (measured on a Pi 4: median 115 ms, worst 598); LXMF 1.3 announces 3.25 (1.5 ms). So new to old is slower until all boxes moved.
- **`rxb` counts only accepted packets.** Repeats and refused ones go to `frxb`. A quiet `rxb` is not a deaf radio (`e2552bac`).
- **Downgrading loses the address book:** `known_destinations` is renamed and ratchet files are deleted. Save the storage folder first.

## The network layer

- No source address in a packet. An address is a 128-bit hash of a public key and a name (`app.aspect`).
- Keys: X25519 and Ed25519. Links use AES-256-CBC with HMAC; AES-128 and AES-256-GCM are in the source but not enabled.
- MTU 500 bytes (464 for data); a link may agree on more where both ends allow it. At most 128 hops.
- **Routes: the newest announce wins, also over more hops. Of one announce, the copy heard first stays**, even if a later copy
  came over fewer hops. Exceptions: the route expired or was marked unresponsive; 1.6 also prefers an interface with a higher
  `gravity` (a setting, 0 by default). Link quality is never looked at. That is the gap in ROADMAP `BIC-6`.
  Read 2027-01-02 in `Transport.inbound` (`_inbound` in 1.6), the same in 1.3.9+mf.1 and 1.6.2. Older notes here said "fewest hops first": wrong.
- A node is only reachable after its announce was heard. Announces may use at most 2 % of an interface's airtime unless it is set otherwise.
- One rnsd per box is the *shared instance*; every other program is its client. `has_path` answers for this process,
  `get_next_hop` for rnsd: do not mix them.

| Object | Use |
|---|---|
| `Identity` | a key pair; `Identity.recall(hash)` gives a known one or None |
| `Destination` | an address, `IN` or `OUT`, `SINGLE` / `GROUP` / `PLAIN` |
| `Link` | an encrypted session with one far end |
| `Transport.register_announce_handler` | hear announces, filtered by aspect |

Tools: `rnstatus` (interfaces), `rnpath` (routes), `rnprobe`, `rnid`, `rncp`, `rnx`, `rnodeconf` (RNode radios).

## LXMF, the messages

Overhead 112 bytes: two addresses, a signature, time and structure.

| Method | What it does |
|---|---|
| `OPPORTUNISTIC` | one packet, no link |
| `DIRECT` | over a link; the sender learns whether it arrived |
| `PROPAGATED` | left at a propagation node for someone who is away |
| `PAPER` | as a QR code or text |

- `SENT` is not `DELIVERED`. For `PROPAGATED`, SENT means the propagation node has it. Never show either as "arrived".
- After 5 tries (3 or 4 on a very slow path) the router gives up. Our queue decides what happens then, not LXMF.

## Programs people use with it

NomadNet (text screen, pages; its data is in `~/.nomadnetwork`), Sideband (phone and desktop), MeshChatX (web).
They are clients of the box's rnsd. We support them and never stop or replace them unasked.

## RNS over other radios

- **RNode:** LoRa firmware made for RNS; the one we use. Fleet settings are in `docs/GATEWAY_DEPLOYMENT.md`.
- **RNS over Meshtastic** (`landandair/RNS_Over_Meshtastic`): RNS packets cut into Meshtastic ones. We do not run it;
  our bridge carries *messages* between the two instead.
- **RNS over MeshCore:** ROADMAP `R4`.

## Where to read on

| Question | File |
|---|---|
| Setting up a gateway | `docs/GATEWAY_BRIDGE_CONFIG_GUIDE.md` |
| What each bridge keeps, loses, translates | `.claude/foundations/bridge_contract_matrix.md` |
| Something is broken | `.claude/foundations/persistent_issues.md` |
| Finding peers, and bridging | `rns_discovery_and_bridging_brief_2026_11_21.md` |
| Our patches | `FORK.md` in `Nursedude/reticulum` and `Nursedude/lxmf` |
| The protocol itself | the Reticulum manual: <https://reticulum.network/manual/> |
