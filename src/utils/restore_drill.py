"""RESTORE-1 — the monthly restore drill: can every backup layer actually bring us back?

A backup nobody restores is a WRITER without a READER (operator 2026-12-02:
"housekeeping failed: writers had no readers"). This drill is the reader. It
re-runs, read-only, the legs of the first manual drill (2026-12-02 08:11) and
the per-box content leg that found the 2026-12-03 meshtasticd-identity gap:

  L1 memory   — a depth-1 clone of the off-site memory repo: every tracked
                file's blob == the live file (or edited after the push); local
                HEAD pushed.
  L2 identity — the clone's identities.tar.gz.gpg decrypts (streamed, never
                written) to exactly the seal, and the seal == the live keys.
  L3 vault    — a depth-1 clone of fleet-vault: ciphertext + plaintext sha ==
                its MANIFEST, `git bundle verify` rc 0, the vaulted head is in
                the bundle, and the vault is not stale.
  L4 per box  — for EVERY box in fleet.json: its newest complete archive
                (`latest.tar.gz`) is on every backup target with the same
                sha; one peer copy dry-runs through the REAL
                `fleet_restore.sh --dry-run` (non-root, operator 12-03); and
                the archived identity files hash equal to the live ones.

Verdicts are tri-state plus WARN (PASS / WARN / FAIL / UNKNOWN). Overall:
any FAIL -> FAIL (exit 1); else any UNKNOWN -> UNKNOWN (exit 2, never a pass);
else PASS (exit 0, WARNs shown). Zero checks is UNKNOWN, not PASS.

Safety invariants (each pinned by tests/test_restore_drill.py):
  * READ-ONLY on every store and box: remote commands are hostname / readlink /
    sha256sum / test, plus the read-only meshtasticd state-root resolver run as
    `python3 -B` (no .pyc written — r5); copies are pulled TO a private scratch
    dir, never pushed.
  * Plaintext (decrypted bundle, pulled archives) lives only in a private
    (0700) TMPFS dir, removed on exit; key bytes are hashed, never printed.
  * The restore script runs WITHOUT root, dry-run only.
  * sudo is used for one thing: `sudo -n sha256sum` of a live identity file
    the user cannot read. No sudo -> that file is UNKNOWN, never a pass.

Result: one JSON file (RESULT_REL) read by `--status` and the TUI (Fleet
Backup -> Restore Drill) through `read_last_drill()` — one reader for every
surface. The monthly cron line (`--cron-line`, ONE constant that harness_audit
compares exactly) ends in `cron_verdict.sh restore_drill $?`, so a
FAIL/UNKNOWN drill — or a drill that stops running (3x the monthly cadence) —
reaches honest_status through the watchdog's `cron_verdict_stale`. A run with
--box or --no-offsite is partial and is never recorded as the result.
"""

from __future__ import annotations

import calendar
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from utils.paths import get_real_user_home
from utils.state_inventory import (
    IDENTITY_BACKUP_BLOB,
    IDENTITY_BACKUP_OUT,
    IDENTITY_SIZE,
    read_identity_seal,
)

PASS, WARN, FAIL, UNKNOWN = "PASS", "WARN", "FAIL", "UNKNOWN"
VERDICTS = (PASS, WARN, FAIL, UNKNOWN)
EXIT = {PASS: 0, WARN: 0, FAIL: 1, UNKNOWN: 2}

REPO = Path(__file__).resolve().parents[2]
FLEET_RESTORE = REPO / "scripts" / "fleet_restore.sh"

# Relative to the real user's home. One constant per artifact (rule 5).
RESULT_REL = ".local/state/meshforge/restore_drill.json"
LOCK_REL = ".local/state/meshforge/restore_drill.lock"
FLEET_JSON_REL = ".config/meshforge/fleet.json"
STORE_REL = ".meshforge-fleet-backups"          # == fleet_backup.sh remote_dir root
PASSPHRASE_REL = ".config/meshforge/.rns_backup_passphrase"  # == identity_backup.sh PASS_FILE
VAULT_REL = "fleet-vault"
VAULT_KEY_REL = ".config/age/fleet-vault.key"
VAULT_BUNDLE = "fleet-configs.bundle.age"

# Staleness bounds. The writers' cadences: nightly archive, 6-hourly memory
# push, monthly vault. A bound is the cadence plus slack, never tighter.
ARCHIVE_MAX_AGE_S = 3 * 86400
MEMORY_PUSH_MAX_LAG_S = 12 * 3600
VAULT_MAX_AGE_S = 40 * 86400
# How stale a result may get before a surface calls it STALE (monthly cron).
RESULT_STALE_S = 40 * 86400

SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
CMD_TIMEOUT_S = 120
CLONE_TIMEOUT_S = 600

# Archive top-dir-relative prefix -> live path prefix: ONLY what fleet_restore.sh
# Phase 4 actually copies back (r4: home/config/<anything> was counted as
# restorable though only home/config/meshforge is). Unmapped = WARN.
ARCHIVE_TO_LIVE: Tuple[Tuple[str, str], ...] = (
    ("home/reticulum/", "~/.reticulum/"),
    ("home/config/meshforge/", "~/.config/meshforge/"),
    ("etc/reticulum/", "/etc/reticulum/"),
    ("root/.portduino/", "/root/.portduino/"),
    ("var/lib/meshtasticd/", "/var/lib/meshtasticd/"),
)
# meshtasticd rewrites these on every config/owner edit, so a difference from
# a day-old archive is EXPECTED drift (WARN), not a broken backup. The FAIL
# case — the archive cannot bring the identity back — is the dry-run's verdict.
MTD_IDENTITY_PROTOS = ("config.proto", "device.proto")
# The RNS identities fleet_backup.sh PROMISES to carry (its writer copies exactly
# these; every other key is the encrypted identity layer's, judged by L2 and
# state_audit — measured 12-03: the manager's lab keys are deliberately NOT in
# the plaintext tar). Always probed on the LIVE box: one the box holds and the
# archive lacks is the "writer never captured it" FAIL (r2, r4). Test-pinned
# against fleet_backup.sh's text.
RNS_STD_IDENTITIES = ("/etc/reticulum/storage/transport_identity",
                      "~/.reticulum/storage/transport_identity",
                      "~/.config/meshforge/gateway_identity")
# Asked on the LIVE box: which meshtasticd state root the unit runs from — the
# same resolver the writer records (`SEEN <root> running|stopped` / `ABSENT`).
# The drill never takes the archive's own record as proof of the box (r4).
MTD_ROOT_CMD = "python3 -B /opt/meshforge/scripts/meshtasticd_state_root.py 2>/dev/null || echo NOSCRIPT"
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
# Where a meshtasticd state tree can live on a box (the writer captures both).
# Probed on a box whose unit is ABSENT: a tree on disk is an identity to lose
# even with no unit (r6: the writer records exactly that case as a gap).
KNOWN_MTD_ROOTS = ("/root/.portduino/default", "/var/lib/meshtasticd/.portduino/default")
MAX_MEMBER_BYTES = 16 * 1024 * 1024
# Archive names a store may hold: <box>-YYYYMMDD-HHMMSS[-gap].tar.gz — a peer
# could plant any name; nothing else is fetched or dry-run (r4 F1).
_ARCHIVE_NAME = r"-\d{8}-\d{6}(?:-gap)?\.tar\.gz"


