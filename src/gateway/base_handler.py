"""
Base class for gateway message handlers (ABC).

All gateway handlers (Meshtastic, MQTT, MeshCore) share a common constructor
signature and interface. This ABC codifies that contract and provides shared
concrete methods to eliminate duplication.
"""

from abc import ABC, abstractmethod
import hashlib
import json
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from utils.defaults import (MAX_MESHTASTIC_DM_MSG_LENGTH, MAX_MESHTASTIC_MSG_LENGTH,
                            MESHTASTIC_ONAIR_MAX_BROADCAST, MESHTASTIC_ONAIR_MAX_DM)

if TYPE_CHECKING:
    from .bridge_health import BridgeHealthMonitor
    from .config import GatewayConfig
    from .node_tracker import UnifiedNodeTracker

logger = logging.getLogger(__name__)


# Any leading bridge tag means the content already took a bridge detour
# and is present in the LXMF/RNS world — re-bridging it Mesh→RNS loops.
# Mirrors MeshAnchor's ECHO_LOOP_INVARIANT_PREFIXES (gateway/config.py)
# — keep the two lists in sync when adding a tag on either side.
#   "[RNS:"      MeshForge RNS→Mesh injection marker
#   "[MC:" / "[MeshCore]"  MeshAnchor MeshCore→Meshtastic egress
#   "[ch0:" / "[ch1:"      MeshAnchor LXMFBroadcast fan-out tags
#   "[Mesh:"     mesh→LXMF aggregation prefix (Issue #35)
BRIDGE_TAG_PREFIXES = (
    "[MeshCore]", "[MC:", "[RNS:", "[ch0:", "[ch1:", "[Mesh:",
)


def is_already_bridged(text: str) -> bool:
    """True if ``text`` carries a leading bridge-routing tag.

    Such content was injected onto the mesh FROM the RNS/LXMF world by a
    bridge, so it is already present there. Bridging it back to RNS
    (Mesh→RNS) is always a loop / duplicate. The original self-echo filter
    only caught a gateway's OWN echo (sender == its node); on a shared-RNS
    fleet where several gateways sit on the same channel, each one hears the
    others' injections and would otherwise re-bridge them — so the guard
    must fire regardless of sender. Genuine operator content (web UI / CLI
    sends) has no bridge prefix and is unaffected.

    Originally scoped to ``[RNS:]`` only, with MeshCore tags deliberately
    excluded. That exclusion was disproven live on moc (2026-06-03): bare
    ``[MC:p4]`` content injected through the gateway's own radio was
    re-bridged M→R to the full LXMF fan-out AND Phase-1 relayed to peer
    gateways — an echo amplifier. Now mirrors MeshAnchor's
    ``nested_drop_prefixes`` invariant list.
    """
    if not text:
        return False
    return text.lstrip().startswith(BRIDGE_TAG_PREFIXES)


def loop_guard_content_id(origin_token: str, content: str) -> str:
    """Channel-agnostic content_id for the M→R loop guard (transport-truth arc).

    Lives here (not in the byte-identical canonical_message.py) because the
    loop guard is a MeshForge-only arc primitive — keeping it out of the parity
    file avoids a cross-repo byte-drift for a feature MeshAnchor does not yet
    carry. It is a thin, deliberate specialization of ``compute_content_id``.

    The loop guard is INTRA-box: a true-origin R→M delivery REGISTERS this id
    on the RF-TX registry, and every M→R ingress that re-hears the content on
    RF must compute the SAME id to recognize the loop. But the ingress modes do
    NOT agree on how they see the channel: mqtt_bridge has the channel NAME
    (from the topic) while mesh_bridge / TCP see only the box-local NUMERIC slot
    (#77). Keying the loop guard on the channel would make it match in one mode
    and silently miss in another on the same box.

    So the loop-guard id deliberately DROPS the channel axis (channel="") and
    keys on ORIGIN + CONTENT only — computable identically at register and at
    every re-RX site. Origin is what a plain text-registry lookup lacks: it
    keeps byte-identical text from two DIFFERENT senders from colliding. The
    cost of dropping channel is a same-origin / byte-identical-text /
    cross-channel collision within the window — vanishingly rare. Failure
    direction (revised for Phase 4, 2026-07-01): a MISSED match is a cosmetic
    dup; but since the id is now also an egress SUPPRESSION key, a registration
    whose delivery evidence was weaker than radio-confirmed (the broker-publish
    -only true-origin inject) can convert a later hit into message LOSS — which
    is why register sites run on confirmed delivery and cid-only suppressions
    leave a witness stat. Empty content yields '' and is never suppressed
    (honest_failure_modes #1).

    Register (Phase 3) and check (Phase 2) MUST both route through this one
    function so they can never drift.
    """
    from .canonical_message import compute_content_id
    return compute_content_id(origin_token, content, "")


