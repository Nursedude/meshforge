"""One manual telemetry request to a Meshtastic node, with an honest outcome.

Replaces the retired ``TelemetryPoller`` (2026-12-01, MAP-H H9 re-scoped). That
background loop ran ``meshtastic --host localhost`` — a SECOND PhoneAPI client on
meshtasticd's single-consumer :4403 stream (#17: it force-closes whoever holds
it) — and read a missing node tracker as "no silent nodes". What remains is the
operator's own request from the TUI.

What the CLI's exit means, from the pinned source (meshtastic 2.7.11,
``mesh_interface.py:740-800``, ``__main__.py:1204-1207``): ``--request-telemetry``
sends with ``wantResponse=True`` and BLOCKS for the reply, bounded by the
CLI's ``--timeout`` (default **300 s**, ``__main__.py:2452`` → ``Timeout(maxSecs=)``
at ``mesh_interface.py:123``; the 20 in ``util.Timeout`` is only the class
default — an earlier draft of this module read that one, Fable r3). We pass
``--timeout CLI_REPLY_WAIT_S`` explicitly and derive our deadline from it. Reply →
prints "Telemetry received:" and exits 0. No reply → "Timed out waiting for
telemetry" → exit 1. A ROUTING ``NO_RESPONSE`` → "No response from node" → exit 1.
An exit 0 WITHOUT the reply marker (a CLI that does not wait) is ``unconfirmed``,
never a reply. The CLI's own messages go to STDOUT (``our_exit`` prints).

Before connecting, :func:`phoneapi_slot` reads — never connects to — the slot:
``meshforge-gateway`` up, or a client already ESTABLISHED on :4403, = held;
either unreadable = unknown; both refuse. For the whole CLI run this process
also holds ``MESHTASTIC_CONNECTION_LOCK`` (busy = refused), so no in-process
MeshForge client can connect alongside it. Residual (named, not closed): an
OUT-of-process client between its connections when we read — a reconnecting
gateway (systemd unit or the daemon's gateway service), or the MAP's own
:4403 collect — its NORMAL path on a meshtasticd box (meshtasticd never
serves /json/nodes, #76) — that connects during our run still contends with
us (#17 force-close, read as error / no reply). Size, MEASURED 2026-12-01 on
the lab manager: the map connects ~0.36 s every ~4.5-5 min, so the overlap chance
is ~1 % for a reply in ~2 s and up to ~25 % for a full no-reply run.
Run length is bounded by ``CLI_DEADLINE_S`` (75 s).
"""

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from utils.tx_guard import assert_cli_args_allowed

logger = logging.getLogger(__name__)

OUTCOMES = ("reply", "no_reply", "unconfirmed", "refused", "error")

#: Passed as the CLI's ``--timeout``: bounds the config download AND the
#: reply wait (each a separate ``Timeout`` wait in 2.7.11).
CLI_REPLY_WAIT_S = 30
#: Our deadline for the whole CLI run: both waits + start-up margin. Must
#: exceed them, or our kill eats the CLI's own verdict (Fable r3 #1).
CLI_DEADLINE_S = 2 * CLI_REPLY_WAIT_S + 15

PHONEAPI_PORT = 4403
PROC_TCP = ("/proc/net/tcp", "/proc/net/tcp6")
_PORT_HEX = f":{PHONEAPI_PORT:04X}"
_LISTEN, _ESTABLISHED = "0A", "01"

_NODE_ID = re.compile(r"^!?([0-9a-fA-F]{8})$")
#: Not ONE node: 0xffffffff is the broadcast address (the firmware treats it
#: as addressed to every listener, MeshModule.cpp:102, so the first neighbour's
#: answer would read as "the" reply — Fable r4); 0 is reserved/unset.
_NOT_ONE_NODE = {"ffffffff": "the broadcast address — every node that hears "
                 "it could answer, so a reply could not be attributed",
                 "00000000": "a reserved id, not a node"}
_REPLY_MARKER = "Telemetry received:"
_TIMED_OUT = "Timed out waiting for telemetry"
_NO_RESPONSE = "No response from node"
_MAX_REPLY_LINES = 12
#: Lines the CLI prints AFTER the metrics that are not metrics.
_NOT_METRIC_PREFIXES = ("Aborting due to", "Error", "Warning", "Connection")
#: The CLI prints a device field the node did not send as 0 (its ``is not
#: None`` checks are always true on protobuf scalars, mesh_interface.py:808-821).
UNSET_AS_ZERO = "a 0 may mean the node did not report that field (the CLI prints unset fields as 0)"
_MAX_DETAIL = 200


