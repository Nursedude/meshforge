"""load_node_cache — the ONE reader of the gateway node cache.

REL-1 SD budget (operator 12-16, option A). Measured on moc: node_cache.json
is 2.2 MB rewritten every 300 s (~0.65 GB/day, two thirds of the gateway's
logical writes), while 1,500 of its 1,947 nodes were last heard 1-7 days ago
— a static tail rewritten every save. The writer is moving to a small HOT
sibling (``<stem>_hot.json``, nodes changed since the last full save) every
300 s and the full file every 1800 s. A reader that read only the full file
would see last_seen up to 30 min stale, and one consumer judges a verdict on
it (the LXMF propagation-node probe). So every reader comes here, and this
overlays hot on full.

States (honest_failure_modes #1/#2 — empty is never "no nodes"):

* ``ok``         — full file read (hot overlaid if present).
* ``absent``     — no full file. Hot alone is not a cache: the writer always
  lays the full file down first, so hot-without-full is a torn install.
* ``unreadable`` — the full file exists but cannot be read or parsed.
  ``data`` is None — the caller holds, never renders "0 nodes".
* ``degraded``   — full file read, but the hot sibling exists and could not
  be read. ``data`` is the full file (real, possibly up to the full-save
  interval stale); ``hot_error`` says why. Never reported as ``ok`` — a
  verdict-making reader HOLDS on it (operator 12-16).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from utils.paths import path_present

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NodeCacheRead:
    state: str
    data: Optional[dict]
    hot_error: Optional[str] = None
    #: Why the FULL file is unreadable (None otherwise). ``corrupt`` is True
    #: only for a parse failure — the gateway backs a corrupt cache up to
    #: .json.bak, but must never move a file it merely could not open (EIO,
    #: EACCES are not corruption).
    error: Optional[str] = None
    corrupt: bool = False


def _read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, list):
        # Legacy bare-list shape: the map collectors always tolerated it.
        return {"nodes": data}
    if not isinstance(data, dict):
        raise ValueError(f"top level is {type(data).__name__}, not an object")
    nodes = data.get("nodes")
    # A MISSING key is tolerated (readers always did); an explicit null or
    # any non-list is wrong-SHAPED (honest_failure_modes #3, Fable r2).
    if "nodes" in data and not isinstance(nodes, list):
        # Fable r1: {"nodes": 5} parsed fine and then raised inside the
        # overlay — out of load_node_cache and the gateway constructor. A
        # wrong SHAPE is unreadable, exactly like a torn file.
        raise ValueError(f"'nodes' is {type(nodes).__name__}, not a list")
    return data


def hot_sibling(path) -> Path:
    """``node_cache.json`` -> ``node_cache_hot.json`` (same for the web twin).
    ONE derivation for the writer and every reader (honest_failure_modes #5)."""
    path = Path(path)
    return path.with_name(f"{path.stem}_hot{path.suffix}")


def parse_epoch(val) -> Optional[float]:
    """THE timestamp parser for node-cache stamps (ISO string or epoch
    number) — imported by every consumer that judges on one, never copied
    (Fable r3). None for anything that is not a finite time: garbage, bool,
    overflow, NaN/Infinity, out-of-range dates."""
    if isinstance(val, bool):
        return None
    try:
        if isinstance(val, (int, float)):
            ts = float(val)
        elif isinstance(val, str):
            ts = _dt.datetime.fromisoformat(val).timestamp()
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None             # garbled / 400-digit / out-of-range: not a time
    return ts if math.isfinite(ts) else None    # NaN/Infinity are not times


def _has_key(n) -> bool:
    """A node the overlay can match: a dict whose id is a plain str/int (a
    list id is unhashable — Fable r1 — and a bool/float id is not an id)."""
    return (isinstance(n, dict) and isinstance(n.get("id"), (str, int))
            and not isinstance(n.get("id"), bool))


def _overlay(full: dict, hot: dict) -> dict:
    """Hot entries replace full entries by id when their last_seen is not
    older; hot-only ids are appended. An unparseable hot stamp never
    displaces a parseable full one (a forged/garbled stamp is not newer)."""
    merged = dict(full)
    nodes = [n for n in (full.get("nodes") or [])]
    index = {n["id"]: i for i, n in enumerate(nodes) if _has_key(n)}
    for h in hot.get("nodes") or []:
        if not _has_key(h):
            continue            # per-entry garbage is skipped, never fatal
        i = index.get(h["id"])
        if i is None:
            index[h["id"]] = len(nodes)
            nodes.append(h)
            continue
        hot_ts, full_ts = parse_epoch(h.get("last_seen")), parse_epoch(nodes[i].get("last_seen"))
        if hot_ts is not None and (full_ts is None or hot_ts >= full_ts):
            # Fable r2: MERGE, never replace — a hot entry missing a field
            # ('network') replaced the full dict and the gateway restore
            # aborted on it (0 of 5 nodes). Hot fields win, full fields stay.
            nodes[i] = {**nodes[i], **h}
    merged["nodes"] = nodes
    hot_saved, full_saved = parse_epoch(hot.get("saved_at")), parse_epoch(full.get("saved_at"))
    if hot_saved is not None and (full_saved is None or hot_saved > full_saved):
        merged["saved_at"] = hot["saved_at"]
    return merged


#: Last failure WARNed per path (Fable r3): the LXMF probe and the map
#: collectors read every tick, so a degraded file would WARN on every read —
#: journal volume in exactly the state an SD-budget slice must stay quiet in.
#: WARN once per distinct failure; a clean read re-arms it. The returned
#: state is the per-read witness; the log is the operator's first sighting.
_last_warned: dict = {}


def _warn_once(key: str, message: str) -> None:
    if _last_warned.get(key) != message:
        _last_warned[key] = message
        logger.warning(message)


def load_node_cache(path) -> NodeCacheRead:
    """Read the node cache at ``path`` (node_cache.json or its web twin
    rns_nodes.json), overlaying its ``<stem>_hot.json`` sibling. TOTAL:
    never raises, whatever it is handed (Fable r1/r2/r3)."""
    key = repr(path)
    try:
        path = Path(path)
        if not path_present(path):
            return NodeCacheRead("absent", None)
        full = _read_json(path)
    except Exception as e:  # noqa: BLE001 — TOTAL by design, see below
        # The seam never raises (Fable r1 + r2, the SAME defect kind twice:
        # a pathological file — wrong shape, then 50 000-deep nesting →
        # RecursionError — escaped into the gateway constructor). Enumerating
        # exception types lost twice; any failure to read IS "unreadable".
        _warn_once(key, f"node cache {path} unreadable ({type(e).__name__}: {e})")
        return NodeCacheRead("unreadable", None,
                             error=f"{type(e).__name__}: {e}",
                             corrupt=isinstance(e, json.JSONDecodeError))
    try:
        hot_path = hot_sibling(path)
        if not path_present(hot_path):
            _last_warned.pop(key, None)
            return NodeCacheRead("ok", full)
        hot = _read_json(hot_path)
        # Inside the try as DEFENSE IN DEPTH only: every input Fable r1 found
        # crashing the overlay is now rejected upstream (shape check, parse_epoch,
        # _has_key), so no known input reaches an exception here — a mutant
        # moving this line out SURVIVES the suite (measured 12-17). If a new
        # one is found, it reads DEGRADED instead of crashing the gateway.
        merged = _overlay(full, hot)
    except Exception as e:  # noqa: BLE001 — TOTAL by design (see the full read)
        # Witness (honest_failure_modes #9): the state itself is the signal
        # the caller surfaces; the log line names which file and why.
        _warn_once(key, f"node cache hot sibling of {path} unreadable "
                        f"({type(e).__name__}: {e}); serving the full file as DEGRADED")
        return NodeCacheRead("degraded", full, hot_error=f"{type(e).__name__}: {e}")
    _last_warned.pop(key, None)
    return NodeCacheRead("ok", merged)
