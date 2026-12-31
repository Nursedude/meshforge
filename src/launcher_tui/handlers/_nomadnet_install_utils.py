"""NomadNet install utilities and helper methods.

Provides install, binary discovery, and wrapper creation
for NomadNet.  Extracted from nomadnet.py for file size compliance
(CLAUDE.md #6).
"""

import os
import shutil
import subprocess
import time
import logging
from pathlib import Path
from typing import Optional

from backend import clear_screen

from utils.paths import get_real_user_home

from utils.service_check import check_process_running

logger = logging.getLogger(__name__)


class NomadNetInstallUtilsMixin:
    """Mixin providing NomadNet install/upgrade utilities.

    Expects the host class to provide:
        self.ctx.dialog          — DialogBackend for TUI dialogs
        self.ctx.wait_for_enter  — block until user presses Enter
        self._get_nomadnet_venv_python(nn_path) -> Optional[str]
            (from NomadNetRNSChecksMixin)
    """

    # ------------------------------------------------------------------
    # Install
    # ------------------------------------------------------------------

    def _install_nomadnet(self):
        """Install NomadNet in-app via the canonical installer.

        Delegates to ``scripts/install_nomadnet.sh`` — the env-rigorous SSOT
        for the NomadNet install layout (pipx-first, PEP-668-safe, resolves the
        real user under sudo). We do NOT hand-roll pipx here: a second install
        path drifts from the canonical one (honest_failure_modes #5) and is the
        exact update/env failure class the operator flagged
        ([[feedback_version_env_rigor]]). On failure we offer an in-app retry —
        the In-Domain Principle: never punt the operator to a shell.
        """
        if self._is_nomadnet_installed():
            self.ctx.dialog.msgbox(
                "Already Installed",
                "NomadNet is already installed.\n\n"
                "To refresh or repair it, use:\n"
                "  Service Control > Reinstall NomadNet (idempotent)",
            )
            return

        if not self.ctx.dialog.yesno(
            "Install NomadNet",
            "Install NomadNet RNS client?\n\n"
            "Runs the canonical installer (pipx, isolated env):\n"
            "  scripts/install_nomadnet.sh\n\n"
            "NomadNet pulls in RNS and LXMF automatically and provides:\n"
            "  - Text UI with micron page browser\n"
            "  - LXMF encrypted messaging\n"
            "  - Node hosting and page serving\n\n"
            "Source: github.com/markqvist/NomadNet\n\n"
            "Install now?",
        ):
            return

        self.ctx.dialog.infobox(
            "Installing NomadNet",
            "Running the canonical installer — this may take a minute...",
        )
        ok, msg = self._run_canonical_installer()
        if ok:
            self.ctx.dialog.msgbox("NomadNet Installed", "✓ " + msg)
            return

        # In-Domain: a failed install offers a one-keystroke in-app retry,
        # never a shell instruction. The captured installer output (msg) is
        # the diagnostic the operator reads to decide.
        from remediation import RemediationAction, propose_remediation
        propose_remediation(
            self.ctx,
            "NomadNet install incomplete",
            msg,
            [RemediationAction(
                label="Retry installation",
                description="re-run scripts/install_nomadnet.sh in-app",
                apply=self._run_canonical_installer,
            )],
        )

    def _run_canonical_installer(self):
        """Run scripts/install_nomadnet.sh captured, in-app. Returns (ok, msg).

        The canonical installer is the single source of truth for the NomadNet
        install layout; delegating to it keeps the TUI and bash install paths
        identical instead of drifting (honest_failure_modes #5).

        FAILS LOUD: a non-zero exit returns ``(False, ...)`` carrying the
        captured output, and even a zero exit is downgraded to failure when the
        binary did not actually land on PATH — a failed install must never
        report success (Issue #24 / [[feedback_version_env_rigor]] point 5).
        """
        installer = (
            Path(__file__).resolve().parents[3]
            / 'scripts' / 'install_nomadnet.sh'
        )
        if not installer.is_file():
            return (
                False,
                f"Canonical installer not found at {installer}.\n"
                "Update MeshForge and try again.",
            )
        from ._service_ops_common import run_script_captured
        rc, tail = run_script_captured(['bash', str(installer)],
                                       timeout=600, tail=1800)
        if rc == -1:
            return (False, f"Installer failed: {tail}")
        if rc != 0:
            return (
                False,
                f"Installer exited {rc}.\n\n{tail or '(no output)'}",
            )
        # A zero exit is necessary but not sufficient — verify the consumer can
        # actually see the binary (the #24 success-but-broken guard).
        if not self._is_nomadnet_installed():
            return (
                False,
                "Installer reported success but nomadnet is not on PATH.\n\n"
                + (tail or '(no output)'),
            )
        return (True, "NomadNet installed via the canonical installer.\n\n" + tail)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _is_nomadnet_installed(self) -> bool:
        """Check if NomadNet is installed."""
        if shutil.which('nomadnet'):
            return True
        # Check user local bin
        user_home = get_real_user_home()
        candidate = user_home / '.local' / 'bin' / 'nomadnet'
        return candidate.exists()

    def _is_nomadnet_running(self) -> bool:
        """Check if NomadNet process is running.

        Uses centralized service_check module when available, with fallback
        to direct pgrep for custom filtering.
        """
        # Try unified check first (faster and standardized)
        if check_process_running('nomadnet'):
            return True

        # Fallback to direct pgrep with custom filtering
        try:
            result = subprocess.run(
                ['pgrep', '-f', 'bin/nomadnet'],
                capture_output=True, text=True, timeout=5
            )
            # Filter out false positives (our own grep, etc.)
            if result.returncode == 0 and result.stdout.strip():
                for pid in result.stdout.strip().split('\n'):
                    if pid.strip() and pid.strip() != str(os.getpid()):
                        return True
            return False
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("NomadNet running check failed: %s", e)
            return False

    def _find_nomadnet_binary(self) -> str:
        """Find NomadNet binary, restricted to the canonical pipx layout.

        Issue #46 follow-up: we used to fall back to ``shutil.which`` and
        any ``~/.local/bin/nomadnet``; pip-user / apt installs would
        satisfy this and silently produce a unit that referenced a binary
        whose adjacent python3 didn't exist. The canonical installer
        (``scripts/install_nomadnet.sh``) standardizes on pipx, so the
        canonical layout is:

            ~/.local/bin/nomadnet -> <pipx-venv>/bin/nomadnet
            <pipx-venv>/bin/python3   (used to run the wrapper)

        If that layout isn't present we refuse and tell the operator to
        run the canonical installer. No silent degradation.
        """
        user_home = get_real_user_home()
        candidate = user_home / '.local' / 'bin' / 'nomadnet'
        if candidate.exists():
            try:
                resolved = candidate.resolve()
                if (resolved.parent / 'python3').exists():
                    return str(candidate)
            except OSError:
                pass

        self.ctx.dialog.msgbox(
            "NomadNet not canonically installed",
            "NomadNet is not installed via pipx in the canonical layout.\n\n"
            "Install/repair with:\n"
            "  bash /opt/meshforge/scripts/install_nomadnet.sh\n\n"
            "Or via TUI:\n"
            "  NomadNet > Service Control > Reinstall NomadNet (idempotent)",
        )
        return None

    def _get_nomadnet_config_path(self):
        """Find the NomadNet config file.

        Mirrors NomadNet's own resolution order:
          /etc/nomadnetwork/config  ->
          ~/.config/nomadnetwork/config  ->
          ~/.nomadnetwork/config
        """
        user_home = get_real_user_home()

        candidates = [
            Path('/etc/nomadnetwork/config'),
            user_home / '.config' / 'nomadnetwork' / 'config',
            user_home / '.nomadnetwork' / 'config',
        ]

        for candidate in candidates:
            if candidate.exists():
                return candidate

        # Return the default path (even if it doesn't exist yet)
        return user_home / '.nomadnetwork' / 'config'

    # ------------------------------------------------------------------
    # NomadNet wrapper (monkey-patch broken RPC)
    # ------------------------------------------------------------------

    # Bump alongside the ``Version:`` marker in
    # ``templates/python/nomadnet_wrapper.py``. Bumping here forces every
    # box's wrapper to be regenerated on the next install/refresh.
    _WRAPPER_VERSION = "9"

    # Path to the shared wrapper template — same source of truth used by
    # ``scripts/install_nomadnet.sh`` so bash and Python install paths
    # converge on identical wrapper bytes.
    _WRAPPER_TEMPLATE = (
        Path(__file__).resolve().parents[3]
        / "templates" / "python" / "nomadnet_wrapper.py"
    )

    def _create_nomadnet_wrapper(self) -> Optional[Path]:
        """Copy the canonical wrapper template into the user config dir.

        The wrapper guards three failure modes:

        1. **Transient RPC failure**: rnsd briefly unreachable. Swallow
           ConnectionRefusedError / BrokenPipeError / OSError on
           ``get_interface_stats()``; return empty stats so the UI renders.
        2. **Authkey mismatch (Issue #41/#46)**: refuse-loud on the first
           AuthenticationError, exit 87. The unit's StartLimitBurst caps
           retries so the journal carries one clear diagnostic line.
        3. **Drawing from two threads**: a message arriving while the
           screen is drawn made NomadNet exit. Draws from other threads
           are handed to the main loop.

        Returns the wrapper path, or None on failure.
        """
        if not self._WRAPPER_TEMPLATE.is_file():
            logger.warning(
                "Wrapper template missing: %s — has the repo been installed correctly?",
                self._WRAPPER_TEMPLATE,
            )
            return None

        user_home = get_real_user_home()
        wrapper_dir = user_home / '.config' / 'meshforge'
        wrapper_path = wrapper_dir / 'nomadnet_wrapper.py'

        try:
            template_bytes = self._WRAPPER_TEMPLATE.read_bytes()
        except OSError as e:
            logger.warning("Failed to read wrapper template: %s", e)
            return None

        # Idempotent: skip the write if bytes already match.
        if wrapper_path.exists():
            try:
                if wrapper_path.read_bytes() == template_bytes:
                    return wrapper_path
            except OSError:
                pass

        try:
            wrapper_dir.mkdir(parents=True, exist_ok=True)
            wrapper_path.write_bytes(template_bytes)
            logger.debug("Created NomadNet wrapper at %s", wrapper_path)

            sudo_user = os.environ.get('SUDO_USER')
            if sudo_user and sudo_user != 'root':
                import pwd
                try:
                    pw = pwd.getpwnam(sudo_user)
                    os.chown(wrapper_dir, pw.pw_uid, pw.pw_gid)
                    os.chown(wrapper_path, pw.pw_uid, pw.pw_gid)
                except (KeyError, OSError) as e:
                    logger.debug("Could not chown wrapper: %s", e)

            return wrapper_path
        except OSError as e:
            logger.warning("Failed to create NomadNet wrapper: %s", e)
            return None

    def _get_wrapper_command(self, nn_path: str, nn_args: list) -> Optional[list]:
        """Build the canonical wrapped-launch argv.

        Issue #46 closure: refuses to fall back to the bare ``nn_path``
        when the pipx venv python is missing. Silent fallback was the
        wrapper-bypass hole — it produced a unit that booted nomadnet
        with no rpc_key handling, then quietly crashed under
        AuthenticationError. Return None so callers fail loud.
        """
        venv_python = self._get_nomadnet_venv_python(nn_path)
        if not venv_python:
            logger.warning(
                "Refusing to build launch command without pipx venv: %s",
                nn_path,
            )
            return None

        wrapper_path = self._create_nomadnet_wrapper()
        if not wrapper_path:
            return None

        return [venv_python, str(wrapper_path)] + nn_args

    def _uninstall_nomadnet(self):
        """Stop NomadNet and leave it disabled.

        Does not remove files -- just stops the process and shows how
        to reinstall later if desired.
        """
        if not self.ctx.dialog.yesno(
            "Disable NomadNet",
            "Stop NomadNet and disable it?\n\n"
            "This will:\n"
            "  - Stop NomadNet if running\n"
            "  - Leave files in place\n\n"
            "Reinstall later from Service Control > Reinstall NomadNet.\n\n"
            "Disable now?",
        ):
            return

        clear_screen()
        print("=== Disabling NomadNet ===\n")

        # Stop running processes
        if self._is_nomadnet_running():
            print("Stopping NomadNet...")
            try:
                subprocess.run(
                    ['pkill', '-f', 'bin/nomadnet'],
                    capture_output=True, timeout=10,
                )
                time.sleep(2)
            except (subprocess.SubprocessError, OSError):
                pass

            if self._is_nomadnet_running():
                try:
                    subprocess.run(
                        ['pkill', '-9', '-f', 'bin/nomadnet'],
                        capture_output=True, timeout=10,
                    )
                    time.sleep(1)
                except (subprocess.SubprocessError, OSError):
                    pass

        if self._is_nomadnet_running():
            print("NomadNet may still be running.")
            if os.geteuid() != 0:
                print("Relaunch MeshForge in Admin mode (sudo) to force-stop it.")
            else:
                print("It resisted SIGKILL — it may be a wedged or defunct process.")
        else:
            print("NomadNet stopped.")

        user_home = get_real_user_home()
        print(f"\nConfig remains at: {user_home}/.nomadnetwork/")
        print("Reinstall from Service Control > Reinstall NomadNet.")

        self.ctx.wait_for_enter()

