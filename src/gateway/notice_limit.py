"""How often the gateway may write to someone on its own account, and the
second look at a sender whose key was not here yet.

Kept identical in MeshForge and MeshAnchor. In memory only: a restart forgets
it, which costs one more notice.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Deque, Dict, Optional

logger = logging.getLogger(__name__)

HOUR_S = 3600.0


def _mono() -> float:
    """Clock seam (tests)."""
    return time.monotonic()


class NoticeLimit:
    """Once per ``again_s`` per key; at most ``per_hour`` in any hour over
    all keys (0 = no such cap); at most ``cap`` keys remembered, and a new
    key beyond that is refused rather than an old one forgotten early."""

    def __init__(self, again_s: float, per_hour: int = 0, cap: int = 64):
        self._again_s, self._per_hour, self._cap = again_s, per_hour, cap
        self._told: Dict[str, float] = {}
        self._hour: Deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = _mono()
        with self._lock:
            while self._hour and now - self._hour[0] >= HOUR_S:
                self._hour.popleft()
            for k in [k for k, t in self._told.items()
                      if now - t >= self._again_s]:
                del self._told[k]
            if (not key or key in self._told or len(self._told) >= self._cap
                    or (self._per_hour and len(self._hour) >= self._per_hour)):
                return False
            self._told[key] = now
            if self._per_hour:
                self._hour.append(now)
            return True


def route_known(RNS, dest: bytes) -> bool:
    """Is there a route already, without a word on the network? RNS's
    ``has_path`` reads only what THIS process has heard since it started,
    which after a restart is nothing; ``get_next_hop`` asks rnsd (2-4 ms).
    A hung rnsd can hold that question: never ask it bare on a loop."""
    if RNS.Transport.has_path(dest):
        return True
    instance = RNS.Reticulum.get_instance()
    return instance is not None and instance.get_next_hop(dest) is not None


def reverified(packed: bytes) -> Optional[bool]:
    """LXMF's own verdict on the ORIGINAL bytes, asked again: True = signed
    by the sender it names, False = not, None = his key is still unknown (or
    the bytes could not be read, which proves nothing)."""
    try:
        import LXMF
        m = LXMF.LXMessage.unpack_from_bytes(packed)
        if m.signature_validated is True:
            return True
        return (None if m.unverified_reason == LXMF.LXMessage.SOURCE_UNKNOWN
                else False)
    except Exception as e:  # noqa: BLE001 — unknown, never "verified"
        logger.debug("second signature check failed: %s", type(e).__name__)
        return None
