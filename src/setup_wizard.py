"""
MeshForge Setup Wizard - Interactive First-Run Configuration

Detects existing services, shows status, guides user through setup decisions,
and logs all choices for troubleshooting.

Usage:
    python3 -m src.setup_wizard          # Run wizard
    python3 -m src.setup_wizard --check  # Just check status, no prompts
"""

import os
import pwd
import sys
import shutil
import subprocess
import logging
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any
from enum import Enum

# Setup logging
logger = logging.getLogger(__name__)

# Service management — first-party, direct import per CLAUDE.md
from utils.service_check import (
    check_service as _check_service_central,
    check_port as _check_port,
    enable_service as _enable_service,
    start_service as _start_service_fn,
    ServiceState as _CentralServiceState,
    _sudo_cmd,
    _sudo_write,
)

from utils.paths import get_real_user_home, get_real_username, ReticulumPaths
from utils.rns_tree_perms import apply_logfile_perms
from utils.safe_import import safe_import
from utils.pip_install import RNS_INSTALL_CMD

# Deployment profiles (optional)
_list_profiles, _save_profile, _detect_profile, _get_profile_by_name, _HAS_PROFILES = safe_import(
    'utils.deployment_profiles', 'list_profiles', 'save_profile', 'detect_profile', 'get_profile_by_name'
)


SHARED_RNS_CONFIG = Path('/etc/reticulum/config')
PINNED_RNS = Path(__file__).resolve().parent.parent / 'requirements' / 'rns.txt'


def _is_login(user: str) -> bool:
    """A login on this box that is not root under another name."""
    try:
        return pwd.getpwnam(user).pw_uid != 0
    except (KeyError, ValueError):
        return False


def _rnsd_uids() -> set:
    """Who runs rnsd now. Empty = nobody seen, which is not proof of nobody."""
    try:
        r = subprocess.run(['ps', '-o', 'uid=', '-C', 'rnsd'],
                           capture_output=True, text=True, timeout=5)
        return {int(uid) for uid in r.stdout.split()}
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()


def _unit_dirs() -> List[Path]:
    return [Path('/etc/systemd/system'), Path('/usr/lib/systemd/system'),
            Path('/lib/systemd/system'), Path('/usr/local/lib/systemd/system'),
            Path('/run/systemd/system'),
            get_real_user_home() / '.config' / 'systemd' / 'user']


class WizardServiceState(Enum):
    """Service states for wizard display"""
    NOT_INSTALLED = "not_installed"
    INSTALLED = "installed"
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass
class ServiceStatus:
    """Status of a detected service"""
    name: str
    display_name: str
    state: WizardServiceState
    version: Optional[str] = None
    path: Optional[str] = None
    systemd_unit: Optional[str] = None
    notes: List[str] = field(default_factory=list)


@dataclass
class WizardDecision:
    """A logged decision made during setup"""
    timestamp: str
    category: str
    question: str
    choice: str
    result: str


