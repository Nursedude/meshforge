"""Tracer-fire drilldown data layer.

Each tracer fire writes a per-fire JSON to
``~/.local/state/meshforge/tracer/tracer-<unix>.json``. Format
(schema_version=1) carries the firing host's ``self_short`` plus a
``results`` list, one entry per peer. The lab rollup aggregates these
across the fleet via ssh + cat; this module reads ONE host's tracer
state for the dashboard drilldown surface.

The dashboard's Federation Round-Trip table shows aggregate stats
per (src, dst) pair. Click a cell → fetch this module's data for
the corresponding direction → expand a table of the recent fires.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _operator_home() -> Optional[Path]:
    """Mirror of fleet_snapshot._operator_home.

    Reuses the same root-daemon→operator-uid resolution so the
    dashboard's drilldown works regardless of whether the map daemon
    runs as the operator user or as root. Kept local rather than
    imported to avoid a circular dep with fleet_snapshot.
    """
    if os.geteuid() != 0:
        from utils.paths import get_real_user_home
        return get_real_user_home()
    try:
        from utils.fleet_test_runner import _find_operator_user
    except ImportError:
        return None
    op = _find_operator_user()
    if op is None:
        return None
    op_uid, _ = op
    try:
        import pwd
        return Path(pwd.getpwuid(op_uid).pw_dir)
    except (KeyError, ImportError, OSError):
        return None


def _tracer_dir() -> Optional[Path]:
    """Resolve the directory where this host's tracer fires live.

    Honors ``XDG_STATE_HOME`` like the rest of the lab tooling.
    Returns ``None`` when the operator home can't be resolved.
    """
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "meshforge" / "tracer"
    home = _operator_home()
    if home is None:
        return None
    return home / ".local" / "state" / "meshforge" / "tracer"


def _parse_fire_file(path: Path) -> Optional[Dict[str, Any]]:
    """Parse one tracer-<unix>.json file. Returns ``None`` on any
    error so callers can skip silently — a single bad file shouldn't
    poison the drilldown."""
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    # Minimum shape sanity check — schema_version + fire_at_unix +
    # results list. Skip rather than crash if a future format change
    # ships before this module updates.
    if not isinstance(data.get("results"), list):
        return None
    if not isinstance(data.get("fire_at_unix"), (int, float)):
        return None
    return data



# ---------------------------------------------------------------------------
# Trust split for the path-at-timeout witness (2026-12-01). rnsd's
# str(interface) carries addresses for every IP interface (RNS
# TCPInterface.py:456, TCPServerInterface, BackboneInterface, UDPInterface,
# AutoInterfacePeer) and I2PInterfacePeer names its peer. The journal (local,
# trust-gated /fleet/logs) keeps it raw; everything here -- the state JSON
# and the un-gated /fleet/tracer-fires -- carries only the RNS TYPE (from
# this closed list; anything else is "?") plus a tag keyed by a per-box
# secret, so legs stay distinguishable and no name or address leaves.
# ---------------------------------------------------------------------------

RNS_IFACE_TYPES = frozenset({
    "TCPInterface", "TCPServerInterface", "BackboneInterface", "UDPInterface",
    "AutoInterface", "AutoInterfacePeer", "I2PInterface", "I2PInterfacePeer",
    "KISSInterface", "AX25KISSInterface", "SerialInterface", "RNodeInterface",
    "RNodeMultiInterface", "PipeInterface", "LocalInterface", "Shared Instance",
    "WeaveInterface", "WeaveInterfacePeer",
})
IFACE_TAG_HEX = 6
_TAG = re.compile(r"[0-9a-f]{%d}|\?" % IFACE_TAG_HEX)
# The writer's own field shapes (lab.lxmf_tracer.describe_path). The reader
# REBUILDS a fragment from these alone -- anything else is replaced, never
# passed (review r1: a character-class "already public" test dropped digit-
# bearing types and let non-RNS names through).
_HOPS = re.compile(r"\d+|\?")
_VIA = re.compile(r"[0-9a-f]{1,8}|\?")
_LEARNED = re.compile(r"\d+|\?|clock\?")
_EXPIRES = re.compile(r"\d+|\?|expired:\d+s_ago")
_UNKNOWN = re.compile(r"path=UNKNOWN \((?:answer )?[A-Za-z_][A-Za-z0-9_]*\)")


def _iface_type(raw: str) -> str:
    i = raw.find("[")
    kind = raw[:i] if i > 0 else ""
    return kind if kind in RNS_IFACE_TYPES else "?"


def public_iface(raw: Any, key: Optional[bytes]) -> str:
    """``Type#tag`` for rnsd's ``str(interface)`` -- never its name or address.

    The tag is HMAC-SHA256 under THIS box's secret: same leg, same tag; no
    key, no tag (``#?``) -- never an unkeyed hash, which an IPv4 interface
    string would make brute-forceable."""
    if not isinstance(raw, str):
        return "?"
    kind = _iface_type(raw)
    if not key:
        return "%s#?" % kind
    tag = hmac.new(key, raw.encode("utf-8", "surrogatepass"),
                   hashlib.sha256).hexdigest()[:IFACE_TAG_HEX]
    return "%s#%s" % (kind, tag)


def _vouched_iface(value: str) -> str:
    """An iface value this reader can vouch for: an allowlisted RNS type (or
    ``?``) + a well-formed tag. Anything else -> ``Type#?``."""
    kind, sep, tag = value.rpartition("#")
    if sep and (kind in RNS_IFACE_TYPES or kind == "?") and _TAG.fullmatch(tag):
        return value
    return "%s#?" % _iface_type(value)


def relabel_fragment(fragment: Any) -> Optional[str]:
    """The witness fragment as this un-gated reader may serve it -- REBUILT
    from the writer's known fields, each matched whole; nothing passes raw.

    ``path=absent`` and ``path=UNKNOWN (<ExceptionName>)`` pass as is. A path
    entry is ``hops= via= iface= learned_s_ago= expires_in_s=``: the iface
    value runs from the FIRST `` iface=`` to the LAST `` learned_s_ago=`` (a
    name can embed either token) and is vouched for or relabelled (records
    written before 2026-12-01 carry the raw string); any other field that is
    not its known shape reads ``?``. Anything else, or a non-string: dropped."""
    if not isinstance(fragment, str):
        return None
    if fragment == "path=absent" or _UNKNOWN.fullmatch(fragment):
        return fragment
    head, sep, rest = fragment.partition(" iface=")
    if not sep:
        return None
    m = re.fullmatch(r"hops=(\S*) via=(\S*)", head)
    hops, via = (m.group(1), m.group(2)) if m else ("?", "?")
    hops = hops if _HOPS.fullmatch(hops) else "?"
    via = via if _VIA.fullmatch(via) else "?"
    value, sep2, tail = rest.rpartition(" learned_s_ago=")
    if not sep2:
        return "hops=%s via=%s iface=%s" % (hops, via, _vouched_iface(rest))
    m = re.fullmatch(r"(\S*) expires_in_s=(\S*)", tail)
    learned, expires = (m.group(1), m.group(2)) if m else ("?", "?")
    learned = learned if _LEARNED.fullmatch(learned) else "?"
    expires = expires if _EXPIRES.fullmatch(expires) else "?"
    return "hops=%s via=%s iface=%s learned_s_ago=%s expires_in_s=%s" % (
        hops, via, _vouched_iface(value), learned, expires)

def get_recent_fires(
    *,
    peer: str,
    since_unix: float,
    limit: int = 60,
) -> Dict[str, Any]:
    """Return this host's tracer fires targeting ``peer`` since
    ``since_unix``, newest-first.

    Output shape (one element per fire):
    ``{"fire_at_unix": float, "fire_at_iso": str, "self_short": str,
       "result": "ok"|"fail"|..., "rtt_ms": int|None, "seq": int}``

    ``limit`` caps the list so an operator clicking a stale cell
    doesn't pull 1000 fires. The cap is enforced after time-window
    filtering, newest first.

    Empty list when the tracer dir doesn't exist (host runs no
    tracer) or when no matching entries fall in the window. Returns
    a dict carrying ``fires`` + ``host`` + ``peer`` + ``since_unix``
    so the response is self-describing.
    """
    tracer_dir = _tracer_dir()
    host = _self_short_default()
    payload: Dict[str, Any] = {
        "host": host,
        "peer": peer,
        "since_unix": since_unix,
        "fires": [],
        "fires_total_seen": 0,
    }
    if tracer_dir is None or not tracer_dir.is_dir():
        payload["reason"] = "no_tracer_dir"
        return payload

    fires: List[Dict[str, Any]] = []
    seen = 0
    for fp in tracer_dir.iterdir():
        if not fp.name.startswith("tracer-") or not fp.name.endswith(".json"):
            continue
        # Cheap pre-filter from the filename: tracer-<unix>.json. If
        # the stem ts is before `since_unix - 30s` skip — saves
        # a json.load on the cold half of the directory. The 30s
        # buffer handles drift between filename and the actual
        # fire_at_unix recorded inside.
        stem = fp.stem  # "tracer-<unix>"
        try:
            file_unix = float(stem.split("-", 1)[1])
        except (IndexError, ValueError):
            file_unix = None
        if file_unix is not None and file_unix < since_unix - 30:
            continue

        data = _parse_fire_file(fp)
        if data is None:
            continue
        seen += 1
        fire_at = float(data["fire_at_unix"])
        if fire_at < since_unix:
            continue
        for r in data["results"]:
            if not isinstance(r, dict):
                continue
            if r.get("peer") != peer:
                continue
            fires.append({
                "fire_at_unix": fire_at,
                "fire_at_iso": data.get("fire_at_iso"),
                "self_short": data.get("self_short") or host,
                "seq": r.get("seq"),
                "result": r.get("result"),
                "rtt_ms": r.get("rtt_ms"),
                "path_retries_used": r.get("path_retries_used"),
                # rnsd's path entry when this fire timed out (None on ok /
                # on fires written before 2026-11-30) — names the stale leg.
                # relabelled: this endpoint is not trust-gated (2026-12-01)
                "path_at_timeout": relabel_fragment(r.get("path_at_timeout")),
            })

    fires.sort(key=lambda e: e["fire_at_unix"], reverse=True)
    payload["fires_total_seen"] = seen
    payload["fires"] = fires[:limit]
    payload["truncated"] = len(fires) > limit
    payload["classification"] = classify_peer_reachability(
        peer=peer, fires=fires,
    )
    return payload


# Cross-cycle classifier — mirrors watchdog_probes.probe_tracer_peer_unreachable
# but exposed here for /fleet/tracer-fires drilldown consumers (MA dashboard).
TRACER_PERSISTENT_CYCLES = 3


def classify_peer_reachability(
    *,
    peer: str,
    fires: List[Dict[str, Any]],
    persistent_cycles: int = TRACER_PERSISTENT_CYCLES,
) -> Dict[str, Any]:
    """Classify a peer's recent history into reachability tier.

    Mirrors Issue #65's two-tier transient/persistent pattern. Today's
    /fleet symptom (every box → moc1 reporting 100% timeout while moc1's
    echo responder was healthy) was the canonical "transient" case —
    cold-start blip the drilldown should demote rather than alarm. A
    real outage with N consecutive failed fires earns the "persistent"
    badge so operators don't have to eyeball history columns themselves.

    Returns:
        {
          "tier": "reachable" | "transient" | "persistent" | "unobservable",
          "leading_fail": <int>,       # consecutive non-ok newest-first
          "latest_result": <str|None>,
          "persistent_cycles_threshold": <int>,
        }

    ``fires`` is the same newest-first list this module builds for the
    drilldown — passing it back in avoids double-walking the dir.
    """
    if not fires:
        return {
            "tier": "reachable",
            "leading_fail": 0,
            "latest_result": None,
            "persistent_cycles_threshold": persistent_cycles,
        }

    # Rows the tracer wrote because RNS failed to initialise on the OBSERVER
    # are not evidence about this peer (same value as the probe's
    # OBSERVER_INIT_ERROR, test-pinned). Newest one blind -> say so; never
    # count them as the peer failing.
    from utils.watchdog_probes_tracer import OBSERVER_INIT_ERROR
    if fires[0].get("result") == OBSERVER_INIT_ERROR:
        real = [f for f in fires if f.get("result") != OBSERVER_INIT_ERROR]
        return {
            "tier": "unobservable",
            "leading_fail": 0,
            "latest_result": OBSERVER_INIT_ERROR,
            "latest_real_result": real[0].get("result") if real else None,
            "persistent_cycles_threshold": persistent_cycles,
        }
    fires = [f for f in fires if f.get("result") != OBSERVER_INIT_ERROR]

    # fires is newest-first.
    latest_result = fires[0].get("result")
    if latest_result == "ok":
        return {
            "tier": "reachable",
            "leading_fail": 0,
            "latest_result": "ok",
            "persistent_cycles_threshold": persistent_cycles,
        }

    leading_fail = 0
    for f in fires:
        if f.get("result") == "ok":
            break
        leading_fail += 1

    tier = "persistent" if leading_fail >= persistent_cycles else "transient"
    return {
        "tier": tier,
        "leading_fail": leading_fail,
        "latest_result": latest_result,
        "persistent_cycles_threshold": persistent_cycles,
    }


def _self_short_default() -> str:
    """Best-effort short hostname for the payload. Matches the
    convention used elsewhere in fleet_snapshot."""
    import socket
    return socket.gethostname()


def parse_query(qs: Dict[str, List[str]]) -> Tuple[Optional[str], Optional[float], Optional[int], Optional[str]]:
    """Parse query-string params for the HTTP handler.

    Returns ``(peer, since_unix, limit, error)``. On error, the first
    three are None and the fourth carries a user-facing message.
    Centralized so MF and MA handlers share the parse path.
    """
    peer_vals = qs.get("peer", [])
    peer = peer_vals[0].strip() if peer_vals else ""
    if not peer:
        return None, None, None, "peer is required"
    # Allowlist: ascii letters, digits, dash, underscore, dot.
    # Tracer peer names are friendly short hostnames; reject anything
    # that looks like a path traversal attempt or a shell escape.
    if any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_." for c in peer):
        return None, None, None, "peer name contains disallowed characters"
    if len(peer) > 64:
        return None, None, None, "peer name too long"

    since_vals = qs.get("since", [])
    try:
        since_unix = float(since_vals[0]) if since_vals else time.time() - 3600
    except (TypeError, ValueError):
        return None, None, None, "since must be a unix timestamp"
    # Clamp `since` to a 24h floor — anything older than that and the
    # drilldown isn't useful (and the tracer dir is too big to walk).
    now = time.time()
    if since_unix < now - 24 * 3600:
        since_unix = now - 24 * 3600

    limit_vals = qs.get("limit", [])
    try:
        limit = int(limit_vals[0]) if limit_vals else 60
    except (TypeError, ValueError):
        return None, None, None, "limit must be an integer"
    limit = max(1, min(limit, 200))

    return peer, since_unix, limit, None
