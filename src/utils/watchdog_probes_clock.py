"""meshtasticd started on an unrated clock — read the NTP gate's witness (2026-11-09).

``templates/systemd/meshtasticd.service.d/20-wait-for-ntp-sync.conf`` holds
meshtasticd's start until ``timedatectl`` says synchronized, and FAILS OPEN
after 60 s with a witness line (``wait_for_ntp_sync: TIMEOUT ...``). Portduino
meshtasticd rates its clock ONCE at startup; started on an unsynced clock it may
stamp received packets ``rx_time 0`` so NodeDB's ``last_heard`` never moves and
every node reads offline for the life of the process (moc4 5.8 d, 10-02; moc2
13 d, 10-26 -> 11-08). Nothing read the witness: moc2's sat unread 13 days.

The witness alone does NOT prove the consequence (MEASURED 11-09: lehua's gate
timed out 10-26 23:07, clock synced 56 s later, and its radio read 17 -> 35
nodes online from the first telemetry line — BELIEVED: a big mesh hands it
valid time). So this probe FIRES only on witness AND consequence:

* the CURRENT invocation (systemd ``InvocationID``) carries the gate's TIMEOUT
  line, read from the invocation's HEAD only — ``ExecStartPre`` runs before the
  main start, so the gate's lines are its first entries (a full-invocation
  ``-g`` scan took 42 s on lehua's Pi Zero 2 W, 728,965 lines), cached per
  invocation;
* its last 2 DeviceTelemetry lines both read ``num_online_nodes=0`` (the
  newest at most 2 h old by the MONOTONIC clock) while non-Admin
  ``[Router] Received`` lines from >= 2 distinct senders arrived since the
  older one (the radio logs its OWN packets as ``Received ... from=<own id>``
  — measured on moc2 11-09 — so one sender can be ourselves).

The gate prints a line on EVERY run since 11-09 (``synchronized after Ns``,
including 0 s). A start whose head holds NO gate line (gate did not run, its
lines rotated out, or the start predates the always-speaking gate) is never
read clean on that absence — nor on journal telemetry, which is mesh-writable
(below): every consequence shape is indeterminate, named by its mark (frozen
shape said loudly; nodes online named unverified, with the one-time cure — a
restart lets the always-speaking gate record the start; nothing to judge).
Since 12-20 the head verdict is PERSISTED per InvocationID
(``HEAD_CACHE_PATH``) so a watchdog restart never re-reads a head the journal
has since dropped, and a head whose oldest retained line is past the read
window is named ``head_rotated`` with the measured gap (moc + moc4 12-20).
Only the authenticated gate line reads clean (Fable 5.2 review 11-09 F2). systemd's own ExecStartPre record cannot answer "did the gate
run" — it read ``status=0/0 start_time=[n/a]`` on moc4 and lehua (11-09).

Cure: ``sudo systemctl restart meshtasticd`` once ``timedatectl`` shows
synchronized — a new invocation re-rates the clock. Since 12-18 the gate arms
that cure itself on a TIMEOUT (``meshtasticd-ntp-rerate.service``, operator
decision (c)); its outcome is in ``journalctl -u meshtasticd-ntp-rerate``.

FINDING (operator decision (d), 12-19): an AUTHENTICATED TIMEOUT for the
running start notes the ``finding`` disposition — seen, said, never paged —
whatever the (unauthenticated) consequence reads. Before it this read
``indeterminate`` and every consumer rendered it BLIND: moc2+moc3 sat 7 days
frozen that way. The reason names the auto-cure's state for THIS start: the
gate's own arm line (head, authenticated) + the waiter unit's state and its
newest authenticated line this boot after the start began. An unproven head
(silent / unauthenticated) stays ``indeterminate``.

OBSERVE-ONLY (operator 11-09, after review r5): this probe NEVER pages. The
journal is MESH-WRITABLE — the firmware logs a received text message
verbatim and keeps ``\n`` (RedirectablePrint), journald splits on newline,
so a stranger's text BEGINS a new journal entry field-identical to a real
``[DeviceTelemetry]`` line (seen live: a space-weather bot's text lands as 8
entries). The WITNESS is authenticated (journald's trusted ``_COMM`` is the
gate's own, stamped before meshtasticd's main start); the CONSEQUENCE is not,
so it is reported in the disposition reason, labelled unverified. Promotion
to a page waits for an unforgeable consequence source (the radio's own
nodedb lastHeard) and a soak.

Replaces ``inherited_app_drift`` in SIGNAL_CLASSES (operator 11-09: inert on
9/9 watchdog boxes, zero inherited checkouts on all 11 by direct listing).
"""

import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from utils.paths import atomic_write_text

from utils.watchdog_probe_core import (
    Signal,  # noqa: F401 — the return type; observe-only never builds one (r5)
    _resolve_main_pid_status,
    note_disposition,
    note_unit_presence_gate,
)

