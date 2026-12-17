"""load_node_cache — the ONE reader of the gateway node cache.

REL-1 SD budget (operator 12-16, option A). Measured on moc: node_cache.json
is 2.2 MB rewritten every 300 s (~0.65 GB/day, two thirds of the gateway's
logical writes), while 1,500 of its 1,947 nodes were last heard 1-7 days ago
— a static tail rewritten every save. The writer is moving to a small HOT
sibling (``<stem>.hot.json``, nodes changed since the last full save) every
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
    #: Why an existing hot sibling was NOT overlaid (None when it was, or
    #: when there is none): its ``base`` is not the full file's ``saved_at``
    #: — another generation (a rollback leftover, or a pair torn across a
    #: full save). The full file served is self-consistent; this names it.
    hot_ignored: Optional[str] = None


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
    """``node_cache.json`` -> ``node_cache.hot.json`` (same for the web twin).
    ONE derivation for the writer and every reader (honest_failure_modes #5).

    NOT ``<stem>_hot.json`` (slice-3 Fable r1 #1): the slice-1 reader
    (0ccbb3a7) overlays that name unconditionally — no generation check — so
    after a rollback a hot file left by an unclean stop would resurrect
    evicted nodes as ``ok`` on every read. A name the previous reader never
    opens keeps a rollback safe."""
    path = Path(path)
    return path.with_name(f"{path.stem}.hot{path.suffix}")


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


def node_cache_mtime(path) -> Optional[float]:
    """Freshness-by-mtime for the node cache: the NEWER of the full file and
    its hot sibling (slice 3 must-handle c — the full file alone is up to
    the full-save interval old while the hot one is minutes old). None when
    there is no full file or it cannot be stat'ed. TOTAL, like the reader."""
    try:
        path = Path(path)
        newest = path.stat().st_mtime
    except Exception:  # noqa: BLE001 — absent/unstat-able = unknown age
        return None
    try:
        hot_m = hot_sibling(path).stat().st_mtime
    except Exception:  # noqa: BLE001 — no hot sibling: the full file's age
        return newest
    return max(newest, hot_m)


def _has_key(n) -> bool:
    """A node the overlay can match: a dict whose id is a plain str/int (a
    list id is unhashable — Fable r1 — and a bool/float id is not an id)."""
    return (isinstance(n, dict) and isinstance(n.get("id"), (str, int))
            and not isinstance(n.get("id"), bool))


def _overlay(full: dict, hot: dict) -> dict:
    """Hot entries merge onto full entries by id (hot fields win); hot-only
    ids are appended. Called only for a SAME-GENERATION pair, where each hot
    entry is the gateway's later state by construction — so no stamp
    comparison (slice-3 Fable r1 #6: a backward wall-clock step made the
    full entry look newer and hid the live one; honest_failure_modes #6)."""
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
    rns_nodes.json), overlaying its ``<stem>.hot.json`` sibling. TOTAL:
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
        try:
            hot = _read_json(hot_path)
        except FileNotFoundError:
            # Retired by a full save between the presence check and the
            # open (slice-3 Fable r1 #3): no hot file, not an unreadable one.
            _last_warned.pop(key, None)
            return NodeCacheRead("ok", full)
        # GENERATION MARKER (slice 3, Fable r1 must-handle a/b): a hot file
        # extends exactly ONE full snapshot — the writer stamps ``base`` =
        # that snapshot's ``saved_at`` and deletes hot after every full save.
        # Any other base is another generation: a rollback leftover (would
        # resurrect evicted nodes as ``ok``) or a pair torn across a full
        # save. Exact string identity, never a time comparison (#6: Pi
        # clocks step). The full file is self-consistent; serve it, say why.
        base, full_saved = hot.get("base"), full.get("saved_at")
        if not isinstance(base, str) or base != full_saved:
            _last_warned.pop(key, None)
            why = (f"hot sibling base {base!r} != full saved_at "
                   f"{full_saved!r} (another generation)")
            logger.debug(f"node cache {path}: {why}; not overlaid")
            return NodeCacheRead("ok", full, hot_ignored=why)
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