# ── result model ────────────────────────────────────────────────────────────

@dataclass
class Check:
    leg: str          # L1 memory / L2 identity / L3 vault / L4 copies|dryrun|content
    box: str
    verdict: str
    detail: str

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {self.verdict!r}")
        # archive / peer data flows into details: no raw ESC, no forged newline (r7)
        self.leg, self.box, self.detail = (_printable(str(x)) for x in (self.leg, self.box, self.detail))


@dataclass
class DrillResult:
    started: float
    finished: float
    host: str
    checks: List[Check] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        return overall(c.verdict for c in self.checks)


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


def overall(verdicts: Iterable[str]) -> str:
    """FAIL beats UNKNOWN beats WARN beats PASS; NO checks is UNKNOWN."""
    vs = list(verdicts)
    if not vs:
        return UNKNOWN
    for v in (FAIL, UNKNOWN, WARN):
        if v in vs:
            return v
    return PASS


def exit_code(verdict: str) -> int:
    return EXIT[verdict]


# ── pure helpers ────────────────────────────────────────────────────────────

_STAMP = re.compile(r"-(\d{8})-(\d{6})(?:-gap)?\.tar\.gz$")


def archive_stamp_epoch(name: str) -> Optional[float]:
    """The writer's UTC-less local stamp in an archive name, as epoch (local tz)."""
    m = _STAMP.search(name)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
    except (ValueError, OverflowError):
        return None


def age_verdict(age_s: Optional[float], max_s: float, what: str) -> Tuple[str, str]:
    """Age bound with the RTC-less-Pi clause: a negative/absurd age is UNKNOWN."""
    if age_s is None:
        return UNKNOWN, f"{what}: age unknown"
    if age_s < -300:
        return UNKNOWN, f"{what}: stamped {-age_s / 3600:.1f} h in the FUTURE (clock?)"
    if age_s > max_s:
        return FAIL, f"{what} is {_dur(age_s)} old (bound {_dur(max_s)})"
    return PASS, f"{what} {_dur(max(age_s, 0))} old"


def _dur(sec: float) -> str:
    return f"{sec / 3600:.1f} h" if sec < 2 * 86400 else f"{sec / 86400:.1f} d"


def archive_live_path(member: str) -> Optional[str]:
    """Top-dir-relative archive member -> live path ("~/..." or absolute)."""
    for pre, live in ARCHIVE_TO_LIVE:
        if member.startswith(pre):
            rest = member[len(pre):]
            if not rest or ".." in rest.split("/"):
                return None
            return live + rest
    return None


def parse_state_record(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ln in text.splitlines():
        k, sep, v = ln.partition("=")
        if sep and k not in out:
            out[k] = v
    return out


@dataclass
class ArchiveIdentities:
    """Identity material in one archive: live path -> sha256, by kind."""
    rns: Dict[str, str] = field(default_factory=dict)
    mtd: Dict[str, str] = field(default_factory=dict)
    unmapped: List[str] = field(default_factory=list)
    has_reticulum: bool = False
    mtd_live_root: Optional[str] = None
    mtd_uncompared: int = 0     # identity protos archived, but no usable live-root record
    mtd_all: Dict[str, str] = field(default_factory=dict)   # EVERY archived identity proto, by live path
    mtd_record_verdict: Optional[str] = None    # the writer's verdict= (None: pre-record archive)
    top_dirs: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)        # members that could not be read (said)


def scan_archive(path: Path) -> ArchiveIdentities:
    """Hash identity members straight from the tar stream — nothing extracted.

    RNS identity = a regular file named *identity* of exactly IDENTITY_SIZE
    bytes (identity_backup's own rule). meshtasticd = the identity protos under
    the root meshtasticd_state.txt records as live. Raises (tarfile.TarError,
    OSError) on an unreadable archive — the caller maps that to FAIL.
    """
    ids = ArchiveIdentities()
    pending_mtd: Dict[str, str] = {}   # archive rel -> sha, resolved after the record
    with tarfile.open(path, "r:gz") as tf:
        for m in tf:
            top = m.name.split("/", 1)[0]
            if top and top not in ids.top_dirs:
                ids.top_dirs.append(top)
            parts = m.name.split("/", 1)
            if len(parts) != 2 or not parts[1]:
                continue
            rel = parts[1]
            if rel.startswith("etc/reticulum/") or rel.startswith("home/reticulum/"):
                ids.has_reticulum = True
            if not (m.isreg() or m.islnk()):
                continue
            size = m.size
            if m.islnk():
                try:
                    size = tf.getmember(m.linkname).size
                except KeyError:
                    continue
            base = rel.rsplit("/", 1)[-1]
            want_rns = "identity" in base and size == IDENTITY_SIZE
            want_mtd = "/.portduino/" in rel and base in MTD_IDENTITY_PROTOS
            want_rec = rel == "meshtasticd_state.txt"
            if not (want_rns or want_mtd or want_rec):
                continue
            if size > MAX_MEMBER_BYTES:          # a planted gzip bomb never reaches memory (r6)
                ids.skipped.append(f"{rel} ({size} bytes, over the {MAX_MEMBER_BYTES} cap)")
                continue
            try:
                fh = tf.extractfile(m)
            except KeyError:                    # a hard link to a LATER member (r6)
                ids.skipped.append(f"{rel} (hard link to a later member)")
                continue
            if fh is None:
                continue
            data = fh.read(MAX_MEMBER_BYTES + 1)
            if want_rec:
                rec = parse_state_record(data.decode("utf-8", "replace"))
                ids.mtd_live_root = rec.get("live") or None
                ids.mtd_record_verdict = rec.get("verdict") or None
                continue
            digest = hashlib.sha256(data).hexdigest()
            del data
            if want_mtd:
                pending_mtd[rel] = digest
                continue
            live = archive_live_path(rel)
            if live is None:
                ids.unmapped.append(rel)
            else:
                ids.rns[live] = digest
    for rel, digest in pending_mtd.items():
        ids.mtd_all["/" + rel] = digest
    root = ids.mtd_live_root
    if root and root.startswith("/") and ".." not in root:
        prefix = root.strip("/") + "/prefs/"
        for rel, digest in pending_mtd.items():
            if rel.startswith(prefix):
                ids.mtd["/" + rel] = digest
    # every archived identity proto is either compared or COUNTED (r1, r3 F4)
    ids.mtd_uncompared = len(pending_mtd) - len(ids.mtd)
    return ids


def parse_mtd_root(out: str) -> Tuple[str, Optional[str]]:
    """The box's answer -> ("SEEN", root) / ("ABSENT", None) / ("UNKNOWN", why)."""
    first = (out.strip().splitlines() or [""])[0].split()
    if len(first) >= 2 and first[0] == "SEEN" and first[1].startswith("/") and ".." not in first[1]:
        return "SEEN", first[1]
    if first[:1] == ["ABSENT"]:
        return "ABSENT", None
    return "UNKNOWN", " ".join(first)[:80] or "no answer"


def mtd_live_paths(root: Optional[str]) -> List[str]:
    return [f"{root}/prefs/{p}" for p in MTD_IDENTITY_PROTOS] if root else []