# The placeholder an ingress path mints when a mesh origin is unresolvable.
# Producers (_rns_bridge_xform M→R uplink, mqtt_bridge_handler ingress) and
# the mesh_origin_content_id filter below MUST share this one constant —
# a respelled producer sentinel would slip past the filter and collapse
# every unidentified sender onto one dedup-key bucket (cross-suppression =
# loss; honest_failure_modes #5, review 2026-07-01).
UNKNOWN_ORIGIN = "unknown"

# Non-identities the filter refuses: the shared sentinel plus the legacy
# 'None' artifact of a raw f-string over packet.get('fromId').
_NON_ORIGIN_SENTINELS = (UNKNOWN_ORIGIN, "None")


def mesh_origin_content_id(origin_id: Optional[str], content: str) -> str:
    """THE shared derivation of the intra-box dedup / loop-guard key for a
    mesh-originated message (transport-truth arc Phase 4).

    Every register site and every check site MUST call this — the whole
    dedup invariant is that the key is byte-identical across the egress
    paths, and before this helper the ``f"meshtastic:{origin}"`` recipe was
    hand-rolled at 6 call sites in 3 guard variants (review 2026-07-01),
    with the origin normalization already drifting (one site stripped, one
    did not).

    Type discipline (review 2026-07-01, second pass): meshforge_from_id is a
    PEER-CONTROLLED wire field (msgpack preserves types), so a non-str value
    must degrade to "no origin" — never raise into a caller's broad except
    (per-message delivery failure), never mint a repr-keyed id (bytes would
    silently derive ``meshtastic:b'!…'`` and match nothing). Bytes are
    decoded (the one honest non-str shape a peer legitimately produces);
    everything else non-str reads as unidentifiable.

    Normalization: origin stripped; the placeholder sentinels the ingress
    paths mint for an unresolvable origin (UNKNOWN_ORIGIN from the M→R
    uplink and mqtt ingress, 'None' from a raw ``f"...{packet.get('fromId')}"``)
    are treated as NO origin — otherwise every unidentified sender shares one
    key bucket and byte-identical text from two different unknown senders
    could cross-suppress. No origin → '' → never registered, never matched
    (honest_failure_modes #1).
    """
    if isinstance(origin_id, bytes):
        try:
            origin_id = origin_id.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    elif origin_id is not None and not isinstance(origin_id, str):
        return ""
    origin = (origin_id or "").strip()
    if not origin or origin in _NON_ORIGIN_SENTINELS:
        return ""
    return loop_guard_content_id(f"meshtastic:{origin}", content)


def is_bridge_loop(text: str, content_id: str = "", *,
                   registry: Optional["RecentRfTxRegistry"] = None,
                   cid_window_s: float = 0.0) -> bool:
    """M→R loop guard: True if this mesh content must NOT be re-bridged to RNS.

    Combines two independent signals; either one is sufficient to drop:

      1. ``is_already_bridged(text)`` — the tag-based guard (ALWAYS active). A
         leading ``[RNS:]/[MC:]/[Mesh:]`` tag means the content already crossed
         a bridge and is present in RNS, so re-bridging it loops.
      2. ``content_id`` recently delivered onto THIS mesh via a true-origin
         downlink (transport-truth arc Phase 2/3). When a gateway drops the
         ``[RNS:]`` tag to deliver content as its true mesh origin, the tag can
         no longer serve as the loop guard — so the delivered content_id is
         registered in ``registry`` and recognized here on re-RX. Consulted
         ONLY when a ``registry`` + positive ``cid_window_s`` are supplied
         (the caller's Phase-3 flag is on) AND ``content_id`` is non-empty.

    Signal 2 is inert until something registers a delivered content_id, so this
    is a safe no-op vs. today until Phase 3 wires the delivery/registration.

    Failure direction is deliberate: an empty / unidentifiable content_id never
    matches, so unidentifiable content is NEVER suppressed (honest_failure_modes
    #1) — the guard fails toward re-bridging (a cosmetic dup, back to today's
    behavior), never toward dropping legitimate mesh traffic.
    """
    if is_already_bridged(text):
        return True
    if registry is not None and cid_window_s > 0 and content_id:
        if registry.seen_content_id_within(content_id, cid_window_s):
            return True
    return False