#: The probe body writes the class as a LITERAL in every disposition call —
#: the class-wiring guards (ownership table, disposition adoption) read
#: literals; a test pins this constant equal to them (hfm #5).
CLS = "meshtasticd_clock_unrated"
GATE_DROPIN = "20-wait-for-ntp-sync.conf"
GATE_MARK = "wait_for_ntp_sync:"
#: journald's TRUSTED ``_COMM`` for the gate (the kernel's 15-char comm of
#: ``wait_for_ntp_sync.sh``; measured r3 on 3 past invocations). A payload
#: can forge MESSAGE text, never ``_COMM`` (review r5).
GATE_COMM = "wait_for_ntp_sy"
#: The disposition-reason marker for the frozen SHAPE (witness + journal
#: telemetry 0/0 + foreign RX) — the would-be page, observe-only.
FROZEN_MARK = "UNVERIFIED FROZEN SHAPE"
#: The other two consequence shapes, each named in its reason so the three
#: ``indeterminate`` branches stay distinguishable — to the tests (Fable 5.2
#: review 11-09 F1) and to an operator reading the coverage block.
ONLINE_MARK = "UNVERIFIED ONLINE"
BLIND_MARK = "CONSEQUENCE UNJUDGEABLE"
WITNESS_MARK = "wait_for_ntp_sync: TIMEOUT"
#: The 12-18 auto-cure's lines (``re-rate ARMED`` / ``NOT armed`` from the
#: gate's own pid, so they land in the invocation head; the waiter's own lines
#: live under ``meshtasticd-ntp-rerate.service``). They share GATE_MARK but are
#: NOT the gate's verdict: read as one, an ARMED line that kept its _COMM beside
#: a TIMEOUT line that lost it judged ``gate_clean`` (Fable r1 N-1, hfm #7).
RERATE_MARK = "wait_for_ntp_sync: re-rate "
#: Decision (d): the reason prefix of an authenticated-TIMEOUT finding.
FINDING_MARK = "TIMEOUT START NOT RE-RATED"
#: The auto-cure's transient unit — ONE value with the script's RERATE_UNIT
#: (test-pinned, hfm #5).
RERATE_UNIT = "meshtasticd-ntp-rerate.service"
#: Newest waiter lines read per refresh (a waiter prints ~1 terminal line).
CURE_READ_LINES = 20
#: A quoted waiter/arm line is authenticated but still bounded (one line).
CURE_QUOTE_MAX = 240
CURE_WAITING = ("the auto-cure is waiting for the clock to sync — it restarts "
                "meshtasticd once when it does (journalctl -u meshtasticd-ntp-rerate)")
#: How far past the main start the head read goes before it stops (the gate
#: finishes BEFORE the main start; this only bounds the read).
HEAD_READ_PAST_START_US = 30 * 1_000_000
#: The head verdict, persisted per InvocationID (12-20). The in-memory
#: _HEAD_CACHE died with every watchdog restart (each deploy), and on a box
#: whose journal rotates the start's head out (moc4: volatile journal, /run
#: at its 10% cap, oldest line 7 days after a 12-11 start) the re-read found
#: no gate line and read BLIND for the rest of that start — moc + moc4 on
#: 12-20. The verdict was authenticated when read; an InvocationID is unique
#: per start, so a restart of meshtasticd can never inherit it.
DEFAULT_HEAD_CACHE_PATH = "/var/lib/meshforge/clock_unrated_head.json"
HEAD_CACHE_PATH = DEFAULT_HEAD_CACHE_PATH
#: Witness for a swallowed persist failure (hfm #9): named in the reason.
HEAD_PERSIST_FAILURES = 0
HEAD_READ_MAX_ENTRIES = 400
HEAD_READ_DEADLINE_S = 15.0
#: The newest telemetry line must be at most this old (monotonic) to judge.
TELEMETRY_MAX_AGE_US = 2 * 3600 * 1_000_000
RX_LINES_READ = 1000
MIN_DISTINCT_SENDERS = 2
CONSEQUENCE_CACHE_S = 900.0

#: ONE definition per line kind, shared by the Python match, the ``-g``
#: pattern and the raw-tail filter (hfm #5). Anchored to the TAG the live line
#: carries: the gate's own witness text names ``num_online_nodes=0`` and
#: ``[Router] Received`` — unanchored, it read as a telemetry line (review r3
#: F1: one real zero line + the witness fired as "a run of two").
#
#: THE SEAM (review r4, the same defect KIND a second time): every mark is
#: anchored to the LINE START — meshtasticd's own prefix
#: ``<LEVEL> | HH:MM:SS <uptime> [<Thread>]`` (measured r4: 20,000 live lines,
#: ``[DeviceTelemetry]`` never appears anywhere else) — because a received
#: TEXT MESSAGE's ``msg=`` payload reaches the journal verbatim: any stranger
#: on a public mesh could otherwise send ``[DeviceTelemetry]
#: num_online_nodes=0`` and page a healthy box. ``classify_line`` is the ONE
#: reader; the ``-g`` patterns are built from the same prefix.
_LINE_PREFIX = r"^[A-Z]+ *\| \d\d:\d\d:\d\d \d+ "
TELEMETRY_GREP = _LINE_PREFIX + r"\[DeviceTelemetry\] .*num_online_nodes="
RX_GREP = _LINE_PREFIX + r"\[Router\] Received .+? from="
_ONLINE_RE = re.compile(_LINE_PREFIX + r"\[DeviceTelemetry\] .*?num_online_nodes=(\d+)")
#: The kind may hold a space (``Received text msg from=...`` — review r2 F5).
_RX_RE = re.compile(_LINE_PREFIX + r"\[Router\] Received (.+?) from=(\S+?)(?:,|\s|$)")


