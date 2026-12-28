"""
Quick Actions Handler — single-key shortcuts for common NOC operations.

Converted from quick_actions_mixin.py as part of the mixin-to-registry migration.
Dispatched from the main menu (not a section submenu).
"""

import logging
import subprocess

from backend import clear_screen
from handler_protocol import BaseHandler

logger = logging.getLogger(__name__)

# Centralized service checking — first-party, always available
from utils.service_check import (
    check_systemd_service, check_process_running, check_port,
    check_rns_shared_instance, check_service, ServiceState,
    apply_config_and_restart, get_rns_shared_instance_info, restart_service,
)
from utils.paths import ReticulumPaths, path_present

# First-party modules for quick actions
from utils.report_generator import generate_report
from utils.node_inventory import NodeInventory
from utils.gps_integration import GPSManager
from utils.diagnostic_engine import get_diagnostic_engine
from utils.channel_scan import ChannelMonitor

# Quick action definitions: (tag, description, method_name)
QUICK_ACTIONS = [
    ('s', 'Service status overview', '_qa_service_status'),
    ('w', 'Space weather (SFI, Kp, bands)', '_qa_space_weather'),
    ('n', 'Node list (meshtastic --nodes)', '_qa_node_list'),
    ('i', 'Node inventory (tracked nodes)', '_qa_node_inventory'),
    ('G', 'GPS position / distance to nodes', '_qa_gps_position'),
    ('l', 'Follow logs (meshtasticd)', '_qa_follow_logs'),
    ('r', 'Restart meshtasticd', '_qa_restart_meshtasticd'),
    ('R', 'Restart rnsd', '_qa_restart_rnsd'),
    ('p', 'Port / network check', '_qa_port_check'),
    ('g', 'Generate status report', '_qa_generate_report'),
    ('d', 'Run diagnostics', '_qa_run_diagnostics'),
    ('c', 'Channel activity scan', '_qa_channel_scan'),
    ('u', 'Check for software updates', '_qa_check_updates'),
    ('m', 'Generate coverage map', '_qa_coverage_map'),
]


