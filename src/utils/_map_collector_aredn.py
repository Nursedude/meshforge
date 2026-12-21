"""AREDN node collection for coverage maps.

Extracted from map_data_collector.py for file size compliance (CLAUDE.md #6).

Expects on the host class:
- self._settings: SettingsManager
- self._make_feature(...): GeoJSON feature builder
- self._is_node_online(last_heard, source): online status check
- self._record_diagnostic(...): per-source diagnostic recorder
- self._info_log_rate_limited(source, message)
- self._fetch_aredn_worldmap_nodes(): provided by PublicDataFallbackMixin
"""

import logging
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from utils.aredn import AREDNClient
from utils.timeouts import AREDN_SYSINFO_CONNECT, AREDN_SYSINFO_READ

logger = logging.getLogger(__name__)

# MAP-H H5: the neighbour walk used to be SERIAL with a hardcoded 3 s per
# neighbour (the 06-16 moc5 flap class) inside the collect's aredn budget, so
# N slow neighbours spent N x 3 s and one past the collect deadline blinded the
# whole aredn source. Now: at most AREDN_NEIGHBOR_WORKERS in flight, each on
# the shared AREDN_SYSINFO_READ, and the walk stops WAITING after
# AREDN_NEIGHBOR_WALK_BUDGET (< the 45 s collect deadline). Neighbours still
# running are abandoned (their socket timeout ends them) and COUNTED in the
# diagnostic notes — a witness, never a silent drop (honest_failure_modes #9).
AREDN_NEIGHBOR_WORKERS = 4
AREDN_NEIGHBOR_WALK_BUDGET = 2 * AREDN_SYSINFO_READ
# Workers are DAEMON threads (never joined at exit — a stop is never held by
# a dribbling neighbour). urllib's timeout is per socket op, so a neighbour
# that trickles bytes can outlive the walk; the next walk counts the
# survivors and, at this many, does not start more (no pile-up).
AREDN_NEIGHBOR_MAX_LINGERING = 2 * AREDN_NEIGHBOR_WORKERS
_WORKER_NAME = "aredn-neighbor"


def _lingering_neighbor_workers() -> int:
    return sum(1 for t in threading.enumerate()
               if t.name.startswith(_WORKER_NAME) and t.is_alive())


def _looks_like_timeout(exc: BaseException) -> bool:
    """True when ``exc`` is (or wraps) a network read/connect timeout.

    Distinguishes a REACHABLE-but-slow AREDN node (the sysinfo GET timed out)
    from a genuinely unreachable one (connection refused/reset/DNS). urllib
    surfaces a read timeout as ``socket.timeout``/``TimeoutError`` directly or
    as a ``URLError`` wrapping one; fall back to the message as a last resort.
    """
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower()


def configured_aredn_targets(settings) -> List[str]:
    """The configured AREDN nodes, names-first translated — ONE reader.

    Consumers: the map collector (``_collect_aredn``) and the TUI AREDN menu
    (``handlers/aredn.py``). They read ONE setting, so they share this
    function (honest_failure_modes #5): the TUI used to probe only the
    default ``localnode`` names and read "No AREDN node found" for a LAN-IP
    hAP the map collected (deferred tui-aredn-node-ip-ignores-config, 12-01).

    ``settings`` is anything with ``.get`` (SettingsManager or a dict) or
    None. Names-first (Arc 2): entries may be fleet aliases (AREDNClient
    accepts hostnames). A resolvable name passes through so the OS
    re-resolves per request; only a registry ip_fallback substitutes a
    different target. IP literals and a missing/broken naming registry keep
    the legacy behavior.
    """
    if not settings:
        return []
    raw = settings.get("aredn_node_ips", [])
    raw = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    # Strings only, stripped, blanks and duplicates dropped (a blank entry
    # would be probed as host ''; review 2026-12-20).
    targets: List[str] = []
    for e in raw:
        if isinstance(e, str) and e.strip() and e.strip() not in targets:
            targets.append(e.strip())
    if targets:
        try:
            from utils.fleet_naming import (connect_target,
                                            load_registry_quiet)
            naming_registry = load_registry_quiet()
            targets = [connect_target(str(e), naming_registry)[0]
                       for e in targets]
        except Exception as e:
            # naming layer is optional here (audit owns loudness) but the
            # skip leaves a witness (honest_failure_modes #9)
            logger.debug(f"AREDN naming resolution skipped: {e}")
    return targets


