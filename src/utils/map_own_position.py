"""MAP-H — does THIS box's own radio report a position?

The map's TCP drain reads this radio's own nodedb row every cycle. When that
row has no valid fix the map (rightly) draws no self marker — and, before
this module, said nothing: on 2026-12-02 the only way to learn the center
box's radio had no position was four hand-run reads (MF018). This turns the
drain's reading into a tri-state the page and ``/api/status`` show.

What is MEASURED: the radio's OWN nodedb row, as its own connection hands it
to the map, has (or lacks) a valid position. That is the radio's view of
itself — the same one peers receive — not a guess from traffic.

Contract (honest_failure_modes #1/#2/#6):
- the caller judges only on a handshake own id over this box's local radio;
  no id → no observation (a reason, never "positioned"); the own row is
  found by node NUMBER (``own_row_by_num``) and judged by the map's own
  position parser — one rule for markers and this note;
- a cycle that produced no reading HOLDS the last one (``held``), bounded
  by ``HOLD_S`` on a monotonic clock, then reads ``unobserved``;
- never observed → ``unobserved``: unknown is not "no position".
"""
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

STATES = ("positioned", "no_position", "own_row_absent")

# 30 min: many collect cycles (default refresh is minutes); past this a held
# reading is history, not the radio's current state.
HOLD_S = 1800.0
# Past this a reading is reported ``held`` even if no miss was recorded.
FRESH_S = 600.0


def own_row_by_num(interface: Any, num: int) -> Optional[Dict[str, Any]]:
    """This radio's own nodedb row, found by NODE NUMBER — never by the
    ``interface.nodes`` key, which is ``user.id`` and is overwritten from a
    received NODEINFO's sender-supplied id (meshtastic ``_onNodeInfoReceive``;
    Fable r2 F1). A row only counts if its own ``num`` says so."""
    def _is_own(row: Any) -> bool:
        return isinstance(row, dict) and row.get("num") == num

    by_num = getattr(interface, "nodesByNum", None)
    if isinstance(by_num, dict) and _is_own(by_num.get(num)):
        return by_num[num]
    nodes = getattr(interface, "nodes", None)
    if isinstance(nodes, dict):
        for row in nodes.values():
            if _is_own(row):
                return row
    return None


_CANON_ID = re.compile(r"^![0-9a-fA-F]{8}$")


def wire_rows(interface: Any, own_num: Optional[int]) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[Tuple[str, int]]]:
    """``interface.nodes`` re-keyed by the WIRE node number where the
    sender-supplied ``user.id`` key lies (Fable r3 N5).

    - a canonical ``!xxxxxxxx`` key that disagrees with the row's own ``num``
      is a CONFLICT: the num-derived id wins (returned in ``conflicts`` so the
      caller witnesses it);
    - one row object (or one id) is yielded once — after a spoof the library
      holds the sender's row under two keys;
    - this radio's own row, pushed out of ``nodes`` by a spoof, is recovered
      by number (``own_row_by_num``);
    - a non-canonical key (no num to judge it by) keeps today's rule.
    """
    rows: List[Tuple[str, Dict[str, Any]]] = []
    conflicts: List[Tuple[str, int]] = []
    seen_obj, seen_key = set(), set()
    nodes = getattr(interface, "nodes", None)
    items = nodes.items() if isinstance(nodes, dict) else ()
    claimed: List[int] = []
    for key, row in items:
        num = row.get("num") if isinstance(row, dict) else None
        k = key
        if _valid_num(num):
            # Fable r4-1 F1: the number decides the id WHENEVER it is valid —
            # any key spelling (``mesh_!x``, uppercase) that names another id
            # is a conflict; never only "canonical-looking" keys.
            k = "!%08x" % num
            named = _claimed_num(key)
            if named is not None and named != num:
                conflicts.append((key, num))
                claimed.append(named)
        kk = k.lower() if isinstance(k, str) else k
        if id(row) in seen_obj or kk in seen_key:
            continue
        seen_obj.add(id(row))
        seen_key.add(kk)
        rows.append((k, row))
    # recover by NUMBER every row a spoof pushed out of ``nodes``: this
    # radio's own, and each node whose id a sender claimed (r4-1 N1)
    for want in ([own_num] if _valid_num(own_num) else []) + claimed:
        if ("!%08x" % want) in seen_key:
            continue
        row = own_row_by_num(interface, want)
        if row is not None and id(row) not in seen_obj:
            seen_obj.add(id(row))
            seen_key.add("!%08x" % want)
            rows.append(("!%08x" % want, row))
    return rows, conflicts