class QuickActionsHandler(BaseHandler):
    """Single-key shortcuts for frequent NOC operations.

    This handler owns the quick_actions submenu, dispatched from
    the main menu via tag 'q'. It is NOT a section submenu handler.
    """

    handler_id = "quick_actions"
    menu_section = "main"

    def menu_items(self):
        return [
            ("q", "Quick Actions       Single-key NOC shortcuts", None),
        ]

    def execute(self, action):
        if action == "q":
            self._quick_actions_menu()

    def _quick_actions_menu(self):
        """Display quick actions menu with single-key shortcuts."""
        while True:
            choices = [(tag, desc) for tag, desc, _ in QUICK_ACTIONS]
            choices.append(('b', 'Back to main menu'))

            choice = self.ctx.dialog.menu(
                "Quick Actions",
                "Single-key shortcuts (press letter to select):",
                choices
            )

            if choice is None or choice == 'b':
                break

            for tag, desc, method_name in QUICK_ACTIONS:
                if choice == tag:
                    method = getattr(self, method_name, None)
                    if method:
                        self.ctx.safe_call(desc, method)
                    break

    def _qa_service_status(self):
        """Quick: show all service statuses."""
        clear_screen()
        print("=== Quick Service Status ===\n")

        services = ['meshtasticd', 'rnsd', 'mosquitto', 'meshforge']
        warnings = []
        for svc in services:
            if svc == 'meshforge':
                svc_status = None
                try:
                    svc_status = check_service(svc)
                except Exception:
                    pass
                if svc_status is not None and svc_status.available:
                    print(f"  * {svc:<18} running (service)")
                elif svc_status is not None and svc_status.state in (
                    ServiceState.FAILED, ServiceState.DEGRADED
                ):
                    print(f"  ! {svc:<18} FAILED (service)")
                else:
                    # No active/failed unit — this code IS the running TUI.
                    print(f"  * {svc:<18} running (interactive)")
                continue

            try:
                svc_status = check_service(svc)
                _, is_enabled = check_systemd_service(svc)

                boot_info = ""
                if svc_status.available and not is_enabled:
                    boot_info = "  (not enabled at boot)"
                    warnings.append(svc)

                if svc_status.available:
                    if svc == 'rnsd' and not check_rns_shared_instance(
                        ReticulumPaths.get_configured_instance_name()
                    ):
                        print(f"  ! {svc:<18} running (shared instance not available)")
                    else:
                        print(f"  * {svc:<18} running{boot_info}")
                elif svc_status.state in (ServiceState.FAILED, ServiceState.DEGRADED):
                    # Revived: check_systemd_service only returned active/inactive,
                    # so the old `status == 'failed'` branch was dead — a FAILED
                    # service read as plain "inactive" (#74-#77).
                    print(f"  ! {svc:<18} FAILED")
                else:
                    print(f"  - {svc:<18} {svc_status.state.value}")
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("Service status check for %s failed: %s", svc, e)
                print(f"  ? {svc:<18} unknown")

        try:
            bridge_running = check_process_running('rns_bridge')
            bridge_status = "running" if bridge_running else "not running"
            sym = "*" if bridge_running else "-"
            print(f"  {sym} {'rns_bridge':<18} {bridge_status}")
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("Bridge process check failed: %s", e)
            print(f"  ? {'rns_bridge':<18} unknown")

        if warnings:
            print(f"\n  Warning: {', '.join(warnings)} running but won't start on reboot.")
            print("  Fix in-app: Mesh Networks > Service Control offers enable-at-boot.")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_node_list(self):
        """Quick: show meshtastic node list."""
        clear_screen()
        print("=== Node List ===\n")
        try:
            from commands.meshtastic import cli_transport_args
            cli_path = self.ctx.get_meshtastic_cli()
            subprocess.run(
                [cli_path, *cli_transport_args(), '--nodes'],
                timeout=30
            )
        except FileNotFoundError:
            print("Error: 'meshtastic' CLI not installed.")
            print("Install it in-app from Radio > Install/Reinstall CLI.")
        except subprocess.TimeoutExpired:
            print("Error: Command timed out. Is meshtasticd running?")
        except Exception as e:
            print(f"Error: {e}")
        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_follow_logs(self):
        """Quick: follow meshtasticd journal logs."""
        clear_screen()
        print("=== meshtasticd Logs (Ctrl+C to stop, auto-exits after 2 min) ===\n")
        try:
            subprocess.run(
                ['journalctl', '-fu', 'meshtasticd', '--no-pager', '-n', '50'],
                timeout=120
            )
        except subprocess.TimeoutExpired:
            pass
        except KeyboardInterrupt:
            pass
        except Exception as e:
            print(f"Error: {e}")
            self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_restart_meshtasticd(self):
        """Quick: restart meshtasticd; result + status shown in-pane (Class 3)."""
        try:
            success, msg = apply_config_and_restart('meshtasticd')
        except Exception as e:
            self.ctx.dialog.textbox("Restart meshtasticd", f"Error: {e}")
            return

        if self.ctx.status_bar:
            self.ctx.status_bar.invalidate()

        status = self._capture_command(
            ['systemctl', 'status', 'meshtasticd', '--no-pager', '-l'], timeout=10)
        self.ctx.dialog.textbox("Restart meshtasticd", f"{msg}\n\n{status}")

    def _qa_restart_rnsd(self):
        """Quick: restart rnsd; result + status shown in-pane (Class 3)."""
        # #69 repair order: RNS clients down → rnsd → rnsd OWNS @rns →
        # clients up. A bare restart let a client host the shared instance.
        try:
            from handlers._rns_repair import restart_rnsd_reported
            self.ctx.dialog.infobox("Restart rnsd",
                                    "Restarting rnsd (RNS clients first)...")
            _ok, msg = restart_rnsd_reported()
        except Exception as e:
            self.ctx.dialog.textbox("Restart rnsd", f"Error: {e}")
            return

        if self.ctx.status_bar:
            self.ctx.status_bar.invalidate()

        status = self._capture_command(
            ['systemctl', 'status', 'rnsd', '--no-pager', '-l'], timeout=10)
        self.ctx.dialog.textbox("Restart rnsd", f"{msg}\n\n{status}")

    def _qa_port_check(self):
        """Quick: check network ports."""
        clear_screen()
        print("=== Port Check ===\n")

        ports = [
            (4403, 'meshtasticd TCP API'),
            (9443, 'meshtasticd Web Client'),
            (1883, 'MQTT broker'),
        ]

        for port, desc in ports:
            try:
                port_open = check_port(port, host='127.0.0.1', timeout=1.0)
                if port_open:
                    print(f"  * {port:<6} {desc}")
                else:
                    print(f"  - {port:<6} {desc} (not listening)")
            except (OSError, ValueError) as e:
                logger.debug("Port %d check failed: %s", port, e)
                print(f"  ? {port:<6} {desc} (check failed)")

        # RNS shared instance: on Linux an abstract AF_UNIX socket
        # (@rns/<instance>), NOT a port — it used to print as "37428".
        # Presence only: WHO holds it (rnsd vs a #69 squatter) is not
        # checked here; RNS › Diagnostics does that.
        instance = ReticulumPaths.get_configured_instance_name()
        try:
            si = get_rns_shared_instance_info(instance)
            if si.get('available'):
                print(f"  * RNS shared instance: {si.get('detail', '')}")
                print("           (present — owner not checked here; "
                      "see RNS › Diagnostics)")
            else:
                print(f"  - RNS shared instance @rns/{instance} (not present)")
        except (OSError, ValueError) as e:
            logger.debug("RNS shared instance check failed: %s", e)
            print(f"  ? RNS shared instance @rns/{instance} (check failed)")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_generate_report(self):
        """Quick: generate and display a status report."""
        clear_screen()
        print("Generating status report...\n")

        try:
            report = generate_report()
            lines = report.split('\n')
            for i, line in enumerate(lines):
                print(line)
                if (i + 1) % 40 == 0 and i + 1 < len(lines):
                    try:
                        resp = input("\n--- More (Enter=continue, q=quit) ---\n")
                    except (KeyboardInterrupt, EOFError):
                        print()
                        break
                    if resp.strip().lower() == 'q':
                        break
        except Exception as e:
            print(f"Error generating report: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_node_inventory(self):
        """Quick: show tracked node inventory."""
        clear_screen()
        print("=== Node Inventory ===\n")

        try:
            from utils.paths import get_real_user_home

            path = get_real_user_home() / ".config" / "meshforge" / "node_inventory.json"
            inv = NodeInventory(path=path)

            stats = inv.get_stats()
            print(f"  Total nodes:    {stats['total']}")
            print(f"  Online:         {stats['online']}")
            print(f"  Offline:        {stats['offline']}")
            print(f"  Stale (>7d):    {stats['stale']}")
            print(f"  With position:  {stats['with_position']}")

            if stats['total'] > 0:
                nodes = [n for n in inv.get_all_nodes() if not n.is_stale]
                if nodes:
                    print(f"\n  {'ID':<12} {'Name':<20} {'Status':<8} {'SNR':>5}  {'Hardware'}")
                    print(f"  {'-'*12} {'-'*20} {'-'*8} {'-'*5}  {'-'*12}")
                    for node in nodes[:25]:
                        name = node.display_name[:20]
                        nid = node.node_id[:12]
                        status = node.status
                        snr = f"{node.last_snr:.1f}" if node.last_snr is not None else "  -"
                        hw = node.hardware[:12] if node.hardware else "-"
                        print(f"  {nid:<12} {name:<20} {status:<8} {snr:>5}  {hw}")
                    if len(nodes) > 25:
                        print(f"\n  ... and {len(nodes) - 25} more nodes")

                if stats['roles']:
                    roles_str = ", ".join(f"{r}: {c}" for r, c in stats['roles'].items())
                    print(f"\n  Roles: {roles_str}")
            else:
                print("\n  No nodes tracked.")
                # Nothing in MeshForge writes this inventory today (TUI audit
                # finding 6); the old hint promised MQTT / CLI would fill it.
                print("  Note: no MeshForge component currently writes this")
                print("  inventory — press 'n' (Node list) for the radio's live nodes.")

        except Exception as e:
            logger.debug(f"Node inventory quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_gps_position(self):
        """Quick: show GPS position and distance to nodes."""
        clear_screen()
        print("=== GPS Position ===\n")

        try:
            from utils.paths import get_real_user_home

            config_path = get_real_user_home() / ".config" / "meshforge" / "operator_position.json"
            gps = GPSManager(config_path=config_path)

            nodes = []
            try:
                from utils.node_inventory import NodeInventory as _NodeInv
                inv_path = get_real_user_home() / ".config" / "meshforge" / "node_inventory.json"
                inv = _NodeInv(path=inv_path)
                for node in inv.get_all_nodes():
                    if node.has_position:
                        nodes.append({
                            'id': node.node_id,
                            'name': node.display_name,
                            'lat': node.lat,
                            'lon': node.lon,
                        })
            except Exception as e:
                logger.debug("Node inventory for GPS report unavailable: %s", e)

            report = gps.format_position_report(nodes=nodes if nodes else None)
            print(f"  {report.replace(chr(10), chr(10) + '  ')}")

            print()
            if gps.gpsd_available:
                print("  gpsd: connected")
            else:
                print("  gpsd: not available")
                if not gps.has_position:
                    # "Tools > GPS" does not exist (TUI audit finding 6).
                    print("  No position source: start gpsd with a GPS attached.")
            self._gps_bridge_section(gps.gpsd_available)

        except Exception as e:
            logger.debug(f"GPS quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _gps_bridge_section(self, gpsd_up: bool):
        """Say whether the radio gets this GPS too, and offer to set it up."""
        from utils import gps_bridge

        if not path_present(gps_bridge.UNIT_FILE) and not (gpsd_up and gps_bridge.can_install()):
            return      # nothing to share, or nothing to share it with
        state, detail = gps_bridge.status()
        print(f"  GPS for the radio: {detail}")
        if state not in (gps_bridge.ABSENT, gps_bridge.PARTIAL) or not gpsd_up:
            return
        declined = gps_bridge.declined_marker()
        try:
            answered = path_present(declined)
        except OSError as e:
            logger.debug("GPS bridge answer unreadable: %s", e)
            answered = True     # never nag on a file we cannot check
        if state == gps_bridge.ABSENT and answered:
            print("  To set it up: sudo scripts/gps_bridge_setup.sh install")
            return
        if not self.ctx.dialog.yesno(
            "Share GPS with the radio?",
            "meshtasticd is not using this GPS.\n\n"
            "Set up the GPS bridge? The radio will then broadcast this box's\n"
            "live GPS position on the mesh, blurred to your channel's\n"
            "position-precision setting. The clock keeps using the GPS.\n\n"
            "Undo: sudo scripts/gps_bridge_setup.sh remove",
        ):
            try:
                declined.parent.mkdir(parents=True, exist_ok=True)
                declined.touch()
            except OSError as e:
                logger.debug("could not remember the GPS bridge answer: %s", e)
            return
        ok, msg = gps_bridge.install()
        if not ok:
            self.ctx.dialog.msgbox("GPS bridge not installed", msg)
            return
        if self.ctx.dialog.yesno(
            "Restart the radio?",
            msg + "\n\nRestart meshtasticd now? The radio is off the mesh for a few seconds.",
        ):
            ok, msg = restart_service('meshtasticd')
            self.ctx.dialog.msgbox("Radio restart", msg if ok else f"FAILED: {msg}")

    def _qa_run_diagnostics(self):
        """Quick: run diagnostic engine health check."""
        clear_screen()
        print("=== Diagnostic Health Check ===\n")

        try:
            engine = get_diagnostic_engine()
            summary = engine.get_health_summary()

            print(f"  Overall Health:    {summary['overall_health']}")
            print(f"  Symptoms (1h):     {summary['symptoms_last_hour']}")
            print(f"  Total Diagnoses:   {summary['stats'].get('diagnoses_made', 0)}")
            print(f"  Auto-Recoveries:   {summary['stats'].get('auto_recoveries', 0)}")
            print(f"  Rules Loaded:      {summary['stats'].get('rules_loaded', 0)}")

            recent = engine.get_recent_diagnoses(limit=5)
            if recent:
                print(f"\n  Recent Issues ({len(recent)}):")
                for d in recent[-5:]:
                    cat = d.symptom.category.value
                    print(f"    [{cat}] {d.likely_cause[:60]}")
            else:
                # The engine diagnoses only what is REPORTED to it (an
                # on-demand AI diagnose); an empty list is silence.
                print("\n  No diagnoses recorded — nothing has reported a symptom to")
                print("  this process. Silence is not health.")

        except Exception as e:
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_channel_scan(self):
        """Quick: show channel activity scan."""
        clear_screen()
        print("=== Channel Activity ===\n")

        try:
            monitor = ChannelMonitor()

            channels = monitor.query_device_channels()
            if not channels:
                print("  (Could not query device channels)")
                print("  Showing activity from MQTT monitoring only.")
                print()

            report = monitor.get_activity_report()
            print(f"  {report.replace(chr(10), chr(10) + '  ')}")

        except Exception as e:
            logger.debug(f"Channel scan quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_space_weather(self):
        """Quick: show space weather snapshot."""
        clear_screen()
        print("=== Space Weather ===\n")

        try:
            from commands import propagation as prop_mod
            from .propagation import _or_unavailable, _sfu, noaa_time

            result = prop_mod.get_space_weather()
            if not result.success:
                print(f"  Could not fetch data: {result.message}")
                self.ctx.wait_for_enter("Press Enter to continue...")
                return

            d = result.data
            print(f"  Solar Flux (SFI):  {_sfu(d.get('solar_flux'))}")
            print(f"    measured:        {noaa_time(d.get('solar_flux_time'))}")
            print(f"  Kp Index:          {_or_unavailable(d.get('k_index'))}")
            print(f"  A Index:           {_or_unavailable(d.get('a_index'))}")
            print(f"  X-ray:             {_or_unavailable(d.get('xray_flux'))}")
            print(f"  Geomagnetic:       {d.get('geomag_storm', 'UNKNOWN')}")

            bands = d.get('band_conditions', {})
            if bands:
                print(f"\n  HF Band Conditions:")
                for band, cond in bands.items():
                    print(f"    {band:<12s} {cond}")
            else:
                print("\n  HF Band Conditions: unavailable (needs solar flux and Kp)")

            print(f"\n  Source: {d.get('source', 'NOAA SWPC')}")

        except Exception as e:
            logger.debug(f"Space weather quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_check_updates(self):
        """Quick: check for available software updates."""
        clear_screen()
        print("=== Software Update Check ===\n")

        try:
            from utils.safe_import import safe_import
            _check_all_versions, _VersionInfo, _has = safe_import(
                'updates.version_checker', 'check_all_versions', 'VersionInfo'
            )
            if not _has:
                print("  Version checker not available.")
                print("  Ensure updates/version_checker.py exists.")
                self.ctx.wait_for_enter("Press Enter to continue...")
                return

            print("  Checking versions...\n")
            versions = _check_all_versions()

            updates_count = 0
            for key, info in versions.items():
                installed = info.installed or "Not installed"
                latest = info.latest or "Unknown"
                flag = ""
                # Count only actionable updates (matches the status badge and
                # Update All); flag real-but-not-batched ones distinctly so the
                # scalar never overpromises (the 2026-07-16 nag).
                if info.actionable:
                    flag = " << UPDATE AVAILABLE"
                    updates_count += 1
                elif info.update_available and getattr(info, 'out_of_band', False):
                    flag = " << update: flash manually"
                elif info.update_available and getattr(info, 'dedicated_flow', False):
                    flag = " << self-update available"
                elif info.update_available and info.held:
                    flag = " << held (pinned)"
                print(f"  {info.name:<25s} {installed:<12s} -> {latest}{flag}")

            print(f"\n  {'=' * 50}")
            if updates_count:
                print(f"  {updates_count} update(s) available!")
                print("  Go to: Configuration > Software Updates")
            else:
                print("  All components up to date!")

        except Exception as e:
            logger.debug(f"Update check quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")

    def _qa_coverage_map(self):
        """Quick: generate and open a coverage map."""
        clear_screen()
        print("=== Coverage Map ===\n")

        try:
            # Try to find the coverage map method via the registry
            # (it lives in the maps/ai_tools handler, dispatched via maps_viz section)
            if self.ctx.registry:
                if self.ctx.registry.dispatch("maps_viz", "coverage"):
                    return
            print("  Coverage map generation not available.")
        except Exception as e:
            logger.debug(f"Coverage map quick action failed: {e}")
            print(f"Error: {e}")

        print()
        self.ctx.wait_for_enter("Press Enter to continue...")
