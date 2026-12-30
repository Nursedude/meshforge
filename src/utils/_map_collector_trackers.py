"""Tracker/MQTT/cache-file node sources for the map data collector.

Extracted from map_data_collector.py for file size compliance (CLAUDE.md #6).
Pure code motion — no behavior change.

Expects the following on the host class (MapDataCollector):
- self._record_diagnostic(...): per-source diagnostics recorder
- self._nodes_without_position: position-less node sidebar list
- self._cache_dir: cache directory Path
- self.get_node_cache_max_age_seconds() / self.get_rns_cache_max_age_seconds()
- self._node_cache_to_feature(...) / self._rns_cache_to_feature(...)
  (from RNSDataCollectorMixin)
"""

import json
import logging
import time
from pathlib import Path
from typing import Dict, List

from utils._map_collector_config import _ONLINE_FUTURE_SKEW_TOLERANCE_S
from utils.node_cache_reader import load_node_cache
from utils.paths import NODE_CACHE_REL
from utils.stamp_age import FUTURE_SLOP_S, fmt_secs

#: The MQTT cache fallback serves a file only when its mtime age is in
#: [-MQTT_CACHE_FUTURE_SLOP_S, MQTT_CACHE_FRESH_S). An mtime further ahead is a
#: clock artifact (RTC-less box, clock came back behind the file) — a negative
#: age passed ``age < 300`` and served it as fresh (review 12-17, hfm #6).
#: The slop is utils.stamp_age's (one constant, hfm #5); the node_cache and
#: rns cache age gates below use the same lower bound (12-18).
MQTT_CACHE_FRESH_S = 300.0
MQTT_CACHE_FUTURE_SLOP_S = FUTURE_SLOP_S
#: A connected broker that brought nothing for this long is not a witness: the
#: radio behind it may be dead (review 2026-12-30). The firmware's own window
#: for "node online" (map_data_collector.FIRMWARE_ONLINE_WINDOW_S, test-pinned).
MQTT_SILENT_S = 2 * 60 * 60.0

#: Paths whose future-mtime refusal was already logged; re-armed by a sane
#: read so the journal gets one WARNING per episode, not one per collect.
_FUTURE_WARNED: set = set()


def _future_mtime(path, age: float) -> bool:
    """True when ``path``'s mtime is ahead of the clock beyond the slop.

    A negative age passed ``age < max_age`` and served node_cache.json /
    rns_nodes.json as fresh after the box clock came back behind the file
    (hfm #6, 12-18). Refused with one WARNING per episode (hfm #9)."""
    key = str(path)
    if age < -FUTURE_SLOP_S:
        if key not in _FUTURE_WARNED:
            _FUTURE_WARNED.add(key)
            logger.warning(
                "%s mtime is %s in the future — box clock went backward? "
                "Not served until the clock catches up (clock artifact).",
                key, fmt_secs(-age))
        return True
    _FUTURE_WARNED.discard(key)
    return False


class _CacheUnreadable(Exception):
    """The node-cache seam returned no data (torn or unopenable full file)."""


logger = logging.getLogger(__name__)


def _hub():
    """Return the import hub module (utils.map_data_collector).

    Lazy on purpose: the moved methods must resolve module globals
    (``get_node_tracker``, ``get_local_subscriber``, ``get_real_user_home``)
    through the hub at call time so existing test patch targets on
    ``utils.map_data_collector.*`` keep applying to this extracted code.
    The import is deferred because the hub imports this module at top
    level (circular otherwise).
    """
    from utils import map_data_collector
    return map_data_collector


