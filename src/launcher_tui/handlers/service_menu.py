"""
Service Menu Handler — service management for the TUI.

Converted from service_menu_mixin.py as part of the mixin-to-registry migration.
Provides systemd service control (meshtasticd/rnsd), port 9443 lockdown,
OpenHamClock Docker, MQTT setup wizard, and meshtasticd installation.

The in-TUI gateway-bridge launcher was removed 2026-05-29 (TUI audit #66) as
dead code — it had no menu path; the production bridge runs as
meshforge-gateway.service. RNS<->Meshtastic bridge config lives in GatewayHandler.
"""

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from backend import clear_screen
from handler_protocol import BaseHandler

logger = logging.getLogger(__name__)

# Centralized service checking — first-party, always available
from utils.service_check import (
    check_systemd_service, check_process_running, check_service,
    apply_config_and_restart, enable_service, start_service, stop_service,
    restart_service, ServiceState,
    check_rns_shared_instance,
)
from utils._service_iptables import (
    lock_port_external, unlock_port_external,
    check_port_locked, persist_iptables,
)

# Sudo-safe home directory — first-party, always available (MF001)
from utils.paths import get_real_user_home, ReticulumPaths
from utils.meshtastic_info import parse_primary_channel_name

# Import propagation module
from commands import propagation


