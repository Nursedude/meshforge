"""LXMF tracer — one-shot PING+ACK measurement to each peer.

Reads peers from ``~/.config/meshforge/lab_peers`` (``name=hash`` per
line; ``#`` comments OK). For each peer:

1. Resolves the LXMF path (requests if unknown).
2. Sends ``PING seq=<seq> from=<self_short>`` to the peer.
3. Waits up to ``--ack-timeout`` seconds for an inbound ACK that
   matches ``orig=<self_short>`` and ``seq=<seq>``.
4. Emits one journal line per peer:
   ``tracer: rtt seq=N peer=<name> result=ok|timeout|no-route ms=<int>``

Self-loopback path: list yourself in lab_peers and the same code path
proves standalone reliability (the "fleet can do it - so can standalone"
constraint from L1 plan question #3).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from utils.tx_guard import assert_rns_tx_allowed

logger = logging.getLogger("lab.tracer")

# The `-m` name this module runs as (systemd units, virtual_fleet) — DERIVED,
# never typed: the start-up sweep keeps a pre-fix dir only while another
# process runs this exact name, so a typo here would delete a live one
# (review 2026-11-17 r3 F1). None (run by path) = no pre-fix sweep.
_OWNER_MODULE = getattr(__spec__, "name", None)


DEFAULT_PATH_TIMEOUT_S = 8.0
DEFAULT_ACK_TIMEOUT_S = 30.0
DEFAULT_PATH_RETRIES = 3
DEFAULT_PATH_RETRY_BACKOFF_S = 1.5

# Per-fire JSON state. Survives volatile journals on Pi boxes (every
# fleet box runs `Storage=volatile`, which rotates user-unit journal
# data away within an hour on small tmpfs partitions; the original
# 2026-05-12 design assumed durable journals and broke fleet rollups
# as a result — see project_lab_install_gap_moc3.md follow-up).
STATE_SCHEMA_VERSION = 1
STATE_TTL_DAYS = 7


@dataclass
class Peer:
    """One row from lab_peers."""
    name: str
    hash_hex: str

    @property
    def dest_hash(self) -> bytes:
        return bytes.fromhex(self.hash_hex)


#: Result for every peer when THIS box could not initialise RNS (incl. the
#: #69 join-only refusal). Observer-side: it says nothing about any peer, so
#: utils.watchdog_probes_tracer keeps it out of peer history. Test-pinned to
#: that module's OBSERVER_INIT_ERROR (honest_failure_modes #5).
RESULT_RNS_INIT_ERROR = "rns-init-error"


@dataclass
class TraceResult:
    """One outcome row from a tracer run."""
    seq: int
    peer: str
    result: str  # "ok" | "timeout" | "no-route" | "send-error" | RESULT_RNS_INIT_ERROR
    rtt_ms: int  # 0 when result != "ok"
    # Path-resolve attempts used before this peer's PING was sent (or
    # before resolution gave up). 1 = first try succeeded; >1 = cold-
    # start retried successfully; equal to --path-retries = exhausted.
    # Phase-1 watchdog reads this from /fleet/tracer-fires to surface
    # cold-start vs persistent unreachable in /api/status.watchdog.
    path_retries_used: int = 1
    # rnsd's own path entry for this peer, taken AFTER the run's results were
    # decided (describe_path); set only on result == "timeout", "" otherwise.
    path_at_timeout: str = ""


@dataclass
class _PendingPing:
    """Tracks one outbound PING awaiting an ACK."""
    seq: int
    peer_name: str
    sent_at_monotonic: float
    ack_event: threading.Event = field(default_factory=threading.Event)
    rtt_ms: int = 0
    path_retries_used: int = 1


# --------------------------------------------------------------- peers file


def _peers_file_default() -> Path:
    from utils.paths import get_real_user_home
    return get_real_user_home() / ".config" / "meshforge" / "lab_peers"


def parse_peers_file(text: str) -> List[Peer]:
    """Parse a ``lab_peers`` file body.

    Format: one ``name=32-hex`` per line. ``#`` starts a comment. Blank
    lines OK. Returns peers in file order so the operator controls the
    PING sequence (useful when one peer is the slow link).
    """
    peers: List[Peer] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            logger.warning("peers line %d: missing '=' — skipping: %r", lineno, raw)
            continue
        name, _, hash_hex = line.partition("=")
        name = name.strip()
        hash_hex = hash_hex.strip().lower()
        if not name:
            logger.warning("peers line %d: empty name — skipping", lineno)
            continue
        if len(hash_hex) != 32 or any(c not in "0123456789abcdef" for c in hash_hex):
            logger.warning(
                "peers line %d: hash must be 32 hex chars — skipping %r",
                lineno, raw,
            )
            continue
        peers.append(Peer(name=name, hash_hex=hash_hex))
    return peers


def load_peers(path: Optional[Path] = None) -> List[Peer]:
    p = path or _peers_file_default()
    if not p.exists():
        return []
    return parse_peers_file(p.read_text())


# ---------------------------------------------------------------- ACK match


def match_ack_to_pending(
    body: str, self_short: str, pending: Dict[int, _PendingPing],
) -> Optional[Tuple[int, _PendingPing]]:
    """Given an inbound LXMF body, find the matching pending PING.

    Returns (seq, _PendingPing) on match, None otherwise. Out-of-order
    delivery is handled — we key by seq, not arrival order.
    """
    from lab._lab_common import parse_ack

    ack = parse_ack(body)
    if not ack:
        return None
    if ack.orig != self_short:
        # Belongs to another tracer instance on this box (unlikely) or
        # someone else's traffic. Ignore.
        return None
    p = pending.get(ack.seq)
    if p is None:
        # Late ACK after timeout. Don't fail-loud; tracer already
        # recorded the timeout result.
        logger.debug("tracer: late ack seq=%d (already timed out)", ack.seq)
        return None
    return ack.seq, p


# ------------------------------------------------------------------ RNS bits


def _build_client_config(tmpdir: Path) -> Path:
    """Same shape as lxmf_echo._build_client_config — duplicated rather
    than imported to keep the two modules' import surfaces independent."""
    from utils.paths import ReticulumPaths

    instance_name = ReticulumPaths.get_configured_instance_name()
    lines = [
        "# MeshForge lab-tracer RNS client config (auto-generated)",
        "[reticulum]",
        "share_instance = Yes",
        f"instance_name = {instance_name}",
        "shared_instance_port = 37428",
        "instance_control_port = 37429",
    ]
    rpc_key = ReticulumPaths.get_shared_rpc_key()
    if rpc_key:
        lines.append(f"rpc_key = {rpc_key}")
    cfg = tmpdir / "config"
    cfg.write_text("\n".join(lines) + "\n")
    return cfg