def tracker_diagnostic(tracked, served_pos, dropped_pos, listed, dropped_listed, window_h):
    """(reason_if_zero, notes) for the unified-tracker source — ONE function
    of the counts (TRACKER-FORGET r3: the note was wrong TWICE in branches
    nobody enumerated — "nothing current" beside 543 listed entries, then
    "0 have GPS" when the GPS records were dropped for age). Every phrase is
    a claim about what THIS reader served; tests/test_map_tracker_snapshot_age
    checks it over the full count table. reason None = "ok" (served GPS).

    tracked        nodes in the tracker (incl. position-less Meshtastic, which
                   the HTTP collector serves — never counted here)
    served_pos     positioned features served       dropped_pos     ... dropped for age
    listed         position-less entries listed      dropped_listed  ... dropped for age
    """
    if not tracked:
        return "no_data", "unified tracker empty — no peers known to this box"
    dropped = dropped_pos + dropped_listed
    dn = (f"; {dropped} older than {window_h:g} h dropped (node_cache_max_age_hours)"
          if dropped else "")
    if served_pos:
        return None, f"{tracked} tracked total{dn}"
    if not listed and dropped:
        return "no_data", f"{tracked} tracked, this reader serves nothing current{dn}"
    if dropped_pos:
        return "no_positions", f"{tracked} tracked, 0 current with GPS{dn}"
    return "no_positions", f"{tracked} tracked nodes, 0 have GPS{dn}"


def _age_label(heard) -> str:
    """An epoch as the map's age text; 0 = "unknown"."""
    if not heard:
        return "unknown"
    age = max(0, int(time.time() - heard))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if age >= size:
            return f"{age // size}{unit} ago"
    return f"{age}s ago"