@dataclass(frozen=True)
class TelemetryResult:
    outcome: str
    node_id: str
    detail: str
    reply_lines: Tuple[str, ...] = ()

    def __post_init__(self):
        if self.outcome not in OUTCOMES:
            raise ValueError(f"unknown telemetry outcome {self.outcome!r}")

    def line(self) -> str:
        head = {
            "reply": "Reply received from",
            "no_reply": "No reply from",
            "unconfirmed": "No reply confirmed (CLI exit 0, no reply printed) for",
            "refused": "Not sent to",
            "error": "Could not request telemetry from",
        }[self.outcome]
        return f"{head} {self.node_id}: {self.detail}"


def phoneapi_slot(*, gateway_state: Optional[Callable[[], str]] = None,
                  proc_paths: Iterable[str] = PROC_TCP) -> Tuple[str, str]:
    """``(state, detail)`` for the local :4403 slot, read without connecting.

    state: ``free`` · ``held`` · ``unknown`` · ``down`` (nothing listening).
    """
    if gateway_state is None:
        gateway_state = _gateway_state
    try:
        gw = gateway_state()
    except Exception as e:  # noqa: BLE001 — can't tell is its own answer
        return "unknown", f"could not read meshforge-gateway's state ({e})"
    if gw in ("available", "degraded"):
        return "held", ("meshforge-gateway holds :4403 — a second client "
                        "would force-close its stream")
    if gw not in ("not_running", "not_installed", "failed"):
        return "unknown", f"meshforge-gateway state is {gw!r} — cannot tell who holds :4403"

    readable, listening, established = 0, False, 0
    for path in proc_paths:
        try:
            with open(path, "r") as f:
                next(f, None)
                for row in f:
                    parts = row.split()
                    if len(parts) < 4 or not parts[1].upper().endswith(_PORT_HEX):
                        continue
                    if parts[3] == _LISTEN:
                        listening = True
                    elif parts[3] == _ESTABLISHED:
                        established += 1
            readable += 1
        except OSError as e:
            logger.debug("phoneapi_slot: %s: %s", path, e)
    if not readable:
        return "unknown", "could not read the kernel's TCP table — not connecting blind"
    if established:
        return "held", (f"{established} client(s) already connected to :4403 — "
                        "a second client would force-close theirs")
    if not listening:
        return "down", "nothing is listening on :4403 — is meshtasticd running?"
    return "free", "no client on :4403"


def _gateway_state() -> str:
    from utils.service_check import check_service
    return check_service("meshforge-gateway").state.value


def find_meshtastic_cli() -> Optional[str]:
    from utils.paths import get_real_user_home
    for candidate in (get_real_user_home() / ".local" / "bin" / "meshtastic",
                      Path("/usr/local/bin/meshtastic"), Path("/usr/bin/meshtastic")):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("meshtastic")


def _connection_lock():
    from utils.meshtastic_connection import connection_lock_for
    return connection_lock_for("localhost")


def _words(text: str) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1][:_MAX_DETAIL] if lines else ""


def request_telemetry(node_id: str, *,
                      runner: Callable = subprocess.run,
                      slot: Callable[[], Tuple[str, str]] = phoneapi_slot,
                      cli_finder: Callable[[], Optional[str]] = find_meshtastic_cli,
                      lock_factory: Callable = _connection_lock) -> TelemetryResult:
    """Ask ``node_id`` for device telemetry through the local meshtasticd."""
    m = _NODE_ID.match((node_id or "").strip())
    if not m:
        return TelemetryResult("refused", (node_id or "")[:20] or "(empty)",
                               "not a node id — expected !xxxxxxxx (8 hex digits)")
    nid = "!" + m.group(1).lower()
    if nid[1:] in _NOT_ONE_NODE:
        return TelemetryResult("refused", nid, _NOT_ONE_NODE[nid[1:]])

    cli = cli_finder()
    if not cli:
        return TelemetryResult("error", nid, "meshtastic CLI not found — install "
                               "it in-app from Radio > Install/Reinstall CLI")

    lock = lock_factory()
    if not lock.acquire(blocking=False):
        return TelemetryResult("refused", nid, "another MeshForge connection to "
                               "meshtasticd is open in this program — try again "
                               "when it finishes")
    try:
        state, why = slot()
        if state == "down":
            return TelemetryResult("error", nid, why)
        if state != "free":
            return TelemetryResult("refused", nid, why)

        # RF egress chokepoint — outside the try: a refusal is never an outcome.
        assert_cli_args_allowed(["--request-telemetry"], "localhost",
                                detail=f"telemetry_request dest={nid}")
        cmd = [cli, "--host", "localhost", "--timeout", str(CLI_REPLY_WAIT_S),
               "--request-telemetry", "--dest", nid]
        try:
            proc = runner(cmd, capture_output=True, text=True, timeout=CLI_DEADLINE_S)
        except subprocess.TimeoutExpired:
            return TelemetryResult("error", nid, f"the CLI did not finish in {CLI_DEADLINE_S} s")
        except OSError as e:
            return TelemetryResult("error", nid, f"could not run the CLI: {e}")
        except ValueError as e:   # UnicodeDecodeError from text=True
            return TelemetryResult("error", nid, f"the CLI's output could not be "
                                   f"decoded ({type(e).__name__}) — the request "
                                   "may have been answered")
    finally:
        lock.release()

    out, err = proc.stdout or "", proc.stderr or ""
    both = out + "\n" + err
    # The reply marker is printed only by onResponseTelemetry on a TELEMETRY
    # answer: that is the measurement, whatever the exit code did afterwards.
    if _REPLY_MARKER in out:
        lines = []
        for l in out.split(_REPLY_MARKER, 1)[1].splitlines():
            l = l.strip()
            if not l:
                continue
            if l.startswith(_NOT_METRIC_PREFIXES):
                break
            lines.append(l)
        logger.info("telemetry reply from %s", nid)
        if not lines:
            return TelemetryResult("reply", nid, "a reply arrived but the CLI "
                                   "printed no metric lines from it")
        return TelemetryResult("reply", nid, "reply received — " + UNSET_AS_ZERO,
                               tuple(lines[:_MAX_REPLY_LINES]))
    if proc.returncode == 0:
        return TelemetryResult("unconfirmed", nid, "whether the request even went "
                               "out is not shown (a CLI that does not wait, or a "
                               "disabled channel, also exits 0)")
    # NO_RESPONSE FIRST: in 2.7.11 our_exit() runs on the reader thread
    # (SystemExit ends only that thread), so the main thread STILL times out
    # and prints both lines (Fable r2, reproduced offline against 2.7.11).
    if _NO_RESPONSE in both:
        return TelemetryResult("no_reply", nid, "the mesh answered NO_RESPONSE — "
                               "the node has no telemetry to send or firmware < 2.1.22")
    if _TIMED_OUT in both:
        return TelemetryResult("no_reply", nid, f"no reply within the CLI's "
                               f"{CLI_REPLY_WAIT_S} s wait — out of range, asleep, "
                               "busy mesh, or another client took our connection "
                               "to meshtasticd mid-wait")
    words = _words(err) or _words(out)
    return TelemetryResult("error", nid, f"CLI exit {proc.returncode}"
                           + (f": {words}" if words else ""))


