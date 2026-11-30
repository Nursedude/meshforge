"""BIC-2 DM slice 1, piece 3: the per-box ``/e/`` ack witness (fork A).

Design: ``.claude/plans/bic2_dm_delivery_design_2026_11_25.md`` Q1/Q5/Q7/Q8.

The map's local MQTT subscriber hands EVERY ``msh/2/e/<channel>/<gw>``
envelope here. The witness keeps, in a bounded in-memory ring, ids only:

* each ROUTING_APP reply (``from``, ``request_id``, error name) that
  decrypts with the DEFAULT key -- acks ride the channel the destination
  answers on, so every channel counts (measured 11-25: LongFast and the regional primary);
* how many copies of each NON-broadcast packet id rode ``/e/`` (header only,
  plaintext) -- our radio's retransmissions of a DM = "sent N×";
* which channel names it has seen, and when (Q19: the witness line names
  what it covers from the broker, never from the radio);
* per channel, whether the default key was TRIED there and what it proved
  (three-state, measured on a fleet box 11-28: a broadcast-only channel the key
  opened read "key not held" because broadcasts were never tried, hfm #2).
  A broadcast is tried ONLY for this bookkeeping: never kept, never a reply.

Never text, never a position, never a key. PKI envelopes are skipped and
COUNTED, never an error (Q5). A broadcast envelope is counted, never
decrypted. No own-node id is inferred here: a DM to our own radio is
judged from the DM's own uplinked header (``tx_from``) or from the id an
existing connection read (``utils.own_radio``) -- never from an ack (r4 #1).

Thread-safe: the MQTT thread writes, the HTTP thread reads ``snapshot()``.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, OrderedDict, deque
from typing import Any, Dict, List, Optional, Tuple

from utils.dm_delivery import ACK_RING_S, RoutingReply, Witness
from utils.meshtastic_se_crypto import NO_KEY_OPENED
from utils.safe_import import safe_import

_mqtt_pb2, _HAS_MQTT_PB = safe_import("meshtastic.protobuf.mqtt_pb2")
_portnums_pb2, _HAS_PORTNUMS = safe_import("meshtastic.protobuf.portnums_pb2")


def _portnum_table() -> Optional[frozenset]:
    """The pinned PortNum values, built ONCE (r1: was rebuilt per broadcast
    under the lock). None = the table is unavailable -- counted, never
    read as "proves nothing" in silence (hfm #9)."""
    if not _HAS_PORTNUMS:
        return None
    try:
        return frozenset(int(v) for v in _portnums_pb2.PortNum.values())
    except Exception:
        return None


_KNOWN_PORTNUMS = _portnum_table()

#: the topic/channel_id the firmware uplinks every PKI DM on (MQTT.cpp
#: onSend: ``mp_encrypted.pki_encrypted || mp_decoded.pki_encrypted``)
PKI_CHANNEL = "PKI"
BROADCAST = 0xFFFFFFFF
#: Ring bounds. ~13 log lines/min on a busy box; routing replies are a small
#: fraction. 24 h / 4000 is headroom, not a measurement.
RING_WINDOW_S = ACK_RING_S
RING_CAP = 4000
TX_CAP = 4000
#: Distinct broadcasts that must open with a KNOWN portnum before broadcasts
#: alone prove a channel's key. A wrong key yields a plausible known-portnum
#: decrypt ~5e-5 of the time on a 12-byte packet (r5 + r6 reviewers, measured
#: 2026-11-28/29; the 5e-6 first written here was 10x low), and on the order of
#: 2e-5 at 20 B (2.7e-5 r5, 1.8e-5 r6 -- not reproduced, sampling noise); one
#: false open must never read "visible" (a directed open still proves alone).
BCAST_PROOF_N = 2
#: A broadcast is key-tested at most once per channel per this many seconds
#: (r1: a broker bridging the public server carries thousands a minute; the
#: state needs a sample, not every packet). Skips are counted.
KEY_TEST_EVERY_S = 5.0
#: Per-channel RECORDS are bounded: the least recently seen channel is
#: dropped WHOLE past this, and the drop is counted (r2 #1: separately capped
#: maps could lose a proof and keep a failure -> a false "key not held").
CHANNEL_CAP = 256
#: How long a channel's key evidence counts. ``inbox_api.DM_CHANNELS_RECENT_S``
#: is test-pinned equal (hfm #5). A record born within this long after an
#: eviction may have lost evidence for its name: it is never "key not held".
KEY_EVIDENCE_WINDOW_S = 30 * 60


class _Chan:
    """Everything the witness knows about ONE channel name -- one record,
    so its proofs and its failures can never be evicted apart (r2 #1)."""
    __slots__ = ("seen", "decrypted", "opened", "failed", "tested_at",
                 "bcast_opens", "history_lost_until", "unjudged",
                 "key_ident", "key_state")

    def __init__(self, t: float, history_lost_until: Optional[float]) -> None:
        self.seen = t
        self.decrypted: Optional[float] = None   # a directed packet opened
        self.opened: Optional[float] = None      # any open that counts
        self.failed: Optional[float] = None      # the key TRIED and failed
        #: r4 #1: opened, but not judgeable (unknown portnum, no table, pid 0)
        #: -- never a proof, and never lets a failure read "key not held"
        self.unjudged: Optional[float] = None
        self.tested_at: Optional[float] = None   # broadcast sampling clock
        #: packet id -> time of broadcasts opened with a known portnum
        self.bcast_opens: "OrderedDict[int, float]" = OrderedDict()
        self.history_lost_until = history_lost_until
        #: step 2: WHAT was tried here (``own_channel_keys.keys_for`` ident
        #: + state). Evidence is about one key: a new ident drops it.
        self.key_ident: Optional[tuple] = None
        self.key_state: Optional[str] = None

    def drop_key_evidence(self) -> None:
        """What another key proved or refuted says nothing about this one.
        ``seen``, the sampling clock and ``history_lost_until`` stay."""
        self.decrypted = self.opened = self.failed = self.unjudged = None
        self.bcast_opens.clear()
#: Counters, closed vocabulary (hfm #7) -- observe before alarm (Q8).
COUNTERS = ("envelopes", "broadcast", "pki_skipped", "unparseable",
            "decrypt_failed", "decrypted", "routing", "routing_unparseable",
            "other_gateway_copy", "tx_from_conflict", "reply_evicted", "decode_error",
            "broadcast_opened", "broadcast_unopened", "broadcast_sampled_out",
            "key_untried", "portnum_check_error", "channel_evicted",
            "opened_unjudged", "key_changed", "dm_reach_error")


class AckWitness:
    def __init__(self, *, now: Optional[float] = None,
                 mono_from_now: bool = False) -> None:
        self._lock = threading.Lock()
        #: key evidence is MONOTONIC (r3 seam). Production reads
        #: ``time.monotonic()`` whatever wall ``now`` a caller passes
        #: (``inbox_api`` passes ``time.time()``). TEST SEAM ONLY: True makes
        #: a given ``now`` the monotonic reading too (one synthetic clock).
        self._mono_from_now = mono_from_now
        self._since: Optional[float] = None
        self._why = "the MQTT ack witness has not started"
        self._replies: deque = deque()          # bounded by hand: evictions are counted
        #: request ids in the ring -> count: a header guarding a reply is kept
        self._reply_ids: Counter = Counter()
        #: newest reply the ring DROPPED for room (r4 #3), None = none lost
        self._lost_until: Optional[float] = None
        self._tx: "OrderedDict[int, int]" = OrderedDict()
        #: packet id -> its OWN ``from``, from the sender's own uplink (r3 #1:
        #: a DM to our own radio is decided from the DM, never from an ack).
        #: First writer wins (r4 #1: a same-id envelope never overwrites it),
        #: and it outlives ``_tx`` while a reply for it is in the ring.
        self._tx_from: Dict[int, int] = {}
        #: ids whose header came only from another gateway's copy: bounds
        #: ``_tx_from`` the way ``_tx`` bounds own uplinks (r5 #9)
        self._tx_order: deque = deque()
        self._tx_order_ids: set = set()
        #: channel name -> its ONE record, least recently seen first (r2 #1).
        #: "seen" is presence, not function (r2 #4 of slice 1); an open beside
        #: a failure is mixed evidence, never "key not held" (r1 #1).
        self._chans: "OrderedDict[str, _Chan]" = OrderedDict()
        #: when a record was last dropped for room (None = never)
        self._last_evicted: Optional[float] = None
        self._counts = {k: 0 for k in COUNTERS}

    # -- lifecycle (called by the subscriber) --------------------------------

    def started(self, now: Optional[float] = None) -> None:
        """The subscription is live. Resets nothing already seen here; a NEW
        epoch (after a stop, or the first start) resets ``dm_reach`` (slice 2)."""
        with self._lock:
            new_epoch = self._since is None
            if new_epoch:
                self._since = time.time() if now is None else now
            self._why = ""
            base = self._counts["envelopes"]
        if new_epoch:
            # inbox slice 2: DM-reach coverage is this epoch's, like ours
            # (Fable r1 #4 -- a gap is never folded into a "since" count)
            try:
                from utils import dm_reach
                dm_reach.get_reach().reset(base_envelopes=base)
            except Exception:
                self._bump("dm_reach_error")

    def stopped(self, why: str) -> None:
        """The subscription dropped: the witness is blind from now on. Its
        coverage restarts at the next ``started`` (a gap is never vouched)."""
        with self._lock:
            self._since = None
            self._why = why or "the MQTT ack witness stopped"

    def note_reach_fault(self) -> None:
        """A fault recording DMs anywhere in this process (the JSON leg too,
        Fable r4 I3): ONE counter, the one the inbox line reads."""
        self._bump("dm_reach_error")

    # -- the MQTT thread -----------------------------------------------------

    def observe(self, topic: str, payload: bytes, *,
                now: Optional[float] = None, mono: Optional[float] = None) -> None:
        """One ``/e/`` envelope. Never raises.

        ``t`` (wall) stamps the ack ring as before; ``m`` (monotonic) stamps
        every per-channel KEY fact (r3: a wall step either way moved key
        evidence -- the seam, hfm #6). ``now``/``mono`` are test seams; with
        ``mono_from_now`` the two are one synthetic clock."""
        t = time.time() if now is None else now
        m = self._m(now, mono)
        with self._lock:
            self._counts["envelopes"] += 1
        if not _HAS_MQTT_PB:
            self._bump("unparseable")
            return
        try:
            se = _mqtt_pb2.ServiceEnvelope()
            se.ParseFromString(payload)
            pkt = se.packet
            to, pid, frm = int(pkt.to), int(pkt.id), int(getattr(pkt, "from"))
            channel = str(se.channel_id)[:32]
            # The RECEIVER's own uplink of a PKI DM carries pki_encrypted
            # FALSE (measured live 2026-11-30 08:05/08:08 on two fleet boxes;
            # firmware copies the packet before decoding sets the flag --
            # Fable r4 I1): the PKI topic is the fact, the flag is not.
            # Residual (Fable r5 #3): a user channel literally NAMED "PKI" is
            # read as PKI here -- the firmware conflates that name too
            # (MQTT.cpp downlink); its acks/key tests are not judged here.
            pki = bool(getattr(pkt, "pki_encrypted", False)) or channel == PKI_CHANNEL
            decoded = pkt.WhichOneof("payload_variant") == "decoded"
            gateway = str(se.gateway_id)
        except Exception:
            self._bump("unparseable")
            return
        with self._lock:
            if channel:
                self._chan(channel, m).seen = m
            if to == BROADCAST:
                self._counts["broadcast"] += 1
        if to == BROADCAST:
            if not pki:
                self._key_test_broadcast(payload, channel, pid, m)
            return
        if pki:
            # inbox slice 2: a DM's ids (never its bytes) -- whether a DM to
            # this radio can appear here is judged at read time. A DECODED
            # envelope is the radio's MQTT encryption off: plain on the
            # broker, never "sealed" (r4 I2)
            try:
                from utils import dm_reach
                note = dm_reach.get_reach().note_plain if decoded \
                    else dm_reach.get_reach().note_sealed
                note(pid, frm, to, gateway, mono=m)
            except Exception:
                self._bump("dm_reach_error")
        with self._lock:
            # "sent N×" counts only the SENDER's own uplink of its packet
            # (gateway == from, compared as NUMBERS -- r4 #8). A bridged/other
            # gateway's copy is the same transmission heard elsewhere -- r1 F6.
            own_uplink = bool(pid) and _gateway_num(gateway) == frm
            if pid:
                # The DM's own ``from`` rides every copy in plaintext, so ANY
                # gateway's copy is its header (r5 #9); first writer wins.
                first = self._tx_from.setdefault(pid, frm)
                if first != frm:
                    self._counts["tx_from_conflict"] += 1
            if own_uplink:
                self._tx[pid] = self._tx.pop(pid, 0) + 1
                while len(self._tx) > TX_CAP:
                    old, _ = self._tx.popitem(last=False)
                    # r7 #7: kept while its id is still tracked anywhere
                    if not self._reply_ids.get(old) and old not in self._tx_order_ids:
                        self._tx_from.pop(old, None)
            elif pid:
                self._counts["other_gateway_copy"] += 1
                # one slot per id, not per copy (r6 #7)
                if pid not in self._tx and pid not in self._tx_order_ids:
                    self._tx_order.append(pid)
                    self._tx_order_ids.add(pid)
                    while len(self._tx_order) > TX_CAP:
                        old = self._tx_order.popleft()
                        self._tx_order_ids.discard(old)
                        if old not in self._tx and not self._reply_ids.get(old):
                            self._tx_from.pop(old, None)
            if pki:
                self._counts["pki_skipped"] += 1
                return
        try:
            dp, why = self._try_keys(payload, channel, m)
        except Exception:
            # a library fault, never "key not held" (r4 #4)
            self._bump("decode_error")
            return
        if dp is None:
            with self._lock:
                if why == NO_KEY_OPENED:
                    self._counts["decrypt_failed"] += 1
                    if channel:
                        self._chan(channel, m).failed = m
                else:
                    # r1: nothing was tried -- says nothing about the key
                    self._counts["key_untried"] += 1
            return
        # r3 #3: one directed open proves the key only with a KNOWN portnum
        # (a wrong key "opens" noise ~1.7e-4 at 12 B, ~5e-5 of it with a
        # known portnum -- r5 measured); the ack path below
        # is unchanged either way
        known = _known_portnum(dp.portnum)
        with self._lock:
            self._counts["decrypted"] += 1
            if known is None:
                self._counts["portnum_check_error"] += 1
            if known:
                if channel:
                    c = self._chan(channel, m)
                    c.decrypted = c.opened = m
            else:
                # r4 #1: opened but unjudged -- not a proof, not nothing
                self._counts["opened_unjudged"] += 1
                if channel:
                    self._chan(channel, m).unjudged = m
        if not dp.is_routing or not dp.request_id:
            return
        err = dp.routing_error_name()
        if err is None:
            # Never a reply: "UNPARSEABLE" read as a NAK -> a kept "failed"
            # from a degraded parse (hfm #1, r1 F4). Counted, so a probe sees it.
            self._bump("routing_unparseable")
            return
        rid = int(dp.request_id)
        with self._lock:
            self._counts["routing"] += 1
            if len(self._replies) >= RING_CAP:
                old = self._replies.popleft()
                # r5 #6: a reply already past the 24 h window was not LOST;
                # r5 #5: a future-stamped one never moves the horizon past now
                if old.t >= t - RING_WINDOW_S:
                    self._counts["reply_evicted"] += 1
                    lost = min(old.t, t)
                    self._lost_until = lost if self._lost_until is None else max(
                        self._lost_until, lost)
                self._reply_ids[old.request_id] -= 1
                if self._reply_ids[old.request_id] <= 0:
                    del self._reply_ids[old.request_id]
                    # the reply being added may guard the same header
                    # r6 #8: kept while its id is still tracked anywhere
                    if (old.request_id not in self._tx and old.request_id != rid
                            and old.request_id not in self._tx_order_ids):
                        self._tx_from.pop(old.request_id, None)
            self._replies.append(RoutingReply(t, int(dp.from_node), rid, err))
            self._reply_ids[rid] += 1

    def _key_test_broadcast(self, payload: bytes, channel: str, pid: int,
                            t: float) -> None:
        # ``t`` here is the MONOTONIC reading (key evidence never uses wall)
        """Try the default key on a broadcast for the channel's key state
        only. Keeps ids and times, never content; never a reply. Sampled
        per channel; the decrypt runs OUTSIDE the lock."""
        if not channel:
            return                           # nothing to learn about
        with self._lock:
            c = self._chan(channel, t)
            last = c.tested_at
            if last is not None and 0 <= t - last < KEY_TEST_EVERY_S:
                self._counts["broadcast_sampled_out"] += 1
                return
            c.tested_at = t
        try:
            dp, why = self._try_keys(payload, channel, t)
        except Exception:
            self._bump("decode_error")      # a library fault, never "key not held"
            return
        known = _known_portnum(dp.portnum) if dp is not None else None
        with self._lock:
            if dp is None:
                if why == NO_KEY_OPENED:
                    self._counts["broadcast_unopened"] += 1
                    self._chan(channel, t).failed = t
                else:
                    self._counts["key_untried"] += 1
                return
            self._counts["broadcast_opened"] += 1
            if known is None:
                self._counts["portnum_check_error"] += 1
            c = self._chan(channel, t)
            if not known or not pid:
                # r4 #2: opened, but proves nothing -- unjudged, counted
                self._counts["opened_unjudged"] += 1
                c.unjudged = t
                return
            c.opened = t
            c.bcast_opens.pop(pid, None)
            c.bcast_opens[pid] = t
            while len(c.bcast_opens) > BCAST_PROOF_N:
                c.bcast_opens.popitem(last=False)

    def _chan(self, channel: str, t: float) -> "_Chan":
        """This channel's ONE record, created on first sight and marked most
        recently seen. Past ``CHANNEL_CAP`` the least recently seen record is
        dropped WHOLE and counted. A record born within the evidence window
        after a drop may have lost evidence for its name (``history_lost``).
        Caller holds the lock."""
        c = self._chans.get(channel)
        if c is not None:
            self._chans.move_to_end(channel)
            return c
        e = self._last_evicted
        # monotonic, so t >= e in production; a negative delta (a test clock)
        # counts as lost too -- conservative, never "key not held"
        lost = (t + KEY_EVIDENCE_WINDOW_S
                if e is not None and t - e <= KEY_EVIDENCE_WINDOW_S else None)
        c = self._chans[channel] = _Chan(t, lost)
        while len(self._chans) > CHANNEL_CAP:
            self._chans.popitem(last=False)
            self._counts["channel_evicted"] += 1
            self._last_evicted = t
        return c

    def _try_keys(self, payload: bytes, channel: str, m: float):
        """(packet or None, why) under THIS radio's key for ``channel`` when
        it holds one (and only that key), else the default key (step 2).
        A change in what is tried drops the channel's key evidence first.
        Keys pass to the decoder only; they never enter a record."""
        state, keys, ident = _own_keys_for(channel, m)
        if channel:
            with self._lock:
                c = self._chan(channel, m)
                if c.key_ident != ident:
                    if c.key_ident is not None:
                        c.drop_key_evidence()
                        self._counts["key_changed"] += 1
                    c.key_ident = ident
                c.key_state = state
        return _decode(payload, _key_list(state, keys))

    def _m(self, now: Optional[float], mono: Optional[float]) -> float:
        """The monotonic reading for key evidence (see ``__init__``)."""
        if mono is not None:
            return mono
        if self._mono_from_now and now is not None:
            return now
        return time.monotonic()

    def _bump(self, k: str) -> None:
        with self._lock:
            self._counts[k] += 1

    # -- the HTTP thread -----------------------------------------------------

    def snapshot(self, *, now: Optional[float] = None,
                 mono: Optional[float] = None) -> Dict[str, Any]:
        """Everything a reader needs, copied under the lock. Per-channel key
        stamps are exported as ``now - monotonic age``: a reader's ``now - ts``
        is real elapsed time, whatever the wall clock did (r3)."""
        t = time.time() if now is None else now
        mn = self._m(now, mono)

        def wall(x: float) -> float:
            return t - (mn - x)
        with self._lock:
            floor = t - RING_WINDOW_S
            replies = [r for r in self._replies if r.t >= floor]
            if not _HAS_MQTT_PB:
                # r4 #4: every envelope would be "unparseable" -- blind, said
                w = Witness(None, "this box cannot decode MQTT envelopes "
                                  "(meshtastic protobuf not installed)")
            elif not _crypto_ok():
                # r5 #4: no decryption = no ack can ever be seen -- blind, said
                w = Witness(None, "this box cannot decrypt MQTT envelopes "
                                  "(cryptography or meshtastic protobufs not installed)")
            else:
                w = Witness(self._since, self._why, self._lost_until)
            return {"witness": w,
                    "replies": replies,
                    "tx": dict(self._tx),
                    "tx_from": dict(self._tx_from),
                    # derived from the ONE record per channel (r2 #1)
                    "channels": {n: wall(c.seen) for n, c in self._chans.items()},
                    "decrypted": _field(self._chans, "decrypted", wall),
                    "bcast_opens": {n: sorted(wall(x) for x in c.bcast_opens.values())
                                    for n, c in self._chans.items() if c.bcast_opens},
                    "failed": _field(self._chans, "failed", wall),
                    "opened": _field(self._chans, "opened", wall),
                    "unjudged": _field(self._chans, "unjudged", wall),
                    "history_lost": {n: wall(c.history_lost_until)
                                     for n, c in self._chans.items()
                                     if c.history_lost_until is not None},
                    # step 2: which key was tried per channel -- a STATE
                    # name, never a key (``own_channel_keys.STATES``)
                    "key_src": {n: c.key_state for n, c in self._chans.items()
                                if c.key_state is not None},
                    "own_keys": _own_keys_status(mn),
                    "counts": dict(self._counts)}


_GATEWAY_ID = re.compile(r"![0-9a-fA-F]{8}")


def _gateway_num(gateway: str) -> Optional[int]:
    """``!6201ce25`` (any case) -> its number; anything else -> None
    (r5 #8: strict -- ``int(x, 16)`` alone took ``!+201ce25``)."""
    return int(gateway[1:], 16) if _GATEWAY_ID.fullmatch(gateway) else None


def _known_portnum(pn: int) -> Optional[bool]:
    """A PortNum the pinned protobufs name -- noise rarely lands on one.
    None = the table is unavailable (the caller counts it)."""
    if _KNOWN_PORTNUMS is None:
        return None
    try:
        return int(pn) in _KNOWN_PORTNUMS
    except (TypeError, ValueError):
        return False


def _field(chans: "OrderedDict[str, _Chan]", name: str, conv) -> Dict[str, float]:
    """{channel: exported stamp} for one field of every record that has it."""
    out = {}
    for n, c in chans.items():
        v = getattr(c, name)
        if v is not None:
            out[n] = conv(v)
    return out


def _try_default_key(payload: bytes):
    """(packet or None, why) -- why is the decoder's closed reason; only
    ``NO_KEY_OPENED`` means the key was tried and failed (r1)."""
    return _decode(payload, None)


def _decode(payload: bytes, keys):
    """``keys`` None = the default key; a list = exactly those raw keys."""
    from utils import meshtastic_se_crypto as se
    return se.decode_service_envelope_why(payload, keys)


def _key_list(state: str, keys):
    """The raw keys for a name this radio holds (b"" = encryption off, read
    as plaintext -- r1 I1), else None = the default key."""
    from utils import own_channel_keys as ock
    if state in (ock.OWN, ock.OWN_NO_CRYPTO):
        return [k.raw for k in keys]
    return None


def _own_keys_for(channel: str, m: float):
    """(state, keys, ident) -- never raises: a registry fault is UNREAD."""
    try:
        from utils import own_channel_keys as ock
        return ock.keys_for(channel, mono=m)
    except Exception:
        return "unread", (), ("unread", -1)


def _own_keys_status(m: float) -> Dict[str, Any]:
    """Counts and age only -- never a key (``own_channel_keys.status``)."""
    try:
        from utils import own_channel_keys as ock
        return ock.status(mono=m)
    except Exception as e:
        return {"state": "error", "channels": 0, "age_s": None,
                "fault": type(e).__name__, "counts": {}}


def _crypto_ok() -> bool:
    try:
        from utils.meshtastic_se_crypto import crypto_available
        return bool(crypto_available())
    except Exception:
        return False


_WITNESS: Optional[AckWitness] = None
_WITNESS_LOCK = threading.Lock()


def get_witness() -> AckWitness:
    """This process's one witness (the map). Created blind."""
    global _WITNESS
    with _WITNESS_LOCK:
        if _WITNESS is None:
            _WITNESS = AckWitness()
        return _WITNESS
