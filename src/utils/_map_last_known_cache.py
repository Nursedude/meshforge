"""The map's last-known node cache (``map_nodes.geojson``) — Source 7.

A FALLBACK: ``MapDataCollector`` reads it only when every other source came
back empty, and ``load`` marks anything older than 15 min offline/"cached".

MEASURED 2026-12-02 (strace -s 0 + /proc/<pid>/io, 15 min, the SoT lab Pi):
rewriting it every collect cycle — ~30 MB + fsync per ~5 min — was ~99% of
the map's SD-card writes, 11-13 GB/day. So:

* ONE writer: only the owner (the map service, ``persist=True``) writes the
  file. Every other collector (exporters, TUI fallbacks, ``--collect-only``)
  reads it and never writes — refuse by default, so a new construction site
  cannot add a writer (review r1: 8 sites each wrote 30 MB on first save).
* At most one disk write per ``CACHE_SAVE_MIN_INTERVAL_S`` (monotonic clock —
  an NTP step on an RTC-less Pi must neither stop nor unleash writes). A
  failed write arms the interval too: a full card must not be re-filled with
  30 MB every cycle.
* The LATEST snapshot is held in memory: an in-process replay serves it (the
  disk copy may be up to one interval older), and ``flush`` writes it once on
  service stop, so a clean restart replays current state, not the first thin
  startup cycle (review r1 #3).
* Unique temp file per write (``mkstemp``) + ``os.replace``: no fixed tmp
  name for two writers to collide on (honest_failure_modes #8). The owner
  sweeps stale temps (a write killed mid-way) before its first write — a
  writer with no cleaner would litter the card this exists to protect (r2).
* AGE IS THE SNAPSHOT'S, never the write's (r2 — the H12 F4 class): every
  write stamps the file's mtime with the moment the snapshot was COLLECTED,
  so a stop-flush of an hours-old held snapshot replays as hours old after a
  restart; and both load branches apply the same 24 h expiry and 15 min
  offline marking from that one age.

Witness: ``stats()`` → /api/status ``cache_persist``.
Test: tests/test_map_cache_save_cadence.py.
"""

import copy
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: A collect cycle is ~5 min on the fleet; replay already marks >15 min old
#: entries offline, so the DISK copy's freshness is worth minutes.
CACHE_SAVE_MIN_INTERVAL_S = 30 * 60

#: ``load`` ignores a disk cache older than this (the file's mtime).
CACHE_MAX_AGE_S = 86400
#: ``load`` marks entries offline/"cached" past this age.
CACHE_ONLINE_AGE_S = 900

#: A temp older than this is a dead write, not one in flight (a write takes
#: seconds; the single owner never runs two at once).
STALE_TEMP_AGE_S = 600

#: Clock seams — tests patch THESE, never the global ``time`` module.
_monotonic = time.monotonic
_wall = time.time


