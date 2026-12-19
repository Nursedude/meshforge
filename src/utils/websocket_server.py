"""
MeshForge WebSocket Server - Real-time message broadcast.

Solves the "one client" limitation of Meshtastic HTTP API by providing
a WebSocket endpoint that broadcasts messages to multiple web clients.

MeshForge becomes the single authoritative client to meshtasticd, and
this server pushes messages to all connected browsers in real-time.

Usage:
    from utils.websocket_server import MessageWebSocketServer

    # Create and start server
    ws_server = MessageWebSocketServer(port=5001)
    ws_server.start()  # Non-blocking, runs in background thread

    # Broadcast a message to all clients
    ws_server.broadcast({
        'from_id': '!abc123',
        'content': 'Hello mesh!',
        'timestamp': '2026-02-03T10:30:00'
    })

    # Stop server
    ws_server.stop()
"""

import asyncio
import json
from utils.strict_json import dumps_str
import logging
from http import HTTPStatus
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set

from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

# Import websockets - graceful fallback if not available
_websockets, _HAS_WEBSOCKETS = safe_import('websockets')
_serve, _HAS_WS_SERVER = safe_import('websockets.asyncio.server', 'serve')  # new API (>=13): process_request sees remote_address; the legacy one never did
_ConnectionClosed, _HAS_WS_EXCEPTIONS = safe_import('websockets.exceptions', 'ConnectionClosed')

WEBSOCKETS_AVAILABLE = _HAS_WEBSOCKETS and _HAS_WS_SERVER and _HAS_WS_EXCEPTIONS
if WEBSOCKETS_AVAILABLE:
    websockets = _websockets
    serve = _serve
    ConnectionClosed = _ConnectionClosed
else:
    logger.debug("websockets library not available - WebSocket server disabled")


@dataclass
class WebSocketStats:
    """Statistics for WebSocket server."""
    connected_clients: int = 0
    total_connections: int = 0
    messages_broadcast: int = 0
    started_at: Optional[datetime] = None


