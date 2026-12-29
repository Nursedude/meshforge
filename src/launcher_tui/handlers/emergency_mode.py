"""
Emergency Mode Handler — simplified EMCOMM interface for field operators.

Converted from emergency_mode_mixin.py as part of the mixin-to-registry migration.
Dispatched from the main menu (not a section submenu).

Designed for high-stress field use: minimal menus, clear confirmations,
no unnecessary options.
"""

import re
import subprocess
import time
import logging

from backend import clear_screen
from handler_protocol import BaseHandler
from plugins.eas_alerts import EASAlertsPlugin, format_alert_line
from utils.tx_guard import DEFAULT_MESH_TCP_PORT, assert_tx_allowed

logger = logging.getLogger(__name__)

# Rows of alert detail shown per source. Bounded so one chatty feed
# (FEMA's archive returns 50 nationwide records) cannot push the
# local NOAA/USGS lines off a 24-row field terminal.
_MAX_ALERT_ROWS = 5

# Emergency broadcast prefix for EMCOMM messages
EMCOMM_PREFIX = "[EMCOMM] "


class EmergencyModeHandler(BaseHandler):
    """Simplified EMCOMM interface for field operations.

    This handler owns the emergency mode submenu, dispatched from
    the main menu via tag 'e'. It is NOT a section submenu handler.
    """

    handler_id = "emergency_mode"
    menu_section = "main"

    def menu_items(self):
        return [
            ("e", "Emergency Mode      EMCOMM field operations", None),
        ]

    def execute(self, action):
        if action == "e":
            self._emergency_mode()

    def _get_emcomm_cli(self) -> str:
        """Get meshtastic CLI path with emergency-safe error handling.

        Returns the CLI path or 'meshtastic' as fallback.
        Emergency mode must never crash on CLI lookup.
        """
        try:
            return self.ctx.get_meshtastic_cli()
        except Exception as e:
            logger.warning(f"CLI lookup failed in EMCOMM mode: {e}")
            return 'meshtastic'

    def _emcomm_transport(self):
        """(argv, host, port) for the CLI's transport — never empty, never raises.

        A bare `meshtastic` CLI VID-autodetects a serial port and can open an
        RNode rnsd holds (10-30 audit). Uses the connection chosen in
        Configuration > MeshForge Settings > Meshtastic Connection (default meshtasticd on localhost);
        host/port go to the TX guard so it records the real target. Lazy
        import: EMCOMM must load and send even if that module is broken —
        it then falls back to localhost.
        """
        try:
            from commands.meshtastic import cli_transport_args
            args = cli_transport_args()
        except Exception as e:
            # A REFUSAL (saved serial port is now an RNode) propagates: the
            # caller prints it and sends NOTHING — never another radio.
            if type(e).__name__ == "TransportRefused":
                raise
            logger.warning("EMCOMM transport resolve failed, using localhost: %s", e)
            args = ["--host", "localhost"]
        if len(args) > 1 and args[0] == "--host":
            # Split at the LAST ':' (as Settings stores it); [ipv6]:port keeps
            # its brackets until here (r4 #9).
            val = args[1]
            host, sep, port = val.rpartition(":")
            if not sep or not port.isdigit() or (":" in host and not host.startswith("[")):
                host, port = val, ""
            host = host.strip("[]")
            return args, host, int(port) if port else DEFAULT_MESH_TCP_PORT
        return args, None, None

    def _emergency_mode(self):
        """Run emergency mode — simplified menu for field ops.

        This mode is designed for high-stress field use.
        Every action is individually protected to ensure the menu
        always returns, even if individual operations fail.
        """
        while True:
            choices = [
                ("send", "SEND MESSAGE (broadcast)"),
                ("direct", "SEND DIRECT (to node)"),
                ("status", "WHO IS ONLINE"),
                ("msgs", "RECENT MESSAGES"),
                ("pos", "MY POSITION"),
                ("sos", "SOS BEACON (repeating)"),
                ("alerts", "WEATHER/EAS ALERTS"),
                ("exit", "EXIT Emergency Mode"),
            ]

            choice = self.ctx.dialog.menu(
                "EMERGENCY MODE",
                "EMCOMM Quick Actions — field operations:",
                choices
            )

            if choice is None or choice == "exit":
                break

            dispatch = {
                "send": ("EMCOMM Broadcast", self._emcomm_broadcast),
                "direct": ("EMCOMM Direct Message", self._emcomm_direct),
                "status": ("EMCOMM Node Status", self._emcomm_status),
                "msgs": ("EMCOMM Messages", self._emcomm_messages),
                "pos": ("EMCOMM Position", self._emcomm_position),
                "sos": ("EMCOMM SOS Beacon", self._emcomm_sos_beacon),
                "alerts": ("EMCOMM EAS Alerts", self._emcomm_eas_alerts),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "EmergencyModeHandler._emergency_mode")

    def _emcomm_broadcast(self):
        """Send a broadcast message to all nodes."""
        msg = self.ctx.dialog.inputbox(
            "BROADCAST MESSAGE",
            "Enter message to send to ALL nodes:\n"
            "(Will be prefixed with [EMCOMM])",
            ""
        )

        if msg is None or msg.strip() == "":
            return

        full_msg = f"{EMCOMM_PREFIX}{msg.strip()}"

        if not self.ctx.dialog.yesno(
            "Confirm Broadcast",
            f"Send to ALL nodes?\n\n"
            f"Message: {full_msg}\n\n"
            f"This will transmit on all channels.",
            default_no=True
        ):
            return

        clear_screen()
        print(f"Broadcasting: {full_msg}\n")
        try:
            cli_path = self._get_emcomm_cli()
            targs, thost, tport = self._emcomm_transport()
            assert_tx_allowed(thost, tport, kind="meshtastic_cli",
                              detail="emergency_mode broadcast")
            # Honest-signal: gate "sent" on the real CLI exit code. A non-zero
            # return (no radio, radio busy, TX rejected) must NOT read as sent in
            # an EMCOMM scenario. Mirrors _emcomm_sos_beacon's returncode check.
            result = subprocess.run(
                [cli_path, *targs, '--sendtext', full_msg],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                print("\nMessage sent.")
            else:
                err = (result.stderr or result.stdout or "").strip()
                print(f"\nSEND FAILED (radio/CLI error, rc={result.returncode}).")
                print("The broadcast did NOT go out — check the radio connection.")
                if err:
                    print(f"Details: {err.splitlines()[-1][:200]}")
        except FileNotFoundError:
            print("ERROR: meshtastic CLI not available.")
        except subprocess.TimeoutExpired:
            print("ERROR: Send timed out. Check radio connection.")
        except Exception as e:
            print(f"ERROR: {e}")

        self.ctx.wait_for_enter()

    def _emcomm_direct(self):
        """Send a direct message to a specific node."""
        dest = self.ctx.dialog.inputbox(
            "DIRECT MESSAGE",
            "Enter destination node ID (e.g., !abc12345)\n"
            "or short name:",
            ""
        )

        if dest is None or dest.strip() == "":
            return

        msg = self.ctx.dialog.inputbox(
            "MESSAGE TEXT",
            f"Message to {dest.strip()}:\n"
            "(Will be prefixed with [EMCOMM])",
            ""
        )

        if msg is None or msg.strip() == "":
            return

        full_msg = f"{EMCOMM_PREFIX}{msg.strip()}"
        dest_clean = dest.strip()

        if not re.match(r'^(![\da-fA-F]{6,16}|\^all)$', dest_clean):
            self.ctx.dialog.msgbox(
                "Invalid Destination",
                f"'{dest_clean}' is not a valid node ID.\n"
                "Use format: !abc12345 or ^all"
            )
            return

        if not self.ctx.dialog.yesno(
            "Confirm Direct Message",
            f"Send to: {dest_clean}\n"
            f"Message: {full_msg}",
            default_no=True
        ):
            return

        clear_screen()
        print(f"Sending to {dest_clean}: {full_msg}\n")
        try:
            cli_path = self._get_emcomm_cli()
            targs, thost, tport = self._emcomm_transport()
            assert_tx_allowed(thost, tport, kind="meshtastic_cli",
                              detail="emergency_mode directed")
            # Honest-signal: a directed emergency message must report the real
            # send result — a non-zero exit (unreachable dest, radio rejected,
            # TCP to meshtasticd failed) must NOT print "Message sent."
            result = subprocess.run(
                [cli_path, *targs, '--dest', dest_clean, '--sendtext', full_msg],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                print("\nMessage sent.")
            else:
                err = (result.stderr or result.stdout or "").strip()
                print(f"\nSEND FAILED (radio/CLI error, rc={result.returncode}).")
                print(f"The message to {dest_clean} did NOT go out — check the radio.")
                if err:
                    print(f"Details: {err.splitlines()[-1][:200]}")
        except FileNotFoundError:
            print("ERROR: meshtastic CLI not available.")
        except subprocess.TimeoutExpired:
            print("ERROR: Send timed out. Check radio connection.")
        except Exception as e:
            print(f"ERROR: {e}")

        self.ctx.wait_for_enter()

    def _emcomm_status(self):
        """Show which nodes are currently online."""
        clear_screen()
        print("=== NODES ONLINE ===\n")
        try:
            cli_path = self._get_emcomm_cli()
            targs, _, _ = self._emcomm_transport()
            subprocess.run(
                [cli_path, *targs, '--nodes'],
                timeout=30
            )
        except FileNotFoundError:
            print("ERROR: meshtastic CLI not available.")
            print("Install it in-app from Radio > Install/Reinstall CLI.")
        except subprocess.TimeoutExpired:
            print("ERROR: Command timed out.")
        except Exception as e:
            print(f"ERROR: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _emcomm_messages(self):
        """Show recent messages from the mesh."""
        clear_screen()
        print("=== RECENT MESSAGES ===\n")

        try:
            result = subprocess.run(
                ['journalctl', '-u', 'meshtasticd', '--no-pager',
                 '-n', '100', '--output', 'cat'],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                lines = result.stdout.split('\n')
                msg_lines = [
                    l for l in lines
                    if 'received' in l.lower() or
                       'text' in l.lower() or
                       'message' in l.lower()
                ]
                if msg_lines:
                    for line in msg_lines[-20:]:
                        print(f"  {line.strip()}")
                else:
                    print("  No recent messages found in logs.")
            else:
                print("  Could not read meshtasticd logs.")
        except FileNotFoundError:
            print("  journalctl not available.")
        except subprocess.TimeoutExpired:
            print("  Log read timed out.")
        except Exception as e:
            print(f"  Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _emcomm_position(self):
        """Show current GPS position."""
        clear_screen()
        print("=== MY POSITION ===\n")
        try:
            cli_path = self._get_emcomm_cli()
            targs, _, _ = self._emcomm_transport()
            subprocess.run(
                [cli_path, *targs, '--get', 'position'],
                timeout=30
            )
        except FileNotFoundError:
            print("ERROR: meshtastic CLI not available.")
        except subprocess.TimeoutExpired:
            print("ERROR: Command timed out.")
        except Exception as e:
            print(f"ERROR: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _emcomm_sos_beacon(self):
        """Send repeating SOS beacon messages."""
        if not self.ctx.dialog.yesno(
            "SOS BEACON",
            "This will send repeating SOS messages every 60 seconds.\n\n"
            "USE ONLY IN REAL EMERGENCIES.\n\n"
            "Press Ctrl+C to stop.\n\n"
            "Start SOS beacon?",
            default_no=True
        ):
            return

        info = self.ctx.dialog.inputbox(
            "BEACON INFO",
            "Optional: Your callsign/name and situation:\n"
            "(Press Enter for generic SOS)",
            ""
        )

        if info is None:
            return

        beacon_msg = f"{EMCOMM_PREFIX}SOS"
        if info.strip():
            beacon_msg += f" - {info.strip()}"

        clear_screen()
        print(f"=== SOS BEACON ACTIVE ===\n")
        print(f"Message: {beacon_msg}")
        print(f"Interval: 60 seconds")
        print(f"Press Ctrl+C to stop\n")

        count = 0
        try:
            while True:
                count += 1
                print(f"  [{count}] Sending beacon... ", end="", flush=True)
                try:
                    cli_path = self._get_emcomm_cli()
                    targs, thost, tport = self._emcomm_transport()
                    assert_tx_allowed(thost, tport, kind="meshtastic_cli",
                                      detail="emergency_mode SOS beacon")
                    result = subprocess.run(
                        [cli_path, *targs, '--sendtext', beacon_msg],
                        capture_output=True, timeout=30
                    )
                    if result.returncode == 0:
                        print("SENT")
                    else:
                        print("FAILED (radio error)")
                except FileNotFoundError:
                    print("FAILED (meshtastic not found)")
                    break
                except subprocess.TimeoutExpired:
                    print("TIMEOUT")
                except Exception as e:
                    # e.g. a refused transport: it refuses every time, so stop
                    # and say why rather than loop or escape the screen.
                    print(f"STOPPED ({e})")
                    break

                print(f"  Next beacon in 60s (Ctrl+C to stop)...")
                # Poll every 1s so Ctrl+C is responsive (was 60s sleep)
                for _ in range(60):
                    time.sleep(1)

        except KeyboardInterrupt:
            print(f"\n\nSOS Beacon stopped after {count} transmission(s).")

        self.ctx.wait_for_enter()

    def _emcomm_eas_alerts(self):
        """Check weather and emergency alerts — field-safe implementation.

        HONESTY CONTRACT (2026-09-15, the defect this rewrite exists to kill):
        this screen must NEVER print "no active alerts" unless a feed actually
        ANSWERED. The previous version called get_weather_alerts(), which
        swallowed URLError and returned the same empty list a clear sky
        returns, and rendered it as "No active weather alerts for your area."
        — a positive safety claim manufactured by a dead uplink, in the EMCOMM
        menu, on a kit that duty-cycles its uplink on purpose.

        It now reads FetchOutcome per source (see plugins/eas_alerts.py) and
        renders one of: answered-with-alerts / answered-with-none /
        UNKNOWN-plus-last-known-age / UNKNOWN-and-never-cached.
        """
        clear_screen()
        print("=== WEATHER / EAS ALERTS ===\n")
        print("Checking sources (NOAA, USGS, FEMA)...\n")

        try:
            plugin = EASAlertsPlugin()
            outcomes = plugin.fetch_all_checked()
        except Exception as e:
            # Even a total failure must not imply "clear". Say what we lost.
            print(f"  EAS subsystem unavailable: {type(e).__name__}: {e}")
            print("  ALERT STATUS IS UNKNOWN — this is not an all-clear.")
            print()
            self.ctx.wait_for_enter("Press Enter to continue...")
            return

        any_unknown = False
        try:
            template = plugin.location_is_template()
        except Exception:
            template = True
        if template:
            # Proximity sources would be judged around the TEMPLATE's example
            # point, not this operator's area (live-truth pass 2026-09-25).
            print(f"  ⚠ {plugin.location_notice()}")
            print("  ALERT STATUS FOR YOUR AREA IS UNKNOWN — this is not an all-clear.\n")
            any_unknown = True
        else:
            print(f"  Area: {plugin.location_point()} (from {plugin.location_source()})\n")
        for outcome in outcomes:
            print(f"  {outcome.summary_line()}")

            if outcome.observed:
                shown = outcome.alerts[:_MAX_ALERT_ROWS]
                for i, alert in enumerate(shown, 1):
                    print(f"      {i}. {self._format_alert_line(alert)}")
                extra = len(outcome.alerts) - len(shown)
                if extra > 0:
                    # Never silently truncate: a field operator must know
                    # the list continued past what the screen showed.
                    print(f"      ... and {extra} more not shown")
            else:
                if outcome.status != "disabled":
                    any_unknown = True
                # Last-known-good, explicitly labelled as history.
                for alert in outcome.cached_alerts[:5]:
                    print(f"      (was) {self._format_alert_line(alert)}")
            print()

        if any_unknown:
            print("  ** At least one source could not be reached. **")
            print("  ** Treat its alert picture as UNKNOWN, not clear.  **")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    @staticmethod
    def _format_alert_line(alert) -> str:
        """Delegate to the single shared formatter (see eas_alerts)."""
        return format_alert_line(alert)
