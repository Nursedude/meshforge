"""How old is a node's battery reading?

The radio's node list keeps the last DeviceMetrics with no arrival time, so the
map watches it: a new report always changes something (``uptimeSeconds`` at
least). Until a change is SEEN, and after a gap in looking, the age is only a
lower bound (``exact`` false). A seen change is dated to the look BEFORE it:
the report came after that, so it is never called fresher than it is.
"""
import math
import time
from typing import Any, Dict, Optional, Tuple

GAP_S = 600.0           # looks further apart than this cannot date a change
KEEP_S = 86400.0         # forget nodes this radio no longer lists
_KEYS = ("batteryLevel", "voltage", "uptimeSeconds", "channelUtilization", "airUtilTx")
_monotonic = time.monotonic


class BatteryAge:
    def __init__(self) -> None:
        # (radio, node) -> (reading, first seen, exact, last look), monotonic seconds
        self._seen: Dict[tuple, Tuple[tuple, float, bool, float]] = {}
        self._pruned = 0.0

    def stamp(self, props: Any, metrics: Any, radio: Any = None, now: Optional[float] = None) -> None:
        """Set ``battery_report`` on ``props``: the value it is about, its age,
        and whether that age is exact. No reading, no report. Two radios hold
        different rows for one node, so each ``radio`` is watched apart."""
        level = metrics.get("batteryLevel") if isinstance(metrics, dict) else None
        if isinstance(level, bool) or not isinstance(level, (int, float)) or not math.isfinite(level):
            return
        now = _monotonic() if now is None else now
        reading = tuple(repr(metrics.get(k)) for k in _KEYS)
        key = (radio, props["id"])
        old = self._seen.get(key)
        if old is not None and old[0] == reading:
            since, exact = old[1], old[2]
        else:
            # an unidentified radio (None in ``radio``) may not be the one seen before
            exact = old is not None and now - old[3] <= GAP_S and None not in (radio or ())
            since = old[3] if exact else now
        self._seen[key] = (reading, since, exact, now)
        if now - self._pruned > 3600:
            self._pruned = now
            self._seen = {k: v for k, v in list(self._seen.items()) if now - v[3] <= KEEP_S}
        props["battery_report"] = {"battery": level, "age_s": int(now - since), "exact": exact}
