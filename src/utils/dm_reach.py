"""Inbox slice 2 -- DMs sent to THIS radio: what this box counted.

Measured, never declared (operator 11-29: JSON uplink is typically OFF on
fleet radios; any box may change). Firmware v2.7.26 (54e0d8d, read at source
2026-11-30, BELIEVED -- not run): a PKI (curve25519) packet the radio
receives for itself is uplinked SEALED on ``<root>/2/e/PKI/<gw>`` whenever
MQTT and any channel's uplink are on (Router.cpp:797-826, MQTT.cpp:796-800),
and a decrypted JSON copy on ``<root>/2/json/PKI/<gw>`` ONLY with
``mqtt.json_enabled`` (MQTT.cpp:830-840). No key on this box opens the sealed
copy. Per packet -- keyed ``(id, from, to)``, so a reused id is another
packet, never an overwrite (Fable r1 #7) -- two facts this box CAN see:

  * ``sealed``   -- a PKI envelope, stamped per uplinking gateway;
  * ``readable`` -- a JSON copy on the PKI topic carrying a payload,
                    stamped per uplinking gateway.

The reader takes the own radio id (never inferred from traffic; None ->
UNKNOWN, never 0) and keeps THIS radio's uplinks only (the sender's radio
publishes a decoded copy of what it sends). Whether a packet is in the inbox
is NOT decided here: ``unpaired`` ids go to the caller, which asks the store
(Fable r1 #1 -- other ingress paths file DMs too).

Coverage is one listener epoch: ``reset`` at each (re)start, so "since" is
true and a gap is never folded into a count (Fable r1 #4). Never text, never
a key: ids, numbers, clocks. Bounded; drops are counted (hfm #9).
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

#: packets kept; an eviction is counted, never silent
CAP = 512
#: gateways remembered per packet, and gateways whose last JSON publish is
#: kept (only "is the own radio among them" is read); past it, counted
#: (Fable r1 #9; r2 #6: a local broker carries one radio + any bridge)
GW_CAP = 32
#: the JSON copy is built in the same ``MQTT::onSend`` call as the sealed one
#: (MQTT.cpp:804-840) -- BELIEVED near-simultaneous; 30 s covers broker lag.
#: Runs from the OWN radio's sealed stamp (Fable r1 #10).
GRACE_S = 30.0
_BROADCAST = 0xFFFFFFFF
#: the firmware's ``!%08x`` (r4 nit: ``int(x, 16)`` took ``!+201ce25``)
_NODE_ID = re.compile(r"![0-9a-fA-F]{8}")

Key = Tuple[int, int, int]   # (packet id, from, to)


def node_num(v: Any) -> Optional[int]:
    """A wire node number or ``!hex`` id (8 hex digits) -> int; else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and _NODE_ID.fullmatch(v):
        n = int(v[1:], 16)
    else:
        return None
    return n if 0 < n < _BROADCAST else None


def _pid(v: Any) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if 0 < v <= 0xFFFFFFFF else None


