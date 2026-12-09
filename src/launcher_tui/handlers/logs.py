"""
Logs Handler — Log viewing functionality.

Converted from logs_menu_mixin.py as part of the mixin-to-registry migration.
"""

import logging
import subprocess
from pathlib import Path
from typing import List

from backend import clear_screen
from handler_protocol import BaseHandler
from utils.paths import ReticulumPaths, get_real_user_home
import os

from utils.service_check import service_unit_presence

try:
    from utils.logging_config import set_log_level, get_current_log_level, cleanup_old_logs
    _HAS_LOG_LEVEL = True
    _HAS_GET_LEVEL = True
    _HAS_CLEANUP = True
except ImportError:
    _HAS_LOG_LEVEL = False
    _HAS_GET_LEVEL = False
    _HAS_CLEANUP = False


#: systemd's coredump MESSAGE_ID (part of the match systemd builds for a unit filter).
_COREDUMP_MESSAGE_ID = "fc2e22bc6ee647b6b90729ab34a250b1"


def _operator_known() -> bool:
    """False only when running as root with no SUDO_USER to name the operator."""
    return os.geteuid() != 0 or os.environ.get("SUDO_USER", "") not in ("", "root")


def _journal_uid() -> int:
    """The OPERATOR's uid for user-unit journal matches (one impl:
    ``_service_ops_common.journal_uid``; this name stays patchable)."""
    from ._service_ops_common import journal_uid
    return journal_uid()


