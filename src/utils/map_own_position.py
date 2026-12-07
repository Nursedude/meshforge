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
import threading
import time
from typing import Any, Dict, Optional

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