class DmReach:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: (pid, frm, to) -> {"sealed": {gw: mono}, "readable": {gw: mono}}
        self._e: "OrderedDict[Key, Dict[str, Dict[int, float]]]" = OrderedDict()
        self._evicted = 0
        self._ignored = 0       # a record with no usable id/from/to/gateway
        self._gw_dropped = 0
        self._base_envelopes: Optional[int] = None
        #: gateway -> monotonic time of its LAST JSON publish (any topic, any
        #: type): the firmware publishes a JSON copy of every packet when
        #: ``mqtt.json_enabled`` (MQTT.cpp:830-840), so no JSON from the own
        #: radio after a DM arrived is THE measure of JSON off (r2 seam).
        #: RECENCY-ordered, and every drop is TIMED (r3 seam: an absent own
        #: stamp proves "no JSON since T" only if nothing was dropped after T
        #: -- a stamp newer than T could only have left by a later drop)
        self._json_last: "OrderedDict[int, float]" = OrderedDict()
        self._json_dropped_at: Optional[float] = None
        self._json_unusable = 0   # a JSON topic with no node gateway (r3 #5)

    def reset(self, base_envelopes: Optional[int] = None) -> None:
        """A new listener epoch: nothing before it is vouched for.
        ``base_envelopes`` = the witness's lifetime envelope count now, so
        the caller can measure THIS epoch's envelopes (the blind gate)."""
        with self._lock:
            self._e.clear()
            self._evicted = self._ignored = self._gw_dropped = 0
            self._base_envelopes = base_envelopes
            self._json_last.clear()
            self._json_dropped_at = None
            self._json_unusable = 0

    def note_json(self, gateway: Any, *, mono: Optional[float] = None) -> None:
        """ANY JSON message a gateway published (header-only, unparseable
        and all). Never raises; a non-node gateway is counted apart from DM
        records (it is not one)."""
        m = time.monotonic() if mono is None else mono
        g = node_num(gateway)
        with self._lock:
            if g is None:
                self._json_unusable += 1
                return
            self._json_last[g] = m
            self._json_last.move_to_end(g)
            while len(self._json_last) > GW_CAP:
                self._json_last.popitem(last=False)
                self._json_dropped_at = m

    def _note(self, kind: str, pid: Any, frm: Any, to: Any, gateway: Any,
              mono: Optional[float]) -> None:
        m = time.monotonic() if mono is None else mono
        p, f, t, g = _pid(pid), node_num(frm), node_num(to), node_num(gateway)
        with self._lock:
            if p is None or f is None or t is None or g is None:
                self._ignored += 1
                return
            key = (p, f, t)
            e = self._e.get(key)
            if e is None:
                e = self._e[key] = {"sealed": {}, "readable": {}, "plain": {}}
            self._e.move_to_end(key)
            stamps = e[kind]
            if g not in stamps:
                if len(stamps) >= GW_CAP:
                    self._gw_dropped += 1
                else:
                    stamps[g] = m          # first stamp per gateway wins
            while len(self._e) > CAP:
                self._e.popitem(last=False)
                self._evicted += 1

    def note_sealed(self, pid: Any, frm: Any, to: Any, gateway: Any, *,
                    mono: Optional[float] = None) -> None:
        """A directed PKI ``/e/`` envelope. Never raises (bad ids counted)."""
        self._note("sealed", pid, frm, to, gateway, mono)

    def note_plain(self, pid: Any, frm: Any, to: Any, gateway: Any, *,
                   mono: Optional[float] = None) -> None:
        """A DECODED envelope on the PKI topic: the radio's MQTT encryption is
        off, so the DM sits on the broker in plain (r4 I2). Never raises."""
        self._note("plain", pid, frm, to, gateway, mono)

    def note_readable(self, pid: Any, frm: Any, to: Any, gateway: Any, *,
                      mono: Optional[float] = None) -> None:
        """A JSON copy WITH a payload on the PKI topic. Never raises."""
        self._note("readable", pid, frm, to, gateway, mono)

    def summary(self, own: Optional[int], *, mono: Optional[float] = None) -> Dict[str, Any]:
        """Counts of PKI packets TO ``own`` from another node, this epoch,
        as THIS radio uplinked them. ``own`` None -> counts None, never 0.
        ``unpaired`` = ``[(pid, from, sealed_mono)]`` sealed past grace with
        no own readable copy -- the caller asks the store whether each has a
        row. ``readable`` counts only those sealed (a subset, r2 #5);
        ``readable_only`` the own readable copies with no own sealed one.
        ``json_after`` -- did the own radio publish ANY JSON at or after a
        given sealed stamp (the caller asks it of the newest missing one)."""
        m = time.monotonic() if mono is None else mono
        with self._lock:
            base = {"evicted": self._evicted, "ignored": self._ignored,
                    "gw_dropped": self._gw_dropped,
                    "base_envelopes": self._base_envelopes}
            if node_num(own) is None:
                return dict(base, sealed=None, readable=None, readable_only=None, plain=None,
                            plain_ids=None,
                            pending=None, unpaired=None, own_json_last=None,
                            json_dropped_at=None, json_unusable=None)
            sealed = readable = readable_only = pending = plain = 0
            plain_ids: List[Tuple[int, int]] = []
            unpaired: List[Tuple[int, int, float]] = []
            for (pid, frm, to), e in self._e.items():
                if to != own or frm == own:
                    continue
                mine = own in e["readable"]
                if own in e["plain"]:
                    plain += 1
                    plain_ids.append((pid, frm))
                s = e["sealed"].get(own)
                if s is None:
                    readable_only += mine
                    continue
                sealed += 1
                if mine:
                    readable += 1
                elif m - s > GRACE_S:
                    unpaired.append((pid, frm, s))
                else:
                    pending += 1
            return dict(base, sealed=sealed, readable=readable, plain=plain,
                        plain_ids=plain_ids,
                        readable_only=readable_only, pending=pending,
                        unpaired=unpaired, own_json_last=self._json_last.get(own),
                        json_dropped_at=self._json_dropped_at,
                        json_unusable=self._json_unusable)


_REACH: Optional[DmReach] = None
_REACH_LOCK = threading.Lock()


def get_reach() -> DmReach:
    global _REACH
    with _REACH_LOCK:
        if _REACH is None:
            _REACH = DmReach()
        return _REACH


#: the knob and its cost -- said once, here (hfm #5)
KNOB = ("MQTT JSON on the radio (Module config > MQTT > JSON) publishes a "
        "readable copy; turning it on publishes every DM to this radio as "
        "plain text to the radio's MQTT broker")

HEAD = "DMs to this radio: "