def _resolve_path(
    RNS, dest_hash: bytes, timeout_s: float,
    *,
    retries: int = DEFAULT_PATH_RETRIES,
    retry_backoff_s: float = DEFAULT_PATH_RETRY_BACKOFF_S,
) -> Tuple[bool, int]:
    """Block until RNS has a path or all retries exhausted.

    Returns ``(resolved, attempts_used)``. ``attempts_used`` is 1 for
    a first-try success, 2..retries for cold-start successes, and
    equals ``retries`` when all attempts fail.

    Why retries: today's /fleet symptom showed every box reporting
    100% timeout against moc1 while moc1's echo responder was healthy
    and answering. A single 8s ``request_path`` window doesn't tolerate
    path_table cold-starts when the local RNS just initialized — by
    the time the second-fire fires, the cache has populated and the
    same probe succeeds. Re-issuing ``request_path`` between attempts
    pokes RNS to re-flood the announce request, mirroring Issue #65's
    two-tier transient/persistent backoff pattern: cold-start gets one
    cheap retry, a real outage exhausts all and reports honestly.
    """
    retries = max(1, retries)
    for attempt in range(1, retries + 1):
        if not RNS.Transport.has_path(dest_hash):
            try:
                RNS.Transport.request_path(dest_hash)
            except Exception as exc:
                logger.debug(
                    "tracer: request_path raised on attempt %d: %s",
                    attempt, exc,
                )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if RNS.Transport.has_path(dest_hash):
                return True, attempt
            time.sleep(0.1)
        # Backoff before next retry (except after the last attempt).
        if attempt < retries:
            time.sleep(retry_backoff_s)
    return RNS.Transport.has_path(dest_hash), retries


class _WitnessAborted(Exception):
    """The ask thread ended on a non-Exception (SystemExit, ...). Carried to
    the MAIN thread as a plain Exception — re-raising the original there
    would kill the fire — named after the original for the log line."""


class _PathTableOnce:
    """Ask rnsd for its path table at most ONCE per run, in a daemon thread.

    The ask is a shared-instance RPC whose CONNECT can block uninterruptibly
    on a wedged rnsd (the unix_wait_for_peer case bounded_block exists for),
    and bounded_block's answer to an overrun is os._exit — losing the whole
    fire. So the witness never blocks the run: a daemon thread does the ask,
    we join it for PATH_WITNESS_JOIN_S, and an ask still running reads
    UNKNOWN. A thread stuck in connect dies with the process. Failures are
    cached too: one ask, one bounded cost, however many peers timed out —
    and ONE answer per fire: an ask still running at the join is cached as
    UNKNOWN even if it answers later, so a fire never mixes UNKNOWN and found
    rows for one table.
    """

    def __init__(self, reticulum, join_s: float):
        self._reticulum = reticulum
        self._join_s = join_s
        self._thread: Optional[threading.Thread] = None
        self._box: Dict[str, object] = {}

    def _ask(self) -> None:
        try:
            self._box["table"] = self._reticulum.get_path_table()
        except Exception as exc:  # recorded, re-raised to every caller
            self._box["exc"] = exc
        except BaseException as exc:  # never re-raise SystemExit & co. in main
            self._box["exc"] = _WitnessAborted(type(exc).__name__)

    def get_path_table(self, max_hops=None):
        if self._thread is None:
            # daemon=True is LOAD-BEARING: an ask stuck in the RPC connect/auth
            # handshake (unbounded — the fork bounds only the response) must
            # not hold process exit. Pinned by a test.
            thread = threading.Thread(
                target=self._ask, name="tracer-path-witness", daemon=True)
            self._thread = thread
            try:
                thread.start()
            except RuntimeError as exc:  # can't start: blind, same reason for all
                self._box["exc"] = exc
            else:
                thread.join(self._join_s)
                if thread.is_alive():  # still asking: UNKNOWN for the whole fire
                    self._box["exc"] = TimeoutError(
                        "witness rpc still running after %.0fs" % self._join_s)
        if "exc" in self._box:
            raise self._box["exc"]  # type: ignore[misc]
        return self._box["table"]


