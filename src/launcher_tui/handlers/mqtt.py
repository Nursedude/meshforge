"""
MQTT Handler — MQTT monitoring control for the TUI.

Converted from mqtt_mixin.py as part of the mixin-to-registry migration.
Provides MQTT subscriber start/stop, configuration, node viewing, statistics,
telemetry polling, and WebSocket bridge toggle.

Implements LifecycleHandler for auto-start on TUI launch.

Module-level load_mqtt_config() and save_mqtt_config() are shared with
BrokerHandler for cross-handler config access.
"""

import json
import logging
import shutil
import subprocess
import threading
import time
from typing import Optional, Dict, Any

from handler_protocol import BaseHandler
from ._mqtt_config_form import MQTTConfigFormMixin
from utils.lxmface import avatar_glyph, seed_string_for_node
from utils.battery_level import battery_text
from utils.safe_import import safe_import
from utils.paths import get_real_user_home
from utils.meshtastic_info import parse_primary_channel_name

logger = logging.getLogger(__name__)

# Try to import the MQTT subscriber
MQTTNodelessSubscriber, _HAS_MQTT = safe_import(
    'monitoring.mqtt_subscriber', 'MQTTNodelessSubscriber'
)

# Try to import the MQTT-WebSocket bridge
MQTTWebSocketBridge, is_bridge_available, _HAS_WS_BRIDGE_MOD = safe_import(
    'utils.mqtt_websocket_bridge', 'MQTTWebSocketBridge', 'is_bridge_available'
)
_HAS_WS_BRIDGE = is_bridge_available() if _HAS_WS_BRIDGE_MOD and is_bridge_available else False


# ---------------------------------------------------------------------------
# Module-level config helpers — shared with BrokerHandler
# ---------------------------------------------------------------------------

def load_mqtt_config() -> Dict[str, Any]:
    """The saved INTENT for the menus (owner: monitoring.mqtt_settings).

    absent -> the public defaults; unreadable -> the defaults too, so it can
    be fixed and saved, but WARNING-logged and refused by every Start path
    (`_saved_subscriber_config`). The status screen says which."""
    from monitoring import mqtt_settings
    from monitoring.mqtt_subscriber import load_settings
    loaded = load_settings()
    if loaded.state == "unreadable":
        logger.warning("Saved MQTT settings unreadable — showing defaults: %s",
                       loaded.error)
    return dict(loaded.intent) if loaded.state == "ok" else mqtt_settings.defaults()


def acquire_mqtt_edit_lease():
    """The MQTT edit lease (F8 v2): held / busy / error. Shared with
    BrokerHandler; every save needs the lease this returns (V9)."""
    from monitoring.mqtt_subscriber import acquire_edit_lease
    return acquire_edit_lease()


def save_mqtt_config(intent: Dict[str, Any], lease, reset: bool = False):
    """The ONE TUI write path (Q16): a SaveResult — `.ok` only when written
    (validated, 0600, operator ownership kept), never "Saved" for nothing
    (#74). Refused without the held lease (V9)."""
    from monitoring.mqtt_subscriber import save_settings
    res = save_settings(intent, lease, reset=reset)
    if not res.ok:
        logger.error("MQTT settings NOT saved (%s) — %s", res.code, res.error)
    return res


def _saved_subscriber_config():
    """(subscriber config, None) | (None, error) — absent = the defaults,
    unreadable = refused (MQTT-CFG F6), never a silent swap."""
    from monitoring import mqtt_settings
    from monitoring.mqtt_subscriber import load_settings
    loaded = load_settings()
    if loaded.state == "unreadable":
        return None, loaded.error
    intent = loaded.intent if loaded.state == "ok" else mqtt_settings.defaults()
    return mqtt_settings.subscriber_config(intent), None


# The private-form TLS menu — ONE tag vocabulary for the rows, the saved-value
# mapping and the answer (hfm #5). A tag the menu lacks degrades to row 1
# SILENTLY in whiptail, so a test pins every saved value to a row tag.
_TLS_FROM_TAG = {"auto": "auto", "on": True, "off": False}


def _tls_menu_rows(broker: str, port: int):
    from monitoring import mqtt_settings
    auto_on = mqtt_settings.effective_tls({"broker": broker, "port": port, "tls": "auto"})
    return [("auto", f"Auto -> {'on' if auto_on else 'off'} for port {port}"),
            ("on", "On   (TLS encrypted)"),
            ("off", "Off  (plain TCP)")]


def _tls_tag(value: Any) -> Optional[str]:
    """tls value -> menu tag, derived from _TLS_FROM_TAG; None for anything
    not a valid tls (`is` for the bools: 1 == True, and a 1 on disk was never
    a choice the form offered)."""
    for tag, v in _TLS_FROM_TAG.items():
        if v is value or (isinstance(v, str) and v == value):
            return tag
    return None


def _host_key(host: Any) -> str:
    return str(host or "").strip().rstrip(".").lower()


