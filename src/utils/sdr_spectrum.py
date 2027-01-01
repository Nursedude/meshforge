"""The radio waterfall: a small picture of the spectrum, kept per SDR run.

The interference watch (``scripts/sdr_interference.py``) captures every fleet
window each 5 minutes and keeps only its verdicts. This keeps the picture too:
96 levels per window per run, about 0.5 KB, for the Waterfall on the fleet
monitor (operator 2027-01-01: "a cornerstone of this mon").

What a level is OF: how far the band rose above that burst's own floor, in
half-dB steps, at its loudest 2 % of moments in any burst of the run. It shows
THAT something was on the air, not for how long: the share of time in use is
in ``interference.jsonl``. Byte 255 = not measured (the RTL's centre spike); a
window with no usable burst is None. Neither is ever 0, which means quiet.

It judges nothing and changes no verdict: the recorder only looks at the
samples the watch has already captured.
"""
from __future__ import annotations

import base64
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from utils import sdr_view

BINS = 96
NOT_MEASURED = 255
ROWS_24H = 300                 # 288 runs of 5 minutes, and a few over
FETCH_TTL_S = 120.0
FETCH_TIMEOUT_S = 6.0


def spectrum_path() -> Path:
    return sdr_view.jsonl_path().with_name("spectrum.jsonl")


def levels(raw, center_mhz: float):
    """One burst -> BINS bytes, or None when a clipped burst says nothing. Writer side only (numpy)."""
    import numpy as np
    from utils import sdr_analysis as sa
    clip = float(np.mean(np.abs(raw.astype(np.int32)) >= sa.CLIP_LEVEL * sa.FULL_SCALE))
    if clip > sa.CLIP_FRAC:
        return None
    freqs, pwr = sa.spectrogram(raw, center_mhz)
    off = freqs - center_mhz
    half = sa.USABLE_HALF_MHZ
    inside = np.abs(off) < half
    spike = np.abs(off) * 1000 < sa.RECEIVER.dc_guard_khz
    floor = float(np.median(np.median(pwr[:, inside & ~spike], axis=0)))
    group = np.clip(((off + half) / (2 * half) * BINS).astype(int), 0, BINS - 1)
    out = np.full(BINS, NOT_MEASURED, np.uint8)
    for b in range(BINS):
        sel = inside & (group == b)
        if not sel.any() or spike[sel].any():
            continue
        per_frame = 10 * np.log10(np.mean(10 ** (pwr[:, sel] / 10), axis=1))
        out[b] = int(np.clip(round(2 * (float(np.percentile(per_frame, 98)) - floor)), 0, 254))
    return out


class Recorder:
    """Looks over the watch's shoulder: wraps its capture, returns every burst unchanged."""

    def __init__(self, gain: int):
        self.gain = gain                # only the low-gain bursts: one scale
        self.best: Dict[str, object] = {}
        self.error: Optional[str] = None

    def wrap(self, capture: Callable) -> Callable:
        def looked_at(center, gain):
            raw, why = capture(center, gain)
            if gain == self.gain:
                self._look(raw, center)
            return raw, why
        return looked_at

    def _look(self, raw, center) -> None:
        key = f"{center:.3f}"
        self.best.setdefault(key, None)
        if raw is None:
            return
        try:                            # a fault here must never cost the watch its run
            import numpy as np
            lv = levels(raw, center)
            if lv is not None:
                old = self.best[key]
                self.best[key] = lv if old is None else np.maximum(old, lv)
        except Exception as e:          # noqa: BLE001 - recorded in the row
            self.error = f"{type(e).__name__}: {str(e)[:120]}"

    def row(self, ts: float, device: str) -> Dict:
        from utils import sdr_analysis as sa
        r = {"v": 1, "ts": ts, "device": device, "half_mhz": round(sa.USABLE_HALF_MHZ, 4),
             "w": {k: None if v is None else base64.b64encode(v.tobytes()).decode() for k, v in self.best.items()}}
        if self.error:
            r["error"] = self.error
        return r