def json_absent(s: Dict[str, Any], newest: float) -> Optional[bool]:
    """THE one rule (r3 seam): True only when MEASURED
    that the own radio published no JSON from ``newest - GRACE_S`` on (the
    JSON copy may land just BEFORE the sealed one -- never a ms race).
    False = it did; None = unmeasured: its stamp may have been dropped after
    the cut-off (a stamp newer than it could only leave by a later drop)."""
    t = newest - GRACE_S
    last, dropped = s.get("own_json_last"), s.get("json_dropped_at")
    if isinstance(last, (int, float)) and not isinstance(last, bool):
        return last < t
    if last is not None:
        return None
    if dropped is not None and (not isinstance(dropped, (int, float))
                                or isinstance(dropped, bool) or dropped >= t):
        return None
    return True


def dm_line(s: Optional[Dict[str, Any]], *, listening: bool, why: str = "",
            since: str = "", own_known: bool = True,
            envelopes: Optional[int] = None,
            missing: Optional[List[Tuple[int, int, float]]] = None,
            store_why: str = "", faults: int = 0,
            plain_missing: Optional[int] = None) -> str:
    """THE one sentence. Closed, past tense: only what this box counted.

    ``envelopes`` = THIS epoch's encrypted envelopes; ``missing`` = the
    ``unpaired`` entries with no row in this inbox (None = the store could
    not say, ``store_why`` why). The knob is named ONLY when the own radio
    published no JSON at all at or after the newest missing DM arrived --
    the one measure of JSON off (r2 seam); otherwise its cause is not
    measured, and said so."""
    if not listening:
        return HEAD + f"unknown here — {why or 'the MQTT listener is not running'}."
    if not own_known:
        return HEAD + "unknown here — this box has not read its radio's id."
    if type(envelopes) is not int or envelopes < 0:
        return HEAD + "unknown here — this listener's envelope count is unreadable."
    if envelopes == 0:
        return HEAD + ("unknown here — this listener counted 0 encrypted uplink "
                       "packet(s) since it started.")
    keys = ("sealed", "readable", "readable_only", "pending", "plain")
    if not s or any(type(s.get(k)) is not int for k in keys) \
            or not isinstance(s.get("unpaired"), list):
        return HEAD + "unknown here."
    when = f" since {since}" if since else ""
    unp = len(s["unpaired"])
    line = (HEAD + f"{s['sealed']} sealed (PKI) packet(s) arrived from this radio's "
            f"uplink{when}; {s['readable']} of them with the radio's readable copy")
    if s["pending"]:
        line += f"; {s['pending']} inside the {int(GRACE_S)} s wait for a readable copy"
    if unp:
        if missing is None:
            line += (f"; {unp} with no readable copy (in this inbox or not: unknown — "
                     f"{store_why or 'the store could not say'})")
        else:
            if missing:
                line += f"; {len(missing)} with no readable copy and no row in this inbox"
                absent = json_absent(s, max(x[2] for x in missing))
                if absent is True:
                    # r5 #1: a sealed packet need not be a text (PKC carries
                    # any unicast app but routing/traceroute/nodeinfo/position,
                    # Router.cpp:644-656); the knob matters only for texts
                    line += (f" — this radio published no JSON copy of anything from "
                             f"{int(GRACE_S)} s before the newest of them arrived; if they "
                             f"were texts, {KNOB}; a packet that is not a text (a "
                             "telemetry or admin request) gets no row either way")
                elif absent is False:
                    line += (f" — this radio published JSON within {int(GRACE_S)} s of the "
                             "newest of them or later, so the cause is not measured (a "
                             "packet with no text carries no row)")
                else:
                    line += (" — whether this radio published JSON then is not measured "
                             "(its record was crowded out by other gateways), so the "
                             "cause is not measured")
            if unp - len(missing):
                line += f"; {unp - len(missing)} reached this inbox by another path"
    if s["plain"]:
        line += (f"; {s['plain']} arrived on the PKI topic decoded — the radio's MQTT "
                 "encryption is off, so DMs to it are on its MQTT broker as plain text")
        # r5 #2: the absence is said too (no leg files a decoded PKI envelope)
        if plain_missing is None:
            # r6 N2: the reason rides this clause too -- a plain-only box has
            # no unpaired clause to carry it
            line += (" (in this inbox or not: unknown — "
                     f"{store_why or 'the store could not say'})")
        elif plain_missing:
            line += f"; {plain_missing} of them with no row in this inbox"
    if s["readable_only"]:
        line += (f"; {s['readable_only']} readable cop(ies) arrived with no sealed "
                 "uplink of the same packet")
    if s.get("evicted"):
        line += f"; counts cover only the newest {CAP} record(s) ({s['evicted']} dropped)"
    if s.get("ignored"):
        line += f"; {s['ignored']} record(s) with unusable ids not counted"
    if s.get("gw_dropped"):
        line += f"; {s['gw_dropped']} gateway stamp(s) dropped for room"
    if type(faults) is int and faults > 0:
        # r3 #8: a fault recording DMs (or starting this epoch) is said
        line += f"; {faults} fault(s) recording DMs here, so these counts may be incomplete"
    return line + "."