def _strip_bridge_tags(text: str) -> str:
    """Remove LEADING bridge tags ([Mesh:..] / [RNS:..] / ...) iteratively.

    Normalization helper for RecentRfTxRegistry: the same logical content
    appears raw on one path (true-origin downlink injects ``msg.content``)
    and tagged on another (``[RNS:xxxx] msg.content`` toradio copy), so tag
    stripping is what lets the two match. Stops at the first non-tag text or
    a malformed tag (no closing bracket).
    """
    out = text.lstrip()
    while out.startswith(BRIDGE_TAG_PREFIXES):
        close = out.find(']')
        if close < 0:
            break
        out = out[close + 1:].lstrip()
    return out


def mqtt_content_dedup_key(data: dict) -> str:
    """Stable dedup key for a meshtasticd MQTT/JSON message that lacks a
    packet ``id``.

    Both MQTT ingress sites — ``MQTTBridgeHandler._handle_json_message`` and
    ``_mesh_bridge_mqtt.MQTTMeshInterface._on_message`` — guarded dedup with
    ``if msg_id and self._is_duplicate(msg_id)``, where ``msg_id`` is
    ``str(data.get('id', ''))``. An id-less packet (some meshtasticd builds /
    malformed publishes omit ``id``) therefore skipped dedup ENTIRELY, so the
    same logical packet delivered twice (overlapping topic subscriptions, a
    retained message, or QoS-1 redelivery) bridged twice (#34 hardening).

    This is the SHARED fallback key both sites use, so the two dedup paths can
    never drift. Keys on the originating node, destination, channel, type and
    a deterministic serialization of the payload, namespaced with a ``c:``
    prefix so it can never collide with a real (numeric) packet-id key in the
    same cache. Returns "" when there is no usable content — the caller then
    skips dedup (the legacy no-id behaviour) rather than collapsing every
    empty message onto one key.
    """
    payload = data.get('payload', {})
    try:
        payload_repr = json.dumps(payload, sort_keys=True,
                                  separators=(',', ':'))
    except (TypeError, ValueError):
        payload_repr = str(payload)
    parts = (
        str(data.get('from', '')),
        str(data.get('to', '')),
        str(data.get('channel', '')),
        str(data.get('type', '')),
        payload_repr,
    )
    if not any(p and p != '{}' for p in parts):
        return ""
    # NO `timestamp` here, deliberately (2026-10-22, oracle-leg finding 1):
    # adding it would let an id-less genuine repeat through, but would also
    # un-collapse one packet uplinked by TWO radios (each stamps its own rx
    # time) — the #34 case this key exists for. How often either happens is
    # unmeasured; the ingress sites now COUNT fallback-key drops
    # (`FallbackDropWitness`, journaled). Decide with that number, not a guess.
    raw = "\x1f".join(parts)
    return "c:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


# The id-less fallback-key drop witness (2026-10-22). A counter inside the
# gateway is unreadable from outside (nothing publishes the stats dict), so
# the reachable witness is the gateway's journal: one INFO line on the first
# drop, then at most one per interval, carrying the per-process count — the
# FIRST drop is always written, so zero-vs-nonzero is exact; totals are a
# lower bound (drops after a window's line, or before a restart, are not).
# Read (the gateway unit is `meshforge-gateway`, NOT `meshforge`):
#   journalctl -u meshforge-gateway --since "<its restart onto this code>" \
#     | grep "fallback key"
# and confirm the same window HAS INFO lines (a WARNING-level box would hide
# the witness): journalctl -u meshforge-gateway --since ... -p info..info | wc -l
FALLBACK_DROP_LOG_INTERVAL_S = 600.0


class FallbackDropWitness:
    """Count + rate-limited INFO line for id-less duplicates dropped by
    ``mqtt_content_dedup_key``. Owns its state and lock; the log line is
    written OUTSIDE the lock (a slow journald must not stall callers).
    Monotonic, so a wall-clock step can neither silence nor flood it."""

    def __init__(self, label: str = ""):
        self.count = 0
        self._label = label
        self._logged_at: Optional[float] = None
        self._lock = threading.Lock()

    def note(self) -> int:
        with self._lock:
            self.count += 1
            n = self.count
            now = time.monotonic()
            log = (self._logged_at is None
                   or now - self._logged_at >= FALLBACK_DROP_LOG_INTERVAL_S)
            if log:
                self._logged_at = now
        if log:
            logger.info("%sMQTT id-less duplicate dropped (fallback key) — "
                        "%d this process", self._label, n)
        return n