class LastKnownCache:
    """Load / throttled single-owner save of the last-known FeatureCollection."""

    def __init__(self, path: Path, persist: bool = False):
        self.path = path
        self.persist = persist
        self._latest: Optional[Dict] = None
        self._latest_mono: Optional[float] = None
        self._latest_written = True          # nothing pending until a save
        self._swept = False
        self._last_attempt_mono: Optional[float] = None
        self._last_write_mono: Optional[float] = None
        self._saves = 0
        self._skipped = 0
        self._errors = 0

    # ── read ────────────────────────────────────────────────────────────
    def load(self) -> List[Dict]:
        """Last-known features: this process's latest snapshot if it holds
        one, else the disk file. Entries older than 15 min read offline.
        Always a COPY — the held snapshot is the live published one."""
        if self._latest is not None:
            age = self._held_age()
            if age >= CACHE_MAX_AGE_S:
                return []
            return self._mark(copy.deepcopy(self._latest.get("features", [])), age)
        if self.path.exists():
            try:
                # negative = clock stepped back past the stamp: treat as fresh
                # rather than invent an age (the 15 min marking still applies
                # once the clock catches up)
                age = max(0.0, _wall() - self.path.stat().st_mtime)
                if age < CACHE_MAX_AGE_S:
                    with open(self.path) as f:
                        data = json.load(f)
                    if data.get("type") == "FeatureCollection":
                        return self._mark(data.get("features", []), age)
            except Exception as e:
                # exists() passed, so this is a torn/corrupt file, not absence.
                logger.warning(f"Node cache unreadable (corrupt?), ignoring: {e}")
        return []

    def _held_age(self) -> float:
        """Seconds since the held snapshot was collected (monotonic)."""
        return max(0.0, _monotonic() - self._latest_mono)

    @staticmethod
    def _mark(features: List[Dict], age: float) -> List[Dict]:
        for feature in features:            # an age is true only when written
            feature["properties"].pop("battery_report", None)
        if age > CACHE_ONLINE_AGE_S:
            for feature in features:
                feature["properties"]["is_online"] = False
                feature["properties"]["last_seen"] = "cached"
        return features

    # ── write ───────────────────────────────────────────────────────────
    def save(self, geojson: Dict) -> None:
        """Hold ``geojson`` as the latest; if this cache owns the file, write
        it when the interval since the last ATTEMPT has elapsed."""
        now = _monotonic()
        self._latest, self._latest_mono = geojson, now
        self._latest_written = False
        if not self.persist:
            return
        last = self._last_attempt_mono
        if last is not None and now - last < CACHE_SAVE_MIN_INTERVAL_S:
            self._skipped += 1
            return
        self._attempt(now)

    def flush(self) -> bool:
        """Write the held snapshot now if it is newer than the disk copy
        (service stop). True when nothing was pending or the write landed."""
        if not self.persist or self._latest is None or self._latest_written:
            return True
        return self._attempt(_monotonic())

    def _attempt(self, now: float) -> bool:
        self._last_attempt_mono = now        # a failure arms the interval too
        if self._write(self._latest):
            self._last_write_mono = now
            self._latest_written = True
            self._saves += 1
            return True
        self._errors += 1
        return False

    def stats(self) -> Dict[str, Any]:
        """Write cadence since this process started."""
        last = self._last_write_mono
        return {
            "owner": self.persist,
            "interval_s": CACHE_SAVE_MIN_INTERVAL_S,
            "saves": self._saves,
            "skipped": self._skipped,
            "errors": self._errors,
            # None = never written by this process (≠ written 0 s ago)
            "last_save_age_s": (None if last is None
                                else round(_monotonic() - last, 1)),
        }

    def _write(self, geojson: Dict) -> bool:
        """Atomic write: unique temp + fsync + os.replace. A crash mid-write
        (RTC-less Pi power cut) never leaves torn JSON (honest_failure_modes
        #8); a unique temp means no two writers share a half-written file."""
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self._swept:
                self._sweep_stale_temps()
                self._swept = True
            # the snapshot's collection time, on the wall clock the reader uses
            stamp = _wall() - self._held_age()
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                       prefix=f".{self.path.name}.", suffix=".tmp")
            os.fchmod(fd, 0o644)             # same mode the file always had
            with os.fdopen(fd, 'w') as f:
                json.dump(geojson, f)
                f.flush()
                os.fsync(f.fileno())
            os.utime(tmp, (stamp, stamp))
            os.replace(tmp, self.path)
            return True
        except Exception as e:
            logger.warning(f"Cache save error (next try in "
                           f"{CACHE_SAVE_MIN_INTERVAL_S}s): {e}")
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return False

    def _sweep_stale_temps(self) -> None:
        """Remove temps a killed write left behind (mkstemp names, plus the
        fixed ``<name>.tmp`` the pre-2026-12-02 writer used)."""
        now = _wall()
        pats = (f".{self.path.name}.*.tmp", f"{self.path.name}.tmp")
        for pat in pats:
            for p in self.path.parent.glob(pat):
                try:
                    if now - p.stat().st_mtime > STALE_TEMP_AGE_S:
                        p.unlink()
                        logger.info(f"Removed stale cache temp {p.name}")
                except OSError as e:
                    logger.warning(f"Stale cache temp {p.name} not removed: {e}")