# Upper bound the path-at-timeout witness adds to a fire (one joined ask),
# added to the post-init bound so it never eats the 20 s buffer.
PATH_WITNESS_JOIN_S = 5.0

# The unit's systemd backstop (templates/systemd/meshforge-tracer-user.service
# TimeoutStartSec -- test-pinned to this value, hfm #5). It must outlast the
# worst-case fire below, or systemd kills a slow fire before it logs its
# results and path-at-timeout lines -- blind exactly when the mesh is bad.
# Below the timer's 10-min cadence. Was 120 s while a 9-peer fire's own bound
# was ~442 s (0 kills in 6,130 fires, max 47.7 s -- never reached, 11-30).
UNIT_TIMEOUT_START_S = 540
# Work after the post-init bound: the tmpdir removal, the state-file write and
# the RNS/LXMF atexit handlers (teardown + result sort run INSIDE the bound).
# NOT bounded in-process -- an allowance; systemd is the only backstop there.
EXIT_TAIL_S = 10.0
# Init time NOT covered by RNS_INIT_TIMEOUT_S or the rnsd-listener wait
# constant (utils.rns_init.init_reticulum_with_watchdog; review r1 I1, r2 I1).
# An ALLOWANCE, enumerated, not a hard bound -- the >=60 s headroom pin carries
# what is not modelled:
#   preflight: two is_service_enabled("rnsd") checks (5 s each) + the `ss -xnpl`
#     owner scan, its 0.2 s settle and one re-scan (5 s each)  = 20.2 s
#   wait overshoot: _wait_for_rnsd_listener checks its deadline only at the
#     loop top, so one more iteration (scan + 0.2 s + re-scan + 0.5 s poll)
#     can run past it                                          = 10.7 s
INIT_ALLOWANCE_S = (2 * 5.0 + 5.0 + 0.2 + 5.0) + (5.0 + 0.2 + 5.0 + 0.5)
# The INSTALLED unit says its own backstop (templates/systemd/
# meshforge-tracer-user.service: Environment= beside TimeoutStartSec=, test-
# pinned equal). The fire compares against what systemd will actually enforce,
# and a unit installed before this line existed is SAID (review r2 I3).
UNIT_TIMEOUT_ENV = "MESHFORGE_TRACER_UNIT_TIMEOUT_S"


def post_init_bound_s(
    n_peers: int,
    *,
    path_timeout_s: float = DEFAULT_PATH_TIMEOUT_S,
    path_retries: int = DEFAULT_PATH_RETRIES,
    path_retry_backoff_s: float = DEFAULT_PATH_RETRY_BACKOFF_S,
    ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S,
    peer_timeout_overrides: Optional[Dict[str, float]] = None,
) -> float:
    """THE post-init bound ``run_trace`` hands ``bounded_block``. Per peer up
    to retries*(timeout+backoff) (worst-case override wins); the ACK wait is
    concurrent; 20 s covers LXMRouter init + announce + send-loop overhead;
    the witness's bounded join is added, never taken from that buffer."""
    # _resolve_path makes at least one attempt whatever --path-retries says
    attempts = max(1, path_retries)
    per_peer_max_s = attempts * (path_timeout_s + path_retry_backoff_s)
    overrides = peer_timeout_overrides or {}
    if overrides:
        per_peer_max_s = max(per_peer_max_s, max(
            attempts * (t + path_retry_backoff_s) for t in overrides.values()))
    return n_peers * per_peer_max_s + ack_timeout_s + 20.0 + PATH_WITNESS_JOIN_S


def init_bound_s() -> float:
    """Estimated worst case for RNS init: the allowance above + the wait for
    rnsd's listener (a fire right after a reboot or an rnsd restart) + the
    constructor watchdog. Read from their constants at call time."""
    from lab import _lab_common
    from utils import rns_init
    return (INIT_ALLOWANCE_S + rns_init.DEFAULT_WAIT_FOR_RNSD_TIMEOUT_S
            + _lab_common.RNS_INIT_TIMEOUT_S)


def fire_bound_s(n_peers: int, **kw: Any) -> float:
    """ESTIMATED worst case for a fire: init (an allowance, see
    INIT_ALLOWANCE_S) + the post-init bound (hard: bounded_block) + the exit
    tail (an allowance). Peer loading / state pruning before init and the
    exit tail are unbounded in-process; systemd backstops them."""
    return init_bound_s() + post_init_bound_s(n_peers, **kw) + EXIT_TAIL_S