class LogsHandler(BaseHandler):
    """TUI handler for log viewing."""

    handler_id = "logs"
    menu_section = "system"

    MESH_UNITS = ['meshtasticd', 'rnsd', 'mosquitto', 'nomadnet']

    def menu_items(self):
        return [
            ("logs", "Logs                View/follow logs", None),
        ]

    def execute(self, action):
        if action == "logs":
            self._logs_menu()

    def _logs_menu(self):
        while True:
            choices = [
                ("live-mesh", "Live: meshtasticd      (Ctrl+C to stop)"),
                ("live-rns", "Live: rnsd             (Ctrl+C to stop)"),
                ("live-all", "Live: all services     (Ctrl+C to stop)"),
                ("errors", "Errors                 Last hour, priority err+"),
                ("mesh-50", "meshtasticd            Last 50 lines"),
                ("rns-50", "rnsd                   Last 50 lines"),
                ("boot", "Boot Messages          This boot"),
                ("kernel", "Kernel Messages        dmesg"),
                ("meshforge", "MeshForge App Logs     Browse log files"),
                ("history", "Journal History        Pulled to the center, per box"),
                ("crash", "Crash Log              TUI error output"),
                ("level", "Log Level              Change runtime verbosity"),
                ("cleanup", "Log Cleanup            Remove old log files"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Log Viewer",
                "Snapshots open in an in-app scrollable pane; "
                "Live views stream in the terminal (Ctrl+C to stop):",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "live-mesh": ("Live meshtasticd Logs", self._view_live_meshtasticd),
                "live-rns": ("Live rnsd Logs", self._view_live_rnsd),
                "live-all": ("Live All Logs", self._view_live_all),
                "errors": ("Error Logs", self._view_error_logs),
                "mesh-50": ("meshtasticd Logs", self._view_meshtasticd_recent),
                "rns-50": ("rnsd Logs", self._view_rnsd_recent),
                "boot": ("Boot Messages", self._view_boot_messages),
                "kernel": ("Kernel Messages", self._view_kernel_messages),
                "meshforge": ("MeshForge Logs", self._view_meshforge_logs),
                "history": ("Journal History", self._view_journal_history),
                "crash": ("Crash Log", self._view_crash_log),
                "level": ("Log Level", self._change_log_level),
                "cleanup": ("Log Cleanup", self._cleanup_logs),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "LogsHandler._logs_menu")

    def _view_live_log(self, title: str, cmd: List[str]) -> None:
        clear_screen()
        print(f"=== {title} (Ctrl+C to stop) ===\n")
        proc = None
        try:
            proc = subprocess.Popen(cmd)
            proc.wait(timeout=300)
        except FileNotFoundError:
            # The tool is absent (no journalctl on this box). Say so here;
            # letting it escape gave safe_call's generic "File Not Found"
            # (KNOWN_CRASHED_L2, 2026-09-22).
            print(f"  UNKNOWN — '{cmd[0]}' is not installed on this box, so this")
            print("  log cannot be followed here. Nothing was read.")
            self.ctx.wait_for_enter()
        except subprocess.TimeoutExpired:
            print("\n[Log view timed out after 5 minutes]")
        except KeyboardInterrupt:
            pass
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    # _show_command_output is inherited from BaseHandler (promoted there
    # 2026-06-16 so every handler can show captured command output in-pane).

    def _view_live_meshtasticd(self):
        self._view_live_log(
            "meshtasticd live log",
            ['journalctl', '-u', 'meshtasticd', '-f', '-n', '30', '--no-pager'],
        )

    def _view_live_rnsd(self):
        self._view_live_log(
            "rnsd live log",
            ['journalctl', '-u', 'rnsd', '-f', '-n', '30', '--no-pager'],
        )

    def _mesh_journal_args(self):
        """(journalctl match terms, notes) for the mesh units THIS box has.

        A unit with no unit file made the journal's unit filter print "-- No
        entries --", which read as a quiet service; a USER-scope unit (nomadnet
        on some boxes) never matches the system unit filter at all (2026-09-25).

        Matches are raw journal FIELD terms joined with ``+``, never ``-u`` /
        ``--user-unit``: ``--user-unit`` filters on the CALLER's uid, so under
        sudo (the normal launch) it matched nothing — measured 2026-10-08 on the
        dev/manager box, same unit, operator 14 lines / root 0. The groups below are the
        ones journalctl builds for ``-u``/``--user-unit``; counts matched on that
        box (16 = 16, 14 = 14) over a window with no coredump entries.
        A check that FAILS is "could not check", never "not installed" — and
        that unit is still read (non-author review 2026-10-08)."""
        terms, absent, user, unknown = [], [], [], []
        uid = _journal_uid()

        def add(*group):
            if terms:
                terms.append("+")
            terms.extend(group)

        # The groups journalctl itself builds for -u / --user-unit (systemd
        # 257, SYSTEMD_LOG_LEVEL=debug): the unit's own lines, its manager's
        # lines, its COREDUMPS and object messages — a meshtasticd core dump
        # is exactly what the err+ screen exists for (review 2026-10-08).
        def add_system(u):
            add(f"_SYSTEMD_UNIT={u}.service")
            add(f"UNIT={u}.service", "_PID=1")
            add(f"COREDUMP_UNIT={u}.service", f"MESSAGE_ID={_COREDUMP_MESSAGE_ID}")
            add(f"OBJECT_SYSTEMD_UNIT={u}.service", "_UID=0")

        def add_user(u):
            from ._service_ops_common import user_unit_match
            add(*user_unit_match(u, uid))   # one builder (seam), its "+" kept

        for unit in self.MESH_UNITS:
            sys_p = service_unit_presence(unit)
            if sys_p == "installed":
                add_system(unit)
                continue
            usr_p = service_unit_presence(unit, user=True)
            if usr_p == "absent" and not _operator_known():
                # root WITHOUT SUDO_USER asked ROOT's user manager — its
                # "No files found" says nothing about the operator's units
                usr_p = "unknown"
            if usr_p == "installed":
                add_user(unit)
                user.append(unit)
            elif "unknown" in (sys_p, usr_p):
                add_system(unit)
                add_user(unit)
                unknown.append(unit)
            else:
                absent.append(unit)
        notes = []
        if absent:
            notes.append(f"Not installed on this box: {', '.join(absent)} — no lines "
                         "from them means ABSENT, not quiet.")
        if unknown:
            notes.append(f"Could not check whether installed: {', '.join(unknown)} — "
                         "read anyway; no lines from them is UNKNOWN, not quiet.")
        if user:
            notes.append(f"User-scope unit(s): {', '.join(user)} (matched by the "
                         f"operator's uid {uid}).")
        if 'rnsd' not in absent:
            notes.append("rnsd runs with --service and logs to its config dir's "
                         "'logfile', not the journal — see rnsd Logs.")
        if 'nomadnet' not in absent:
            notes.append("nomadnet logs to ~/.nomadnetwork/logfile; the journal holds "
                         "only its start/stop lines.")
        return terms, notes

    def _show_units_output(self, title: str, base_cmd: list, timeout: int = 15) -> None:
        args, notes = self._mesh_journal_args()
        head = "\n".join(notes) + ("\n\n" if notes else "")
        if not args:
            self.ctx.dialog.textbox(title, head + "None of the mesh units exist on this box.")
            return
        self.ctx.dialog.textbox(title, head + self._capture_command(base_cmd + args, timeout))

    def _view_live_all(self):
        args, _notes = self._mesh_journal_args()
        if not args:
            self.ctx.dialog.msgbox("Mesh services live log",
                                   "None of the mesh units exist on this box.")
            return
        self._view_live_log("Mesh services live log",
                            ['journalctl', '-f', '-n', '30', '--no-pager'] + args)

    def _view_error_logs(self):
        self._show_units_output("Mesh Service Errors (last hour, priority err+)",
                                ['journalctl', '-p', 'err', '--since', '1 hour ago',
                                 '--no-pager'], timeout=30)

    def _view_meshtasticd_recent(self):
        self._show_command_output(
            "meshtasticd (last 50 lines)",
            ['journalctl', '-u', 'meshtasticd', '-n', '50', '--no-pager'])

    def _view_rnsd_recent(self):
        """rnsd's REAL log is its config dir's 'logfile' (`rnsd --service`
        logs to file); the journal holds only systemd's start/stop lines. This
        screen read the journal alone and could never show an RNS error
        (2026-09-25: the logfile held 276 [Error] lines, none visible here)."""
        path = ReticulumPaths.get_config_dir() / "logfile"
        parts = []
        try:
            raw = path.read_bytes()
            lines = raw.replace(b"\x00", b"").decode("utf-8", "replace").splitlines()
            nul = raw.count(b"\x00")
            parts.append(f"=== {path} (last 50 of {len(lines)} lines"
                         + (f"; {nul} NUL byte(s) stripped — likely a power-loss truncation" if nul else "")
                         + ") ===")
            parts.extend(lines[-50:] or ["(file is empty)"])
        except FileNotFoundError:
            parts.append(f"=== {path}: not found — rnsd may not run with --service here, "
                         "or uses another config dir ===")
        except OSError as e:
            parts.append(f"=== {path}: UNREADABLE ({e}) — rnsd's log could not be read ===")
        parts += ["", "=== systemd journal (start/stop only under --service) ===",
                  self._capture_command(['journalctl', '-u', 'rnsd', '-n', '15', '--no-pager'])]
        self.ctx.dialog.textbox("rnsd Logs", "\n".join(parts))

    def _view_boot_messages(self):
        self._show_units_output("Mesh Service Boot Messages (this boot)",
                                ['journalctl', '-b', '-n', '100', '--no-pager'])

    def _view_kernel_messages(self):
        self._show_command_output(
            "Kernel messages (dmesg)",
            ['dmesg', '--time-format=reltime'], timeout=10)

    def _view_meshforge_logs(self):
        home = get_real_user_home()
        log_dirs = [
            home / ".config" / "meshforge" / "logs",
            home / ".cache" / "meshforge" / "logs",
        ]

        all_logs = []
        for d in log_dirs:
            if d.exists():
                all_logs.extend(d.glob("meshforge_*.log"))
                all_logs.extend(d.glob("meshforge_*.log.*"))

        if not all_logs:
            self.ctx.dialog.msgbox(
                "MeshForge Logs",
                "No MeshForge application logs found.\n\n"
                "Logs are written to:\n"
                f"  {log_dirs[0]}\n\n"
                "Logs are created automatically during each session."
            )
            return

        all_logs.sort(key=lambda f: f.stat().st_mtime, reverse=True)

        if len(all_logs) == 1:
            self._display_log_file(all_logs[0])
            return

        choices = []
        for i, log_file in enumerate(all_logs[:10]):
            stat = log_file.stat()
            size_kb = stat.st_size / 1024
            from datetime import datetime
            mtime = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M')
            label = f"{log_file.name:<30s} {size_kb:>6.1f}KB  {mtime}"
            choices.append((str(i), label))
        choices.append(("back", "Back"))

        choice = self.ctx.dialog.menu(
            "MeshForge Log Files",
            f"Found {len(all_logs)} log file(s). Newest first:",
            choices
        )

        if choice is None or choice == "back":
            return

        try:
            idx = int(choice)
            self._display_log_file(all_logs[idx])
        except (ValueError, IndexError):
            pass

    def _display_log_file(self, log_path: Path, tail_lines: int = 80) -> None:
        # In-app scrollable pane (In-Domain/MF018 Class 3) — was a print-to-
        # terminal + wait-for-enter.
        try:
            content = log_path.read_text()
            lines = content.strip().split('\n')
            total = len(lines)
            shown = lines[-tail_lines:]
            header = (
                f"{log_path.name} — {total} total lines, "
                f"showing last {len(shown)}\n"
                f"Path: {log_path}  "
                f"({log_path.stat().st_size / 1024:.1f} KB)\n"
                + "=" * 60)
            self.ctx.dialog.textbox(
                log_path.name, header + "\n" + '\n'.join(shown))
        except OSError as e:
            self.ctx.dialog.msgbox("Error", f"Failed to read log file:\n{e}")

    def _view_journal_history(self):
        """Box journals live in RAM; their history is pulled to a center
        over ssh. Show the pull's own status (one reader: ``journal_pull.py
        status`` on the center) — or UNKNOWN, never a blank pane."""
        from utils import journal_pull_view
        self.ctx.dialog.textbox("Journal History", journal_pull_view.status_text())

    def _view_crash_log(self):
        crash_paths = [
            get_real_user_home() / ".cache" / "meshforge" / "logs" / "tui_errors.log",
            Path("/tmp") / "tui_errors.log",
        ]

        crash_log = None
        for p in crash_paths:
            if p.exists() and p.stat().st_size > 0:
                crash_log = p
                break

        if not crash_log:
            self.ctx.dialog.msgbox(
                "Crash Log",
                "No crash log found (good news!).\n\n"
                "The crash log captures unhandled exceptions\n"
                "and stderr output from the TUI process."
            )
            return

        self._display_log_file(crash_log, tail_lines=50)

    def _change_log_level(self):
        """Change the runtime log level."""
        if not _HAS_LOG_LEVEL:
            self.ctx.dialog.msgbox("Error", "Log level control unavailable.")
            return

        current = get_current_log_level() if _HAS_GET_LEVEL else "UNKNOWN"

        choices = [
            ("DEBUG", f"DEBUG          {'(current)' if current == 'DEBUG' else 'Verbose'}"),
            ("INFO", f"INFO           {'(current)' if current == 'INFO' else 'Normal'}"),
            ("WARNING", f"WARNING        {'(current)' if current == 'WARNING' else 'Quiet'}"),
            ("ERROR", f"ERROR          {'(current)' if current == 'ERROR' else 'Errors only'}"),
        ]

        choice = self.ctx.dialog.menu(
            "Log Level",
            f"Current level: {current}\nChange runtime log verbosity:",
            choices
        )

        if choice and choice in ("DEBUG", "INFO", "WARNING", "ERROR"):
            level = getattr(logging, choice)
            set_log_level(level)
            self.ctx.dialog.msgbox(
                "Log Level Changed",
                f"Log level set to {choice}.\n\n"
                "This affects the current session only.\n"
                "File logging always captures DEBUG level."
            )

    def _cleanup_logs(self):
        """Remove old log files."""
        if not _HAS_CLEANUP:
            self.ctx.dialog.msgbox("Error", "Log cleanup unavailable.")
            return

        choice = self.ctx.dialog.yesno(
            "Log Cleanup",
            "Remove log files older than 30 days?\n\n"
            "This frees disk space on long-running deployments.\n"
            "Current session logs will not be affected."
        )

        if choice:
            deleted = cleanup_old_logs(max_age_days=30)
            self.ctx.dialog.msgbox(
                "Log Cleanup Complete",
                f"Removed {deleted} old log file(s)." if deleted
                else "No old log files found."
            )
