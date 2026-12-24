#!/usr/bin/env python3
"""journal_pull.py — pull ONE box's journal over ssh into a local journal file.

SSH-pull slice (operator 12-08: journal history sink = pro, transport = SSH
PULL from pro, no new listener; journals on the boxes live in RAM since
f8b6ac0b, so this is where their history survives a reboot).

Runs on the CENTER (pro) as the user unit ``meshforge-journal-pull@<box>``:

    ssh -F <cfg> jp-<box> [--after-cursor=C]      (the box's forced command:
          │                                        journal_export_readonly.sh)
          ▼  journal export stream
    THIS relay — tags each entry with the box's own cursor, drops what our
          │       file already holds, measures continuity per journal
          ▼
    systemd-journal-remote -o <data>/<box>/<box>.journal -

THE FILE IS THE ONE SOURCE OF RESUME TRUTH (Fable r3 seam). Every relayed
entry carries ``MESHFORGE_SRC_CURSOR=<the box's __CURSOR>`` and
``MESHFORGE_SRC_JOURNAL=<its journal id>``. A box cursor is unique per entry
and encodes the journal id (``s=``) and seqnum (``i=``) on every systemd, 252
included. systemd-journal-remote keeps both fields (measured on pro 12-09)
while it renumbers __SEQNUM and drops __CURSOR. Identity has ONE source per
side: in the box's stream, its __CURSOR (only journald/journalctl produce
`_`-fields); in our file, our TAG. A box entry that arrives carrying a field
named like one of ours keeps that data renamed ``…_FORGED`` and is counted
(`forged_tags`) — never trusted (Fable r4).

SCOPE: RAM-journal boxes (the product default since f8b6ac0b, only where
/run >= 640 MiB since slice B 2026-12-10 -- update.sh JD_RAM_MIN_RUN_MIB; the installer
REFUSES a box whose live journal file is under /var/log/journal — Fable r8:
a disk journal restored from an older image keeps its id, answers our
resume with silence, and its new entries would be deduped as held).

RESUME BY THE BOX'S EXACT CURSOR (operator 12-09; Fable r3-r5 found three
realtime-bound holes in a row — `journalctl --since` SEEKS, it does not
filter, so a clock step duplicated or skipped entries):

  * request = ``--after-cursor=<the box cursor of our newest entry's direct
    predecessor>`` (measured 12-09, systemd 257: resumes at seqnum + 1 of
    that journal, same-µs neighbours included, and re-sends the next entry
    with an IDENTICAL cursor, 4/4) — so the box must re-send OUR newest entry
    and the JOIN IS VERIFIED: identical → `verified`; same journal id + seqnum
    with another cursor → ``journal_diverged`` (a journal restored from an
    image keeps its id and reuses seqnums — Fable r7 #1); not re-sent (vacuumed;
    or no direct predecessor held, then we ask after the newest itself) →
    `unverified`, said in status. An empty file asks for ``""`` — the box's
    CURRENT BOOT (the forced command passes --boot=0 on every systemd; a RAM
    box holds nothing older);
  * dedupe = per box journal, ``seqnum <= the highest we hold`` is dropped.
    We append each journal in seqnum order, so that top is the last entry of
    that journal in each of our files (``journalctl --file=F -n 1
    MESHFORGE_SRC_JOURNAL=<id>`` per file, max over files — no clock read);
  * REWIND, at most once per connection pair: when the box no longer holds
    the cursor's journal (a RAM journal after reboot), journalctl falls back
    to comparing REALTIME (measured 12-09: a cursor of an unknown journal
    resumed ~1 s after its t=) — so a box rebooted with its clock behind
    skips its early entries, or sends nothing at all. Either sign —
      - the first new entry is NOT in the cursor's journal, and is not
        seqnum 1 of a journal we have never seen, or
      - no entry within STALL_S of connecting (our own ssh login always
        writes the box's journal, so silence means the seek landed past
        the box's clock) —
    makes the relay drop that stream and ask once more with ``""`` (the
    current boot), deduped by the per-journal top.
  * a join in the cursor's journal under ANOTHER boot id means the journal id
    survived a reboot — a DISK journal, outside the scope: said in status
    (``disk_journal_seen``), never silently trusted (Fable r9 #3: a box can
    be flipped back to disk after install).

Continuity is measured on every relayed entry:

  contiguous     known journal, seqnum == top + 1 (recorded once, at the join)
  gap            known journal, seqnum  > top + 1 → (seqnum - top - 1) lost
                 (e.g. the box's RAM journal vacuumed them while we were away)
  journal_restarted      the JOIN lands in a journal we never held, at
                 seqnum 1: the box restarted its journal (reboot); the OLD
                 journal's tail after our last entry is UNKNOWN — said,
                 never assumed empty
  journal_restarted_gap  … at seqnum > 1 (after a rewind: honestly missed)
  journal_diverged   the box re-sent our newest entry's journal id + seqnum
                 with ANOTHER entry: its journal was replaced under the same
                 id; what the seqnum dedupe took as held since then: UNKNOWN
  new_journal(_gap)  an unknown journal met MID-stream; _gap = its start
                 was missed
  initial        our file is empty: the first pull takes the whole journal
  unidentified   an entry with no parseable cursor: relayed, can never be
                 deduped (counted)

MESSAGE TEXT IS REMOVED (operator 2026-12-23): every entry goes through
``utils.journal_redact`` on its way to our file; ids, times and sizes stay.
What it knows as message text, and its limits, are in that module's doc.
Entries stored before that keep what they had.

A hard kill, a half-written tail, a lagging journal-remote: whatever did not
land in the file is simply asked for again — nothing is "committed" by us.
state.json is DISPLAY only (status, totals, recent breaks). One relay per box
at a time (flock on <data>/<box>/relay.lock; hfm #8).

Exit: 0 never (the unit restarts us) · 1 the stream ended or broke · 2 usage.
"""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "src"))

