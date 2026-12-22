"""
MeshForge Lightweight Message Listener

Standalone message receiver that doesn't require the full gateway bridge.
Supports two modes:
  - TCP: Direct connection to meshtasticd via pubsub (default)
  - MQTT: Subscribe to local MQTT broker (for multi-consumer architecture)

Usage:
    from utils.message_listener import MessageListener

    # TCP mode (default) - requires exclusive TCP access
    listener = MessageListener()
    listener.start()

    # MQTT mode - works alongside other TCP consumers
    listener = MessageListener(mode="mqtt")
    listener.start()

    # Messages automatically stored via messaging.store_incoming()

    listener.stop()
"""

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional, Callable, List, Dict, Any
from datetime import datetime

logger = logging.getLogger(__name__)

# --- Optional dependencies (safe_import) ---
from utils.safe_import import safe_import

create_local_subscriber, _HAS_MQTT_SUBSCRIBER = safe_import(
    'monitoring.mqtt_subscriber', 'create_local_subscriber'
)
pub, _HAS_PUBSUB = safe_import('pubsub', 'pub')
get_connection_manager, _HAS_MESH_CONN = safe_import(
    'utils.meshtastic_connection', 'get_connection_manager'
)
get_node_tracker, Telemetry, AirQualityMetrics, Position, _HAS_NODE_TRACKER = safe_import(
    'gateway.node_tracker', 'get_node_tracker', 'Telemetry', 'AirQualityMetrics', 'Position'
)
meshtastic_mod, _HAS_MESHTASTIC = safe_import('meshtastic')

# Connection states
DISCONNECTED = "disconnected"
CONNECTING = "connecting"
CONNECTED = "connected"
ERROR = "error"

# Listener modes
MODE_TCP = "tcp"
MODE_MQTT = "mqtt"

# Meshtastic's hop ceiling — hopStart/hopLimit are 3-bit header fields
MAX_HOPS = 7

#: r12 hand-off fold memory cap (entries). At the fold window (600 s) this
#: holds ~1.7 texts/s of distinct packets -- far above a LoRa channel's
#: text rate; an evicted key can only cost a visible double, never a text.
HANDOFF_SEEN_MAX = 1024