class SetupWizard:
    """
    Interactive setup wizard for MeshForge first-run configuration.

    Detects services, shows status, asks for user input, logs decisions.
    """

    SERVICES = [
        {
            'name': 'meshtasticd',
            'display': 'Meshtastic Daemon',
            'check_cmd': ['meshtasticd', '--version'],
            'systemd': 'meshtasticd.service',
            'install_hint': 'See: https://meshtastic.org/docs/software/linux-native',
        },
        {
            'name': 'rnsd',
            'display': 'Reticulum Network Stack',
            'check_cmd': ['rnsd', '--version'],
            'systemd': 'rnsd.service',
            'install_hint': RNS_INSTALL_CMD,
        },
        {
            'name': 'nomadnet',
            'display': 'NomadNet',
            'check_cmd': ['nomadnet', '--version'],
            'systemd': None,
            'install_hint': 'bash /opt/meshforge/scripts/install_nomadnet.sh',
        },
        {
            'name': 'lxmf',
            'display': 'LXMF (messaging)',
            'check_cmd': ['lxmd', '--version'],
            'systemd': None,
            'install_hint': RNS_INSTALL_CMD,
        },
    ]

    def __init__(self, log_dir: Optional[Path] = None, interactive: bool = True):
        """
        Initialize the setup wizard.

        Args:
            log_dir: Directory for setup logs. Defaults to ~/.meshforge/logs/
            interactive: If True, prompt for user input. If False, just report.
        """
        self.interactive = interactive
        self.decisions: List[WizardDecision] = []
        self.service_status: Dict[str, ServiceStatus] = {}

        # Setup log directory
        if log_dir:
            self.log_dir = Path(log_dir)
        else:
            home = self._get_real_home()
            self.log_dir = home / ".meshforge" / "logs"

        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_dir / f"setup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

        # Setup file logging
        self._setup_logging()

    def _get_real_home(self) -> Path:
        """Get real user home even when running as sudo"""
        return get_real_user_home()

    def _setup_logging(self):
        """Setup file logging for the wizard"""
        file_handler = logging.FileHandler(self.log_file)
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)s | %(message)s'
        ))
        logger.addHandler(file_handler)
        logger.setLevel(logging.DEBUG)

    def _log(self, message: str, level: str = "INFO"):
        """Log a message to file and optionally console"""
        if level == "INFO":
            logger.info(message)
        elif level == "WARNING":
            logger.warning(message)
        elif level == "ERROR":
            logger.error(message)
        else:
            logger.debug(message)

    def _print(self, message: str, style: str = "normal"):
        """Print to console with optional styling"""
        styles = {
            "normal": "",
            "header": "\033[1;36m",  # Bold cyan
            "success": "\033[0;32m",  # Green
            "warning": "\033[1;33m",  # Yellow
            "error": "\033[0;31m",    # Red
            "dim": "\033[0;90m",      # Gray
        }
        reset = "\033[0m"
        prefix = styles.get(style, "")
        print(f"{prefix}{message}{reset}")

    def _ask(self, question: str, options: List[str] = None, default: str = None) -> str:
        """
        Ask user a question and log the decision.

        Args:
            question: The question to ask
            options: List of valid options (e.g., ['y', 'n'])
            default: Default value if user presses Enter

        Returns:
            User's response
        """
        if not self.interactive:
            return default or ""

        prompt = question
        if options:
            prompt += f" [{'/'.join(options)}]"
        if default:
            prompt += f" (default: {default})"
        prompt += ": "

        while True:
            try:
                response = input(prompt).strip().lower()
                if not response and default:
                    response = default
                if options and response not in [o.lower() for o in options]:
                    self._print(f"Please enter one of: {', '.join(options)}", "warning")
                    continue
                return response
            except (EOFError, KeyboardInterrupt):
                self._print("\nSetup cancelled.", "warning")
                sys.exit(1)

    def _record_decision(self, category: str, question: str, choice: str, result: str):
        """Record a decision for logging"""
        decision = WizardDecision(
            timestamp=datetime.now().isoformat(),
            category=category,
            question=question,
            choice=choice,
            result=result
        )
        self.decisions.append(decision)
        self._log(f"DECISION: [{category}] {question} -> {choice} = {result}")

    def detect_services(self) -> Dict[str, ServiceStatus]:
        """Detect all services and their status"""
        self._print("\n=== Detecting Services ===", "header")
        self._log("Starting service detection...")

        for svc in self.SERVICES:
            status = self._check_service(svc)
            self.service_status[svc['name']] = status

            # Print status
            state_icons = {
                WizardServiceState.RUNNING: ("RUNNING", "success"),
                WizardServiceState.INSTALLED: ("INSTALLED", "warning"),
                WizardServiceState.STOPPED: ("STOPPED", "warning"),
                WizardServiceState.NOT_INSTALLED: ("NOT FOUND", "dim"),
                WizardServiceState.ERROR: ("ERROR", "error"),
            }
            icon, style = state_icons.get(status.state, ("?", "normal"))

            version_str = f" v{status.version}" if status.version else ""
            self._print(f"  {status.display_name}: {icon}{version_str}", style)

            for note in status.notes:
                self._print(f"    {note}", "dim")

        return self.service_status

    def _check_service(self, svc: dict) -> ServiceStatus:
        """Check status of a single service"""
        status = ServiceStatus(
            name=svc['name'],
            display_name=svc['display'],
            state=WizardServiceState.NOT_INSTALLED
        )

        # Check if command exists
        cmd_path = shutil.which(svc['name'])
        if not cmd_path:
            # Try common paths
            for path in ['/usr/bin', '/usr/local/bin', str(self._get_real_home() / '.local/bin')]:
                test_path = Path(path) / svc['name']
                if test_path.exists():
                    cmd_path = str(test_path)
                    break

        if cmd_path:
            status.path = cmd_path
            status.state = WizardServiceState.INSTALLED

            # Try to get version
            try:
                result = subprocess.run(
                    svc['check_cmd'],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0:
                    # Extract version from output
                    output = result.stdout.strip() or result.stderr.strip()
                    if output:
                        # Try to find version number
                        import re
                        match = re.search(r'(\d+\.\d+\.?\d*)', output)
                        if match:
                            status.version = match.group(1)
            except Exception as e:
                status.notes.append(f"Could not get version: {e}")

        # Check systemd service if applicable - use centralized checker (SINGLE SOURCE OF TRUTH)
        if svc.get('systemd'):
            status.systemd_unit = svc['systemd']

            try:
                central_status = _check_service_central(svc['name'])
                if central_status.available:
                    status.state = WizardServiceState.RUNNING
                    status.notes.append(f"Running ({central_status.detection_method})")
                elif central_status.state == _CentralServiceState.NOT_INSTALLED:
                    # Keep NOT_INSTALLED state
                    pass
                elif status.state == WizardServiceState.INSTALLED:
                    status.state = WizardServiceState.STOPPED
                    if central_status.fix_hint:
                        status.notes.append(f"Fix: {central_status.fix_hint}")
            except Exception as e:
                logger.debug(f"Centralized check failed for {svc['name']}: {e}")

        # Check if running as process (fallback for non-systemd services)
        if status.state != WizardServiceState.RUNNING:
            try:
                result = subprocess.run(
                    ['pgrep', '-f', svc['name']],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0 and result.stdout.strip():
                    # Verify it's not just our check
                    pids = result.stdout.strip().split('\n')
                    our_pid = str(os.getpid())
                    other_pids = [p for p in pids if p != our_pid]
                    if other_pids:
                        status.state = WizardServiceState.RUNNING
                        status.notes.append(f"Running as process (PID: {other_pids[0]})")
            except Exception as e:
                logger.debug("Process check for %s failed: %s", svc['name'], e)

        self._log(f"Service {svc['name']}: {status.state.value}")
        return status

    def show_summary(self):
        """Show summary of detected services"""
        self._print("\n=== Current Status ===", "header")

        running = [s for s in self.service_status.values() if s.state == WizardServiceState.RUNNING]
        installed = [s for s in self.service_status.values() if s.state in [WizardServiceState.INSTALLED, WizardServiceState.STOPPED]]
        missing = [s for s in self.service_status.values() if s.state == WizardServiceState.NOT_INSTALLED]

        if running:
            self._print(f"\nRunning ({len(running)}):", "success")
            for s in running:
                self._print(f"  - {s.display_name}", "success")

        if installed:
            self._print(f"\nInstalled but not running ({len(installed)}):", "warning")
            for s in installed:
                self._print(f"  - {s.display_name}", "warning")

        if missing:
            self._print(f"\nNot installed ({len(missing)}):", "dim")
            for s in missing:
                self._print(f"  - {s.display_name}", "dim")

    def detect_conflicts(self) -> List[str]:
        """Detect potential service conflicts"""
        conflicts = []

        # Check for multiple RNS instances
        rns_processes = []
        for proc_name in ['rnsd', 'nomadnet', 'lxmd']:
            try:
                result = subprocess.run(
                    ['pgrep', '-fa', proc_name],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0 and result.stdout.strip():
                    lines = result.stdout.strip().split('\n')
                    for line in lines:
                        # Filter out our own process and grep
                        if 'pgrep' not in line and str(os.getpid()) not in line:
                            rns_processes.append(proc_name)
                            break
            except Exception as e:
                logger.debug("RNS process detection failed for %s: %s", proc_name, e)

        if len(rns_processes) > 1:
            conflicts.append(
                f"CONFLICT: Multiple RNS instances detected ({', '.join(rns_processes)})\n"
                "  Only one should run at a time to avoid 'Address already in use' errors.\n"
                "  Recommendation: Run rnsd as shared daemon, other apps connect to it."
            )

        # Check for port conflicts
        port_checks = [
            (4403, 'meshtasticd TCP'),
            (5900, 'AutoInterface UDP multicast'),
        ]

        for port, service in port_checks:
            try:
                result = subprocess.run(
                    ['ss', '-tulnp'],
                    capture_output=True, text=True, timeout=5
                )
                if f':{port}' in result.stdout:
                    # Count how many times this port appears
                    count = result.stdout.count(f':{port}')
                    if count > 1:
                        conflicts.append(
                            f"CONFLICT: Port {port} ({service}) has multiple bindings.\n"
                            "  This may cause connection issues."
                        )
            except Exception as e:
                logger.debug("Port conflict check failed for %d: %s", port, e)

        # Check for RNS shared instance config
        rns_status = self.service_status.get('rnsd')
        nomad_status = self.service_status.get('nomadnet')

        if (rns_status and rns_status.state == WizardServiceState.RUNNING and
            nomad_status and nomad_status.state == WizardServiceState.RUNNING):
            # Both running - check if nomadnet is configured to use shared instance
            config_path = ReticulumPaths.get_config_file()
            if config_path.exists():
                try:
                    from utils.rns_config_reader import read_config_text
                    config_text = read_config_text(config_path)
                    if 'share_instance = Yes' not in config_text and 'share_instance = yes' not in config_text:
                        conflicts.append(
                            "WARNING: rnsd and NomadNet both running, but shared instance may not be configured.\n"
                            "  Edit ~/.reticulum/config and ensure 'share_instance = Yes' under [reticulum]"
                        )
                except Exception:
                    pass

        return conflicts

    def show_conflicts(self, conflicts: List[str]):
        """Display detected conflicts"""
        if not conflicts:
            return

        self._print("\n=== ⚠️  Conflicts Detected ===", "warning")
        for conflict in conflicts:
            self._print(f"\n{conflict}", "error")
            self._log(f"CONFLICT: {conflict}")

        self._print("\n" + "-"*50, "dim")
        if self.interactive:
            input("Press Enter to continue...")

    def _select_deployment_profile(self):
        """Ask user to select a deployment profile."""
        if not _HAS_PROFILES:
            self._log("Deployment profiles module not available, skipping")
            return

        self._print("\n=== Deployment Profile ===", "header")
        self._print("Choose how you plan to use MeshForge:\n")

        profiles = _list_profiles()
        for i, p in enumerate(profiles, 1):
            self._print(f"  {i}. {p.display_name:15s} {p.description}", "dim")
        self._print(f"  a. Auto-detect       Let MeshForge detect your setup", "dim")

        choices = [str(i) for i in range(1, len(profiles) + 1)] + ['a']
        choice = self._ask("\nSelect profile", choices, 'a')

        if choice == 'a':
            profile = _detect_profile()
            self._print(f"\nAuto-detected: {profile.display_name}", "success")
        else:
            idx = int(choice) - 1
            profile = profiles[idx]
            self._print(f"\nSelected: {profile.display_name}", "success")

        # save_profile now returns False (writing nothing) when
        # deployment.json exists but is torn/unreadable — don't claim
        # "Saved" over a write that was refused (a torn file is this
        # fleet's post-power-event class).
        if _save_profile(profile):
            self._record_decision("deployment", "Deployment profile?",
                                  profile.display_name,
                                  f"Saved as {profile.name.value}")
            self._log(f"Deployment profile selected: {profile.display_name}")
        else:
            self._print(
                "\nCould not save the deployment profile — deployment.json "
                "exists but is unreadable. Inspect or remove it, then retry.",
                "error")
            self._record_decision("deployment", "Deployment profile?",
                                  profile.display_name, "SAVE FAILED (unreadable file)")

    def run_interactive_setup(self):
        """Run the interactive setup wizard"""
        self._print("\n" + "="*60, "header")
        self._print("  MeshForge Setup Wizard", "header")
        self._print("="*60, "header")
        self._print("\nThis wizard will detect installed services and guide you")
        self._print("through configuration options.\n")
        self._log("Starting interactive setup wizard")

        # Step 1: Deployment profile selection
        self._select_deployment_profile()

        # Detect services
        self.detect_services()
        self.show_summary()

        # Check for conflicts
        conflicts = self.detect_conflicts()
        self.show_conflicts(conflicts)

        # Interactive configuration
        self._print("\n=== Configuration ===", "header")

        # Check meshtasticd
        mesh_status = self.service_status.get('meshtasticd')
        if mesh_status:
            if mesh_status.state == WizardServiceState.NOT_INSTALLED:
                self._print("\nmeshtasticd is not installed.", "warning")
                self._print("This is required for Meshtastic radio communication.", "dim")
                choice = self._ask("Would you like installation instructions?", ['y', 'n'], 'y')
                self._record_decision("meshtasticd", "Show install instructions?", choice,
                                      "Shown" if choice == 'y' else "Skipped")
                if choice == 'y':
                    self._print("\nInstall meshtasticd:", "header")
                    self._print("  See: https://meshtastic.org/docs/software/linux-native", "dim")
                    self._print("  Or use the Meshtastic Flasher for Raspberry Pi", "dim")
            elif mesh_status.state == WizardServiceState.STOPPED:
                choice = self._ask("\nmeshtasticd is installed but not running. Start it?", ['y', 'n'], 'y')
                self._record_decision("meshtasticd", "Start service?", choice, "")
                if choice == 'y':
                    self._start_service('meshtasticd')

        # Check rnsd
        rns_status = self.service_status.get('rnsd')
        if rns_status:
            if rns_status.state == WizardServiceState.NOT_INSTALLED:
                choice = self._ask("\nrnsd (Reticulum) is not installed. Install now?", ['y', 'n'], 'n')
                self._record_decision("rnsd", "Install?", choice, "")
                if choice == 'y':
                    self._install_rns()
            elif rns_status.state == WizardServiceState.STOPPED:
                choice = self._ask("\nrnsd is installed but not running. Start it?", ['y', 'n'], 'y')
                self._record_decision("rnsd", "Start service?", choice, "")
                if choice == 'y':
                    self._start_service('rnsd')
            elif rns_status.state == WizardServiceState.RUNNING:
                # Check if systemd service exists
                if not self._check_systemd_exists('rnsd'):
                    choice = self._ask("\nrnsd is running but no systemd service. Create service for auto-start?", ['y', 'n'], 'y')
                    self._record_decision("rnsd", "Create systemd service?", choice, "")
                    if choice == 'y':
                        self._create_rnsd_service()

        # Save decisions log
        self._save_decisions()

        self._print("\n=== Setup Complete ===", "header")
        self._print(f"Log saved to: {self.log_file}", "dim")
        self._print("\nRun 'meshforge' to start the application.\n", "success")

    def _start_service(self, name: str):
        """Start a service"""
        self._print(f"Starting {name}...", "dim")

        # Try systemd via centralized service management
        success, msg = _start_service_fn(name)
        if success:
            self._print(f"  {name} started successfully", "success")
            self._record_decision(name, "Start service", "attempted", "success")
            return True

        # Try direct start as fallback (for non-systemd services)
        try:
            proc = subprocess.Popen(
                [name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            # Verify process started successfully
            import time
            time.sleep(1)
            if proc.poll() is not None:
                self._print(f"  {name} exited immediately (rc={proc.returncode})", "error")
                self._record_decision(name, "Start service", "attempted", "failed: exited immediately")
                return False
            self._print(f"  {name} started as background process", "success")
            self._record_decision(name, "Start service", "attempted", "success (process)")
            return True
        except Exception as e:
            self._print(f"  Failed to start {name}: {e}", "error")
            self._record_decision(name, "Start service", "attempted", f"failed: {e}")
            return False

    def _install_rns(self) -> bool:
        """The RNS and LXMF this app pins, never the stock ones (2026-12-26)."""
        # The hardened helper: ensure_pip first, one PEP 668 decision, return code checked
        from utils.pip_install import pip_install
        self._print("Installing RNS and LXMF...", "dim")
        r = pip_install([], python=sys.executable, ignore_installed=True, timeout=600,
                        requirements_file=PINNED_RNS)
        if r.ok:
            self._print("  RNS and LXMF installed successfully", "success")
            self._record_decision("rnsd", "Install package", "requirements/rns.txt", "success")
            return True
        self._print(f"  Install failed: {r.detail[:120]}", "error")
        self._record_decision("rnsd", "Install package", "requirements/rns.txt", f"failed: {r.detail[:50]}")
        return False

    def _check_systemd_exists(self, name: str) -> bool:
        """Is there a service of this name anywhere systemd reads one?

        A second rnsd service beside a packaged or a user one would fight it
        for the shared instance (#69).
        """
        units = [d / f'{name}.service' for d in _unit_dirs()]
        return any(u.exists() or u.is_symlink() for u in units)   # a link: masked

    def _create_rnsd_service(self):
        """Create an rnsd systemd service that runs as the operator.

        A unit with no User= runs as root (2026-12-26): another RNS identity,
        and files the operator's own tools can no longer open.
        """
        self._print("Creating rnsd systemd service...", "dim")
        try:
            user = get_real_username()
            if not user or user == "root" or not _is_login(user):
                self._print("  NOT created: it would run as root, because no operator login "
                            "was found. Start this app from your own login, with sudo.", "error")
                self._record_decision("rnsd", "Create systemd service", "attempted", "no operator login")
                return False
            others = _rnsd_uids() - {pwd.getpwnam(user).pw_uid}
            if others:
                self._print(f"  NOT created: the rnsd running now is not {user}'s (user id "
                            f"{', '.join(map(str, sorted(others)))}). Stop that one first.", "error")
                self._record_decision("rnsd", "Create systemd service", "attempted", "rnsd is another user's")
                return False
            if SHARED_RNS_CONFIG.exists():
                # rnsd reads this tree when it is there, and must be able to write in it
                apply_logfile_perms(user)

            # Prefer venv rnsd — it has all dependencies (meshtastic, etc.)
            # System rnsd uses system Python which may lack required modules
            venv_rnsd = Path('/opt/meshforge/venv/bin/rnsd')
            rnsd_path = str(venv_rnsd) if venv_rnsd.exists() else (
                shutil.which('rnsd') or '/usr/local/bin/rnsd'
            )
            service_content = f'''[Unit]
Description=Reticulum Network Stack Daemon
After=network-online.target
Wants=network-online.target

# Stop crash-looping after 5 failures in 60 seconds
# (e.g., NomadNet holding port 37428)
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User={user}
ExecStart={rnsd_path}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
'''
            service_path = '/etc/systemd/system/rnsd.service'
            write_ok, write_msg = _sudo_write(service_path, service_content)
            if not write_ok:
                raise PermissionError(write_msg)

            success, msg = _enable_service('rnsd')
            if not success:
                raise RuntimeError(msg)

            self._print("  rnsd service created and enabled", "success")
            self._record_decision("rnsd", "Create systemd service", "created", "success")
            return True
        except PermissionError:
            self._print("  Permission denied - run as root", "error")
            self._record_decision("rnsd", "Create systemd service", "attempted", "permission denied")
            return False
        except Exception as e:
            self._print(f"  Failed: {e}", "error")
            self._record_decision("rnsd", "Create systemd service", "attempted", f"failed: {e}")
            return False

    def _save_decisions(self):
        """Save all decisions to log file"""
        with open(self.log_file, 'a') as f:
            f.write("\n" + "="*60 + "\n")
            f.write("SETUP DECISIONS SUMMARY\n")
            f.write("="*60 + "\n")
            for d in self.decisions:
                f.write(f"{d.timestamp} | {d.category} | {d.question} | {d.choice} | {d.result}\n")
            f.write("="*60 + "\n")

    def check_first_run(self) -> bool:
        """Check if this is a first run (no marker file exists)"""
        marker = self._get_real_home() / ".meshforge" / ".setup_complete"
        return not marker.exists()

    def mark_setup_complete(self):
        """Mark setup as complete"""
        marker = self._get_real_home() / ".meshforge" / ".setup_complete"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(datetime.now().isoformat())
        self._log("Setup marked as complete")


def run_wizard(interactive: bool = True, force: bool = False):
    """
    Run the setup wizard.

    Args:
        interactive: If True, prompt for user input
        force: If True, run even if setup was already completed
    """
    wizard = SetupWizard(interactive=interactive)

    if not force and not wizard.check_first_run():
        print("Setup already completed. Use --force to run again.")
        return

    wizard.run_interactive_setup()

    if interactive:
        wizard.mark_setup_complete()


def check_status():
    """Just check and display status without prompts"""
    wizard = SetupWizard(interactive=False)
    wizard.detect_services()
    wizard.show_summary()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="MeshForge Setup Wizard")
    parser.add_argument('--check', action='store_true', help="Just check status, no prompts")
    parser.add_argument('--force', action='store_true', help="Run wizard even if already completed")
    args = parser.parse_args()

    if args.check:
        check_status()
    else:
        run_wizard(interactive=True, force=args.force)
