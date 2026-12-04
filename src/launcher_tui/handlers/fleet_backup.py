"""
Fleet Backup Handler — Backup and restore fleet node state.

Provides TUI access to fleet backup/restore operations:
  - Local node backup (identity, config, AI memory)
  - Push backups to peer Pis for redundancy
  - List and verify backup archives
  - Rotate old backups
  - Fleet config setup wizard

Feature-gated: requires the "fleet_management" deployment-profile flag.
"""

import logging
import subprocess
import sys
import time
from pathlib import Path

from backend import clear_screen
from handler_protocol import BaseHandler
from commands.base import ResultStatus
from commands.fleet_backup import (
    list_backups,
    load_fleet_config,
    rotate_backups,
    run_backup,
    verify_backup,
    get_backup_base,
)
from utils.paths import get_real_user_home, get_real_username, MeshForgePaths
from utils.restore_drill import read_last_drill

_DRILL_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "restore_drill.py"
_DRILL_TIMEOUT_S = 1800

logger = logging.getLogger(__name__)


class FleetBackupHandler(BaseHandler):
    """TUI handler for fleet backup and recovery."""

    handler_id = "fleet_backup"
    menu_section = "fleet"

    def menu_items(self):
        return [
            ("fleet_backup", "Fleet Backup       Backup fleet state (no restore here)", "fleet_management"),
        ]

    def execute(self, action):
        if action == "fleet_backup":
            self._fleet_backup_menu()

    def _fleet_backup_menu(self):
        while True:
            fleet_cfg = load_fleet_config()
            has_fleet = fleet_cfg is not None

            choices = [
                ("local", "Backup This Node    Create local backup archive"),
            ]

            if has_fleet:
                choices.append(("push", "Backup & Push       Backup + push to peer Pis"))

            choices.extend([
                ("list", "List Backups        View all backup archives"),
                ("verify", "Verify Backup       Check archive integrity"),
                ("status", "Fleet Status        Last backup per node"),
                ("drill", f"Restore Drill       {_drill_label(read_last_drill())}"),
                ("rotate", "Rotate Backups      Remove old archives"),
            ])

            if not has_fleet:
                choices.append(("setup", "Setup Fleet Config  Configure peer Pis"))

            choices.append(("back", "Back"))

            choice = self.ctx.dialog.menu(
                "Fleet Backup & Recovery",
                "Backup node state (identity, config, AI memory) for disaster recovery:",
                choices,
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "local": ("Backup This Node", self._backup_local),
                "push": ("Backup & Push", self._backup_and_push),
                "list": ("List Backups", self._list_backups),
                "verify": ("Verify Backup", self._verify_backup),
                "status": ("Fleet Status", self._fleet_status),
                "drill": ("Restore Drill", self._restore_drill),
                "rotate": ("Rotate Backups", self._rotate_backups),
                "setup": ("Setup Fleet Config", self._setup_fleet_config),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "FleetBackupHandler._fleet_backup_menu")

    def _show_result(self, what: str, result) -> None:
        """Title from the STATUS, body = the script's own words (Fable r3: an
        INCOMPLETE backup was shown as 'Backup Complete ... created successfully')."""
        if result.success:
            title = f"{what} Complete"
        elif result.status == ResultStatus.WARNING:
            title = f"{what} INCOMPLETE"
        else:
            title = f"{what} Failed"
        self.ctx.dialog.msgbox(title, f"{result.message}\n\n{result.error or ''}".rstrip())

    def _backup_local(self):
        """Back up this node with THE writer (scripts/fleet_backup.sh --local)."""
        clear_screen()
        print("Creating fleet backup of this node...\n")
        self._show_result("Backup", run_backup(push=False))

    def _backup_and_push(self):
        """Back up and push to the fleet.json backup targets (--push)."""
        clear_screen()
        print("Creating fleet backup and pushing to peers...\n")
        self._show_result("Backup & Push", run_backup(push=True))

    def _list_backups(self):
        """List all available backup archives."""
        result = list_backups()
        hosts = result.data.get("hosts", {})

        if not hosts:
            self.ctx.dialog.msgbox("No Backups", "No backup archives found.")
            return

        lines = []
        for host_name, archives in sorted(hosts.items()):
            lines.append(f"=== {host_name} ({len(archives)} backups) ===")
            for a in archives[:5]:  # Show most recent 5
                size_str = _format_size(a["size"])
                latest = " (latest)" if a.get("is_latest") else ""
                gap = "  INCOMPLETE" if a.get("incomplete") else ""
                lines.append(f"  {a['name']}  {size_str}{latest}{gap}")
            if len(archives) > 5:
                lines.append(f"  ... and {len(archives) - 5} more")
            lines.append("")

        self.ctx.dialog.msgbox("Fleet Backups", "\n".join(lines))

    def _verify_backup(self):
        """Verify a backup archive integrity."""
        base = get_backup_base()
        if not base.is_dir():
            self.ctx.dialog.msgbox("No Backups", "No backup directory found.")
            return

        # Collect all archives
        archives = []
        for host_dir in sorted(base.iterdir()):
            if not host_dir.is_dir():
                continue
            for archive in sorted(host_dir.glob("*.tar.gz")):
                if not archive.is_symlink():
                    archives.append(archive)

        if not archives:
            self.ctx.dialog.msgbox("No Backups", "No backup archives found.")
            return

        choices = [
            (str(i), f"{a.parent.name}/{a.name}  ({_format_size(a.stat().st_size)})")
            for i, a in enumerate(archives)
        ]

        choice = self.ctx.dialog.menu("Select Backup", "Choose an archive to verify:", choices)
        if choice is None:
            return

        archive = archives[int(choice)]
        result = verify_backup(str(archive))

        if result.success and result.status == ResultStatus.WARNING:
            self.ctx.dialog.msgbox(
                "Verification OK — INCOMPLETE archive",
                f"Archive: {archive.name}\n\n{result.message}",
            )
        elif result.success:
            self.ctx.dialog.msgbox(
                "Verification OK",
                f"Archive: {archive.name}\n\n{result.message}",
            )
        else:
            self.ctx.dialog.msgbox(
                "Verification Failed",
                f"Archive: {archive.name}\n\n{result.message}\n{result.error or ''}",
            )

    def _restore_drill(self):
        """RESTORE-1: the last drill's verdict + age; optionally run one now."""
        last = read_last_drill()
        body = [last.line()]
        body += [f"  {w}" for w in last.worst]
        body += ["",
                 "The drill proves the backups can bring this fleet back: the",
                 "off-site memory / identity / vault copies decrypt and match, and",
                 "every box's archive is on its peers, dry-runs through the restore,",
                 "and holds the same identity keys as the live box. Read-only.",
                 "",
                 "Run it now? (~1-2 min; reaches every box over ssh)"]
        if not self.ctx.dialog.yesno("Restore Drill", "\n".join(body), default_no=True):
            return
        argv = _drill_argv()
        if argv is None:
            self.ctx.dialog.msgbox("Restore Drill — not run",
                                   "The TUI runs as root and no operator account could be "
                                   "resolved to run the drill as. The drill never runs as root "
                                   "(it would use root's ssh keys and own its result file).\n\n"
                                   "Run it as your user:  python3 scripts/restore_drill.py")
            return
        self.ctx.dialog.infobox("Restore Drill", "Drilling every backup layer... (read-only)")
        t0 = time.time()
        try:
            out, rc = _run_drill_bounded(argv)
            title = _title_from_record(read_last_drill(), t0, rc)
        except subprocess.TimeoutExpired as e:
            out, title = (f"The drill did not finish in {_DRILL_TIMEOUT_S}s: {e.output}."
                          ), "Restore Drill — UNKNOWN"
        except OSError as e:
            out, title = f"Could not start the drill: {e}", "Restore Drill — UNKNOWN"
        self.ctx.dialog.textbox(title, out.strip() or "(no output)")

    def _fleet_status(self):
        """Show last backup date per node."""
        result = list_backups()
        hosts = result.data.get("hosts", {})

        if not hosts:
            self.ctx.dialog.msgbox("Fleet Status", "No backups found.\n\nRun a backup first.")
            return

        lines = ["Last backup per node:\n"]
        for host_name, archives in sorted(hosts.items()):
            if archives:
                latest = archives[0]  # Already sorted newest first
                complete = next((a for a in archives if not a.get("incomplete")), None)
                gap = "  INCOMPLETE" if latest.get("incomplete") else ""
                lines.append(f"  {host_name:15s}  {latest['modified'][:19]}  "
                             f"{_format_size(latest['size'])}{gap}")
                if gap:
                    lines.append(f"  {'':15s}  last COMPLETE: "
                                 f"{complete['modified'][:19] if complete else 'NONE'}")
            else:
                lines.append(f"  {host_name:15s}  (no backups)")

        self.ctx.dialog.msgbox("Fleet Backup Status", "\n".join(lines))

    def _rotate_backups(self):
        """Remove old backup archives."""
        fleet_cfg = load_fleet_config()
        keep = 7
        if fleet_cfg:
            keep = fleet_cfg.get("keep_backups", 7)

        confirm = self.ctx.dialog.yesno(
            "Rotate Backups",
            f"Prune old backups per host: keep the {keep} newest, the newest of each\n"
            f"of the last {keep} days, and always the newest COMPLETE archive?\n\n"
            f"This cannot be undone.",
        )

        if not confirm:
            return

        self._show_result("Rotation", rotate_backups())

    def _setup_fleet_config(self):
        """Interactive fleet.json creation wizard."""
        config_path = MeshForgePaths.get_config_dir() / "fleet.json"

        if config_path.is_file():
            overwrite = self.ctx.dialog.yesno(
                "Fleet Config Exists",
                f"Fleet config already exists at:\n{config_path}\n\nOverwrite?",
            )
            if not overwrite:
                return

        self.ctx.dialog.msgbox(
            "Fleet Config Setup",
            "This wizard creates ~/.config/meshforge/fleet.json\n"
            "which tells the backup system about your fleet Pis.\n\n"
            "You will need:\n"
            "  - Hostnames and IPs of your fleet Pis\n"
            "  - Path to SSH key for fleet access\n\n"
            "Fleet config is LOCAL ONLY (never committed to git).",
        )

        # This hostname — a PRE-FILL only, so read it from the kernel instead
        # of shelling out to `hostname -s` (a box without it crashed the
        # wizard before it asked anything; KNOWN_CRASHED_L2 2026-09-22).
        import socket
        default_hostname = socket.gethostname().split(".")[0]

        this_host = self.ctx.dialog.inputbox(
            "This Hostname",
            "Short hostname for this Pi:",
            default_hostname,
        )
        if not this_host:
            return

        # Get SSH key path
        home = get_real_user_home()
        default_key = str(home / ".ssh" / "id_ed25519")
        claude_key = home / ".claude" / "ssh" / "id_ed25519"
        if claude_key.is_file():
            default_key = str(claude_key)

        ssh_key = self.ctx.dialog.inputbox(
            "SSH Key",
            "Path to SSH private key for fleet access:",
            default_key,
        )
        if not ssh_key:
            return

        # Build minimal config
        config = {
            "this_host": this_host,
            "backup_dir": f"~/{BACKUP_DIR_NAME}",
            "ssh_key": ssh_key,
            "keep_backups": 7,
            "peers": {
                this_host: {
                    "ip": "127.0.0.1",
                    "backup_targets": [],
                },
            },
        }

        self.ctx.dialog.msgbox(
            "Fleet Config Created",
            f"Basic fleet config saved to:\n{config_path}\n\n"
            f"Edit the file to add peer Pis:\n"
            f"  nano {config_path}\n\n"
            f"Add entries to 'peers' with IP and backup_targets.\n"
            f"See the fleet backup docs for the full format.",
        )

        import json
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w") as f:
            json.dump(config, f, indent=2)
        config_path.chmod(0o600)