def _claimed_num(key: Any) -> Optional[int]:
    """The node number a ``user.id`` key NAMES (``!xxxxxxxx``, ``mesh_!x``,
    any case), or None when it names none."""
    if not isinstance(key, str):
        return None
    s = key[5:] if key.startswith("mesh_") else key
    return int(s[1:], 16) if _CANON_ID.match(s) else None


_WARNED: set = set()


def first_sighting(key: str, num: int) -> bool:
    """True the first time this (key, num) conflict is seen in this process —
    the caller WARNs once, then logs at DEBUG (bounded; never silent: the
    WARNING is the witness, re-armed if the set ever fills)."""
    k = (key, num)
    if k in _WARNED:
        return False
    if len(_WARNED) >= 512:
        _WARNED.clear()
    _WARNED.add(k)
    return True


def _valid_num(num: Any) -> bool:
    return isinstance(num, int) and not isinstance(num, bool) and 0 < num < 0xFFFFFFFF


class OwnPositionWitness:
    """Last reading + why the latest cycle had none. Thread-safe: the
    collect thread writes, HTTP handler threads read."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state: Optional[str] = None
        self._own_id: Optional[str] = None
        self._observed_at: Optional[float] = None   # monotonic
        self._held = False
        self._miss_reason: Optional[str] = None
        self._missed_at: Optional[float] = None     # monotonic

    def observe(self, own_id: str, state: str, now: Optional[float] = None) -> None:
        if state not in STATES:
            raise ValueError("unknown own-position state: %r" % (state,))
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            self._state, self._own_id, self._observed_at = state, own_id, t
            self._held, self._miss_reason = False, None

    def missed(self, reason: str, now: Optional[float] = None) -> None:
        """This cycle produced no reading. Hold the last one; say why + when."""
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            self._held = self._state is not None
            self._miss_reason = str(reason)[:80]
            self._missed_at = t

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            state, own_id, at = self._state, self._own_id, self._observed_at
            held, miss = self._held, self._miss_reason
            missed_at = self._missed_at
        missed_age = None if missed_at is None else round(max(0.0, t - missed_at), 1)
        if state is None or at is None:
            return {"state": "unobserved", "own_id": None, "observed_age_s": None,
                    "held": False, "last_miss_reason": miss,
                    "last_miss_age_s": missed_age}
        age = max(0.0, t - at)  # a backward step never reads negative
        # Backstop for any caller path that never reports a miss (a source
        # disabled in settings): a reading past FRESH_S reads held anyway.
        held = held or age > FRESH_S
        out = {"state": state, "own_id": own_id, "observed_age_s": round(age, 1),
               "held": held, "last_miss_reason": miss if held else None,
               "last_miss_age_s": missed_age if held else None}
        if age > HOLD_S:
            out["last_state"] = state
            out["state"] = "unobserved"
        return out


def witness_for(collector: Any) -> OwnPositionWitness:
    """The collector's one witness, created on first use (no __init__ edit
    in the 1,500-line-capped collector)."""
    # setdefault on the instance dict is atomic under the GIL: a first status
    # read racing the first collect cannot mint two witnesses (Fable r2 F5)
    w = collector.__dict__.get("_own_position_witness")
    if w is None:
        w = collector.__dict__.setdefault("_own_position_witness", OwnPositionWitness())
    return w


def status_block(collector: Any) -> Dict[str, Any]:
    """``/api/status.own_radio_position`` — an error is unobservable, never a state."""
    if collector is None:
        return {"state": "unobservable", "error": "no collector"}
    try:
        return collector.get_own_position()
    except Exception as e:  # noqa: BLE001 — unobservable != positioned
        return {"state": "unobservable", "error": e.__class__.__name__}