def _judge_mtd_root(ids: ArchiveIdentities, root: str, st: Callable[[str], str],
                    live: Dict[str, Tuple[str, str]], out: List[Tuple[str, str]],
                    running: bool) -> int:
    """One meshtasticd state root, box vs archive. Appends findings; returns
    the protos that matched. `running`: the unit runs from it (vs a tree left
    on disk by a box with no unit)."""
    lp = mtd_live_paths(root)
    sts = [st(x) for x in lp]
    held = {x: ids.mtd_all[x] for x in lp if x in ids.mtd_all}
    how = "runs meshtasticd from" if running else "has NO meshtasticd unit but holds a state tree at"
    if any(x not in ("OK", "MISSING") for x in sts):
        out.append((UNKNOWN, f"meshtasticd identity under {root}: unreadable (sudo -n?)"))
        return 0
    box_has = any(st(x) == "OK" and live.get(x, ("", ""))[1] != EMPTY_SHA for x in lp)
    if not box_has:
        if held:                      # r7 F6: say it, never "holds no identity"
            out.append((WARN, f"the archive holds a meshtasticd identity at {root}; the box {how} "
                              f"{root} with none there now"))
        return 0
    if not held:
        out.append((FAIL, f"the box {how} {root} WITH an identity; the archive holds none there "
                          f"(its record: {ids.mtd_live_root or 'none'}) — a restore brings a NEW node"))
        return 0
    if running and ids.mtd_live_root and ids.mtd_live_root != root:
        out.append((WARN, f"the archive's record names {ids.mtd_live_root}; the box now runs from {root}"))
    same = 0
    for path in lp:
        a_sha = held.get(path)
        status, lsha = live.get(path, ("NOREPLY", ""))
        box_proto = status == "OK" and lsha != EMPTY_SHA
        # The box holds it; the archive must bring it back, whole. The writer
        # and the dry-run accept EITHER proto, so a half identity read PASS (r5).
        if a_sha is None:
            if box_proto:
                out.append((FAIL, f"{path}: the box HAS it, the archive does not — a restore "
                                  "brings back a PARTIAL node identity"))
            continue
        if a_sha == EMPTY_SHA:
            out.append((FAIL if box_proto else WARN,
                        f"{path}: the ARCHIVED copy is EMPTY (a truncated write?)"))
        elif status == "OK" and lsha == a_sha:
            same += 1
        elif status == "OK":
            out.append((WARN, f"{path}: changed since the backup (meshtasticd rewrites it on "
                              "config edits)"))
        elif status == "MISSING":
            out.append((WARN, f"{path}: in the archive, not on the box"))
    return same


def compare_identities(ids: ArchiveIdentities, live: Dict[str, Tuple[str, str]],
                       mtd: Tuple[str, Optional[str]] = ("UNKNOWN", "not asked")
                       ) -> List[Tuple[str, str]]:
    """(verdict, detail) per finding; `live` maps path -> (status, sha).

    status: OK / MISSING / UNREADABLE / NOREPLY. `live` must carry every
    archived RNS identity, RNS_STD_IDENTITIES, and the LIVE meshtasticd root's
    protos; `mtd` is the box's own answer for which root that is. Every claim
    about the BOX comes from `live`/`mtd`, never from the archive (r4).
    """
    out: List[Tuple[str, str]] = []
    st = lambda path: live.get(path, ("NOREPLY", ""))[0]  # noqa: E731
    # RNS: the writer's promised identities, measured on the box
    for path in RNS_STD_IDENTITIES:
        if path in ids.rns:
            continue
        if st(path) == "OK":
            out.append((FAIL, f"the box HAS {path} but the archive does not — a restore loses that key"))
        elif st(path) != "MISSING":
            out.append((UNKNOWN, f"{path}: not in the archive, and whether the box holds it is "
                                 f"{st(path).lower()} (sudo -n?)"))
    same = 0
    for path, sha in sorted(ids.rns.items()):
        status, lsha = live.get(path, ("NOREPLY", ""))
        if status == "OK" and lsha == sha:
            same += 1
        elif status == "OK":
            out.append((FAIL, f"{path}: archived identity != live (restore brings a DIFFERENT key)"))
        elif status == "MISSING":
            out.append((WARN, f"{path}: in the archive, gone from the box"))
        else:
            out.append((UNKNOWN, f"{path}: live copy {status.lower()} (sudo -n?)"))
    # meshtasticd: what the box RUNS FROM, measured now. The archive's protos
    # are looked up AT THAT ROOT (record or not); the record only matters
    # where it disagrees with the box (r4). A box with NO unit is judged at
    # every known root it still holds a tree under (r7: a tree on disk is an
    # identity to lose even with no unit — the drill hashed it, then ignored it).
    kind, root = mtd
    mtd_same = 0
    if kind == "UNKNOWN":
        out.append((UNKNOWN, f"could not ask the box which meshtasticd root is live ({root})"))
    elif kind == "SEEN":
        mtd_same += _judge_mtd_root(ids, root, st, live, out, running=True)
        elsewhere = [x for x in ids.mtd_all if not x.startswith(f"{root}/")]
        # Since 12-03 the writer captures EVERY known tree on purpose; with a
        # complete record naming the root the box runs, the others are its
        # deliberate extras, not a finding (live run 8: moc5's standing WARN).
        deliberate = ids.mtd_record_verdict == "complete" and ids.mtd_live_root == root
        if elsewhere and not deliberate:
            out.append((WARN, f"{len(elsewhere)} meshtasticd identity proto(s) archived outside the "
                              f"live root {root} — not what the box runs"))
    elif kind == "ABSENT":
        on_disk = [r_ for r_ in KNOWN_MTD_ROOTS
                   if any(st(x) != "MISSING" for x in mtd_live_paths(r_))]
        for r_ in on_disk:
            mtd_same += _judge_mtd_root(ids, r_, st, live, out, running=False)
        if not on_disk and ids.mtd_all:
            out.append((WARN, "the archive holds a meshtasticd identity; the box runs no meshtasticd "
                              "and holds no state tree now"))
    for rel in ids.unmapped:
        out.append((WARN, f"{rel}: identity at a path the restore does not copy back"))
    if same + mtd_same:
        out.append((PASS, f"{same} RNS identit{'y' if same == 1 else 'ies'}"
                          f" + {mtd_same} meshtasticd proto(s) == live"))
    elif not out:
        # MEASURED: every promised RNS path read MISSING and the box answered
        # ABSENT / a root with no identity (r4: this line used to be asserted)
        out.append((PASS, "the box holds no identity this archive must carry (measured)"))
    return out


# fleet_restore.sh's dry-run exit codes. Only 3 and 4 are verdicts ON THE
# ARCHIVE; everything else (1 usage/infra, 5 non-root could not extract, a
# signal, 127) says the drill could not judge it — UNKNOWN (r4 F4).
DRYRUN_RC = {0: (PASS, "dry-run rc 0 — the restore accepts this archive (identities: see L4 content)"),
             3: (FAIL, "dry-run rc 3 — INCOMPLETE: cannot bring the node identity back"),
             4: (FAIL, "dry-run rc 4 — the archive is unusable (corrupt / no structure)"),
             2: (UNKNOWN, "dry-run rc 2 — cannot confirm the archive holds the LIVE identity"),
             5: (UNKNOWN, "dry-run rc 5 — a non-root dry-run could not extract it (a root restore might)")}


