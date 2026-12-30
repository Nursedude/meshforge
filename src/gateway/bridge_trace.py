"""One trace per bridged message — BIC-2 bridged legs (design 2026-12-22).

The delivery record counts per LEG; this answers per MESSAGE: "this one, to
each place it was sent — delivered, failed, queued, or cannot be told?"

Why its own id: ``content_id`` has no clock, so the same sender's second
"test" shares the first one's id and the first one's proof would read as the
second one's delivery. The queue payload's ``content_id`` is a loop-guard key
that SUPPRESSES sends. So a trace id is minted once per accepted message and
NOTHING that dedups, hashes or suppresses ever reads it.

How it travels: ambient (a ContextVar) while the bridge handles the message;
in the queue payload (``TRACE_KEY``) across a wait; on the message object
across an in-memory hand-off. ``delivery_counters`` stamps it on each event.
An ack that arrives later, on another thread, joins by its event id.

Facts the delivery events do not hold (a send that failed before any
hand-off, a deliberate skip) are MARKS, in their own table: an extra DROPPED
event would move the confirmation rate the stall probe judges.

The PLAN is written before anything is sent: the transports with the trace
row, the receivers as ``planned`` marks. A planned place with no verdict reads
``unknown``, so no lost write, skipped branch or raise can make a receiver
vanish beside a delivered one (two reviews found that class).

Bookkeeping never breaks the bridge: every writer swallows, counts the loss
(``trace.write_errors``) and logs. No text and no names are stored.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TRACE_KEY = "_trace_id"
"""Queue-payload key and message attribute (one name, hfm #5)."""

BROADCAST = "^all"
"""Recipient of a mesh broadcast: nobody acks it. '' = not recorded."""

CONTACT = "contact"
"""Recipient of a private MeshCore message. Its address is a NAME, so the
record says only that it was one contact."""

HANDOFF_WAIT_S = 600
"""How long a message handed to a radio worker in memory reads ``queued``. With
no result by then (a restart loses it) it reads ``unknown``."""

_SINCE = "trace.tracing_since"   # set by a gateway that traces, at its start

TRACE_CAP = 200
SHOW_LIMIT = 40

DELIVERED = "delivered"
FAILED = "failed"
QUEUED = "queued"
SENT_BROADCAST = "sent_broadcast"
SENT_NO_PROOF = "sent_no_proof"
NOT_SENT = "not_sent"
UNKNOWN = "unknown"
STATES = (FAILED, UNKNOWN, QUEUED, SENT_NO_PROOF, SENT_BROADCAST, NOT_SENT,
          DELIVERED)
"""Closed enum, WORST FIRST: a leg of several parts reads as its worst part,
so it is ``delivered`` only when every part is."""

_PLANNED = "planned"   # not a verdict: a place this message is owed one for
_MARKS = {"failed": FAILED, "not_sent": NOT_SENT, "queued": QUEUED, "sent": None,
          "lost": FAILED, "delivered": None, "handed": None, "aired": None,
          "unknown": UNKNOWN}
# "failed" = one live try failed; a queue row can still answer for it.
# "lost" = one part that will never be retried; nothing answers for it.
# "delivered" = a proof that is not a delivery event (a MeshCore receipt).
# It names the event it proves and says nothing alone.
# "handed" = put in a radio worker's memory, "aired" = that worker sent it. Both
# name an event. A queue row is recorded ``sent`` at the hand-off, before it
# airs, so its ``sent`` proves nothing until "aired" (review r1 2026-12-25).
# "lost" may name an event too: then it is that one's verdict.
# "unknown" = the radio took it and its answer was lost (SEND-2). It stands
# until a proof or a refusal for the same event says more.
_XFORM = "rns_xform"   # a whole message waiting to re-run, not a transport
_SHARED_ID = ("dedup-", "rejected-", "refused-")   # content-hash ids: never join by id

_current: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "meshforge_bridge_trace", default="")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS traces ("
                 " trace_id TEXT PRIMARY KEY, ts REAL NOT NULL,"
                 " source TEXT NOT NULL DEFAULT '',"
                 " origin TEXT NOT NULL DEFAULT '',"
                 " after_event INTEGER NOT NULL DEFAULT 0,"
                 " planned TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE TABLE IF NOT EXISTS trace_marks ("
                 " trace_id TEXT NOT NULL, ts REAL NOT NULL,"
                 " kind TEXT NOT NULL, protocol TEXT NOT NULL,"
                 " recipient TEXT NOT NULL DEFAULT '',"
                 " reason TEXT NOT NULL DEFAULT '',"
                 " event_id TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_marks "
                 "ON trace_marks(trace_id)")