def local_doc(path: Optional[Path] = None, now: Optional[float] = None) -> Dict:
    """This box's last 24 hours. state: ok | absent | unreadable | clock | empty. ``ok`` says rows
    exist, not that they are fresh: the page draws each at its own time."""
    now = time.time() if now is None else now
    path = path or spectrum_path()
    state, rows = sdr_view.load(path, limit=ROWS_24H)
    if state != "ok":
        return {"state": state, "rows": []}
    shaped = [r for r in rows if isinstance(r, dict) and r.get("v") == 1 and isinstance(r.get("w"), dict)
              and isinstance(r.get("ts"), (int, float))]
    good = [r for r in shaped if now - 86400 <= r["ts"] <= now + 60]
    if not good:
        try:
            garbled = not shaped and path.stat().st_size > 0
        except OSError:
            garbled = True
        ahead = any(r["ts"] > now for r in shaped)
        return {"state": "unreadable" if garbled else "clock" if ahead else "empty", "rows": []}
    dev = good[-1].get("device")        # one receiver, one picture
    good = [r for r in good if r.get("device") == dev]
    return {"state": "ok", "device": dev, "half_mhz": good[-1].get("half_mhz"), "bins": BINS,
            "generated_at": now, "rows": [[r["ts"], r["w"]] for r in good]}


STATES = ("ok", "absent", "unreadable", "clock", "empty")
CLOCK_OFF_S = 60.0


def checked(doc: object, now: float) -> Dict:
    """Another box's answer, cut down to what we know. Anything of the wrong kind makes the whole
    answer "malformed", never a smaller picture. Its clock is compared with ours and put right."""
    if not isinstance(doc, dict):
        return {"state": "no_answer", "rows": []}
    try:
        state, rows = doc["state"], doc["rows"]
        if state not in STATES or not isinstance(rows, list) or len(rows) > ROWS_24H:
            raise ValueError("state or rows")
        if state != "ok":
            return {"state": state, "rows": []}
        half, off = float(doc["half_mhz"]), float(doc["generated_at"]) - now
        if doc["bins"] != BINS or not 0 < half < 50 or not math.isfinite(off):
            raise ValueError("bins, width or time")
        size = 4 * ((BINS + 2) // 3)
        out = []
        for ts, w in rows:
            if not isinstance(w, dict) or len(w) > 12 or not math.isfinite(ts):
                raise ValueError("windows")
            for k, v in w.items():
                float(k)
                if v is not None and not (isinstance(v, str) and len(v) == size):
                    raise ValueError("levels")
            out.append([float(ts) - (off if abs(off) > CLOCK_OFF_S else 0.0), w])
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"state": "malformed", "rows": []}
    return {"state": "ok", "device": str(doc.get("device"))[:20], "half_mhz": half, "bins": BINS, "rows": out,
            "clock_off_s": round(off) if abs(off) > CLOCK_OFF_S else 0}


_cache: Dict[str, Tuple[float, Dict]] = {}
_had_sdr: set = set()                   # boxes that showed a receiver since this process started
_lock = threading.Lock()


def fleet_doc(truth: Dict, self_name: str, port: int, fetch: Callable, resolve: Callable) -> Dict:
    """Every box with an SDR, this one read from disk. A box that had one and is silent now stays in
    the list and says so; ``unknown`` names the boxes we cannot ask whether they have one. Names come
    from our own fleet list, never from the request. One caller asks, the others wait for its answer."""
    boxes = [b for b in truth.get("boxes") or [] if b.get("alias")]
    error = (truth.get("fanout") or {}).get("error")
    with _lock:
        _had_sdr.update(b["alias"] for b in boxes if b.get("sdr"))
        names = sorted(_had_sdr)
        late = [n for n in names if n != self_name
                and (n not in _cache or time.monotonic() - _cache[n][0] > FETCH_TTL_S)]

        def ask(n: str) -> None:
            doc = fetch(f"http://{resolve(n)[0]}:{port}/fleet/spectrum?here=1", FETCH_TIMEOUT_S)
            _cache[n] = (time.monotonic(), checked(doc, time.time()))
        if late:
            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(ask, late))
        out = [dict(local_doc() if n == self_name else _cache[n][1], box=n) for n in names]
    dark = sorted(b["alias"] for b in boxes if b["alias"] not in _had_sdr
                  and (b.get("reachable") or {}).get("state") != "healthy"
                  and not (b.get("reachable") or {}).get("dormant"))
    return {"generated_at": time.time(), "boxes": out, "unknown": dark, "error": str(error)[:160] if error else None}