from utils.journal_redact import Redactor  # noqa: E402
from utils.paths import get_real_user_home  # noqa: E402

JOURNAL_REMOTE = "/usr/lib/systemd/systemd-journal-remote"
#: no entry this long after a cursor-resumed connect → the seek landed past
#: the box's clock (our own ssh login writes its journal): rewind once
STALL_S = 60.0
STATE_EVERY_S = 5.0
GAPS_KEPT = 20
EVENTS_KEPT = 200
#: the field every relayed entry carries: the box's own __CURSOR
TAG = b"MESHFORGE_SRC_CURSOR"
#: … and its journal id alone, so `journalctl MESHFORGE_SRC_JOURNAL=<id>`
#: finds one box journal in our file through the field index
TAG_J = b"MESHFORGE_SRC_JOURNAL"
#: a box entry that ARRIVES carrying one of our names (any process can log any
#: non-underscore field) keeps its data under the _FORGED name — never trusted
_FORGE = {TAG: TAG + b"_FORGED", TAG_J: TAG_J + b"_FORGED"}
TAG_FORGED = _FORGE[TAG]
#: an ssh host alias — never a word ssh could read as an option
BOX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: one export field name (journal-def.h: [A-Z0-9_], may start with _ / __)
_NAME_RE = re.compile(rb"^[A-Z0-9_]{1,64}$")
#: sd_journal cursor: s=<seqnum id>;i=<seqnum>;b=<boot>;m=<mono>;t=<rt>;x=<hash>
#: ONE pattern with the box's forced command (journal_export_readonly.sh
#: CURSOR_RE) — test-pinned equal; edit both or neither
CURSOR_PATTERN = ("s=[0-9a-f]{32};i=[0-9a-f]{1,16};b=[0-9a-f]{32};"
                  "m=[0-9a-f]{1,16};t=[0-9a-f]{1,16};x=[0-9a-f]{1,16}")
_CURSOR_RE = re.compile(CURSOR_PATTERN.encode())
_SID_RE = re.compile(rb"^[0-9a-f]{32}$")
_MAX_ENTRY = 64 * 1024 * 1024   # journald's own DATA_SIZE_MAX is 64 MiB
#: a realtime in µs past 2286 is not a clock — and would overflow a float
_MAX_US = 10 ** 19
_WANT = (b"__CURSOR", b"__REALTIME_TIMESTAMP", TAG)


class StreamError(ValueError):
    """The export stream is not export format — stop, never relay a guess."""


@dataclass
class Entry:
    raw: bytes
    fields: Dict[bytes, bytes]
    #: True = read from the BOX's stream (identity = its __CURSOR, which only
    #: journald/journalctl produce — client fields starting with `_` are
    #: dropped by journald); False = read back from OUR file (identity = our
    #: TAG; journal-remote drops __CURSOR). Never the other source (Fable r4:
    #: a logged MESHFORGE_SRC_CURSOR poisoned the dedupe and the gap count)
    from_box: bool = True
    forged: bool = False

    @property
    def realtime(self) -> Optional[int]:
        v = self.fields.get(b"__REALTIME_TIMESTAMP")
        if v is None or not v.isdigit() or len(v) > 19 or int(v) >= _MAX_US:
            return None
        return int(v)

    @property
    def cursor(self) -> Optional[bytes]:
        """The box's cursor: from the stream's __CURSOR, or from our TAG when
        read back from our own file. None when absent or malformed."""
        v = self.fields.get(b"__CURSOR" if self.from_box else TAG)
        return v if v is not None and _CURSOR_RE.fullmatch(v) else None

    def ident(self) -> Optional[Tuple[str, int]]:
        """(journal id, seqnum) from the cursor."""
        c = self.cursor
        if c is None:
            return None
        s_, i_ = c.split(b";", 2)[:2]
        return s_[2:].decode("ascii"), int(i_[2:], 16)

    def tagged(self) -> bytes:
        """The entry's exact bytes plus our two fields (before its blank line)."""
        c = self.cursor
        return (self.raw[:-1] + TAG + b"=" + c + b"\n"
                + TAG_J + b"=" + c[2:34] + b"\n\n")


def read_entries(stream: BinaryIO, from_box: bool = True) -> Iterator[Entry]:
    """Parse the journal export format (systemd JOURNAL_EXPORT_FORMATS):
    ``NAME=value\\n`` or ``NAME\\n<u64 LE size><bytes>\\n``; an empty line ends
    an entry. Yields each entry's exact bytes (relayed unchanged) plus the
    identity fields. A malformed stream raises StreamError; a stream that
    ends mid-entry yields nothing for that entry (never half an entry).
    ``from_box``: a field named like one of ours is the box's own data —
    renamed …_FORGED in the relayed bytes, never read as identity."""
    raw: List[bytes] = []
    fields: Dict[bytes, bytes] = {}
    size = 0
    forged = False
    while True:
        line = stream.readline(_MAX_ENTRY)
        if not line:
            return                       # EOF: a partial entry is dropped
        if not line.endswith(b"\n"):
            if len(line) < _MAX_ENTRY:
                return                   # EOF inside a line: partial entry dropped
            raise StreamError("field line over the size cap")
        if line == b"\n":
            if raw:
                raw.append(line)
                yield Entry(b"".join(raw), fields, from_box, forged)
            raw, fields, size, forged = [], {}, 0, False
            continue
        body = line[:-1]
        if b"=" in body:
            name, _, value = body.partition(b"=")
            if not _NAME_RE.match(name):
                raise StreamError(f"bad field name {name[:40]!r}")
            if from_box and name in _FORGE:
                name, forged = _FORGE[name], True
                line = name + b"=" + value + b"\n"
            raw.append(line)
            if name in _WANT:
                fields[name] = value
        else:
            if not _NAME_RE.match(body):
                raise StreamError(f"bad binary field name {body[:40]!r}")
            n_b = stream.read(8)
            if len(n_b) < 8:
                return
            n = int.from_bytes(n_b, "little")
            if n > _MAX_ENTRY:
                raise StreamError(f"binary field {body[:40]!r} claims {n} bytes")
            data = stream.read(n)
            nl = stream.read(1)
            if len(data) < n or not nl:
                return
            if nl != b"\n":
                raise StreamError(f"binary field {body[:40]!r} not newline-terminated")
            if from_box and body in _FORGE:
                body, forged = _FORGE[body], True
                line = body + b"\n"
            raw += [line, n_b, data, nl]
            if body in _WANT:
                fields[body] = data
            size += 9 + n
        size += len(line)
        if size > _MAX_ENTRY:
            raise StreamError("entry over the size cap")


