"""
Map Data Service - Unified node GeoJSON from all available sources.

Collects node data from meshtasticd, MQTT, and RNS node tracker,
merges into a single GeoJSON FeatureCollection, and optionally
serves via HTTP for the live map to consume.

Usage:
    # Collector only (for TUI integration)
    from utils.map_data_service import MapDataCollector
    collector = MapDataCollector()
    geojson = collector.collect()

    # Full HTTP server (for browser access)
    from utils.map_data_service import MapServer
    server = MapServer(port=5000)
    server.start()  # Serves map + API at http://localhost:5000

This module provides the main server class and CLI. The implementation
is split across:
- map_data_collector.py: MapDataCollector class (data collection logic)
- map_http_handler.py: MapRequestHandler class (HTTP endpoint handling)
"""

# Ensure src/ is in path when running standalone
import sys
from pathlib import Path as _Path
_src_dir = _Path(__file__).resolve().parent.parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

import json
import logging
import os
import socket
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

# Re-export for backward compatibility
from utils.map_data_collector import MapDataCollector
from utils.http_listener import LISTEN_BACKLOG
from utils.map_http_handler import MapRequestHandler
from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

# Optional dependencies for WebSocket, API proxy, and message listener
_get_websocket_server, _is_websocket_available, _HAS_WEBSOCKET = safe_import(
    'utils.websocket_server', 'get_websocket_server', 'is_websocket_available'
)
_start_listener, _get_listener_status, _get_listener, _HAS_MSG_LISTENER = safe_import(
    'utils.message_listener', 'start_listener', 'get_listener_status', 'get_listener'
)
_broadcast_message, _HAS_WS_BROADCAST = safe_import(
    'utils.websocket_server', 'broadcast_message'
)

# Re-export for backward compatibility
__all__ = [
    'MapDataCollector',
    'MapRequestHandler',
    'MapServer',
    'get_all_ips',
    'get_lan_ip',
]