def dryrun_verdict(rc: int) -> Tuple[str, str]:
    return DRYRUN_RC.get(rc, (UNKNOWN, f"dry-run rc {rc} — the dry-run itself did not complete; "
                                       "the archive was not judged"))


def live_hash_script(paths: Sequence[str]) -> str:
    """Read-only: one line per path, IN ORDER — `OK <sha>` / `MISSING` / `UNREADABLE`.

    `~/x` paths are hashed relative to the remote home. Direct read first;
    `$SUDO sha256sum` only for a file the user cannot read (SUDO defaults to
    `sudo -n`, never prompting).
    """
    quoted = " ".join(shlex.quote(p[2:] if p.startswith("~/") else p) for p in paths)
    return (
        'cd ~ || exit 3; S="${SUDO-sudo -n}"\n'
        f"for p in {quoted}; do\n"
        # nearest EXISTING ancestor: absent + that ancestor searchable = truly
        # missing. A /root path stops at /root (unsearchable) -> sudo; a
        # ~/.reticulum/... path on a box without ~/.reticulum stops at ~.
        '  d=$(dirname -- "$p")\n'
        '  while [ ! -e "$d" ] && [ "$d" != / ] && [ "$d" != . ]; do d=$(dirname -- "$d"); done\n'
        '  if [ -r "$p" ]; then r=$(sha256sum -- "$p" 2>&1); rc=$?\n'
        '  elif [ ! -e "$p" ] && [ -x "$d" ]; then r="No such file"; rc=1\n'
        '  elif [ -n "$S" ]; then r=$($S sha256sum -- "$p" 2>&1); rc=$?\n'
        '  else r="Permission denied"; rc=1; fi\n'
        # the hash is the line that LOOKS like one: a sudo warning on stderr
        # ("unable to resolve host") must not turn a good read into NOREPLY (r6)
        '  h=$(printf "%s\\n" "$r" | grep -Eo "^[0-9a-f]{64}" | head -n 1)\n'
        '  if [ $rc -eq 0 ] && [ -n "$h" ]; then echo "OK $h"\n'
        '  else case "$r" in *"No such file"*) echo MISSING;; *) echo UNREADABLE;; esac; fi\n'
        "done\n"
    )


def parse_live_hashes(paths: Sequence[str], out: str) -> Dict[str, Tuple[str, str]]:
    lines = out.splitlines()
    res: Dict[str, Tuple[str, str]] = {}
    for i, p in enumerate(paths):
        ln = lines[i] if i < len(lines) else ""
        if ln.startswith("OK ") and re.fullmatch(r"[0-9a-f]{64}", ln[3:].strip()):
            res[p] = ("OK", ln[3:].strip())
        elif ln in ("MISSING", "UNREADABLE"):
            res[p] = (ln, "")
        else:
            res[p] = ("NOREPLY", "")
    return res


# ── transport (the only side-effecting seam; tests substitute it) ──────────

class Transport:
    """Run a read-only shell snippet on a box; pull a file from a box.

    The box named `this_host` runs locally; every other box over ssh to its
    address in `addrs` — the operator's ssh alias when one answers as that
    box (how the manager actually reaches boxes behind a jump host), else the
    fleet.json address. The operator's ssh config decides keys and hops; no
    host key is ever auto-accepted (the drill writes nothing, not even
    known_hosts). rc 255 = transport failure (the caller reads UNKNOWN).
    """

    def __init__(self, this_host: str, addrs: Dict[str, str], timeout: int = CMD_TIMEOUT_S):
        self.this_host = this_host
        self.addrs = addrs
        self.timeout = timeout

    def sh(self, box: str, script: str) -> Tuple[int, str]:
        if box == self.this_host:
            argv = ["bash", "-c", script]
        elif box in self.addrs:
            argv = ["ssh", "-n", *SSH_OPTS, self.addrs[box], script]
        else:
            return 255, "no address"
        try:
            r = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                               timeout=self.timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 255, "timed out"
        except OSError as e:
            return 255, str(e)
        return r.returncode, r.stdout

    def fetch(self, box: str, rel: str, dest: Path) -> bool:
        if box == self.this_host:
            try:
                shutil.copyfile(get_real_user_home() / rel, dest)
                return True
            except OSError:
                return False
        if box not in self.addrs:
            return False
        argv = ["scp", "-q", *SSH_OPTS, f"{self.addrs[box]}:{rel}", str(dest)]
        try:
            return subprocess.run(argv, capture_output=True, timeout=self.timeout,
                                  stdin=subprocess.DEVNULL).returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_SHA = re.compile(r"[0-9a-f]{64}")


def _latest_script(box: str) -> str:
    """Read-only. Line 1 is ALWAYS `HOST <hostname>` — who actually answered."""
    d = shlex.quote(f"{STORE_REL}/{box}")
    return ('echo "HOST $(hostname)"\n'
            f"cd ~/{d} 2>/dev/null || {{ echo NOSTORE; exit 0; }}\n"
            'n=$(readlink latest.tar.gz) || { echo NOLATEST; exit 0; }\n'
            'case "$n" in */*|"") echo BADLINK; exit 0;; esac\n'
            '[ -f "$n" ] || { echo DANGLING; exit 0; }\n'
            'echo "NAME $n"; sha256sum -- "$n" | cut -d" " -f1\n')


def _copy_sha_script(box: str, name: str) -> str:
    p = shlex.quote(f"{STORE_REL}/{box}/{name}")
    return f"cd ~ && if [ -f {p} ]; then sha256sum -- {p} | cut -d' ' -f1; else echo MISSING; fi\n"


@dataclass
class Latest:
    """One machine's `latest.tar.gz` for one box's store."""
    status: str               # OK / UNREACH / WRONGHOST / BADNAME / NOSTORE / NOLATEST / BADLINK / DANGLING / ERR
    name: str = ""
    sha: str = ""
    detail: str = ""


def read_latest(tp: Transport, where: str, box: str) -> Latest:
    rc, out = tp.sh(where, _latest_script(box))
    if rc == 255:
        return Latest("UNREACH", detail=f"{where} unreachable")
    lines = out.split("\n")
    first = lines[0].split(" ", 1) if lines else [""]
    if rc != 0 or len(first) != 2 or first[0] != "HOST":
        return Latest("ERR", detail=f"{where} store read failed rc {rc}")
    host = first[1].strip()
    if host.split(".")[0] != where.split(".")[0]:
        return Latest("WRONGHOST", detail=f"the address for {where} answered as {host!r}")
    rest = [ln for ln in lines[1:] if ln.strip()]
    if rest and rest[0].startswith("NAME ") and len(rest) >= 2 and _SHA.fullmatch(rest[1].strip()):
        name = rest[0][5:]
        if not re.fullmatch(re.escape(box) + _ARCHIVE_NAME, name):
            return Latest("BADNAME", detail=f"{where}: latest is {name[:60]!r}, not a {box} archive name")
        return Latest("OK", name, rest[1].strip())
    word = rest[0].strip() if rest else "ERR"
    return Latest(word if word in ("NOSTORE", "NOLATEST", "BADLINK", "DANGLING") else "ERR",
                  detail=f"{where}: {word}")