# Avoid circular import — use local constant
BACKUP_DIR_NAME = ".meshforge-fleet-backups"


def _run_drill_bounded(argv):
    """Run the drill; on timeout send TERM first (sudo relays it, the drill's
    handler removes its tmpfs scratch) — a SIGKILL of sudo orphaned the drill,
    which kept running and recorded a result after the TUI said UNKNOWN (r2)."""
    # start_new_session: a hedge, not a fix. Review r3 believed sudo drops a TERM
    # sent from its own process group; MEASURED 2026-12-03 on the manager (sudo
    # 1.9.16p2, operator-run repro): TERM is relayed with OR without a new
    # session. Kept for sudo builds/configs (use_pty) that may differ.
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=_DRILL_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        p.terminate()
        try:
            p.communicate(timeout=60)
            e.output = "stopped with TERM (the drill removes its scratch on TERM)"
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            e.output = ("did not stop on TERM and was KILLED — its scratch may remain until "
                        "the next drill sweeps it")
        raise
    return out or "", p.returncode


def _title_from_record(last, t0: float, rc: int) -> str:
    """The verdict the drill RECORDED for this run — never the exit code alone:
    sudo errors and tracebacks exit 1 too (r3 F9)."""
    # THIS run's record: finished after the run started (r6: an age window let a
    # second run that failed at once show the previous verdict as its own)
    if last.state == "ok" and last.finished is not None and last.finished >= t0:
        return f"Restore Drill — {last.verdict}"
    return f"Restore Drill — UNKNOWN (no result recorded; rc {rc})"


def _drill_argv():
    """The drill as the REAL user, never root (review r1: the launcher runs
    the TUI under `exec sudo`). None when no non-root operator resolves."""
    import os
    base = [sys.executable, str(_DRILL_SCRIPT)]
    if os.geteuid() != 0:
        return base
    import pwd
    user = get_real_username()
    try:
        if not user or pwd.getpwnam(user).pw_uid == 0:
            return None
    except KeyError:                 # e.g. the literal "unknown" (r3 F9)
        return None
    return ["sudo", "-u", user, "-H", "--", *base]


def _drill_label(last) -> str:
    """Short menu label: the verdict and its age — never blank, never 'OK' by default."""
    if last.state == "absent":
        return "NEVER RUN"
    if last.state == "unread":
        return "result UNREADABLE"
    if last.age_s is None:
        return f"{last.verdict}, age UNKNOWN"
    return f"{last.verdict} {last.age_s / 86400:.0f} d ago" + (" — STALE" if last.stale else "")


def _format_size(size_bytes: int) -> str:
    """Format byte count as human-readable size."""
    if size_bytes < 1024:
        return f"{size_bytes}B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f}K"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f}M"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f}G"