def recipient_of(payload: Any) -> str:
    """Who a queue row is for. A ``destination`` key that is present and
    empty is a broadcast; an absent one is NOT RECORDED, never a broadcast."""
    if not isinstance(payload, dict):
        return ""
    rns = payload.get("destination_hash")
    if rns:
        return rns.hex() if isinstance(rns, bytes) else str(rns).lower()
    if "destination" not in payload:
        return ""
    return mesh_recipient(payload["destination"])


def mesh_recipient(dest: Any) -> str:
    if dest is None or dest in ("", BROADCAST, "!ffffffff", 0xFFFFFFFF):
        return BROADCAST
    return f"!{dest:08x}" if isinstance(dest, int) else str(dest)


def for_event(source: Optional[str]) -> str:
    """The trace an event belongs to. A message the gateway AUTHORED while
    handling another (a refusal notice, an ack) is not a leg of it."""
    return "" if source == "local" else _current.get()


def stamp(payload: Dict[str, Any], source: Optional[str]) -> Dict[str, Any]:
    """The payload carrying the ambient trace (a copy; unchanged if none)."""
    tid = for_event(source)
    return {**payload, TRACE_KEY: tid} if tid else payload


@contextlib.contextmanager
def _ambient(tid: Any):
    token = _current.set(tid if isinstance(tid, str) else "")
    try:
        yield
    finally:
        _current.reset(token)


def resume(payload: Any):
    """Handle a queue row under the trace it carries (or under none)."""
    return _ambient(payload.get(TRACE_KEY) if isinstance(payload, dict) else "")


def message(msg: Any, source: Optional[str], planned: str = ""):
    """Handle one accepted message. Its first call mints the trace; a later
    one (the MeshCore hand-off) continues it. ``planned``: the transport it is
    for, stored with the trace (one write)."""
    tid = getattr(msg, TRACE_KEY, None)
    if not isinstance(tid, str) or not tid:
        tid = uuid.uuid4().hex[:16]
        try:
            setattr(msg, TRACE_KEY, tid)
        except AttributeError:
            logger.debug("bridge trace: message cannot carry its trace id")
        origin = (getattr(msg, "source_id", None)
                  or getattr(msg, "source_address", None) or "")
        _write("INSERT OR IGNORE INTO traces(trace_id, ts, source, origin, "
               "planned, after_event) SELECT ?, ?, ?, ?, ?, COALESCE(MAX(rowid), 0) "
               "FROM events",
               (tid, time.time(), str(source or ""), str(origin), planned),
               prune=True)
    return _ambient(tid)


def say_tracing() -> None:
    """A gateway that traces has started. Its reader can be a newer process
    than the writer: with no announcement, no entries is not "no messages"."""
    _write("INSERT INTO counters(key, value) VALUES(?, ?) ON CONFLICT(key) "
           "DO UPDATE SET value = excluded.value", (_SINCE, int(time.time())))


def plan(protocol: str, recipients: List[str]) -> None:
    """Name every receiver BEFORE the first send to any of them."""
    tid = _current.get()
    if tid and recipients:
        _write("INSERT INTO trace_marks(trace_id, ts, kind, protocol, "
               "recipient) VALUES " + ", ".join(["(?, ?, ?, ?, ?)"] * len(recipients)),
               tuple(v for r in recipients
                     for v in (tid, time.time(), _PLANNED, protocol, r)))