def drill_box(box: str, targets: Sequence[str], tp: Transport, scratch: Path,
              now: float, restore_script: Path = FLEET_RESTORE) -> List[Check]:
    """L4 for one box, along the path a rebuild takes.

    A rebuild runs `fleet_restore.sh --pull-from <target>`, which fetches the
    TARGET's latest.tar.gz. So each target's latest is what is judged: same
    as the box's newest (PASS), an older restore point (WARN + age bound), or
    absent/different bytes (FAIL). One target's copy is dry-run and its
    identities compared with the live box.
    """
    checks: List[Check] = []

    def add(leg: str, v: str, d: str) -> None:
        checks.append(Check(leg, box, v, d))

    def stamp_age(name: str) -> Optional[float]:
        e = archive_stamp_epoch(name)
        return None if e is None else now - e

    own = read_latest(tp, box, box)
    if own.status in ("UNREACH", "ERR"):
        add("L4 copies", UNKNOWN, f"{own.detail} — its own archive unread")
        return checks
    if own.status == "WRONGHOST":
        add("L4 copies", FAIL, own.detail)
        return checks
    if own.status != "OK":
        add("L4 copies", FAIL, f"no complete local archive on the box ({own.status})")
    else:
        v, d = age_verdict(stamp_age(own.name), ARCHIVE_MAX_AGE_S,
                           f"newest complete archive {own.name}")
        add("L4 age", v, d)

    if box in targets:
        add("L4 copies", FAIL, f"{box} lists ITSELF as a backup target — that copy is not off-box")
    uniq = [t for i, t in enumerate(targets) if t != box and t not in targets[:i]]
    if len(uniq) + targets.count(box) != len(targets):
        add("L4 copies", WARN, "duplicate backup targets in fleet.json (counted once)")
    targets = uniq
    if not targets:
        add("L4 copies", FAIL, "no off-box backup targets in fleet.json — no off-box copy")
    candidates: List[Tuple[str, Latest]] = []
    same = 0
    for t in targets:
        tl = read_latest(tp, t, box)
        if tl.status in ("UNREACH", "ERR"):
            add("L4 copies", UNKNOWN, tl.detail)
            continue
        if tl.status == "WRONGHOST":
            add("L4 copies", FAIL, tl.detail)
            continue
        if tl.status != "OK":
            add("L4 copies", FAIL, f"target {t} holds no restorable copy ({tl.status}{': ' + tl.detail if tl.detail else ''})")
            continue
        if own.status == "OK" and tl.name == own.name:
            if tl.sha == own.sha:
                same += 1
                candidates.append((t, tl))
            else:
                add("L4 copies", FAIL, f"{tl.name} on {t} differs from the box's copy")
            continue
        # The target restores a DIFFERENT archive than the box's newest.
        if own.status == "OK":
            rc, out = tp.sh(box, _copy_sha_script(box, tl.name))
            boxsha = out.strip()
            if rc == 0 and _SHA.fullmatch(boxsha) and boxsha != tl.sha:
                add("L4 copies", FAIL, f"{tl.name} on {t} differs from the box's copy")
                continue
        v, d = age_verdict(stamp_age(tl.name), ARCHIVE_MAX_AGE_S, f"{t} restores {tl.name}")
        if v == PASS:
            ahead = ""
            if own.status == "OK":
                ea, eb = archive_stamp_epoch(own.name), archive_stamp_epoch(tl.name)
                if ea is not None and eb is not None and ea >= eb:
                    ahead = f"; the box's newest {own.name} is {(ea - eb) / 3600:.1f} h newer, NOT pushed"
                elif ea is not None and eb is not None:
                    ahead = (f"; that is {(eb - ea) / 3600:.1f} h NEWER than the box's own latest "
                             f"{own.name} (box latest link stale?)")
            v, d = WARN, d + ahead
        add("L4 copies", v, d)
        if v != FAIL:
            candidates.append((t, tl))
    if targets and same == len(targets):
        add("L4 copies", PASS, f"{own.name} == on all {same} target(s)")
    if not candidates:
        add("L4 dryrun", UNKNOWN, "no target holds a usable copy to drill")
        return checks

    # Drill ONE target's latest (prefer this box: no network) — the copy a
    # dead box would be rebuilt from.
    src, tl = next(((t, x) for t, x in candidates if t == tp.this_host), candidates[0])
    # 1. Ask the box first: every claim about the BOX is measured on the box,
    #    and the dry-run's verdict is read against what it RUNS (r4, r5, r6).
    rc, out = tp.sh(box, MTD_ROOT_CMD)
    mtd = parse_mtd_root(out) if rc != 255 else ("UNKNOWN", f"{box} unreachable")
    local = scratch / f"{box}.tar.gz"
    ids: Optional[ArchiveIdentities] = None
    scan_err = ""
    try:
        if not tp.fetch(src, f"{STORE_REL}/{box}/{tl.name}", local) or sha256_file(local) != tl.sha:
            add("L4 dryrun", UNKNOWN, f"could not pull an intact {tl.name} from {src}")
            return checks
        # 2. Scan the copy. ANY failure is captured here — an escape used to
        #    discard this box's earlier checks via guarded() (r6: zlib.error,
        #    KeyError from a forward hard link).
        try:
            ids = scan_archive(local)
        except Exception as e:  # noqa: BLE001
            scan_err = type(e).__name__
        # 3. The REAL restore script, non-root, dry-run only.
        drc: Optional[int] = None
        try:
            # ONLY these: SUDO_USER / MESHFORGE_TARGET_USER / MF_RESTORE_ROOT
            # from the caller must never steer the restore script (r3 F8)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C",
                   "HOME": str(get_real_user_home()), "TMPDIR": str(scratch),
                   "USER": os.environ.get("USER", "")}
            drc = run_group(["bash", str(restore_script), str(local), "--dry-run"], env,
                            CMD_TIMEOUT_S)
            v, d = dryrun_verdict(drc)
        except (subprocess.TimeoutExpired, OSError) as e:
            v, d = UNKNOWN, f"dry-run did not complete: {type(e).__name__}"
    finally:
        local.unlink(missing_ok=True)
    # 4. The box's live identities: promised RNS keys (r2), the root it runs
    #    from (r4) — and, for a box with NO unit, both known state roots (r6).
    mtd_paths = mtd_live_paths(mtd[1] if mtd[0] == "SEEN" else None)
    absent_paths = ([x for r_ in KNOWN_MTD_ROOTS for x in mtd_live_paths(r_)]
                    if mtd[0] == "ABSENT" else [])
    paths = list(dict.fromkeys(sorted(ids.rns if ids else {}) + list(RNS_STD_IDENTITIES)
                               + mtd_paths + absent_paths))
    rc, out = tp.sh(box, live_hash_script(paths))
    live = parse_live_hashes(paths, out) if rc != 255 else None
    # 5. The dry-run verdict, read against the record AND the box. Only a
    #    PRE-RECORD archive's rc 3 on a box with no unit AND no state tree on
    #    disk (measured) is a guess with nothing to lose (r5, r6: the writer's
    #    own `verdict=gap` for a unit-less box with a tree stays a FAIL).
    if v == FAIL and drc == 3 and mtd[0] == "ABSENT" and ids is not None \
            and ids.mtd_record_verdict is None and live is not None \
            and all(live.get(x, ("NOREPLY", ""))[0] == "MISSING" for x in absent_paths):
        v, d = WARN, (d + " — but the box runs NO meshtasticd unit and holds no state tree "
                          "(both measured): no node identity to lose; a pre-record archive's guess")
    add("L4 dryrun", v, f"{tl.name} from {src}: {d}")
    # 6. Contents — only of an archive the restore could use.
    if drc == 4 or ids is None:
        why = f"the scan failed ({scan_err})" if ids is None else "the dry-run found it unusable"
        add("L4 content", FAIL if drc == 4 else UNKNOWN, f"{tl.name}: contents not compared — {why}")
        return checks
    if len(ids.top_dirs) != 1:
        add("L4 content", FAIL, f"{tl.name}: {len(ids.top_dirs)} top-level dirs (the writer makes ONE; "
                                "the restore reads only one of them)")
        return checks
    for x in ids.skipped:
        add("L4 content", WARN, f"{tl.name}: member not read: {x}")
    if live is None:
        add("L4 content", UNKNOWN, f"{box} unreachable — live identities unread")
        return checks
    for v, d in compare_identities(ids, live, mtd):
        add("L4 content", v, f"{tl.name}: {d}")
    return checks