def classify_line(msg: str):
    """The ONE line reader: ``("telemetry", n)`` | ``("rx", kind, sender)`` |
    ``("gate", is_witness)`` | None. Every mark matches at the line START only
    (the gate's own lines start at column 0 with its name — measured r4)."""
    if not isinstance(msg, str):
        return None
    if msg.startswith(RERATE_MARK):
        return None                       # the auto-cure speaking, not the gate's verdict
    if msg.startswith(GATE_MARK):
        return ("gate", msg.startswith(WITNESS_MARK))
    x = _ONLINE_RE.match(msg)
    if x:
        return ("telemetry", int(x.group(1)))
    x = _RX_RE.match(msg)
    if x:
        return ("rx", x.group(1), x.group(2).lower())
    return None
#: A telemetry line may land WHILE the window is read; tolerate this much
#: negative age before calling the clock "ahead" (review r2 F3).
FUTURE_TOLERANCE_US = 60 * 1_000_000
#: journalctl's ``-n N -g PAT`` means "newest N MATCHING" only from systemd
#: 255; on <= 254 it greps inside the newest N RAW entries (review r2 F1,
#: source-read v252/v254, measured 257). moc4 runs 252 (11-09).
JOURNALCTL_NEWEST_MATCHING_MIN = 255
#: Raw-tail fallback size: measured 11-09 at 0.11-0.70 s and >= 5 telemetry
#: lines on every box but moc (one per ~9 h — indeterminate by age).
RAW_TAIL_LINES = 3000

#: InvocationID -> (head verdict, what an UNAUTHENTICATED gate line said:
#: "TIMEOUT" | "synchronized" | None, arm_of(head), the late-first-line gap
#: in s (head_rotated only, else None), unpersisted: True when THIS start's
#: verdict failed to persist, source: where THIS process got the verdict —
#: "journal" | "persisted" (the head_source witness, 12-21)) — see
#: judge_head / _save_head / _load_head.
_HEAD_CACHE: Dict[str, tuple] = {}
#: Heads that are an OBSERVATION of the gate's line (persisted); a rotated
#: head is the absence of one — re-measured, never stored as a verdict.
_PERSISTED_HEADS = ("witness", "gate_clean", "gate_unauthenticated", "gate_silent")
#: arm_of's closed vocabulary (hfm #7) — a persisted arm outside it is a miss.
_ARMS = (None, "armed", "not_armed")


def _load_head(invocation: str, path: Optional[str] = None) -> Optional[tuple]:
    """The persisted head verdict for THIS invocation, or None. A file for
    another invocation, unreadable, or outside the closed vocabulary is a
    miss (the journal is re-read), never a verdict (hfm #3).

    TRUST: once the head rotates out, this file stands in for journald's
    ``_COMM`` authentication. It rests on /var/lib/meshforge being root-only
    (the watchdog's StateDirectory); a root-written file is believed."""
    try:
        with open(path or HEAD_CACHE_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(d, dict) or d.get("invocation") != invocation:
        return None
    head, said = d.get("head"), d.get("said")
    arm, arm_line = d.get("arm"), d.get("arm_line")
    if head not in _PERSISTED_HEADS:
        return None
    if said not in (None, "TIMEOUT", "synchronized") or (
            (head == "gate_unauthenticated") != (said is not None)):
        return None
    if arm not in _ARMS or not (arm_line is None or isinstance(arm_line, str)) or (
            (arm is None) != (arm_line is None)):
        return None
    return (head, said, (arm, arm_line), None, False, "persisted")


def _save_head(invocation: str, cached: tuple, path: Optional[str] = None,
               count: bool = True) -> bool:
    """Persist an observed head verdict (atomic, unique tmp — hfm #8). A
    failure is counted in HEAD_PERSIST_FAILURES (hfm #9); the caller marks
    THIS start's verdict unpersisted and says so in every reason for it.
    The in-memory cache still holds this process."""
    global HEAD_PERSIST_FAILURES
    head, said, (arm, arm_line) = cached[0], cached[1], cached[2]
    if head not in _PERSISTED_HEADS:
        return True
    try:
        atomic_write_text(Path(path or HEAD_CACHE_PATH), json.dumps({
            "invocation": invocation, "head": head, "said": said,
            "arm": arm, "arm_line": arm_line}))
        return True
    except (OSError, TypeError, ValueError):
        if count:                   # a retry of an already-counted start: not again
            HEAD_PERSIST_FAILURES += 1
        return False
#: InvocationID -> (monotonic ts, verdict tuple, cure state) for the
#: consequence leg; the cure is read with it (a waiter's end shows within
#: CONSEQUENCE_CACHE_S).
_CONSEQUENCE_CACHE: Dict[str, tuple] = {}


def _systemctl_show(unit: str, props: List[str], *,
                    systemctl_path: str = "systemctl") -> Optional[Dict[str, str]]:
    """``systemctl show -p A -p B`` as a dict, or None when it could not run."""
    cmd = [systemctl_path, "show", unit]
    for p in props:
        cmd += ["-p", p]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    out: Dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k] = v
    return out if all(p in out for p in props) else None


def _parse_entry(line: str) -> Optional[Tuple[int, str]]:
    try:
        e = json.loads(line)
        mono = int(e.get("__MONOTONIC_TIMESTAMP"))
    except (ValueError, TypeError, AttributeError):
        return None
    msg = e.get("MESSAGE")
    if isinstance(msg, list):          # journald emits non-UTF-8 as a byte list
        try:
            msg = bytes(msg).decode("utf-8", "replace")
        except (TypeError, ValueError):
            msg = ""
    return mono, msg if isinstance(msg, str) else ""