def backstop_warning(worst_s: float, n_peers: int, env: Dict[str, str],
                     pid: int) -> Optional[str]:
    """The one start-of-fire line about the unit's backstop, or None.

    Reads what the INSTALLED unit declares (``UNIT_TIMEOUT_ENV``). When this
    process IS the unit's main process (``SYSTEMD_EXEC_PID`` == ``pid``, set by
    systemd >= 248 for ExecStart; review r3 N3: INVOCATION_ID is inherited by
    anything a unit spawns, e.g. virtual_fleet, and would accuse it) a unit
    that declares nothing predates the fix -- its TimeoutStartSec may still be
    120 s -- and that is said. Any other run has no backstop to compare against."""
    raw = env.get(UNIT_TIMEOUT_ENV)
    if raw is None:
        if env.get("SYSTEMD_EXEC_PID") != str(pid):
            return None
        return ("tracer: the installed unit does not declare its backstop (%s) -- it "
                "predates 2026-11-30 and its TimeoutStartSec may still be 120 s, below "
                "this fire's ~%.0f s worst case; re-run scripts/install_lab_traffic.sh"
                % (UNIT_TIMEOUT_ENV, worst_s))
    try:
        backstop = float(raw)
    except ValueError:
        backstop = float("nan")
    if not backstop > 0:  # NaN, 0, negative: unreadable, never "fits"
        return ("tracer: the unit's declared backstop %s=%r is unreadable -- cannot "
                "tell whether this fire's ~%.0f s worst case fits" % (UNIT_TIMEOUT_ENV, raw, worst_s))
    if worst_s > backstop:
        return ("tracer: worst-case fire %.0f s (%d peers) exceeds the unit's "
                "TimeoutStartSec %.0f s -- systemd may kill a slow fire before it logs; "
                "raise TimeoutStartSec + %s together "
                "(templates/systemd/meshforge-tracer-user.service) or split lab_peers"
                % (worst_s, n_peers, backstop, UNIT_TIMEOUT_ENV))
    return None


def _iface_key_path() -> Path:
    from utils.paths import get_real_user_home
    return get_real_user_home() / ".config" / "meshforge" / "tracer_iface_key"


IFACE_KEY_BYTES = 32


def _iface_key() -> Optional[bytes]:
    """THIS box's secret for the off-box interface tag (utils.tracer_fires.
    public_iface). Created ONCE and atomically: a full 32-byte 0600 temp file
    is hard-linked into place, so a racing fire or a kill mid-write can never
    leave a short key (review r1 N4). Wrong length or unreadable: None -- the
    tag reads ``#?`` and that is SAID; never overwritten, never unkeyed."""
    import tempfile
    p = _iface_key_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists() and not p.is_symlink():
            fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".tracer_iface_key.")
            try:
                with os.fdopen(fd, "wb") as f:      # mkstemp: 0600
                    f.write(os.urandom(IFACE_KEY_BYTES))
                try:
                    os.link(tmp, str(p))
                except FileExistsError:
                    pass                            # another fire won: read theirs
            finally:
                os.unlink(tmp)
        key = p.read_bytes()
        mode = p.stat().st_mode & 0o777
    except OSError as exc:
        logger.warning("tracer: tracer_iface_key unusable (%s) -- off-box "
                       "interface tags read #? this fire", type(exc).__name__)
        return None
    if len(key) != IFACE_KEY_BYTES:
        logger.warning("tracer: tracer_iface_key at %s is %d bytes, not %d -- left "
                       "as is; off-box interface tags read #?", p, len(key), IFACE_KEY_BYTES)
        return None
    if mode & 0o077:
        logger.warning("tracer: tracer_iface_key at %s is mode %o -- readable beyond "
                       "its owner; `chmod 600` it", p, mode)
    return key


def describe_path(reticulum, dest_hash: bytes, now: Optional[float] = None,
                  *, iface_render=None) -> str:
    """rnsd's OWN path entry for ``dest_hash``, as a one-line log fragment.

    Why (2026-11-30): the hub's probes to the lab Pi timed out for ~40 min with a
    path PRESENT (timeout, never no-route) and healed at the next echo
    re-announce, which overwrote the entry — so which leg had gone stale was
    unrecoverable. Logged on every timeout so the next event names the leg.

    The tracer is a shared-instance client: its own Transport.path_table only
    ever says "via the local instance", so this asks rnsd over its RPC (the
    fork bounds the RESPONSE; the connect/auth handshake is not bounded —
    hence _PathTableOnce's daemon thread).

    Tri-state, never collapsed: a found entry · ``path=absent``
    (rnsd answered, holds none) · ``path=UNKNOWN (...)`` (the ask failed —
    blind is not absent, honest_failure_modes #1/#2).
    """
    try:
        table = reticulum.get_path_table()
    except Exception as exc:  # RPC wedge/refusal: blind, never "absent"
        reason = str(exc) if isinstance(exc, _WitnessAborted) else type(exc).__name__
        return "path=UNKNOWN (%s)" % reason
    if not isinstance(table, list):
        return "path=UNKNOWN (answer %s)" % type(table).__name__
    entry = next((e for e in table
                  if isinstance(e, dict) and e.get("hash") == dest_hash), None)
    if entry is None:
        return "path=absent"
    now = time.time() if now is None else now

    def _secs(ts):
        try:
            v = float(ts)
        except (TypeError, ValueError, OverflowError):
            return None
        return v if math.isfinite(v) else None  # inf/NaN: not a time

    learned = _secs(entry.get("timestamp"))
    if learned is None:
        learned_s = "?"
    elif now < learned:
        # rnsd's stamp is in OUR future: a clock step (RTC-less Pi, NTP), not
        # a fact (honest_failure_modes #6) — say so, never a negative age.
        learned_s = "clock?"
    else:
        learned_s = "%d" % (now - learned)
    expires = _secs(entry.get("expires"))
    if expires is None:
        expires_s = "?"
    elif expires < now:
        # rnsd culls expired paths only periodically: an expired entry can
        # still be in the table — exactly the stale case this witness hunts.
        expires_s = "expired:%ds_ago" % (now - expires)
    else:
        expires_s = "%d" % (expires - now)

    via = entry.get("via")
    via_s = via.hex()[:8] if isinstance(via, (bytes, bytearray)) else "?"
    return "hops=%s via=%s iface=%s learned_s_ago=%s expires_in_s=%s" % (
        entry.get("hops", "?"), via_s,
        entry.get("interface", "?") if iface_render is None
        else iface_render(entry.get("interface")),
        learned_s, expires_s,
    )