def run_group(argv: Sequence[str], env: Dict[str, str], timeout: float) -> int:
    """Run in a NEW process group; on timeout OR any exit from here (TERM ->
    SystemExit) the whole group is killed. Killing only `bash` left its `tar`
    extracting into the scratch after the drill returned (r7 F3)."""
    import signal as _sig
    p = subprocess.Popen(list(argv), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        return p.wait(timeout=timeout)
    finally:
        if p.poll() is None:
            for sig, grace in ((_sig.SIGTERM, 5), (_sig.SIGKILL, 5)):
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                try:
                    p.wait(timeout=grace)
                    break
                except subprocess.TimeoutExpired:
                    continue
        # A leader that EXITED is not signalled: once reaped, its group id can be
        # reused by an unrelated process. The normal exit path cleans up itself
        # (fleet_restore.sh's EXIT trap); only a still-running group is killed.


def resolve_addrs(fleet_ips: Dict[str, str], this_host: str,
                  aliases: Sequence[str], probe: Callable[[str], Optional[str]]) -> Dict[str, str]:
    """Box name -> ssh address. An alias that ANSWERS as the box wins (the
    operator's own route); else the fleet.json address. `probe(alias)` returns
    the hostname that alias reaches, or None."""
    out: Dict[str, str] = {}
    for a in aliases:
        h = probe(a)
        if h:
            out.setdefault(h.split(".")[0], a)
    for box, ip in fleet_ips.items():
        if box != this_host:
            out.setdefault(box, ip)
    return out


def _probe_hostname(alias: str) -> Optional[str]:
    try:
        r = subprocess.run(["ssh", "-n", *SSH_OPTS, alias, "hostname"], capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        return None
    h = r.stdout.strip()
    return h if r.returncode == 0 and re.fullmatch(r"[A-Za-z0-9._-]{1,253}", h) else None


# ── scratch + persistence ──────────────────────────────────────────────────

def _fstype(path: Path) -> Optional[str]:
    best, typ = "", None
    try:
        with open("/proc/self/mounts") as f:
            for ln in f:
                parts = ln.split()
                if len(parts) >= 3:
                    mnt = parts[1].replace("\\040", " ")
                    p = str(path)
                    if (p == mnt or p.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
                        best, typ = mnt, parts[2]
    except OSError:
        return None
    return typ


def private_scratch() -> Path:
    """A fresh 0700 dir on TMPFS. Refuses (RuntimeError) rather than use disk.

    MF_DRILL_SCRATCH overrides (tests: tmp_path is not tmpfs).
    """
    forced = os.environ.get("MF_DRILL_SCRATCH")
    cands = [forced] if forced else [os.environ.get("XDG_RUNTIME_DIR"),
                                     f"/run/user/{os.getuid()}", "/dev/shm"]
    for c in cands:
        if not c or not os.path.isdir(c):
            continue
        if not forced and _fstype(Path(c)) != "tmpfs":
            continue
        return Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=c))
    raise RuntimeError("no tmpfs scratch dir — refusing to write decrypted material to disk")


SCRATCH_PREFIX = "restore-drill-"


def sweep_stale_scratch() -> int:
    """Remove OUR leftover scratch dirs (a run killed by SIGKILL / power loss).
    Called only while holding the lock, so none of them is live."""
    n = 0
    forced = os.environ.get("MF_DRILL_SCRATCH")
    cands = {forced} if forced else {os.environ.get("XDG_RUNTIME_DIR"),
                                     f"/run/user/{os.getuid()}", "/dev/shm"}
    for c in cands:
        if not c or not os.path.isdir(c):
            continue
        for d in Path(c).glob(SCRATCH_PREFIX + "*"):
            try:
                if d.is_dir() and not d.is_symlink() and d.stat().st_uid == os.getuid():
                    if remove_tree(d):
                        n += 1
            except OSError:
                continue
    return n


def remove_tree(d: Path) -> bool:
    """rmtree that also removes what an archive extracted READ-ONLY (a 0555
    dir made ignore_errors leave plaintext behind — r3 F2). True = gone."""
    def _writable(func, path, _exc):
        try:
            os.chmod(os.path.dirname(path), 0o700)
            if os.path.isdir(path) and not os.path.islink(path):
                os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass
    for root, dirs, _files in os.walk(d):
        for x in dirs:
            try:
                os.chmod(os.path.join(root, x), 0o700, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(d, onexc=_writable)
    else:
        shutil.rmtree(d, onerror=_writable)
    return not d.exists()


def _raise_exit(signum, _frame):
    raise SystemExit(128 + signum)   # unwinds through run_drill's finally -> scratch removed


def write_result(res: DrillResult, home: Path) -> Path:
    dest = home / RESULT_REL
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {"started": res.started, "finished": res.finished, "host": res.host,
               "verdict": res.verdict, "checks": [asdict(c) for c in res.checks]}
    fd, tmp = tempfile.mkstemp(prefix=".restore_drill.", dir=dest.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=1)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest


NO_RESULT_HERE = "no result on this box (the drill runs from the fleet manager)"
NEVER_RECORDED = "NEVER RECORDED — this box runs the drill (cron) but holds no result"
SCHEDULE_UNKNOWN = "no result on this box — could not read its crontab to tell if it should run the drill"


def _crontab_lines() -> Optional[List[str]]:
    """The REAL operator's crontab (under the TUI's sudo too); None = unreadable."""
    argv = ["crontab", "-l"]
    if os.geteuid() == 0:
        from utils.paths import get_real_username
        user = get_real_username()
        if not user or user in ("root", "unknown"):
            return None
        argv += ["-u", user]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=10,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return [] if "no crontab" in r.stderr.lower() else None
    return r.stdout.splitlines()


def drill_scheduled_here() -> Optional[bool]:
    """Is THIS box the one that runs the drill? Its crontab carries the exact
    line (the constant harness_audit 8b checks). The fact that turns a missing
    result from "look at the manager" into an ALARM on the manager (pane r1 F1)."""
    lines = _crontab_lines()
    if lines is None:
        return None
    return CRON_LINE in (ln.strip() for ln in lines)


@dataclass
class LastDrill:
    state: str                 # "ok" | "absent" | "unread"
    verdict: str = UNKNOWN
    age_s: Optional[float] = None
    stale: bool = False
    counts: Dict[str, int] = field(default_factory=dict)
    worst: List[str] = field(default_factory=list)
    finished: Optional[float] = None
    boxes: Dict[str, List[str]] = field(default_factory=dict)   # FAIL/UNKNOWN -> boxes (sorted)
    scheduled: Optional[bool] = None    # absent only: does THIS box run the drill (its crontab)?

    def short(self) -> str:
        """THE short label every surface shows (TUI row, status pane) — one
        wording, so they can never disagree. Only the fleet manager runs the
        drill: "no result here" is said as exactly that, never "NEVER RUN"
        (false for the fleet on the other boxes)."""
        if self.state == "absent":
            return {True: NEVER_RECORDED, False: NO_RESULT_HERE}.get(self.scheduled, SCHEDULE_UNKNOWN)
        if self.state == "unread":
            return "result UNREADABLE"
        if self.age_s is None:
            return f"{self.verdict}, age UNKNOWN"
        # whole days, floored: rounding put "40 d ago" on BOTH sides of the stale bound
        return f"{self.verdict} {int(self.age_s // 86400)} d ago" + (" — STALE" if self.stale else "")

    def line(self) -> str:
        """One line for a surface (TUI / honest_status)."""
        if self.state == "absent":
            return f"restore drill: {self.short()}"
        if self.state == "unread":
            return "restore drill: result UNREADABLE — UNKNOWN"
        if self.age_s is None:
            age = "age UNKNOWN (clock?)"
        else:
            age = f"{self.age_s / 86400:.0f} d ago"
        c = " ".join(f"{k} {v}" for k, v in self.counts.items() if v)
        stale = " — STALE (monthly drill missed)" if self.stale else ""
        return f"restore drill: {self.verdict} {age}{stale} ({c})"


def read_last_drill(home: Optional[Path] = None, now: Optional[float] = None) -> LastDrill:
    """The ONE reader of the result file for every surface."""
    home = home or get_real_user_home()
    now = time.time() if now is None else now
    try:
        d = json.loads((home / RESULT_REL).read_text())
    except FileNotFoundError:
        return LastDrill("absent", scheduled=drill_scheduled_here())
    except (OSError, ValueError, RecursionError):
        return LastDrill("unread")
    try:
        checks = d["checks"]
        verdict = d["verdict"]
        finished = float(d["finished"])
        if verdict not in VERDICTS or not isinstance(checks, list):
            raise ValueError
        vs = [c["verdict"] for c in checks]
        if any(not isinstance(c.get(k), str) for c in checks for k in ("leg", "box", "detail")):
            raise ValueError          # a box that is not a name is not a result (pane r1 F2)
        if any(v not in VERDICTS for v in vs) or not math.isfinite(finished):
            raise ValueError          # an unknown verdict / NaN stamp is not a result
        if overall(vs) != verdict:
            raise ValueError          # a hand-edited verdict is not a result
        counts = {v: vs.count(v) for v in (FAIL, UNKNOWN, WARN, PASS)}
        bad = [c for c in checks if c["verdict"] == FAIL] + \
              [c for c in checks if c["verdict"] == UNKNOWN]
        worst = [_printable(f"{c['verdict']} {c['leg']} {c['box']}: {c['detail']}") for c in bad[:5]]
        if len(bad) > 5:
            worst.append(f"(+{len(bad) - 5} more FAIL/UNKNOWN — restore_drill.py --status shows the first 5)")
        # setup checks carry box "-": not a box (pane r1 F3); names are printable-only (F2)
        boxes = {v: sorted({_printable(c["box"]) for c in checks
                            if c["verdict"] == v and c["box"] not in ("-", "")}) for v in (FAIL, UNKNOWN)}
        # a box that FAILs is not repeated under UNKNOWN
        boxes[UNKNOWN] = [b for b in boxes[UNKNOWN] if b not in boxes[FAIL]]
    except (KeyError, TypeError, ValueError, AttributeError):
        return LastDrill("unread")
    age = now - finished
    age_s = None if age < -300 else max(age, 0.0)
    return LastDrill("ok", verdict, age_s, age_s is None or age_s > RESULT_STALE_S, counts, worst,
                     finished, {k: v for k, v in boxes.items() if v})


# ── orchestration ──────────────────────────────────────────────────────────

def peer_address(peer: Dict) -> str:
    """== fleet_backup.sh get_backup_targets: names-first (Arc 2), else ip."""
    return str(peer.get("name") or peer.get("ip") or "")


def load_fleet(home: Path) -> Tuple[str, Dict[str, str], Dict[str, Optional[List[str]]]]:
    cfg = json.loads((home / FLEET_JSON_REL).read_text())
    this = cfg["this_host"]
    if not isinstance(this, str) or not this.strip():
        raise ValueError("fleet.json this_host is missing or not a name")
    peers = cfg.get("peers") or {}
    if not isinstance(peers, dict) or not peers:
        raise ValueError("fleet.json has no peers — nothing to drill")
    ips = {n: peer_address(p) for n, p in peers.items()
           if isinstance(p, dict) and peer_address(p)}
    targets: Dict[str, List[str]] = {}
    for n, p in peers.items():
        bt = p.get("backup_targets") if isinstance(p, dict) else None
        # a peer that is not an object / a targets value that is not a list:
        # MALFORMED (None), drilled as a FAIL — never silently dropped (r2)
        targets[n] = [str(t) for t in bt] if isinstance(bt, list) else (
            [] if isinstance(p, dict) and bt is None else None)
    return this, ips, targets


def guarded(leg: str, box: str, fn: Callable, wrap: Optional[Callable] = None):
    """Run one leg; an exception it did not foresee (git/gpg missing, a
    timeout) is that leg's UNKNOWN — never a crash that exits 1 (= FAIL)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — every escape becomes a SAID UNKNOWN
        c = Check(leg, box, UNKNOWN, f"the drill itself failed here: {type(e).__name__}: {e}"[:300])
        return wrap(c) if wrap else [c]


def run_drill(home: Optional[Path] = None, now: Optional[float] = None,
              boxes: Optional[Sequence[str]] = None, offsite: bool = True,
              transport: Optional[Transport] = None) -> DrillResult:
    home = home or get_real_user_home()
    now = time.time() if now is None else now
    started = time.time()
    try:
        this, ips, targets = load_fleet(home)
    except (OSError, ValueError, KeyError, TypeError) as e:
        res = DrillResult(started, time.time(), os.uname().nodename)
        res.checks.append(Check("setup", "-", UNKNOWN, f"fleet.json unusable: {type(e).__name__}: {e}"))
        return res
    if transport is None:
        try:
            from utils.fleet_hosts import resolve_fleet_hosts
            aliases = resolve_fleet_hosts()
        except Exception as e:       # an unreadable list -> fleet.json addresses only, SAID
            aliases = []
            res0 = Check("setup", this, WARN, f"fleet_hosts unreadable ({type(e).__name__}); "
                                              "using fleet.json addresses only")
        else:
            res0 = None
        transport = Transport(this, resolve_addrs(ips, this, aliases, _probe_hostname))
    else:
        res0 = None
    tp = transport
    res = DrillResult(started, 0.0, this)
    if res0 is not None:
        res.checks.append(res0)
    scratch = private_scratch()
    try:
        os.chmod(scratch, 0o700)
        if offsite:
            from utils import restore_drill_offsite as off
            mem = home / IDENTITY_BACKUP_OUT.rsplit("/", 1)[0]
            l1, clone = guarded("L1 memory", this, lambda: off.drill_memory(mem, scratch, this, now),
                                lambda c: ([c], None))
            res.checks += l1

            def live_sha(paths: Sequence[str]) -> Dict[str, Tuple[str, str]]:
                rc, out = tp.sh(this, live_hash_script(paths))
                return parse_live_hashes(paths, out) if rc != 255 else {}
            res.checks += guarded("L2 identity", this, lambda: off.drill_identity(
                clone, scratch, this, home / PASSPHRASE_REL, live_sha))
            res.checks += guarded("L3 vault", this, lambda: off.drill_vault(
                home / VAULT_REL, home / VAULT_KEY_REL, scratch, this, now))
        for box in (boxes or sorted(targets)):
            if box not in targets:
                res.checks.append(Check("L4 copies", box, FAIL, "not in fleet.json peers"))
                continue
            if targets[box] is None:
                res.checks.append(Check("L4 copies", box, FAIL, "fleet.json entry malformed "
                                                                "(not an object / targets not a list)"))
                continue
            res.checks += guarded("L4 copies", box, lambda: drill_box(
                box, targets[box], tp, scratch, now))
    finally:
        if not remove_tree(scratch):
            res.checks.append(Check("setup", this, UNKNOWN,
                                    f"scratch {scratch} could NOT be removed — plaintext may remain"))
    res.finished = time.time()
    return res


def render(res: DrillResult) -> str:
    out = [f"restore drill on {res.host}: {res.verdict} "
           f"({len(res.checks)} checks, {res.finished - res.started:.0f} s)"]
    order = {FAIL: 0, UNKNOWN: 1, WARN: 2, PASS: 3}
    for c in sorted(res.checks, key=lambda c: (order.get(c.verdict, 9), str(c.leg), str(c.box))):
        out.append(f"  {c.verdict!s:7} {c.leg!s:11} {c.box!s:18} {c.detail}")
    return "\n".join(out)


CRON_LINE = ('0 8 7 * * /opt/meshforge/scripts/restore_drill.py '
             '>"$HOME/.local/state/meshforge/cron_out/restore_drill.out" 2>&1; '
             '/opt/meshforge/scripts/cron_verdict.sh restore_drill $?')


def is_full_run(boxes: Optional[Sequence[str]], no_offsite: bool) -> bool:
    """Only a run over EVERY layer may stand as the recorded result."""
    return not boxes and not no_offsite


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="RESTORE-1 monthly restore drill (read-only).",
                                 allow_abbrev=False)
    ap.add_argument("--box", action="append", help="L4 for only this box (repeatable); "
                                                   "L1-L3 still run unless --no-offsite")
    ap.add_argument("--no-offsite", action="store_true", help="skip L1-L3 (memory, identity, vault)")
    ap.add_argument("--status", action="store_true", help="print the last result and exit with its code")
    ap.add_argument("--cron-line", action="store_true",
                    help="print THE monthly crontab line (harness_audit compares it exactly)")
    a = ap.parse_args(argv)
    if a.cron_line:
        say(CRON_LINE)
        return 0
    home = get_real_user_home()
    if a.status:
        last = read_last_drill(home)
        say(last.line())
        for w in last.worst:
            say("  " + w)
        if last.state != "ok" or last.stale:
            return EXIT[UNKNOWN]
        return EXIT[last.verdict]
    if os.geteuid() == 0:
        # root would use root's ssh keys, run the restore script as root, and
        # leave a root-owned lock/result that breaks every later user run (r2)
        say("restore drill: UNKNOWN — refusing to run as root; run it as the operator user")
        return EXIT[UNKNOWN]
    full = is_full_run(a.box, a.no_offsite)
    lock_p = home / LOCK_REL
    try:
        lock_p.parent.mkdir(parents=True, exist_ok=True)
        lk = open(lock_p, "w")
    except OSError as e:
        say(f"restore drill: UNKNOWN — cannot open the lock {lock_p}: {type(e).__name__}: {e}")
        return EXIT[UNKNOWN]
    with lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say("restore drill: another run holds the lock — not a result")
            return 75
        old = {sig: signal.signal(sig, _raise_exit) for sig in (signal.SIGTERM, signal.SIGHUP)}
        try:
            swept = sweep_stale_scratch()
            if swept:
                say(f"(removed {swept} leftover scratch dir(s) of a killed run)")
            try:
                res = run_drill(home, boxes=a.box, offsite=not a.no_offsite)
            except Exception as e:  # noqa: BLE001 — a crash is UNKNOWN, never exit 1 (= FAIL)
                why = str(e) if isinstance(e, RuntimeError) else f"the drill crashed: {type(e).__name__}: {e}"
                res = DrillResult(time.time(), time.time(), os.uname().nodename,
                                  [Check("setup", "-", UNKNOWN, why[:300])])
        finally:
            for sig, h in old.items():
                signal.signal(sig, h)
        return finish(res, home, full)


def say(msg: str) -> None:
    """print that cannot raise (a non-UTF-8 or full stdout broke the seam, r4 F5)."""
    try:
        print(msg)
    except Exception:  # noqa: BLE001
        try:
            sys.stderr.write(msg.encode("ascii", "replace").decode("ascii") + "\n")
        except Exception:  # noqa: BLE001
            pass


def finish(res: DrillResult, home: Path, full: bool) -> int:
    """THE one exit path after a run (r1/r2/r3 kept finding a new crash that
    exited 1 = FAIL): render, record, return — any exception here is UNKNOWN,
    and a full run's record is attempted even then."""
    try:
        text = render(res)
    except Exception as e:  # noqa: BLE001
        res.checks.append(Check("setup", "-", UNKNOWN, f"render failed: {type(e).__name__}"))
        text = f"restore drill: UNKNOWN - could not render the result ({type(e).__name__})"
    # Record FIRST: nothing printed may stand between a run and its record.
    rc = exit_code(res.verdict)
    if full:
        # Recorded even when UNKNOWN: a crashed run must not leave the previous
        # PASS standing on every surface (r2).
        try:
            write_result(res, home)
        except Exception as e:  # noqa: BLE001
            text += f"\nrestore drill: UNKNOWN - result NOT recorded ({type(e).__name__}: {e})"
            rc = EXIT[UNKNOWN]
    else:
        text += "\n(partial run - not recorded as the monthly result)"
    say(text)
    return rc