class MessageWebSocketServer:
    """
    WebSocket server for real-time message broadcast.

    Runs in a background thread with its own asyncio event loop.
    Thread-safe broadcast method can be called from any thread.
    """

    # Allowed WebSocket origins (localhost only by default). websockets
    # matches the Origin header EXACTLY, and a browser's Origin carries the
    # page's port — so these portless entries alone refused every page served
    # from :5000 (403, found 2026-09-25). Pass page_port to name that page.
    _ALLOWED_ORIGINS = ['http://localhost', 'https://localhost']

    def __init__(self, host: str = "127.0.0.1", port: int = 5001,
                 page_port: Optional[int] = None,
                 gate: Optional[Callable[[str, str], bool]] = None):
        """
        Initialize WebSocket server.

        Args:
            host: Bind address (127.0.0.1 for localhost only)
            port: WebSocket port (default 5001, one above HTTP)
            page_port: HTTP port of the page that opens this socket; its
                loopback origins are allowed (the bind stays loopback-only)
            gate: (client_ip, origin, host) -> admitted, where host is the
                handshake's Host header. When given it REPLACES the
                fixed origin list and is asked per handshake (403 otherwise),
                so a LAN bind is only as open as the gate.
        """
        self.gate = gate
        self.host = host
        self.port = port
        self.allowed_origins = list(self._ALLOWED_ORIGINS)
        if page_port is not None:
            p = int(page_port)
            self.allowed_origins += [f"http://localhost:{p}",
                                     f"http://127.0.0.1:{p}"]
        self._clients: Set = set()
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server = None
        self._running = False
        self._stats = WebSocketStats()

        # Message history for new connections (ring buffer)
        self._history: List[Dict[str, Any]] = []
        self._history_max = 50

    @property
    def stats(self) -> WebSocketStats:
        """Get server statistics."""
        with self._lock:
            self._stats.connected_clients = len(self._clients)
        return self._stats

    def start(self) -> bool:
        """
        Start WebSocket server in background thread.

        Returns:
            True if started successfully, False if websockets unavailable
        """
        if not WEBSOCKETS_AVAILABLE:
            logger.warning("WebSocket server not started - websockets library not installed")
            return False

        if self._running:
            logger.warning("WebSocket server already running")
            return True

        self._running = True
        self._thread = threading.Thread(
            target=self._run_server,
            daemon=True,
            name="meshforge-websocket-server"
        )
        self._thread.start()

        # Wait briefly for server to start
        for _ in range(10):
            if self._loop is not None:
                break
            threading.Event().wait(0.1)

        if self._loop:
            self._stats.started_at = datetime.now()
            logger.info(f"WebSocket server started on ws://{self.host}:{self.port}")
            return True
        else:
            logger.error("WebSocket server failed to start")
            self._running = False
            return False

    def stop(self):
        """Stop WebSocket server."""
        if not self._running:
            return

        self._running = False

        # Close all client connections
        if self._loop and self._clients:
            try:
                asyncio.run_coroutine_threadsafe(
                    self._close_all_clients(),
                    self._loop
                ).result(timeout=5)
            except Exception as e:
                logger.debug(f"Error closing clients: {e}")

        # _serve() leaves its `async with serve(...)` within ~1 s of _running
        # going False, which closes the listening socket properly. Stopping
        # the loop from outside first abandoned that close mid-flight
        # ("Event loop stopped before Future completed") — keep it only as
        # the fallback for a loop that does not come back.
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        if self._thread and self._thread.is_alive() and self._loop:
            logger.warning("WebSocket server did not exit cleanly; stopping its loop")
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=2)

        self._loop = None
        self._thread = None
        self._server = None
        logger.info("WebSocket server stopped")

    def broadcast(self, message: Dict[str, Any]):
        """
        Broadcast a message to all connected clients.

        Thread-safe - can be called from any thread.

        Args:
            message: Message dict with from_id, content, timestamp, etc.
        """
        if not self._running or not self._loop:
            return

        # Add to history
        with self._lock:
            self._history.append(message)
            if len(self._history) > self._history_max:
                self._history = self._history[-self._history_max:]

        # Schedule broadcast on event loop
        try:
            asyncio.run_coroutine_threadsafe(
                self._broadcast_async(message),
                self._loop
            )
            self._stats.messages_broadcast += 1
        except Exception as e:
            logger.debug(f"Broadcast scheduling error: {e}")

    def _run_server(self):
        """Run the asyncio event loop in background thread."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        try:
            self._loop.run_until_complete(self._serve())
        except Exception as e:
            logger.error(f"WebSocket server error: {e}")
        finally:
            self._loop.close()
            self._loop = None

    async def _serve(self):
        """Async server coroutine."""
        serve_kwargs = dict(
            ping_interval=30,
            ping_timeout=10,
        )
        if self.gate is not None:
            serve_kwargs['process_request'] = self._gate_request
        else:
            # Restrict allowed origins to localhost (prevents cross-site WebSocket hijacking)
            serve_kwargs['origins'] = self.allowed_origins
        async with serve(
            self._handle_client,
            self.host,
            self.port,
            **serve_kwargs,
        ) as server:
            self._server = server
            # Keep running until stopped
            while self._running:
                await asyncio.sleep(1)

    def _gate_request(self, connection, request):
        """websockets process_request hook: None admits, a Response refuses."""
        try:
            ip = connection.remote_address[0]
            origin = request.headers.get('Origin', '')
            host = request.headers.get('Host', '')
            if self.gate(ip, origin, host):
                return None
            logger.info(f"WebSocket refused: {ip} origin={origin or '-'} "
                        f"host={host or '-'} not trusted")
        except Exception as e:  # a gate that cannot decide refuses
            logger.warning(f"WebSocket gate error, refusing: {e}")
        return connection.respond(HTTPStatus.FORBIDDEN, "not a trusted client\n")

    async def _handle_client(self, websocket):
        """Handle a new WebSocket client connection."""
        client_id = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}"
        logger.info(f"WebSocket client connected: {client_id}")

        with self._lock:
            self._clients.add(websocket)
            self._stats.total_connections += 1

        try:
            # Send message history on connect
            if self._history:
                await websocket.send(dumps_str({
                    'type': 'history',
                    'messages': list(self._history)
                }))

            # Send connection confirmation
            await websocket.send(dumps_str({
                'type': 'connected',
                'message': 'Connected to MeshForge message stream',
                'timestamp': datetime.now().isoformat()
            }))

            # Keep connection alive and handle incoming messages
            async for message in websocket:
                # Handle client messages (e.g., ping, subscribe filters)
                try:
                    data = json.loads(message)
                    await self._handle_client_message(websocket, data)
                except json.JSONDecodeError:
                    logger.debug(f"Invalid JSON from client: {message[:100]}")

        except ConnectionClosed:
            logger.debug(f"WebSocket client disconnected: {client_id}")
        except Exception as e:
            logger.error(f"WebSocket client error: {e}")
        finally:
            with self._lock:
                self._clients.discard(websocket)
            logger.info(f"WebSocket client removed: {client_id}")

    # Allowed client message types
    _ALLOWED_MSG_TYPES = frozenset({'ping', 'get_history', 'get_stats'})

    async def _handle_client_message(self, websocket, data: Dict[str, Any]):
        """Handle a message from a client."""
        if not isinstance(data, dict):
            return

        msg_type = data.get('type')
        if msg_type not in self._ALLOWED_MSG_TYPES:
            return

        if msg_type == 'ping':
            await websocket.send(dumps_str({
                'type': 'pong',
                'timestamp': datetime.now().isoformat()
            }))
        elif msg_type == 'get_history':
            limit = min(int(data.get('limit', 50)), self._history_max)
            await websocket.send(dumps_str({
                'type': 'history',
                'messages': list(self._history[-limit:])
            }))
        elif msg_type == 'get_stats':
            await websocket.send(dumps_str({
                'type': 'stats',
                'connected_clients': len(self._clients),
                'messages_broadcast': self._stats.messages_broadcast,
                'started_at': self._stats.started_at.isoformat() if self._stats.started_at else None
            }))

    async def _broadcast_async(self, message: Dict[str, Any]):
        """Broadcast message to all connected clients (async)."""
        if not self._clients:
            return

        payload = dumps_str({
            'type': 'message',
            'data': message
        })

        # Copy clients to avoid modification during iteration
        with self._lock:
            clients = set(self._clients)

        # Broadcast to all clients concurrently
        if clients:
            await asyncio.gather(
                *[self._send_to_client(client, payload) for client in clients],
                return_exceptions=True
            )

    async def _send_to_client(self, websocket, payload: str):
        """Send message to a single client."""
        try:
            await websocket.send(payload)
        except ConnectionClosed:
            with self._lock:
                self._clients.discard(websocket)
        except Exception as e:
            logger.debug(f"Error sending to client: {e}")

    async def _close_all_clients(self):
        """Close all client connections gracefully."""
        with self._lock:
            clients = set(self._clients)

        for client in clients:
            try:
                await client.close(1001, "Server shutting down")
            except Exception:
                pass

        with self._lock:
            self._clients.clear()


# Singleton instance
_ws_server: Optional[MessageWebSocketServer] = None


def get_websocket_server(port: int = 5001,
                         page_port: Optional[int] = None,
                         host: str = "127.0.0.1",
                         gate: Optional[Callable[[str, str], bool]] = None
                         ) -> MessageWebSocketServer:
    """Get or create the global WebSocket server."""
    global _ws_server
    if _ws_server is None:
        _ws_server = MessageWebSocketServer(host=host, port=port,
                                            page_port=page_port, gate=gate)
    return _ws_server


def start_websocket_server(port: int = 5001) -> bool:
    """Start the global WebSocket server and subscribe to event bus."""
    server = get_websocket_server(port)
    started = server.start()
    if started:
        subscribe_event_bus()
    return started


def stop_websocket_server():
    """Stop the global WebSocket server."""
    if _ws_server:
        _ws_server.stop()


def broadcast_message(message: Dict[str, Any]):
    """Broadcast a message via the global WebSocket server."""
    if _ws_server:
        _ws_server.broadcast(message)


def is_websocket_available() -> bool:
    """Check if WebSocket functionality is available."""
    return WEBSOCKETS_AVAILABLE


# =============================================================================
# Event Bus Integration (Issue #20 Phase 3)
#
# Subscribe to the MeshForge event bus so that RX messages, service status
# changes, and node updates are pushed to all WebSocket clients in real-time.
# =============================================================================

_event_bus_subscribed = False


def subscribe_event_bus():
    """Subscribe WebSocket broadcasts to the event bus.

    Call once after starting the WebSocket server. Subsequent calls are no-ops.
    """
    global _event_bus_subscribed
    if _event_bus_subscribed:
        return

    try:
        from utils.event_bus import event_bus
    except ImportError:
        logger.debug("event_bus not available, WebSocket event forwarding disabled")
        return

    def _on_message_event(event):
        broadcast_message({
            'type': 'message',
            'direction': event.direction,
            'content': event.content,
            'node_id': event.node_id,
            'node_name': event.node_name,
            'channel': event.channel,
            'network': event.network,
            'timestamp': event.timestamp.isoformat(),
        })

    def _on_service_event(event):
        broadcast_message({
            'type': 'service_status',
            'service': event.service_name,
            'available': event.available,
            'message': event.message,
            'timestamp': event.timestamp.isoformat(),
        })

    def _on_node_event(event):
        broadcast_message({
            'type': 'node_update',
            'event_type': event.event_type,
            'node_id': event.node_id,
            'node_name': event.node_name,
            'latitude': event.latitude,
            'longitude': event.longitude,
            'timestamp': event.timestamp.isoformat(),
        })

    event_bus.subscribe('message', _on_message_event)
    event_bus.subscribe('service', _on_service_event)
    event_bus.subscribe('node', _on_node_event)
    _event_bus_subscribed = True
    logger.info("WebSocket server subscribed to event bus")