def parse_peer_timeout_overrides(
    raw: List[str],
) -> Dict[str, float]:
    """Parse ``--peer-timeout NAME=SECS`` repeated args.

    Per-peer override lets the operator dial up the budget for a peer
    that reliably needs longer (e.g. a moc box that's two RNS hops
    deep) without inflating the global timeout for fast peers. Mirrors
    Issue #65's per-peer backoff_extended pattern.

    Garbage entries log a warning and are skipped — the tracer is an
    observability tool; a typo in a CLI arg shouldn't fail the fire.
    """
    overrides: Dict[str, float] = {}
    for spec in raw or []:
        if "=" not in spec:
            logger.warning("tracer: --peer-timeout: missing '=' in %r", spec)
            continue
        name, _, secs = spec.partition("=")
        name = name.strip()
        if not name:
            logger.warning("tracer: --peer-timeout: empty peer name in %r", spec)
            continue
        try:
            secs_f = float(secs.strip())
        except (TypeError, ValueError):
            logger.warning(
                "tracer: --peer-timeout: bad seconds value in %r — skipping",
                spec,
            )
            continue
        if secs_f <= 0:
            logger.warning(
                "tracer: --peer-timeout: %s=%.1f is non-positive — skipping",
                name, secs_f,
            )
            continue
        overrides[name] = secs_f
    return overrides


# ---------------------------------------------------------------- main flow