def mark(kind: str, protocol: str, recipient: str = "", reason: str = "",
         event_id: str = "", source: Optional[str] = None) -> None:
    """Record a fact no delivery event holds. No trace -> nothing."""
    tid = for_event(source)
    if not tid:
        return
    if kind not in _MARKS:
        logger.warning("bridge trace: unknown mark %r recorded as failed", kind)
        kind, reason = "failed", f"bad mark {kind!r}"
    _write("INSERT INTO trace_marks(trace_id, ts, kind, protocol, recipient, "
           "reason, event_id) VALUES(?, ?, ?, ?, ?, ?, ?)",
           (tid, time.time(), kind, protocol, recipient or "",
            str(reason)[:80], str(event_id or "")))


_unsaved = 0   # lost writes not yet added to the DB's own count
_unsaved_lock = threading.Lock()


def note_lost() -> None:
    """One record (trace, mark or delivery event) was not written."""
    global _unsaved
    with _unsaved_lock:
        _unsaved += 1


def _save_lost(conn: sqlite3.Connection) -> None:
    """Move the count into the DB. The lock is never held across the write
    (a busy DB would stall every other thread's ``note_lost``), and a failed
    save puts the count back: it is not another lost record."""
    global _unsaved
    with _unsaved_lock:
        n, _unsaved = _unsaved, 0
    if not n:
        return
    try:
        conn.execute("INSERT INTO counters(key, value) "
                     "VALUES('trace.write_errors', ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = value + excluded.value", (n,))
        conn.commit()
    except Exception as e:  # noqa: BLE001 — whatever failed, keep the count
        with _unsaved_lock:
            _unsaved += n
        logger.warning("bridge trace: lost-write count not saved yet: %s", e)


def _write(sql: str, args: tuple, prune: bool = False) -> None:
    try:
        from gateway import delivery_counters as _dc
        with contextlib.closing(_dc.get_singleton()._connect()) as conn:
            conn.execute(sql, args)
            conn.commit()   # a failed prune must not lose this row
            if prune:
                conn.execute(
                    "DELETE FROM traces WHERE rowid NOT IN (SELECT rowid "
                    "FROM traces ORDER BY rowid DESC LIMIT ?)", (TRACE_CAP,))
                conn.execute("DELETE FROM trace_marks WHERE trace_id NOT "
                             "IN (SELECT trace_id FROM traces)")
                conn.commit()
            _save_lost(conn)
    except Exception as e:  # noqa: BLE001 — never break the bridge
        note_lost()   # in memory: a second write would double the wait
        logger.warning("bridge trace: not recorded: %s", e)


# ── the judge (pure) ─────────────────────────────────────────────────