# Registry TTL: entries older than this are pruned on every write, so it is
# the HARD ceiling on every window checked against the registry. The window
# helpers below clamp to it — an operator window above the TTL would pass on
# a quiet bench and fail non-deterministically on a busy gateway (any
# interleaving register() prunes the entry mid-window). One constant, every
# consumer derives from it (honest_failure_modes #5).
RF_TX_REGISTRY_MAX_AGE_S = 300.0


class RecentRfTxRegistry:
    """Cross-subsystem "recently SEEN on a radio('s mesh)" registry.

    Two independent, both-by-design paths can put the SAME logical content
    on a gateway's primary radio seconds apart (observed live 2026-06-04):

      A. the local mesh_bridge cross-preset forward (true-origin downlink,
         or tagged toradio fallback), and
      B. a peer gateway's Mesh→RNS relay arriving back at this box's
         rns_bridge and going out as a tagged toradio broadcast.

    Suppressing path B unconditionally loses messages — in the live trace
    ~40% of relayed events arrived ONLY via B (the local radio missed them
    on RF). This registry implements the safe middle: path A registers what
    it actually transmitted; path B suppresses its copy only on a hit, so
    the relay keeps its fallback value while the visible duplicate dies.

    Seen-on-RF extension (2026-06-04, the cross-BOX direction): entries are
    registered on RX as well as TX — content heard on the mesh was put
    there by ANOTHER box's radio (e.g. moc's serial leg TXing onto the ST
    segment that is moc3's primary), which this box's own TX bookkeeping
    can never see. "In the registry" now means "this content is on that
    mesh right now, whoever transmitted it." The suppress-only-on-hit
    fallback property is preserved: if the local radio MISSED the RF copy,
    nothing registered and the relay copy still delivers.

    There is one instance per radio scope: the module singleton (primary)
    plus a secondary-scope instance for mesh_bridge's serial leg — checks
    before injecting INTO a mesh must consult that mesh's registry only.

    Keys are content-normalized (leading bridge tags stripped, whitespace
    collapsed, sha256) so ``[RNS:xx] hello`` matches the raw ``hello`` a
    downlink injected. Thread-safe; entries expire lazily at ``max_age_s``
    and the table is bounded by ``max_entries`` (oldest evicted).
    """

    def __init__(self, max_entries: int = 512,
                 max_age_s: float = RF_TX_REGISTRY_MAX_AGE_S):
        self._max_entries = max_entries
        self._max_age_s = max_age_s
        self._entries: Dict[str, float] = {}   # key -> time.monotonic()
        self._lock = threading.Lock()

    @staticmethod
    def _key(text: str) -> Optional[str]:
        normalized = " ".join(_strip_bridge_tags(text or "").split())
        if not normalized:
            return None
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._max_age_s
        stale = [k for k, ts in self._entries.items() if ts < cutoff]
        for k in stale:
            del self._entries[k]
        while len(self._entries) > self._max_entries:
            oldest = min(self._entries, key=self._entries.get)
            del self._entries[oldest]

    def register(self, text: str) -> None:
        """Record that ``text`` was just transmitted on the radio."""
        key = self._key(text)
        if key is None:
            return
        now = time.monotonic()
        with self._lock:
            self._entries[key] = now
            self._prune_locked(now)

    def seen_within(self, text: str, window_s: float) -> bool:
        """True if equivalent content was registered in the last window_s."""
        key = self._key(text)
        if key is None:
            return False
        now = time.monotonic()
        with self._lock:
            ts = self._entries.get(key)
            return ts is not None and (now - ts) <= window_s

    # ── content_id-keyed claim (transport-truth arc Phase 1) ──────────
    #
    # The text-hash seen_within above matches on normalized CONTENT, and is
    # populated at RX (heard-on-RF) and TX — which makes it timing-sensitive:
    # a second egress path can check BEFORE the first registers and both
    # deliver. The content_id claim is the deterministic, race-free upgrade:
    # both intra-box egress paths carry/compute the SAME content_id, and
    # claim_content_id is an atomic check-and-set, so EXACTLY ONE wins the
    # segment. Keyed separately ("cid\\x00" namespace) so a content_id string
    # can never collide with a text body. Empty content_id is unidentifiable
    # and is NEVER suppressed (honest_failure_modes #1).

    @staticmethod
    def _cid_key(content_id: str) -> Optional[str]:
        cid = (content_id or "").strip()
        return ("cid\x00" + cid) if cid else None

    def register_content_id(self, content_id: str) -> None:
        """Record that ``content_id`` was just transmitted on this radio."""
        key = self._cid_key(content_id)
        if key is None:
            return
        now = time.monotonic()
        with self._lock:
            self._entries[key] = now
            self._prune_locked(now)

    def seen_content_id_within(self, content_id: str, window_s: float) -> bool:
        """True if ``content_id`` was registered on this radio in window_s."""
        key = self._cid_key(content_id)
        if key is None:
            return False
        now = time.monotonic()
        with self._lock:
            ts = self._entries.get(key)
            return ts is not None and (now - ts) <= window_s

    # ── hand-off marker (2026-09-30) ──────────────────────────────────
    #
    # The M→R legs register a broadcast's content_id BEFORE the oracle check,
    # so a query the oracle then consumes is claimed but never sent to RNS.
    # This marker is set only once the message is actually proceeding to RNS,
    # so mesh_bridge's hand-off witness can tell a real hand-off (expect the
    # peer's copy on the other preset) from a cid-only drop that went nowhere.
    # Own namespace: it never feeds a suppression decision.

    @staticmethod
    def _handoff_key(content_id: str) -> Optional[str]:
        cid = (content_id or "").strip()
        return ("handoff\x00" + cid) if cid else None

    def register_handoff(self, content_id: str) -> None:
        """Record that this content is being handed to the RNS path."""
        key = self._handoff_key(content_id)
        if key is None:
            return
        now = time.monotonic()
        with self._lock:
            self._entries[key] = now
            self._prune_locked(now)

    def seen_handoff_within(self, content_id: str, window_s: float) -> bool:
        """True if ``content_id`` was handed to the RNS path in window_s."""
        age = self.handoff_age(content_id)
        return age is not None and age <= window_s

    def handoff_age(self, content_id: str) -> Optional[float]:
        """Seconds since ``content_id`` was handed to the RNS path, or None."""
        key = self._handoff_key(content_id)
        if key is None:
            return None
        now = time.monotonic()
        with self._lock:
            ts = self._entries.get(key)
            return None if ts is None else now - ts

    def seen_namespace_within(self, text: str, content_id: str,
                              window_s: float) -> str:
        """The Phase-4 two-namespace egress gate, in one shared place.

        Returns which namespace has a live entry — ``'text'``, ``'cid'``, or
        ``''`` (no hit; deliver). Checked text-first so a ``'cid'`` result
        means the ONLY evidence for suppression is a content_id registration
        (e.g. a true-origin downlink whose "delivered" is broker-publish-only)
        — callers use that to bump a cid-only witness stat, since a wrong
        cid-only suppression is message loss, not a cosmetic dup. Shared by
        both egress paths so the gate can never drift one-sided (the
        ordering-dependent blind spot Phase 4 closed).
        """
        if self.seen_within(text, window_s):
            return 'text'
        if self.seen_content_id_within(content_id, window_s):
            return 'cid'
        return ''

    def claim_content_id(self, content_id: str, window_s: float) -> bool:
        """Atomically claim ``content_id`` for this radio segment.

        Returns True if NEWLY claimed (this caller owns the content_id for the
        window and should transmit) — also True for an empty content_id, since
        unidentifiable content must never be suppressed. Returns False if
        another caller already claimed it within ``window_s`` (this caller must
        SUPPRESS its copy). Check-and-set is one critical section, so two
        egress paths racing the same logical message can never both win:
        exactly one transmits, the other suppresses. In-process => no
        distributed race (the dup is intra-box).
        """
        key = self._cid_key(content_id)
        if key is None:
            return True   # unidentifiable -> never suppress
        now = time.monotonic()
        with self._lock:
            ts = self._entries.get(key)
            if ts is not None and (now - ts) <= window_s:
                return False  # already claimed within window -> suppress
            self._entries[key] = now
            self._prune_locked(now)
            return True


