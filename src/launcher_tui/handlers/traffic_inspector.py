"""
Traffic Inspector Handler — mesh traffic visibility TUI (Wireshark-style filters).

Converted from traffic_inspector_mixin.py as part of the mixin-to-registry migration.
Provides packet capture, filtering, path visualization, and traffic statistics.
"""

import os
import subprocess
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List

from handler_protocol import BaseHandler

# Import traffic inspector components
try:
    from monitoring.traffic_inspector import (
        TrafficInspector,
        MeshPacket,
        PacketProtocol,
        DisplayFilter,
        get_traffic_inspector,
        start_packet_capture,
        stop_packet_capture,
        is_capture_running,
    )
    from monitoring.path_visualizer import PathVisualizer, TracedPath
    HAS_INSPECTOR = True
except ImportError:
    HAS_INSPECTOR = False
    TrafficInspector = None
    MeshPacket = None
    get_traffic_inspector = None
    start_packet_capture = None
    stop_packet_capture = None
    is_capture_running = None


class TrafficInspectorHandler(BaseHandler):
    """TUI handler for traffic inspection and packet analysis."""

    handler_id = "traffic_inspector"
    menu_section = "maps_viz"

    def __init__(self):
        super().__init__()
        self._traffic_filter = None

    def menu_items(self):
        return [
            ("traffic", "Traffic Inspector   Packet capture & analysis", None),
        ]

    def execute(self, action):
        if action == "traffic":
            self._menu_traffic_inspector()

    def _get_inspector(self) -> Optional['TrafficInspector']:
        """Get or create the traffic inspector instance."""
        if not HAS_INSPECTOR or get_traffic_inspector is None:
            return None

        try:
            return get_traffic_inspector()
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Traffic Inspector Error",
                f"Failed to initialize Traffic Inspector:\n{e}",
                height=8, width=55
            )
            return None

    def _shared_capture_line(self) -> str:
        """How fresh the SHARED capture DB is — the part "Capture: STOPPED"
        could not say.

        The gateway captures into the same traffic_capture.db this screen
        reads, so on a gateway box the menu said "Capture: STOPPED" beside
        Statistics showing 5,027 packets (moc, 2026-09-26): true of THIS
        process, false as a statement about the box. The newest row's age
        says whether something is writing it; a failed read says UNKNOWN.
        """
        try:
            inspector = get_traffic_inspector() if get_traffic_inspector else None
            if inspector is None:
                return "Shared capture DB: UNKNOWN (inspector unavailable)"
            newest = inspector.get_packets(limit=1)
        except Exception as e:  # the menu still renders; the line says why
            return f"Shared capture DB: UNKNOWN ({type(e).__name__})"
        if not newest:
            return "Shared capture DB: empty"
        age = (datetime.now() - newest[0].timestamp).total_seconds()
        if age < 0:
            return "Shared capture DB: newest packet is in the FUTURE (clock stepped?)"
        m = int(age // 60)
        when = (f"{int(age)}s" if age < 120 else f"{m}m" if m < 120
                else f"{m // 60}h" if m < 2880 else f"{m // 1440}d")
        return f"Shared capture DB: newest packet {when} ago (any process)"

    def _menu_traffic_inspector(self) -> None:
        """Traffic Inspector - mesh traffic visibility with Wireshark-style filters."""
        if not HAS_INSPECTOR:
            self.ctx.dialog.msgbox(
                "Traffic Inspector Not Available",
                "The traffic inspector module is not installed.\n\n"
                "Required: monitoring/traffic_inspector.py",
                height=8, width=50
            )
            return

        while True:
            # Check capture status
            capturing = is_capture_running() if is_capture_running else False
            capture_status = "CAPTURING" if capturing else "STOPPED"
            capture_action = "Stop Capture" if capturing else "Start Capture"

            choice = self.ctx.dialog.menu(
                "Traffic Inspector",
                f"Mesh traffic visibility\n"
                f"Capture in this TUI: {capture_status}\n"
                f"{self._shared_capture_line()}",
                choices=[
                    ("capture", f"{capture_action}        - {'Stop' if capturing else 'Start'} packet capture"),
                    ("1", "View Live Traffic      - Real-time packet stream"),
                    ("2", "Packet List            - Browse captured packets"),
                    ("3", "Apply Filter           - Wireshark-style filtering"),
                    ("4", "Packet Details         - Deep packet inspection"),
                    ("5", "Path Visualization     - Multi-hop path view"),
                    ("6", "Traffic Statistics     - Analyze traffic patterns"),
                    ("7", "View Traffic Log       - Read log file"),
                    ("8", "Filter Reference       - Available filter fields"),
                    ("9", "Export Data            - Export captures/paths"),
                    ("0", "Clear Capture          - Clear captured data"),
                    ("a", "Toggle Archival        - Long-term packet archive"),
                    ("b", "Archive Statistics     - Archive size & counts"),
                    ("c", "Compact Archive        - Remove old archived packets"),
                ],
                height=23, width=68
            )

            if not choice:
                return

            dispatch = {
                "capture": ("Toggle Capture", self._toggle_capture),
                "1": ("Live Traffic", self._traffic_live_view),
                "2": ("Packet List", self._traffic_packet_list),
                "3": ("Apply Filter", self._traffic_apply_filter),
                "4": ("Packet Details", self._traffic_packet_detail),
                "5": ("Path Visualization", self._traffic_path_visualization),
                "6": ("Traffic Statistics", self._traffic_statistics),
                "7": ("Traffic Log", self._traffic_view_log),
                "8": ("Filter Reference", self._traffic_filter_reference),
                "9": ("Export Data", self._traffic_export),
                "0": ("Clear Capture", self._traffic_clear),
                "a": ("Toggle Archival", self._toggle_archival),
                "b": ("Archive Statistics", self._archive_stats),
                "c": ("Compact Archive", self._compact_archive),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "TrafficInspectorHandler._menu_traffic_inspector")

    @staticmethod
    def _meshtastic_feed() -> Optional[bool]:
        """Can THIS process receive Meshtastic packets? meshtastic.receive only
        fires for a radio connection held in this process (2026-11-14
        manager box: "capture active" with no :4403 socket — 0 packets, forever).
        True / False, or None = UNKNOWN (the state could not be read)."""
        try:
            from utils.connection_manager import is_connected
            return bool(is_connected())
        except Exception:
            return None

    @staticmethod
    def _age_text(ts: datetime) -> str:
        age = (datetime.now() - ts).total_seconds()
        if age < 0:
            return "in the FUTURE (clock stepped?)"
        m = int(age // 60)
        return (f"{int(age)}s ago" if age < 120 else f"{m}m ago" if m < 120
                else f"{m // 60}h ago" if m < 2880 else f"{m // 1440}d ago")

    def _toggle_capture(self) -> None:
        """Start or stop packet capture."""
        if not start_packet_capture or not stop_packet_capture or not is_capture_running:
            self.ctx.dialog.msgbox(
                "Capture Not Available",
                "Packet capture functions not available.",
                height=6, width=45
            )
            return

        if is_capture_running():
            # Stop capture
            if stop_packet_capture():
                self.ctx.dialog.msgbox(
                    "Capture Stopped",
                    "Packet capture has been stopped.\n\n"
                    "Captured packets are preserved.",
                    height=8, width=45
                )
            else:
                self.ctx.dialog.msgbox(
                    "Error",
                    "Failed to stop capture.",
                    height=6, width=35
                )
        else:
            # Start capture
            if start_packet_capture():
                feed = self._meshtastic_feed()
                if feed:
                    self.ctx.dialog.msgbox(
                        "Capture Started",
                        "Packet capture is now active.\n\n"
                        "Listening for meshtastic.receive events.\n"
                        "Packets will appear in Live Traffic view.",
                        height=10, width=50
                    )
                elif feed is None:
                    self.ctx.dialog.msgbox(
                        "Capture Started — feed UNKNOWN",
                        "Capture is listening, but whether this TUI holds a\n"
                        "radio connection could not be read (UNKNOWN).\n\n"
                        "If Live Traffic stays at 0, nothing is feeding it.",
                        height=10, width=58
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "Capture Started — no Meshtastic feed",
                        "Capture is listening, but this TUI has\n"
                        "no radio connection to meshtasticd, so\n"
                        "NO Meshtastic packets will arrive here.\n\n"
                        "RNS packets arrive only while the gateway's\n"
                        "RNS capture runs on this box.\n\n"
                        "The capture hook hears only this process's own\n"
                        "radio connection.",
                        height=13, width=60
                    )
            else:
                # Diagnose exactly what failed
                diag_lines = ["Could not start packet capture.\n", "Diagnostics:"]
                try:
                    from utils.safe_import import safe_import
                    _pub, has_pubsub = safe_import('pubsub', 'pub')
                    if not has_pubsub:
                        diag_lines.append("  [FAIL] pubsub module not installed")
                        diag_lines.append("    Fix: pip install pypubsub")  # in-domain-ok: environment-level python dep; the TUI must not self-install from a diagnostics view
                    else:
                        diag_lines.append("  [OK] pubsub module available")
                except Exception:
                    diag_lines.append("  [FAIL] pubsub check error")

                meshtasticd_down = False
                try:
                    from utils.service_check import check_service
                    # ServiceStatus is a dataclass (truthy iff available) — it
                    # has no .get(); the old `svc.get("active")` ALWAYS raised
                    # and silently fell to "could not check", masking the real
                    # state. bool(svc) reads it honestly.
                    svc = check_service("meshtasticd")
                    if svc:
                        diag_lines.append("  [OK] meshtasticd is running")
                    else:
                        diag_lines.append("  [FAIL] meshtasticd is not running")
                        meshtasticd_down = True
                except Exception:
                    diag_lines.append("  [WARN] Could not check meshtasticd")

                if is_capture_running and is_capture_running():
                    diag_lines.append("  [INFO] Capture is already running")

                self.ctx.dialog.msgbox(
                    "Capture Failed",
                    "\n".join(diag_lines),
                    height=16, width=55
                )

                # In-Domain Principle: if the radio daemon is down, offer to
                # start it in-app (profile-gated, applied via the service_check
                # SSOT) instead of handing the operator a shell command.
                if meshtasticd_down:
                    from service_remediation import offer_service_fix
                    offer_service_fix(self.ctx, "meshtasticd", running=False)

    def _traffic_live_view(self) -> None:
        """View live traffic stream."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            stats = inspector.get_capture_stats()

            # Check capture status
            capturing = is_capture_running() if is_capture_running else False
            capture_status = "ACTIVE" if capturing else "STOPPED"

            # Show log file path
            log_path = inspector.get_log_path()
            log_info = f"Log file: {log_path}" if log_path else "Logging: disabled"

            info = [
                "Live Traffic View",
                "=" * 60,
                "",
                f"Capture Status: {capture_status}",
                *([] if not capturing else [
                    "Meshtastic feed: "
                    + {True: "this TUI's radio connection",
                       False: "NONE (no radio connection in this TUI)",
                       None: "UNKNOWN (connection state unreadable)"}[self._meshtastic_feed()]
                ]),
                f"Packets Captured: {stats.get('packets_captured', 0)}",
                f"Not stored (errors): {stats.get('store_errors', 0)}",
                f"Meshtastic: {stats.get('packets_meshtastic', 0)}",
                f"RNS: {stats.get('packets_rns', 0)}",
                f"Bytes: {stats.get('bytes_captured', 0):,}",
                "",
                log_info,
                "",
                "Recent packets:",
                "-" * 60,
            ]

            # Show recent packets
            packets = inspector.get_packets(limit=20)
            if packets:
                info[-2] = f"Recent packets (stored; newest {self._age_text(packets[0].timestamp)}):"
                for pkt in packets[:15]:
                    summary = pkt.get_summary()
                    if len(summary) > 58:
                        summary = summary[:55] + "..."
                    info.append(summary)
            else:
                info.append("No packets captured yet.")
                if not capturing:
                    info.append("")
                    info.append("Capture is NOT running.")
                    info.append("  -> Use 'Start/Stop Capture' from the menu")
                    info.append("")
                    # Check prerequisites
                    try:
                        from utils.safe_import import safe_import
                        _pub, has_pubsub = safe_import('pubsub', 'pub')
                        if not has_pubsub:
                            info.append("  [!] pypubsub not installed")
                            info.append("      pip install pypubsub")
                    except Exception:
                        pass
                    try:
                        from utils.service_check import check_service
                        # ServiceStatus is truthy iff available; .get()
                        # raised and was swallowed, so this never showed.
                        if not check_service("meshtasticd"):
                            info.append("  [!] meshtasticd not running")
                    except Exception:
                        pass
                elif self._meshtastic_feed() is False:
                    info.append("")
                    info.append("Capture is running, but NOTHING feeds it here:")
                    info.append("  this TUI has no radio connection to meshtasticd.")
                else:
                    info.append("")
                    info.append("Capture is running — waiting for packets...")
                    info.append("Traffic will appear once mesh activity occurs.")

            self.ctx.dialog.msgbox(
                "Live Traffic",
                "\n".join(info),
                height=32, width=72
            )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to load traffic view:\n{e}",
                height=8, width=50
            )

    def _traffic_packet_list(self) -> None:
        """Browse captured packets."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            # Get filter if any
            filter_expr = self._traffic_filter

            packets = inspector.get_packets(
                limit=100,
                filter=filter_expr
            )

            if not packets:
                self.ctx.dialog.msgbox(
                    "No Packets",
                    "No packets match the current filter.\n\n"
                    f"Filter: {filter_expr or '(none)'}",
                    height=8, width=50
                )
                return

            # Build menu choices
            choices = []
            for i, pkt in enumerate(packets[:50]):
                time_str = pkt.timestamp.strftime("%H:%M:%S")
                src = pkt.source[:10] if pkt.source else "?"
                port = pkt.port_name[:12] if pkt.port_name else pkt.protocol.value[:12]
                hops = f"h{pkt.hops_label}"
                label = f"{time_str} {src:<10} {port:<12} {hops}"
                choices.append((str(i), label))

            title = f"Captured Packets ({len(packets)} total)"
            if filter_expr:
                title += f"\nFilter: {filter_expr}"

            choice = self.ctx.dialog.menu(
                title,
                "Select a packet to view details",
                choices=choices,
                height=25, width=70
            )

            if choice:
                idx = int(choice)
                if idx < len(packets):
                    self._show_packet_detail(packets[idx])
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to load packet list:\n{e}",
                height=8, width=50
            )

    def _traffic_apply_filter(self) -> None:
        """Apply a display filter."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            current = self._traffic_filter or ''

            # Show filter input
            result = self.ctx.dialog.inputbox(
                "Display Filter",
                "Enter a Wireshark-style filter expression:\n\n"
                "Examples:\n"
                "  mesh.hops > 2\n"
                "  mesh.from == \"!abc123\"\n"
                "  mesh.portnum == 1\n"
                "  mesh.snr >= -5\n\n"
                "Leave empty to clear filter.",
                init=current,
                height=16, width=60
            )

            if result is not None:
                self._traffic_filter = result if result else None

                # Test filter
                if result:
                    test_filter = DisplayFilter(result)
                    if not test_filter.compile():
                        self.ctx.dialog.msgbox(
                            "Filter Warning",
                            "Filter may not parse correctly.\n"
                            "Check syntax and field names.",
                            height=7, width=45
                        )
                    else:
                        # Count matches
                        packets = inspector.get_packets(limit=1000, filter=result)
                        self.ctx.dialog.msgbox(
                            "Filter Applied",
                            f"Filter: {result}\n\n"
                            f"Matching packets: {len(packets)}",
                            height=8, width=50
                        )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to apply filter:\n{e}",
                height=8, width=50
            )

    def _traffic_packet_detail(self) -> None:
        """Select and view packet details."""
        inspector = self._get_inspector()
        if not inspector:
            return

        # Get packet ID
        packet_id = self.ctx.dialog.inputbox(
            "Packet Detail",
            "Enter packet ID to inspect:\n\n"
            "(Use Packet List to find IDs)",
            height=10, width=50
        )

        if packet_id:
            packet = inspector.get_packet(packet_id)
            if packet:
                self._show_packet_detail(packet)
            else:
                self.ctx.dialog.msgbox(
                    "Not Found",
                    f"Packet {packet_id} not found in capture.",
                    height=6, width=40
                )

    def _show_packet_detail(self, packet: 'MeshPacket') -> None:
        """Display detailed packet information."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return
            detail = inspector.format_packet_detail(packet)

            self.ctx.dialog.msgbox(
                f"Packet: {packet.id[:20]}",
                detail,
                height=30, width=75
            )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to display packet details:\n{e}",
                height=8, width=50
            )

    def _traffic_path_visualization(self) -> None:
        """Multi-hop path visualization."""
        if not HAS_INSPECTOR:
            return

        from monitoring.path_visualizer import PathVisualizer

        while True:
            choice = self.ctx.dialog.menu(
                "Path Visualization",
                "Multi-hop message path tracing",
                choices=[
                    ("1", "View Recent Paths    - ASCII path display"),
                    ("2", "Generate HTML View   - Interactive browser view"),
                    ("3", "Trace Message Path   - Trace specific message"),
                    ("4", "Path Statistics      - Aggregate path metrics"),
                ],
                height=12, width=60
            )

            if not choice:
                return

            dispatch = {
                "1": ("ASCII Path View", self._path_ascii_view),
                "2": ("HTML Path View", self._path_html_view),
                "3": ("Trace Message Path", self._path_trace_message),
                "4": ("Path Statistics", self._path_statistics),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "TrafficInspectorHandler._traffic_path_visualization")

    def _path_ascii_view(self) -> None:
        """Show ASCII path visualization."""
        try:
            from monitoring.path_visualizer import PathVisualizer
        except ImportError:
            self.ctx.dialog.msgbox("Error", "Path visualizer not available.", height=6, width=40)
            return

        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            visualizer = PathVisualizer()

            # Get recent packets with path traces
            packets = inspector.get_packets(limit=50)
            for pkt in packets:
                hops = inspector.trace_path(pkt.id)
                if hops:
                    visualizer.add_path_trace(pkt.id, hops)

            if not visualizer.has_paths():
                # No path data available
                self.ctx.dialog.msgbox(
                    "No Path Data",
                    "No path traces available yet.\n\n"
                    "Path data is collected when messages are relayed\n"
                    "through the mesh network.",
                    height=10, width=50
                )
                return

            ascii_view = visualizer.generate_ascii()
            self.ctx.dialog.msgbox(
                "Path Visualization",
                ascii_view,
                height=30, width=82
            )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to generate path visualization:\n{e}",
                height=8, width=55
            )

    def _path_html_view(self) -> None:
        """Generate and open HTML path visualization."""
        try:
            from monitoring.path_visualizer import PathVisualizer
        except ImportError:
            self.ctx.dialog.msgbox("Error", "Path visualizer not available.", height=6, width=40)
            return

        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            visualizer = PathVisualizer()

            # Get recent packets
            packets = inspector.get_packets(limit=100)
            path_count = 0

            for pkt in packets:
                hops = inspector.trace_path(pkt.id)
                if hops:
                    visualizer.add_path_trace(pkt.id, hops)
                    path_count += 1

            used_demo = path_count == 0
            if used_demo:
                # Create demo data if no real paths
                self.ctx.dialog.msgbox(
                    "Generating Demo",
                    "No real path data available.\n"
                    "Generating visualization with sample data...",
                    height=7, width=50
                )

                # Add demo nodes and path
                visualizer.add_node("local", "Local Node", "local")
                visualizer.add_node("relay1", "Relay-1", "relay")
                visualizer.add_node("relay2", "Relay-2", "relay")
                visualizer.add_node("dest", "Destination", "destination")

                from monitoring.traffic_inspector import HopInfo, HopState

                demo_hops = [
                    HopInfo(0, "local", "Local Node", HopState.RECEIVED, snr=12.5, rssi=-85),
                    HopInfo(1, "relay1", "Relay-1", HopState.RELAYED, snr=8.2, rssi=-92, latency_ms=150),
                    HopInfo(2, "relay2", "Relay-2", HopState.RELAYED, snr=5.1, rssi=-98, latency_ms=180),
                    HopInfo(3, "dest", "Destination", HopState.DELIVERED, snr=3.5, rssi=-105, latency_ms=200),
                ]
                visualizer.add_path_trace("demo_path", demo_hops)

            # Generate HTML
            output_path = visualizer.generate(
                **({"title": "SAMPLE DATA, not real traffic"} if used_demo else {}))

            # Provenance: when no real paths existed the graph is demo hops with
            # fabricated SNR/RSSI — the final dialog must say so, not just the
            # dismissable "Generating Demo" prompt above (S6, #74-#77).
            demo_note = (
                "\n*** SAMPLE DATA — not real traffic ***\n"
                "No path data was captured; the graph shows demo hops.\n"
                if used_demo else ""
            )

            # Detect SSH/headless environment
            is_ssh = bool(os.environ.get('SSH_CLIENT') or os.environ.get('SSH_TTY'))
            has_display = bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))

            if is_ssh or not has_display:
                # SSH/headless - show path only, don't try browser
                self.ctx.dialog.msgbox(
                    "Path Visualization Generated",
                    f"HTML visualization saved to:\n{output_path}\n"
                    f"{demo_note}\n"
                    "No graphical display detected.\n"
                    "Copy this file to view in a browser.",
                    height=14, width=60
                )
            else:
                self.ctx.dialog.msgbox(
                    "Path Visualization Generated",
                    f"HTML visualization saved to:\n{output_path}\n"
                    f"{demo_note}\n"
                    "Opening in browser...",
                    height=11, width=60
                )

                # Try to open in browser (only when display available)
                try:
                    webbrowser.open(Path(output_path).as_uri())
                except Exception as e:
                    self.ctx.dialog.msgbox(
                        "Browser Error",
                        f"Could not open browser:\n{e}\n\n"
                        f"Manually open: {output_path}",
                        height=10, width=55
                    )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to generate HTML visualization:\n{e}",
                height=8, width=55
            )

    def _path_trace_message(self) -> None:
        """Trace a specific message's path."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            packet_id = self.ctx.dialog.inputbox(
                "Trace Message Path",
                "Enter packet ID to trace:\n\n"
                "(Use Packet List to find IDs)",
                height=10, width=50
            )

            if packet_id:
                hops = inspector.trace_path(packet_id)
                if hops:
                    from monitoring.path_visualizer import TracedPath

                    path = TracedPath.from_hop_list(f"trace_{packet_id[:8]}", hops, packet_id)
                    visualizer = PathVisualizer()
                    visualizer.add_path(path)

                    report = visualizer.format_path_report(path)
                    self.ctx.dialog.msgbox(
                        f"Path Trace: {packet_id[:16]}",
                        report,
                        height=30, width=75
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Path Data",
                        f"No path trace available for packet:\n{packet_id}",
                        height=7, width=50
                    )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to trace message path:\n{e}",
                height=8, width=50
            )

    def _path_statistics(self) -> None:
        """Show path statistics."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            from monitoring.path_visualizer import PathVisualizer

            visualizer = PathVisualizer()

            # Collect path data
            packets = inspector.get_packets(limit=200)
            for pkt in packets:
                hops = inspector.trace_path(pkt.id)
                if hops:
                    visualizer.add_path_trace(pkt.id, hops)

            stats = visualizer.get_path_stats()

            if not stats or stats.get('total_paths', 0) == 0:
                self.ctx.dialog.msgbox(
                    "No Statistics",
                    "No path data available for statistics.",
                    height=6, width=45
                )
                return

            info = [
                "Path Statistics",
                "=" * 50,
                "",
                f"Total Paths Traced: {stats.get('total_paths', 0)}",
                f"Success Rate:       {stats.get('success_rate', 0)*100:.1f}%",
                f"Average Hops:       {stats.get('avg_hops', 0):.1f}",
                f"Maximum Hops:       {stats.get('max_hops', 0)}",
                "",
                "Signal Quality:",
                f"  Average SNR:      {stats.get('avg_snr', 'N/A')}",
                f"  Minimum SNR:      {stats.get('min_snr', 'N/A')}",
                "",
                "Latency:",
                f"  Average:          {stats.get('avg_latency_ms', 'N/A')} ms",
                "",
                f"Unique Nodes:       {stats.get('unique_nodes', 0)}",
                "",
                "=" * 50,
            ]

            self.ctx.dialog.msgbox(
                "Path Statistics",
                "\n".join(info),
                height=24, width=55
            )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to calculate path statistics:\n{e}",
                height=8, width=50
            )

    def _traffic_statistics(self) -> None:
        """Show traffic statistics."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            stats = inspector.get_stats()
            output = inspector.format_stats(stats)

            self.ctx.dialog.msgbox(
                "Traffic Statistics",
                output,
                height=30, width=75
            )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to load traffic statistics:\n{e}",
                height=8, width=50
            )

    def _traffic_view_log(self) -> None:
        """View the traffic log file."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            log_path = inspector.get_log_path()
            if not log_path:
                self.ctx.dialog.msgbox(
                    "Logging Disabled",
                    "Traffic logging is not enabled.",
                    height=6, width=40
                )
                return

            log_file = Path(log_path)

            if not log_file.exists():
                self.ctx.dialog.msgbox(
                    "No Log File",
                    f"Log file does not exist yet:\n{log_path}\n\n"
                    "Traffic will be logged when packets are captured.",
                    height=10, width=60
                )
                return

            # Read last 50 lines of log
            try:
                with open(log_path, 'r') as f:
                    lines = f.readlines()

                # Show last 40 lines (or all if less)
                display_lines = lines[-40:] if len(lines) > 40 else lines
                content = "".join(display_lines)

                if len(lines) > 40:
                    content = f"... (showing last 40 of {len(lines)} lines)\n\n" + content

                content += f"\n\nLog file: {log_path}"

                self.ctx.dialog.msgbox(
                    "Traffic Log",
                    content,
                    height=35, width=105
                )
            except IOError as e:
                self.ctx.dialog.msgbox(
                    "Error",
                    f"Failed to read log file:\n{e}",
                    height=8, width=50
                )

        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to view traffic log:\n{e}",
                height=8, width=50
            )

    def _traffic_filter_reference(self) -> None:
        """Show available filter fields."""
        fields = DisplayFilter.get_available_fields() if HAS_INSPECTOR else {}

        lines = [
            "Available Filter Fields",
            "=" * 60,
            "",
            "Usage: field operator value",
            "Operators: ==, !=, >, >=, <, <=, contains, matches",
            "",
            "Examples:",
            '  mesh.hops > 2',
            '  mesh.from == "!abc123"',
            '  mesh.snr >= -5 and mesh.portnum == 1',
            '',
            "=" * 60,
            "",
        ]

        for abbrev, desc in sorted(fields.items()):
            lines.append(f"  {abbrev:<20} {desc}")

        self.ctx.dialog.msgbox(
            "Filter Reference",
            "\n".join(lines),
            height=30, width=70
        )

    def _traffic_export(self) -> None:
        """Export traffic data."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            choice = self.ctx.dialog.menu(
                "Export Data",
                "Choose export format",
                choices=[
                    ("1", "JSON         - Full packet data"),
                    ("2", "CSV          - Packet summary"),
                    ("3", "Path HTML    - Path visualization"),
                ],
                height=11, width=50
            )

            if not choice:
                return

            try:
                from utils.paths import get_real_user_home
            except ImportError:
                from pathlib import Path
                get_real_user_home = Path.home

            export_dir = get_real_user_home() / ".cache" / "meshforge" / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = None

            if choice == "1":
                # JSON export
                import json
                packets = inspector.get_packets(limit=1000)
                data = [p.to_dict() for p in packets]
                output_path = export_dir / f"traffic_{timestamp}.json"
                with open(output_path, 'w') as f:
                    json.dump(data, f, indent=2)

            elif choice == "2":
                # CSV export
                packets = inspector.get_packets(limit=1000)
                output_path = export_dir / f"traffic_{timestamp}.csv"
                with open(output_path, 'w') as f:
                    f.write("id,timestamp,direction,protocol,source,destination,port,hops,snr,rssi,size\n")
                    for p in packets:
                        f.write(f"{p.id},{p.timestamp.isoformat()},{p.direction.value},"
                                f"{p.protocol.value},{p.source},{p.destination},"
                                f"{p.port_name},"
                                + ",".join("" if v is None else str(v) for v in (p.hops_taken, p.snr, p.rssi))
                                + f",{p.size}\n")

            elif choice == "3":
                # Path HTML export
                from monitoring.path_visualizer import PathVisualizer
                visualizer = PathVisualizer()
                packets = inspector.get_packets(limit=100)
                for pkt in packets:
                    hops = inspector.trace_path(pkt.id)
                    if hops:
                        visualizer.add_path_trace(pkt.id, hops)
                output_path = visualizer.generate(str(export_dir / f"paths_{timestamp}.html"))

            if output_path:
                self.ctx.dialog.msgbox(
                    "Export Complete",
                    f"Data exported to:\n{output_path}",
                    height=7, width=55
                )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to export data:\n{e}",
                height=8, width=50
            )

    def _traffic_clear(self) -> None:
        """Clear captured traffic data."""
        try:
            inspector = self._get_inspector()
            if not inspector:
                return

            confirm = self.ctx.dialog.yesno(
                "Clear Capture Data",
                "This will delete all captured packets.\n\n"
                "Are you sure?",
                height=8, width=45
            )

            if confirm:
                count = inspector.clear()
                self._traffic_filter = None
                self.ctx.dialog.msgbox(
                    "Cleared",
                    f"Deleted {count} packets from capture.",
                    height=6, width=40
                )
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Error",
                f"Failed to clear capture data:\n{e}",
                height=8, width=50
            )

    # --- Packet Archive (Meshstellar-inspired) ---

    def _toggle_archival(self) -> None:
        """Toggle long-term packet archival on/off."""
        inspector = self._get_inspector()
        if not inspector:
            return

        if inspector.is_archival_enabled():
            inspector.disable_archival()
            self.ctx.dialog.msgbox(
                "Archival Disabled",
                "Packet archival has been disabled.\n"
                "Existing archived data is preserved.",
                height=8, width=50
            )
        else:
            inspector.enable_archival()
            self.ctx.dialog.msgbox(
                "Archival Enabled",
                "Long-term packet archival is now active.\n\n"
                "Raw packets will be stored in a separate archive\n"
                "database for historical analysis.",
                height=10, width=55
            )

    def _archive_stats(self) -> None:
        """Display packet archive statistics."""
        inspector = self._get_inspector()
        if not inspector:
            return

        stats = inspector.get_archive_stats()
        if "error" in stats:
            self.ctx.dialog.msgbox(
                "Archive Error",
                f"Failed to read archive stats:\n{stats['error']}",
                height=8, width=50
            )
            return

        status = "ENABLED" if inspector.is_archival_enabled() else "DISABLED"
        lines = [
            f"Status:           {status}",
            f"Total packets:    {stats.get('total_packets', 0):,}",
            f"Total bytes:      {stats.get('total_bytes', 0):,}",
            f"Database size:    {stats.get('db_size_mb', 0):.1f} MB",
            f"Retention:        {stats.get('max_age_days', 30)} days",
            f"Session archived: {stats.get('session_archived', 0):,}",
            "",
            f"Oldest packet:    {stats.get('oldest_packet', 'N/A')}",
            f"Newest packet:    {stats.get('newest_packet', 'N/A')}",
        ]

        protocols = stats.get("protocols", {})
        if protocols:
            lines.append("")
            lines.append("By protocol:")
            for proto, count in sorted(protocols.items()):
                lines.append(f"  {proto}: {count:,}")

        self.ctx.dialog.msgbox(
            "Packet Archive Statistics",
            "\n".join(lines),
            height=20, width=55
        )

    def _compact_archive(self) -> None:
        """Compact the packet archive by removing old packets."""
        inspector = self._get_inspector()
        if not inspector:
            return

        stats = inspector.get_archive_stats()
        total = stats.get("total_packets", 0)

        confirm = self.ctx.dialog.yesno(
            "Compact Archive",
            f"Remove archived packets older than "
            f"{stats.get('max_age_days', 30)} days?\n\n"
            f"Current archive: {total:,} packets, "
            f"{stats.get('db_size_mb', 0):.1f} MB",
            height=10, width=55
        )

        if confirm:
            removed = inspector.compact_archive()
            self.ctx.dialog.msgbox(
                "Compaction Complete",
                f"Removed {removed:,} old packets from archive.",
                height=7, width=45
            )