def judge(events: List[Dict[str, Any]], marks: List[Dict[str, Any]],
          ) -> List[Dict[str, Any]]:
    """One verdict per (protocol, recipient) of ONE message.

    ``events``: id, state, protocol, recipient, drop_reason, benign.
    ``marks``: kind, protocol, recipient, reason, event_id."""
    by_id: Dict[str, Dict[str, Any]] = {}
    for n, e in enumerate(events):
        it = by_id.setdefault(e["id"] or f"#{n}", {
            "protocol": e["protocol"] or "", "recipient": "", "states": {}})
        it["recipient"] = it["recipient"] or e["recipient"] or ""
        it["states"][e["state"]] = e
    skipped = {m["event_id"]: m["reason"] for m in marks
               if m["event_id"] and m["kind"] == "not_sent"}
    proved = {m["event_id"] for m in marks
              if m["event_id"] and m["kind"] == "delivered"}
    lost = {m["event_id"]: m["reason"] for m in marks
            if m["event_id"] and m["kind"] == "lost"}
    doubt = {m["event_id"]: m for m in marks
             if m["event_id"] and m["kind"] == "unknown"}
    aired = {m["event_id"] for m in marks if m["kind"] == "aired"}
    waiting = {m["event_id"]: ((UNKNOWN, "no result came back from the radio")
                               if m.get("stale") else (QUEUED, ""))
               for m in marks if m["event_id"] and m["kind"] == "handed"}

    parts: Dict[tuple, List[tuple]] = {}
    requeues: Dict[tuple, int] = {}
    replay = None
    for eid, it in by_id.items():
        if eid in doubt:   # an ack event names no receiver; the mark does
            it["recipient"] = it["recipient"] or doubt[eid]["recipient"]
        st, key = it["states"], (it["protocol"], it["recipient"])
        if "confirmed" in st or eid in proved:
            verdict = (DELIVERED, "")
        elif "dropped" in st:
            d = st["dropped"]
            verdict = (NOT_SENT if d["benign"] else FAILED,
                       d["drop_reason"] or "no reason recorded")
        elif eid in lost:
            verdict = (FAILED, lost[eid])
        elif eid in doubt:
            verdict = (UNKNOWN, doubt[eid]["reason"])
        elif eid in waiting and eid not in aired and "queued" in st:
            verdict = waiting[eid]
        elif eid in skipped:
            verdict = (NOT_SENT, skipped[eid])
        elif "sent" in st:
            verdict = (SENT_BROADCAST if it["recipient"] == BROADCAST
                       else SENT_NO_PROOF, "")
        elif "queued" in st:
            verdict = (QUEUED, "")
        else:
            verdict = (UNKNOWN, "unrecognised event state")
        if "queued" in st:
            requeues[key] = requeues.get(key, 0) + 1
        if it["protocol"] == _XFORM:
            # "sent" here only handed the message back to the pipeline, whose
            # own sends are the legs.
            if verdict[0] != SENT_NO_PROOF:
                parts.setdefault(("rns", ""), []).append(verdict)
            continue
        parts.setdefault(key, []).append(verdict)

    for m in marks:
        if m["kind"] == "lost" and not m["event_id"]:   # it speaks for its own failed try
            key = (m["protocol"], m["recipient"])
            requeues[key] = requeues.get(key, 0) + 1

    planned = []
    alone: set = set()   # events only a mark knows of
    for m in marks:
        if m["event_id"]:
            eid = m["event_id"]
            if eid in by_id or eid in alone:
                continue
            if eid in lost:
                verdict = (FAILED, lost[eid])
            elif eid in doubt:
                verdict = (UNKNOWN, doubt[eid]["reason"])
            elif eid in waiting and eid not in aired:
                verdict = waiting[eid]
            else:
                continue
            alone.add(eid)
            parts.setdefault((m["protocol"], m["recipient"]), []).append(verdict)
            continue
        if m["kind"] in ("delivered", "handed", "aired"):
            continue   # says nothing without the event it names
        if m["kind"] == _PLANNED:
            planned.append((m["protocol"], m["recipient"]))
            continue
        key = (m["protocol"], m["recipient"])
        if m["kind"] == "sent":
            state = SENT_BROADCAST if m["recipient"] == BROADCAST else SENT_NO_PROOF
            parts.setdefault(key, []).append((state, m["reason"]))
            continue
        if m["kind"] == "failed":
            # A failed live try that was put on the queue is the queue row's
            # story now: each row answers for ONE failed try. (A mark with no
            # receiver is only written when nothing was queued: it stands.)
            if requeues.get(key, 0) > 0:
                requeues[key] -= 1
                continue
        parts.setdefault(key, []).append((_MARKS[m["kind"]], m["reason"]))

    judged = set(parts)
    for protocol, recipient in planned:
        # A verdict with no receiver (the whole message waits, or was refused)
        # speaks for every receiver of its transport.
        if not any(p == protocol and (r in (recipient, "") or not recipient)
                   for p, r in judged):
            parts[(protocol, recipient)] = [(UNKNOWN, "no outcome was recorded")]

    out = []
    for (protocol, recipient), vs in sorted(parts.items()):
        state, reason = min(vs, key=lambda v: STATES.index(v[0]))
        leg = {"protocol": protocol, "recipient": recipient,
               "state": state, "reason": reason}
        if len(vs) > 1:
            leg["parts"] = len(vs)
            leg["parts_in_state"] = sum(1 for v in vs if v[0] == state)
        out.append(leg)
    return out