def dual_path_dedup_enabled(config: Any) -> bool:
    """Strict read of rns.dual_path_dedup_enabled.

    The CONFIG default is True since Phase 4 (RNSConfig, 2026-07-01); the
    getattr fallback below is False only for config objects that lack the
    attribute entirely (MagicMock shims, foreign objects) — those read OFF.

    Shared by the dispatch-time re-check in the handlers' queue_send
    (2026-06-04: the enqueue-side check in _rns_bridge_xform races
    mesh_bridge's RF-TX registration by ~250ms on LAN-fast RNS relays;
    by dispatch time — ≥min_spacing_s later — the registry is settled).
    Same ``is True`` discipline as the bridge-side helpers: MagicMock
    test configs and malformed values (strings, ints) read as OFF.
    """
    rns_cfg = getattr(config, 'rns', None)
    return getattr(rns_cfg, 'dual_path_dedup_enabled', False) is True


# Once-per-key latch for window-bounding warnings: these helpers sit on the
# per-message hot path, so the witness must not spam — but a silently
# adjusted config value with NO witness is the honest_failure_modes #9
# pattern the bound exists to prevent (review 2026-07-01, second pass).
_window_warned: set = set()


def _bounded_window(window: float, default: float, key: str) -> float:
    """Bound a configured registry window to sane + TTL-covered values.

    - non-finite (NaN — passes float() coercion and poisons min()/every
      registry comparison as always-False, i.e. dedup silently OFF) or
      negative → the default, with a once-per-key WARNING.
    - above RF_TX_REGISTRY_MAX_AGE_S (the registry prunes past its TTL on
      every write, so a longer window works only on an idle registry and
      fails non-deterministically on a busy one) → the TTL, with a
      once-per-key WARNING naming configured vs effective.
    """
    if not math.isfinite(window) or window < 0:
        if key not in _window_warned:
            _window_warned.add(key)
            logger.warning(
                "%s: configured window %r is not a sane duration — using "
                "the default %.0fs (dedup would otherwise be silently "
                "disabled or nonsensical)", key, window, default)
        return default
    if window > RF_TX_REGISTRY_MAX_AGE_S:
        if key not in _window_warned:
            _window_warned.add(key)
            logger.warning(
                "%s: configured window %.0fs exceeds the RF-TX registry "
                "TTL — effective window is %.0fs (entries older than the "
                "TTL are pruned on every write; raise "
                "RF_TX_REGISTRY_MAX_AGE_S deliberately, not the config, "
                "if longer coverage is ever needed)",
                key, window, RF_TX_REGISTRY_MAX_AGE_S)
        return RF_TX_REGISTRY_MAX_AGE_S
    return window