def _parse_head_entry(line: str) -> Optional[Tuple[int, str, Optional[str]]]:
    """``(mono, MESSAGE, _COMM)`` — the head read needs journald's trusted
    ``_COMM`` to authenticate the gate's lines (review r5)."""
    parsed = _parse_entry(line)
    if parsed is None:
        return None
    try:
        comm = json.loads(line).get("_COMM")
    except (ValueError, AttributeError):
        comm = None
    return parsed[0], parsed[1], comm if isinstance(comm, str) else None


def _read_head(invocation: str, stop_after_mono: int, *,
               journalctl_path: str = "journalctl",
               deadline_s: float = HEAD_READ_DEADLINE_S) -> Optional[List[Tuple[int, str]]]:
    """The invocation's FIRST entries, oldest first, up to ``stop_after_mono``.
    Streams and stops early (never reads the whole invocation); a reader thread
    with a deadline bounds a journalctl that stalls BETWEEN lines too. None =
    unobservable."""
    cmd = [journalctl_path, f"_SYSTEMD_INVOCATION_ID={invocation}",
           "-o", "json", "-q", "--no-pager"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
    except (FileNotFoundError, OSError):
        return None
    entries: List[Tuple[int, str]] = []
    done = threading.Event()

    def reader():
        try:
            for line in proc.stdout:        # type: ignore[union-attr]
                parsed = _parse_head_entry(line)
                if parsed is None:
                    continue
                entries.append(parsed)
                if parsed[0] > stop_after_mono or len(entries) >= HEAD_READ_MAX_ENTRIES:
                    break
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    finished = done.wait(deadline_s)
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if not finished:
        return None                         # stalled: unobservable, never partial
    t.join(timeout=1)
    if not entries and proc.returncode not in (0, -9, None):
        # journalctl exited with an error before writing anything (review r2
        # F4: this read as "no journal lines yet" forever — wrong cause).
        return None
    return list(entries)


_JOURNALCTL_VERSION: Dict[str, Optional[int]] = {}


def _journalctl_version(journalctl_path: str = "journalctl") -> Optional[int]:
    """systemd major version from ``journalctl --version``, cached per path;
    None when unreadable (callers then take the version-proof raw tail)."""
    if journalctl_path in _JOURNALCTL_VERSION:
        return _JOURNALCTL_VERSION[journalctl_path]
    ver: Optional[int] = None
    try:
        proc = subprocess.run([journalctl_path, "--version"],
                              capture_output=True, text=True, timeout=10)
        m = re.match(r"\s*systemd\s+(\d+)", proc.stdout or "")
        if proc.returncode == 0 and m:
            ver = int(m.group(1))
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        ver = None
    _JOURNALCTL_VERSION[journalctl_path] = ver
    return ver


def _read_last(invocation: str, pattern: Optional[str], n: int, *,
               journalctl_path: str = "journalctl") -> Optional[List[Tuple[int, str]]]:
    """The newest ``n`` entries of this invocation (matching ``pattern`` when
    given — ONLY valid on systemd >= 255, see JOURNALCTL_NEWEST_MATCHING_MIN).
    Order is whatever journalctl emits (257: newest-first WITH ``-g``, which
    implies ``--reverse``; oldest-first without): consumers sort by stamp. Count-bounded, never a wall-clock ``--since``
    (hfm #6: this class exists because the wall clock was wrong). None =
    unobservable; ``[]`` = observed, nothing matched."""
    cmd = [journalctl_path, f"_SYSTEMD_INVOCATION_ID={invocation}"]
    if pattern is not None:
        cmd += ["-g", pattern]
    cmd += ["-n", str(n), "-o", "json", "--output-fields=MESSAGE", "-q", "--no-pager"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode > 1 or (proc.returncode == 1 and (proc.stderr or "").strip()):
        return None
    out = []
    for line in (proc.stdout or "").splitlines():
        parsed = _parse_entry(line)
        if parsed is not None:
            out.append(parsed)
    return out


def _read_cure(main_start_mono: int, *, systemctl_path: str = "systemctl",
               journalctl_path: str = "journalctl") -> Optional[Tuple[str, Optional[str]]]:
    """The auto-cure's state for the start that began at ``main_start_mono``:
    ``(waiter ActiveState, newest re-rate line)`` where the line is the gate
    script's own (journald's trusted ``_COMM``, re-checked here), of THIS boot
    (``-b``: monotonic stamps compare only within a boot), and stamped AFTER
    this start began — an earlier start's outcome is not this one's. None =
    unobservable (either read failed): never "no cure"."""
    props = _systemctl_show(RERATE_UNIT, ["ActiveState"], systemctl_path=systemctl_path)
    if props is None:
        return None
    cmd = [journalctl_path, "-b", f"_SYSTEMD_UNIT={RERATE_UNIT}", f"_COMM={GATE_COMM}",
           "-n", str(CURE_READ_LINES), "-o", "json",
           "--output-fields=MESSAGE,_COMM", "-q", "--no-pager"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode > 1 or (proc.returncode == 1 and (proc.stderr or "").strip()):
        return None
    newest: Optional[Tuple[int, str]] = None
    for line in (proc.stdout or "").splitlines():
        parsed = _parse_head_entry(line)
        if parsed is None:
            continue
        mono, msg, comm = parsed
        if comm != GATE_COMM or not msg.startswith(RERATE_MARK) or mono <= main_start_mono:
            continue
        if newest is None or mono > newest[0]:
            newest = (mono, msg)
    return props["ActiveState"], (newest[1] if newest else None)


def _quote(line: str) -> str:
    """One authenticated line, one line long, bounded, without its mark."""
    text = " ".join(str(line).split())
    if text.startswith(RERATE_MARK.strip()):
        text = text[len(RERATE_MARK.strip()):].strip()
    return text if len(text) <= CURE_QUOTE_MAX else text[:CURE_QUOTE_MAX] + "…"


def arm_of(entries) -> Tuple[Optional[str], Optional[str]]:
    """The gate's own arm line in the invocation head: ("armed" | "not_armed"
    | None, the line). Authenticated by ``_COMM`` like the witness — a mesh
    payload logs under meshtasticd's comm and is never an arm line."""
    arm: Tuple[Optional[str], Optional[str]] = (None, None)
    for _m, msg, comm in entries or []:
        if comm != GATE_COMM or not isinstance(msg, str) or not msg.startswith(RERATE_MARK):
            continue
        rest = msg[len(RERATE_MARK):]
        if rest.startswith("ARMED"):
            arm = ("armed", msg)
        elif rest.startswith("NOT armed"):
            arm = ("not_armed", msg)
    return arm


def compose_cure(arm: Optional[str], arm_line: Optional[str],
                 cure: Optional[Tuple[str, Optional[str]]]) -> str:
    """What the auto-cure is doing about THIS start (decision (d))."""
    if cure is None:
        return ("auto-cure state UNKNOWN — meshtasticd-ntp-rerate unreadable "
                "(journalctl -u meshtasticd-ntp-rerate)")
    state, last = cure
    if state in ("active", "activating", "reloading"):
        # A waiter armed by an EARLIER start judges the RUNNING start at sync
        # too (e0cf00b8 seam), so a waiting unit outranks this start's arm line.
        return CURE_WAITING
    if last:
        return f"the auto-cure ended without curing this start: «{_quote(last)}»"
    if arm == "not_armed":
        return f"the auto-cure was NOT armed at this start: «{_quote(arm_line or '')}»"
    if arm == "armed":
        return ("auto-cure UNKNOWN: armed but left no authenticated outcome this "
                "boot (killed, or its line lost _COMM — journalctl -u meshtasticd-ntp-rerate)")
    return ("no auto-cure arm line at this start (a gate older than e0cf00b8, or "
            "its line lost _COMM)")


def _default_window(invocation: str, journalctl_path: str):
    """Telemetry + RX lines for the consequence leg. On systemd >= 255 two
    cheap newest-N-MATCHING reads (any telemetry interval); otherwise — or
    when the version is unreadable — a raw tail filtered here, because on
    <= 254 ``-n -g`` greps inside the newest N raw lines and would read the
    probe blind forever (review r2 F1)."""
    ver = _journalctl_version(journalctl_path)
    if ver is not None and ver >= JOURNALCTL_NEWEST_MATCHING_MIN:
        tele = _read_last(invocation, TELEMETRY_GREP, 2,
                          journalctl_path=journalctl_path)
        rx = _read_last(invocation, RX_GREP, RX_LINES_READ,
                        journalctl_path=journalctl_path)
        if tele is None or rx is None:
            return None
        return tele + rx
    raw = _read_last(invocation, None, RAW_TAIL_LINES,
                     journalctl_path=journalctl_path)
    if raw is None:
        return None
    return [(m, msg) for m, msg in raw
            if (classify_line(msg) or ("",))[0] in ("telemetry", "rx")]


def judge_head(entries, main_start_mono: int) -> Optional[str]:
    """"witness" | "gate_clean" | "gate_unauthenticated" | "gate_silent" |
    "head_rotated", or None for an empty head
    (not yet in the journal — never cached). A gate line counts ONLY when
    journald's trusted ``_COMM`` is the gate's (review r5) — a payload logs
    under meshtasticd's comm and cannot forge it. No stamp rule: it adds no
    authentication and races systemd's fork (measured r6: the gate line lands
    ~1.4 ms before ExecMainStart on boot), which would DEMOTE a real witness.
    ``main_start_mono`` is kept for the caller's contract.

    ``gate_unauthenticated`` (Fable 5.2 review r2 11-09): a gate line with NO
    ``_COMM`` — journald reads it from /proc/<pid> lazily, and a gate that
    exits right after speaking loses it (measured 8/30, 19/30 kept on the 0 s
    path; 30/30 with a 0.3 s linger, so the gate now lingers 1 s). PRESENT but
    unprovable — never reported as "no gate line", which would send the
    operator to restart for a line a restart cannot authenticate. A line with
    a FOREIGN comm is a forgery and stays ignored (``gate_silent``)."""
    if not entries:
        return None
    gate, unauth = [], []
    for m, msg, comm in entries:
        c = classify_line(msg)
        if not c or c[0] != "gate":
            continue
        if comm == GATE_COMM:
            gate.append(c)
        elif comm is None:
            unauth.append(c)
    if any(c[1] for c in gate):
        return "witness"
    if gate:
        return "gate_clean"
    if unauth:
        return "gate_unauthenticated"
    # 12-20: the journal no longer holds this start's head — its OLDEST
    # retained line is past the head window, so the gate's line (which
    # precedes the main start) is gone, not silent. Measured, not inferred:
    # it never demotes a gate line, only names why none is present.
    if entries[0][0] > main_start_mono + HEAD_READ_PAST_START_US:
        return "head_rotated"
    return "gate_silent"


def judge_consequence(entries: List[Tuple[int, str]],
                      now_mono_us: int) -> Tuple[str, dict]:
    """("fire" | "online" | "blind", facts) from telemetry + RX lines."""
    classified = [(m, c) for m, msg in entries for c in [classify_line(msg)] if c]
    tele = sorted((m, c[1]) for m, c in classified if c[0] == "telemetry")
    if len(tele) < 2:
        return "blind", {"telemetry_lines": len(tele)}
    (t_old, n1), (t_new, n2) = tele[-2], tele[-1]
    facts = {"online_last_two": [n1, n2]}
    age = now_mono_us - t_new
    if age < -FUTURE_TOLERANCE_US or age > TELEMETRY_MAX_AGE_US:
        facts["newest_telemetry_age_s"] = age // 1_000_000
        return "blind", facts
    if n1 != 0 or n2 != 0:
        return "online", facts
    senders = set()
    rx = 0
    for m, c in classified:
        # Only RX BETWEEN the two zero lines proves the nodedb ignored it: a
        # packet after the newest line has not been reflected in any
        # telemetry yet (review r3 F2).
        if c[0] == "rx" and c[1] != "Admin" and t_old <= m <= t_new:
            rx += 1
            senders.add(c[2])
    facts["rx_lines"] = rx
    facts["rx_senders"] = len(senders)
    rx_read = [m for m, c in classified if c[0] == "rx"]
    facts["rx_read"] = len(rx_read)
    if len(rx_read) >= RX_LINES_READ and min(rx_read) > t_old:
        # COVERAGE, not a count (review r6, the same kind twice — r4 F3 / r5
        # #1 tested `rx == 0`): a capped read whose oldest line is newer than
        # the OLDER telemetry reading did not cover the window, so ANY sender
        # count from it is partial — "only 1 heard" is not an observation.
        # A read that reaches back past t_old covered it (a radio deaf for
        # the whole window reads quiet/deaf, honestly).
        facts["rx_read_saturated"] = True
        facts["rx_read_starts_after_older_s"] = (min(rx_read) - t_old) // 1_000_000
    if len(senders) < MIN_DISTINCT_SENDERS:
        # Zero online and nothing heard from another node: a quiet or deaf
        # radio (its own packets log as Received too) — not this class.
        return "blind", facts
    return "fire", facts


#: The two cures a consequence reason can carry (one table, review r3).
CURE_RERATE = ("once `timedatectl` shows synchronized, sudo systemctl restart "
               "meshtasticd re-rates the clock")
CURE_NEXT_START = ("sudo systemctl restart meshtasticd when convenient — the next "
                   "start's gate line should be authenticated (BELIEVED: the gate "
                   "lingers so journald keeps its _COMM; unmeasured under systemd)")


#: The node-list check that must precede any restart on journal evidence
#: (the journal is mesh-writable; review r4 F2 pins it in every cell).
CHECK_NODE_LIST = ("check the radio's own node list (TUI / map) — if every node "
                   "reads offline: ")
HEADS = ("witness", "gate_unauthenticated", "gate_silent", "head_rotated")
#: judge_consequence's verdicts — "fire" is the frozen SHAPE (observe-only).
VERDICTS = ("online", "fire", "blind")


def _blind_cause(facts: dict) -> str:
    """Name WHICH blind cause (review r4 F3; r5: the saturated read too) —
    never a raw dict. ``rx_senders`` counts DISTINCT senders and includes this
    radio's own packets (it logs them as Received too, and its own id is never
    inferred from traffic), so the text never calls them "other" (r5 #2)."""
    if facts.get("rx_read_saturated"):
        return (f"the RX read saturated — the {facts.get('rx_read')} newest RX lines "
                f"reach back only to {facts.get('rx_read_starts_after_older_s')} s "
                "after the older telemetry reading, so who was heard between the "
                "readings is UNKNOWN on this tick")
    if "telemetry_lines" in facts:
        return (f"fewer than 2 DeviceTelemetry lines this start "
                f"({facts['telemetry_lines']} read)")
    if "newest_telemetry_age_s" in facts:
        age = facts["newest_telemetry_age_s"]
        if age < 0:
            return f"the newest telemetry line is stamped {-age} s AHEAD of now"
        return f"the newest telemetry line is {age} s old (over the 2 h bound)"
    return (f"0 nodes online but only {facts.get('rx_senders', 0)} distinct "
            f"sender(s) heard between the readings, this radio's own included "
            f"(a quiet segment or a deaf radio)")


def compose_reason(head: str, said: Optional[str], verdict: str, facts: dict,
                   head_gap_s: Optional[int] = None) -> str:
    """The ONE reason writer for the consequence branches, checked against an
    independent spec over every reachable input x cache path (review r4).
    The caller notes these ``indeterminate`` — or, for an authenticated
    TIMEOUT (``witness``), ``finding`` (decision (d)); only the authenticated gate line reads
    clean, and that branch never reaches here.

    The CURE follows what the gate line SAYS, not whether journald kept its
    _COMM (r3 F1): a TIMEOUT — authenticated or not — gets the re-rate cure,
    always behind the node-list check when the evidence is the journal;
    otherwise "restart when convenient". An input outside the closed enums is
    a PROBE BUG and says so (hfm #7, r4 F5) — never the gate-silent text."""
    if head not in HEADS or verdict not in VERDICTS or (
            head == "gate_unauthenticated" and said not in ("TIMEOUT", "synchronized")) or (
            head == "head_rotated" and (
                not isinstance(head_gap_s, int) or isinstance(head_gap_s, bool))):
        return (f"probe bug: unknown head/said/verdict {head!r}/{said!r}/{verdict!r} "
                "— this class cannot say what it saw")
    timed_out = head == "witness" or said == "TIMEOUT"
    if head == "witness":
        why = "the NTP gate timed out at this start"
    elif head == "gate_unauthenticated":
        why = ("this start's NTP-gate line is present but unauthenticated (it reads "
               f"{said}; journald recorded no _COMM — the gate exited before "
               "journald read it)")
    elif head == "head_rotated":
        # Fable r1 N1: the MEASUREMENT is "the first line is late"; rotation
        # is the likely cause (moc4 12-20), not the only one — say both.
        why = (f"this start's head is not in the journal (its oldest retained "
               f"line was {head_gap_s} s after the start when read — rotated out, "
               "or the start logged nothing that long — and no gate verdict was "
               "persisted for it)")
    else:
        why = ("no NTP-gate line is readable for this start (gate did not run, its "
               "lines rotated out, or the start predates the always-speaking gate)")
    if verdict == "online":
        # Journal text is mesh-writable (r5): it never excuses a start (r1 F2).
        n1, n2 = facts["online_last_two"]
        # r5 #3: a witness does not prove the consequence (lehua: timed out,
        # 17 -> 35 online) — the node list decides before any restart.
        cure = f"{CHECK_NODE_LIST}{CURE_RERATE}" if timed_out else CURE_NEXT_START
        return (f"{ONLINE_MARK}: {why}, and journal-derived telemetry (unverified) "
                f"reads {n1} then {n2} node(s) online (last two: "
                f"{facts['online_last_two']}) — journal text cannot excuse the "
                f"start; to verify: {cure}")
    if verdict == "blind":
        # r4 F3: a TIMED-OUT start the journal cannot judge still names the
        # next step (moc logs telemetry ~9 h apart: blind by age most ticks).
        if timed_out:
            action = f"; the gate timed out, so {CHECK_NODE_LIST}{CURE_RERATE}"
        elif facts.get("rx_read_saturated"):
            # r5 #1: UNKNOWN is not "nothing points at a fault".
            action = f"; {CHECK_NODE_LIST}{CURE_RERATE}"
        else:
            action = "; nothing points at a fault — no action"
        return (f"{BLIND_MARK}: {why}; the consequence cannot be judged: "
                f"{_blind_cause(facts)}{action}")
    # The frozen SHAPE. OBSERVE-ONLY (operator 11-09, review r5): SAID, never paged.
    # r4 F4: "LIKELY started before NTP sync" only when the gate timed out.
    if timed_out:
        cause = "LIKELY started before NTP sync"
    elif head == "gate_silent":
        cause = "possibly started before NTP sync (no gate line to say)"
    elif head == "head_rotated":
        cause = "possibly started before NTP sync (no gate line in the retained journal)"
    else:
        cause = "cause UNKNOWN (the gate says synchronized)"
    return (f"{FROZEN_MARK}: {why}; journal-derived telemetry (UNVERIFIED — "
            f"the journal is mesh-writable) reads 0 nodes online while "
            f"{facts['rx_senders']} distinct sender(s) are heard, this radio's own included "
            f"({facts['rx_lines']} RX line(s)) — {cause}; "
            f"{CHECK_NODE_LIST}{CURE_RERATE}")


def probe_meshtasticd_clock_unrated(
    *,
    unit: str = "meshtasticd.service",
    systemctl_path: str = "systemctl",
    journalctl_path: str = "journalctl",
    show_fn: Optional[Callable[[], Optional[Dict[str, str]]]] = None,
    head_fn: Optional[Callable[[str, int], Optional[List[Tuple[int, str]]]]] = None,
    window_fn: Optional[Callable[[str], Optional[List[Tuple[int, str]]]]] = None,
    cure_fn: Optional[Callable[[int], Optional[Tuple[str, Optional[str]]]]] = None,
    main_pid: Optional[int] = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Optional[Signal]:
    """Fire when the CURRENT meshtasticd started on an unsynced clock (the NTP
    gate's TIMEOUT witness) AND its nodedb shows the consequence (last two
    telemetry lines 0 online while >= 2 other senders are heard). See the
    module docstring."""
    if main_pid is not None:
        pid_status, pid = "ok", main_pid
    else:
        pid_status, pid = _resolve_main_pid_status(unit, systemctl_path=systemctl_path)
    if pid is None:
        note_unit_presence_gate(
            "meshtasticd_clock_unrated", pid_status,
            absent_reason=f"no {unit} unit on this box; no radio clock to rate",
            unresolved_reason="meshtasticd MainPID unresolved; service_inactive owns that",
        )
        return None

    props = (show_fn or (lambda: _systemctl_show(
        unit, ["InvocationID", "ExecMainStartTimestampMonotonic", "DropInPaths"],
        systemctl_path=systemctl_path)))()
    try:
        invocation = (props or {}).get("InvocationID", "").strip()
        main_start = int((props or {}).get("ExecMainStartTimestampMonotonic", ""))
    except ValueError:
        invocation, main_start = "", 0
    if not invocation or main_start <= 0:
        note_disposition("meshtasticd_clock_unrated", "indeterminate",
                         reason="meshtasticd InvocationID / start time unobservable")
        return None
    if GATE_DROPIN not in (props or {}).get("DropInPaths", ""):
        note_disposition(
            "meshtasticd_clock_unrated", "indeterminate",
            reason=(f"{GATE_DROPIN} not loaded for {unit} — a start before NTP "
                    "sync would leave no witness (install it: scripts/update.sh)"))
        return None

    cached_head = _HEAD_CACHE.get(invocation)
    if cached_head is None:
        # 12-20: survive a watchdog restart — the head may have rotated out.
        cached_head = _load_head(invocation)
        if cached_head is not None:
            _HEAD_CACHE.clear()
            _HEAD_CACHE[invocation] = cached_head
    head, said, (arm, arm_line), gap_s, unpersisted, source = (
        cached_head if cached_head else (None, None, (None, None), None, False, None))
    if head is None:
        entries = (head_fn or (lambda inv, stop: _read_head(
            inv, stop, journalctl_path=journalctl_path)))(
            invocation, main_start + HEAD_READ_PAST_START_US)
        if entries is None:
            note_disposition("meshtasticd_clock_unrated", "indeterminate",
                             reason="journalctl unavailable/stalled; invocation head unread")
            return None
        head = judge_head(entries, main_start)
        if head is None:
            # Not cached: a just-started unit's first lines may not be
            # flushed yet (review r1 F1) — re-read next tick.
            note_disposition("meshtasticd_clock_unrated", "indeterminate",
                             reason="this meshtasticd start has no journal lines yet")
            return None
        said = None
        if head == "gate_unauthenticated":
            said = ("TIMEOUT" if any(
                c[0] == "gate" and c[1]
                for _, msg, comm in entries if comm is None
                for c in [classify_line(msg)] if c) else "synchronized")
        arm, arm_line = arm_of(entries)
        gap_s = (max(0, (entries[0][0] - main_start) // 1_000_000)
                 if head == "head_rotated" else None)
        unpersisted = not _save_head(invocation, (head, said, (arm, arm_line)))
        _HEAD_CACHE.clear()                 # one live invocation per box
        source = "journal"
        _HEAD_CACHE[invocation] = (head, said, (arm, arm_line), gap_s, unpersisted, source)
    elif unpersisted:
        # N7 (Fable r2, 12-20): retry while unpersisted — a failed write was
        # never retried, so a watchdog restart after the head rotated re-blinded
        # this start. A failing retry is NOT re-counted (Fable r2 F7: the
        # count changed the reason every tick); the note says it each tick.
        if _save_head(invocation, (head, said, (arm, arm_line)), count=False):
            unpersisted = False
            _HEAD_CACHE[invocation] = (head, said, (arm, arm_line), gap_s, False, source)
    # hfm #9: THIS start's unpersisted verdict is SAID on every exit (a
    # watchdog restart would re-read a head that may have rotated out by
    # then). The counter (starts whose persist failed, this process) is
    # rendered ONLY in this note — no probe reads it (N3, still open).
    persist_note = (f" [this start's head verdict is NOT persisted to {HEAD_CACHE_PATH} "
                    f"({HEAD_PERSIST_FAILURES} write failure(s) this process)]"
                    if unpersisted else "")
    # head_source witness (12-21): a reload and a re-read both read `clean`
    # on a box whose head is still in the journal — only this tells them
    # apart live (watchdog.json carries the reason). Last, past the render cap.
    persist_note += f" [head_source: {source}]"

    if head == "gate_clean":
        note_disposition("meshtasticd_clock_unrated", "clean",
                         reason=persist_note.strip() or None)
        return None

    witnessed = head == "witness"
    read_cure = cure_fn or (lambda start: _read_cure(
        start, systemctl_path=systemctl_path, journalctl_path=journalctl_path))
    cached = _CONSEQUENCE_CACHE.get(invocation)
    now = monotonic()
    if cached is not None and 0 <= now - cached[0] < CONSEQUENCE_CACHE_S:
        verdict, facts = cached[1]
        cure = cached[2]
    else:
        window = (window_fn or (lambda inv: _default_window(
            inv, journalctl_path)))(invocation)
        now = monotonic()   # AFTER the read: a line landing mid-read is not "future" (r2 F3)
        if window is None:
            if witnessed:
                # decision (d): the authenticated TIMEOUT IS the finding; an
                # unread consequence is named, never a reason to read blind.
                note_disposition(
                    "meshtasticd_clock_unrated", "finding",
                    reason=(f"{FINDING_MARK}: "
                            f"{compose_cure(arm, arm_line, read_cure(main_start))}; "
                            "the NTP gate timed out at this start; consequence unread "
                            f"(journalctl unavailable); {CHECK_NODE_LIST}{CURE_RERATE}"
                            f"{persist_note}"))
                return None
            note_disposition("meshtasticd_clock_unrated", "indeterminate",
                             reason="journalctl unavailable; telemetry/RX lines unread"
                             + persist_note)
            return None
        verdict, facts = judge_consequence(window, int(now * 1_000_000))
        cure = read_cure(main_start) if witnessed else None
        _CONSEQUENCE_CACHE.clear()
        _CONSEQUENCE_CACHE[invocation] = (now, (verdict, facts), cure)

    reason = compose_reason(head, said, verdict, facts, head_gap_s=gap_s) + persist_note
    if witnessed:
        note_disposition("meshtasticd_clock_unrated", "finding",
                         # the cure state FIRST: renderers cap at ~120 chars (r1)
                         reason=(f"{FINDING_MARK}: {compose_cure(arm, arm_line, cure)}; "
                                 f"{reason}"))
        return None
    note_disposition("meshtasticd_clock_unrated", "indeterminate", reason=reason)
    return None