def _hop_field(value):
    """A header hop field as an int in 0..MAX_HOPS, else None (bool is not a count)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_HOPS else None


def hops_from_header(hop_start, hop_limit):
    """Hops a packet took = hopStart − hopLimit, or None when UNKNOWN.

    None — not 0 — whenever the header cannot say: hopStart missing or 0
    (pre-2.3 firmware / stripped header), either field out of range or the
    wrong type, or hopLimit above hopStart. 0 is a MEASUREMENT ("heard
    direct") and downstream draws a direct line from it (MAP-H H16).
    """
    start, limit = _hop_field(hop_start), _hop_field(hop_limit)
    if not start or limit is None or limit > start:
        return None
    return start - limit


@dataclass
class ListenerStatus:
    """Current listener status."""
    state: str
    connected_since: Optional[datetime] = None
    messages_received: int = 0
    last_message_time: Optional[datetime] = None
    error: Optional[str] = None
    # What this listener can actually SEE (2026-10-13): texts per channel
    # index since start, and what it listens to. "connected" with an empty
    # map is not "the mesh is quiet" — a channel the radio does not uplink
    # never appears here, and the inbox/TUI say so.
    channels_seen: Dict[str, int] = field(default_factory=dict)
    subscription: Optional[str] = None
    # texts that reached this listener but did NOT reach the store (a raise
    # or a failed result) -- the witness for "heard here, not in the inbox"
    # (inbox slice 1, Fable r4 I1: a count of hand-offs is not a saved row)
    store_failed: int = 0
    # second copies of one packet (sender + packet id + text) folded at the
    # MQTT hand-off -- the JSON twin of an own-key text (r12), counted, never
    # stored or pushed twice
    handoff_twins: int = 0
    handoff_fold_errors: int = 0   # hfm #9: the fold's swallow witness

    def to_dict(self) -> dict:
        return {
            'state': self.state,
            'connected_since': self.connected_since.isoformat() if self.connected_since else None,
            'messages_received': self.messages_received,
            'last_message_time': self.last_message_time.isoformat() if self.last_message_time else None,
            'error': self.error,
            'channels_seen': dict(self.channels_seen),
            'subscription': self.subscription,
            'store_failed': self.store_failed,
            'handoff_twins': self.handoff_twins,
            'handoff_fold_errors': self.handoff_fold_errors,
        }

    def note_channel(self, channel) -> None:
        # A channel the wire did not number is UNKNOWN — never counted as
        # "0", which is the primary channel (adversarial pass 2026-10-14, F6).
        key = (str(channel) if isinstance(channel, int) and not isinstance(channel, bool)
               else "unknown")
        self.channels_seen[key] = self.channels_seen.get(key, 0) + 1


class MessageListener:
    """
    Lightweight Meshtastic message listener.

    Subscribes to meshtastic.receive pubsub events and stores incoming
    messages without requiring the full RNS bridge.

    If another component (like the gateway bridge) already has a persistent
    connection, this listener will share it via pub/sub instead of creating
    a new connection. meshtasticd only supports ONE TCP connection at a time.
    """

    def __init__(
        self,
        host: str = "localhost",
        store_messages: bool = True,
        mode: str = MODE_TCP,
        mqtt_broker: str = "localhost",
        mqtt_port: int = 1883,
    ):
        """
        Initialize the listener.

        Args:
            host: Meshtastic host for TCP mode (localhost for meshtasticd)
            store_messages: Whether to store messages via messaging.store_incoming()
            mode: Listener mode - "tcp" (default) or "mqtt"
            mqtt_broker: MQTT broker hostname for mqtt mode
            mqtt_port: MQTT broker port for mqtt mode (1883 for non-TLS)
        """
        self.host = host
        self.store_messages = store_messages
        self.mode = mode
        self.mqtt_broker = mqtt_broker
        self.mqtt_port = mqtt_port
        self._status = ListenerStatus(state=DISCONNECTED)
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._interface = None
        self._mqtt_subscriber = None  # For MQTT mode
        # r12 hand-off fold: (sender, packet id, text) -> monotonic first seen
        self._handoff_seen: "OrderedDict[tuple, float]" = OrderedDict()
        self._handoff_lock = threading.Lock()
        self._owns_connection = False  # Track if we created the connection
        self._callbacks: List[Callable] = []
        self._lock = threading.Lock()

    def add_callback(self, callback: Callable[[Dict[str, Any]], None]):
        """
        Register a callback for incoming messages.

        Callback receives dict with: from_id, to_id, content, channel, snr, rssi, timestamp
        """
        with self._lock:
            self._callbacks.append(callback)

    def remove_callback(self, callback: Callable):
        """Remove a registered callback."""
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def _emit_message_event(self, msg_data: dict) -> None:
        """Emit a message event to the event bus for TUI live feed."""
        try:
            from utils.event_bus import emit_message
            emit_message(
                direction='rx',
                content=msg_data.get('content', ''),
                node_id=msg_data.get('from_id', ''),
                channel=msg_data.get('channel', 0),
                network='meshtastic',
                raw_data={
                    'to_id': msg_data.get('to_id'),
                    'is_broadcast': msg_data.get('is_broadcast', False),
                    'snr': msg_data.get('snr'),
                    'rssi': msg_data.get('rssi'),
                    'hops_away': msg_data.get('hops_away'),
                    'via_mqtt': msg_data.get('via_mqtt', False),
                }
            )
        except Exception as e:
            logger.debug(f"Event bus emit failed: {e}")

    def get_status(self) -> ListenerStatus:
        """Get current listener status."""
        return self._status

    def _store(self, call) -> None:
        """THE one store hand-off for both legs: a raise OR a failed result
        is witnessed in ``store_failed`` (Fable r4 I1 -- "heard here, not in
        the inbox" is said, not swallowed). The log carries the exception
        TYPE only: a store error can quote the row (message text)."""
        try:
            from commands import messaging
            res = call(messaging)
            # only a result that SAYS it saved counts as saved
            ok = getattr(res, "success", None) is True
        except Exception as e:
            ok = False
            logger.debug("Could not store message: %s", type(e).__name__)
        if not ok:
            self._status.store_failed += 1

    def own_key_counts(self) -> Optional[Dict[str, int]]:
        """The own-key text leg's counters (inbox slice 1, Fable r2 N1: a
        count no one reads is not a witness). None = no MQTT subscriber here
        to ask -- unknown, never zero. Counts only, never a key or a text."""
        sub = getattr(self, "_mqtt_subscriber", None)
        if sub is None:
            return None
        try:
            return {k: int(v) for k, v in sub.get_stats().items()
                    if k.startswith("own_key_")}
        except Exception:
            return None

    def start(self) -> bool:
        """
        Start listening for messages.

        Returns:
            True if started successfully
        """
        if self._running:
            logger.warning("Listener already running")
            return True

        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="meshforge-message-listener"
        )
        self._thread.start()

        # Wait briefly for connection
        time.sleep(1)
        return self._status.state == CONNECTED

    def stop(self):
        """Stop listening for messages."""
        self._running = False
        self._stop_event.set()

        if self.mode == MODE_MQTT:
            # Stop MQTT subscriber
            if self._mqtt_subscriber:
                try:
                    self._mqtt_subscriber.stop()
                except Exception as e:
                    logger.debug(f"Cleanup: MQTT stop: {e}")
                self._mqtt_subscriber = None
        else:
            # TCP mode cleanup
            # Unsubscribe from pubsub
            if _HAS_PUBSUB:
                try:
                    pub.unsubscribe(self._on_receive, "meshtastic.receive")
                except Exception as e:
                    logger.debug(f"Cleanup: pubsub unsubscribe: {e}")

            # Only close interface if we own it (not borrowing from gateway)
            if self._interface and self._owns_connection:
                try:
                    from utils.meshtastic_connection import safe_close_interface, get_connection_manager
                    safe_close_interface(self._interface)
                    # Release persistent connection if we acquired it
                    get_connection_manager().release_persistent()
                except Exception as e:
                    logger.debug(f"Cleanup: interface close: {e}")
                self._interface = None

        self._owns_connection = False
        self._status.state = DISCONNECTED
        logger.info("Message listener stopped")

    def _run(self):
        """Main listener loop."""
        self._status.state = CONNECTING

        if self.mode == MODE_MQTT:
            self._run_mqtt_mode()
        else:
            self._run_tcp_mode()

    def _run_mqtt_mode(self):
        """Run listener in MQTT mode - subscribe to local MQTT broker."""
        if not _HAS_MQTT_SUBSCRIBER:
            self._status.state = ERROR
            self._status.error = "MQTT module not available: monitoring.mqtt_subscriber"
            logger.error("Cannot start MQTT listener: monitoring.mqtt_subscriber not available")
            return

        try:
            # Create local MQTT subscriber
            logger.info(f"Connecting to MQTT broker {self.mqtt_broker}:{self.mqtt_port}")
            self._mqtt_subscriber = create_local_subscriber(
                broker=self.mqtt_broker,
                port=self.mqtt_port,
                ack_witness=True,   # BIC-2: DM delivery acks, every channel
            )

            # Register callback for text messages
            self._mqtt_subscriber.register_message_callback(self._on_mqtt_message)
            self._status.subscription = (
                f"mqtt {self.mqtt_broker}:{self.mqtt_port} — every channel this "
                f"radio uplinks as JSON, plus encrypted uplink on the channels "
                f"whose keys were read from this box's own radio (a channel with "
                f"no uplink at all is invisible here)")

            # Start the subscriber
            if self._mqtt_subscriber.start():
                self._status.state = CONNECTED
                self._status.connected_since = datetime.now()
                self._status.error = None
                logger.info("MQTT message listener connected")
            else:
                # Wait for async connection
                for _ in range(10):
                    if self._stop_event.wait(0.5):
                        return  # Shutdown requested
                    if self._mqtt_subscriber.is_connected():
                        self._status.state = CONNECTED
                        self._status.connected_since = datetime.now()
                        self._status.error = None
                        logger.info("MQTT message listener connected")
                        break
                else:
                    self._status.state = ERROR
                    self._status.error = "MQTT connection timeout"
                    logger.warning("MQTT connection pending - will retry in background")

            # Keep thread alive while running
            while self._running:
                if self._stop_event.wait(1):
                    break

                # Check MQTT connection health
                if not self._mqtt_subscriber.is_connected():
                    if self._status.state == CONNECTED:
                        logger.warning("MQTT connection lost")
                        self._status.state = CONNECTING
                elif self._status.state != CONNECTED:
                    self._status.state = CONNECTED
                    self._status.connected_since = datetime.now()
                    logger.info("MQTT reconnected")

        except Exception as e:
            self._status.state = ERROR
            self._status.error = str(e)
            logger.error(f"MQTT listener error: {e}")

    def _run_tcp_mode(self):
        """Run listener in TCP mode - direct meshtasticd connection."""
        try:
            # Check dependencies
            if not _HAS_PUBSUB or not _HAS_MESH_CONN:
                missing = []
                if not _HAS_PUBSUB:
                    missing.append('pubsub')
                if not _HAS_MESH_CONN:
                    missing.append('utils.meshtastic_connection')
                dep_str = ', '.join(missing)
                self._status.state = ERROR
                self._status.error = f"Missing dependency: {dep_str}"
                logger.error(f"Cannot start listener: {dep_str}")
                return

            # Check if another component (like gateway) already has a connection
            # meshtasticd only supports ONE TCP connection at a time
            conn_mgr = get_connection_manager(host=self.host)

            if conn_mgr.has_persistent():
                # Another component owns the connection - just subscribe to pub/sub
                self._interface = conn_mgr.get_interface()
                self._owns_connection = False
                owner = conn_mgr.get_persistent_owner()
                logger.info(f"Using existing connection from {owner} (pub/sub only)")
            else:
                # No existing connection - we need to create one
                logger.info(f"Connecting to meshtastic at {self.host}...")
                if conn_mgr.acquire_persistent(owner="message_listener"):
                    self._interface = conn_mgr.get_interface()
                    self._owns_connection = True
                    logger.info("Message listener acquired connection")
                else:
                    self._status.state = ERROR
                    self._status.error = "Failed to acquire connection"
                    logger.error("Failed to acquire meshtastic connection")
                    return

            # Subscribe to messages (works regardless of who owns connection)
            pub.subscribe(self._on_receive, "meshtastic.receive")
            self._status.subscription = f"tcp {self.host} — every channel the radio decodes"

            self._status.state = CONNECTED
            self._status.connected_since = datetime.now()
            self._status.error = None
            logger.info("Message listener connected and subscribed")

            # Warn if web UI is also running — TCP starves HTTP fromradio
            try:
                from utils.service_check import check_port
                if check_port(9443):
                    logger.warning(
                        "TCP listener active while meshtasticd web UI on :9443. "
                        "May cause 'waiting for delivery' in web UI. "
                        "Consider MQTT mode (requires mosquitto)."
                    )
            except ImportError:
                pass

            # Keep thread alive while running (interruptible via stop_event)
            while self._running:
                if self._stop_event.wait(1):
                    break

                # Only check connection health if we own it
                if self._owns_connection and self._interface:
                    if not getattr(self._interface, 'isConnected', True):
                        logger.warning("Connection lost, attempting reconnect...")
                        self._reconnect()

        except Exception as e:
            self._status.state = ERROR
            self._status.error = str(e)
            logger.error(f"Listener error: {e}")

    def _reconnect(self):
        """Attempt to reconnect after connection loss."""
        # Only reconnect if we own the connection
        if not self._owns_connection:
            logger.debug("Connection lost but we don't own it - waiting for owner to reconnect")
            return

        self._status.state = CONNECTING

        try:
            from utils.meshtastic_connection import (
                get_connection_manager, safe_close_interface, wait_for_cooldown
            )
            conn_mgr = get_connection_manager(host=self.host)

            # Release old connection properly
            conn_mgr.release_persistent()
            self._interface = None

            # Wait for meshtasticd to cleanup
            wait_for_cooldown()

            # Exponential backoff for reconnection
            for attempt in range(5):
                if not self._running:
                    return

                try:
                    if conn_mgr.acquire_persistent(owner="message_listener"):
                        self._interface = conn_mgr.get_interface()
                        self._status.state = CONNECTED
                        self._status.connected_since = datetime.now()
                        logger.info("Reconnected to meshtastic")
                        return
                except Exception as e:
                    wait_time = 2 ** attempt
                    logger.warning(f"Reconnect attempt {attempt + 1} failed: {e}, waiting {wait_time}s")
                    time.sleep(wait_time)

            self._status.state = ERROR
            self._status.error = "Failed to reconnect after 5 attempts"
            self._owns_connection = False

        except Exception as e:
            logger.error(f"Reconnect error: {e}")
            self._status.state = ERROR
            self._status.error = str(e)

    def _on_receive(self, packet, interface=None):
        """Handle incoming meshtastic packet."""
        try:
            decoded = packet.get('decoded', {})
            portnum = decoded.get('portnum')
            from_id = packet.get('fromId', packet.get('from'))

            # Handle different packet types
            if portnum == 'TEXT_MESSAGE_APP':
                self._handle_text_message(packet, decoded, from_id)
            elif portnum == 'TELEMETRY_APP':
                self._handle_telemetry(packet, decoded, from_id)
            elif portnum == 'POSITION_APP':
                self._handle_position(packet, decoded, from_id)
            # Silently ignore other packet types (NODEINFO, ROUTING, etc.)

        except Exception as e:
            logger.error(f"Error processing received packet: {e}")

    def _handle_text_message(self, packet, decoded, from_id):
        """Handle TEXT_MESSAGE_APP packets."""
        to_id = packet.get('toId', packet.get('to'))
        channel = packet.get('channel', 0)

        # Extract text content
        payload = decoded.get('payload', b'')
        if isinstance(payload, bytes):
            content = payload.decode('utf-8', errors='ignore')
        else:
            content = str(payload)

        if not content:
            return

        # Signal quality
        snr = packet.get('rxSnr')
        rssi = packet.get('rxRssi')

        # Hop info — None = UNKNOWN, never 0 (0 means "heard direct"; MAP-H H16).
        # hopLimit is a proto3 implicit-presence scalar and the library's
        # MessageToDict omits zeros, so an ABSENT hopLimit is the wire value 0
        # (last hop spent). An absent hopStart stays unknown in hops_from_header.
        hop_start = _hop_field(packet.get('hopStart'))
        hop_limit = _hop_field(packet.get('hopLimit', 0))
        hops_away = hops_from_header(hop_start, hop_limit)

        # Relay tracking (Meshtastic 2.6+)
        relay_node = packet.get('relayNode')  # Last byte of relay node ID
        next_hop = packet.get('nextHop')  # Last byte of next-hop node ID

        # Update status
        self._status.messages_received += 1
        self._status.note_channel(channel)
        self._status.last_message_time = datetime.now()

        # Build message dict
        msg_data = {
            'from_id': from_id,
            'to_id': to_id if to_id not in ('!ffffffff', '^all') else None,
            'content': content,
            'channel': channel,
            'snr': snr,
            'rssi': rssi,
            'hops_away': hops_away,
            'hop_start': hop_start,
            'hop_limit': hop_limit,
            'relay_node': relay_node,  # Meshtastic 2.6+
            'next_hop': next_hop,  # Meshtastic 2.6+
            'timestamp': datetime.now().isoformat(),
            'is_broadcast': to_id in ('!ffffffff', '^all', None),
        }

        logger.info(
            f"RX: {from_id} -> {to_id or 'broadcast'} "
            f"[ch={channel}, hops={hops_away}, SNR={snr}]: {content[:50]}..."
        )

        # Store message if enabled
        if self.store_messages:
            self._store(lambda messaging: messaging.store_incoming(
                from_id=from_id,
                content=content,
                network="meshtastic",
                to_id=msg_data['to_id'],
                channel=channel,
                snr=snr,
                rssi=rssi,
                packet_id=messaging.wire_packet_id(packet.get('id')),
            ))

        # Notify callbacks
        with self._lock:
            for callback in self._callbacks:
                try:
                    callback(msg_data)
                except Exception as e:
                    logger.error(f"Callback error: {e}")

        # Emit to event bus for TUI live feed (Issue #17 Phase 3)
        self._emit_message_event(msg_data)

    def _handle_telemetry(self, packet, decoded, from_id):
        """Handle TELEMETRY_APP packets - sensor data."""
        try:
            telemetry = decoded.get('telemetry', {})

            # Environment metrics (BME280, BME680, etc.)
            env_metrics = telemetry.get('environmentMetrics', {})
            if env_metrics:
                temp = env_metrics.get('temperature')
                humidity = env_metrics.get('relativeHumidity')
                pressure = env_metrics.get('barometricPressure')

                if temp or humidity or pressure:
                    logger.info(
                        f"SENSOR [{from_id}]: Temp={temp}°C, "
                        f"Humidity={humidity}%, Pressure={pressure}hPa"
                    )

                    # Update node tracker if available
                    if _HAS_NODE_TRACKER:
                        tracker = get_node_tracker()
                        node = tracker.get_node(from_id)
                        if node:
                            if not node.telemetry:
                                node.telemetry = Telemetry()
                            node.telemetry.temperature = temp
                            node.telemetry.humidity = humidity
                            node.telemetry.barometric_pressure = pressure
                            node.mark_heard()
                            tracker.add_node(node)

            # Air quality metrics (PMSA003I, SCD4X, etc.)
            aq_metrics = telemetry.get('airQualityMetrics', {})
            if aq_metrics:
                pm25 = aq_metrics.get('pm25Standard')
                pm10 = aq_metrics.get('pm10Standard')
                co2 = aq_metrics.get('co2')
                iaq = aq_metrics.get('iaq')

                if pm25 or pm10 or co2:
                    logger.info(
                        f"AIR QUALITY [{from_id}]: PM2.5={pm25}, "
                        f"PM10={pm10}, CO2={co2}ppm, IAQ={iaq}"
                    )

                    # Update node tracker
                    if _HAS_NODE_TRACKER:
                        tracker = get_node_tracker()
                        node = tracker.get_node(from_id)
                        if node and node.telemetry:
                            node.telemetry.air_quality = AirQualityMetrics(
                                pm10_standard=pm10,
                                pm25_standard=pm25,
                                co2=co2,
                                iaq=iaq,
                            )
                            node.mark_heard()
                            tracker.add_node(node)

            # Device metrics (battery, voltage, channel utilization)
            device_metrics = telemetry.get('deviceMetrics', {})
            if device_metrics:
                battery = device_metrics.get('batteryLevel')
                voltage = device_metrics.get('voltage')
                ch_util = device_metrics.get('channelUtilization')
                air_util = device_metrics.get('airUtilTx')

                if battery is not None:
                    logger.debug(
                        f"DEVICE [{from_id}]: Battery={battery}%, "
                        f"Voltage={voltage}V, ChUtil={ch_util}%"
                    )

                    if _HAS_NODE_TRACKER:
                        tracker = get_node_tracker()
                        node = tracker.get_node(from_id)
                        if node:
                            if not node.telemetry:
                                node.telemetry = Telemetry()
                            node.telemetry.battery_level = battery
                            node.telemetry.voltage = voltage
                            node.telemetry.channel_utilization = ch_util
                            node.telemetry.air_util_tx = air_util
                            node.mark_heard()
                            tracker.add_node(node)

        except Exception as e:
            logger.debug(f"Error processing telemetry: {e}")

    def _handle_position(self, packet, decoded, from_id):
        """Handle POSITION_APP packets."""
        try:
            position = decoded.get('position', {})
            lat = position.get('latitudeI', 0) / 1e7 if position.get('latitudeI') else None
            lon = position.get('longitudeI', 0) / 1e7 if position.get('longitudeI') else None
            alt = position.get('altitude')

            if lat and lon:
                logger.debug(f"POSITION [{from_id}]: {lat:.4f}, {lon:.4f}, alt={alt}m")

                # Update node tracker
                if _HAS_NODE_TRACKER:
                    tracker = get_node_tracker()
                    node = tracker.get_node(from_id)
                    if node:
                        node.position = Position(
                            latitude=lat,
                            longitude=lon,
                            altitude=alt or 0,
                        )
                        node.mark_heard()
                        tracker.add_node(node)

        except Exception as e:
            logger.debug(f"Error processing position: {e}")

    def _handoff_twin(self, mqtt_msg) -> bool:
        """r12 (Fable r11 I1, operator 11-30): True = a second copy of ONE
        packet -- same sender + wire packet id + text, inside the inbox fold's
        own window (``inbox_heard.JOIN_AFTER_S``, one constant with
        ``inbox_api._fold_duplicates`` step c). With no JSON cover, the
        own-key leg and the JSON leg both hand on a JSON-on radio's texts;
        this is the ONE place every consumer (store, map WS, TUI) is spared
        the double. Only a copy WITH a recipient is remembered -- the old
        default-key path's to_id "" copy never absorbs the JSON twin (inbox
        fold a's rule). A copy with no wire packet id is never folded. A
        fault folds nothing (handed on, counted): a double, never a loss.
        Residual (Fable r12 N2): the key is remembered BEFORE the store, so a
        first copy whose store fails also absorbs its twin -- witnessed in
        ``store_failed``, as one failed store of a single copy always was."""
        try:
            from commands.messaging import wire_packet_id
            from utils.inbox_heard import JOIN_AFTER_S
            pid = wire_packet_id(mqtt_msg.message_id)
            sender = mqtt_msg.from_id
            if pid is None or not sender:
                return False
            key = (sender, pid, mqtt_msg.text)
            now = time.monotonic()
            with self._handoff_lock:
                seen = self._handoff_seen.get(key)
                if seen is not None and 0 <= now - seen <= JOIN_AFTER_S:
                    self._status.handoff_twins += 1
                    return True
                if mqtt_msg.to_id:
                    self._handoff_seen[key] = now
                    self._handoff_seen.move_to_end(key)
                    while len(self._handoff_seen) > HANDOFF_SEEN_MAX:
                        self._handoff_seen.popitem(last=False)
            return False
        except Exception as e:
            self._status.handoff_fold_errors += 1
            logger.debug("hand-off fold fault: %s", type(e).__name__)
            return False

    def _on_mqtt_message(self, mqtt_msg):
        """Handle message received via MQTT subscriber.

        Args:
            mqtt_msg: MQTTMessage from mqtt_subscriber
        """
        if self._handoff_twin(mqtt_msg):
            return
        try:
            # Update status
            self._status.messages_received += 1
            self._status.last_message_time = datetime.now()
            self._status.note_channel(mqtt_msg.channel)

            # Build message dict matching TCP format
            msg_data = {
                'from_id': mqtt_msg.from_id,
                'to_id': mqtt_msg.to_id if mqtt_msg.to_id not in ('!ffffffff', '^all') else None,
                'content': mqtt_msg.text,
                'channel': mqtt_msg.channel,
                'snr': mqtt_msg.snr,
                'rssi': mqtt_msg.rssi,
                'hops_away': None,  # Not available in MQTT JSON
                'hop_start': mqtt_msg.hop_start,
                'hop_limit': None,
                'timestamp': mqtt_msg.timestamp.isoformat(),
                'is_broadcast': mqtt_msg.to_id in ('!ffffffff', '^all', None),
                'via_mqtt': True,  # Flag that this came from MQTT
            }

            # the journal gets WHO/WHERE, never the words: private-channel
            # text now reaches here with JSON off (inbox slice 1, Fable r1 P4)
            logger.info(
                f"MQTT RX: {mqtt_msg.from_id} -> {mqtt_msg.to_id or 'broadcast'} "
                f"[ch={mqtt_msg.channel}, SNR={mqtt_msg.snr}] {len(mqtt_msg.text)} chars"
            )

            # Store message if enabled
            if self.store_messages:
                self._store(lambda messaging: messaging.store_incoming(
                    from_id=mqtt_msg.from_id,
                    content=mqtt_msg.text,
                    network="meshtastic",
                    to_id=msg_data['to_id'],
                    channel=mqtt_msg.channel,
                    snr=mqtt_msg.snr,
                    rssi=mqtt_msg.rssi,
                    packet_id=messaging.wire_packet_id(mqtt_msg.message_id),
                ))

            # Notify callbacks
            with self._lock:
                for callback in self._callbacks:
                    try:
                        callback(msg_data)
                    except Exception as e:
                        logger.error(f"Callback error: {e}")

            # Emit to event bus for TUI live feed (Issue #17 Phase 3)
            self._emit_message_event(msg_data)

        except Exception as e:
            logger.error(f"Error processing MQTT message: {e}")


# Singleton instance
_listener: Optional[MessageListener] = None


def get_listener() -> MessageListener:
    """Get or create the global message listener."""
    global _listener
    if _listener is None:
        _listener = MessageListener()
    return _listener


def start_listener(host: str = "localhost", mode: str = MODE_TCP) -> bool:
    """
    Start the global message listener.

    Args:
        host: Meshtastic host for TCP mode
        mode: "tcp" (default) or "mqtt"

    Returns:
        True if started successfully
    """
    global _listener
    listener = get_listener()

    # Check if we need to recreate with different settings
    if listener.host != host or listener.mode != mode:
        listener.stop()
        _listener = MessageListener(host=host, mode=mode)
        listener = _listener

    return listener.start()


def start_mqtt_listener(
    broker: str = "localhost",
    port: int = 1883,
) -> bool:
    """
    Start the global message listener in MQTT mode.

    This is the recommended mode when the TCP port is occupied by another
    component (like rnsd or Gateway Bridge).

    Args:
        broker: MQTT broker hostname (default: localhost)
        port: MQTT broker port (default: 1883)

    Returns:
        True if started successfully
    """
    global _listener
    if _listener:
        _listener.stop()

    _listener = MessageListener(
        mode=MODE_MQTT,
        mqtt_broker=broker,
        mqtt_port=port,
    )
    return _listener.start()


def stop_listener():
    """Stop the global message listener."""
    if _listener:
        _listener.stop()


def get_listener_status() -> dict:
    """Get status of the global listener."""
    if _listener:
        out = _listener.get_status().to_dict()
        out['own_key'] = _listener.own_key_counts()
        return out
    return {'state': DISCONNECTED, 'error': 'Listener not initialized'}


def diagnose_pubsub() -> dict:
    """
    Diagnose pubsub connection status.

    Returns:
        Dict with diagnostic info
    """
    result = {
        'pubsub_available': False,
        'meshtastic_available': False,
        'subscriptions': [],
        'errors': [],
    }

    # Check pubsub
    if _HAS_PUBSUB:
        result['pubsub_available'] = True

        # Get current subscriptions for meshtastic topics
        try:
            # pubsub.core gives access to topic tree
            from pubsub.core import TopicManager
            tm = pub.getDefaultTopicMgr()

            # Check if meshtastic.receive topic exists
            if tm.getTopic('meshtastic.receive', okIfNone=True):
                topic = tm.getTopic('meshtastic.receive')
                listeners = topic.getListeners()
                result['subscriptions'].append({
                    'topic': 'meshtastic.receive',
                    'listener_count': len(listeners),
                })
            else:
                result['subscriptions'].append({
                    'topic': 'meshtastic.receive',
                    'listener_count': 0,
                    'note': 'Topic not created yet'
                })
        except Exception as e:
            result['errors'].append(f"Could not inspect topics: {e}")
    else:
        result['errors'].append("pubsub not available: pubsub")

    # Check meshtastic
    if _HAS_MESHTASTIC:
        result['meshtastic_available'] = True
        result['meshtastic_version'] = getattr(meshtastic_mod, '__version__', 'unknown')
    else:
        result['errors'].append("meshtastic not available: meshtastic")

    # Check if meshtasticd is reachable
    try:
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2)
        sock_result = sock.connect_ex(('localhost', 4403))
        sock.close()
        result['meshtasticd_port_open'] = sock_result == 0
    except Exception as e:
        result['meshtasticd_port_open'] = False
        result['errors'].append(f"Port check failed: {e}")

    return result