# ── what our file holds (read back, never remembered) ────────────────────

class HeldUnreadable(Exception):
    """Our file cannot be read — never read as 'holds nothing' (hfm #1)."""


@dataclass
class Held:
    """The resume point OUR file gives: the box cursor of its newest entry,
    and of the one before it when that is its direct predecessor (same
    journal, seqnum - 1) — then we ask AFTER the predecessor, so the box must
    re-send our newest entry and the join is VERIFIED byte-for-cursor
    (Fable r7 #1: a journal restored from an image keeps its id and reuses
    seqnums; an unverified seqnum dedupe dropped its new entries as held)."""
    cursor: Optional[bytes]              # None = the file holds no entry
    prev: Optional[bytes] = None

    @classmethod
    def empty(cls) -> "Held":
        return cls(None)

    @property
    def seqnum(self) -> Optional[int]:
        return int(self.cursor.split(b";")[1][2:], 16) if self.cursor else None

    @property
    def journal(self) -> Optional[str]:
        return self.cursor[2:34].decode("ascii") if self.cursor else None


def request_for_cursor(cursor: Optional[bytes]) -> str:
    """What we ask the box's forced command for (its whole vocabulary)."""
    if cursor is None:
        return ""
    if not _CURSOR_RE.fullmatch(cursor):
        raise ValueError("not a journal cursor")
    return "--after-cursor=" + cursor.decode("ascii")


def request_for(held: Held) -> str:
    return request_for_cursor(held.prev or held.cursor)


#: what `journalctl -D` reads: live files AND the `*.journal~` that
#: journal-remote leaves after an unclean stop (journal_file_open_reliably
#: renames an online/corrupt file and starts fresh). BOTH readers of our files
#: take their set from _journal_files — one set, never two (Fable r6 #1: the
#: resume read saw a `~` file the top read did not → a false 299,160 loss)
JOURNAL_SUFFIXES = (".journal", ".journal~")


def _journal_files(d: str) -> List[str]:
    """Our files — the ONE file set; a 0-byte one is damaged (journal-remote
    writes its header first) — never 'empty'."""
    out = []
    for n in sorted(os.listdir(d)):
        if not n.endswith(JOURNAL_SUFFIXES):
            continue
        f = os.path.join(d, n)
        if not os.path.isfile(f):
            continue                     # -D skips a directory; so do we (Fable r7 #4)
        try:
            if os.path.getsize(f) == 0:
                raise HeldUnreadable(f"{n} is 0 bytes — damaged; move it aside by hand")
        except OSError as e:
            raise HeldUnreadable(f"cannot stat {n}: {e}") from None
        out.append(f)
    return out