def _saved_tls_for_endpoint(broker: str, port: int) -> Optional[str]:
    """The menu tag of the tls SAVED ON DISK for this same broker:port, else
    None — the ONLY source of the default (load_settings, read fresh).

    Not the form's config dict: it may carry an unsaved Broker-row edit (the
    parked current-first follow-up regressed on that, 2026-11-01), and a
    stale form value would revert another writer's save while claiming to be
    the operator's edit (Part B review r2 #3). An unsaved TLS-row edit is
    therefore NOT honoured on Enter-through — no worse than any shipped
    version; telling an edit from a carried value needs dirty-field state,
    which is the F8 ownership grill's question. A legacy file's tls is a
    CONVERSION, never claimed "(saved)" (r1 #2). absent/unreadable -> None."""
    from monitoring.mqtt_subscriber import load_settings
    loaded = load_settings()
    disk = loaded.intent if loaded.state == "ok" and not loaded.legacy else None
    if not disk or _host_key(disk.get("broker")) != _host_key(broker) \
            or disk.get("port") != port:
        return None
    return _tls_tag(disk.get("tls"))


def _any_reading(node, *names) -> bool:
    """True when any of these was reported; 0 is a reading."""
    return any(getattr(node, n) is not None for n in names)


def _saved_age(props) -> str:
    """How long ago a saved node was heard, as of NOW. The file's own
    last_seen text ("17s ago") was true only when it was written."""
    heard = props.get("last_heard")
    if isinstance(heard, bool) or not isinstance(heard, (int, float)):
        return "time unknown"
    s = time.time() - heard
    if not (heard > 0 and s >= 0):   # also refuses NaN
        return "time unknown"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if s >= size:
            return f"{int(s / size)}{unit} ago"
    return f"{int(s)}s ago"