# ── reader ───────────────────────────────────────────────────────────

def read(conn: sqlite3.Connection, ring_cap: int, is_benign, other_pool,
         judged_pool) -> Optional[Dict[str, Any]]:
    """The newest traces, judged. None = unobservable (never an empty list).

    A pool at its cap has DROPPED older events, so a trace that began before
    its oldest row would be judged on missing evidence: it is counted in
    ``hidden``, not shown. Compared by ROWID, the order the pools prune in;
    a clock step made a timestamp floor drop a silent receiver (review r1).
    ``pool`` args are (sql, args) pairs."""
    try:
        floor = 0
        for sql, args in (other_pool, judged_pool):
            n, oldest = conn.execute(
                f"SELECT COUNT(*), MIN(rowid) FROM events WHERE {sql}",
                args).fetchone()
            if n >= ring_cap and oldest is not None:
                floor = max(floor, oldest - 1)
        rows = conn.execute("SELECT trace_id, ts, source, origin, planned, "
                            "after_event FROM traces ORDER BY rowid DESC").fetchall()
        kept = [r for r in rows if r[5] >= floor]
        items = [_entry(conn, r[:5], is_benign) for r in kept[:SHOW_LIMIT]]
        errors = conn.execute("SELECT value FROM counters WHERE key = "
                              "'trace.write_errors'").fetchone()
        since = conn.execute("SELECT value FROM counters WHERE key = ?",
                             (_SINCE,)).fetchone()
        return {"messages": items, "since": since[0] if since else None,
                "hidden": len(rows) - len(items),
                "write_errors": (int(errors[0]) if errors else 0) + _unsaved}
    except sqlite3.Error as e:
        logger.warning("bridge trace: read failed: %s", e)
        return None


def _entry(conn, row, is_benign) -> Dict[str, Any]:
    tid, ts, source, origin, planned = row
    cols = "id, state, protocol, recipient, drop_reason"
    got = conn.execute(f"SELECT {cols} FROM events WHERE trace_id = ? "
                       "ORDER BY rowid", (tid,)).fetchall()
    ids = {r[0] for r in got} | {r[0] for r in conn.execute(
        "SELECT event_id FROM trace_marks WHERE trace_id = ? AND "
        "kind = 'unknown'", (tid,))}   # a direct send known only by its mark
    ids = sorted(i for i in ids if i and not i.startswith(_SHARED_ID))
    for i in ids:   # an ack recorded on another thread carries no trace
        got += conn.execute(f"SELECT {cols} FROM events WHERE id = ? AND "
                            "trace_id = '' ORDER BY rowid", (i,)).fetchall()
    events = [{"id": r[0], "state": r[1], "protocol": r[2], "recipient": r[3],
               "drop_reason": r[4], "benign": is_benign(r[4])} for r in got]
    now = time.time()
    marks = [dict(zip(("kind", "protocol", "recipient", "reason", "event_id"), m),
                  # a clock that stepped back is no reason to wait for ever
                  stale=not -60 <= now - m[5] <= HANDOFF_WAIT_S)
             for m in conn.execute(
                 "SELECT kind, protocol, recipient, reason, event_id, ts FROM "
                 "trace_marks WHERE trace_id = ? ORDER BY rowid", (tid,))]
    if planned:
        marks.append({"kind": _PLANNED, "protocol": planned, "recipient": "",
                      "reason": "", "event_id": ""})
    return {"ts": ts, "source": source, "origin": origin,
            "legs": judge(events, marks)}