class ServiceMenuHandler(BaseHandler):
    """TUI handler for service management."""

    handler_id = "service_menu"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("services", "Service Control     Start/stop/restart", None),
        ]

    def execute(self, action):
        if action == "services":
            self._service_menu()

    def _service_menu(self):
        """Service management menu."""
        while True:
            choices = [
                ("status", "Service Status (all)"),
                ("meshtasticd", "Manage meshtasticd"),
                ("rnsd", "Manage rnsd"),
                ("restart-mesh", "Restart meshtasticd"),
                ("start-rns", "Start rnsd"),
                ("restart-rns", "Restart rnsd"),
                ("install", "Install meshtasticd"),
                ("mqtt-setup", "MQTT Setup           Install & configure broker"),
                ("openhamclock", "OpenHamClock Docker  Start/stop/status"),
                ("lock-9443", "Lock Port 9443       Restrict to localhost"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Service Management",
                "Start/stop/restart services:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "install": ("Install meshtasticd", self._install_native_meshtasticd),
                "mqtt-setup": ("MQTT Setup", self._mqtt_setup_wizard),
                "openhamclock": ("OpenHamClock Docker", self._manage_openhamclock_docker),
                "status": ("Service Status", self._show_all_service_status),
                "restart-mesh": ("Restart meshtasticd", self._restart_meshtasticd_service),
                "start-rns": ("Start rnsd", self._start_rnsd_service),
                "restart-rns": ("Restart rnsd", self._restart_rnsd_service),
                "meshtasticd": ("Manage meshtasticd", lambda: self._manage_service("meshtasticd")),
                "rnsd": ("Manage rnsd", lambda: self._manage_service("rnsd")),
                "lock-9443": ("Port 9443 Lockdown", self._manage_port_lockdown),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "ServiceMenuHandler._service_menu")

    def _show_all_service_status(self):
        """Show status of all mesh services."""
        clear_screen()
        print("=== Service Status ===\n")
        warnings = []
        failed_services = []
        use_direct_rnsd = not self._has_systemd_unit('rnsd')

        for svc in ['meshtasticd', 'rnsd', 'meshforge']:
            if svc == 'meshforge':
                svc_status = None
                try:
                    svc_status = check_service(svc)
                except Exception:
                    pass

                if svc_status is not None and svc_status.available:
                    print(f"  \033[0;32m●\033[0m {svc:<18} running (service)")
                elif svc_status is not None and svc_status.state in (
                    ServiceState.FAILED, ServiceState.DEGRADED
                ):
                    # A failed meshforge unit must not read as a green dot.
                    print(f"  \033[0;31m●\033[0m {svc:<18} FAILED (service)")
                    failed_services.append(svc)
                else:
                    # No active/failed unit — but this code IS the running TUI.
                    print(f"  \033[0;32m●\033[0m {svc:<18} running (interactive)")
                continue

            if svc == 'rnsd' and use_direct_rnsd:
                if self._is_rnsd_running():
                    print(f"  \033[0;32m●\033[0m {svc:<18} running (process)")
                else:
                    print(f"  \033[2m○\033[0m {svc:<18} stopped")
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
                        print(f"  \033[0;33m●\033[0m {svc:<18} running (shared instance not available)")
                    else:
                        print(f"  \033[0;32m●\033[0m {svc:<18} running{boot_info}")
                elif svc_status.state in (ServiceState.FAILED, ServiceState.DEGRADED):
                    print(f"  \033[0;31m●\033[0m {svc:<18} FAILED")
                    failed_services.append(svc)
                elif svc_status.state == ServiceState.NOT_RUNNING:
                    print(f"  \033[2m○\033[0m {svc:<18} stopped")
                else:
                    print(f"  \033[2m○\033[0m {svc:<18} {svc_status.state.value}")
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("Service status check for %s failed: %s", svc, e)
                print(f"  ? {svc:<18} unknown")
        print()

        if warnings:
            print(f"  \033[0;33mWarning:\033[0m {', '.join(warnings)} won't start on reboot.")
            print("  (You'll be offered the fix after this report.)\n")

        for svc in failed_services:
            try:
                print(f"\033[0;31m{svc} failure:\033[0m")
                # Captured (In-Domain Class 3), shown as part of this report.
                from ._service_ops_common import journal_tail_text
                print(journal_tail_text(
                    svc, lines=5,
                    empty_text="  (no recent journal entries)"))
                print()
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug("Failure log check for %s failed: %s", svc, e)
        self.ctx.wait_for_enter()

        # In-app fix for the won't-start-on-reboot warning (MF018 Q3 sweep:
        # this used to print a bare enable-command instruction).
        if warnings and self.ctx.dialog.yesno(
            "Enable at boot?",
            f"{', '.join(warnings)} running but not enabled at boot.\n\n"
            f"Enable {'them' if len(warnings) > 1 else 'it'} now?"
        ):
            failed = []
            for svc in warnings:
                ok, msg = enable_service(svc)
                if not ok:
                    failed.append(f"{svc}: {msg}")
            self.ctx.report_action(
                not failed,
                "Enabled at boot",
                f"Enabled: {', '.join(warnings)}",
                fail_title="Enable failed",
                fail_body="\n".join(failed),
            )

    def _manage_port_lockdown(self):
        """Lock/unlock external access to meshtasticd port 9443."""
        while True:
            locked = check_port_locked(9443)
            # Plain text: this renders inside the whiptail menu body, which
            # never interprets ANSI — the escapes showed as literal bytes.
            status_str = "LOCKED (localhost only)" if locked else "OPEN (external access allowed)"

            choices = [
                ("lock", "Lock Port 9443       Block external access"),
                ("unlock", "Unlock Port 9443     Allow external access"),
                ("persist", "Save Rules           Survive reboot"),
                ("status", "Check Status         Current lock state"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Port 9443 Lockdown",
                f"Current: {status_str}\n\n"
                "MeshForge proxies meshtasticd at :5000/mesh/\n"
                "Locking port 9443 forces traffic through MeshForge.",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "lock":
                clear_screen()
                success, msg = lock_port_external(9443)
                if success:
                    print(f"\033[0;32m✓\033[0m {msg}")
                    print("\nTo survive reboot, select 'Save Rules' from the menu.")
                else:
                    print(f"\033[0;31m✗\033[0m {msg}")
                self.ctx.wait_for_enter()

            elif choice == "unlock":
                clear_screen()
                success, msg = unlock_port_external(9443)
                if success:
                    print(f"\033[0;32m✓\033[0m {msg}")
                else:
                    print(f"\033[0;31m✗\033[0m {msg}")
                self.ctx.wait_for_enter()

            elif choice == "persist":
                clear_screen()
                print("Saving iptables rules for reboot persistence...\n")
                success, msg = persist_iptables()
                if success:
                    print(f"\033[0;32m✓\033[0m {msg}")
                else:
                    print(f"\033[0;31m✗\033[0m {msg}")
                self.ctx.wait_for_enter()

            elif choice == "status":
                clear_screen()
                print("=== Port 9443 Status ===\n")
                if locked:
                    print("  \033[0;32m●\033[0m Port 9443: LOCKED (localhost only)")
                else:
                    print("  \033[0;31m●\033[0m Port 9443: OPEN (external access allowed)")
                print()
                print("  Lock blocks external access via iptables.")
                print("  MeshForge proxies at :5000/mesh/ with filtering.")
                self.ctx.wait_for_enter()

    def _restart_meshtasticd_service(self):
        """Restart meshtasticd; result + status shown in-pane (Class 3)."""
        success, msg = apply_config_and_restart('meshtasticd')
        status = self._capture_command(
            ['systemctl', 'status', 'meshtasticd', '--no-pager', '-l'], timeout=10)
        self.ctx.dialog.textbox("Restart meshtasticd", f"{msg}\n\n{status}")

    def _start_rnsd_service(self):
        """Start the rnsd service (systemd result + status shown in-pane)."""
        if not self._has_systemd_unit('rnsd'):
            clear_screen()
            print("Starting rnsd...\n")
            self._start_rnsd_direct()
            self.ctx.wait_for_enter()
            return
        success, msg = start_service('rnsd')
        status = self._capture_command(
            ['systemctl', 'status', 'rnsd', '--no-pager', '-l'], timeout=10)
        self.ctx.dialog.textbox("Start rnsd", f"{msg}\n\n{status}")

    def _restart_rnsd_service(self):
        """Restart the rnsd service (systemd result + status shown in-pane)."""
        if not self._has_systemd_unit('rnsd'):
            clear_screen()
            print("Restarting rnsd...\n")
            self._stop_rnsd_direct()
            import time
            time.sleep(0.5)
            self._start_rnsd_direct()
            self.ctx.wait_for_enter()
            return
        # #69 repair order: RNS clients down → rnsd → rnsd OWNS @rns →
        # clients up. A bare restart let a client host the shared instance.
        from handlers._rns_repair import restart_rnsd_reported
        self.ctx.dialog.infobox("Restart rnsd",
                                "Restarting rnsd (RNS clients first)...")
        _ok, msg = restart_rnsd_reported()
        status = self._capture_command(
            ['systemctl', 'status', 'rnsd', '--no-pager', '-l'], timeout=10)
        self.ctx.dialog.textbox("Restart rnsd", f"{msg}\n\n{status}")

    def _fix_spi_config(self, has_native: bool = False):
        """Quick fix for SPI HAT with wrong USB config."""
        self.ctx.dialog.infobox("Fixing", "Removing wrong USB configuration...")

        try:
            config_dir = Path('/etc/meshtasticd')

            usb_config = config_dir / 'config.d' / 'usb-serial.yaml'
            if usb_config.exists():
                usb_config.unlink()
                self.ctx.dialog.infobox("Fixing", "Removed usb-serial.yaml from config.d/")

            config_yaml = config_dir / 'config.yaml'
            needs_config = False
            if not config_yaml.exists():
                needs_config = True
            elif not config_yaml.read_text().strip():
                needs_config = True
            elif 'Webserver:' not in config_yaml.read_text():
                self.ctx.dialog.msgbox(
                    "Config Warning",
                    f"Your config.yaml may be corrupted:\n{config_yaml}\n\n"
                    "It's missing the Webserver section.\n"
                    "Check: cat /etc/meshtasticd/config.yaml"
                )

            if needs_config:
                from core.meshtasticd_config import MeshtasticdConfig
                MeshtasticdConfig().ensure_structure()
                self.ctx.dialog.infobox("Fixing", "Created minimal config.yaml")

            if not has_native:
                if self.ctx.dialog.yesno(
                    "Install Native Daemon?",
                    "SPI HATs require the native meshtasticd daemon.\n\n"
                    "Would you like to install it now?\n\n"
                    "(This requires internet connection)"
                ):
                    self._install_native_meshtasticd()
                else:
                    self.ctx.dialog.msgbox(
                        "Config Fixed",
                        "Wrong USB config removed.\n\n"
                        "To complete setup, install native meshtasticd:\n"
                        "  sudo apt install meshtasticd\n\n"  # in-domain-ok: fallback shown only after the operator DECLINED the in-app installer above
                        "Or run: sudo bash scripts/install_noc.sh --force-native"
                    )
            else:
                # Honest-signal: gate the "restarted" claim on the real result.
                ok, msg = apply_config_and_restart('meshtasticd')
                self.ctx.report_action(
                    ok,
                    "Config Fixed",
                    "Configuration corrected!\n\n"
                    "- Removed wrong USB config\n"
                    "- Restarted meshtasticd service\n\n"
                    "Check meshtasticd status in Service Control.",
                    "Config Fixed — Restart FAILED",
                    "The wrong USB config was removed, but meshtasticd did NOT "
                    f"restart cleanly:\n{msg}\n\n"
                    "meshtasticd may still be down or in a failed state.\n"
                    "Check meshtasticd in Service Control.",
                )

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Fix failed:\n{e}")

    def _install_native_meshtasticd(self):
        """Install native meshtasticd for SPI HAT."""
        self.ctx.dialog.infobox("Installing", "Installing native meshtasticd...")

        try:
            result = subprocess.run(['which', 'meshtasticd'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                self.ctx.dialog.infobox("Installing", "Adding Meshtastic repository...")

                os_repo = "Raspbian_12"
                if Path('/etc/os-release').exists():
                    os_info = {}
                    with open('/etc/os-release') as f:
                        for line in f:
                            if '=' in line:
                                key, val = line.strip().split('=', 1)
                                os_info[key] = val.strip('"')

                    os_id = os_info.get('ID', '')
                    version_id = os_info.get('VERSION_ID', '')

                    if os_id == 'raspbian':
                        os_repo = f"Raspbian_{version_id.split('.')[0]}" if version_id else "Raspbian_12"
                    elif os_id == 'debian':
                        os_repo = f"Debian_{version_id.split('.')[0]}" if version_id else "Debian_12"
                    elif os_id == 'ubuntu':
                        os_repo = f"xUbuntu_{version_id}" if version_id else "xUbuntu_24.04"

                repo_url = f"https://download.opensuse.org/repositories/network:/Meshtastic:/beta/{os_repo}/"

                subprocess.run(
                    ['tee', '/etc/apt/sources.list.d/meshtastic.list'],
                    input=f"deb {repo_url} /\n",
                    text=True, timeout=30, check=False
                )

                key_result = subprocess.run(
                    ['curl', '-fsSL', f'{repo_url}Release.key'],
                    capture_output=True, timeout=30, check=False
                )
                if key_result.returncode == 0:
                    subprocess.run(
                        ['gpg', '--dearmor', '-o', '/etc/apt/trusted.gpg.d/meshtastic.gpg'],
                        input=key_result.stdout, timeout=30, check=False
                    )

                # The repository was just added: its index is not loaded yet,
                # so this update is required (not the shared installer's
                # stale-index retry). Its failure is SAID, then the install
                # still runs — the shared installer refreshes once more if
                # apt cannot locate the package.
                self.ctx.dialog.infobox("Installing", "Updating package list...")
                up = subprocess.run(['apt-get', 'update'], timeout=120, check=False,
                                    capture_output=True, text=True)
                update_note = ""
                if up.returncode != 0:
                    update_note = ("\n\napt-get update reported a problem first:\n"
                                   f"{(up.stderr or up.stdout or '')[-300:]}")

                self.ctx.dialog.infobox("Installing", "Installing meshtasticd...")
                from utils.apt_packages import apt_install
                ok, out = apt_install('meshtasticd')

                if not ok:
                    self.ctx.dialog.msgbox(
                        "Error", f"Failed to install meshtasticd:\n{out[-500:]}{update_note}")
                    return

            result = subprocess.run(['which', 'meshtasticd'], capture_output=True, text=True, timeout=5)
            meshtasticd_bin = result.stdout.strip() if result.returncode == 0 else '/usr/bin/meshtasticd'

            config_dir = Path('/etc/meshtasticd')
            config_yaml = config_dir / 'config.yaml'
            from core.meshtasticd_config import MeshtasticdConfig
            MeshtasticdConfig().ensure_structure()
            if config_yaml.exists():
                self.ctx.dialog.infobox("Installing", "Config structure ready")

            usb_config = config_dir / 'config.d' / 'usb-serial.yaml'
            if usb_config.exists():
                usb_config.unlink()
                self.ctx.dialog.infobox("Installing", "Removed incorrect USB config")

            service_content = f"""[Unit]
Description=Meshtastic Daemon (Native SPI)
Documentation=https://meshtastic.org
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/etc/meshtasticd
ExecStart={meshtasticd_bin} -c /etc/meshtasticd/config.yaml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
            Path('/etc/systemd/system/meshtasticd.service').write_text(service_content)

            success, msg = enable_service('meshtasticd', start=True)
            if not success:
                self.ctx.dialog.msgbox("Warning", f"Service setup issue: {msg}")

            self.ctx.dialog.msgbox(
                "Success",
                "Native meshtasticd installed!\n\n"
                "NEXT STEP: select your HAT config in-app:\n"
                "  meshtasticd → Device Templates\n\n"
                "Then restart meshtasticd from Service Control."
            )

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Installation failed:\n{e}")

    def _manage_service(self, service_name: str):
        """Manage a specific service."""
        choices = [
            ("status", "Check Status"),
            ("start", "Start Service"),
            ("stop", "Stop Service"),
            ("restart", "Restart Service"),
            ("logs", "View Logs"),
            ("back", "Back"),
        ]

        while True:
            choice = self.ctx.dialog.menu(
                f"Manage {service_name}",
                f"Select action for {service_name}:",
                choices
            )

            if choice is None or choice == "back":
                break

            self._service_action(service_name, choice)

    def _has_systemd_unit(self, service_name: str) -> bool:
        """Check if a service has a systemd unit file."""
        try:
            result = subprocess.run(
                ['systemctl', 'cat', service_name],
                capture_output=True,
                text=True,
                timeout=5
            )
            return result.returncode == 0
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("systemd unit check for %s failed: %s", service_name, e)
            return False

    def _is_rnsd_running(self) -> bool:
        """Check if rnsd is running as a process."""
        try:
            return check_process_running('rnsd')
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("rnsd process check failed: %s", e)
            return False

    def _start_rnsd_direct(self) -> bool:
        """Start rnsd directly as a background process."""
        if self._is_rnsd_running():
            print("rnsd is already running.")
            return True

        rnsd_path = shutil.which('rnsd')
        if not rnsd_path:
            print("\033[0;31mError:\033[0m rnsd not found in PATH.")
            print("Reinstall MeshForge to restore RNS (Settings > Updates).")
            return False

        try:
            print("Starting rnsd daemon...")
            result = subprocess.run(
                ['rnsd'],
                capture_output=True,
                text=True,
                timeout=10
            )
            import time
            time.sleep(0.5)
            if self._is_rnsd_running():
                print("\033[0;32m✓\033[0m rnsd started successfully.")
                return True
            else:
                print(f"\033[0;31mError:\033[0m rnsd failed to start.")
                if result.stderr:
                    print(result.stderr)
                return False
        except subprocess.TimeoutExpired:
            if self._is_rnsd_running():
                print("\033[0;32m✓\033[0m rnsd started successfully.")
                return True
            print("\033[0;31mError:\033[0m rnsd start timed out.")
            return False
        except Exception as e:
            print(f"\033[0;31mError:\033[0m Failed to start rnsd: {e}")
            return False

    def _stop_rnsd_direct(self) -> bool:
        """Stop rnsd process directly."""
        if not self._is_rnsd_running():
            print("rnsd is not running.")
            return True

        try:
            print("Stopping rnsd...")
            subprocess.run(
                ['pkill', '-TERM', '-x', 'rnsd'],
                capture_output=True,
                timeout=10
            )
            import time
            time.sleep(0.5)
            if not self._is_rnsd_running():
                print("\033[0;32m✓\033[0m rnsd stopped.")
                return True
            subprocess.run(['pkill', '-KILL', '-x', 'rnsd'], timeout=5)
            time.sleep(0.3)
            if not self._is_rnsd_running():
                print("\033[0;32m✓\033[0m rnsd stopped (forced).")
                return True
            print("\033[0;31mError:\033[0m Could not stop rnsd.")
            return False
        except Exception as e:
            print(f"\033[0;31mError:\033[0m Failed to stop rnsd: {e}")
            return False

    def _service_action(self, service_name: str, action: str):
        """Perform service action using systemctl or direct process control."""
        use_direct_rnsd = (service_name == 'rnsd' and
                          not self._has_systemd_unit('rnsd'))

        if action == "status":
            # In-Domain Class 3: show status in-pane, never stream to terminal.
            if use_direct_rnsd:
                if self._is_rnsd_running():
                    proc = self._capture_command(
                        ['pgrep', '-a', '-x', 'rnsd'], timeout=5)
                    self.ctx.dialog.textbox(
                        f"{service_name} status",
                        f"rnsd is running (no systemd unit).\n\n{proc}")
                else:
                    self.ctx.dialog.textbox(
                        f"{service_name} status",
                        "rnsd is not running.\n\n"
                        "Use 'Start Service' from this menu to start it.")
            else:
                self._show_command_output(
                    f"{service_name} status",
                    ['systemctl', 'status', service_name, '--no-pager', '-l'],
                    timeout=10)

        elif action == "start":
            if use_direct_rnsd:
                clear_screen()
                print(f"Starting {service_name}...\n")
                self._start_rnsd_direct()
                self.ctx.wait_for_enter()
            else:
                success, msg = start_service(service_name)
                status = self._capture_command(
                    ['systemctl', 'status', service_name, '--no-pager', '-l'],
                    timeout=10)
                self.ctx.dialog.textbox(f"Start {service_name}", f"{msg}\n\n{status}")

        elif action == "stop":
            if self.ctx.dialog.yesno("Confirm", f"Stop {service_name}?", default_no=True):
                if use_direct_rnsd:
                    clear_screen()
                    print(f"Stopping {service_name}...\n")
                    self._stop_rnsd_direct()
                    self.ctx.wait_for_enter()
                else:
                    success, msg = stop_service(service_name)
                    self.ctx.dialog.textbox(f"Stop {service_name}", msg)

        elif action == "restart":
            if use_direct_rnsd:
                clear_screen()
                print(f"Restarting {service_name}...\n")
                self._stop_rnsd_direct()
                import time
                time.sleep(0.5)
                self._start_rnsd_direct()
                self.ctx.wait_for_enter()
            else:
                success, msg = restart_service(service_name)
                status = self._capture_command(
                    ['systemctl', 'status', service_name, '--no-pager', '-l'],
                    timeout=10)
                self.ctx.dialog.textbox(f"Restart {service_name}", f"{msg}\n\n{status}")

        elif action == "logs":
            # In-Domain Class 3: capture logs and show them in a scrollable
            # pane instead of streaming to the terminal.
            title = f"{service_name} logs (last 30)"
            if use_direct_rnsd:
                log_path = get_real_user_home() / '.reticulum' / 'logfile'
                if log_path.exists():
                    try:
                        tail = "\n".join(
                            log_path.read_text(errors='replace').splitlines()[-30:])
                        out = f"Log file: {log_path}\n\n{tail}"
                    except OSError as e:
                        out = f"Could not read {log_path}: {e}"
                else:
                    out = ("No log file found at ~/.reticulum/logfile\n"
                           "rnsd may log to stdout or syslog depending on config.")
                self.ctx.dialog.textbox(title, out)
            else:
                self._show_command_output(
                    title,
                    ['journalctl', '-u', service_name, '-n', '30', '--no-pager'])

    # =========================================================================
    # OpenHamClock Docker Management
    # =========================================================================

    def _manage_openhamclock_docker(self):
        """Manage OpenHamClock as a Docker container."""
        docker_bin = shutil.which('docker')
        if not docker_bin:
            self.ctx.dialog.msgbox(
                "Docker Not Found",
                "Docker is required for OpenHamClock.\n\n"
                "Install Docker:\n"
                "  curl -fsSL https://get.docker.com | sh\n"
                "  sudo usermod -aG docker $USER"
            )
            return

        while True:
            running = self._is_openhamclock_running()
            status_str = "Running" if running else "Stopped"

            choices = [
                ("status", f"Status: {status_str}"),
                ("start", "Start OpenHamClock"),
                ("stop", "Stop OpenHamClock"),
                ("logs", "View Logs"),
                ("configure", "Configure in MeshForge"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "OpenHamClock (Docker)",
                "Manage OpenHamClock container.\n"
                "Community replacement for HamClock.\n"
                "https://github.com/accius/openhamclock",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "status": ("OpenHamClock Status", self._openhamclock_docker_status),
                "start": ("Start OpenHamClock", self._start_openhamclock_docker),
                "stop": ("Stop OpenHamClock", self._stop_openhamclock_docker),
                "logs": ("OpenHamClock Logs", self._openhamclock_docker_logs),
                "configure": ("Configure OpenHamClock", self._configure_openhamclock_via_settings),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "ServiceMenuHandler._manage_openhamclock_docker")

    def _configure_openhamclock_via_settings(self):
        """Delegate OpenHamClock configuration to SettingsHandler."""
        settings = self.ctx.registry.get_handler("settings")
        if settings:
            settings._configure_openhamclock()
        else:
            self.ctx.dialog.msgbox("Not Available", "Settings handler not loaded.")

    def _is_openhamclock_running(self) -> bool:
        """Check if OpenHamClock Docker container is running."""
        try:
            result = subprocess.run(
                ['docker', 'ps', '--filter', 'name=openhamclock',
                 '--filter', 'status=running', '--format', '{{.Names}}'],
                capture_output=True, text=True, timeout=10
            )
            return 'openhamclock' in result.stdout.lower()
        except (subprocess.SubprocessError, OSError):
            return False

    def _openhamclock_docker_status(self):
        """Show OpenHamClock Docker container status."""
        clear_screen()
        print("=== OpenHamClock Docker Status ===\n")

        try:
            result = subprocess.run(
                ['docker', 'ps', '-a', '--filter', 'name=openhamclock',
                 '--format', 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'],
                capture_output=True, text=True, timeout=10
            )
            if result.stdout.strip():
                print(result.stdout)
            else:
                print("No OpenHamClock container found.\n")
                print("Start with: docker run -d --name openhamclock -p 3000:3000 openhamclock")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"Error checking status: {e}")

        self.ctx.wait_for_enter()

    def _start_openhamclock_docker(self):
        """Start OpenHamClock Docker container."""
        clear_screen()
        print("=== Starting OpenHamClock ===\n")

        try:
            result = subprocess.run(
                ['docker', 'ps', '-a', '--filter', 'name=openhamclock',
                 '--format', '{{.Names}}'],
                capture_output=True, text=True, timeout=10
            )

            if 'openhamclock' in result.stdout.lower():
                print("Starting existing container...")
                result = subprocess.run(
                    ['docker', 'start', 'openhamclock'],
                    capture_output=True, text=True, timeout=30
                )
                if result.returncode == 0:
                    print("\033[0;32m✓\033[0m OpenHamClock started on port 3000")
                else:
                    print(f"\033[0;31mError:\033[0m {result.stderr}")
            else:
                print("Pulling and starting OpenHamClock...")
                print("(This may take a moment on first run)\n")
                result = subprocess.run(
                    ['docker', 'run', '-d',
                     '--name', 'openhamclock',
                     '-p', '3000:3000',
                     '--restart', 'unless-stopped',
                     'ghcr.io/accius/openhamclock:latest'],
                    capture_output=True, text=True, timeout=120
                )
                if result.returncode == 0:
                    print("\033[0;32m✓\033[0m OpenHamClock started on port 3000")
                    print("\nAuto-configuring MeshForge...")
                    propagation.configure_source(
                        propagation.DataSource.OPENHAMCLOCK,
                        host="localhost", port=3000
                    )
                    print("\033[0;32m✓\033[0m MeshForge configured for OpenHamClock")
                else:
                    print(f"\033[0;31mError:\033[0m {result.stderr}")

        except subprocess.TimeoutExpired:
            print("\033[0;31mError:\033[0m Docker operation timed out.")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"\033[0;31mError:\033[0m {e}")

        self.ctx.wait_for_enter()

    def _stop_openhamclock_docker(self):
        """Stop OpenHamClock Docker container."""
        clear_screen()
        print("=== Stopping OpenHamClock ===\n")

        try:
            result = subprocess.run(
                ['docker', 'stop', 'openhamclock'],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                print("\033[0;32m✓\033[0m OpenHamClock stopped.")
            else:
                print(f"\033[0;31mError:\033[0m {result.stderr}")
        except subprocess.TimeoutExpired:
            print("\033[0;31mError:\033[0m Stop operation timed out.")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"\033[0;31mError:\033[0m {e}")

        self.ctx.wait_for_enter()

    def _openhamclock_docker_logs(self):
        """Show OpenHamClock Docker container logs in-pane (Class 3).

        ``docker logs`` writes the container's logs to stderr, so capture both
        streams."""
        self._show_command_output(
            "OpenHamClock Logs (last 30)",
            ['docker', 'logs', '--tail', '30', 'openhamclock'],
            timeout=15,
        )

    # =========================================================================
    # MQTT Setup Wizard
    # =========================================================================

    def _mqtt_setup_wizard(self):
        """MQTT setup wizard - install mosquitto and configure meshtasticd."""
        if not self.ctx.dialog.yesno(
            "MQTT Setup Wizard",
            "This wizard will set up local MQTT architecture:\n\n"
            "1. Install mosquitto MQTT broker\n"
            "2. Configure meshtasticd to publish to local broker\n"
            "3. Enable uplink on primary channel\n\n"
            "Benefits:\n"
            "• Multiple apps can receive mesh messages\n"
            "• No more TCP one-client limitation\n"
            "• Works with meshing-around, Grafana, etc.\n\n"
            "Continue with setup?"
        ):
            return

        self.ctx.dialog.infobox("MQTT Setup", "Step 1/3: Checking mosquitto...")

        if not self._is_mosquitto_installed():
            if self.ctx.dialog.yesno(
                "Install Mosquitto",
                "Mosquitto MQTT broker is not installed.\n\n"
                "Install it now?\n\n"
                "This will run: apt install mosquitto mosquitto-clients"
            ):
                if not self._install_mosquitto():
                    return
            else:
                self.ctx.dialog.msgbox(
                    "Setup Cancelled",
                    "MQTT setup requires mosquitto.\n\n"
                    "Re-run this setup to install it in-app."
                )
                return
        else:
            self.ctx.dialog.infobox("MQTT Setup", "Mosquitto is already installed.")

        self.ctx.dialog.infobox("MQTT Setup", "Step 2/3: Starting mosquitto service...")
        if not self._ensure_mosquitto_running():
            self.ctx.dialog.msgbox(
                "Warning",
                "Could not start mosquitto service.\n\n"
                "Check mosquitto in Service Control."
            )

        self.ctx.dialog.infobox("MQTT Setup", "Step 3/3: Configuring meshtasticd...")

        channel_name = self._auto_detect_primary_channel()

        if not self._configure_meshtasticd_mqtt_local(channel_name):
            self.ctx.dialog.msgbox(
                "Warning",
                "Could not fully configure meshtasticd MQTT.\n\n"
                "You may need to configure manually:\n"
                "  meshtastic --set mqtt.enabled true\n"
                "  meshtastic --set mqtt.address localhost\n"
                "  meshtastic --set mqtt.json_enabled true\n"
                "  meshtastic --ch-index 0 --ch-set uplink_enabled true"
            )
            return

        topic_pattern = f"msh/2/json/{channel_name}/#" if channel_name else "msh/2/json/+/#"
        self.ctx.dialog.msgbox(
            "MQTT Setup Complete",
            "Local MQTT architecture is ready!\n\n"
            "Services:\n"
            f"  • Mosquitto: localhost:1883\n"
            f"  • Topic: {topic_pattern}\n\n"
            "Test with:\n"
            f"  mosquitto_sub -h localhost -t 'msh/#' -v\n\n"
            "MeshForge will now receive messages via MQTT\n"
            "alongside other consumers like meshing-around."
        )

    def _is_mosquitto_installed(self) -> bool:
        """Check if mosquitto is installed."""
        try:
            result = subprocess.run(
                ['which', 'mosquitto'],
                capture_output=True, text=True, timeout=5
            )
            return result.returncode == 0
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("mosquitto install check failed: %s", e)
            return False

    def _install_mosquitto(self) -> bool:
        """Install mosquitto MQTT broker."""
        clear_screen()
        print("=== Installing Mosquitto MQTT Broker ===\n")

        try:
            # The shared installer: 600 s budget (a timeout mid-dpkg leaves
            # the lock held), sudo when not root, apt-get update + one retry
            # only when the index is stale ("Unable to locate package").
            from utils.apt_packages import apt_install
            print("Installing mosquitto and mosquitto-clients "
                  "(this can take a few minutes)...")
            ok, out = apt_install('mosquitto', 'mosquitto-clients')

            if not ok:
                print("\n\033[0;31mError:\033[0m Installation failed:")
                print(out[-1500:])
                self.ctx.wait_for_enter()
                return False

            print("\n\033[0;32m✓\033[0m Mosquitto installed successfully.")
            self.ctx.wait_for_enter()
            return True

        except subprocess.TimeoutExpired:
            print("\n\033[0;31mError:\033[0m Installation timed out.")
            self.ctx.wait_for_enter()
            return False
        except Exception as e:
            print(f"\n\033[0;31mError:\033[0m {e}")
            self.ctx.wait_for_enter()
            return False

    def _ensure_mosquitto_running(self) -> bool:
        """Ensure mosquitto service is running and enabled."""
        try:
            success, msg = enable_service('mosquitto', start=True)
            return success
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("mosquitto start/verify failed: %s", e)
            return False

    def _auto_detect_primary_channel(self) -> Optional[str]:
        """Auto-detect primary channel name from meshtasticd."""
        try:
            cli = shutil.which('meshtastic') or 'meshtastic'
            result = subprocess.run(
                [cli, '--host', 'localhost', '--ch-index', '0', '--info'],
                capture_output=True, text=True, timeout=15
            )

            if result.returncode != 0:
                logger.warning("Channel auto-detect: meshtastic --info exited %s",
                               result.returncode)
                return None
            # The ONE --info parser (utils.meshtastic_info). The old loop took
            # the first line containing "name" — a node's longName — so this
            # screen announced a topic for channel 'NodeA",' (2026-11-01).
            name = parse_primary_channel_name(result.stdout)
            if name is None:
                logger.warning("Channel auto-detect: no readable primary channel")
            return name or None      # "" = unnamed (preset): every channel

        except (subprocess.SubprocessError, OSError, ValueError) as e:
            logger.warning("Channel auto-detect failed: %s", e)

        return None

    def _configure_meshtasticd_mqtt_local(self, channel_name: Optional[str] = None) -> bool:
        """Configure meshtasticd to use local mosquitto broker."""
        clear_screen()
        print("=== Configuring meshtasticd for Local MQTT ===\n")

        cli = shutil.which('meshtastic') or 'meshtastic'
        success = True

        try:
            print("Enabling MQTT...")
            result = subprocess.run(
                [cli, '--host', 'localhost', '--set', 'mqtt.enabled', 'true'],
                timeout=15
            )
            if result.returncode != 0:
                success = False

            print("Setting broker to localhost...")
            result = subprocess.run(
                [cli, '--host', 'localhost', '--set', 'mqtt.address', 'localhost'],
                timeout=15
            )
            if result.returncode != 0:
                success = False

            print("Enabling JSON mode...")
            result = subprocess.run(
                [cli, '--host', 'localhost', '--set', 'mqtt.json_enabled', 'true'],
                timeout=15
            )
            if result.returncode != 0:
                success = False

            print("Enabling uplink on primary channel...")
            result = subprocess.run(
                [cli, '--host', 'localhost',
                 '--ch-index', '0', '--ch-set', 'uplink_enabled', 'true'],
                timeout=15
            )
            if result.returncode != 0:
                success = False

            if success:
                print(f"\n\033[0;32m✓\033[0m Configuration complete!")
                if channel_name:
                    print(f"  Channel: {channel_name}")
                print(f"  Broker: localhost:1883")
                print(f"  JSON mode: enabled")
                print(f"  Uplink: enabled (channel 0)")
            else:
                print("\n\033[0;33mWarning:\033[0m Some settings may have failed.")
                print("Check meshtasticd is running (Service Control).")

            self.ctx.wait_for_enter()
            return success

        except Exception as e:
            print(f"\n\033[0;31mError:\033[0m {e}")
            self.ctx.wait_for_enter()
            return False
