"""
Fleet Backup Commands — the TUI's view of scripts/fleet_backup.sh

The backup WRITER, the PUSH to peers and the ROTATION are the shell script's
alone (scripts/fleet_backup.sh + scripts/lib/backup_rotate.sh; the same code
the meshforge-backup timer runs as root). This module runs it and reports its
exit code honestly; it only LISTS and VERIFIES archives itself.

Why (Fable r2/r3, 2026-12-02): this module used to carry its own writer, push
and mtime-sorted rotation. Each copy drifted from the archive-name contract:
the rotation deleted the last COMPLETE archive and left latest dangling, the
writer never captured the Meshtastic node identity yet named its archive
complete and made it `latest`, and a same-second unique suffix escaped the
rotation glob forever. One implementation, one contract:

  <host>-<YYYYMMDD-HHMMSS>.tar.gz       complete
  <host>-<YYYYMMDD-HHMMSS>-gap.tar.gz   an identity could not be read (exit 2);
                                        never `latest`, rotated like any other,
                                        the newest COMPLETE one is always kept

fleet_backup.sh exit codes: 0 ok · 2 INCOMPLETE (identity gap) · 4 push
reached no peer (fleet config present) · 3 rotation incomplete · other = failed.

Fleet config is read from ~/.config/meshforge/fleet.json (local only).
"""

import json
import logging
import os
import re
import shlex
import subprocess
import tarfile
import zlib
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from commands.base import CommandResult, ResultStatus
from utils.paths import MeshForgePaths, get_real_user_home

logger = logging.getLogger(__name__)


# ============================================================================
# Constants
# ============================================================================

BACKUP_DIR_NAME = ".meshforge-fleet-backups"
FLEET_BACKUP_SH = Path(__file__).resolve().parents[2] / "scripts" / "fleet_backup.sh"
BACKUP_TIMEOUT_S = 900
GAP_SUFFIX = "-gap.tar.gz"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_BOX = re.compile(r"^\s*[═║╔╗╚╝─]")          # banner boxes, incl. their text rows
# fleet_backup_exit_status's own words for an identity gap — rc 2 alone is not
# proof (bash usage errors are 2 too; Fable r4)
_GAP_SAID = "identity category"
_PUSH = re.compile(r"^push: pushed (\d+) failed (\d+)", re.M)
_ARCHIVE = re.compile(r"^(/\S+\.tar\.gz)$", re.M)


# ============================================================================
# Fleet config
# ============================================================================