def dual_path_dedup_window_s(config: Any) -> float:
    """rns.dual_path_dedup_window_sec with a safe 60s default.

    Bounded by _bounded_window (TTL clamp + NaN/negative guard, each with a
    once-per-key warning witness — review 2026-07-01).
    """
    rns_cfg = getattr(config, 'rns', None)
    try:
        window = float(getattr(rns_cfg, 'dual_path_dedup_window_sec', 60))
    except (TypeError, ValueError):
        return 60.0
    return _bounded_window(window, 60.0, 'dual_path_dedup_window_sec')


def true_origin_downlink_enabled(config: Any) -> bool:
    """Strict read of rns.true_origin_downlink_enabled (default False).

    Transport-truth arc (2026-06-30). Gates the content_id loop guard at the
    M→R ingress (Phase 2) AND the true-origin downlink delivery (Phase 3) —
    the two are coupled, so ONE flag governs both. Same ``is True`` discipline
    as the dual_path/reply-routing gates: MagicMock test configs and malformed
    gateway.json values read as OFF, keeping the legacy [RNS:label] behavior
    everywhere the flag wasn't explicitly enabled.
    """
    rns_cfg = getattr(config, 'rns', None)
    return getattr(rns_cfg, 'true_origin_downlink_enabled', False) is True


def true_origin_loop_guard_window_s(config: Any) -> float:
    """rns.true_origin_loop_guard_window_sec with a safe 120s default.

    Bounded by _bounded_window — same TTL clamp + NaN/negative guard (with
    warning witness) as dual_path_dedup_window_s.
    """
    rns_cfg = getattr(config, 'rns', None)
    try:
        window = float(getattr(rns_cfg, 'true_origin_loop_guard_window_sec', 120))
    except (TypeError, ValueError):
        return 120.0
    return _bounded_window(window, 120.0, 'true_origin_loop_guard_window_sec')


# Process-wide instance — the composable bridges (mesh_bridge + rns_bridge)
# are built independently by bridge_cli with no shared object, so the
# registry is a module singleton both sides resolve at use time via
# get_rf_tx_registry() (tests monkeypatch the module global).
_rf_tx_registry = RecentRfTxRegistry()