class TrackerDataCollectorMixin:
    """UnifiedNodeTracker, MQTT subscriber, and cache-file sources for MapDataCollector."""

    def _normalize_meshtastic_props(self, props: Dict) -> None:
        """ONE rule for a Meshtastic marker from a non-radio source (2026-11-08):
        the canonical ``!xxxxxxxx`` id (H15) and is_online re-judged from the
        node's own heard time with the map's window (firmware's 2 h). The
        tracker / MQTT subscriber / node cache each judged by their OWN window
        (15 min). No heard time -> never online: a cache is not evidence.
        ``last_seen`` is rewritten from the same time: the source's text may
        age a merge stamp ("0s ago" beside "Not heard in 2 h")."""
        if not isinstance(props, dict) or (props.get("network") or "").lower() != "meshtastic":
            return
        if props.get("id") in (None, ""):
            return  # id-less: the collect drops it; never mint an 'unknown' key (review r3)
        props["id"] = self._canonical_meshtastic_id(props.get("id"), 0)
        heard = self._heard_epoch(props.get("last_heard"))
        props["last_heard"] = heard or 0
        props["is_online"] = self._is_node_online(heard, source="meshtastic")
        props["last_seen"] = _age_label(heard)

    def _heard_epoch(self, stamp) -> float:
        """``stamp`` as an epoch a node can have been heard at, else 0.0 (not a
        time, or in the future; milliseconds land there too)."""
        heard = self._coerce_epoch(stamp)
        ahead = _ONLINE_FUTURE_SKEW_TOLERANCE_S
        return heard if 0 < heard <= time.time() + ahead else 0.0

    def _merge_heard(self, held: Dict, other: Dict) -> bool:
        """Freshness moves as ONE unit: the most recently heard copy supplies
        last_heard, is_online AND the last_seen text; True if ``other`` did.
        Moving only the first two served "199d ago" beside is_online=True
        (2026-11-04; twin of the cross_protocol_collapse fix, hfm #5). An
        impossible time never wins and never blocks a valid one."""
        heard = self._heard_epoch(other.get("last_heard"))
        if heard <= self._heard_epoch(held.get("last_heard")):
            return False
        held["last_heard"] = heard
        if "is_online" in other:
            held["is_online"] = other["is_online"]
        # A placeholder ("unknown"/"cached") is not a reading (review r1 F5):
        # the instant stands in, never the old copy's text.
        text = other.get("last_seen")
        held["last_seen"] = heard if text in (None, "", "unknown", "cached") else text
        return True

    def _place(self, features: Dict[str, Dict], f: Dict, replace: bool = False) -> None:
        """Add a source's feature. The first source wins (``replace``: this one
        does), except a Meshtastic node's hearing: the freshest wins. The map's
        tracker is a snapshot, so a later source may have heard it since."""
        props = f["properties"]
        fid = props.get("id", "")
        if not fid:
            return
        held = features.get(fid)
        if held is None:
            features[fid] = f
            return
        winner, other = (f, held) if replace else (held, f)
        if winner["properties"].get("network") == other["properties"].get("network") == "meshtastic":
            self._merge_heard(winner["properties"], other["properties"])
        features[fid] = winner

    def _collect_unified_tracker(self) -> List[Dict]:
        """Collect nodes from the UnifiedNodeTracker singleton.

        The UnifiedNodeTracker is the richest data source — it merges nodes from
        RNS path table, meshtasticd, and the gateway bridge into a unified view.
        This is the same data the Topology view displays.

        Also appends non-Meshtastic nodes WITHOUT position (primarily MeshCore —
        its advertisements carry no GPS) to self._nodes_without_position, so the
        map UI can render them as a sidebar list and operators can assign
        positions via map_settings.json meshcore_positions.

        Returns:
            List of GeoJSON features for nodes with valid positions.
        """
        try:
            tracker = _hub().get_node_tracker()
            all_nodes = tracker.get_all_nodes()
            geojson = tracker.to_geojson()
            features = geojson.get("features", [])

            # TRACKER-FORGET slice 1 (2026-11-21, MEASURED on the lab manager box): the
            # map's singleton is constructed, never started — it serves the
            # node_cache.json snapshot it loaded (there: saved 2026-08-03, 236
            # positioned records all >180 d, tagged local_radio below). The
            # file reader for the SAME artifact refuses a file older than
            # get_node_cache_max_age_seconds(); this reader shares that ONE
            # window per node (hfm #5) and counts what it drops (hfm #9).
            # Unknown age is held, never dropped (hfm #2).
            window_s = self.get_node_cache_max_age_seconds()
            now = time.time()

            def _too_old(epoch) -> bool:
                # MAP-H H4 (11-24): ONE coercion with _is_node_online
                # (_coerce_epoch: numeric/ISO strings parse; bool/None/junk
                # -> 0). <= 0 is a SENTINEL (`last_heard or 0`), not an age:
                # unknown, held, never counted stale. NaN/±inf/10**400 are
                # 0.0 too (finite_stamp.finite, 12-18) → held by the same
                # sentinel; a finite FUTURE stamp gives a negative age and is held
                # (fail open on a behind clock — test_future_stamp_is_held;
                # _is_node_online differs there).
                e = self._coerce_epoch(epoch)
                return e > 0 and now - e > window_s

            def _seen(f):
                # the tracker's own stamp, as before: a Meshtastic feature's
                # last_heard is its real hearing (2026-12-21), a different age
                props = f.get("properties") or {}
                return props.pop("last_seen_epoch", props.get("last_heard"))

            kept = [f for f in features if not _too_old(_seen(f))]
            dropped_pos = len(features) - len(kept)
            dropped_listed = 0
            features = kept

            if features:
                # Enrich with additional properties the map expects
                for f in features:
                    props = f.get("properties", {})
                    if "via_mqtt" not in props:
                        props["via_mqtt"] = False
                    if "hardware" not in props:
                        props["hardware"] = ""
                    if "role" not in props:
                        props["role"] = ""
                    if "source" not in props:
                        props["source"] = "unified_tracker"
                    # Tier-aware tagging for the directory (Issue #49):
                    # the unified tracker mixes RNS + Meshtastic; route
                    # each by its protocol so retention applies correctly.
                    if not props.get("source_origin"):
                        net = (props.get("network") or "").lower()
                        if net == "meshtastic":
                            props["source_origin"] = "local_radio"
                        elif net == "rns":
                            props["source_origin"] = "rns_path_table"
                        else:
                            # MeshCore via tracker is local-RX (gateway bridge);
                            # everything else falls into local_radio bucket.
                            props["source_origin"] = "local_radio"

            # Capture non-Meshtastic nodes without position. Meshtastic's own
            # no-GPS nodes are handled by _collect_via_http (richer data available there);
            # for MeshCore/RNS/etc. the tracker is the only source.
            with_pos_ids = {n.id for n in tracker.get_nodes_with_position()}
            listed = 0   # position-less entries THIS reader kept (the all-stale note's other half)
            for node in all_nodes:
                if node.id in with_pos_ids:
                    continue
                if node.network == "meshtastic":
                    continue  # handled by HTTP collector
                ls = getattr(node, "last_seen", None)
                if ls is not None and hasattr(ls, "timestamp") and _too_old(ls.timestamp()):
                    dropped_listed += 1
                    continue
                try:
                    last_seen = node.get_age_string() if hasattr(node, "get_age_string") else None
                except Exception:
                    last_seen = None
                listed += 1
                self._nodes_without_position.append({
                    "id": node.id,
                    "name": getattr(node, "name", node.id),
                    "network": node.network,
                    "is_online": getattr(node, "is_online", False),
                    "last_seen": last_seen,
                    # MAP-H H4a: same origin rule as the positioned tracker
                    # features above — untagged lost every federation merge.
                    "source_origin": ("rns_path_table" if node.network == "rns"
                                      else "local_radio"),
                })

            self._tracker_stale_dropped = dropped_pos + dropped_listed
            reason, notes = tracker_diagnostic(
                len(all_nodes), len(features), dropped_pos, listed, dropped_listed,
                window_s / 3600)
            self._record_diagnostic(
                "unified_tracker",
                attempted=len(all_nodes),
                yielded=len(features),
                reason_if_zero=reason,
                notes=notes,
            )
            return features

        except Exception as e:
            logger.debug(f"UnifiedNodeTracker collection error: {e}")
            self._tracker_stale_dropped = None   # unobservable this cycle, never 0
            self._record_diagnostic(
                "unified_tracker",
                attempted=0,
                yielded=0,
                reason_if_zero="unreachable",
                notes=str(e)[:200],
            )
            return []

    def _collect_mqtt(self) -> List[Dict]:
        """Collect nodes from MQTT subscriber if available.

        Tries the live subscriber singleton first (best data, includes sensors),
        then falls back to cached GeoJSON file.
        """
        live_connected = False
        have_subscriber = False
        live_features: List[Dict] = []
        # Try live subscriber first (has real-time sensor data)
        try:
            subscriber = _hub().get_local_subscriber()
            have_subscriber = subscriber is not None
            if subscriber.is_connected():
                live_connected = True
                geojson = subscriber.get_geojson()
                live_features = geojson.get("features", [])
                silent = subscriber.silent_for_s()
                if silent > MQTT_SILENT_S:
                    self._record_diagnostic(
                        "mqtt",
                        attempted=len(live_features),
                        yielded=len(live_features),
                        reason_if_zero="stale_cached",
                        notes=f"broker connected, nothing heard for {silent / 3600:.1f} h",
                    )
                    return live_features
                if live_features:
                    logger.debug(f"MQTT live: {len(live_features)} nodes with position")
                    self._record_diagnostic(
                        "mqtt",
                        attempted=len(live_features),
                        yielded=len(live_features),
                        notes="live subscriber",
                    )
                    return live_features
        except Exception as e:
            logger.debug(f"MQTT live collection error: {e}")

        # Fallback: cached MQTT node file
        try:
            mqtt_cache = self._cache_dir / "mqtt_nodes.json"
            if mqtt_cache.exists():
                age = time.time() - mqtt_cache.stat().st_mtime
                if -MQTT_CACHE_FUTURE_SLOP_S <= age < MQTT_CACHE_FRESH_S:
                    with open(mqtt_cache) as f:
                        data = json.load(f)
                    if data.get("type") == "FeatureCollection":
                        cached = data.get("features", [])
                        self._record_diagnostic(
                            "mqtt",
                            attempted=len(cached),
                            yielded=len(cached),
                            notes=f"cached ({int(age)}s old)",
                        )
                        return cached
        except Exception as e:
            logger.debug(f"MQTT cache collection error: {e}")

        # H12 r2 (Fable F3): connected-but-empty ANSWERED (no_data); a subscriber
        # that exists but is not connected is a DOWN broker (unreachable), not
        # "off by design"; only no subscriber at all is not_configured.
        if live_connected:
            reason, note = "no_data", "live subscriber connected, no nodes with position"
        elif have_subscriber:
            reason, note = "unreachable", "subscriber not connected to the broker and no fresh cache"
        else:
            reason, note = "not_configured", "no MQTT subscriber on this box and no fresh cache"
        self._record_diagnostic("mqtt", attempted=0, yielded=0,
                                reason_if_zero=reason, notes=note)
        return []

    def _collect_node_tracker(self) -> List[Dict]:
        """Collect nodes from UnifiedNodeTracker cache files."""
        features = []

        # Check node_cache.json
        cache_path = _hub().get_real_user_home() / NODE_CACHE_REL

        if cache_path.exists():
            try:
                age = time.time() - cache_path.stat().st_mtime
                max_age = self.get_node_cache_max_age_seconds()
                if _future_mtime(cache_path, age):
                    pass   # clock artifact — not served, witnessed once
                elif age < max_age:  # Configurable, default 48 hours
                    cache = load_node_cache(cache_path)   # + hot overlay (REL-1 SD)
                    if cache.data is None:
                        raise _CacheUnreadable(cache.error or cache.state)
                    data = cache.data

                    # Count nodes for logging
                    total_nodes = 0
                    if isinstance(data, list):
                        total_nodes = len(data)
                        for node in data:
                            feature = self._node_cache_to_feature(node)
                            if feature:
                                features.append(feature)
                    elif isinstance(data, dict) and "nodes" in data:
                        total_nodes = len(data["nodes"])
                        for node in data["nodes"]:
                            feature = self._node_cache_to_feature(node)
                            if feature:
                                features.append(feature)
                    elif isinstance(data, dict):
                        # Dict without "nodes" key - log for debugging
                        logger.debug(f"node_cache.json has dict format without 'nodes' key: {list(data.keys())}")

                    if features:
                        logger.debug(f"node_cache: {len(features)}/{total_nodes} nodes with position")
                else:
                    # Cache too old
                    age_hours = age / 3600
                    max_hours = max_age / 3600
                    logger.debug(f"node_cache.json too old: {age_hours:.1f}h > {max_hours:.1f}h max")
            except _CacheUnreadable as e:
                logger.warning(f"node_cache.json unreadable: {e}")
            except PermissionError as e:
                logger.warning(f"node_cache.json permission denied: {e}")
            except Exception as e:
                logger.debug(f"Node cache read error: {e}")
        else:
            logger.debug(f"node_cache.json not found at: {cache_path}")

        # Check RNS nodes cache (operator-owned; shared path via the writer)
        from utils.paths import MeshForgePaths
        rns_cache = MeshForgePaths.rns_nodes_cache_path()
        if rns_cache.exists():
            rns_count = 0
            try:
                age = time.time() - rns_cache.stat().st_mtime
                max_age = self.get_rns_cache_max_age_seconds()
                if _future_mtime(rns_cache, age):
                    pass   # clock artifact — not served, witnessed once
                elif age < max_age:  # Configurable, default 1 hour
                    cache = load_node_cache(rns_cache)    # + hot overlay (REL-1 SD)
                    if cache.data is None:
                        raise _CacheUnreadable(cache.error or cache.state)
                    data = cache.data

                    # Handle both list and dict-with-nodes format
                    nodes_list = []
                    if isinstance(data, list):
                        nodes_list = data
                    elif isinstance(data, dict) and "nodes" in data:
                        nodes_list = data["nodes"]

                    for node in nodes_list:
                        feature = self._rns_cache_to_feature(node)
                        if feature:
                            features.append(feature)
                            rns_count += 1

                    if rns_count:
                        logger.debug(f"rns_cache: {rns_count}/{len(nodes_list)} nodes with position")
                else:
                    age_mins = age / 60
                    max_mins = max_age / 60
                    logger.debug(f"RNS cache too old: {age_mins:.0f}m > {max_mins:.0f}m max")
            except Exception as e:
                logger.debug(f"RNS cache read error: {e}")

        return features