def load_fleet_config() -> Optional[Dict]:
    """Load fleet configuration from ~/.config/meshforge/fleet.json.

    Returns None if fleet config doesn't exist (local-only mode).
    """
    config_path = MeshForgePaths.get_config_dir() / "fleet.json"
    if not config_path.is_file():
        return None

    try:
        with open(config_path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed to load fleet config: %s", e)
        return None


def get_backup_base() -> Path:
    """Get the fleet backup base directory."""
    fleet_cfg = load_fleet_config()
    if fleet_cfg and "backup_dir" in fleet_cfg:
        raw = fleet_cfg["backup_dir"]
        return Path(raw.replace("~", str(get_real_user_home())))
    return get_real_user_home() / BACKUP_DIR_NAME


# ============================================================================
# Run THE script
# ============================================================================

def _run_script(action: str, timeout: int) -> subprocess.CompletedProcess:
    """fleet_backup.sh ACTION against THIS module's idea of the store/config
    (fleet.json backup_dir is honoured via MF_FLEET_BACKUP_BASE)."""
    env = {**os.environ,
           "MF_FLEET_BACKUP_BASE": str(get_backup_base()),
           "MF_FLEET_CONFIG": str(MeshForgePaths.get_config_dir() / "fleet.json")}
    # errors="replace": one non-UTF-8 byte in a filename or a peer's output
    # raised UnicodeDecodeError out of the TUI after the backup had run (r4)
    return subprocess.run(["bash", str(FLEET_BACKUP_SH), action],
                          capture_output=True, text=True, errors="replace",
                          timeout=timeout, env=env)


_WARN = re.compile(r"^!|INCOMPLETE|FAILED|REFUSED|NOT |could not|cannot", re.I)


def _readable(text: str) -> str:
    """The script's output for a dialog: no ANSI, no banner boxes; EVERY
    warning line first (Fable r5: a 30-line tail cut an early '!' from a
    dialog titled Complete), then the tail of the rest."""
    lines = []
    for ln in _ANSI.sub("", text).splitlines():
        ln = ln.rstrip()
        if ln and not _BOX.match(ln):
            lines.append(ln.strip())
    warns = [ln for ln in lines if _WARN.search(ln)]
    rest = [ln for ln in lines if not _WARN.search(ln)][-20:]
    if warns and rest:
        return "\n".join(warns + ["", "…"] + rest)
    return "\n".join(warns or rest) or "(no output)"


def _result(r: subprocess.CompletedProcess, what: str, push: bool = False) -> CommandResult:
    detail = _readable(r.stdout + "\n" + r.stderr)
    archives = _ARCHIVE.findall(r.stdout)
    data = {"rc": r.returncode, "archive_path": archives[-1] if archives else ""}
    if push:
        m = _PUSH.search(_ANSI.sub("", r.stderr))
        data["pushed"] = int(m.group(1)) if m else None
        if r.returncode in (0, 3, 4) and not data["pushed"]:
            # zero peers reached is not a push (r4: "Backup & Push Complete"
            # with no off-box copy); no summary line at all = unobservable
            why = "NO peer received the archive" if m else "the push result was not reported"
            return CommandResult(
                success=False, status=ResultStatus.WARNING, data=data,
                message=f"{what} INCOMPLETE: {why} — there is no off-box copy.\n\n{detail}")
    if r.returncode == 0:
        return CommandResult(success=True, status=ResultStatus.SUCCESS,
                             message=f"{what} done.\n\n{detail}", data=data)
    if r.returncode == 2 and _GAP_SAID in r.stderr:
        offbox = (" NO peer received it either — no off-box copy."
                  if push and not data.get("pushed") else "")
        return CommandResult(
            success=False, status=ResultStatus.WARNING, data=data,
            message=(f"{what} INCOMPLETE: an identity could not be read and is NOT in "
                     f"the archive (named -gap; latest not moved).{offbox} As root it is "
                     f"captured: {_root_rerun(push)}\n\n{detail}"))
    if r.returncode == 3:
        return CommandResult(
            success=False, status=ResultStatus.WARNING, data=data,
            message=f"{what} written, but ROTATION is INCOMPLETE (rc 3).\n\n{detail}")
    return CommandResult(success=False, status=ResultStatus.ERROR, data=data,
                         message=f"{what} FAILED (rc {r.returncode}).\n\n{detail}")


def _root_rerun(push: bool = False) -> str:
    """The rerun that writes to the SAME store this TUI lists (a fleet.json
    backup_dir is passed through; sudo drops the env otherwise — r4), shell-
    quoted (r5: a quote in backup_dir broke the command shown to paste)."""
    base = get_backup_base()
    tail = f"bash {shlex.quote(str(FLEET_BACKUP_SH))} {'--push' if push else '--local'}"
    if base == get_real_user_home() / BACKUP_DIR_NAME:
        return f"sudo {tail}"
    return f"sudo env MF_FLEET_BACKUP_BASE={shlex.quote(str(base))} {tail}"


def run_backup(push: bool = False) -> CommandResult:
    """Back up this node (fleet_backup.sh --local), or back up AND push to the
    fleet.json backup targets (--push). Rotation runs after either."""
    what = "Backup + push" if push else "Backup"
    try:
        r = _run_script("--push" if push else "--local", timeout=BACKUP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return CommandResult(success=False, status=ResultStatus.ERROR,
                             message=(f"{what} did not FINISH within {BACKUP_TIMEOUT_S} s — it "
                                      "may have run partially (check List Backups)"))
    except OSError as e:
        return CommandResult(success=False, status=ResultStatus.ERROR,
                             message=f"{what} did not run: {e}")
    return _result(r, what, push=push)


def rotate_backups() -> CommandResult:
    """Prune old backups with THE rotation (fleet_backup.sh --rotate: newest N
    + newest of each of N days per host; the newest COMPLETE archive and
    latest's target always kept; N = fleet.json keep_backups, default 7)."""
    try:
        r = _run_script("--rotate", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return CommandResult(success=False, status=ResultStatus.ERROR,
                             message=f"Rotation did not run: {e}")
    res = _result(r, "Rotation")
    if r.returncode == 3:
        res.message = f"Rotation INCOMPLETE (rc 3).\n\n{_readable(r.stdout + chr(10) + r.stderr)}"
    return res


# ============================================================================
# List backups
# ============================================================================

def list_backups(hostname: Optional[str] = None) -> CommandResult:
    """List available backup archives.

    Args:
        hostname: Filter by hostname. None lists all.
    """
    base = get_backup_base()
    if not base.is_dir():
        return CommandResult(
            success=True,
            status=ResultStatus.SUCCESS,
            message="No backups found",
            data={"hosts": {}},
        )

    hosts = {}
    for host_dir in sorted(base.iterdir()):
        if not host_dir.is_dir():
            continue
        host_name = host_dir.name
        if hostname and host_name != hostname:
            continue

        # symlinks out FIRST: stat() of a dangling latest raised (Fable r4)
        archives = sorted((a for a in host_dir.glob("*.tar.gz") if not a.is_symlink()),
                          key=lambda p: p.stat().st_mtime, reverse=True)

        if not archives:
            continue

        latest_target = None
        latest_link = host_dir / "latest.tar.gz"
        if latest_link.is_symlink():
            latest_target = latest_link.resolve().name

        host_backups = []
        for archive in archives:
            host_backups.append({
                "name": archive.name,
                "size": archive.stat().st_size,
                "modified": datetime.fromtimestamp(archive.stat().st_mtime).isoformat(),
                "is_latest": archive.name == latest_target,
                "incomplete": archive.name.endswith(GAP_SUFFIX),
            })

        hosts[host_name] = host_backups

    total = sum(len(v) for v in hosts.values())
    return CommandResult(
        success=True,
        status=ResultStatus.SUCCESS,
        message=f"{total} backup(s) across {len(hosts)} host(s)",
        data={"hosts": hosts},
    )


# ============================================================================
# Verify backup
# ============================================================================

def verify_backup(archive_path: str) -> CommandResult:
    """Verify a backup archive integrity."""
    path = Path(archive_path)
    if not path.is_file():
        return CommandResult(
            success=False,
            status=ResultStatus.ERROR,
            message=f"File not found: {archive_path}",
        )

    try:
        with tarfile.open(str(path), "r:gz") as tar:
            members = tar.getmembers()
            has_manifest = any("manifest.json" in m.name for m in members)
            file_count = len(members)

        incomplete = path.name.endswith(GAP_SUFFIX)
        return CommandResult(
            success=True,
            status=ResultStatus.WARNING if incomplete else ResultStatus.SUCCESS,
            message=(f"Archive OK: {file_count} entries, manifest={'yes' if has_manifest else 'no'}"
                     + (" — INCOMPLETE (-gap): an identity is NOT in it" if incomplete else "")),
            data={
                "file_count": file_count,
                "has_manifest": has_manifest,
                "size": path.stat().st_size,
                "incomplete": incomplete,
            },
        )
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:   # cut off, or damaged inside
        return CommandResult(
            success=False,
            status=ResultStatus.ERROR,
            message="Archive is corrupted",
            error=str(e),
        )