def telemetry_heard_screen(nodes) -> Tuple[str, str]:
    """``(title, body)`` for the TUI's "No Telemetry Heard" screen — the ONE
    place that decides what it says (the TUI renders it, nothing else).

    Three answers, never two: quiet nodes listed · every online node heard ·
    CANNOT TELL. The subscriber decodes telemetry only from MQTT JSON uplink
    (``_handle_telemetry`` is reached from the JSON path only), so when it has
    heard device telemetry from NO node at all, every node looking "quiet"
    is its own deafness, not theirs (Fable r2 #3)."""
    title = "No Telemetry Heard"
    online = [n for n in nodes if n.is_online()]
    if not online:
        return title, "No node is online right now (heard in the last 15 min)."
    if not any(getattr(n, "device_metrics_at", None) is not None for n in nodes):
        return title, (
            "CANNOT TELL — this MQTT subscriber has decoded device telemetry\n"
            "from NO node since it started. It reads telemetry only from\n"
            "MQTT JSON uplink; with JSON off (or only encrypted /e/ topics)\n"
            "it is deaf to telemetry, so every node would look quiet.\n\n"
            f"{len(online)} node(s) online; none can be judged here.")
    quiet = no_device_telemetry_heard(nodes)
    scope = ("'Heard' = at least one device-telemetry packet decoded by this\n"
             "MQTT subscriber since it started (any time, not recently).")
    if not quiet:
        return title, (f"All {len(online)} online node(s) have sent device "
                       "telemetry.\n\n" + scope)
    by_id = {n.node_id: n for n in nodes}
    lines = [f"ONLINE, NO DEVICE TELEMETRY HEARD: {len(quiet)} of {len(online)}",
             "=" * 50, ""]
    for node_id in quiet[:20]:
        n = by_id[node_id]
        name = (getattr(n, "long_name", "") or getattr(n, "short_name", "")
                or node_id)
        lines.append(f"  {node_id}  {name[:15]:<15} (seen {n.get_age_string()})")
    if len(quiet) > 20:
        lines.append(f"\n  ... and {len(quiet) - 20} more")
    lines += ["", scope,
              "A node heard only on encrypted (/e/) topics, or only as a",
              "gateway, is listed too: its telemetry may be arriving undecoded.",
              "", "Use 'Request from Node' to ask one of them."]
    return title, "\n".join(lines)


def no_device_telemetry_heard(nodes) -> List[str]:
    """Online nodes from which this subscriber has heard NO device_metrics packet.

    Reads ``device_metrics_at`` — stamped by the decoder when a device_metrics
    payload ARRIVES, whatever fields it carries (proto3 drops zero-valued
    fields, and range checks may discard others), never inferred from which
    metric values happen to be set."""
    return [n.node_id for n in nodes
            if n.is_online() and n.device_metrics_at is None]
