"""Serve JSON that IS JSON — non-finite floats become null (hfm #1/#5/#9).

`json.dumps` emits the bare tokens `NaN` / `Infinity` / `-Infinity` for
non-finite floats. They are not JSON: a browser's `JSON.parse` rejects the
WHOLE payload, so one forged or corrupt value in one node (third-party HTTP
JSON is the most hostile input the map reads) could blank an entire page.

Every module that writes an HTTP response body or a browser-facing WebSocket
frame serializes through this module; `tests/test_map_serving_seam_finite.py`
derives those modules from the tree and bans any call to the json module's
`dumps`/`dump` in them, however the module is bound (AST, not a regex).

Fast path: one strict `json.dumps(allow_nan=False)` — the same cost as
before for a healthy payload, byte-identical output. Only a payload that
actually carries a non-finite float pays for a scrubbed copy (the caller's
object is never mutated: snapshots are shared state). Each scrub increments
`non_finite_scrubbed_total()` — the witness `/api/status` serves as
`serving.non_finite_scrubbed` — and logs once per process at WARNING.
"""
import json
import logging
import math
import threading
from typing import Any

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_scrubbed_total = 0
_warned = False


def _scrub(v: Any) -> Any:
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _scrub(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_scrub(x) for x in v]
    return v


def dumps_str(obj: Any, **kwargs: Any) -> str:
    """`json.dumps(obj, **kwargs)`, but never a NaN/Infinity token."""
    global _scrubbed_total, _warned
    kwargs.pop("allow_nan", None)
    try:
        return json.dumps(obj, allow_nan=False, **kwargs)
    except ValueError as e:
        # Only the non-finite-float refusal is ours to absorb; a circular
        # reference is also a ValueError and must stay loud.
        if "Out of range float" not in str(e):
            raise
    out = json.dumps(_scrub(obj), allow_nan=False, **kwargs)
    with _lock:
        _scrubbed_total += 1
        first = not _warned
        _warned = True
    if first:
        logger.warning(
            "served a payload with non-finite float(s) → null (strict JSON); "
            "count: /api/status serving.non_finite_scrubbed")
    return out


def dumps_bytes(obj: Any, **kwargs: Any) -> bytes:
    """`dumps_str(...).encode("utf-8")` — the serve-site form."""
    return dumps_str(obj, **kwargs).encode("utf-8")


def non_finite_scrubbed_total() -> int:
    """SERIALIZATIONS (not responses) that carried a non-finite float since
    process start: a prebuilt geojson/directory/topology body counts once per
    cache build however often it is served; a config export counts too.
    Nothing READS this yet (no probe / TUI row) — a reader is owed (hfm #9)."""
    with _lock:
        return _scrubbed_total