def run_trace(
    peers: List[Peer],
    path_timeout_s: float = DEFAULT_PATH_TIMEOUT_S,
    ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S,
    seq_start: int = 1,
    *,
    path_retries: int = DEFAULT_PATH_RETRIES,
    path_retry_backoff_s: float = DEFAULT_PATH_RETRY_BACKOFF_S,
    peer_timeout_overrides: Optional[Dict[str, float]] = None,
) -> List[TraceResult]:
    """Send one PING per peer, wait for ACKs (concurrent), emit results.

    PINGs are fired sequentially (small inter-peer gap so we don't burst
    the channel), but ACKs are matched in parallel by a single inbound
    callback. With N peers, total time is bounded by:

        N * (path_timeout_s + small_send_time) + ack_timeout_s

    not N * full_timeout — because we wait for all ACKs concurrently
    after all PINGs are out.
    """
    try:
        import RNS
        import LXMF
    except ImportError as exc:
        logger.error("RNS/LXMF not installed: %s", exc)
        return []

    from lab._lab_common import (
        bounded_block,
        exit_scoped_tmpdir, lxmf_router_flushed,
        init_reticulum_with_watchdog,
        load_or_create_identity, make_ping_body, short_name,
    )

    self_short = short_name()
    # A fire whose own worst case outlasts the unit's backstop is SAID up
    # front: systemd would kill it silently, results and witness lines too.
    worst_s = fire_bound_s(
        len(peers), path_timeout_s=path_timeout_s, path_retries=path_retries,
        path_retry_backoff_s=path_retry_backoff_s, ack_timeout_s=ack_timeout_s,
        peer_timeout_overrides=peer_timeout_overrides)
    warn = backstop_warning(worst_s, len(peers), dict(os.environ), os.getpid())
    if warn:
        logger.warning(warn)
    pending: Dict[int, _PendingPing] = {}
    peer_hash_by_seq: Dict[int, bytes] = {}

    # exit_scoped_tmpdir, not TemporaryDirectory: the dir outlived every run
    # (1,553 leaked, 2026-11-17) — see its docstring for the exit order.
    with exit_scoped_tmpdir("meshforge_lab_tracer_",
                            owner_module=_OWNER_MODULE) as tmp:
        tmpdir = Path(tmp)
        # Virtual-fleet hook (lab.virtual_fleet): attach to a SANDBOX rnsd
        # instance by using ITS configdir directly — the same rnsd+clients-
        # share-one-configdir pattern the real fleet uses, so shared-instance
        # auth just works. Unset = production behavior, unchanged.
        configdir = os.environ.get("MESHFORGE_LAB_RNS_CONFIGDIR")
        if not configdir:
            _build_client_config(tmpdir)
            configdir = str(tmpdir)

        try:
            reticulum = init_reticulum_with_watchdog(configdir)
        except Exception as exc:
            logger.error("tracer: RNS init failed: %s", exc)
            return [
                TraceResult(seq=0, peer=p.name, result=RESULT_RNS_INIT_ERROR,
                            rtt_ms=0)
                for p in peers
            ]

        # Post-init region — LXMRouter init, announce, path-resolve, and
        # handle_outbound all open Unix-socket connections to rnsd's RPC
        # and can hang in unix_wait_for_peer if the listener wedges (the
        # init-only watchdog above has already disarmed by this point).
        # Bound this whole region. Formula accounts for path_retries:
        # per-peer can take up to retries*(timeout+backoff), ACK wait is
        # concurrent, 20s buffer covers LXMRouter init + announce + send-
        # loop overhead.
        post_init_timeout_s = post_init_bound_s(
            len(peers), path_timeout_s=path_timeout_s, path_retries=path_retries,
            path_retry_backoff_s=path_retry_backoff_s, ack_timeout_s=ack_timeout_s,
            peer_timeout_overrides=peer_timeout_overrides)
        # The flush rides every exit from this region (TX-guard refusal, a
        # raise mid-send) INSIDE the bound: LXMF must persist while the dir
        # exists, or the exit re-creates it (1,553 leaked dirs, 2026-11-17).
        router = None
        with bounded_block(post_init_timeout_s, label="tracer post-init"), \
                lxmf_router_flushed(lambda: router):
            identity, _ = load_or_create_identity("lab_tracer")
            lxmf_storage = tmpdir / "lxmf"
            lxmf_storage.mkdir(parents=True, exist_ok=True)
            router = LXMF.LXMRouter(storagepath=str(lxmf_storage))
            source = router.register_delivery_identity(
                identity, display_name=f"lab-tracer ({self_short})",
            )

            # Inbound ACK matcher.
            def _on_receive(message):
                body = message.content
                if isinstance(body, bytes):
                    try:
                        body = body.decode("utf-8")
                    except UnicodeDecodeError:
                        body = body.decode("utf-8", errors="replace")
                match = match_ack_to_pending(body, self_short, pending)
                if match is None:
                    return
                seq, p = match
                p.rtt_ms = int((time.monotonic() - p.sent_at_monotonic) * 1000)
                p.ack_event.set()
                logger.info(
                    "tracer: ack seq=%d peer=%s rtt_ms=%d",
                    seq, p.peer_name, p.rtt_ms,
                )

            router.register_delivery_callback(_on_receive)

            # Announce so peers can resolve us (for the ACK return path).
            assert_rns_tx_allowed(kind="rns_announce", detail="lab tracer announce")
            router.announce(source.hash)
            time.sleep(0.2)  # let the announce hit the wire

            # Send PINGs.
            results: List[TraceResult] = []
            seq = seq_start
            for peer in peers:
                effective_timeout = (peer_timeout_overrides or {}).get(
                    peer.name, path_timeout_s,
                )
                resolved, attempts_used = _resolve_path(
                    RNS, peer.dest_hash, effective_timeout,
                    retries=path_retries,
                    retry_backoff_s=path_retry_backoff_s,
                )
                if not resolved:
                    logger.info(
                        "tracer: rtt seq=%d peer=%s result=no-route ms=0 retries=%d",
                        seq, peer.name, attempts_used,
                    )
                    results.append(TraceResult(
                        seq=seq, peer=peer.name, result="no-route", rtt_ms=0,
                        path_retries_used=attempts_used,
                    ))
                    seq += 1
                    continue

                if attempts_used > 1:
                    logger.info(
                        "tracer: peer=%s path resolved on attempt %d (cold-start)",
                        peer.name, attempts_used,
                    )

                dest_identity = RNS.Identity.recall(peer.dest_hash)
                if dest_identity is None:
                    logger.warning(
                        "tracer: recall returned None for peer=%s — counting "
                        "as no-route", peer.name,
                    )
                    results.append(TraceResult(
                        seq=seq, peer=peer.name, result="no-route", rtt_ms=0,
                        path_retries_used=attempts_used,
                    ))
                    seq += 1
                    continue

                destination = RNS.Destination(
                    dest_identity, RNS.Destination.OUT, RNS.Destination.SINGLE,
                    "lxmf", "delivery",
                )
                body = make_ping_body(seq, self_short)
                lxm = LXMF.LXMessage(destination, source, body, "lab tracer PING")

                ping = _PendingPing(
                    seq=seq, peer_name=peer.name,
                    sent_at_monotonic=time.monotonic(),
                    path_retries_used=attempts_used,
                )
                pending[seq] = ping
                peer_hash_by_seq[seq] = peer.dest_hash
                try:
                    assert_rns_tx_allowed(kind="lxmf_outbound", detail="lab tracer PING")
                    router.handle_outbound(lxm)
                except Exception as exc:
                    logger.warning(
                        "tracer: send failed seq=%d peer=%s: %s",
                        seq, peer.name, exc,
                    )
                    del pending[seq]
                    results.append(TraceResult(
                        seq=seq, peer=peer.name, result="send-error", rtt_ms=0,
                        path_retries_used=attempts_used,
                    ))
                    seq += 1
                    continue

                seq += 1
                # Small gap so we don't slam rnsd's outbound queue.
                time.sleep(0.05)

            # Wait for ACKs concurrently.
            deadline = time.monotonic() + ack_timeout_s
            for ping in list(pending.values()):
                remaining = max(0.0, deadline - time.monotonic())
                if ping.ack_event.wait(remaining):
                    results.append(TraceResult(
                        seq=ping.seq, peer=ping.peer_name,
                        result="ok", rtt_ms=ping.rtt_ms,
                        path_retries_used=ping.path_retries_used,
                    ))
                    logger.info(
                        "tracer: rtt seq=%d peer=%s result=ok ms=%d retries=%d",
                        ping.seq, ping.peer_name, ping.rtt_ms,
                        ping.path_retries_used,
                    )
                else:
                    results.append(TraceResult(
                        seq=ping.seq, peer=ping.peer_name,
                        result="timeout", rtt_ms=0,
                        path_retries_used=ping.path_retries_used,
                    ))
                    logger.info(
                        "tracer: rtt seq=%d peer=%s result=timeout ms=0 retries=%d",
                        ping.seq, ping.peer_name, ping.path_retries_used,
                    )

            # Path-at-timeout witness — a SECOND pass, after every ok/timeout
            # above is final, so the ask's latency can never turn a late ACK
            # into "ok". Bounded by PATH_WITNESS_JOIN_S, never blocking.
            timed_out = [r for r in results if r.result == "timeout"]
            if timed_out:
                path_rpc = _PathTableOnce(reticulum, PATH_WITNESS_JOIN_S)
                from utils.tracer_fires import public_iface
                key = _iface_key()
                for r in timed_out:
                    h = peer_hash_by_seq[r.seq]
                    # TRUST SPLIT (2026-12-01): the journal (local, trust-gated
                    # /fleet/logs) gets rnsd's raw interface string; the state
                    # JSON and the un-gated /fleet/tracer-fires get Type#tag.
                    # One cached table, so both renders read the same entry.
                    r.path_at_timeout = describe_path(
                        path_rpc, h, iface_render=lambda v: public_iface(v, key))
                    logger.info("tracer: path-at-timeout seq=%d peer=%s %s",
                                r.seq, r.peer, describe_path(path_rpc, h))

            # Close our links BEFORE exiting so the echoes drop their cached
            # link to this (about to be dead) process — see teardown_active_links.
            closed = teardown_active_links(RNS)
            if closed:
                logger.info("tracer: closed %d link(s) before exit", closed)

            # Sort results by seq so journal output is monotonic.
            results.sort(key=lambda r: r.seq)
            return results