def get_all_ips() -> list:
    """Get all local IP addresses for this machine.

    Returns list of IPs from all interfaces, useful when machine
    has multiple networks (LAN, AREDN, VPN, etc.).
    """
    ips = []
    try:
        import subprocess
        result = subprocess.run(
            ['hostname', '-I'],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            ips = [ip.strip() for ip in result.stdout.split() if ip.strip()]
    except Exception:
        pass

    # Fallback: try socket method
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect(("8.8.8.8", 80))
            ips = [s.getsockname()[0]]
            s.close()
        except Exception:
            pass

    return ips if ips else ["127.0.0.1"]


def get_lan_ip() -> str:
    """Get a local IP address for this machine.

    Returns first available IP. For machines with multiple interfaces
    (AREDN, VPN, etc.), use get_all_ips() to see all options.
    """
    ips = get_all_ips()
    return ips[0] if ips else "127.0.0.1"


def _operator_position():
    """``(lat, lon)`` from operator_position.json, or None.

    Indirection so the warm-path ranking has ONE patch point in both twins:
    MeshForge reads it through ``utils.geo_filter``; a tree without that
    module simply has no operator position to lead with.
    """
    try:
        from utils.geo_filter import _load_operator_position
    except Exception:
        return None
    try:
        return _load_operator_position()
    except Exception:
        return None


class MapHTTPServer(ThreadingHTTPServer):
    """The map's listener: one thread per request, and a burst-deep accept
    queue (H13 — why and the measurement: ``utils.http_listener``)."""

    request_queue_size = LISTEN_BACKLOG
    # daemon_threads is already True on ThreadingHTTPServer (3.7+): shutdown
    # never waits for in-flight handlers.


def _make_http_server(host: str, port: int) -> MapHTTPServer:
    """THE one way the map binds its listener (both start paths)."""
    return MapHTTPServer((host, port), MapRequestHandler)


class MapServer:
    """MeshForge HTTP server for network monitoring and radio control.

    Serves:
    - GET /              -> node_map.html (the live map)
    - GET /api/nodes/geojson  -> live node GeoJSON from all sources
    - GET /api/nodes/history  -> node history stats + unique nodes (24h)
    - GET /api/nodes/trajectory/<id> -> trajectory GeoJSON for a node
    - GET /api/nodes/snapshot -> historical network snapshot for playback
    - GET /api/messages/queue -> pending messages from gateway queue
    - GET /api/network/topology -> network topology for D3.js visualization
    - GET /api/status    -> server health check + history stats
    - GET /*             -> static files from web/

    Meshtastic API Proxy (MeshForge-owned):
    - GET  /api/v1/fromradio -> multiplexed protobuf from meshtasticd
    - PUT  /api/v1/toradio   -> forwarded to meshtasticd
    - GET  /json/nodes       -> proxied from meshtasticd
    - GET  /json/report      -> proxied from meshtasticd
    - GET  /mesh/*           -> meshtastic web client (proxied)
    - GET  /api/proxy/status -> proxy health + stats

    Radio Control API (MeshForge-owned):
    - GET /api/radio/info     -> radio device information
    - GET /api/radio/nodes    -> nodes from connected radio
    - GET /api/radio/channels -> channels from connected radio
    - GET /api/radio/status   -> radio connection status
    - POST /api/radio/message -> send message via radio

    WebSocket:
    - ws://localhost:5001/  -> real-time message stream

    Usage:
        server = MapServer(port=5000)
        server.start()     # Blocks
        # or
        server.start_background()  # Returns immediately
    """

    def __init__(self, port: int = 5000, host: str = "127.0.0.1",
                 cors_origins: Optional[List[str]] = None,
                 enable_message_listener: bool = True,
                 enable_websocket: bool = True,
                 websocket_port: int = 5001,
                 meshtasticd_port: int = 9443,
                 cache_dir: Optional[Path] = None,
                 config_dir: Optional[Path] = None):
        """Initialize map server.

        Args:
            port: Port to listen on (default 5000)
            host: Bind address. Default is "127.0.0.1" (loopback only).
                  Options:
                  - "127.0.0.1" or "localhost": Local only (default — secure)
                  - "0.0.0.0": All interfaces. Only set this on a trusted LAN
                    (AREDN, VPN) — the server has no authentication and
                    /api/network/topology exposes mesh routing structure.
                  - Specific IP: Bind to that IP only
            cors_origins: CORS allowed origins. Options:
                  - None: Restrict to localhost (secure default)
                  - List: Only allow specified origins, e.g.,
                    ["http://localhost", "http://192.168.1."]
            enable_message_listener: Start MessageListener for inbound messages (default True)
            enable_websocket: Start WebSocket server for real-time message push (default True)
            websocket_port: WebSocket server port (default 5001)
            meshtasticd_port: meshtasticd web port (default 9443)
            cache_dir: Override the data dir for node_history.db, geojson
                cache, etc. None (default) uses the user's data dir. Tests
                pass tmp_path so the harness's NodeHistoryDB doesn't fight
                a running production meshforge-map.service over the live
                ~/.local/share/meshforge/node_history.db (DB-lock during
                concurrent WAL checkpoints made __init__ silently swallow,
                leaving the test's collector._history=None — the e2e
                history-key contract assertion then flaked under IO load).
            config_dir: Override the config dir for map_settings.json.
                Same isolation rationale as cache_dir; mirrors the
                tests/test_map_data_collector_diagnostics.py fixture's
                config_dir injection (commit e36f0a7).
        """
        self.port = port
        self.host = host
        self.cors_origins = cors_origins
        self.enable_message_listener = enable_message_listener
        self.enable_websocket = enable_websocket
        self.websocket_port = websocket_port
        self.meshtasticd_port = meshtasticd_port
        collector_kwargs: Dict[str, Any] = {}
        if cache_dir is not None:
            collector_kwargs["cache_dir"] = cache_dir
        if config_dir is not None:
            collector_kwargs["config_dir"] = config_dir
        # The map service is the ONE writer of map_nodes.geojson (2026-12-02).
        self.collector = MapDataCollector(persist_cache=True, **collector_kwargs)
        self._server: Optional[MapHTTPServer] = None  # only via _make_http_server()
        self._terrain_warm_started = False
        self._thread: Optional[threading.Thread] = None
        self._message_listener_started = False
        self._websocket_started = False

        # Find web directory
        src_dir = Path(__file__).parent.parent
        self.web_dir = str(src_dir.parent / "web")

    def _start_websocket_server(self):
        """Start the WebSocket server for real-time message broadcast."""
        if not self.enable_websocket:
            return

        if not _HAS_WEBSOCKET:
            logger.debug("WebSocket server not available")
            print("  WebSocket: Not available")
            return

        try:
            if not _is_websocket_available():
                logger.info("WebSocket: Not available (install websockets library)")
                print("  WebSocket: Not available (pip install websockets)")
                return

            # Bind follows the map (0.0.0.0 on fleet units, loopback on a
            # standalone default); every handshake passes the SAME read gate
            # the HTTP handler uses, read live from MapRequestHandler.
            from utils.map_http_handler import ws_client_admitted
            ws_server = _get_websocket_server(
                port=self.websocket_port, page_port=self.port, host=self.host,
                gate=lambda ip, origin, host: ws_client_admitted(
                    ip, origin, MapRequestHandler.allowed_origins,
                    request_host=host, page_port=self.port))
            if ws_server.start():
                self._websocket_started = True
                logger.info(f"WebSocket server started on port {self.websocket_port}")
                print(f"  WebSocket: ws://localhost:{self.websocket_port}/")
            else:
                logger.warning("WebSocket server failed to start")
                print("  WebSocket: Failed to start")

        except Exception as e:
            logger.warning(f"Error starting WebSocket server: {e}")

    def _stop_websocket_server(self):
        """Stop the WebSocket server."""
        if not self._websocket_started:
            return

        try:
            from utils.websocket_server import stop_websocket_server
            stop_websocket_server()
            self._websocket_started = False
            logger.info("WebSocket server stopped")
        except Exception as e:
            logger.debug(f"Error stopping WebSocket server: {e}")

    def _check_mqtt_available(self, retries: int = 1, delay: float = 1.0) -> bool:
        """Check if mosquitto MQTT broker is available for message listening.

        Uses check_service (SSOT for systemd) with port fallback for
        non-systemd installations. Optionally retries on failure to
        absorb boot-time races where mosquitto.service starts a beat
        after meshforge-map.service.
        """
        import time as _time

        def _probe() -> bool:
            try:
                from utils.service_check import check_service, check_port
                status = check_service('mosquitto')
                if status.available:
                    return True
                return check_port(1883)
            except ImportError:
                import socket
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(2)
                    result = sock.connect_ex(('localhost', 1883))
                    sock.close()
                    return result == 0
                except OSError:
                    return False

        for attempt in range(max(1, retries)):
            if _probe():
                return True
            if attempt < retries - 1:
                _time.sleep(delay)
        return False

    def _start_message_listener(self):
        """Start the MessageListener for receiving inbound mesh messages.

        Prefers MQTT mode to avoid TCP contention with meshtasticd's
        web UI — fromradio is single-consumer (Issue #17).
        """
        if not self.enable_message_listener:
            return

        if not _HAS_MSG_LISTENER:
            logger.debug("MessageListener not available")
            print("  Message RX: Not available")
            return

        try:
            # Prefer MQTT mode — avoids TCP contention with web UI.
            # Retry briefly so a systemd boot-time race (mosquitto starting
            # a second or two after us) doesn't trap us in TCP fallback.
            mqtt_available = self._check_mqtt_available(retries=10, delay=1.0)
            if mqtt_available:
                success = _start_listener(host="localhost", mode="mqtt")
                mode_label = "MQTT"
            else:
                logger.info(
                    "MQTT not available after retry, falling back to TCP listener "
                    "(may cause 'waiting for delivery' in web UI at :9443)"
                )
                success = _start_listener(host="localhost", mode="tcp")
                mode_label = "TCP"

            if success:
                self._message_listener_started = True
                logger.info(f"MessageListener started ({mode_label})")
                print(f"  Message RX: Enabled ({mode_label})")

                # Register WebSocket broadcast callback
                self._register_websocket_callback()
            else:
                status = _get_listener_status()
                logger.warning(f"MessageListener failed to start: {status.get('error', 'unknown')}")
                print("  Message RX: Failed to start (check meshtasticd/mosquitto)")
        except Exception as e:
            logger.warning(f"Error starting MessageListener: {e}")

    def _register_websocket_callback(self):
        """Register callback to broadcast messages to WebSocket clients."""
        if not self._websocket_started:
            return

        if not _HAS_MSG_LISTENER or not _HAS_WS_BROADCAST:
            logger.debug("Could not register WebSocket callback: dependencies not available")
            return

        try:
            listener = _get_listener()

            def on_message(msg_data):
                """Callback to broadcast messages to WebSocket clients."""
                _broadcast_message(msg_data)

            listener.add_callback(on_message)
            logger.info("WebSocket broadcast callback registered")

        except Exception as e:
            logger.warning(f"Error registering WebSocket callback: {e}")

    def _stop_message_listener(self):
        """Stop the MessageListener."""
        if not self._message_listener_started:
            return

        try:
            from utils.message_listener import stop_listener
            stop_listener()
            self._message_listener_started = False
            logger.info("MessageListener stopped")
        except Exception as e:
            logger.debug(f"Error stopping MessageListener: {e}")

    def _stop_all_services(self):
        """Stop all background services (MessageListener, WebSocket, Federation,
        periodic refresh)."""
        self._stop_message_listener()
        self._stop_websocket_server()
        try:
            self.collector.stop_federation()
        except Exception as e:
            logger.debug(f"Error stopping federation: {e}")
        try:
            self.collector.stop_periodic_refresh()
        except Exception as e:
            logger.debug(f"Error stopping periodic refresh: {e}")
        # Last-known cache is written at most every 30 min; flush the latest
        # snapshot once on stop so a clean restart replays current state.
        try:
            if not self.collector.flush_cache():
                logger.warning("Last-known cache flush on stop failed")
        except Exception as e:
            logger.warning(f"Last-known cache flush on stop failed: {e}")

    def _prewarm_collector(self):
        """Run one collect() on the main thread before starting threaded HTTP.

        Used by the blocking `start()` path which has no warming concept
        (monitor sees connection-refused for the prewarm duration and
        that's expected). The background path uses
        `_init_rns_main_thread()` + `_run_warmup()` instead — see F3 fix.

        Any failure is non-fatal — the server still starts, the next
        cache-miss request runs collect() again.
        """
        try:
            self.collector.collect()
        except Exception as e:
            logger.warning("Collector pre-warm failed (non-fatal): %s", e)

    def _init_rns_main_thread(self):
        """Cheap main-thread RNS singleton init (Issue #44 invariant).

        F3 (cold-start bind warming) splits the heavy `_prewarm_collector()`
        into two steps so we can bind `:5000` *before* the slow collect
        runs — eliminating the 10-30s "connection refused" window on
        cold start.

        This step does ONLY the RNS singleton init (which calls
        `signal.signal()` and so MUST run on the main thread). The
        full first collect runs in a background thread after bind.

        Non-fatal if it fails (rnsd not running, etc.) — the lazy
        fallback in `_collect_rns_direct` still triggers later.
        """
        try:
            from utils._map_collector_rns import init_rns_singleton
            init_rns_singleton()
        except Exception as e:
            logger.warning("RNS main-thread init failed (non-fatal): %s", e)

    def _run_warmup(self):
        """Background-thread first collect, atomic-swap warming → ready.

        F3 fix: invoked from a daemon thread spawned in
        `start_background()` *after* the server has bound `:5000`. The
        `MapRequestHandler.is_warming` flag is the gate that turns 503
        warming responses into normal handler dispatch.

        The flag flip is the only state transition; never set back to
        True at runtime. Subsequent collect cycles run via the normal
        cache-driven path inside `MapDataCollector.collect()`.

        Gate-on-cache fix (2026-05-13, [[project_map_warming_gate_bug]]):
        flag flips as soon as `collector._cached_geojson` is populated,
        NOT when `collect()` returns. `collect()` continues writing
        observations to the history DB after the cache is built; on
        Pi-class SD with a multi-GB DB that write is state-D-bound and
        can hold the thread for 15+ minutes (witnessed on moc1 today).
        `/api/*` only needs the cache, so gating on cache-ready is the
        correct primitive. The watcher thread polls a private flag so
        the collector contract stays untouched.
        """
        import threading
        import time
        from utils.map_http_handler import MapRequestHandler
        from utils import map_metrics

        warming_cleared = threading.Event()

        def _watch_cache_ready():
            # Poll for the cache to populate. `_cached_geojson` is
            # populated in `MapDataCollector.collect()` BEFORE the
            # history-DB write phase, so this flips warming as early
            # as it can safely be flipped.
            while not warming_cleared.is_set():
                if self.collector._cached_geojson is not None:
                    MapRequestHandler.is_warming = False
                    map_metrics.set_warming(None)
                    logger.info(
                        "MapServer warmup complete (cache ready); "
                        "serving live traffic"
                    )
                    warming_cleared.set()
                    # Pre-populate stats caches so the first /api/status
                    # request after restart hits warm cache instead of
                    # running 14s COUNT(*) queries during peak contention
                    # with the still-running warmup-thread DB write.
                    # [[project_map_warming_gate_bug]] secondary effect.
                    self._prewarm_status_caches()
                    threading.Thread(target=self._warm_terrain_tiles,
                                     daemon=True, name="srtm-warm").start()
                    return
                time.sleep(0.5)

        watcher = threading.Thread(
            target=_watch_cache_ready, daemon=True,
            name="warmup-cache-watcher",
        )
        watcher.start()

        try:
            self.collector.collect()
        except Exception as e:
            logger.warning("Collector warmup failed (non-fatal): %s", e)
        finally:
            # Always flip warming False on the way out — covers the
            # case where collect() raises before populating the cache,
            # AND the case where collect() returns faster than the
            # watcher's poll interval (warming_cleared race). In the
            # fast-collect case the watcher will exit without firing
            # prewarm, so we do it here too.
            if not warming_cleared.is_set():
                MapRequestHandler.is_warming = False
                map_metrics.set_warming(None)
                logger.info(
                    "MapServer warmup complete (collect returned without "
                    "cache populated); serving live traffic"
                )
                warming_cleared.set()
                # If collect() actually populated the cache, also
                # pre-warm — same rationale as the watcher path.
                if self.collector._cached_geojson is not None:
                    self._prewarm_status_caches()
                    threading.Thread(target=self._warm_terrain_tiles,
                                     daemon=True, name="srtm-warm").start()

        # Wait briefly for the watcher's pre-warm pass to complete so
        # callers (tests + observability) see a predictable post-warmup
        # state. The watcher's work is small (two cached queries); the
        # cap keeps us from blocking forever if the DB is wedged.
        watcher.join(timeout=30)

        # Federation poll thread starts after warmup so we don't compete
        # with the cold-start collect for I/O budget on Pi-class hardware.
        # No-op if federation_peers is empty (single-box installs).
        try:
            self.collector.start_federation()
        except Exception as e:
            logger.warning("Federation start failed (non-fatal): %s", e)
        # Periodic _collect_locked() driver. Without this, boxes whose
        # map UI isn't visited freeze their node-history at the last
        # visit. Verified 2026-05-20 on meshanchor-server (8.5 d stall).
        # Setting `periodic_refresh_seconds: 0` in map_settings.json
        # disables (tests, externally-driven boxes).
        try:
            self.collector.start_periodic_refresh()
        except Exception as e:
            logger.warning(
                "Periodic refresh start failed (non-fatal): %s", e,
            )
        # NB: Cascade detector start lives in `start_background` /
        # `start_synchronous`, NOT here. `_run_warmup` is exercised
        # directly by tests (test_map_warming_gate.py), so any
        # background-thread daemon started here keeps running across
        # subsequent tests and leaks subprocess calls into unrelated
        # mocks (e.g. test_service_check::test_apply_config_and_restart_
        # custom_timeout asserts on subprocess.run call_args_list).
        # Production path triggers the detector from the higher-level
        # entry point instead.

    # Feature origins that are NOT this box's own RF/RNS reach. The
    # collector ingests the planet from these (meshcore_public alone is
    # ~49k nodes); warming tiles under them would spend the whole budget
    # on the Gulf of Guinea or Europe. Must stay in step with the
    # `_tag_source_origin` calls in map_data_collector.
    # Class-level so a server built without __init__ (tests) still has it.
    _terrain_warm_lock = threading.Lock()

    _WARM_EXCLUDED_ORIGINS = frozenset({
        "meshcore_public", "aredn_worldmap", "public_fallback",
        "mqtt_global", "federation",
    })

    def _terrain_warm_points(self):
        """(lat, lon) pairs worth warming tiles for: this box's OWN nodes.

        Local-origin features only (never the public bulk feeds), (0, 0)
        dropped (a null-island position from any source wants nine tiles
        of ocean), ranked so the DENSEST tiles come first — the budget
        goes to where this box's nodes actually are. When an
        operator_position.json exists, that position leads the list.
        """
        geojson = getattr(self.collector, "_cached_geojson", None) or {}
        points = []
        for feat in geojson.get("features") or []:
            if not isinstance(feat, dict):
                continue
            props = feat.get("properties") or {}
            origin = props.get("source_origin") or ""
            if origin in self._WARM_EXCLUDED_ORIGINS and not props.get("is_local"):
                continue
            geom = feat.get("geometry") if isinstance(feat.get("geometry"), dict) else None
            coords = geom.get("coordinates") if geom else None
            if not (isinstance(coords, (list, tuple)) and len(coords) >= 2):
                continue
            try:
                lat, lon = float(coords[1]), float(coords[0])
            except (TypeError, ValueError):
                continue
            if not (lat == lat and lon == lon) or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
                continue
            points.append((lat, lon))
        # Rank by how many nodes share each 1-degree tile, densest first,
        # keeping one representative point per tile.
        by_tile = {}
        for lat, lon in points:
            key = (int(lat // 1), int(lon // 1))
            by_tile.setdefault(key, []).append((lat, lon))
        ranked = [pts[0] for _, pts in sorted(by_tile.items(),
                                              key=lambda kv: -len(kv[1]))]
        op = _operator_position()
        if op:
            ranked.insert(0, (float(op[0]), float(op[1])))
        return ranked, len(points)

    def _warm_terrain_tiles(self):
        """Fetch the SRTM tiles around this box's OWN nodes, once, off the request thread.

        Companion to the 2026-09-14 security pass: the HTTP request path no
        longer downloads (an unauthenticated client must not pick what this
        box fetches), so the tiles a box actually needs — the ones under and
        around its known local node positions — arrive here instead. Bounded
        by ``MESHFORGE_SRTM_WARM_MAX`` tiles per start (default 9; 0
        disables) and a 2 GiB free-disk floor inside ``warm_tiles``. Runs
        ONCE per process (guarded), never fatal. The operator's lever for
        more is ``scripts/srtm_warm.py``.
        """
        with self._terrain_warm_lock:
            if getattr(self, "_terrain_warm_started", False):
                return
            self._terrain_warm_started = True
        try:
            max_tiles = int(os.environ.get("MESHFORGE_SRTM_WARM_MAX", "9"))
        except ValueError:
            max_tiles = 9
        if max_tiles <= 0:
            logger.info("SRTM warm: disabled (MESHFORGE_SRTM_WARM_MAX=%s)", max_tiles)
            return
        try:
            from utils._map_node_endpoints import _HAS_TERRAIN, _terrain_provider
            if not _HAS_TERRAIN:
                return
            ranked, n_local = self._terrain_warm_points()
            if not ranked:
                logger.info("SRTM warm: no positioned LOCAL nodes yet; nothing to warm")
                return
            summary = _terrain_provider().warm_tiles(ranked, max_tiles=max_tiles)
            logger.info(
                "SRTM warm: %d local node(s) in %d tile(s) -> %d wanted; cached %d, "
                "downloaded %d, failed %d, over-budget %d, disk-floor %d",
                n_local, len(ranked), len(summary["wanted"]), len(summary["cached"]),
                len(summary["downloaded"]), len(summary["failed"]),
                len(summary["skipped_budget"]), len(summary["skipped_disk"]),
            )
        except Exception as e:
            logger.warning("SRTM warm failed (non-fatal): %s", e)

    def _prewarm_status_caches(self):
        """Pre-populate node_history stats caches so /api/status doesn't
        pay the 14s+ COUNT(*) tax on its first call after restart.

        Witnessed on moc1 2026-05-13: /api/status hung past HTTP timeout
        while the warmup-thread was mid-collect on a 4.7 GB DB. The
        cache populates here so user-facing requests always hit warm.
        Non-fatal — if the queries throw, /api/status simply pays the
        cost on its first call (same behavior as pre-fix).
        """
        history = getattr(self.collector, "_history", None)
        if history is None:
            return
        try:
            history.get_stats()
        except Exception as e:
            logger.debug("stats pre-warm failed (non-fatal): %s", e)
        try:
            history.get_directory_stats()
        except Exception as e:
            logger.debug("directory stats pre-warm failed (non-fatal): %s", e)

    def start(self):
        """Start server (blocking) — bind-first warming (F3).

        Same warming sequence as start_background(): bind first,
        spawn warmup thread, then serve_forever in this (main)
        thread. /healthz returns 200 immediately on bind; other
        paths return 503 until the warmup completes.

        This is the path used by the systemd unit
        (`utils.map_data_service --daemon`); F3 is meaningless if
        only start_background() got the fix. Phase D-2 of the
        map-domain audit arc.
        """
        import time

        MapRequestHandler.collector = self.collector
        MapRequestHandler.web_dir = self.web_dir
        MapRequestHandler.allowed_origins = self.cors_origins
        MapRequestHandler.is_warming = True
        MapRequestHandler.warming_started_at = time.time()
        from utils import map_metrics
        map_metrics.set_warming(MapRequestHandler.warming_started_at)

        # Start WebSocket server first (so callback can be registered)
        self._start_websocket_server()

        # Start message listener for inbound messages
        self._start_message_listener()

        # Cheap main-thread RNS init (Issue #44 — signal.signal must
        # run on main thread). NO full collect; that runs in the
        # warmup thread after bind.
        self._init_rns_main_thread()

        # MapHTTPServer (ThreadingHTTPServer): one thread per request so a slow endpoint
        # (e.g. /api/nodes/geojson returning 20MB for ~38k MeshCore features)
        # no longer blocks subsequent requests. Its daemon threads mean
        # server shutdown doesn't wait for in-flight handlers; a 128-deep
        # accept queue holds a burst (H13). The collector
        # itself serializes concurrent callers internally (see
        # MapDataCollector.collect's lock) so multi-threading here is safe.
        self._server = _make_http_server(self.host, self.port)
        logger.info(
            f"Map server bound on http://{self.host}:{self.port} "
            f"(warming); /healthz available, other paths 503 until "
            f"first collect completes"
        )
        print(f"MeshForge NOC Server running on port {self.port}")
        if self.host == "0.0.0.0":
            # Show all available IPs when binding to all interfaces
            ips = get_all_ips()
            print("  Access via any of these URLs:")
            for ip in ips:
                print(f"    NOC Map:     http://{ip}:{self.port}/")
                print(f"    Mesh Client: https://{ip}:{self.meshtasticd_port}/ (native)")
        elif self.host in ("127.0.0.1", "localhost"):
            print(f"  NOC Map:     http://localhost:{self.port}/")
            print(f"  Mesh Client: https://localhost:{self.meshtasticd_port}/ (native)")
        else:
            print(f"  NOC Map:     http://{self.host}:{self.port}/")
            print(f"  Mesh Client: https://{self.host}:{self.meshtasticd_port}/ (native)")
        print("  Press Ctrl+C to stop")

        # Warmup runs after bind. The flag flip on completion turns
        # 503 warming responses into normal handler dispatch.
        self._warmup_thread = threading.Thread(
            target=self._run_warmup, daemon=True, name="map-warmup"
        )
        self._warmup_thread.start()

        # Cascade detector — same wiring as start_background(). The
        # systemd unit (`--daemon`) calls THIS path; without the start
        # here, the singleton would only be lazily created on the first
        # /fleet/cascade request, returning the initial clean state
        # forever because the evaluator thread is never spawned. Result:
        # silent miss on every wedge in production (verified 2026-05-16
        # while exercising the new `tracer_stale_fire` fingerprint).
        try:
            from utils.cascade_detector import get_singleton
            get_singleton().start()
        except Exception as e:
            logger.warning("CascadeDetector start failed (non-fatal): %s", e)

        # Cascade recovery actor (Fork B) — subscribes to wedge_events
        # and turns each watchdog fire into an audit row (and, if the
        # operator opts in via map_settings.json's
        # cascade_recovery_action, a systemctl restart rnsd). Must be
        # registered AFTER the detector starts so the action gate has
        # a populated snapshot to read. Failure is non-fatal: the
        # detector + bounded_rpc Fork A keep working without recovery.
        try:
            from utils.cascade_recovery_actions import get_singleton as get_recovery
            get_recovery().start()
        except Exception as e:
            logger.warning(
                "CascadeRecoveryActor start failed (non-fatal): %s", e
            )

        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down map server...")
            self._stop_all_services()
            self._server.shutdown()

    def start_background(self):
        """Start server in background thread with bind-first warming (F3).

        Sequence (F3 — closes the cold-start "connection refused" window):
          1. Wire MapRequestHandler class attrs.
          2. Set is_warming=True + warming_started_at so /healthz can
             report elapsed warming time and other paths return 503.
          3. Start WebSocket + message listener (cheap; no RNS).
          4. _init_rns_main_thread(): cheap RNS singleton init on the
             main thread (Issue #44 — signal.signal must be main).
          5. Bind the listener (_make_http_server) immediately. /healthz starts
             returning 200 here.
          6. Spawn the warmup thread — runs the slow first collect and
             atomic-swaps is_warming → False on completion.
          7. Spawn the serve_forever thread.

        Pre-F3, step 5 ran AFTER a synchronous _prewarm_collector(),
        so the bind blocked for 10-30s and any external scraper saw
        plain connection-refused — indistinguishable from a hard
        failure. Phase D-2 of the map-domain audit arc closes this.
        """
        import time

        MapRequestHandler.collector = self.collector
        MapRequestHandler.web_dir = self.web_dir
        MapRequestHandler.allowed_origins = self.cors_origins
        # Enter warming state BEFORE bind so the very first request
        # (race-window: monitor polls during step 5) sees 503 + state,
        # not a 200 from a server that hasn't initialized handlers.
        MapRequestHandler.is_warming = True
        MapRequestHandler.warming_started_at = time.time()
        from utils import map_metrics
        map_metrics.set_warming(MapRequestHandler.warming_started_at)

        # Start WebSocket server first (so callback can be registered)
        self._start_websocket_server()

        # Start message listener for inbound messages
        self._start_message_listener()

        # Cheap main-thread RNS init (Issue #44). NO full collect.
        self._init_rns_main_thread()

        self._server = _make_http_server(self.host, self.port)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info(
            f"Map server bound on port {self.port} (warming); "
            f"/healthz available, other paths return 503 until first "
            f"collect completes"
        )

        # Warmup runs after bind so /healthz can report state. The
        # collector's internal lock makes the parallel-request case
        # safe (Issue #44 TestCollectIsThreadSafe).
        self._warmup_thread = threading.Thread(
            target=self._run_warmup, daemon=True, name="map-warmup"
        )
        self._warmup_thread.start()

        # Cascade detector — pre-failure fingerprint surveillance for
        # /fleet/cascade. Started OUTSIDE `_run_warmup` so the test
        # suite (test_map_warming_gate calls _run_warmup directly) does
        # not spawn a background subprocess-firing thread that leaks
        # into unrelated tests' mocks. Read-only health check, in-memory
        # state only, 30s cadence. Track 0C of the
        # we-have-a-cycle-jolly-wadler stability arc.
        try:
            from utils.cascade_detector import get_singleton
            get_singleton().start()
        except Exception as e:
            logger.warning("CascadeDetector start failed (non-fatal): %s", e)

        # Cascade recovery actor (Fork B) — see start() for rationale.
        # Same pairing pattern: detector first, then the subscriber so
        # the action gate has a snapshot to consult.
        try:
            from utils.cascade_recovery_actions import get_singleton as get_recovery
            get_recovery().start()
        except Exception as e:
            logger.warning(
                "CascadeRecoveryActor start failed (non-fatal): %s", e
            )

    def stop(self):
        """Stop the server."""
        self._stop_all_services()
        if self._server:
            self._server.shutdown()
            self._server = None
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def url(self) -> str:
        """Get the server URL."""
        host = self.host
        if host == "0.0.0.0":
            host = "localhost"
        return f"http://{host}:{self.port}"


def _build_daemon_signal_handler(server, pid_file):
    """Build the SIGTERM/SIGINT handler used by the `--daemon` path.

    CRITICAL: `BaseServer.shutdown()` must run on a different thread
    from `serve_forever()` or it deadlocks (stdlib invariant). The
    daemon path runs `serve_forever()` on the main thread; Python
    routes signals to the main thread, so a handler that calls
    `server.stop()` directly would block forever inside
    `_server.shutdown()` waiting on an Event that only the
    `serve_forever` loop can set. Result: futex_wait on the main
    thread until systemd SIGKILL at `TimeoutStopSec=300s` — witnessed
    on moc2 2026-05-18 (reliability backlog #3).

    Returns a callable with `signal.signal(...)` signature. The handler
    spawns a daemon thread to run `server.stop()` so the main thread
    stays free to observe `__shutdown_request` and exit
    `serve_forever()` cleanly. A second signal during shutdown
    escalates via `os._exit` so a stuck cleanup thread can't trap the
    process.
    """
    shutdown_started = threading.Event()

    def _do_shutdown():
        try:
            server.stop()
        except Exception as e:
            logger.warning("Error during graceful shutdown: %s", e)
        finally:
            _remove_pid_file(pid_file)

    def handle_signal(signum, frame):
        import signal as _signal
        sig_name = _signal.Signals(signum).name
        if shutdown_started.is_set():
            print(
                f"\nReceived {sig_name} during shutdown — exiting immediately."
            )
            os._exit(1)
        shutdown_started.set()
        print(f"\nReceived {sig_name}, shutting down...")
        threading.Thread(
            target=_do_shutdown,
            daemon=True,
            name="map-shutdown",
        ).start()

    # Exposed for test inspection — verifies the handler does not call
    # server.stop() inline on the calling (i.e. main) thread.
    handle_signal._shutdown_started = shutdown_started  # type: ignore[attr-defined]
    handle_signal._do_shutdown = _do_shutdown  # type: ignore[attr-defined]
    return handle_signal


def _apply_extra_trusted_networks(cors_origins, path=None):
    """Merge /etc/meshforge/trusted_networks into the read gate's origins.

    Absent file = nothing added (the common case). Unreadable file = logged
    WARNING and nothing added (fail CLOSED: the gate keeps its narrower set).
    Every refused line is logged. Counts land on MapRequestHandler for
    /api/status — the networks themselves never do (MF015)."""
    from utils.map_http_handler import (MapRequestHandler, TRUSTED_NETWORKS_FILE,
                                        load_extra_trusted_networks)
    path = path or TRUSTED_NETWORKS_FILE
    MapRequestHandler.extra_networks = {"state": "absent", "accepted": 0, "refused": 0}
    try:
        text = open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return cors_origins
    except OSError as e:
        logger.warning("trusted networks file %s unreadable (%s) — gate unchanged", path, e)
        MapRequestHandler.extra_networks = {"state": "unreadable", "accepted": 0, "refused": 0}
        return cors_origins
    origins, refused = load_extra_trusted_networks(text)
    for why in refused:
        logger.warning("trusted networks file %s REFUSED %s", path, why)
    if origins:
        logger.info("trusted networks file %s: %d extra /24(s) trusted by the read gate",
                    path, len(origins))
    MapRequestHandler.extra_networks = {"state": "ok", "accepted": len(origins),
                                        "refused": len(refused)}
    return (list(cors_origins or []) + origins) if origins else cors_origins


def main():
    """Run the map server standalone.

    Designed for both interactive use and systemd service deployment.

    Examples:
        # Interactive
        python -m utils.map_data_service

        # As service
        python -m utils.map_data_service --daemon

        # Collect GeoJSON only
        python -m utils.map_data_service --collect-only
    """
    import argparse
    import signal

    parser = argparse.ArgumentParser(
        description="MeshForge Live Map Server - NOC Web Interface",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m utils.map_data_service           # Start on port 5000
  python -m utils.map_data_service -p 8080   # Use custom port
  python -m utils.map_data_service --daemon  # Run as background service
  python -m utils.map_data_service --status  # Check if running
  python -m utils.map_data_service --collect-only  # Just get GeoJSON
        """
    )
    parser.add_argument("-p", "--port", type=int, default=5000,
                        help="Port (default: 5000)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Bind address (default: 127.0.0.1; use 0.0.0.0 for LAN access)")
    parser.add_argument("--collect-only", action="store_true",
                        help="Just collect and print GeoJSON, then exit")
    parser.add_argument("--daemon", action="store_true",
                        help="Run in daemon mode (for systemd)")
    parser.add_argument("--status", action="store_true",
                        help="Check if map server is running")
    parser.add_argument("--pid-file", type=str,
                        default="/run/meshforge/map-server.pid",
                        help="PID file location (default: /run/meshforge/map-server.pid)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Enable verbose logging")
    # CORS allowlist for cross-origin browser fetches (T1 fleet
    # dashboard). Default keeps the secure-by-default localhost-only
    # behavior. The systemd unit threads a LAN-permissive set so a
    # dashboard served by an MA daemon on the same LAN can reach
    # every MF box's /fleet/logs etc. Origins are *prefix* matched
    # (`_send_cors_header` uses `startswith`), so e.g.
    # `http://192.0.2.` matches every host on that /24.
    parser.add_argument("--cors-origins", type=str, default=None,
                        help="Comma-separated CORS allowlist (prefix match). "
                             "Default: localhost-only.")
    args = parser.parse_args()

    cors_origins = None
    if args.cors_origins:
        cors_origins = [o.strip() for o in args.cors_origins.split(",")
                        if o.strip()]
    # Operator-declared extra trusted networks (local file, never repo).
    # Loaded AFTER logging is up — see _apply_extra_trusted_networks below.

    # Configure logging — use canonical logging_config
    from utils.logging_config import setup_logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    setup_logging(level=log_level)
    cors_origins = _apply_extra_trusted_networks(cors_origins)

    # Status check
    if args.status:
        return _check_server_status(args.port)

    # Collect-only mode
    if args.collect_only:
        collector = MapDataCollector()
        geojson = collector.collect()
        print(json.dumps(geojson, indent=2))

        # Summary to stderr so it doesn't pollute JSON output
        import sys
        props = geojson.get("properties", {})
        print(f"\n# {len(geojson['features'])} nodes with position", file=sys.stderr)
        print(f"# {props.get('nodes_without_position_count', 0)} nodes without position", file=sys.stderr)
        print(f"# Sources: {props.get('sources', {})}", file=sys.stderr)
        return 0

    # Check if port is already in use
    if _is_port_in_use(args.port):
        print(f"ERROR: Port {args.port} is already in use")
        print(f"  Check: lsof -i :{args.port}")
        print(f"  Or use: --port <different_port>")
        return 1

    # Daemon mode - write PID file for service management
    if args.daemon:
        _write_pid_file(args.pid_file)

    # Create and start server
    server = MapServer(
        port=args.port,
        host=args.host,
        cors_origins=cors_origins,
    )

    handle_signal = _build_daemon_signal_handler(server, args.pid_file)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        server.start()
    finally:
        _remove_pid_file(args.pid_file)

    return 0


def _is_port_in_use(port: int) -> bool:
    """Check if a port is already in use."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        result = sock.connect_ex(('localhost', port))
        sock.close()
        return result == 0
    except Exception:
        return False


def _check_server_status(port: int) -> int:
    """Check if map server is running and report status."""
    if _is_port_in_use(port):
        print(f"MeshForge Map Server is running on port {port}")
        # Try to get status from API
        try:
            import urllib.request
            with urllib.request.urlopen(f"http://localhost:{port}/api/status", timeout=2) as resp:
                data = json.loads(resp.read().decode())
                print(f"  Collector: {'active' if data.get('collector') else 'inactive'}")
                if data.get('radio'):
                    radio = data['radio']
                    conn = radio.get('connected')
                    # None = the probe cannot tell (usb_unheld /
                    # usb_holder_unknown) — never
                    # print it as 'disconnected' (honest_failure_modes #1).
                    word = ('connected' if conn is True else 'disconnected'
                            if conn is False else 'unverified')
                    print(f"  Radio: {radio.get('mode', 'unknown')} ({word})")
        except Exception:
            pass
        return 0
    else:
        print(f"MeshForge Map Server is not running on port {port}")
        return 1


def _write_pid_file(pid_file: str) -> None:
    """Write PID file for service management."""
    try:
        pid_dir = Path(pid_file).parent
        pid_dir.mkdir(parents=True, exist_ok=True)
        with open(pid_file, 'w') as f:
            f.write(str(os.getpid()))
        logger.debug(f"PID file written: {pid_file}")
    except PermissionError:
        # Running as non-root, use alternative location
        alt_pid = Path("/tmp/meshforge-map-server.pid")
        with open(alt_pid, 'w') as f:
            f.write(str(os.getpid()))
        logger.debug(f"PID file written: {alt_pid}")
    except Exception as e:
        logger.warning(f"Could not write PID file: {e}")


def _remove_pid_file(pid_file: str) -> None:
    """Remove PID file on shutdown."""
    for path in [pid_file, "/tmp/meshforge-map-server.pid"]:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    import sys
    sys.exit(main() or 0)