class MQTTHandler(MQTTConfigFormMixin, BaseHandler):
    """TUI handler for MQTT monitoring and subscriber control."""

    handler_id = "mqtt"
    menu_section = "mesh_networks"

    def __init__(self):
        super().__init__()
        self._mqtt_subscriber: Optional[Any] = None
        self._mqtt_thread: Optional[threading.Thread] = None
        self._mqtt_ws_bridge: Optional[Any] = None

    def menu_items(self):
        return [
            ("mqtt", "MQTT Monitor        Nodeless mesh observation", "mqtt"),
        ]

    def execute(self, action):
        if action == "mqtt":
            self._mqtt_menu()

    # -- Lifecycle hooks (LifecycleHandler protocol) --

    def on_startup(self):
        """Auto-start the MQTT subscriber if configured.

        Called at TUI startup via registry.startup_all().
        Silent operation — no dialogs, all errors suppressed.
        """
        if self.ctx.daemon_active:
            return

        try:
            # the file's STATE first: an unreadable file's auto_start is
            # unknowable, and the defaults (auto_start off) must not turn that
            # into a silent no-start (review F6)
            subscriber_config, err = _saved_subscriber_config()
            if err:
                logger.error("MQTT auto-start NOT attempted — saved settings "
                             "unreadable, so whether to auto-start is unknown: %s", err)
                return
            config = load_mqtt_config()
            if not config.get('auto_start', False):
                return

            if not _HAS_MQTT:
                return
            broker = subscriber_config["broker"]

            self._mqtt_subscriber = MQTTNodelessSubscriber(config=subscriber_config)
            self._mqtt_subscriber.start()
            logger.info("MQTT subscriber auto-started (broker=%s)", broker)

            # Attach mesh alert engine to subscriber for live alerting
            try:
                from utils.mesh_alert_engine import get_alert_engine
                alert_engine = get_alert_engine()
                alert_engine.attach_subscriber(self._mqtt_subscriber)
                alert_engine.start()
            except Exception as e:
                logger.debug("Mesh alert engine attach failed (non-fatal): %s", e)

        except Exception as e:
            logger.debug("MQTT auto-start failed (non-fatal): %s", e)
            self._mqtt_subscriber = None

        # The background telemetry poller was retired 2026-12-01 (MAP-H H9:
        # a second meshtasticd PhoneAPI client on a timer, #17). The saved
        # key stays in the settings schema so existing files load; nothing
        # here reads it. Telemetry is requested per node from the menu.

    def on_shutdown(self):
        """Stop MQTT subscriber and WebSocket bridge on TUI exit."""
        try:
            if self._mqtt_ws_bridge:
                self._mqtt_ws_bridge.stop()
                self._mqtt_ws_bridge = None
        except Exception as e:
            logger.debug("WebSocket bridge shutdown error: %s", e)

        try:
            if self._mqtt_subscriber:
                self._mqtt_subscriber.stop()
                self._mqtt_subscriber = None
        except Exception as e:
            logger.debug("MQTT subscriber shutdown error: %s", e)

    # -- Menu methods --

    def _mqtt_menu(self):
        """MQTT monitoring menu — nodeless mesh observation."""
        while True:
            try:
                status = self._get_mqtt_status()
            except Exception as e:
                logger.debug("MQTT status check failed: %s", e)
                status = "Unknown"
            try:
                config = load_mqtt_config()
            except Exception as e:
                logger.debug("MQTT config load failed: %s", e)
                config = {}
            broker = config.get('broker', 'mqtt.meshtastic.org')

            if broker in ("localhost", "127.0.0.1"):
                mode = "Private"
            elif broker == "mqtt.meshtastic.org":
                mode = "Public"
            else:
                mode = "Custom"

            try:
                ws_status = self._get_ws_bridge_status()
            except Exception as e:
                logger.debug("WebSocket bridge status check failed: %s", e)
                ws_status = "Unknown"

            choices = [
                ("status", f"Status              {status}"),
                ("start", "Start Subscriber    Connect to MQTT broker"),
                ("stop", "Stop Subscriber     Disconnect from broker"),
                ("broker", f"Broker Manager      Mode: {mode}"),
                ("config", "Configure           Advanced settings"),
                ("nodes", "View Nodes          Show discovered nodes"),
                ("stats", "Statistics          Node counts, activity"),
                ("telemetry", "Request Telemetry   Ask one node for its metrics"),
                ("export", "Export Data         Save nodes to file"),
            ]

            if _HAS_WS_BRIDGE:
                choices.append(("websocket", f"WebSocket Bridge    {ws_status}"))

            # Show crypto status if available
            try:
                from utils.mqtt_decryptor import get_decryptor
                dec = get_decryptor()
                crypto_label = "Available" if dec.is_available else "Not available"
                choices.append(("crypto", f"Encryption          {crypto_label}"))
            except Exception:
                pass

            choices.append(("back", "Back"))

            subtitle = f"MQTT Broker: {mode} ({broker})\n"
            if mode == "Private":
                subtitle += "MeshForge private broker (multi-consumer)"
            elif mode == "Public":
                subtitle += "Nodeless monitoring without local radio"
            else:
                subtitle += f"Custom broker: {broker}"

            choice = self.ctx.dialog.menu(
                "MQTT Monitoring",
                subtitle,
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "status": ("MQTT Status", self._show_mqtt_status),
                "start": ("Start MQTT Subscriber", self._start_mqtt_subscriber),
                "stop": ("Stop MQTT Subscriber", self._stop_mqtt_subscriber),
                "broker": ("Broker Manager", self._dispatch_broker),
                "config": ("MQTT Configuration", self._configure_mqtt),
                "nodes": ("MQTT Nodes", self._show_mqtt_nodes),
                "stats": ("MQTT Statistics", self._show_mqtt_stats),
                "telemetry": ("Telemetry Requests", self._request_telemetry_menu),
                "export": ("Export MQTT Data", self._export_mqtt_data),
                "websocket": ("WebSocket Bridge", self._toggle_ws_bridge),
                "crypto": ("Encryption Status", self._show_crypto_status),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "MQTTHandler._mqtt_menu")

    def _dispatch_broker(self):
        """Dispatch to BrokerHandler's broker menu."""
        broker_handler = self.ctx.registry.get_handler("broker")
        if broker_handler:
            broker_handler._broker_menu()
        else:
            self.ctx.dialog.msgbox("Not Available", "Broker handler not loaded.")

    def _get_mqtt_status(self) -> str:
        """Get current MQTT subscriber status."""
        if not _HAS_MQTT:
            return "Module unavailable"
        if self._mqtt_subscriber and self._mqtt_subscriber.is_connected():
            return "Connected"
        return "Not running"

    def _get_ws_bridge_status(self) -> str:
        """Get WebSocket bridge status."""
        if not _HAS_WS_BRIDGE:
            return "Unavailable"
        if self._mqtt_ws_bridge and self._mqtt_ws_bridge.is_running:
            clients = self._mqtt_ws_bridge.connected_clients
            return f"Running ({clients} clients)"
        return "Stopped"

    def _toggle_ws_bridge(self):
        """Toggle the MQTT->WebSocket bridge for web UI access."""
        if not _HAS_WS_BRIDGE:
            self.ctx.dialog.msgbox(
                "WebSocket Unavailable",
                "WebSocket bridge not available.\n\n"
                "The 'websockets' package ships in requirements.txt —\n"
                "reinstall dependencies from Configuration > Software Updates."
            )
            return

        if not self._mqtt_subscriber or not self._mqtt_subscriber.is_connected():
            self.ctx.dialog.msgbox(
                "MQTT Not Running",
                "Start the MQTT subscriber first.\n\n"
                "The WebSocket bridge forwards MQTT data to web clients."
            )
            return

        if self._mqtt_ws_bridge and self._mqtt_ws_bridge.is_running:
            if self.ctx.dialog.yesno(
                "Stop WebSocket Bridge",
                "Stop the WebSocket bridge?\n\n"
                "Web UI clients will disconnect."
            ):
                self._mqtt_ws_bridge.stop()
                self._mqtt_ws_bridge = None
                self.ctx.dialog.msgbox("Stopped", "WebSocket bridge stopped.")
        else:
            self.ctx.dialog.infobox("Starting", "Starting WebSocket bridge...")

            try:
                from utils.mqtt_websocket_bridge import MQTTWebSocketBridge
                self._mqtt_ws_bridge = MQTTWebSocketBridge(self._mqtt_subscriber)

                if self._mqtt_ws_bridge.start():
                    self.ctx.dialog.msgbox(
                        "WebSocket Bridge Started",
                        "MQTT->WebSocket bridge is now running!\n\n"
                        "Web UI can connect to: ws://localhost:5001\n\n"
                        "This enables the web map and dashboard to\n"
                        "receive mesh data via MQTT monitoring."
                    )
                else:
                    self._mqtt_ws_bridge = None
                    self.ctx.dialog.msgbox("Error", "Failed to start WebSocket bridge.")
            except Exception as e:
                logger.error("WebSocket bridge error: %s", e)
                self.ctx.dialog.msgbox("Error", f"WebSocket bridge error:\n{e}")

    def _show_crypto_status(self):
        """Show MQTT packet decryption status."""
        try:
            from utils.mqtt_decryptor import get_decryptor
            dec = get_decryptor()
            stats = dec.get_stats()
            lines = [
                f"Crypto available:   {'Yes' if stats['available'] else 'No'}",
                f"Packets decrypted:  {stats['decrypted']}",
                f"Decrypt failures:   {stats['failed']}",
            ]
            if not stats['available']:
                lines.append("")
                lines.append("Requires: meshing_around_meshforge at /opt/")
                lines.append("  and: pip install cryptography 'meshtastic<2.8'")
            self.ctx.dialog.msgbox("Encryption Status", "\n".join(lines))
        except Exception as e:
            self.ctx.dialog.msgbox("Encryption", f"Crypto module not available:\n{e}")

    def _show_mqtt_status(self):
        """Show detailed MQTT status."""
        if not _HAS_MQTT:
            self.ctx.dialog.msgbox(
                "MQTT Unavailable",
                "MQTT subscriber module not found.\n\n"
                "Make sure monitoring/mqtt_subscriber.py exists."
            )
            return

        lines = ["MQTT SUBSCRIBER STATUS", "=" * 40, "", self._saved_state_line(), ""]

        if self._mqtt_subscriber:
            connected = self._mqtt_subscriber.is_connected()
            lines.append(f"Status: {'Connected' if connected else 'Disconnected'}")

            stats = self._mqtt_subscriber.get_stats()
            if stats.get("connect_refused"):
                lines.append(f"The broker refused: {stats['connect_refused']}")
            lines.append(f"Nodes discovered: {stats.get('node_count', 0)}")
            lines.append(f"Messages received: {stats.get('messages_received', 0)}")

            lines += ["", "SUBSCRIBED (live):"]
            lines += [f"  {t}" for t in self._mqtt_subscriber.subscriptions()]

            if _HAS_WS_BRIDGE:
                lines.append("")
                lines.append("WEBSOCKET BRIDGE:")
                if self._mqtt_ws_bridge and self._mqtt_ws_bridge.is_running:
                    ws_stats = self._mqtt_ws_bridge.get_stats()
                    lines.append(f"  Status: Running")
                    lines.append(f"  Port: ws://0.0.0.0:{ws_stats.get('websocket_port', 5001)}")
                    lines.append(f"  Clients: {ws_stats.get('websocket_clients', 0)}")
                    lines.append(f"  Messages bridged: {ws_stats.get('messages_bridged', 0)}")
                else:
                    lines.append(f"  Status: Stopped")
                    lines.append(f"  Enable for web UI access")
        else:
            lines.append("Status: Not running")
            lines.append("")
            lines.append("Use 'Start Subscriber' to begin monitoring.")

        self.ctx.dialog.msgbox("MQTT Status", "\n".join(lines), width=50)

    def _start_mqtt_subscriber(self):
        """Start the MQTT subscriber."""
        if not _HAS_MQTT:
            self.ctx.dialog.msgbox(
                "MQTT Unavailable",
                "MQTT subscriber module not available."
            )
            return

        if self._mqtt_subscriber and self._mqtt_subscriber.is_connected():
            self.ctx.dialog.msgbox("Already Running", "MQTT subscriber is already connected.")
            return

        self.ctx.dialog.infobox("Starting MQTT", "Connecting to MQTT broker...")

        try:
            subscriber_config, err = _saved_subscriber_config()
            if err:
                self.ctx.dialog.msgbox(
                    "MQTT Settings Unreadable",
                    "The saved MQTT settings could not be used, so the "
                    f"subscriber was NOT started:\n\n{err}\n\n"
                    "Fix it in Configure and Save, or edit the file.")
                return

            self._mqtt_subscriber = MQTTNodelessSubscriber(config=subscriber_config)
            self._mqtt_subscriber.start()
            time.sleep(2)

            # Attach mesh alert engine to subscriber for live alerting
            try:
                from utils.mesh_alert_engine import get_alert_engine
                alert_engine = get_alert_engine()
                alert_engine.attach_subscriber(self._mqtt_subscriber)
                alert_engine.start()
            except Exception as e:
                logger.debug("Mesh alert engine attach failed (non-fatal): %s", e)

            if self._mqtt_subscriber.is_connected():
                self.ctx.dialog.msgbox(
                    "MQTT Started",
                    "MQTT subscriber is now connected!\n\n"
                    "Nodes will be discovered as messages are received.\n"
                    "Data is automatically cached for map display."
                )
            else:
                refused = self._mqtt_subscriber.get_stats().get("connect_refused")
                self.ctx.dialog.msgbox(
                    "Connection Issue",
                    (f"The broker refused the connection: {refused}.\n"
                     "It keeps trying.\n\n" if refused else
                     "MQTT subscriber started but connection may be pending.\n\n") +
                    "Check your network and broker settings."
                )

        except Exception as e:
            logger.error("Failed to start MQTT subscriber: %s", e)
            self.ctx.dialog.msgbox("Error", f"Failed to start MQTT subscriber:\n{e}")

    def _stop_mqtt_subscriber(self):
        """Stop the MQTT subscriber."""
        if not self._mqtt_subscriber:
            self.ctx.dialog.msgbox("Not Running", "MQTT subscriber is not running.")
            return

        ws_running = self._mqtt_ws_bridge and self._mqtt_ws_bridge.is_running
        ws_note = "\n\nWebSocket bridge will also be stopped." if ws_running else ""

        if self.ctx.dialog.yesno(
            "Stop MQTT",
            f"Stop the MQTT subscriber?\n\n"
            f"Node data will be preserved in cache.{ws_note}"
        ):
            try:
                if self._mqtt_ws_bridge:
                    self._mqtt_ws_bridge.stop()
                    self._mqtt_ws_bridge = None

                self._mqtt_subscriber.stop()
                self._mqtt_subscriber = None
                self.ctx.dialog.msgbox("Stopped", "MQTT subscriber stopped.")
            except Exception as e:
                self.ctx.dialog.msgbox("Error", f"Error stopping subscriber:\n{e}")

    def _show_mqtt_nodes(self):
        """Show nodes discovered via MQTT."""
        nodes = []
        prompt = "Select a node for details, or Back to exit:"
        if self._mqtt_subscriber:
            nodes = self._mqtt_subscriber.get_nodes()

        if not nodes:
            cache_data = self._load_mqtt_cache()
            if cache_data:
                nodes = cache_data
                prompt = "Nodes saved earlier, not live. " + prompt
            else:
                self.ctx.dialog.msgbox(
                    "No Nodes",
                    "No MQTT nodes discovered yet.\n\n"
                    "Start the subscriber and wait for network activity."
                )
                return

        if not nodes:
            self.ctx.dialog.msgbox("No Nodes", "No nodes discovered yet.")
            return

        choices = []
        node_list = nodes[:50]
        for i, node in enumerate(node_list):
            seed_id = ""
            if hasattr(node, 'long_name'):
                name = node.long_name or node.short_name or node.node_id
                seed_id = node.node_id or ""
                last_seen = node.get_age_string()
                health_ind = ""
                if hasattr(node, 'heart_bpm') and node.heart_bpm:
                    health_ind = " [H]"
            elif isinstance(node, dict):
                props = node.get('properties', node)
                name = props.get('name', props.get('id', f'Node {i}'))
                seed_id = props.get('id', '')
                last_seen = _saved_age(props)
                health_ind = ""
            else:
                name = f'Node {i}'
                last_seen = 'unknown'
                health_ind = ""
            # Deterministic LXMFace glyph token — a stable per-node visual tag.
            # whiptail strips ANSI colour from menu items, so the glyph (not a
            # colour) carries the distinction. Stable across restarts.
            glyph = avatar_glyph(seed_string_for_node(str(seed_id))) if seed_id else "  "
            choices.append((str(i), f"{glyph} {str(name)[:18]:<18}{health_ind} ({last_seen})"))

        if len(nodes) > 50:
            choices.append(("more", f"... and {len(nodes) - 50} more nodes"))
        choices.append(("back", "Back"))

        while True:
            selected = self.ctx.dialog.menu(
                f"MQTT Nodes ({len(nodes)})",
                prompt,
                choices
            )

            if selected is None or selected == "back" or selected == "more":
                break

            try:
                idx = int(selected)
                if 0 <= idx < len(node_list):
                    self._show_mqtt_node_details(node_list[idx])
            except (ValueError, IndexError):
                pass

    def _show_mqtt_node_details(self, node):
        """Show detailed information for an MQTT-discovered node."""
        lines = []

        if hasattr(node, 'node_id'):
            lines.append(f"NODE: {node.node_id}")
            lines.append("=" * 50)
            lines.append("")

            lines.append("IDENTITY:")
            lines.append("-" * 50)
            if node.long_name:
                lines.append(f"  Long Name:  {node.long_name}")
            if node.short_name:
                lines.append(f"  Short Name: {node.short_name}")
            if node.hardware_model:
                lines.append(f"  Hardware:   {node.hardware_model}")
            if node.role:
                lines.append(f"  Role:       {node.role}")
            lines.append(f"  Via MQTT:   Yes")
            lines.append(f"  Last Seen:  {node.get_age_string()}")
            lines.append("")

            has_health = (
                (hasattr(node, 'heart_bpm') and node.heart_bpm) or
                (hasattr(node, 'spo2') and node.spo2) or
                (hasattr(node, 'body_temperature') and node.body_temperature)
            )
            if has_health:
                lines.append("HEALTH METRICS:")
                lines.append("-" * 50)
                if hasattr(node, 'heart_bpm') and node.heart_bpm:
                    lines.append(f"  Heart Rate: {node.heart_bpm} BPM")
                if hasattr(node, 'spo2') and node.spo2:
                    lines.append(f"  SpO2:       {node.spo2}%")
                if hasattr(node, 'body_temperature') and node.body_temperature:
                    lines.append(f"  Body Temp:  {node.body_temperature:.1f}C")
                lines.append("")

            if node.voltage or _any_reading(
                    node, "battery_level", "channel_utilization", "air_util_tx"):
                lines.append("DEVICE TELEMETRY:")
                lines.append("-" * 50)
                if node.battery_level is not None:
                    lines.append(f"  Battery:    {battery_text(node.battery_level)}")
                if node.voltage:   # firmware sends 0 for "not measured"
                    lines.append(f"  Voltage:    {node.voltage:.2f}V")
                if node.channel_utilization is not None:
                    chutil = node.channel_utilization
                    warn = " [!]" if chutil > 25 else ""
                    lines.append(f"  ChUtil:     {chutil:.1f}%{warn}")
                if node.air_util_tx is not None:
                    airutil = node.air_util_tx
                    warn = " [!]" if airutil > 7 else ""
                    lines.append(f"  AirUtilTX:  {airutil:.1f}%{warn}")
                lines.append("")

            if _any_reading(node, "temperature", "humidity", "pressure"):
                lines.append("ENVIRONMENT:")
                lines.append("-" * 50)
                if node.temperature is not None:
                    lines.append(f"  Temperature: {node.temperature:.1f}C")
                if node.humidity is not None:
                    lines.append(f"  Humidity:    {node.humidity:.0f}%")
                if node.pressure is not None:
                    lines.append(f"  Pressure:    {node.pressure:.0f} hPa")
                lines.append("")

            if _any_reading(node, "pm25_standard", "pm10_standard", "co2", "iaq"):
                lines.append("AIR QUALITY:")
                lines.append("-" * 50)
                if node.pm25_standard is not None:
                    lines.append(f"  PM2.5:      {node.pm25_standard} ug/m3")
                if node.pm10_standard is not None:
                    lines.append(f"  PM10:       {node.pm10_standard} ug/m3")
                if node.co2 is not None:
                    lines.append(f"  CO2:        {node.co2} ppm")
                if node.iaq is not None:
                    lines.append(f"  IAQ Index:  {node.iaq}")
                lines.append("")

            if _any_reading(node, "snr", "rssi", "hops_away"):
                lines.append("SIGNAL QUALITY:")
                lines.append("-" * 50)
                if node.snr is not None:
                    lines.append(f"  SNR:        {node.snr:.1f} dB")
                if node.rssi is not None:
                    lines.append(f"  RSSI:       {node.rssi} dBm")
                if node.hops_away is not None:
                    lines.append(f"  Hops:       {node.hops_away}")
                lines.append("")

            if node.latitude and node.longitude:
                lines.append("POSITION:")
                lines.append("-" * 50)
                lines.append(f"  Latitude:   {node.latitude:.6f}")
                lines.append(f"  Longitude:  {node.longitude:.6f}")
                if node.altitude:
                    lines.append(f"  Altitude:   {node.altitude}m")
                lines.append("")

            if hasattr(node, 'relay_node') and node.relay_node:
                lines.append("RELAY INFO:")
                lines.append("-" * 50)
                lines.append(f"  Relay Node: !...{node.relay_node:02x}")
                if hasattr(node, 'next_hop') and node.next_hop:
                    lines.append(f"  Next Hop:   !...{node.next_hop:02x}")
                lines.append("")

        else:
            props = node.get('properties', node)
            lines.append(f"NODE: {props.get('id', 'Unknown')}")
            lines.append("=" * 50)
            lines.append(f"Name: {props.get('name', 'Unknown')}")
            lines.append(f"Last heard: {_saved_age(props)} (saved, not live)")

        self.ctx.dialog.msgbox("Node Details", "\n".join(lines))

    def _show_mqtt_stats(self):
        """Show MQTT statistics."""
        lines = ["MQTT STATISTICS", "=" * 40, ""]

        if self._mqtt_subscriber:
            stats = self._mqtt_subscriber.get_stats()

            lines.append("NODE COUNTS:")
            lines.append(f"  Total nodes:      {stats.get('node_count', 0)}")
            lines.append(f"  Online (15 min):  {stats.get('online_count', 0)}")
            lines.append(f"  With position:    {stats.get('with_position', 0)}")
            lines.append("")

            env_count = stats.get('nodes_with_env_metrics', 0)
            aq_count = stats.get('nodes_with_aq_metrics', 0)
            health_count = stats.get('nodes_with_health_metrics', 0)
            if env_count or aq_count or health_count:
                lines.append("SENSOR NODES:")
                if env_count:
                    lines.append(f"  Environment:      {env_count}")
                if aq_count:
                    lines.append(f"  Air Quality:      {aq_count}")
                if health_count:
                    lines.append(f"  Health Metrics:   {health_count}")
                lines.append("")

            chutil_warn = stats.get('nodes_chutil_warning', 0)
            chutil_crit = stats.get('nodes_chutil_critical', 0)
            airutil_warn = stats.get('nodes_airutiltx_warning', 0)
            airutil_crit = stats.get('nodes_airutiltx_critical', 0)
            if chutil_warn or chutil_crit or airutil_warn or airutil_crit:
                lines.append("MESH HEALTH:")
                if chutil_warn:
                    lines.append(f"  ChUtil >25%:      {chutil_warn} nodes")
                if chutil_crit:
                    lines.append(f"  ChUtil >40%:      {chutil_crit} nodes [!]")
                if airutil_warn:
                    lines.append(f"  AirUtil >7%:      {airutil_warn} nodes")
                if airutil_crit:
                    lines.append(f"  AirUtil >10%:     {airutil_crit} nodes [!]")
                lines.append("")

            relay_discovered = stats.get('nodes_discovered_via_relay', 0)
            relay_merged = stats.get('relay_nodes_merged', 0)
            if relay_discovered or relay_merged:
                lines.append("RELAY DISCOVERY:")
                if relay_discovered:
                    lines.append(f"  Via relay:        {relay_discovered}")
                if relay_merged:
                    lines.append(f"  Merged nodes:     {relay_merged}")
                lines.append("")

            lines.append("TRAFFIC:")
            lines.append(f"  Messages recv:    {stats.get('messages_received', 0)}")
            lines.append(f"  Messages rejected:{stats.get('messages_rejected', 0)}")
            lines.append(f"  Reconnect tries:  {stats.get('reconnect_attempts', 0)}")

            if stats.get('connect_time'):
                lines.append("")
                lines.append(f"Connected since: {stats['connect_time']}")
        else:
            cache = self._load_mqtt_cache()
            if cache:
                lines.append(f"Cached nodes: {len(cache)}")
            else:
                lines.append("No data available.")
                lines.append("Start the MQTT subscriber to collect data.")

        self.ctx.dialog.msgbox("MQTT Statistics", "\n".join(lines))

    def _export_mqtt_data(self):
        """Export MQTT node data to file."""
        if not self._mqtt_subscriber and not self._load_mqtt_cache():
            self.ctx.dialog.msgbox("No Data", "No MQTT data to export.")
            return

        export_path = get_real_user_home() / ".local" / "share" / "meshforge" / "mqtt_export.json"

        try:
            if self._mqtt_subscriber:
                nodes = self._mqtt_subscriber.get_nodes()
                nodes_data = []
                for node in nodes:
                    nodes_data.append({
                        'id': node.node_id,
                        'name': node.long_name or node.short_name or node.node_id,
                        'network': 'meshtastic',
                        'lat': node.latitude,
                        'lon': node.longitude,
                        'last_seen': node.get_age_string(),
                        'battery': node.battery_level,
                        'snr': node.snr,
                        'rssi': node.rssi,
                        'hardware': node.hardware_model,
                    })
            else:
                nodes_data = self._load_mqtt_cache()

            export_path.parent.mkdir(parents=True, exist_ok=True)
            with open(export_path, 'w') as f:
                json.dump({'nodes': nodes_data, 'exported_at': time.time()}, f, indent=2)

            self.ctx.dialog.msgbox(
                "Export Complete",
                f"MQTT data exported to:\n{export_path}\n\n"
                f"Nodes exported: {len(nodes_data)}"
            )
        except Exception as e:
            self.ctx.dialog.msgbox("Export Error", f"Failed to export:\n{e}")

    def _load_mqtt_cache(self) -> list:
        """Load cached MQTT nodes from file."""
        cache_path = get_real_user_home() / ".local" / "share" / "meshforge" / "mqtt_nodes.json"
        try:
            if cache_path.exists():
                with open(cache_path) as f:
                    data = json.load(f)
                    if data.get('type') == 'FeatureCollection':
                        return data.get('features', [])
                    return data.get('nodes', [])
        except Exception as e:
            logger.debug("Error loading MQTT cache: %s", e)
        return []

    def _detect_local_channel(self) -> Optional[str]:
        """Channel 0's name from local meshtasticd: the name, "" when the
        primary is unnamed (preset name), None when it could NOT be read.

        Reads through the ONE `--info` parser (utils.meshtastic_info). The old
        loop took the first line containing "name" — a node's longName — and
        the Local preset saved channel 'NodeA",' (2026-11-01). A failed read
        is a WARNING, never a quiet debug line: "+" because the radio could
        not be read is not the same claim as "+" because it is unnamed.
        """
        try:
            cli = shutil.which('meshtastic') or 'meshtastic'
            result = subprocess.run(
                [cli, '--host', 'localhost', '--ch-index', '0', '--info'],
                capture_output=True, text=True, timeout=15
            )
        except (subprocess.SubprocessError, OSError, ValueError) as e:   # ValueError: UnicodeDecodeError from text=True (r2 #1)
            logger.warning("Channel detection: could not run meshtastic --info: %s", e)
            return None
        if result.returncode != 0:
            logger.warning("Channel detection: meshtastic --info exited %s",
                           result.returncode)
            return None
        name = parse_primary_channel_name(result.stdout)
        if name is None:
            logger.warning("Channel detection: no readable primary channel in "
                           "meshtastic --info output")
        return name

    def _saved_state_line(self) -> str:
        """What the saved file IS — ok / legacy / absent / UNREADABLE."""
        from monitoring.mqtt_subscriber import load_settings
        loaded = load_settings()
        if loaded.state == "unreadable":
            return f"Saved settings: UNREADABLE — {loaded.error}"
        if loaded.state == "absent":
            return "Saved settings: none (public defaults)"
        return ("Saved settings: legacy file — Save once to convert"
                if loaded.legacy else "Saved settings: ok")

    def _request_telemetry_menu(self):
        """Request telemetry from ONE node, on the operator's word.

        The background poller was retired 2026-12-01 (MAP-H H9): it opened a
        second meshtasticd PhoneAPI client on a timer (#17). A request here
        reads the :4403 slot first and refuses while it is held or unknown.
        """
        choices = [
            ("single", "Request from Node    Enter node ID manually"),
            ("silent", "No Telemetry Heard   Online nodes, no device metrics"),
            ("back", "Back"),
        ]

        while True:
            choice = self.ctx.dialog.menu(
                "Telemetry Requests",
                "Meshtastic 2.7.13+ nodes no longer broadcast telemetry by\n"
                "default. Ask one node for its device metrics; the answer\n"
                "comes back here (reply / no reply / refused / error).",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "single": ("Request Single Telemetry", self._request_single_telemetry),
                "silent": ("No Telemetry Heard", self._show_silent_nodes),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "MQTTHandler._request_telemetry_menu")

    def _request_single_telemetry(self):
        """Request telemetry from a single node by ID and show the outcome."""
        from utils.telemetry_request import request_telemetry, CLI_DEADLINE_S

        node_id = self.ctx.dialog.inputbox(
            "Request Telemetry",
            "Enter the Meshtastic node ID (e.g., !ba4bf9d0):",
            init="!"
        )
        if not node_id or node_id == "!":
            return

        self.ctx.dialog.infobox(
            "Requesting",
            f"Asking {node_id} for telemetry (up to {CLI_DEADLINE_S} s)...")
        result = request_telemetry(node_id)

        title = {"reply": "Telemetry Received", "no_reply": "No Reply",
                 "unconfirmed": "Reply Not Confirmed", "refused": "Not Sent",
                 "error": "Request Failed"}[result.outcome]
        body = result.line()
        if result.reply_lines:
            body += "\n\n" + "\n".join(f"  {l}" for l in result.reply_lines)
        self.ctx.dialog.msgbox(title, body)

    def _show_silent_nodes(self):
        """Online nodes with no device telemetry heard — the words come from
        utils.telemetry_request.telemetry_heard_screen (one place decides)."""
        from utils.telemetry_request import telemetry_heard_screen

        if not self._mqtt_subscriber:
            self.ctx.dialog.msgbox(
                "MQTT Not Running",
                "Start the MQTT subscriber first to discover nodes."
            )
            return

        nodes = self._mqtt_subscriber.get_nodes()
        if not nodes:
            self.ctx.dialog.msgbox("No Nodes", "No nodes discovered yet.")
            return

        self.ctx.dialog.msgbox(*telemetry_heard_screen(nodes))