# ---------------------------------------------------------------- state files



def teardown_active_links(rns_module, settle_s: float = 0.3) -> int:
    """Close every RNS link this one-shot process holds, before it exits.

    Root-caused 2026-10-09 (the "why is moc4 9 s" question): the tracer is a
    fresh process every 10 min with the SAME identity, and it just exited
    without closing anything. The echo's LXMRouter keeps the direct link it
    opened back to us cached for LINK_MAX_INACTIVITY = 600 s, and RNS does not
    call a link stale until STALE_TIME = 720 s — both longer than our cadence.
    So the echo's first ACK attempt on the NEXT fire goes out on a link whose
    far end is dead, and LXMF's retry schedule (4 s job loop, 7 s path wait,
    10 s delivery retry) became the measured RTT. Measured on the manager:
    empty cache 25 ms; warm (dead) cache 5,960 ms and 6,902 ms. Over 7 d on
    four boxes the sub-200 ms mode was 1-4% of fires.

    ``Link.teardown()`` transmits a close packet; the peer's
    ``delivery_link_closed`` drops its cache entry, so the next fire gets a
    fresh link and a millisecond answer. The party that dies closes the door.
    Returns the number of links closed; ``settle_s`` lets the close packets
    leave via rnsd before the process goes away.
    """
    links = list(getattr(rns_module.Transport, "active_links", None) or [])
    closed = 0
    for link in links:
        try:
            link.teardown()
            closed += 1
        except Exception as exc:  # a link that cannot close is not our exit's problem
            logger.debug("tracer: link teardown failed: %s", exc)
    if closed and settle_s > 0:
        time.sleep(settle_s)
    return closed

def _state_dir_default() -> Path:
    """``$XDG_STATE_HOME/meshforge/tracer`` (or ``~/.local/state/...``).

    Same shape `lab_synth_soak_*` use, so an operator only has to learn
    one path convention.
    """
    from utils.paths import get_real_user_home

    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else get_real_user_home() / ".local" / "state"
    return base / "meshforge" / "tracer"