def _journalctl(where: List[str], extra: List[str], run) -> bytes:
    """stdout, or HeldUnreadable. ANY stderr is a problem: journalctl exits 0
    with empty stdout on a corrupt file ("…ignoring file") — read as empty,
    that silently dropped every held entry (Fable r4)."""
    argv = ["journalctl", *where, "-o", "export", "--no-pager",
            "--output-fields=" + TAG.decode()] + extra
    try:
        p = run(argv, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HeldUnreadable(f"journalctl failed: {type(e).__name__}") from None
    if p.returncode != 0:
        raise HeldUnreadable(f"journalctl rc {p.returncode}: {p.stderr[-200:]!r}")
    if (p.stderr or b"").strip():
        raise HeldUnreadable(f"journalctl warned ({p.stderr.strip()[-200:]!r}) — a "
                             "damaged file? move it aside by hand to resume")
    return p.stdout


def _tail(out: bytes, what: str) -> List[Entry]:
    """The entries that carry our box cursor, in order. Untagged ones are
    entries relayed without a cursor (counted `unidentified`) — skipped, never
    a wedge (Fable r7 #5); ONLY untagged ones = not our file."""
    if not out.strip():
        return []
    try:
        es = list(read_entries(io.BytesIO(out), from_box=False))
    except StreamError as e:
        raise HeldUnreadable(f"{what}: not export format: {e}") from None
    ok = [e for e in es if e.ident() is not None]
    if es and not ok:
        raise HeldUnreadable(f"{what}: no entry carries a box cursor — not ours?")
    return ok


#: how far back read_held looks for tagged entries past untagged ones
TAIL_N = 64


def read_held(d: str, run=subprocess.run) -> Tuple[Optional[Held], Optional[str]]:
    """(Held, None), or (None, reason). Files with ZERO entries (journal-remote
    creates its file before the first one) are empty, not unreadable (Fable
    r2). Which entry is 'newest' is journalctl's merge order — it only picks
    WHERE to resume; the per-journal top (journal_top) decides what is
    already held, so a wrong pick re-reads, never re-sends or skips."""
    try:
        files = _journal_files(d)
        if not files:
            return Held.empty(), None
        es = _tail(_journalctl(["--file=" + f for f in files], ["-n", str(TAIL_N)], run),
                   "our newest entries")
    except (HeldUnreadable, OSError) as x:
        return None, str(x)
    if not es:
        return Held(None), None
    last = es[-1]
    prev = None
    if len(es) > 1:
        (s1, n1), (s0, n0) = last.ident(), es[-2].ident()
        if s0 == s1 and n0 == n1 - 1:
            prev = es[-2].cursor
    return Held(last.cursor, prev), None


def _inodes(files: List[str]) -> Dict[str, Optional[int]]:
    out: Dict[str, Optional[int]] = {}
    for f in files:
        try:
            out[f] = os.stat(f).st_ino
        except OSError:
            out[f] = None
    return out


def journal_top(d: str, sid: str, run=subprocess.run, tries: int = 3) -> Optional[int]:
    """The highest seqnum of box journal ``sid`` our files hold (None = none),
    or HeldUnreadable. Per FILE, the last entry matching our journal field is
    its highest (we append each journal in seqnum order; a file's own order
    is append order) — the max over files never reads a clock.

    journal-remote renames files while we read (rotation; `…journal~` after
    an unclean stop) and reuses `<box>.journal` (Fable r7 #3): the listing's
    inodes are re-checked AFTER the reads, and a moved file re-lists — a
    read of the wrong file under the right name is never kept."""
    if not _SID_RE.match(sid.encode()):
        raise HeldUnreadable(f"{sid!r} is not a journal id")
    for _ in range(tries):
        files = _journal_files(d)
        before = _inodes(files)
        top = None
        moved = False
        for f in files:
            try:
                out = _journalctl(["--file=" + f], ["-n", "1", f"{TAG_J.decode()}={sid}"], run)
            except HeldUnreadable:
                if not os.path.exists(f):
                    moved = True         # renamed between list and read
                    break
                raise
            es = _tail(out, os.path.basename(f))
            if not es:
                continue
            s_, n = es[-1].ident()
            if s_ != sid:
                raise HeldUnreadable(f"{os.path.basename(f)}: journal match returned {s_}")
            top = n if top is None else max(top, n)
        if not moved and _inodes(files) == before:
            return top
    raise HeldUnreadable(f"our files kept moving during {tries} reads — not guessing a top")


# ── continuity + dedupe (pure, given a top lookup) ───────────────────────

class Joiner:
    """Decides, entry by entry, what is relayed, and MEASURES continuity on
    every entry against the highest seqnum our file holds for its journal.

    ``top_of(sid)`` → that top (None = we hold none), raising HeldUnreadable;
    asked once per journal, then kept current as entries are relayed.
    ``may_rewind``: this connection was resumed by cursor and has not been
    rewound — a join outside the cursor's journal sets ``rewind`` instead
    of relaying (the box seeked by its CLOCK; see the module doc)."""

    def __init__(self, held: Held, top_of: Callable[[str], Optional[int]],
                 may_rewind: bool = False, counts: Optional[Dict[str, int]] = None):
        self.initial = held.cursor is None
        self.resume_journal = held.journal
        self.resume_boot = held.cursor.split(b";")[2] if held.cursor else None
        #: the entry the box must re-send (we asked after its predecessor):
        #: True = it came back identical (the join is MEASURED), False = the
        #: same journal id + seqnum carries another entry (journal_diverged),
        #: None = not checkable (no direct predecessor held, or the box no
        #: longer holds that seqnum)
        self.expect: Optional[Tuple[str, int, bytes]] = (
            (held.journal, held.seqnum, held.cursor) if held.prev else None)
        self.verified: Optional[bool] = None
        #: why a join is not measured, said in status (Fable r8 #2: with no
        #: predecessor held the join read like a measured one)
        self.unverified_why = (None if self.initial or self.expect is not None
                               else "no direct predecessor held — the join is not checkable")
        self.top_of = top_of
        self.top: Dict[str, Optional[int]] = {}
        self.may_rewind = may_rewind and not self.initial
        self.rewind: Optional[str] = None
        #: the first EVENTS_KEPT events (for the join verdict + display) …
        self.events: List[dict] = []
        #: … and EVERY event, drained by the relay into totals/gaps (Fable r4)
        self.pending: List[dict] = []
        self.counted = 0
        #: shared across a rewind so one connection pair reads as one
        self.n = counts if counts is not None else {
            "dropped": 0, "rejected": 0, "unidentified": 0, "forged": 0}
        self.last_realtime: Optional[int] = None

    dropped = property(lambda self: self.n["dropped"])
    rejected = property(lambda self: self.n["rejected"])
    unidentified = property(lambda self: self.n["unidentified"])
    forged = property(lambda self: self.n["forged"])

    @property
    def verdict(self) -> Optional[dict]:
        """The JOIN: the first event of this connection."""
        return self.events[0] if self.events else None

    def _event(self, kind: str, e: Entry, **kw) -> None:
        if not self.counted and not self.initial:
            kw["verified"] = self.verified       # the join says if it was measured
            if not self.verified:
                kw["unverified_why"] = (
                    "our last entry's journal is gone on the box (rebooted)"
                    if kind.startswith("journal_restarted") else self.unverified_why
                    or "the box did not re-send our last entry (vacuumed there?)")
        self.counted += 1
        ev = {"kind": kind, "at_realtime": e.realtime, **kw}
        self.pending.append(ev)
        if len(self.events) < EVENTS_KEPT:
            self.events.append(ev)

    def drain(self) -> List[dict]:
        out, self.pending = self.pending, []
        return out

    def _known(self, sid: str) -> Optional[int]:
        if sid not in self.top:
            self.top[sid] = None if self.initial else self.top_of(sid)
        return self.top[sid]

    def accept(self, e: Entry) -> bool:
        if self.rewind:
            return False             # this stream is being dropped — nothing more
        if e.forged:
            self.n["forged"] += 1   # relayed (renamed), never trusted as identity
        if e.realtime is None:
            self.n["rejected"] += 1  # journal-remote would drop it; never "relayed"
            return False
        ident = e.ident()
        if ident is None:
            self.n["unidentified"] += 1
            if not self.counted:
                self._event("unidentified", e)
            self.last_realtime = e.realtime
            return True
        sid, n = ident
        known = self._known(sid)
        if (self.expect is not None and self.verified is None
                and (sid, n) == self.expect[:2]):
            if e.cursor == self.expect[2]:
                self.verified = True     # the box still holds OUR entry: measured join
            else:
                # same journal id, same seqnum, another entry: the box's journal
                # was restored/replaced under the same id (Fable r7 #1). What the
                # seqnum dedupe took as held since its restore point: UNKNOWN
                self.verified = False
                self._event("journal_diverged", e, journal=sid, at_seqnum=n,
                            lost="UNKNOWN", held_cursor=self.expect[2].decode("ascii"))
                self.top[sid] = n
                self.last_realtime = e.realtime
                return True
        if known is not None and n <= known:
            self.n["dropped"] += 1   # our file (or this stream) already holds it
            return False
        join = not self.counted
        if (join and self.may_rewind and sid != self.resume_journal
                and not (known is None and n == 1)):
            self.rewind = (f"the cursor's journal {self.resume_journal} was not "
                           f"continued: first new entry is seqnum {n} of journal {sid}")
            return False
        if known is not None:
            if n == known + 1:
                if join:
                    self._event("contiguous", e)
            else:
                self._event("gap", e, lost=n - known - 1, journal=sid, after_seqnum=known)
            if join and sid == self.resume_journal and self.resume_boot is not None \
                    and e.cursor.split(b";")[2] != self.resume_boot:
                self._event("disk_journal_seen", e, journal=sid, why=(
                    "the journal id survived a reboot — this box keeps its journal ON "
                    "DISK, outside the pull's scope (a restore below our newest entry "
                    "is not detected); only a box update.sh gives the RAM journal "
                    "(/run >= 640 MiB) is in scope — run update.sh there"))
        elif self.initial:
            if join:
                self._event("initial", e)
        else:
            kw = {"journal": sid}
            if join:
                kw.update(old_tail="UNKNOWN", old_journal=self.resume_journal)
                kind = "journal_restarted"
            else:
                kind = "new_journal"
            self._event(kind if n == 1 else kind + "_gap", e,
                        **({} if n == 1 else {"lost": n - 1}), **kw)
        self.top[sid] = n
        self.last_realtime = e.realtime
        return True


# ── state (display only) ─────────────────────────────────────────────────

#: kinds that are not a continuity break (the status line counts the rest)
CLEAN_KINDS = ("contiguous", "initial", "new_journal", "rewind")


def data_dir(home: str, box: str) -> str:
    return os.path.join(home, ".local", "share", "meshforge", "journal_pull", box)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def load_state(path: str) -> Tuple[Optional[dict], Optional[str]]:
    """(state, problem). Absent → (None, None). Unreadable or mis-shaped →
    (None, reason), for ITS box only — every field a reader uses is
    type-checked here (Fable r2/r3), so no file can crash the listing."""
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as e:
        return None, f"state unreadable: {type(e).__name__}"
    if not isinstance(st, dict):
        return None, "state is not an object"
    totals, gaps, join = st.get("totals"), st.get("gaps"), st.get("join")
    if totals is not None and not (isinstance(totals, dict) and all(
            isinstance(k, str) and _is_int(v) for k, v in totals.items())):
        return None, "state totals is not {kind: count}"
    if gaps is not None and not (isinstance(gaps, list) and all(
            isinstance(g, dict) and isinstance(g.get("kind"), str)
            and (g.get("lost") is None or _is_int(g["lost"])) for g in gaps)):
        return None, "state gaps is not a list of {kind, lost}"
    if join is not None and not (isinstance(join, dict) and isinstance(join.get("kind"), str)):
        return None, "state join is not {kind}"
    for k in ("state_reset", "rewound"):
        v = st.get(k)
        if v is not None and not (isinstance(v, dict) and isinstance(v.get("why"), str)
                                  and (v.get("at") is None or isinstance(v["at"], (int, float)))):
            return None, f"state {k} is not {{why, at}}"
    for k in ("phase", "end_why"):
        if st.get(k) is not None and not isinstance(st[k], str):
            return None, f"state {k} is not text"
    for k in ("ssh_rc", "jr_rc", "relayed", "dropped_overlap", "rejected",
              "unidentified", "forged_tags", "text_blanked"):
        if st.get(k) is not None and not _is_int(st[k]):
            return None, f"state {k} is not an integer"
    lr = st.get("last_realtime")
    if lr is not None and not (_is_int(lr) and 0 <= lr < _MAX_US):
        return None, "state last_realtime is not a clock"
    return st, None


def write_state(path: str, st: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ── the relay (I/O) ──────────────────────────────────────────────────────

def ssh_argv(cfg: str, box: str, request: str) -> List[str]:
    argv = ["ssh", "-F", cfg, "-T", "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
            "--", f"jp-{box}"]
    return argv + ([request] if request else [])


def ssh_end_why(rc: Optional[int]) -> str:
    """Name how a stream ended from ssh's own rc (Fable r2: a pull refused or
    unreachable for days read 'stream ended')."""
    if rc == 255:
        return "ssh failed (rc 255): box unreachable, key not granted, or host key changed"
    if rc == 126:
        return "the box's journal wrapper REFUSED the request (rc 126) — see its audit log"
    if rc in (0, None):
        return "stream ended"
    return f"stream ended, ssh rc {rc}"


def _wait(p: Optional[subprocess.Popen], timeout: float) -> Optional[int]:
    """A child's rc; killed if it will not exit in time. None = never started."""
    if p is None:
        return None
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        return p.wait(timeout=30)


def _write_all(fh, data: bytes) -> None:
    """A raw pipe write may be PARTIAL — loop until every byte is in."""
    view = memoryview(data)
    while view:
        n = fh.write(view)
        if n is None:
            continue
        view = view[n:]


class _NoStream(Exception):
    pass


def _lock(d: str) -> Optional[int]:
    """One relay per box (hfm #8): an fd holding the flock, or None if
    another relay holds it. Never released by hand — dies with us."""
    fd = os.open(os.path.join(d, "relay.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def relay(box: str, *, home: str, cfg: str, now=time.time, stall_s: float = STALL_S) -> int:
    d = data_dir(home, box)
    os.makedirs(d, mode=0o700, exist_ok=True)
    lock_fd = _lock(d)
    if lock_fd is None:
        # the running relay owns state.json — say it here, never over its state
        print(f"journal_pull {box}: refused — another relay of this box holds "
              f"{os.path.join(d, 'relay.lock')}", file=sys.stderr)
        return 1
    try:
        return _relay(box, d, cfg, now, stall_s)
    finally:
        os.close(lock_fd)


def _relay(box: str, d: str, cfg: str, now, stall_s: float) -> int:
    spath = os.path.join(d, "state.json")
    st, problem = load_state(spath)
    note = None
    if problem:
        # display-only state: keep the bad file for a human, start a fresh
        # one, and SAY so — the resume point never came from it
        aside = f"{spath}.unreadable.{int(now())}"
        os.replace(spath, aside)
        note = {"kind": "state_reset", "why": f"{problem}; moved to {aside}", "at": now()}
    st = st or {}
    if note:
        st["state_reset"] = note           # shown by status until a human looks

    def refuse(why: str) -> int:
        st.update({"phase": "refused", "end_why": why, "saved_at": now()})
        write_state(spath, st)
        print(f"journal_pull {box}: refused — {why}", file=sys.stderr)
        return 1

    held, hproblem = read_held(d)
    if hproblem:
        return refuse(f"our journal file is unreadable ({hproblem}); not guessing a resume point")
    gaps = list(st.get("gaps") or [])[-GAPS_KEPT:]
    totals = dict(st.get("totals") or {})
    if note:
        gaps = (gaps + [note])[-GAPS_KEPT:]
    request = request_for(held)
    counts = {"dropped": 0, "rejected": 0, "unidentified": 0, "forged": 0}
    top_cache: Dict[str, Optional[int]] = {}

    def top_of(sid: str) -> Optional[int]:
        if sid not in top_cache:
            top_cache[sid] = journal_top(d, sid)
        return top_cache[sid]

    joiner = Joiner(held, top_of, may_rewind=bool(request), counts=counts)
    redactor = Redactor()
    st.update({"box": box, "pid": os.getpid(), "connected_at": now(), "request": request,
               "phase": "connecting", "ended_at": None, "end_why": None, "relayed": 0,
               "dropped_overlap": 0, "join": None, "rewound": None})
    write_state(spath, st)

    jr = sp = None
    stopping: List[bool] = []
    stalled: List[bool] = []
    received = [0]

    def _on_term(_sig, _frm):
        # end the stream; the loop below then winds down like any disconnect
        stopping.append(True)
        if sp is not None and sp.poll() is None:
            sp.terminate()
    signal.signal(signal.SIGTERM, _on_term)

    relayed = 0
    flushed = now()
    end_why = "stream ended"

    def save(phase: str) -> None:
        st.update({"phase": phase, "relayed": relayed, "dropped_overlap": joiner.dropped,
                   "rejected": joiner.rejected, "unidentified": joiner.unidentified,
                   "forged_tags": joiner.forged, "join": joiner.verdict, "gaps": gaps,
                   "text_blanked": redactor.blanked,
                   "totals": totals, "last_realtime": joiner.last_realtime,
                   "saved_at": now()})
        write_state(spath, st)

    def connect(req: str) -> None:
        nonlocal sp
        received[0] = 0
        try:
            sp = subprocess.Popen(ssh_argv(cfg, box, req), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE)
        except OSError as e:
            raise _NoStream(f"ssh cannot run: {e}") from None
        if stopping:          # SIGTERM arrived while it was being spawned
            sp.terminate()

    def on_stall(p) -> None:
        if not received[0] and p.poll() is None:
            stalled.append(True)
            p.terminate()

    try:
        try:
            jr = subprocess.Popen([JOURNAL_REMOTE, "-o", os.path.join(d, f"{box}.journal"), "-"],
                                  stdin=subprocess.PIPE, bufsize=0)
        except OSError as e:
            return refuse(f"{JOURNAL_REMOTE} cannot run ({e.strerror or e}) — "
                          "install the systemd-journal-remote package on this center")
        if stopping:          # SIGTERM before ssh existed (Fable r2): never start it
            raise _NoStream("stopped (SIGTERM)")
        while True:
            connect(request)
            timer = None
            if joiner.may_rewind:
                timer = threading.Timer(stall_s, on_stall, args=(sp,))
                timer.daemon = True
                timer.start()
            try:
                for e in read_entries(sp.stdout):
                    if stopping:
                        break
                    received[0] += 1
                    ok = joiner.accept(e)
                    if joiner.rewind:
                        break
                    if not ok:
                        if received[0] == 1 or now() - flushed >= STATE_EVERY_S:
                            save("streaming")      # connected, even if only overlap so far
                            flushed = now()
                        continue
                    for ev in joiner.drain():
                        totals[ev["kind"]] = totals.get(ev["kind"], 0) + 1
                        if ev["kind"] not in CLEAN_KINDS:
                            gaps = (gaps + [dict(ev, at=now())])[-GAPS_KEPT:]
                    e.raw = redactor.entry(e.raw)
                    _write_all(jr.stdin, e.tagged() if e.cursor is not None else e.raw)
                    relayed += 1
                    if relayed == 1 or now() - flushed >= STATE_EVERY_S:
                        save("streaming")
                        flushed = now()
            finally:
                if timer is not None:
                    timer.cancel()
            # a stall is SILENCE, not a measured cause (Fable r6 #2): a clock
            # seek past the box's clock, or a box/ssh that never answered
            why = joiner.rewind or (
                f"no entry within {stall_s:.0f} s of a cursor resume (cause not "
                "measured: a seek past the box's clock, or no answer)" if stalled else None)
            if why is None or stopping:
                break
            # REWIND (once): drop this stream, ask for the box's whole journal,
            # dedupe by the per-journal top — never by a clock
            if sp.poll() is None:
                sp.terminate()
            _wait(sp, 30)
            stalled.clear()
            request = ""
            st["request"] = request            # Fable r6 #3: say what was asked LAST
            st["rewound"] = {"why": why, "at": now()}
            totals["rewind"] = totals.get("rewind", 0) + 1
            # carry what THIS connection relayed (Fable r7 #2: the cache held
            # the tops as first read, and a rewind re-sent what we had just
            # written) and the join check's outcome
            top_cache.update(joiner.top)
            verified = joiner.verified
            joiner = Joiner(held, top_of, may_rewind=False, counts=counts)
            joiner.top.update(top_cache)
            joiner.verified = verified
            redactor.forget()
            save("rewinding")
    except _NoStream as x:
        end_why = str(x) or end_why
    except StreamError as e:
        end_why = f"stream error: {e}"
    except HeldUnreadable as e:
        end_why = f"our journal file became unreadable ({e}); not relaying past it"
    except BrokenPipeError:
        end_why = "systemd-journal-remote exited"
    finally:
        if jr is not None:
            if sp is not None and sp.poll() is None:
                sp.terminate()
            try:
                jr.stdin.close()        # journal-remote reads the rest, then exits
            except BrokenPipeError:
                pass
            ssh_rc = _wait(sp, 30)
            jr_rc = _wait(jr, 120)
            if stopping:
                end_why = "stopped (SIGTERM)"
            elif end_why == "stream ended":
                end_why = ssh_end_why(ssh_rc)
            st.update({"ended_at": now(), "end_why": end_why, "ssh_rc": ssh_rc,
                       "jr_rc": jr_rc})
            save("disconnected")
            print(f"journal_pull {box}: {end_why}; relayed {relayed}, overlap dropped "
                  f"{joiner.dropped}, join {joiner.verdict and joiner.verdict['kind']}, "
                  f"ssh rc {ssh_rc}, journal-remote rc {jr_rc}", file=sys.stderr)
    return 1


# ── status (the ONE reader of pull state; the TUI shows what this prints) ──

UNIT = "meshforge-journal-pull@{}.service"


def _ago(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    if seconds < 0:
        return "in the future (clock skew)"
    for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= n:
            return f"{seconds / n:.0f} {unit} ago"
    return f"{seconds:.0f} s ago"


def _size(n: Optional[int]) -> str:
    if n is None:
        return "size ?"
    for unit, k in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= k:
            return f"{n / k:.1f} {unit}"
    return f"{n} B"


def render_box(box: str, st: Optional[dict], problem: Optional[str],
               active: Optional[str], size: Optional[int], now: float) -> List[str]:
    """Two lines per box (pure). Every unobservable part is said, never
    blanked: an unreadable state, an unknown unit state, a size we could not
    measure."""
    unit = active or "unit state UNKNOWN"
    if problem:
        return [f"{box}: {unit} · state UNREADABLE ({problem}) · {_size(size)}",
                "  the next pull start moves it aside and says so (resume reads the journal file)"]
    if not st:
        return [f"{box}: {unit} · no pull state yet · {_size(size)}", ""]
    rt = st.get("last_realtime")
    last = _ago(now - rt / 1e6) if _is_int(rt) else "none this connection"
    jd = st.get("join") or {}
    join = jd.get("kind") or "not joined yet"
    if jd.get("verified") is True:
        join += " (verified: the box re-sent our last entry)"
    elif "verified" in jd and jd.get("verified") is None:
        join += f" (unverified: {jd.get('unverified_why') or 'reason not recorded'})"
    phase = st.get("phase") or "?"
    head = (f"{box}: {unit} · {phase} · last entry {last} · join {join} · "
            f"{_size(size)}")
    totals = st.get("totals") or {}
    bad = {k: v for k, v in totals.items() if k not in CLEAN_KINDS}
    gaps = st.get("gaps") or []
    if bad:
        g = gaps[-1] if gaps else {}
        lost = g.get("lost")
        tail = f"; latest {g.get('kind')}" + (f", {lost} entries lost" if lost else "") + \
               (", old tail UNKNOWN" if g.get("old_tail") == "UNKNOWN" else "")
        second = "  continuity breaks: " + ", ".join(f"{k} ×{v}" for k, v in sorted(bad.items())) + tail
    elif totals.get("contiguous"):
        second = (f"  continuity: no break measured — {totals['contiguous']} resume(s) "
                  "measured contiguous")
    elif totals:
        second = "  continuity: first pull only — no resume measured yet"
    elif size:
        # Fable r5 #3: a reset state over a full file read "nothing pulled yet"
        second = f"  continuity: no pull recorded in this state — the file holds {_size(size)}"
    else:
        second = "  continuity: nothing pulled yet"
    odd = [f"{label} {st[k]}" for k, label in (
        ("unidentified", "no cursor"), ("forged_tags", "forged tag"), ("rejected", "no clock"),
        ("text_blanked", "message text removed"))
        if _is_int(st.get(k)) and st[k]]
    if odd:
        second += " · this connection: " + ", ".join(odd)
    rw = st.get("rewound")
    if isinstance(rw, dict) and rw.get("why"):
        second += f" · rewound once: {rw['why']}"
    if phase in ("disconnected", "refused") and st.get("end_why"):
        second += f" · last end: {st['end_why']}"
    reset = st.get("state_reset")
    if isinstance(reset, dict) and reset.get("why"):
        at = reset.get("at")
        second += (f" · ⚠ state was RESET {_ago(now - at) if isinstance(at, (int, float)) else ''}"
                   f" ({reset['why']}) — counts restart there; the journal file was not touched")
    return [head, second]


def _dir_size(d: str) -> Optional[int]:
    """The size of OUR JOURNAL FILES (the one file set) — not state.json, its
    moved-aside copies or the lock (Fable r6 #4)."""
    try:
        return sum(e.stat().st_size for e in os.scandir(d)
                   if e.is_file() and e.name.endswith(JOURNAL_SUFFIXES))
    except OSError:
        return None


def _unit_active(box: str) -> Optional[str]:
    """Through the ONE service reader (CLAUDE.md: never raw systemctl);
    tri-state — None is UNKNOWN, never 'inactive'."""
    try:
        from utils.service_check import is_user_unit_active
    except ImportError:
        return None
    # cron has no XDG_RUNTIME_DIR, and without it every unit reads UNKNOWN
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    a = is_user_unit_active(UNIT.format(box))
    return None if a is None else ("active" if a else "not active")


def status_json(home: str) -> int:
    """The same state for a program (scripts/journal_pull_check.py): what was
    read, unjudged. `active` null = unit state UNKNOWN. `granted` = the box's
    pull config is here: --revoke removes it and keeps the data, so a kept
    directory alone is not a pull. A box granted but never started is listed
    too. What cannot be listed is exit 1 with no document, never an empty list."""
    root = os.path.join(home, ".local", "share", "meshforge", "journal_pull")
    conf = os.path.join(home, ".config", "meshforge", "journal_pull", "hosts")
    listed = {}
    for d in (root, conf):
        try:
            listed[d] = os.listdir(d)
        except FileNotFoundError:
            listed[d] = []
        except OSError as e:
            print(f"cannot list {d}: {e}", file=sys.stderr)
            return 1
    granted = {n[:-len(".conf")] for n in listed[conf] if n.endswith(".conf")}
    boxes = granted | {n for n in listed[root] if os.path.isdir(os.path.join(root, n))}
    rows = []
    for box in sorted(b for b in boxes if BOX_RE.match(b)):
        st, problem = load_state(os.path.join(root, box, "state.json"))
        rt = (st or {}).get("last_realtime")
        unit = _unit_active(box)
        rows.append({"box": box, "granted": box in granted, "active": None if unit is None else unit == "active",
                     "phase": (st or {}).get("phase"), "problem": problem,
                     "last_realtime": rt if _is_int(rt) else None})
    print(json.dumps({"boxes": rows}))
    return 0


def status(home: str, now=time.time) -> int:
    root = os.path.join(home, ".local", "share", "meshforge", "journal_pull")
    try:
        boxes = sorted(n for n in os.listdir(root)
                       if BOX_RE.match(n) and os.path.isdir(os.path.join(root, n)))
    except FileNotFoundError:
        print("no journal pull on this host (nothing under "
              "~/.local/share/meshforge/journal_pull)")
        return 0
    except OSError as e:
        print(f"UNKNOWN — cannot list {root}: {e}")
        return 1
    if not boxes:
        print("no box is pulled to this host yet")
        return 0
    t = now()
    for box in boxes:
        d = os.path.join(root, box)
        st, problem = load_state(os.path.join(d, "state.json"))
        for line in render_box(box, st, problem, _unit_active(box), _dir_size(d), t):
            if line:
                print(line)
    return 0


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv == ["status"]:
        return status(str(get_real_user_home()))
    if argv == ["status", "--json"]:
        return status_json(str(get_real_user_home()))
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("box", help="the box's alias (Host jp-<box> in the pull ssh config), "
                    "or `status`")
    a = ap.parse_args(argv)
    if not BOX_RE.match(a.box):
        print(f"journal_pull: {a.box!r} is not a box alias", file=sys.stderr)
        return 2
    home = str(get_real_user_home())
    cfg = os.path.join(home, ".config", "meshforge", "journal_pull", "ssh_config")
    if not os.path.isfile(cfg):
        print(f"journal_pull: {cfg} absent — run scripts/journal_pull_key_install.py "
              "from the manager first", file=sys.stderr)
        return 2
    return relay(a.box, home=home, cfg=cfg)


if __name__ == "__main__":
    sys.exit(main())