def get_rf_tx_registry() -> RecentRfTxRegistry:
    """The process-wide seen-on-RF registry for the PRIMARY radio's mesh."""
    return _rf_tx_registry


# Secondary-radio scope (mesh_bridge's serial leg). Kept as a separate
# module global rather than a dict-of-scopes so existing tests that
# monkeypatch _rf_tx_registry keep working unchanged.
_rf_secondary_registry = RecentRfTxRegistry()


def get_secondary_rf_registry() -> RecentRfTxRegistry:
    """The process-wide seen-on-RF registry for the SECONDARY radio's mesh.

    Content-keying is per-mesh: a forward INTO the secondary mesh must
    check only what is on the SECONDARY mesh — consulting the primary
    registry there would suppress every primary→secondary forward of
    content just heard on primary (i.e. break bridging entirely).
    """
    return _rf_secondary_registry


def mesh_text_budget(destination) -> int:
    """The single-packet text budget for a Meshtastic send to ``destination``
    (bridge matrix F17): a broadcast gets the broadcast budget, a DM the
    smaller PKI-DM budget. Broadcast is decided by the ONE rule
    (``canonical_message.packet_is_broadcast``); None / '' = broadcast."""
    return (MAX_MESHTASTIC_MSG_LENGTH if _is_broadcast_dest(destination)
            else MAX_MESHTASTIC_DM_MSG_LENGTH)


def _is_broadcast_dest(destination) -> bool:
    from .canonical_message import packet_is_broadcast
    if destination is None or destination == '':
        return True
    pkt = {'to': destination} if isinstance(destination, int) \
        else {'toId': str(destination)}
    return packet_is_broadcast(pkt)


def mesh_onair_limit(destination) -> int:
    """The most text bytes the RADIO accepts in one packet to ``destination``
    — the refusal line (bridge matrix F18), not a chunking target (use
    ``mesh_text_budget`` to chunk)."""
    return (MESHTASTIC_ONAIR_MAX_BROADCAST if _is_broadcast_dest(destination)
            else MESHTASTIC_ONAIR_MAX_DM)


def chunk_for_mesh(message: str,
                   max_bytes: int = MAX_MESHTASTIC_MSG_LENGTH,
                   prefix: str = "") -> List[str]:
    """Split text into UTF-8-byte-bounded chunks for Meshtastic TX.

    Meshtastic's on-air text payload is capped (``DATA_PAYLOAD_LEN`` = 233
    bytes; less on air once headers are counted — see canonical_message);
    meshtasticd fails to decode a larger toradio payload and DROPS it. Multi-line
    bridge output relayed RNS→Mesh (e.g. the bot's ``leaderboard`` / ``wx``
    replies) used to be cut to one packet by ``_truncate_if_needed``,
    dropping every line past the cap. This chunker splits such content
    into multiple packets instead, each guaranteed ≤ ``max_bytes`` UTF-8
    bytes, so no content is lost.

    Boundaries, in preference order: newline (keeps whole lines together —
    how the leaderboard reads), then word, then — only for a single word
    longer than the budget — a hard UTF-8-safe character split.

    When ``prefix`` is given (e.g. ``"[RNS:xxxx] "``), EVERY chunk carries
    it and the split budget reserves its bytes. Tagging only chunk 0 (the
    original "byte-efficient" shape) was disproven live 2026-06-04: untagged
    tail chunks bypassed ``is_already_bridged`` on every gateway — a
    dual-radio box re-bridged a peer's relayed tail chunks back onto its
    primary RF, and tag-adding legs overflowed the byte cap on max-size
    tails ("Data payload too big"). The bridge tag is the echo-loop
    invariant; it must ride every packet, not just the first.

    Returns at least one chunk for non-empty input; never returns empty
    strings; never exceeds ``max_bytes`` for any chunk (prefix included).
    A message that already fits is returned as a single-element list.
    """
    if not message:
        return []

    def blen(s: str) -> int:
        return len(s.encode('utf-8'))

    budget = max_bytes
    if prefix:
        budget = max_bytes - blen(prefix)
        if budget < 16:
            # Absurd prefix (never the bridge tags, ~11-17 bytes) — refuse
            # to produce unusable slivers; fall back to untagged chunking.
            logger.warning(
                "chunk_for_mesh: prefix %r leaves <16 bytes of budget — "
                "chunking untagged", prefix[:32])
            prefix = ""
            budget = max_bytes

    if blen(prefix) + blen(message) <= max_bytes:
        return [prefix + message]

    def char_split(token: str) -> List[str]:
        # Separator-less token longer than the budget: cut on character
        # (codepoint) boundaries so we never split a multi-byte emoji.
        out: List[str] = []
        cur = ""
        for ch in token:
            if cur and blen(cur) + blen(ch) > budget:
                out.append(cur)
                cur = ch
            else:
                cur += ch
        if cur:
            out.append(cur)
        return out

    def pack(atoms: List[str], sep: str) -> List[str]:
        out: List[str] = []
        cur = ""
        for atom in atoms:
            add = blen(atom) + (blen(sep) if cur else 0)
            if cur and blen(cur) + add > budget:
                out.append(cur)
                cur = ""
            if not cur:
                if blen(atom) <= budget:
                    cur = atom
                else:
                    # Atom itself exceeds the budget — split finer: by
                    # word if it has spaces, else by character.
                    finer = pack(atom.split(' '), ' ') if ' ' in atom \
                        else char_split(atom)
                    if finer:
                        out.extend(finer[:-1])
                        cur = finer[-1]
            else:
                cur = cur + sep + atom
        if cur:
            out.append(cur)
        return out

    chunks = pack(message.split('\n'), '\n')
    if prefix:
        return [prefix + c for c in chunks]
    return chunks