def write_state_file(
    results: List[TraceResult],
    fire_at_unix: float,
    self_short: str,
    state_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Write one JSON file per fire: ``tracer-<unix-ts>.json``.

    One JSON object per file, terminated with a newline so ``cat *.json``
    produces clean JSONL for the aggregator. Returns the written path,
    or None on write failure (we never want state-file IO to fail the
    fire — observability, not gating).
    """
    sd = state_dir or _state_dir_default()
    try:
        sd.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("tracer: state dir create failed: %s", exc)
        return None

    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "fire_at_unix": float(fire_at_unix),
        "fire_at_iso": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(fire_at_unix),
        ),
        "self_short": self_short,
        "results": [
            {
                "seq": r.seq,
                "peer": r.peer,
                "result": r.result,
                "rtt_ms": r.rtt_ms,
                "path_retries_used": r.path_retries_used,
                # Only on a timeout: rnsd's path entry at that moment, so the
                # leg survives journal rotation on the small boxes.
                **({"path_at_timeout": r.path_at_timeout}
                   if r.path_at_timeout else {}),
            }
            for r in results
        ],
    }

    target = sd / f"tracer-{int(fire_at_unix)}.json"
    tmp = sd / f".tracer-{int(fire_at_unix)}.json.tmp"
    try:
        tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n")
        os.replace(tmp, target)
    except OSError as exc:
        logger.warning("tracer: state write failed: %s", exc)
        tmp.unlink(missing_ok=True)
        return None
    return target


def prune_state_dir(
    state_dir: Optional[Path] = None,
    ttl_days: int = STATE_TTL_DAYS,
    now_unix: Optional[float] = None,
) -> int:
    """Delete ``tracer-*.json`` files older than ``ttl_days``.

    Returns the count deleted. Best-effort: a single unlink failure
    logs and continues. Called from main() before the fire so a
    partial fire doesn't skip the prune cycle.
    """
    sd = state_dir or _state_dir_default()
    if not sd.is_dir():
        return 0
    cutoff = (now_unix if now_unix is not None else time.time()) - ttl_days * 86400
    deleted = 0
    for p in sd.glob("tracer-*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                deleted += 1
        except OSError as exc:
            logger.debug("tracer: prune skip %s: %s", p.name, exc)
    return deleted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--peers", type=Path, default=None,
        help="Override path to lab_peers file "
             "(default ~/.config/meshforge/lab_peers)",
    )
    parser.add_argument(
        "--path-retries", type=int, default=DEFAULT_PATH_RETRIES,
        help=(
            f"Path-resolve attempts per peer before giving up "
            f"(default {DEFAULT_PATH_RETRIES}). Re-issues request_path "
            f"between attempts to tolerate path_table cold-start."
        ),
    )
    parser.add_argument(
        "--path-retry-backoff", type=float,
        default=DEFAULT_PATH_RETRY_BACKOFF_S,
        help=(
            f"Seconds between path-resolve retries "
            f"(default {DEFAULT_PATH_RETRY_BACKOFF_S})."
        ),
    )
    parser.add_argument(
        "--peer-timeout", action="append", default=[],
        metavar="NAME=SECS",
        help=(
            "Per-peer path-resolve timeout override. Repeatable. "
            "Example: --peer-timeout moc1=12 --peer-timeout moc2=6. "
            "Useful when one peer is two RNS hops deep and needs longer "
            "than the global budget."
        ),
    )
    parser.add_argument(
        "--path-timeout", type=float, default=DEFAULT_PATH_TIMEOUT_S,
        help=f"Seconds to wait for path resolution (default {DEFAULT_PATH_TIMEOUT_S})",
    )
    parser.add_argument(
        "--ack-timeout", type=float, default=DEFAULT_ACK_TIMEOUT_S,
        help=f"Seconds to wait for ACKs (default {DEFAULT_ACK_TIMEOUT_S})",
    )
    parser.add_argument(
        "--loglevel", default="INFO",
        help="Python logging level (default INFO)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.loglevel.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    peers = load_peers(args.peers)
    if not peers:
        logger.error(
            "tracer: no peers in %s — nothing to do",
            args.peers or _peers_file_default(),
        )
        return 2

    logger.info("tracer: starting trace against %d peer(s)", len(peers))

    # Prune old state files BEFORE the fire so a long run won't skip a
    # prune cycle (and so we don't accidentally evict the file we just
    # wrote). Best-effort — failures don't gate the fire.
    deleted = prune_state_dir()
    if deleted:
        logger.debug("tracer: pruned %d expired state files", deleted)

    fire_at_unix = time.time()
    overrides = parse_peer_timeout_overrides(args.peer_timeout)
    if overrides:
        logger.info(
            "tracer: per-peer timeout overrides: %s",
            ", ".join(f"{n}={s:.1f}s" for n, s in sorted(overrides.items())),
        )
    results = run_trace(
        peers,
        path_timeout_s=args.path_timeout,
        ack_timeout_s=args.ack_timeout,
        path_retries=args.path_retries,
        path_retry_backoff_s=args.path_retry_backoff,
        peer_timeout_overrides=overrides,
    )

    # Durable per-fire state — the journal is volatile on the small
    # fleet boxes and the rollup can't see >1h of history. Aggregator
    # (lab_traffic_rollup.sh) reads these JSON files first; the journal
    # remains as a secondary human-readable log only.
    from lab._lab_common import short_name
    state_path = write_state_file(
        results, fire_at_unix=fire_at_unix, self_short=short_name(),
    )
    if state_path is not None:
        logger.debug("tracer: wrote state file %s", state_path)

    # Always exit 0 — the tracer is an observability tool, not a gating
    # check. Returning non-zero on partial failures would flag
    # `meshforge-tracer.service` as failed in systemd every cycle that
    # has a single timeout/no-route, drowning real failures (like the
    # daemon crashing) in routine red.
    return 0


if __name__ == "__main__":
    sys.exit(main())