class ARENDataCollectorMixin:
    """Mixin providing AREDN sysinfo + worldmap collection.

    AREDN nodes report location via the sysinfo HTTP API. Local-network
    discovery (`_collect_aredn`) walks links from a reachable AREDN node;
    `_collect_aredn_worldmap` is geographic context — where AREDN nodes
    exist globally — and runs independent of the public_fallback threshold.
    """

    def _collect_aredn(self) -> List[Dict]:
        """Collect nodes from local AREDN mesh network."""
        features: List[Dict] = []
        configured_ips = configured_aredn_targets(self._settings)

        # Pass the TRANSLATED targets — the gate must probe what the client
        # will connect to. Its legacy raw-settings read left a bare alias
        # ("hap") unprobeable while the client-side name worked, so a healthy
        # node read as unreachable (two consumers of one setting, one
        # translated — honest_failure_modes #5; live-caught 2026-07-17).
        local_node_ip, gate_status = self._get_aredn_node_ip(configured_ips)
        if not local_node_ip:
            if not configured_ips:
                reason = "not_configured"
                msg = (
                    "AREDN: integration disabled (no aredn_node_ips configured). "
                    "Set aredn_node_ips=[\"10.x.y.z\", ...] in "
                    "~/.config/meshforge/map_settings.json to enable."
                )
            elif gate_status == "slow":
                # Reachable-but-slow ≠ unreachable. Don't tell the operator to
                # check power/PoE/LAN — the node answered the connection, its
                # sysinfo just exceeded the read timeout (2026-06-16 moc5 flap).
                reason = "slow_sysinfo"
                msg = (
                    f"AREDN: node(s) {configured_ips} reachable but sysinfo "
                    f"exceeded {AREDN_SYSINFO_READ}s (slow/loaded node, not down)"
                )
            else:
                reason = "unreachable"
                msg = (
                    f"AREDN: none of configured IPs {configured_ips} reachable; "
                    "check aredn_node_ips in ~/.config/meshforge/map_settings.json"
                )
            self._info_log_rate_limited("aredn", msg)
            self._record_diagnostic(
                "aredn",
                attempted=len(configured_ips),
                yielded=0,
                reason_if_zero=reason,
                notes=(f"configured: {len(configured_ips)}" if configured_ips else "no IPs configured"),
            )
            return []

        neighbors_tried = 0
        walk = None
        try:
            client = AREDNClient(local_node_ip, timeout=AREDN_SYSINFO_READ)
            local_node = client.get_node_info()

            if local_node:
                feature = self._aredn_node_to_feature(local_node)
                if feature:
                    features.append(feature)

                links = [lk for lk in local_node.links if lk.ip]
                neighbors_tried = len(links)
                walk = self._walk_aredn_neighbors(links)
                # The node's one completeness answer (H5 r3 seam); strict so
                # only an explicit False speaks.
                if getattr(local_node, "links_complete", True) is False:
                    walk["links_gap"] = str(getattr(local_node, "links_gap", "")
                                            or "link table incomplete")
                for link, neighbor_node in list(walk["read"]):
                    # Per-neighbour isolation (H5 r2 F6): one bad neighbour
                    # is counted unconvertible, never the whole source lost.
                    try:
                        neighbor_feature = self._aredn_node_to_feature(neighbor_node)
                    except Exception as e:
                        logger.debug(f"AREDN neighbor {link.ip} unconvertible: {e}")
                        walk["read"].remove((link, neighbor_node))
                        walk["unread"].append(link)
                        continue
                    if neighbor_feature:
                        props = neighbor_feature["properties"]
                        props["link_type"] = link.link_type.value
                        # None = the node did not report it (H5), never 0.
                        props["link_quality"] = link.link_quality
                        props["snr"] = link.snr
                        features.append(neighbor_feature)

            if features:
                logger.debug(f"AREDN: {len(features)} nodes with position")

        except Exception as e:
            logger.debug(f"AREDN collection error: {e}")
            self._record_diagnostic(
                "aredn",
                attempted=1 + (walk["contacted"] if walk is not None else 0),
                yielded=len(features),
                reason_if_zero="unreachable" if not features else None,
                notes=f"{local_node_ip}: {str(e)[:120]}",
            )
            return features

        # Success path. Two distinct zero-yield shapes must NOT be conflated:
        #   - local_node is None: the gate passed (the node answered the plain
        #     sysinfo) but the heavier services_local+link_info call returned
        #     nothing — AREDNClient._make_request swallows timeouts to None, and
        #     that bigger payload is what a slow constrained node chokes on. The
        #     node is REACHABLE; the detail fetch failed. Calling that
        #     `no_positions` (= "alive, just no GPS") would mask a degrading
        #     detail call forever (honest_failure_modes #1). Label it slow.
        #   - local_node present but no feature: genuinely reached, no GPS set.
        notes = f"local node {local_node_ip}"
        if walk is not None and (neighbors_tried or walk.get("links_gap")):
            notes += f"; {self._aredn_walk_note(walk, neighbors_tried)}"
        # Neighbour blindness is its own reason EVEN WHEN the local node drew
        # (H5 r2 F1): the GPS-bearing lab hAP with every neighbour unread
        # must not read "ok" — the map draws warn; the probe reads alive.
        blind = walk is not None and bool(
            walk["unread"] or walk["pending"] or walk["skipped"]
            or walk.get("links_gap"))
        reason = "neighbors_unread" if blind else None
        if not features:
            if local_node is None:
                # The gate answered seconds ago; name what the detail call hit
                # (AREDNClient.last_error, H5 review): a timeout is slow, any
                # other failure is an error — never "slow" for an HTTP 500.
                why = getattr(client, "last_error", None) or "unknown"
                reason = "slow_sysinfo" if why == "timeout" else "sysinfo_error"
                notes = (f"{local_node_ip}: detail sysinfo failed ({why}); "
                         "node answered the gate")
            elif blind:
                # No GPS here AND neighbours we could not see: that is not
                # "alive, just no GPS" (H5 review).
                reason = "neighbors_unread"
            else:
                reason = "no_positions"
        self._record_diagnostic(
            "aredn",
            attempted=1 + (walk["contacted"] if walk is not None else 0),
            yielded=len(features),
            reason_if_zero=reason,
            notes=notes,
        )
        return features

    def _walk_aredn_neighbors(self, links) -> Dict[str, Any]:
        """Read each neighbour's sysinfo, bounded in workers AND wall time.

        Workers only FETCH into a walk-local list (they write nothing to
        ``self`` — the collect deadline's per-thread sink does not reach
        threads a source spawns, see ``_map_collector_deadline``); features
        are built by the caller. Returns lists of links by outcome —
        ``read`` [(link, node)], ``unread`` (answered nothing / raised),
        ``pending`` (still running at the budget), ``skipped`` (never
        contacted: queued at the budget, or the lingering cap) — plus
        ``contacted`` (a fetch was started) and ``lingering`` (workers from
        earlier walks still alive when this one began).
        """
        out: Dict[str, Any] = {"read": [], "unread": [], "pending": [],
                               "skipped": [], "contacted": 0, "lingering": 0}
        if not links:
            return out
        out["lingering"] = _lingering_neighbor_workers()
        if out["lingering"] >= AREDN_NEIGHBOR_MAX_LINGERING:
            out["skipped"] = list(links)
            return out

        todo: "queue.Queue" = queue.Queue()
        for i, lk in enumerate(links):
            todo.put((i, lk))
        lock = threading.Lock()
        started: Dict[int, bool] = {}
        results: Dict[int, Any] = {}
        stop = threading.Event()

        def worker():
            while True:
                # stop-check, dequeue and the started-mark under ONE lock, so
                # the walk's snapshot never calls a link "not contacted" that
                # a worker is about to fetch (H5 r2 F3).
                with lock:
                    if stop.is_set():
                        return
                    try:
                        i, lk = todo.get_nowait()
                    except queue.Empty:
                        return
                    started[i] = True
                try:
                    node = AREDNClient(lk.ip, timeout=AREDN_SYSINFO_READ).get_node_info()
                except Exception as e:
                    logger.debug(f"Error fetching AREDN neighbor {lk.ip}: {e}")
                    node = None
                with lock:
                    results[i] = node

        n = min(AREDN_NEIGHBOR_WORKERS, len(links))
        threads = []
        deadline = time.monotonic() + AREDN_NEIGHBOR_WALK_BUDGET
        try:
            for k in range(n):
                t = threading.Thread(target=worker, daemon=True,
                                     name=f"{_WORKER_NAME}-{k}")
                try:
                    t.start()
                except RuntimeError as e:  # can't start new thread
                    # Walk with the workers we have, inside the same budget;
                    # the note says so (H5 r2 F4) — never a whole-source loss.
                    out["start_failed"] = str(e)[:80]
                    break
                threads.append(t)
            for t in threads:
                t.join(max(0.0, deadline - time.monotonic()))
        finally:
            with lock:
                stop.set()  # queued, never-started links stay uncontacted
                started_now, results_now = dict(started), dict(results)
        for i, lk in enumerate(links):  # keep the node's link order
            if i in results_now:
                node = results_now[i]
                (out["read"].append((lk, node)) if node
                 else out["unread"].append(lk))
            elif i in started_now:
                out["pending"].append(lk)
            else:
                out["skipped"].append(lk)
        out["contacted"] = len(started_now)
        return out

    @staticmethod
    def _aredn_walk_note(walk: Dict[str, Any], tried: int) -> str:
        note = f"neighbors {len(walk['read'])}/{tried} read"
        if walk["unread"]:
            note += f", {len(walk['unread'])} unread"
        if walk["pending"]:
            note += (f", {len(walk['pending'])} past the "
                     f"{AREDN_NEIGHBOR_WALK_BUDGET:g}s walk budget")
        if walk["skipped"]:
            note += f", {len(walk['skipped'])} not contacted"
        if walk["lingering"]:
            note += f", {walk['lingering']} earlier read(s) still running"
        if walk.get("start_failed"):
            note += f", worker start failed ({walk['start_failed']})"
        if walk.get("links_gap"):
            note += f", {walk['links_gap']} (neighbors UNKNOWN)"
        return note

    def _collect_aredn_worldmap(self) -> List[Dict]:
        """Fetch AREDN worldmap nodes (geographic context).

        Wraps `_fetch_aredn_worldmap_nodes` (PublicDataFallbackMixin) so it
        runs independent of the public_fallback threshold. Disabled via
        `enable_aredn_worldmap_fallback=False` in map_settings.json.
        """
        if not self._settings or not self._settings.get("enable_aredn_worldmap_fallback", True):
            self._record_diagnostic(
                "aredn_worldmap",
                attempted=0, yielded=0,
                reason_if_zero="source_disabled",
                notes="set enable_aredn_worldmap_fallback=true",
            )
            return []
        try:
            features = self._fetch_aredn_worldmap_nodes()
        except Exception as e:
            self._record_diagnostic(
                "aredn_worldmap", attempted=0, yielded=0,
                reason_if_zero="unreachable", notes=str(e)[:120],
            )
            return []
        self._record_diagnostic(
            "aredn_worldmap",
            attempted=len(features),
            yielded=len(features),
            reason_if_zero=None if features else "unreachable",
            notes="worldmap.arednmesh.org",
        )
        return features

    def _get_aredn_node_ip(self, targets: Optional[List[str]] = None
                           ) -> Tuple[Optional[str], str]:
        """Find AREDN node on configured IPs, distinguishing slow from down.

        ``targets``, when given, is the names-first-translated list from
        ``_collect_aredn`` and is probed verbatim. When None (legacy/direct
        callers), falls back to reading ``aredn_node_ips`` raw.

        Only probes when `aredn_node_ips` is configured. On a non-AREDN
        box (the 95% case) the previous default-host walk
        (`localnode.local.mesh`, `10.0.0.1`, `10.1.0.1`, `localnode`)
        burned 4-5 s per cache-miss collect for zero yield — opt-in
        is the right default for the NOC view. Operators on AREDN-
        equipped LANs set `aredn_node_ips=["10.x.y.z", ...]` to enable.

        Validates with HTTP API response (not just socket test) to confirm
        the host is actually an AREDN node, not some other service on 8080.

        Returns ``(ip, status)`` where status is one of:
        - ``"ok"``      — a configured host answered sysinfo as an AREDN node.
        - ``"slow"``    — a host's :8080 ACCEPTED the connection but the
          sysinfo GET timed out. Reachable, just slow (constrained mips_24kc
          routers generate sysinfo on demand). NOT "unreachable" — mapping a
          slow node to unreachable was the 2026-06-16 moc5 flap (the hAP's
          sysinfo crossed the old hardcoded 3s read overnight).
        - ``"unreachable"`` — no configured host's :8080 even accepted a
          connection within the connect timeout (node down / LAN broken).
        """
        if targets is not None:
            custom_ips = list(targets)
        else:
            custom_ips = []
            if self._settings:
                custom_ips = self._settings.get("aredn_node_ips", [])
                if isinstance(custom_ips, str):
                    custom_ips = [custom_ips]

        if not custom_ips:
            return None, "unreachable"

        reachable_but_slow = False
        for host in custom_ips:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(AREDN_SYSINFO_CONNECT)
                try:
                    result = sock.connect_ex((host, 8080))
                    if result != 0:
                        continue  # port did not accept — this host is down
                finally:
                    sock.close()

                # Connection accepted → host is REACHABLE. From here a failure
                # is a slow/odd sysinfo, not an unreachable node.
                url = f"http://{host}:8080/a/sysinfo"
                req = urllib.request.Request(url, method='GET')
                req.add_header('User-Agent', 'MeshForge/1.0')
                try:
                    with urllib.request.urlopen(req, timeout=AREDN_SYSINFO_READ) as response:
                        data = response.read().decode('utf-8')
                        import json as _json
                        info = _json.loads(data)
                        if isinstance(info, dict) and ('node' in info or 'sysinfo' in info
                                                        or 'meshrf' in info):
                            logger.debug(f"AREDN node confirmed at {host}")
                            return host, "ok"
                        else:
                            logger.debug(f"Host {host}:8080 responds but not AREDN format")
                except Exception as e:
                    if _looks_like_timeout(e):
                        reachable_but_slow = True
                        logger.debug(
                            f"AREDN {host}:8080 reachable but sysinfo slow "
                            f"(>{AREDN_SYSINFO_READ}s): {e}"
                        )
                    else:
                        logger.debug(f"AREDN {host}:8080 sysinfo error: {e}")
                    continue
            except Exception:
                continue
        return None, ("slow" if reachable_but_slow else "unreachable")

    def _aredn_node_to_feature(self, node) -> Optional[Dict]:
        """Convert AREDNNode to GeoJSON feature."""
        if not node.has_location():
            return None

        # AREDN uses longer threshold; if we just scanned successfully, treat as fresh.
        aredn_last_heard = time.time()
        is_online = self._is_node_online(aredn_last_heard, source="aredn")

        try:
            is_gateway = int(node.tunnel_count) > 0
        except (TypeError, ValueError):
            is_gateway = False

        feature = self._make_feature(
            node_id=f"aredn_{node.hostname}",
            name=node.hostname,
            lat=node.latitude,
            lon=node.longitude,
            network="aredn",
            is_online=is_online,
            is_gateway=is_gateway,
            hardware=node.model,
            last_heard=aredn_last_heard,
            role=node.mesh_status or "AREDN",
            last_seen="online",
        )
        # Tag provenance — sibling worldmap path sets "aredn_worldmap";
        # this is the local sysinfo path. Frontend filters on `network`
        # today, but a future Data-Sources filter needs `source` set.
        feature["properties"]["source"] = "aredn"
        return feature
