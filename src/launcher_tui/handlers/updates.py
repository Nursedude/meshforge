"""
Updates Handler — One-click software update management.

Converted from updates_mixin.py as part of the mixin-to-registry migration.
"""

import subprocess
import logging
from typing import Dict, Any, Optional, Tuple

from handler_protocol import BaseHandler
from utils.safe_import import safe_import
from utils import dependency_repair
from utils.pip_install import pip_install
from utils.requirements_floor import meshtastic_spec, read_floor
from updates.meshtasticd_apt import (
    apt_update,
    disable_repo_lines,
    get_meshtasticd_apt_state,
    run_meshtasticd_upgrade,
)
from updates.meshforge_git import (
    get_meshforge_git_state,
    meshforge_services_to_restart,
    repo_root,
    requirements_changed,
    run_meshforge_git_update,
)

logger = logging.getLogger(__name__)

_check_all_versions, _VersionInfo, _HAS_VERSION_CHECKER = safe_import(
    'updates.version_checker', 'check_all_versions', 'VersionInfo'
)

_apply_config_and_restart, daemon_reload, _sudo_cmd, _HAS_SERVICE_CHECK = safe_import(
    'utils.service_check', 'apply_config_and_restart', 'daemon_reload', '_sudo_cmd'
)


class UpdatesHandler(BaseHandler):
    """TUI handler for software updates."""

    handler_id = "updates"
    menu_section = "configuration"

    def menu_items(self):
        return [
            ("updates", "Software Updates    One-click updates", None),
        ]

    def execute(self, action):
        if action == "updates":
            self._updates_menu()

    def _updates_menu(self):
        """Main updates menu."""
        if not _HAS_VERSION_CHECKER:
            self.ctx.dialog.msgbox(
                "Updates Unavailable",
                "Version checker module not found.\n\n"
                "Make sure updates/version_checker.py exists."
            )
            return

        while True:
            choices = [
                ("check", "Check for Updates"),
                ("update-all", "Update All Components"),
                ("meshforge", "Update MeshForge"),
                ("meshtasticd", "Update meshtasticd"),
                ("cli", "Update Meshtastic CLI"),
                ("meshtastic-lib", "Update Meshtastic Library"),
                ("repair", "Repair / Reinstall      missing packages, Reticulum"),
                ("user-units", "User Unit Templates   installed / raw / stale"),
                ("firmware", "Update Node Firmware (Info)"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Software Updates",
                "Check and apply software updates:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "check": ("Check Updates", self._check_updates),
                "update-all": ("Update All", self._update_all),
                "meshforge": ("Update MeshForge", self._update_meshforge),
                "meshtasticd": ("Update meshtasticd", self._update_meshtasticd),
                "cli": ("Update CLI", self._update_cli),
                "meshtastic-lib": ("Update Meshtastic Lib", self._update_meshtastic_lib),
                "repair": ("Repair / Reinstall", self._repair_dependencies),
                "firmware": ("Firmware Info", self._firmware_info),
                "user-units": ("User Unit Templates", self._user_unit_audit),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "UpdatesHandler._updates_menu")

    def _check_updates(self) -> Optional[Dict[str, Any]]:
        """Check for available updates."""
        self.ctx.dialog.infobox("Checking for Updates", "Querying version information...")

        try:
            versions = _check_all_versions()
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to check versions:\n{e}")
            return None

        lines = ["SOFTWARE UPDATE STATUS", "=" * 40, ""]

        updates_available = []   # actionable via Update All (matches the badge)
        deferred = []            # real, but applied out-of-band / dedicated flow
        for key, info in versions.items():
            status = ""
            if info.actionable:
                status = " [UPDATE AVAILABLE]"
                updates_available.append(key)
            elif info.update_available and getattr(info, 'dedicated_flow', False):
                status = " [SELF-UPDATE — use 'Update MeshForge']"
                deferred.append(info.name)
            elif info.update_available and getattr(info, 'out_of_band', False):
                status = " [MANUAL — flash out-of-band]"
                deferred.append(info.name)
            elif info.update_available and info.held:
                status = " [HELD — deliberate pin]"

            installed = info.installed or "Not installed"

            lines.append(f"{info.name}:")
            lines.append(f"  Installed: {installed}")
            # Floor-gated components (meshtastic lib/cli) are judged against the
            # REVIEWED fleet baseline, not PyPI-latest — label it as such so the
            # operator isn't told "behind" when the box is at the baseline and
            # PyPI simply moved (the 2026-06-17 phantom-update class).
            floor = getattr(info, "fleet_floor", None)
            if floor:
                lines.append(f"  Fleet floor: {floor}{status}")
                pypi = getattr(info, "pypi_latest", None)
                if pypi and pypi != floor:
                    lines.append(f"  (PyPI {pypi} — reviewed bump only, not auto)")
            else:
                latest = info.latest or "Unknown"
                lines.append(f"  Latest:    {latest}{status}")
            if getattr(info, "notes", None):
                lines.append(f"  Note:      {info.notes}")
            if info.error:
                lines.append(f"  Error:     {info.error}")
            lines.append("")

        lines.append("=" * 40)
        if updates_available:
            lines.append(f"{len(updates_available)} update(s) available!")
            lines.append("Use 'Update All' to install updates.")
        else:
            lines.append("No updates for 'Update All' to apply.")
        if deferred:
            # Real updates that Update All does NOT apply — named so the count
            # above stays honest (badge == Update All set) without hiding them.
            lines.append("")
            lines.append("Applied a different way (not counted above):")
            for name in deferred:
                lines.append(f"  - {name}")

        self.ctx.dialog.msgbox(
            "Version Status",
            "\n".join(lines),
            width=60,
            height=20
        )

        return versions

    def _update_all(self):
        """Update all components that have updates available."""
        self.ctx.dialog.infobox("Checking Updates", "Checking which components need updates...")

        try:
            versions = _check_all_versions()
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to check versions:\n{e}")
            return

        # Single source of truth: apply exactly the set the badge counted.
        # ``actionable`` already excludes held (pinned), out-of-band (firmware),
        # and dedicated-flow (meshforge self-update) — no per-key magic list to
        # drift out of sync with the badge (the 2026-07-16 nag was that drift).
        updates_needed = [(key, info) for key, info in versions.items() if info.actionable]

        if not updates_needed:
            # Distinguish "nothing to do" from "real updates exist, just not via
            # Update All" so the operator is routed instead of told a flat no.
            deferred = []
            for info in versions.values():
                if getattr(info, 'dedicated_flow', False) and info.update_available:
                    deferred.append(f"  - {info.name}: use its own 'Update {info.name}' menu entry")
                elif getattr(info, 'out_of_band', False) and info.update_available:
                    deferred.append(f"  - {info.name}: {info.update_command}")
            if deferred:
                self.ctx.dialog.msgbox(
                    "No Batch Updates",
                    "Nothing for 'Update All' to apply, but these updates exist\n"
                    "and are applied a different way:\n\n" + "\n".join(deferred)
                )
            else:
                self.ctx.dialog.msgbox(
                    "No Updates",
                    "All components are up to date!\n\n"
                    "No automatic updates available."
                )
            return

        update_list = "\n".join([f"  - {info.name}" for _, info in updates_needed])
        if not self.ctx.dialog.yesno(
            "Confirm Updates",
            f"The following components will be updated:\n\n{update_list}\n\n"
            "This may take a few minutes. Continue?"
        ):
            return

        results = []
        for key, info in updates_needed:
            self.ctx.dialog.infobox(
                f"Updating {info.name}",
                f"Running: {info.update_command}\n\nPlease wait..."
            )

            # The meshtastic library must go through the pip helper, not the
            # raw update_command: the helper adds --break-system-packages (PEP
            # 668 / externally-managed-environment on Debian/RPi) and does the
            # rnsd dual-install (#24). The raw 'pip3 install --upgrade
            # meshtastic' string handles neither — it failed Update All with
            # "externally-managed-environment" while the standalone updater
            # (which already uses the helper) worked.
            if key == 'meshtastic_lib':
                success, msg = self._pip_install_meshtastic(upgrade=True)
            elif key == 'cli':
                # pipx upgrade must run in the pipx that owns the resolved CLI,
                # not the sudo'd (root) context — read/write split, #24 sibling.
                success, msg = self._pipx_upgrade_cli()
            elif key == 'meshtasticd':
                # apt path with the re-derived success gate (a pinned/held
                # package never reaches here — update_available is False).
                success, msg = run_meshtasticd_upgrade()
                if success and _HAS_SERVICE_CHECK:
                    restart_ok, restart_msg = _apply_config_and_restart('meshtasticd')
                    if not restart_ok:
                        success = False
                        msg = (f"package updated ({msg}) but the service "
                               f"restart FAILED: {restart_msg} — check "
                               "meshtasticd in Service Control")
            else:
                success, msg = self._run_update_command(key, info.update_command)
            results.append((info.name, success, msg))

        lines = ["UPDATE RESULTS", "=" * 40, ""]
        for name, success, msg in results:
            status = "SUCCESS" if success else "FAILED"
            lines.append(f"{name}: {status}")
            if not success and msg:
                lines.append(f"  Error: {msg[:200]}")
            lines.append("")

        self.ctx.dialog.msgbox("Update Complete", "\n".join(lines), width=60)

    def _update_meshtasticd(self):
        """Update meshtasticd via the apt state machine (2026-07-10 audit).

        Reads the truth apt acts on (candidate, hold, dry-run installability)
        instead of GitHub tags, walks the operator through the real blockers
        (deliberate pin → explicit unhold; mismatched OBS repo → guided
        repair), and only ever claims success from a re-derived version.
        """
        self.ctx.dialog.infobox("meshtasticd", "Reading apt package state...")
        state = get_meshtasticd_apt_state(simulate=True)

        if not state.apt_available:
            self.ctx.dialog.msgbox(
                "apt Unavailable",
                "This system does not use apt — meshtasticd updates must be\n"
                "managed by your platform's package manager."
            )
            return
        if state.error and not (state.installed or state.candidate):
            self.ctx.dialog.msgbox(
                "Error", f"Could not read meshtasticd apt state:\n\n{state.error}")
            return
        if not state.installed:
            self.ctx.dialog.msgbox(
                "Not Installed",
                "meshtasticd is not installed via apt on this box.\n\n"
                "Install it from the meshtasticd Service menu or the\n"
                "official Meshtastic apt repository."
            )
            return

        # Gate on the dpkg-derived comparison, not string inequality — a
        # candidate that merely DIFFERS (e.g. a manually installed .deb newer
        # than any repo) is not an update.
        if not state.update_available:
            self.ctx.dialog.msgbox(
                "No Update",
                "meshtasticd is already at the newest version apt can\n"
                f"install on this box.\n\n"
                f"Installed:     {state.installed}\n"
                f"apt candidate: {state.candidate or 'unknown'}"
                + ("\n\nNote: package is on apt hold (deliberate pin)."
                   if state.held else "")
            )
            return

        # Deliberate pin: require an explicit, default-no decision to lift it.
        unhold = False
        if state.held:
            if not self.ctx.dialog.yesno(
                "meshtasticd is PINNED",
                f"meshtasticd is on apt hold at {state.installed} — on this\n"
                "fleet a hold is a DELIBERATE pin (canary/baseline roll).\n\n"
                f"apt candidate: {state.candidate}\n\n"
                "Unhold, update to the candidate, then RE-APPLY the hold at\n"
                "the new version?",
                default_no=True,
            ):
                return
            unhold = True

        # Dry-run said the candidate cannot install (the mismatched-repo
        # class): show apt's real error and offer the guided repair.
        if state.candidate_installable is False:
            if not self._repair_broken_candidate(state):
                return
            # Re-derive after the repair — never proceed on the old state.
            self.ctx.dialog.infobox("meshtasticd", "Re-checking apt state after repair...")
            state = get_meshtasticd_apt_state(simulate=True)
            if state.candidate_installable is False or not state.candidate:
                self.ctx.dialog.msgbox(
                    "Still Blocked",
                    "The candidate is still not installable after the repair:\n\n"
                    f"{(state.blocking_detail or 'unknown blocker')[:500]}"
                )
                return

        if not self.ctx.dialog.yesno(
            "Update meshtasticd",
            f"Update meshtasticd {state.installed} -> {state.candidate}?\n\n"
            "Runs: apt-get update, then\n"
            "apt-get install --only-upgrade -y meshtasticd\n"
            + ("(hold will be lifted for the update and re-applied)\n"
               if unhold else "")
            + "\nNote: The meshtasticd service will be restarted after the update."
        ):
            return

        self.ctx.dialog.infobox(
            "Updating meshtasticd",
            "Running apt-get update + only-upgrade...\n\nThis may take a while...")

        success, msg = run_meshtasticd_upgrade(unhold=unhold, rehold=unhold)

        if success:
            if _HAS_SERVICE_CHECK:
                self.ctx.dialog.infobox("Restarting", "Restarting meshtasticd service...")
                # Honest-signal: gate the "restarted" claim on the real result.
                restart_ok, restart_msg = _apply_config_and_restart('meshtasticd')
                self.ctx.report_action(
                    restart_ok,
                    "Update Complete",
                    f"{msg}\n\n"
                    "The service has been restarted.",
                    "Updated — Restart FAILED",
                    f"{msg}\n\n"
                    "...but meshtasticd did NOT restart cleanly:\n"
                    f"{restart_msg}\n\n"
                    "The radio daemon may be down or running the old version.\n"
                    "Check meshtasticd in Service Control.",
                )
            else:
                # No service-control available — do not imply a restart happened.
                self.ctx.dialog.msgbox(
                    "Update Applied",
                    "The meshtasticd package was updated.\n\n"
                    "Service control is unavailable in this environment, so "
                    "meshtasticd was NOT restarted automatically. Restart it "
                    "from the Service Management menu to load the new version."
                )
        else:
            self.ctx.dialog.msgbox(
                "Update Failed",
                f"Failed to update meshtasticd.\n\n{msg}"
            )

    def _repair_broken_candidate(self, state) -> bool:
        """Guided fix for an unsatisfiable apt candidate.

        The known class: a distro-mismatched Meshtastic OBS repo (e.g. a
        ``Debian_Testing`` line on a Debian 13 box) publishes the SAME version
        string built against a newer libc; apt binds the candidate to the
        uninstallable stanza and every upgrade dies with "held broken
        packages". Repair = comment out the mismatched line(s) (backup kept)
        and refresh apt, IN-APP (MF018). Returns True when a repair was
        applied and the caller should re-derive state.
        """
        blocker = (state.blocking_detail or 'unknown dependency problem')[:400]

        if not state.mismatched_repos:
            self.ctx.dialog.msgbox(
                "Candidate Not Installable",
                f"apt cannot install {state.candidate}:\n\n{blocker}\n\n"
                "No distro-mismatched Meshtastic repo was found, so this\n"
                "needs manual investigation:\n"
                "  apt-cache policy meshtasticd\n"
                "  ls /etc/apt/sources.list.d/"
            )
            return False

        repo_list = "\n".join(f"  {r.path}:{r.lineno}" for r in state.mismatched_repos)
        if not self.ctx.dialog.yesno(
            "Mismatched Repo Detected",
            f"apt cannot install {state.candidate}:\n\n{blocker[:200]}\n\n"
            "Likely cause — Meshtastic repo(s) for the WRONG distro release\n"
            "(their builds need newer system libraries than this box has):\n\n"
            f"{repo_list}\n\n"
            "Disable these line(s) (a .meshforge-bak backup is kept) and\n"
            "refresh apt?"
        ):
            return False

        self.ctx.dialog.infobox("Repairing", "Disabling mismatched repo line(s)...")
        ok, detail = disable_repo_lines(state.mismatched_repos)
        if not ok:
            self.ctx.dialog.msgbox(
                "Repair Failed", f"Could not disable the repo line(s):\n\n{detail}")
            return False

        self.ctx.dialog.infobox("Repairing", "Refreshing apt package lists...")
        ok, detail = apt_update()
        if not ok:
            self.ctx.dialog.msgbox(
                "apt Refresh Problem",
                "Repo line(s) disabled, but the apt refresh reported:\n\n"
                f"{detail[:400]}\n\n"
                "Continuing with the freshest lists available."
            )
        return True

    def _update_cli(self):
        """Update Meshtastic CLI."""
        try:
            versions = _check_all_versions()
            info = versions.get('cli')
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to check version:\n{e}")
            return

        if not info:
            self.ctx.dialog.msgbox("Error", "Could not get CLI version info.")
            return

        if not info.installed:
            if self.ctx.dialog.yesno(
                "Install Meshtastic CLI",
                "Meshtastic CLI is not installed.\n\n"
                "It will be installed with pipx, pinned to the fleet\n"
                f"baseline ({info.fleet_floor or 'requirements/core.txt'}), "
                "in the operator's pipx home.\n\n"
                "Install now?"
            ):
                self.ctx.dialog.infobox("Installing", "Installing Meshtastic CLI via pipx...")
                success, msg = self._pipx_upgrade_cli()
                if success:
                    self.ctx.dialog.msgbox("Installed", "Meshtastic CLI installed successfully!")
                else:
                    self.ctx.dialog.msgbox("Failed", f"Installation failed:\n{msg}")
            return

        # Ownership check BEFORE any version verdict: a pip --user script
        # shadowing the pipx shim means pipx upgrades a venv that never runs —
        # every future update silently no-ops (the read/write split at the
        # binary level, found live 2026-07-10).
        from utils.cli import diagnose_meshtastic_cli
        diag = diagnose_meshtastic_cli()
        if diag['kind'] == 'pip-script':
            if self.ctx.dialog.yesno(
                "CLI Install Fragmented",
                f"The meshtastic CLI at\n  {diag['path']}\n"
                "is a pip console script, NOT the pipx-managed shim — so\n"
                "pipx upgrades land in a venv this script never executes,\n"
                "and CLI updates silently do nothing.\n\n"
                "Repair now? (pipx install --force at the fleet baseline —\n"
                "makes pipx the single owner of the CLI)"
            ):
                self.ctx.dialog.infobox("Repairing CLI", "Running pipx install --force...")
                success, msg = self._pipx_upgrade_cli()
                if success:
                    self.ctx.dialog.msgbox(
                        "Repaired",
                        "The CLI is now pipx-owned at the fleet baseline.")
                else:
                    self.ctx.dialog.msgbox("Repair Failed", f"{msg}")
            return

        if not info.update_available:
            self.ctx.dialog.msgbox(
                "No Update",
                f"Meshtastic CLI is at the fleet baseline.\n\n"
                f"Installed: {info.installed}\n"
                f"Baseline:  {info.latest}"
            )
            return

        if not self.ctx.dialog.yesno(
            "Update Meshtastic CLI",
            f"Update CLI from {info.installed} to the fleet baseline "
            f"{info.latest}?\n\n"
            "Runs: pipx install --force meshtastic==<baseline>\n"
            "(in the pipx that owns the running CLI)"
        ):
            return

        self.ctx.dialog.infobox("Updating CLI", "Running pipx install --force...")
        success, msg = self._pipx_upgrade_cli()

        if success:
            self.ctx.dialog.msgbox("Update Complete", "Meshtastic CLI updated successfully!")
        else:
            self.ctx.dialog.msgbox("Update Failed", f"Failed to update CLI.\n\n{msg}")

    def _update_meshtastic_lib(self):
        """Update Meshtastic Python library (protobuf definitions)."""
        try:
            versions = _check_all_versions()
            info = versions.get('meshtastic_lib')
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to check version:\n{e}")
            return

        if not info:
            self.ctx.dialog.msgbox("Error", "Could not get library version info.")
            return

        if not info.installed:
            if self.ctx.dialog.yesno(
                "Install Meshtastic Library",
                "Meshtastic Python library is not installed.\n\n"
                "This is required for the protobuf gateway client.\n\n"
                "Install now?"
            ):
                self.ctx.dialog.infobox(
                    "Installing",
                    "Installing Meshtastic Python library..."
                )
                success, msg = self._pip_install_meshtastic()
                if success:
                    self.ctx.dialog.msgbox(
                        "Installed",
                        "Meshtastic library installed successfully!"
                    )
                else:
                    self.ctx.dialog.msgbox("Failed", f"Installation failed:\n{msg}")
            return

        if not info.update_available:
            self.ctx.dialog.msgbox(
                "No Update",
                f"Meshtastic library is at the latest version.\n\n"
                f"Installed: {info.installed}\n"
                f"Latest: {info.latest}"
            )
            return

        # Check for rnsd dual-install scenario
        from pathlib import Path
        install_note = ""
        rnsd_interface = Path('/etc/reticulum/interfaces/Meshtastic_Interface.py')
        if rnsd_interface.exists():
            install_note = (
                "\n\nNote: Meshtastic_Interface.py detected.\n"
                "Will also install system-wide for rnsd compatibility."
            )

        if not self.ctx.dialog.yesno(
            "Update Meshtastic Library",
            f"Update library from {info.installed} to {info.latest}?\n\n"
            f"This updates the protobuf definitions used by\n"
            f"the gateway bridge.{install_note}"
        ):
            return

        self.ctx.dialog.infobox(
            "Updating Library",
            "Upgrading Meshtastic Python library..."
        )
        success, msg = self._pip_install_meshtastic(upgrade=True)

        if success:
            self.ctx.dialog.msgbox(
                "Update Complete",
                "Meshtastic library updated successfully!\n\n"
                "New protobuf definitions are now available.\n"
                "Restart the gateway bridge to use them."
            )
        else:
            self.ctx.dialog.msgbox(
                "Update Failed",
                f"Failed to update library.\n\n{msg}"
            )

    def _pipx_upgrade_cli(self) -> Tuple[bool, str]:
        """Install/upgrade/repair the meshtastic CLI: floor-pinned, owner-aware.

        Two disciplines meet here (feedback_version_env_rigor):

        1. TARGET the reviewed fleet baseline, never PyPI-latest. The checker
           judges the CLI against requirements/core.txt's floor, so the writer
           must land exactly there — a bare `pipx upgrade` overshoots the
           reviewed pin the moment PyPI moves. No readable floor → refuse
           loudly rather than blind-upgrade.
        2. Run pipx as the OWNER of what actually runs. Under sudo, a bare
           pipx call writes ROOT's pipx home while the resolved CLI lives in
           the operator's — the upgrade no-ops forever (the read/write split).

        `pipx install --force meshtastic==<floor>` also REPAIRS the
        fragmented-shim case (a pip --user script shadowing the pipx shim):
        pipx rewrites ~/.local/bin/meshtastic to point at its own venv,
        making pipx the single owner again.
        """
        import os
        import pwd
        from utils.cli import find_meshtastic_cli

        floor = read_floor('meshtastic')
        if not floor:
            return False, (
                "fleet baseline (requirements/core.txt) unreadable — "
                "refusing a blind upgrade past the reviewed pin"
            )

        cli_path = find_meshtastic_cli()
        if cli_path:
            try:
                owner_uid = os.stat(cli_path).st_uid
                owner_name = pwd.getpwuid(owner_uid).pw_name
            except (OSError, KeyError) as e:
                return False, f"could not resolve CLI owner ({cli_path}): {e}"
        else:
            # Fresh install: no binary to own yet — target the OPERATOR's
            # pipx home (SUDO_USER under sudo), never root's by accident.
            from utils.paths import get_real_username
            owner_name = get_real_username()
            try:
                owner_uid = pwd.getpwnam(owner_name).pw_uid
            except KeyError as e:
                return False, f"could not resolve user {owner_name}: {e}"

        base = ['pipx', 'install', '--force', f'meshtastic=={floor}']
        if owner_uid == os.geteuid():
            cmd = base
        else:
            # Drop to the owning user so pipx uses THEIR pipx home
            # (~/.local/share/pipx) rather than the current (root) one.
            cmd = ['sudo', '-u', owner_name, '-H'] + base

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode == 0:
                logger.info("Installed meshtastic==%s CLI in %s's pipx", floor, owner_name)
                return True, result.stdout
            return False, result.stderr or result.stdout or f"Exit code: {result.returncode}"
        except subprocess.TimeoutExpired:
            return False, "pipx install timed out after 5 minutes"
        except Exception as e:
            return False, str(e)

    def _pip_install_meshtastic(self, upgrade: bool = False) -> Tuple[bool, str]:
        """Install or upgrade the meshtastic Python library.

        Routes through the ONE hardened pip helper (`utils.pip_install`): it
        resolves venv-vs-system via the SAME SSOT the version reader uses
        (`get_meshforge_venv_dir`, so read and write target one interpreter —
        the read/write split, feedback_version_env_rigor), ensures pip exists,
        checks the return code, and verifies meshtastic actually IMPORTS
        afterward. The Issue-#24 dual-install for rnsd's root Python is a second
        verified call; its failure is surfaced honestly, never swallowed.
        """
        from pathlib import Path

        # Target the reviewed fleet baseline, not PyPI-latest: the checker
        # flags "update available" only when BELOW the floor, so the writer
        # must land exactly ON it — a bare `--upgrade meshtastic` overshoots
        # the reviewed pin. Refuse a blind upgrade when the floor is
        # unreadable; a bare bootstrap INSTALL (nothing present yet) may
        # still proceed unpinned.
        floor = read_floor('meshtastic')
        if floor:
            spec = f'meshtastic=={floor}'
        elif upgrade:
            return False, (
                "fleet baseline (requirements/core.txt) unreadable — "
                "refusing a blind upgrade past the reviewed pin"
            )
        else:
            spec = meshtastic_spec()

        # Primary install into MeshForge's interpreter (venv if present, else
        # system pip with --break-system-packages auto-applied).
        primary = pip_install([spec], upgrade=upgrade,
                              verify_import='meshtastic', timeout=120)
        if not primary.ok:
            return False, primary.detail

        # Dual-install for rnsd (Issue #24): rnsd runs as root and needs
        # meshtastic in root's system Python, where pipx/--user installs don't
        # reach. verify_import='meshtastic' with sudo runs the root-import check.
        rnsd_interface = Path('/etc/reticulum/interfaces/Meshtastic_Interface.py')
        if rnsd_interface.exists():
            self.ctx.dialog.infobox(
                "System Install",
                "Also installing system-wide for rnsd..."
            )
            rnsd_result = pip_install(
                [spec], python='python3', sudo=True, break_system=True,
                ignore_installed=True, upgrade=upgrade,
                verify_import='meshtastic', timeout=120,
            )
            if not rnsd_result.ok:
                # subprocess.run does NOT raise on nonzero exit, and "installed"
                # is not "importable" — both traps are closed by the helper, so
                # a real rnsd-copy failure reaches here instead of passing as
                # full success (Issue #24 defeated).
                logger.warning(
                    "rnsd system-wide meshtastic install failed: %s", rnsd_result.detail
                )
                self.ctx.dialog.msgbox(
                    "rnsd Install Incomplete",
                    "The Meshtastic library updated for MeshForge, but the\n"
                    "system-wide copy that rnsd needs did NOT install.\n\n"
                    "Impact: the RNS gateway bridge may not pick up the new\n"
                    "protobuf definitions until this lands (Issue #24).\n\n"
                    "Fix: re-run this update from the Updates menu. If it\n"
                    "keeps failing, the error below shows why:\n\n"
                    f"{rnsd_result.detail[:400]}"
                )

        return True, primary.stdout or primary.detail

    def _firmware_info(self):
        """Show firmware update information."""
        try:
            versions = _check_all_versions()
            info = versions.get('firmware')
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to check version:\n{e}")
            return

        if not info:
            self.ctx.dialog.msgbox("Error", "Could not get firmware version info.")
            return

        installed = info.installed or "Unknown (connect radio)"
        latest = info.latest or "Unknown"
        update_needed = " [UPDATE AVAILABLE]" if info.update_available else ""

        self.ctx.dialog.msgbox(
            "Node Firmware",
            f"NODE FIRMWARE STATUS{update_needed}\n"
            f"{'=' * 40}\n\n"
            f"Installed: {installed}\n"
            f"Latest:    {latest}\n\n"
            f"{'=' * 40}\n"
            "FIRMWARE UPDATE OPTIONS:\n\n"
            "1. Web Flasher (recommended):\n"
            "   https://flasher.meshtastic.org\n\n"
            "2. Meshtastic Flasher (desktop app):\n"
            "   pip install meshtastic-flasher\n\n"
            "3. meshtastic CLI:\n"
            "   meshtastic --flash\n\n"
            "Note: Backup your node config before updating!\n"
            "Use: meshtastic --export-config > backup.yaml",
            width=60,
            height=22
        )

    def _update_meshforge(self):
        """Update MeshForge, then offer what the update could not fix.

        Screens that miss a package send the user here. The git update returns
        early when there is nothing new, so the offer follows every ending of
        it except a "No".
        """
        if self._run_meshforge_update():
            self._repair_dependencies(only_if_needed=True)

    def _repair_dependencies(self, only_if_needed: bool = False):
        """Software Updates > Repair / Reinstall: needs no git and no update."""
        dr = dependency_repair
        self.ctx.dialog.infobox("Repair / Reinstall",
                                "Checking the packages MeshForge needs.\n"
                                "This can take a minute on a small Pi...")
        parts = dr.survey()
        missing = [p for p in parts if p.state == dr.MISSING]
        others = [p for p in parts if p.state in (dr.BLOCKED, dr.UNKNOWN)
                  or (p.state == dr.OFF and not only_if_needed)]
        notes = "\n".join(f"{p.name}: {p.state}\n  {p.detail}" for p in others)

        if not missing:
            if others:
                self.ctx.dialog.msgbox(
                    "Nothing Reinstalled", "No package was found that can be reinstalled here.\n\n"
                    + notes, width=74)
            elif not only_if_needed:
                self.ctx.dialog.msgbox(
                    "Nothing To Repair", f"All {len(parts)} parts MeshForge needs are installed\n"
                    "and load.")
            return

        listed = "\n".join(f"  {p.name}\n    {p.detail}" for p in missing)
        if not self.ctx.dialog.yesno(
            "Repair / Reinstall",
            f"Missing on this box:\n\n{listed}\n\n"
            + (f"Not touched:\n{notes}\n\n" if notes else "")
            + "Install them now? This needs the internet and can take\n"
              "several minutes. No service is restarted.",
            width=74,
        ):
            return

        done = dr.repair(missing, progress=lambda name: self.ctx.dialog.infobox(
            "Repair / Reinstall", f"Installing {name}...\n\nPlease wait."))
        fixed = [p for p in done if p.state == dr.OK]
        failed = [p for p in done if p.state != dr.OK]
        lines = [f"[OK  ] {p.name}" for p in fixed]
        lines += [f"[FAIL] {p.name} ({p.state})\n       {p.detail}" for p in failed]
        lines.append("")
        if fixed:
            lines.append("Restart this TUI to use what was installed.")
        if any(p.name == dr.RNS or p.name.endswith("(for rnsd)") for p in fixed):
            lines.append("rnsd was NOT restarted. Start or restart it in Service Control.")
        self.ctx.dialog.msgbox("Repair Incomplete" if failed else "Repaired",
                               "\n".join(lines), width=74)

    def _run_meshforge_update(self) -> bool:
        """The git update itself. False only when the user said No.

        Update MeshForge itself — git truth, verified, per-step honest.

        2026-07-10 redesign ("I have not successfully updated MeshForge"):
        the old flow compared release version strings (which only move on
        releases, so a continuously-shipped repo never showed an update),
        ran a merging `git pull` as root, and closed with "Update Complete"
        while the RUNNING services kept executing old code. Now: state =
        HEAD vs origin/main after a real fetch (as the repo owner),
        ``--ff-only`` with dirty/diverged surfaced honestly, deps step only
        when requirements changed, the active meshforge services are
        restarted with per-unit verified results, and the closing dialog is
        a per-step status report — never a blanket success.
        """
        self.ctx.dialog.infobox("MeshForge", "Reading git state (fetching origin)...")
        state = get_meshforge_git_state(fetch=True)

        if not state.is_git_repo:
            self.ctx.dialog.msgbox(
                "Not a Git Repository",
                "MeshForge is not installed via git.\n\n"
                "To update, re-run the installer:\n\n"
                "curl -sSL https://raw.githubusercontent.com/Nursedude/meshforge/main/install.sh | sudo bash"
            )
            return True
        if state.fetch_ok is False:
            self.ctx.dialog.msgbox(
                "Cannot Verify Remote",
                "git fetch failed, so the remote state is UNKNOWN — refusing\n"
                "to claim either 'up to date' or 'update available'.\n\n"
                f"{state.error or ''}"
            )
            return True
        if state.dirty:
            self.ctx.dialog.msgbox(
                "Local Changes Present",
                "The working tree has uncommitted local modifications —\n"
                "refusing to update over them.\n\n"
                "Review with: git -C " + (state.repo_dir or '') + " status"
            )
            return True
        if state.ahead:
            self.ctx.dialog.msgbox(
                "Local Branch Ahead",
                f"This checkout is {state.ahead} commit(s) AHEAD of\n"
                "origin/main — a fast-forward update is impossible.\n\n"
                "Push the local commits (git push origin main) or reset\n"
                "deliberately; the updater will not merge for you."
            )
            return True
        if not state.update_available:
            self.ctx.dialog.msgbox(
                "Up To Date",
                "MeshForge is at origin/main.\n\n"
                f"HEAD: {(state.head or 'unknown')[:12]}\n"
                "(verified against a live fetch)"
            )
            return True

        services = meshforge_services_to_restart()
        svc_note = (", ".join(services) if services
                    else "none active")
        if not self.ctx.dialog.yesno(
            "Update MeshForge",
            f"origin/main is {state.behind} commit(s) ahead.\n"
            f"  {(state.head or '')[:12]} -> {(state.remote_head or '')[:12]}\n\n"
            "This will:\n"
            "1. Fast-forward the checkout (as the repo owner)\n"
            "2. Update Python dependencies (only if requirements changed)\n"
            "3. Refresh systemd unit files\n"
            f"4. Restart the active MeshForge services ({svc_note})\n\n"
            "Continue?"
        ):
            return False

        steps = []  # (step, ok/None=skipped, detail)

        # Step 1: git fast-forward, success re-derived from HEAD.
        self.ctx.dialog.infobox("Updating MeshForge", "Step 1/4: git fast-forward...")
        old_head = state.head
        ok, detail = run_meshforge_git_update()
        steps.append(("git", ok, detail))
        if not ok:
            self._show_update_report(steps, aborted=True)
            return True

        # Step 2: deps — only when a requirements file changed old..new
        # (unknown diff = run the step; skipping on unknown is the
        # silent-failure direction).
        new_state = get_meshforge_git_state(fetch=False)
        req_changed = requirements_changed(old_head, new_state.head or 'HEAD')
        if req_changed is False:
            steps.append(("deps", None, "skipped — no requirements change"))
        else:
            self.ctx.dialog.infobox("Updating MeshForge",
                                    "Step 2/4: updating Python dependencies...")
            requirements_file = repo_root() / 'requirements.txt'
            if requirements_file.exists():
                result = pip_install([], requirements_file=requirements_file,
                                     timeout=300)
                steps.append(("deps", result.ok,
                              result.detail[:200] if not result.ok else "installed"))
            else:
                steps.append(("deps", False, "requirements.txt not found"))

        # Step 3: unit files (best-effort, witnessed).
        self.ctx.dialog.infobox("Updating MeshForge", "Step 3/4: refreshing unit files...")
        ok, detail = self._refresh_service_files()
        steps.append(("unit files", ok, detail))
        steps.append(("user units",) + self._user_unit_verdict()[:2])

        # Step 4: restart the services that host the updated code — the gap
        # that made updates look like no-ops (running daemons kept old code).
        if services and _HAS_SERVICE_CHECK:
            for svc in services:
                self.ctx.dialog.infobox("Updating MeshForge",
                                        f"Step 4/4: restarting {svc}...")
                r_ok, r_msg = _apply_config_and_restart(svc)
                steps.append((f"restart {svc}", r_ok,
                              "restarted" if r_ok else r_msg[:200]))
        elif services:
            steps.append(("restarts", False,
                          "service control unavailable — restart manually: "
                          + ", ".join(services)))
        else:
            steps.append(("restarts", None, "no active MeshForge services"))

        self._show_update_report(steps)
        return True

    def _refresh_service_files(self) -> Tuple[bool, str]:
        """Copy updated systemd unit files into place (system + user)."""
        from pathlib import Path
        from utils.paths import get_real_user_home
        import shutil

        meshforge_dir = repo_root()
        copied = []
        skipped = []
        try:
            svc_src = meshforge_dir / 'scripts' / 'meshforge.service'
            svc_dst = Path('/etc/systemd/system/meshforge.service')
            if svc_src.exists() and svc_dst.exists():
                # Never replace a unit that runs a DIFFERENT PROGRAM under the
                # same name (2026-10-21: the TUI launcher's unit overwrote the
                # running NOC orchestrator's; the next restart crash-looped it).
                from utils import user_unit_templates as uut
                verdict, have, want = uut.same_program(svc_dst, svc_src)
                if verdict in ("same", "none"):
                    shutil.copy2(str(svc_src), str(svc_dst))
                    copied.append("meshforge.service")
                else:
                    skipped.append(f"meshforge.service NOT replaced ({verdict}: installed runs "
                                   f"{have or '?'}, template runs {want or '?'}) — decide "
                                   f"which program owns the name")

            user_svc_dir = get_real_user_home() / '.config' / 'systemd' / 'user'
            templates_dir = meshforge_dir / 'templates' / 'systemd'
            if templates_dir.exists():
                user_svc_dir.mkdir(parents=True, exist_ok=True)
                # One rule with update.sh (utils.user_unit_templates): an
                # installer-RENDERED template is never copied raw — a raw copy
                # overwrote meshcore-chat's working unit (2026-10-21).
                # Target-aware: never through a symlink (a masked unit is
                # /dev/null), never switches a rendered variant.
                from utils import user_unit_templates as uut
                for st in uut.deploy_plan(templates_dir, user_svc_dir):
                    if st.action == "copy":
                        # copy2 keeps the template's mode; the plan never
                        # returns a symlinked target, so nothing is written through
                        shutil.copy2(str(st.cls.template), str(user_svc_dir / st.cls.unit))
                        copied.append(st.cls.unit)
                    elif st.say:
                        skipped.append(f"{st.cls.unit} not copied ({st.cls.kind}: {st.reason})")

            if copied:
                daemon_reload()
        except (OSError, PermissionError) as e:
            return False, f"{', '.join(copied)} then failed: {e}"
        except Exception as e:
            return False, f"unit-file refresh error: {e}"
        detail = ", ".join(copied) if copied else "none to refresh"
        if skipped:
            detail += "; " + "; ".join(skipped)
        return True, detail

    def _user_unit_verdict(self):
        """(ok, verdict, lines) for this box's installed user units, judged
        against this checkout's templates by utils.user_unit_templates — the
        same rule every copier obeys. A raw placeholder unit cannot start and
        sat silent for ~40 h on 2026-10-21; this is where the app says so."""
        from utils import user_unit_templates as uut
        from utils.paths import get_real_user_home
        try:
            rows = uut.audit(repo_root() / "templates" / "systemd",
                             get_real_user_home() / ".config" / "systemd" / "user")
        except Exception as e:
            return False, f"UNKNOWN — audit could not run: {e}", []
        return uut.summarize(rows)

    def _user_unit_audit(self):
        """Software Updates > User Unit Templates — read-only."""
        ok, verdict, lines = self._user_unit_verdict()
        body = [verdict, ""] + lines
        body += ["", "RAW = the installed unit still carries its install-time",
                 "placeholder and CANNOT START. DIFFERS (advisory) = it matches",
                 "no template in this checkout: an older render, or a unit the",
                 "other app (MeshForge/MeshAnchor) installed on this shared box.",
                 "Each line names its fix; this screen never changes the box."]
        self.ctx.dialog.textbox("User Unit Templates", "\n".join(body), width=78)

    def _show_update_report(self, steps, aborted: bool = False):
        """Per-step honest completion report — never a blanket 'Complete'."""
        lines = ["MESHFORGE UPDATE " + ("ABORTED" if aborted else "REPORT"),
                 "=" * 40, ""]
        any_fail = aborted
        for name, ok, detail in steps:
            if ok is None:
                mark = "SKIP"
            elif ok:
                mark = "OK  "
            else:
                mark = "FAIL"
                any_fail = True
            lines.append(f"[{mark}] {name}: {detail}")
        lines.append("")
        if any_fail:
            lines.append("One or more steps did NOT complete — the box may be")
            lines.append("running mixed old/new code. Fix the failed step and")
            lines.append("re-run this update.")
        else:
            lines.append("All steps verified. Restart this TUI to load the")
            lines.append("new code in the menu you are looking at: meshforge")
        self.ctx.dialog.msgbox(
            "Update " + ("Failed" if any_fail else "Applied"),
            "\n".join(lines), width=70)

    def _run_update_command(self, component: str, command: str) -> Tuple[bool, str]:
        """Execute an update command safely."""
        try:
            import shlex
            if '|' in command or '>' in command or '&&' in command:
                cmd_args = ['bash', '-c', command]
            else:
                cmd_args = shlex.split(command)
            result = subprocess.run(
                cmd_args,
                capture_output=True,
                text=True,
                timeout=300
            )

            if result.returncode == 0:
                logger.info(f"Updated {component} successfully")
                return True, result.stdout

            error_msg = result.stderr or result.stdout or f"Exit code: {result.returncode}"
            logger.error(f"Failed to update {component}: {error_msg}")
            return False, error_msg

        except subprocess.TimeoutExpired:
            logger.error(f"Update timeout for {component}")
            return False, "Update timed out after 5 minutes"
        except Exception as e:
            logger.error(f"Update error for {component}: {e}")
            return False, str(e)