class BaseMessageHandler(ABC):
    """Abstract base for network message handlers."""

    def __init__(
        self,
        config: 'GatewayConfig',
        node_tracker: 'UnifiedNodeTracker',
        health: 'BridgeHealthMonitor',
        stop_event: threading.Event,
        stats: Dict[str, Any],
        stats_lock: threading.Lock,
        message_queue,
        message_callback: Optional[Callable] = None,
        status_callback: Optional[Callable] = None,
        should_bridge: Optional[Callable] = None,
    ):
        self.config = config
        self.node_tracker = node_tracker
        self.health = health
        self._stop_event = stop_event
        self.stats = stats
        self._stats_lock = stats_lock
        self._message_queue = message_queue
        self._message_callback = message_callback
        self._status_callback = status_callback
        self._should_bridge = should_bridge
        self._connected = False

    @property
    def is_connected(self) -> bool:
        """Check if handler is connected."""
        return self._connected

    @abstractmethod
    def run_loop(self) -> None:
        """Main loop — blocks until stop_event is set."""
        ...

    @abstractmethod
    def connect(self) -> bool:
        """Establish connection. Returns True on success."""
        ...

    @abstractmethod
    def disconnect(self) -> None:
        """Disconnect and clean up resources."""
        ...

    @abstractmethod
    def send_text(self, message: str, destination: Optional[str] = None,
                  channel: int = 0) -> bool:
        """Send a text message. Returns True on success."""
        ...

    @abstractmethod
    def queue_send(self, payload: Dict) -> bool:
        """Send from persistent queue. Returns True on success."""
        ...

    @abstractmethod
    def test_connection(self) -> bool:
        """Test if the underlying transport is reachable."""
        ...

    def _notify_status(self, status: str) -> None:
        """Notify status callback."""
        if self._status_callback:
            try:
                self._status_callback(status)
            except Exception as e:
                logger.error(f"Status callback error: {e}")

    def _truncate_if_needed(self, message: str,
                            max_length: Optional[int] = None, *,
                            destination=None) -> str:
        """Last-resort byte-limit guard for a SINGLE Meshtastic packet.

        Callers that may handle multi-line/long content (e.g. the RNS→Mesh
        bridge) must pre-split with ``chunk_for_mesh`` so this never fires —
        truncation drops data. If it does fire, that is a bug (a long send
        that bypassed chunking), so it logs at ERROR, not WARNING.
        """
        if max_length is None:   # a DM's budget is smaller (F17)
            max_length = mesh_text_budget(destination)
        msg_bytes = message.encode('utf-8')
        if len(msg_bytes) > max_length:
            logger.error(
                f"Message exceeds limit ({len(msg_bytes)} > {max_length} "
                f"bytes) and was NOT chunked — TRUNCATING (data lost). "
                f"This is a bug: the sender should use chunk_for_mesh()."
            )
            truncated = msg_bytes[:max_length - 3]
            return truncated.decode('utf-8', errors='ignore') + '...'
        return message
