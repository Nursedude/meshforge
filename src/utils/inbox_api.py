"""MOC Inbox (BIC-1): one thread list over the messages store, for a browser.

``/inbox`` is the page; ``GET /api/inbox`` and ``POST /api/inbox/send`` are
its API. Pure functions here, the HTTP gates stay in ``map_http_handler``.

Honesty rules this module keeps (honest_failure_modes #1, #2):
  * a store that cannot be read is ``unavailable`` — never an empty inbox;
  * an outbound row reads ``handed_off`` / ``not_sent`` — the store's
    ``delivered`` column means "the send call handed it to the radio",
    which is not delivery, so the word "delivered" is never shown;
  * RNS threads are read-only: ``commands.gateway._get_bridge()`` builds a
    NEW unstarted bridge in the calling process, so a send from the map
    process would never reach the running gateway daemon. They say so.
"""
import logging
import re
import subprocess
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from commands import messaging
from utils.dm_delivery import NODE_ID_RE
from utils.inbox_heard import JOIN_AFTER_S, KEPT_NOTE, BoxHeard
from utils.radio_send import UNKNOWN, UNKNOWN_TEXT, SendResult

logger = logging.getLogger(__name__)

#: Every spelling the stores use for "no single recipient".
BROADCAST_IDS = (None, "", "^all", "!ffffffff")

#: Meshtastic text payload is ~233 bytes; stay under it with headroom.
MAX_TEXT_BYTES = 200

#: Meshtastic channel indices are 0 (primary) .. 7.
MAX_CHANNEL = 7

RNS_SEND_BLOCKED = (
    "Replying over RNS needs the gateway send channel, which is not wired "
    "to the web inbox yet. Reply from the TUI (Messaging) for now."
)

#: ONE node-id pattern with the DM origin seam (Fable r7 #1, hfm #5).
_NODE_ID = NODE_ID_RE

#: Kept DM verdicts the origin seam refuted and DROPPED, this process
#: (Fable r7 #2: a delete on unauthenticated input needs a durable witness;
#: each is also logged at WARNING). ``{(message_id, packet_id): ts}``.
_REFUTED: Dict[Tuple[int, int], float] = {}


def _canonical_node(v: Any) -> Any:
    """A Meshtastic node id in its ONE spelling, ``!%08x``; anything else as
    stored (Fable r8 #1: a short or upper-case id split one partner into
    several threads, and the page's draft never matched the stored row)."""
    if isinstance(v, str) and _NODE_ID.fullmatch(v):
        return f"!{int(v[1:], 16):08x}"
    return v


def _thread_key(msg: Dict[str, Any]) -> Tuple[str, str, Optional[str], Optional[int]]:
    """(key, kind, partner, channel) for one stored row -- THE place a
    Meshtastic partner is canonicalised (server, page and TUI read it)."""
    network = msg.get("network") or "unknown"
    outbound = msg.get("from_id") == "local"
    peer = msg.get("to_id") if outbound else msg.get("from_id")
    if network == "rns":
        # LXMF is always point-to-point; inbound rows are stored to_id=None.
        return f"rns:{peer}", "dm", peer, None
    peer = _canonical_node(peer)
    if msg.get("to_id") in BROADCAST_IDS or _canonical_node(msg.get("to_id")) == "!ffffffff":
        ch = msg.get("channel") or 0
        return f"{network}:channel:{ch}", "channel", None, ch
    return f"{network}:{peer}", "dm", peer, None


_HAS_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")


def _utc(ts: Optional[str]) -> Optional[str]:
    """Tag a stored timestamp as UTC. Rows are written with SQLite
    ``CURRENT_TIMESTAMP`` (UTC, no offset); a browser reads an offset-less
    ISO time as LOCAL, so on an HST box every message showed 10 h off."""
    if not ts or _HAS_OFFSET.search(ts):
        return ts
    return ts.replace(" ", "T") + "+00:00"


def _state(msg: Dict[str, Any]) -> str:
    if msg.get("from_id") != "local":
        return "received"
    if msg.get("_radio_echo"):
        return "radio_echo"
    # ``delivered`` is each WRITER's own hand-off record: inbox send() sets
    # it only for a real radio id; the TUI path (send_message) sets it when
    # the gateway/CLI accepted the text and has no id to give (review r3
    # LOW, kept: "not_sent" would be false there). Deferred:
    # tui-send-records-radio-packet-id-2026-11-14.
    # None (NULL in the store) = the radio's answer was lost (SEND-2).
    if msg.get("delivered") is None and "delivered" in msg:
        return UNKNOWN
    return "handed_off" if msg.get("delivered") else "not_sent"


def _maybe_out(msg: Dict[str, Any]) -> bool:
    """A send whose own echo may be in the store: handed off, or unknown."""
    return msg.get("from_id") == "local" and _state(msg) != "not_sent"


#: An echo / second-leg copy of one packet lands within a second; 10 s is
#: headroom, not a mesh round trip.
ECHO_WINDOW_S = 10


def _epoch(ts: Optional[str]) -> Optional[float]:
    u = _utc(ts)
    if not u:
        return None
    if u.endswith("Z"):  # fromisoformat before 3.11 rejects the Z suffix
        u = u[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(u).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def _fold_duplicates(messages: List[Dict[str, Any]],
                     era: Optional[float] = None) -> List[Dict[str, Any]]:
    """One send / one packet → one row (2026-10-21, measured on the store).

    (a) the local MQTT subscriber's ENCRYPTED leg stored a second copy of a
        JSON-leg text with no channel (→ 0) and to_id "" — drop it when its
        JSON twin (same sender + text, within the window, wire recipient) is
        present;
    (b) an uplinked channel publishes this radio's OWN packet, which reads
        back as "received" — fold it into the matching handed-off send (same
        channel + text, within the window) and mark that send radio-echoed.
        That proves the radio took the packet and uplinked it — NOT that it
        reached the air (the uplink can precede TX) and never delivery.
        A legacy (id-less) echo carries NO rx SNR/RSSI (the radio never
        received it); a node HEARD over the air always does, so a neighbour
        repeating the same text is never swallowed.
    Matching is on stored facts only; an unmatched row is always kept.
    Measured 10-21: 32 send/echo pairs, max gap 1 s.

    BIC-2 (INBOX-T F1, 2026-11-14): when a received row carries the radio's
    packet id, the id DECIDES — it pairs only with the send that owns that
    id, never with a send of the same text (a stranger repeating my words is
    a real message). Bounded by the heard-by window (``JOIN_AFTER_S``, one
    constant with ``inbox_heard``): a 32-bit id match an hour later is not
    proof. The text/time match survives only for rows stored before ids.
    ⚠️ An id-matched copy WITH rx stats (my packet relayed back and uplinked
    by another gateway) also folds — it IS my packet; "heard over the air"
    is the heard-by legs' state (BIC-2 step 2), not this fold's (review r1 F3).

    (a) and (b) now share ONE fallback rule (the era cutoff below): a row
    carrying an id is never pre-era, so a one-sided id never text-folds in
    either step (closes review r1 F6's asymmetry).
    """
    rows = [m for m in messages if m.get("network") == "meshtastic"]
    when = {id(m): _epoch(m.get("timestamp")) for m in rows}

    # THE ERA CUTOFF (review r3, operator 11-14): the text/time match may
    # fold ONLY rows stored before this store began keeping packet ids —
    # judged by row id (monotonic), never the wall clock (hfm #6). A row with
    # no id stored AFTER that point never folds by text: a duplicate is
    # shown, a message is never hidden. Third finding of one kind (r1 F1,
    # r2 MED, r3 MED) — the property test in test_inbox_packet_id_fold is
    # the gate. Gap (accepted): a read set with NO id'd row at all is all
    # "pre-era" — a box that never stored an id keeps the old match.
    # Review r4: the era is the STORE's first RECEIVED row with an id
    # (``messaging.first_received_id_row``, passed by read_inbox) — never the
    # read window (it slid: older id'd rows fall out of the newest-500 and
    # post-era rows turned "pre-era"), never an OUTGOING id (sends kept ids
    # from 11-08, received rows only from 11-14 20:16). The read-set value is
    # only the pure-caller fallback. ``inf`` = no received id yet (all
    # pre-era); ``0`` = era unknown (nothing text-folds).
    if era is None:
        ided = [m.get("id") for m in rows
                if m.get("packet_id") is not None and m.get("id") is not None
                and m.get("from_id") != "local"]
        era = min(ided) if ided else float("inf")

    def pre_era(m):
        # THE invariant: a row is hidden by TEXT only if it is pre-era itself
        return m.get("id") is not None and m.get("id") < era

    def order(m):
        return (when[id(m)] is None, when[id(m)] or 0, m.get("id") or 0)

    def near(a, b, window=ECHO_WINDOW_S):
        ta, tb = when[id(a)], when[id(b)]
        return ta is not None and tb is not None and abs(ta - tb) <= window

    def same_packet_time(a, b):
        return near(a, b, JOIN_AFTER_S)

    def twin(a, b):
        """(a) same sender + text already keyed: two legs of ONE packet?"""
        pa, pb = a.get("packet_id"), b.get("packet_id")      # b = the copy hidden
        if pa is not None and pb is not None:
            return pa == pb and same_packet_time(a, b)   # bounded like (b)/(c) — r2
        # an id'd copy is never pre-era (the era IS the first received id'd
        # row), so only an id-less, pre-era copy can be dropped by text
        return pre_era(b) and near(a, b)

    def echo_of(send, rx):
        """(b) is ``rx`` my radio's copy of ``send``? The wire id decides."""
        ps, pr = send.get("packet_id"), rx.get("packet_id")
        if pr is not None:
            # an id'd received row is hidden ONLY by its own send's id (an
            # id-less TUI send's id'd echo shows twice — a duplicate, r2)
            return ps == pr and same_packet_time(send, rx)
        # an id-less received row: text match ONLY when it is pre-era (r2/r3
        # MED: an id-less stranger stored after the era is never hidden). Its
        # send may carry an id — the transitional pairs of r4 F2.
        return (pre_era(rx) and rx.get("snr") is None and rx.get("rssi") is None
                and near(send, rx))

    by_sender: Dict[Tuple[Any, Any], List[Dict[str, Any]]] = {}
    sends: Dict[Tuple[Any, Any], List[Dict[str, Any]]] = {}
    for m in rows:
        by_sender.setdefault((m.get("from_id"), m.get("content")), []).append(m)
        if _maybe_out(m) and m.get("to_id") in BROADCAST_IDS:
            sends.setdefault((m.get("channel"), m.get("content")), []).append(m)

    drop = set()
    for m in rows:
        if m.get("from_id") == "local" or m.get("to_id") != "":
            continue
        if any(o is not m and o.get("to_id") != "" and twin(o, m)
               for o in by_sender[(m.get("from_id"), m.get("content"))]):
            drop.add(id(m))

    # (c) one packet stored twice (operator 11-14: "Oops doubled", rows
    # 6089/6090 — this radio's own text from another client, two copies
    # 2-8 s apart): the same SENDER + packet id is one message. A packet id
    # is unique per sender, not per mesh; a row with no id is never merged
    # (a real resend and a storage double look identical without one).
    # Review r1: same TEXT and inside the heard window too (a rebooted node
    # can reuse an id for another message, F5); the kept copy is the one
    # with rx evidence, then the first stored (F7).
    def better(a, b):
        ev = lambda r: r.get("snr") is not None or r.get("rssi") is not None
        if ev(a) != ev(b):
            return a if ev(a) else b
        return a if (a.get("id") or 0) <= (b.get("id") or 0) else b

    # Oldest first, each group ANCHORED at its first copy (the window never
    # slides with the winner): the result is a function of the row SET, not
    # the order the store returned it (review r2).
    cand = sorted((m for m in rows if id(m) not in drop
                   and m.get("from_id") != "local"
                   and m.get("packet_id") is not None),
                  key=order)
    kept: Dict[Tuple[Any, int, Any], List[List[Dict[str, Any]]]] = {}
    for m in cand:
        groups = kept.setdefault((m.get("from_id"), m.get("packet_id"), m.get("content")), [])
        for g in groups:                       # g = [anchor, winner]
            if same_packet_time(g[0], m):
                win = better(g[1], m)
                drop.add(id(m) if win is g[1] else id(g[1]))
                g[1] = win
                break
        else:
            groups.append([m, m])

    # oldest first on both sides: which echo pairs with which send is a
    # function of the row SET, not the store's return order (review r3)
    echoed, used = set(), set()
    for m in sorted(rows, key=order):
        if (id(m) in drop or m.get("from_id") == "local"
                or m.get("to_id") not in BROADCAST_IDS):
            continue
        for o in sorted(sends.get((m.get("channel"), m.get("content")), ()), key=order):
            if id(o) not in used and echo_of(o, m):
                echoed.add(id(m))
                used.add(id(o))
                break
    # (d) a DM's own uplink echo (BIC-2 known issue #2, 12-08 drill: row
    # 10574 "!6201ce25 -> !851a9fe7" beside its send 10573 became a thread
    # with this box's own radio). The id DECIDES, as in (b): same packet id +
    # same destination + same text, inside the heard window. No text-only
    # fallback -- DM sends carry ids since 11-08 -- so an id-less row is
    # never hidden.
    dm_sends: Dict[Tuple[Any, int, Any], List[Dict[str, Any]]] = {}
    for m in rows:
        if (_maybe_out(m) and m.get("to_id") not in BROADCAST_IDS
                and m.get("packet_id") is not None):
            k = (_canonical_node(m.get("to_id")), m.get("packet_id"), m.get("content"))
            dm_sends.setdefault(k, []).append(m)
    for m in sorted(rows, key=order):
        if (id(m) in drop or id(m) in echoed or m.get("from_id") == "local"
                or m.get("to_id") in BROADCAST_IDS or m.get("packet_id") is None):
            continue
        k = (_canonical_node(m.get("to_id")), m.get("packet_id"), m.get("content"))
        for o in sorted(dm_sends.get(k, ()), key=order):
            if id(o) not in used and same_packet_time(o, m):
                echoed.add(id(m))
                used.add(id(o))
                break
    out = []
    for m in messages:
        if id(m) in drop or id(m) in echoed:
            continue
        out.append(dict(m, _radio_echo=True) if id(m) in used else m)
    return out


def build_threads(messages: List[Dict[str, Any]],
                  era: Optional[float] = None) -> List[Dict[str, Any]]:
    """Group stored rows into conversations, newest conversation first.
    ``era``: the store's first received id'd row (see ``_fold_duplicates``)."""
    threads: Dict[str, Dict[str, Any]] = {}
    for msg in _fold_duplicates(messages, era):
        key, kind, partner, channel = _thread_key(msg)
        t = threads.get(key)
        if t is None:
            network = msg.get("network") or "unknown"
            can_send = network == "meshtastic"
            t = threads[key] = {
                "key": key, "network": network, "kind": kind,
                "partner": partner, "channel": channel,
                "can_send": can_send,
                "send_blocked_reason": None if can_send else (
                    RNS_SEND_BLOCKED if network == "rns"
                    else f"Sending on {network} is not supported from the inbox."),
                "messages": [],
            }
        t["messages"].append({
            "id": msg.get("id"),
            "ts": _utc(msg.get("timestamp")),
            "direction": "out" if msg.get("from_id") == "local" else "in",
            "from_id": msg.get("from_id"),
            "content": msg.get("content", ""),
            "snr": msg.get("snr"),
            "rssi": msg.get("rssi"),
            "state": _state(msg),
            # the radio's id — the one wire fact a heard-by join keys on
            "packet_id": msg.get("packet_id"),
        })
    out = []
    for t in threads.values():
        t["messages"].sort(key=lambda m: (m["ts"] or "", m["id"] or 0))
        last = t["messages"][-1]
        t["last_ts"] = last["ts"]
        t["preview"] = last["content"][:80]
        t["count"] = len(t["messages"])
        out.append(t)
    out.sort(key=lambda t: t["last_ts"] or "", reverse=True)
    return out


def read_inbox(limit: int = 500) -> Dict[str, Any]:
    """Tri-state read: ``ok`` with threads, or ``unavailable`` with the reason."""
    try:
        result = messaging.get_messages(limit=limit, network="all")
    except Exception as e:  # the store itself raised — still unobservable, not empty
        logger.warning("inbox: message store raised: %s", e)
        return {"state": "unavailable", "error": f"message store error: {e}"}
    if not result.success:
        return {"state": "unavailable", "error": result.message}
    rows = (result.data or {}).get("messages", [])
    era_error = None
    try:
        first = messaging.first_received_id_row()
        era = float("inf") if first is None else first
    except Exception as e:   # unknown era → fold nothing by text (a duplicate, never a hide)
        logger.warning("inbox: era unreadable, text fold off: %s", e)
        era, era_error = 0, f"era unreadable: {e}"
    threads = build_threads(rows, era=era)
    heard_error = _attach_heard(threads)
    dm_witness, delivery_error = _attach_delivery(threads)
    # hfm #9 witness: sends whose verdict aged out of a box's ring before
    # any read kept it (the "freeze on read" gap, operator 11-23)
    shown = sum(t["count"] for t in threads)
    rx = _rx_coverage()
    unseen = _unseen(rx)
    # message_count = rows read from the store; folded = second copies of one
    # packet (radio echo / encrypted leg) not shown as their own messages
    return {"state": "ok", "threads": threads, "message_count": len(rows),
            "shown_count": shown, "folded_count": len(rows) - shown,
            "rx": rx, **({"unseen": unseen} if unseen is not None else {}),
            **({"era_error": era_error} if era_error else {}),
            **({"heard_error": heard_error} if heard_error else {}),
            "dm_witness": dm_witness,
            **({"delivery_error": delivery_error} if delivery_error else {})}


#: The witness line names channels seen on the broker this recently (Q19).
DM_CHANNELS_RECENT_S = 30 * 60


def _dm_sends(threads: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """(thread, message) for every outbound Meshtastic DM the radio took."""
    return [(t, m) for t in threads
            if t.get("network") == "meshtastic" and t.get("kind") == "dm"
            for m in t["messages"]
            if m.get("direction") == "out" and m.get("packet_id") is not None
            and m.get("state") in ("handed_off", "radio_echo", UNKNOWN)]


#: Seam for THIS box's meshtasticd journal (the radio's own refusal lines);
#: tests/conftest.py fences it off so no test reads the live journal.
_dm_journal_runner = subprocess.run
#: A refusal line belongs to a send only when stamped this close after it:
#: the radio refuses at once (ids are reused over days; r-series: never lend
#: one packet's evidence to another).
REFUSAL_AFTER_S = 120
#: r1 #3: the page polls; one journal read serves every poll inside this
#: window (a refusal is logged at send time, so it shows within this long).
#: MEASURED 12-10 on the manager box: a 6 h read is ~0.06 s, ~4.9k lines.
REFUSAL_MEMO_S = 30
_refusal_memo: Dict[str, Any] = {}


def _reset_refusal_memo() -> None:
    _refusal_memo.clear()


def _dm_refusals(rows, now: float) -> Tuple[Dict[int, int], Optional[str]]:
    """{message id: err} for DMs our OWN radio refused to send, read from its
    journal by packet id (BIC-2 known issue #1, 12-08 drill). ``rows`` =
    [(message, sent_epoch)]. Unreadable -> ({}, why): never an empty "none
    refused" (hfm #1)."""
    from utils import box_truth_rx
    from utils.dm_delivery import REPLY_SLOP_S
    since = min(sent for _, sent in rows) - REPLY_SLOP_S
    from utils.dm_delivery import REFUSAL_NAMES
    memo = dict(_refusal_memo)      # one snapshot: a concurrent refill never tears it
    # reuse only a read that started no later and is young by THIS clock; a
    # clock that went backward drops it (hfm #6)
    if (memo and memo["since"] <= since and 0 <= now - memo["at"] < REFUSAL_MEMO_S):
        lines, why = memo["lines"], memo["why"]
    else:
        lines, _cursor, why = box_truth_rx.read_dm_journal(
            _dm_journal_runner, since=since, now=now)
        if lines is not None:
            # Fable r2 #3 (hfm #2): a READABLE journal that does not reach
            # back to the send is not coverage -- ONE reader decides, the
            # same one channel_feed_dark uses (utils.journal_coverage)
            try:
                covered, cov_why = _journal_coverage(max(0.0, now - since))
            except Exception as e:      # r3 nit 7: never discards a found line
                covered, cov_why = None, f"{type(e).__name__}: {e}"
            if covered is None:         # r3 nit 5: unobservable is not "short"
                why = f"— coverage unknown ({cov_why})"
            elif covered is not True:
                why = f"do not reach back to the send ({cov_why})"
        elif why:
            why = f"could not be read ({why})"
        _refusal_memo.clear()
        _refusal_memo.update(since=since, at=now, lines=lines, why=why)
    if lines is None:
        return {}, why or "could not be read (journal unreadable)"
    out: Dict[int, int] = {}
    for m, sent in rows:
        errs = [ln.err for ln in lines
                if ln.kind == "alloc_err" and ln.packet_id == m["packet_id"]
                and sent - REPLY_SLOP_S <= ln.t <= sent + REFUSAL_AFTER_S]
        if errs:
            # Fable r2 #1: the measured code wins whatever the line order
            known = [e for e in errs if e in REFUSAL_NAMES]
            out[m["id"]] = known[0] if known else errs[0]
    # a found refusal is real even on a partial journal; ``why`` names what
    # the rest could not see
    return out, why


def _journal_coverage(window_s: float):
    """Seam (tests/conftest fences it): is this box's journal unbroken back
    ``window_s``? (verdict, reason) from ``utils.journal_coverage``."""
    from utils.journal_coverage import journal_coverage
    return journal_coverage(window_s)


def _delivery(state: str, detail: str, *, kept: bool, reason: str = "", said_by: str = "",
              why: str = "", latency_s=None, late: bool = False, sent_n: int = 0,
              hints=(), origin: str = "") -> Dict[str, Any]:
    """THE one shape of a row's ``delivery`` (Fable r5 #7): live, kept and
    unjudgeable rows carry the same keys."""
    return {"state": state, "detail": detail, "reason": reason, "said_by": said_by,
            "why": why, "latency_s": latency_s, "late": late, "sent_n": sent_n,
            "kept": kept, "hints": list(hints), "origin": origin}


def _verdict_dict(v, kept: bool) -> Dict[str, Any]:
    return _delivery(v.state, v.detail, kept=kept, reason=v.reason, said_by=v.said_by,
                     why=v.why, latency_s=v.latency_s, late=v.late, sent_n=v.sent_n,
                     hints=v.hints, origin=v.origin)


def _attach_delivery(threads: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Optional[str]]:
    """BIC-2 DM slice 1: every outbound DM with a radio id carries
    ``delivery`` -- exactly ONE of ``dm_delivery.ROW_STATES`` (design §1 +
    §4b). Settled verdicts come from the store (kept across a map restart);
    the rest are judged now from this process's ``/e/`` witness, the ONE
    source (operator 11-25: radio-log hints cut from slice 1). A failure of
    any witness is said on the row and in ``delivery_error``, never a 503 and
    never an absent field (hfm #1, #9). Returns (witness line, error)."""
    from commands import messaging as store
    from utils import dm_ack_witness, dm_delivery as dd, own_radio
    now = time.time()
    errors: List[str] = []
    sends = _dm_sends(threads)
    kept: Dict[int, Dict[str, Any]] = {}
    kept_why = None
    if sends:
        try:
            kept, refused = store.kept_dm([(m["id"], m["packet_id"]) for _, m in sends])
            if refused:
                errors.append(f"{refused} kept delivery row(s) refused")
        except Exception as e:
            logger.warning("inbox: kept DM verdicts unreadable: %s", e)
            errors.append(f"kept DM verdicts unreadable: {type(e).__name__}: {e}")
            kept_why = "kept verdicts unreadable (a settled answer may be hidden)"
    # r5 #1: this box's own radio id AS STAMPED AT SEND (the origin seam's
    # first source); unreadable -> every row's origin is unknown, said
    origins: Dict[int, Any] = {}
    if sends:
        try:
            origins = store.dm_origins([(m["id"], m["packet_id"]) for _, m in sends])
            bad = sum(1 for v in origins.values() if v == dd.OWN_UNREADABLE)
            if bad:
                errors.append(f"{bad} DM origin row(s) unreadable (those rows never settle)")
        except Exception as e:
            logger.warning("inbox: DM origins unreadable: %s", e)
            errors.append(f"DM origins unreadable: {type(e).__name__}: {e}")
            origins = {m["id"]: dd.OWN_UNREADABLE for _, m in sends}
    # r7 #5: the witness snapshot is taken AFTER the store reads, so a racing
    # reader never judges an older ring against a newer store
    snap = dm_ack_witness.get_witness().snapshot(now=now)
    todo = []
    refuted = []
    contradicted = []
    tx_from = snap.get("tx_from") or {}
    # slice 2 corroboration: this box's own DM headers are evidence for or
    # against the configured own id (garbage / absent = no evidence)
    own_radio.observe_own_headers(
        [(m["packet_id"], tx_from.get(m["packet_id"])) for _, m in sends], now=now)
    for t, m in sends:
        k = kept.get(m["id"])
        og = dd.dm_origin(t.get("partner"), origins.get(m["id"]), tx_from.get(m["packet_id"]))
        if (k is not None and og.state in (dd.ORIGIN_SELF, dd.ORIGIN_CONFLICT)
                and (k["state"] == dd.ROW_DELIVERED
                     or k.get("said_by") in dd.TERMINAL_SAID_BY)
                # Fable r2 #2: our radio's refusal never depended on the
                # origin -- refuting it looped drop/re-keep, then lost it
                and k.get("said_by") != dd.REFUSED_BY):
            # r6 #6 / r7 #6: a kept delivered -- or a failure "said by the
            # destination" -- the seam now refutes is dropped, logged,
            # counted, and judged live
            refuted.append((m["id"], m["packet_id"]))
            k = None
        sent_k = _epoch(m.get("ts")) if k is not None else None
        if (k is not None and k.get("said_by") == dd.REFUSED_BY and sent_k is not None
                and dd.ring_saw_it_leave(sent_k, m["packet_id"], snap["replies"],
                                         snap["tx"].get(m["packet_id"], 0),
                                         header_seen=dd.header_is_ours(
                                             tx_from.get(m["packet_id"]),
                                             origins.get(m["id"])))):
            # Fable r3 #1: the ring now shows this DM LEFT -- a kept refusal
            # never outranks it; dropped and judged live
            contradicted.append((m["id"], m["packet_id"]))
            k = None
        if k is not None:
            late = (k.get("latency_s") is not None
                    and dd.WAITING_S < k["latency_s"] <= dd.REPLY_MAX_S)
            m["delivery"] = _delivery(k["state"], k["detail"], kept=True, reason=k["reason"],
                                      said_by=k["said_by"], latency_s=k["latency_s"],
                                      late=late, sent_n=k["sent_n"], origin=og.state)
            # Only DELIVERED is final. A kept failure -- even the
            # destination's own NAK -- is re-judged live, and the
            # destination's later ack replaces it (operator 11-25, r3 #8) --
            # our radio's kept refusal too (r1 #2), without a journal re-read.
            if k["state"] != dd.ROW_FAILED:
                continue
        sent = _epoch(m.get("ts"))
        if sent is None:
            if "delivery" in m:
                continue
            m["delivery"] = _delivery(dd.ROW_NO_ACK, "no ack seen: send time unreadable",
                                      kept=False, why="send time unreadable")
            continue
        todo.append((t, m, sent))
    _, unreadable, untested = _key_states(snap, now)
    refusals: Dict[int, int] = {}
    refusals_why = None
    # r1 #3/#4: the journal is asked only for sends it can still hold
    # (``DM_READ_MAX_S``) whose refusal is not already kept; an older send
    # is SAID unchecked, never read as "not refused"
    from utils.box_truth_rx import DM_READ_MAX_S
    checkable, unchecked = [], set()
    for _, m, sent in todo:
        if (m.get("delivery") or {}).get("said_by") == dd.REFUSED_BY:
            continue
        if sent < now - DM_READ_MAX_S:
            unchecked.add(m["id"])
        else:
            checkable.append((m, sent))
    if checkable:
        try:
            refusals, refusals_why = _dm_refusals(checkable, now)
        except Exception as e:      # a witness failure is said, never a 503
            logger.warning("inbox: radio refusal lines unreadable: %s", e)
            refusals_why = f"could not be read ({type(e).__name__}: {e})"
        if refusals_why:
            errors.append(f"our radio's refusal lines {refusals_why}")
    keep = []
    for t, m, sent in todo:
        v = dd.row_verdict(dd.Send(sent, m["packet_id"], t.get("partner"),
                                   sender=(snap.get("tx_from") or {}).get(m["packet_id"]),
                                   own=origins.get(m["id"])),
                           snap["replies"], snap["witness"],
                           tx_seen=snap["tx"].get(m["packet_id"], 0), now=now,
                           refused=refusals.get(m["id"]))
        if "delivery" in m and not (v.state == dd.ROW_DELIVERED or (
                v.state == dd.ROW_FAILED and v.said_by in dd.TERMINAL_SAID_BY
                # Fable r4 #2: a kept failure anyone on the mesh said is proof
                # the DM LEFT -- our radio's refusal line never replaces it
                and v.said_by != dd.REFUSED_BY
                and m["delivery"].get("said_by") not in dd.TERMINAL_SAID_BY)):
            # a kept failure stands until something outranks it; its tail
            # (hints, "sent N×") is the LIVE one, never frozen (r4 #5)
            k = m["delivery"]
            k["sent_n"] = max(k.get("sent_n") or 0, v.sent_n)
            k["hints"] = list(v.hints)
            k["detail"] += "".join(f" · {h}" for h in v.hints) + dd.sent_suffix(k["sent_n"])
            continue
        d = _verdict_dict(v, kept=False)
        if v.state not in dd.ROW_FINAL_STATES:
            if kept_why:
                d["detail"] += f" · {kept_why}"
            if m["id"] in unchecked:
                d["detail"] += (" · our radio's refusal lines not checked (sent more "
                                f"than {DM_READ_MAX_S // 3600} h ago)")
            elif refusals_why and v.state != dd.ROW_WAITING:
                # not "unreadable here": that phrase is the channel-key note's
                d["detail"] += f" · our radio's refusal lines {refusals_why}"
            if unreadable and v.state != dd.ROW_WAITING and snap["witness"].since is not None:
                # Q6, Fable r2 #4: an ack on a channel this box cannot open
                for why, names in _unreadable_groups(snap, unreadable):
                    d["detail"] += (f" · acks on {', '.join(names)} are unreadable "
                                    f"here ({why})")
            if untested and v.state != dd.ROW_WAITING and snap["witness"].since is not None:
                for why, names in _untested_groups(snap, now, untested):
                    d["detail"] += (f" · acks on {', '.join(names)} cannot be checked "
                                    f"yet ({why})")
        m["delivery"] = d
        # r5 #1: any doubt about the origin keeps nothing
        if v.state in dd.ROW_FINAL_STATES and (v.origin in dd.KEEPABLE_ORIGINS
                                               or v.said_by == dd.REFUSED_BY):
            # the store keeps the bare verdict; the tail is rebuilt live
            keep.append((m["id"], m["packet_id"], {**d, "detail": v.base or v.detail}))
    if refuted:
        logger.warning("inbox: %d kept DM verdict(s) refuted by the origin seam "
                       "(self-DM or disagreeing sources): %s", len(refuted), refuted)
        try:
            n = store.drop_dm_kept(refuted)
            for key in refuted:
                _REFUTED[key] = now
            errors.append(f"{n} kept delivery row(s) refuted by the origin "
                          "(a DM to this box's own radio, or disagreeing sources) — dropped")
        except Exception as e:
            logger.warning("inbox: refuted DM verdicts not dropped: %s", e)
            errors.append(f"{len(refuted)} kept delivery row(s) refuted by the origin but "
                          f"not dropped: {type(e).__name__}: {e}")
    if contradicted:
        logger.warning("inbox: %d kept refusal(s) contradicted by the ack ring: %s",
                       len(contradicted), contradicted)
        try:
            n = store.drop_dm_kept(contradicted)
            errors.append(f"{n} kept refusal(s) contradicted by the ack ring (the DM "
                          "left) — dropped")
        except Exception as e:
            logger.warning("inbox: contradicted refusals not dropped: %s", e)
            errors.append(f"{len(contradicted)} kept refusal(s) contradicted by the ack "
                          f"ring but not dropped: {type(e).__name__}: {e}")
    if keep:
        try:
            store.keep_dm(keep, now=now)
        except Exception as e:
            logger.warning("inbox: DM verdicts not kept: %s", e)
            errors.append(f"DM verdicts not kept: {type(e).__name__}: {e}")
    late_acks = sum(1 for _, m in sends if (m.get("delivery") or {}).get("late"))
    return _witness_line(snap, now, late_acks, own_radio.resolve_own(now, fresh=False)), \
        ("; ".join(errors) or None)


#: The PKI topic carries DM BODIES (curve25519), never a channel-keyed ack:
#: not "unreadable" for ack purposes (measured 11-25: every ack decrypted
#: with the default key, n=6).
PKI_TOPIC = "PKI"



#: a channel seen, but the key not yet tried or proven there (never a cause)
UNTESTED_WHY = "nothing seen there yet that proves or refutes the key"

#: the witness tried the DEFAULT key there and nothing opened, and this
#: radio's own channel keys were NOT read here (``own_channel_keys`` UNREAD:
#: no connection to this box's radio read them, or the reading aged out).
#: It measures the WITNESS's key list, never what the radio holds (operator
#: 11-29: moc1 holds the meshforge key; the line said "key not held").
NOT_OPENED_WHY = ("the default key did not open what it tried there — this "
                  "radio's channel keys were not read here, so the witness "
                  "could try only the default key")
#: step 2 (operator 11-29): what was tried there, by ``key_src`` state
OWN_NOT_OPENED_WHY = "this radio's own key for that name did not open what it tried there"
NOT_HELD_WHY = ("this radio holds no channel by that name, and the default key "
                "did not open what it tried there")
#: r1 I1: a channel this radio runs with encryption OFF is tried as its
#: plaintext (the firmware sends the Data bytes unencrypted); this is what
#: did not parse -- never a claim that the traffic was "encrypted"
OWN_CLEAR_NOT_OPENED_WHY = ("this radio runs that channel with encryption off, "
                            "and what arrived there did not read as its plain packets")


def _fresh(ts: float, now: float) -> bool:
    """Key stamps from the witness are AGE-CORRECT (monotonic age, r3), so
    ``now - ts`` is real elapsed time; a wall step moves neither side."""
    return now - ts <= DM_CHANNELS_RECENT_S


def _recent(d: Dict[str, float], now: float) -> List[str]:
    return sorted(c for c, ts in (d or {}).items() if _fresh(ts, now))


def _visible_channels(snap: Dict[str, Any], now: float) -> List[str]:
    """Channels whose key is PROVEN here recently: a directed packet opened,
    or ``BCAST_PROOF_N`` distinct broadcasts opened with a known portnum."""
    from utils.dm_ack_witness import BCAST_PROOF_N
    proven = set(_recent(snap.get("decrypted") or {}, now))
    for c, ts in (snap.get("bcast_opens") or {}).items():
        if sum(1 for x in ts if _fresh(x, now)) >= BCAST_PROOF_N:
            proven.add(c)
    return sorted(proven)


def _key_states(snap: Dict[str, Any], now: float) -> Tuple[List[str], List[str], List[str]]:
    """THE one three-state reading of each recently seen channel (measured
    11-28, hfm #2): (visible, unreadable, not yet tested). "Unreadable"
    needs the witness's key TRIED there and failing (it tries only the
    default key -- ``NOT_OPENED_WHY``); seen with nothing tried -- or too
    few opens to prove it -- is untested, never a missing key."""
    visible = _visible_channels(snap, now)
    # r1 #1: a channel name is not a key -- any recent open beside a
    # failure is MIXED evidence (untested), never "unreadable"
    # r2 #1: a record born just after an eviction may have lost its proof
    lost = {c for c, until in (snap.get("history_lost") or {}).items()
            if until is None or now <= until}
    # r4 #1: an open this box could not judge is still an open
    tried_failed = (set(_recent(snap.get("failed") or {}, now))
                    - set(_recent(snap.get("opened") or {}, now))
                    - set(_recent(snap.get("unjudged") or {}, now)) - lost)
    rest = [c for c in _recent(snap.get("channels") or {}, now)
            if c not in visible and c != PKI_TOPIC]
    return (visible, [c for c in rest if c in tried_failed],
            [c for c in rest if c not in tried_failed])


def _unread_keys_why(snap: Dict[str, Any]) -> str:
    """NOT_OPENED_WHY plus WHY this radio's keys were not read -- from the
    registry's own status, counts and age only (never a key)."""
    from utils import own_channel_keys as ock
    st = snap.get("own_keys") or {}
    state = st.get("state")
    fault = st.get("fault")
    age = st.get("age_s")
    if fault in ock.FAULTS:
        when = f"the last read failed — {fault}"
    elif state == "stale" and isinstance(age, (int, float)) and age >= 0:
        when = f"last read {int(age // 60)} min ago, too old to use"
    elif state == "never":
        when = "no connection here has read them"
    elif state == "fresh":
        # tried while unread; a reading arrived since -- the next envelope
        # there is tried with them (and drops this evidence)
        when = "they were read after this was tried"
    else:
        when = "their reading is unavailable"
    return f"{NOT_OPENED_WHY} ({when})"


def _own_keys_segment(snap: Dict[str, Any]) -> str:
    """What the witness knows of THIS radio's channel keys, said on the line
    (the feature is visible in the app, not only in a cause). COUNTS and AGE
    only -- never a channel name beside a key, never open fault text.
    "" only for a snapshot with no ``own_keys`` at all (hand-built test
    shapes; a real witness always carries it, ``_own_keys_status``)."""
    if "own_keys" not in snap:
        return ""
    from utils import own_channel_keys as ock
    st = snap.get("own_keys") or {}
    state, age, n = st.get("state"), st.get("age_s"), st.get("channels")
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0  # noqa: E731
    head = "this radio's channel keys: "
    if state == "fresh" and num(age) and num(n):
        seg = head + f"read {int(age // 60)} min ago ({int(n)} channel name(s))"
    elif state == "stale" and num(age):
        seg = head + (f"last read {int(age // 60)} min ago, too old to use — only "
                      "the default key is tried")
    elif state == "never":
        seg = head + "not read here — only the default key is tried"
    else:
        seg = head + "reading unavailable — only the default key is tried"
    fault = st.get("fault")
    if fault in ock.FAULTS:
        seg += f"; the last re-read failed — {fault}"
    return seg


def _unreadable_groups(snap: Dict[str, Any], unreadable: List[str]) -> List[Tuple[str, List[str]]]:
    """[(cause, channels)] -- THE one reading of why each unreadable channel
    did not open, by WHAT was tried there (``key_src``, step 2). With decode
    faults seen the cause is UNKNOWN for all of them (r5 #4 / r6 #3)."""
    if not unreadable:
        return []
    n = (snap.get("counts") or {}).get("decode_error") or 0
    if n:
        return [(f"cause unknown — {n} decode fault(s) seen", list(unreadable))]
    from utils import own_channel_keys as ock
    src = snap.get("key_src") or {}
    order = [(OWN_NOT_OPENED_WHY, lambda c: src.get(c) == ock.OWN),
             (OWN_CLEAR_NOT_OPENED_WHY, lambda c: src.get(c) == ock.OWN_NO_CRYPTO),
             (NOT_HELD_WHY, lambda c: src.get(c) == ock.NOT_HELD),
             # UNREAD, or a state this reader does not know -- the default
             # key was what ran, so the old, measured sentence stands
             (_unread_keys_why(snap), lambda c: True)]
    groups: List[Tuple[str, List[str]]] = []
    left = list(unreadable)
    for why, test in order:
        hit = [c for c in left if test(c)]
        if hit:
            groups.append((why, hit))
            left = [c for c in left if c not in hit]
    return groups


def _untested_groups(snap: Dict[str, Any], now: float, untested: List[str],
                     fault_said: bool = False) -> List[Tuple[str, List[str]]]:
    """[(reason, channels)] -- each untested channel under its REAL reason
    (r3 #4): evidence possibly evicted, mixed evidence, or nothing yet."""
    lost = {c for c, until in (snap.get("history_lost") or {}).items()
            if until is None or now <= until}
    opened = set(_recent(snap.get("opened") or {}, now))
    failed = set(_recent(snap.get("failed") or {}, now))
    unjudged = set(_recent(snap.get("unjudged") or {}, now))
    n_ev = (snap.get("counts") or {}).get("channel_evicted") or 0
    plain = "cause unknown, see above" if fault_said else _untested_why(snap)
    order = [(f"evidence for this name may have been dropped — {n_ev} channel "
              "record(s) evicted for room", lambda c: c in lost),
             # r6 N2: no directed open here (that is visible), so the open is
             # at most one broadcast -- a wrong key's chance open fits too
             ("some traffic here opened and some did not — two keys under one "
              "name, or a wrong key's chance open",
              lambda c: c in opened and c in failed),
             (_unjudged_why(snap), lambda c: c in unjudged),
             (plain, lambda c: True)]
    groups: List[Tuple[str, List[str]]] = []
    left = list(untested)
    for why, test in order:
        hit = [c for c in left if test(c)]
        if hit:
            groups.append((why, hit))
            left = [c for c in left if c not in hit]
    return groups


def _unjudged_why(snap: Dict[str, Any]) -> str:
    """r5 F4/F5: an unjudged open is SAID as what it is. It may be wrong-key
    noise (never "the key opened traffic"); a missing PortNum table is named
    as that, never as "an unknown app" (``portnum_check_error`` counts it)."""
    if (snap.get("counts") or {}).get("portnum_check_error"):
        what = ("this box cannot check app types (its PortNum table is "
                "unavailable)")
    else:
        what = "an app type this box does not know, or no packet id"
    return (f"something opened here that this box cannot judge — {what}; "
            "a wrong key can also do this, so it is not counted as proof")


def _untested_why(snap: Dict[str, Any]) -> str:
    """Same rule as ``_unreadable_cause``: with decode faults seen, the
    reason is UNKNOWN, never asserted (r6 #3)."""
    n = (snap.get("counts") or {}).get("decode_error") or 0
    return f"cause unknown — {n} decode fault(s) seen" if n else UNTESTED_WHY


def _witness_line(snap: Dict[str, Any], now: float, late_acks: int,
                  own: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Q19: name what the witness covers, MEASURED, three-state through
    ``_key_states``: visible = a directed open, or ``BCAST_PROOF_N`` distinct
    known-portnum broadcast opens (``_visible_channels``); unreadable =
    the default key tried and failed with no open (``NOT_OPENED_WHY``);
    otherwise not yet tested (Fable r2 #4 --
    "seen" was presence, not function; 11-28 r1)."""
    w = snap["witness"]
    visible, unreadable, untested = _key_states(snap, now)
    mins = DM_CHANNELS_RECENT_S // 60
    if w.since is None:
        line = f"DM acks: not visible — {w.why}"
    elif visible:
        line = f"DM acks visible on: {', '.join(visible)} — decrypted here in the last {mins} min"
    else:
        # r6 N1: never "nothing decrypted" beside an unjudged open
        line = f"DM acks: witness listening, but no channel key proven here in the last {mins} min"
    dec_err = (snap.get("counts") or {}).get("decode_error") or 0
    fault_said = False
    if w.since is not None and unreadable:
        for why, names in _unreadable_groups(snap, unreadable):
            line += f" · seen but unreadable ({why}): {', '.join(names)}"
        fault_said = bool(dec_err)
    elif dec_err:
        line += f" · {dec_err} decode fault(s) seen (cause unknown)"
        fault_said = True
    if w.since is not None and untested:
        # r1 nit: the decode-fault cause is said ONCE per line
        for why, names in _untested_groups(snap, now, untested, fault_said):
            line += f" · not yet tested here: {', '.join(names)} ({why})"
    if _REFUTED:
        line += (f" · {len(_REFUTED)} kept verdict(s) refuted by the origin and dropped "
                 "since the map started (see the map log)")
    keys_seg = _own_keys_segment(snap)
    if keys_seg:
        line += f" · {keys_seg}"
    own = own or {}
    num = own.get("num")
    # r4 #1: what rules out a DM to this box's own radio, said; slice 2: the
    # source (a connection read, config named beside it) and any refusal
    line += (f" · own radio id: !{num:08x} (from {own.get('source') or 'a connection'})"
             if num is not None else
             " · own radio id: unknown (a DM to it is ruled out only by its uplinked header)")
    if own.get("note"):
        line += f" · ⚠ {own['note']}"
    elif own.get("info"):
        line += f" · {own['info']}"
    dm_reach, dm_line = _dm_reach_view(snap, num)
    # slice 2 fold: "visible" is a MEASURED key state, never "the witness is
    # listening" (moc4/kiai read true at 0 envelopes) -- ``listening`` says that
    return {"acks_visible": bool(visible), "listening": w.since is not None,
            "since": w.since, "why": w.why,
            "dm_reach": dm_reach, "dm_line": dm_line,
            "channels": visible, "unreadable": unreadable, "untested": untested,
            "counts": snap["counts"],
            "late_acks": late_acks, "own_id": None if num is None else f"!{num:08x}",
            "own_id_source": own.get("source") or None, "own_id_note": own.get("note") or None,
            "own_id_info": own.get("info") or None,
            "refuted_kept": len(_REFUTED),
            "line": line}


def _dm_reach_view(snap: Dict[str, Any], own_num: Optional[int]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Inbox slice 2: DMs sent to THIS radio -- the counts and THE sentence
    (``dm_reach.dm_line``). Whether an unpaired packet is in this inbox is
    asked of the STORE, whatever leg filed it (Fable r1 #1). Never raises: a
    fault says unknown for this line only."""
    from utils import dm_reach
    try:
        w = snap["witness"]
        reach = dm_reach.get_reach()
        s = reach.summary(own_num) if own_num is not None else None
        env = (snap.get("counts") or {}).get("envelopes")
        base = (s or {}).get("base_envelopes")
        if type(env) is not int or env < 0:
            env = None
        elif type(base) is int:
            # THIS epoch's envelopes (r1 #4); a base past the lifetime count
            # is a broken reading -- unknown, never the lifetime count (r2)
            env = env - base if 0 <= base <= env else None
        since = ""
        if w.since is not None:
            t0 = datetime.fromtimestamp(w.since)
            # r2 #9: an epoch from another day carries its date
            since = t0.strftime("%H:%M" if t0.date() == datetime.now().date()
                                else "%Y-%m-%d %H:%M")
        missing, store_why, plain_missing = None, "", None
        plain_ids = (s or {}).get("plain_ids") or []
        if s and (s.get("unpaired") or plain_ids):
            try:
                from commands import messaging as store
                have = store.rows_with_packet_ids(
                    [(p, f) for p, f, _ in s.get("unpaired") or []] + list(plain_ids))
                missing = [u for u in s.get("unpaired") or [] if (u[0], u[1]) not in have]
                plain_missing = sum(1 for k in plain_ids if tuple(k) not in have)
            except Exception as e:
                store_why = f"the inbox store could not be read ({type(e).__name__})"
        return s, dm_reach.dm_line(s, listening=w.since is not None, why=w.why,
                                   since=since, own_known=own_num is not None,
                                   envelopes=env, missing=missing, store_why=store_why,
                                   faults=(snap.get("counts") or {}).get("dm_reach_error") or 0,
                                   plain_missing=plain_missing)
    except Exception as e:
        logger.warning("inbox: DM reach line raised: %s", type(e).__name__)
        return None, "DMs to this radio: unknown here."


#: what a send says when the fleet evidence itself could not be read
UNREADABLE_WHY = "fleet evidence unreadable"
HEARD_UNREADABLE = f"heard by: unobservable ({UNREADABLE_WHY})"
#: a kept hearing beside ONE send's judging fault — the fleet evidence read
#: fine; never worded as a fleet-wide failure (r1 nit 1)
SEND_UNJUDGED_WHY = "this send could not be judged (see heard_error)"
#: the per-send exit's own blind line, kept or not (Fable r2 LOW 2)
HEARD_SEND_UNJUDGED = f"heard by: unobservable ({SEND_UNJUDGED_WHY})"


def _attach_heard(threads: List[Dict[str, Any]]) -> Optional[str]:
    """BIC-2 step 3 (INBOX-T F2): every outbound BROADCAST send with a radio
    packet id carries ``heard`` — the fleet's spools judged once for the
    whole read (``inbox_legs``). DMs carry none (their truth is the ack path,
    not hearings); a box with no fleet says it cannot see hearings. A
    failure reading the evidence never 503s the inbox: each send says the
    fleet is unobservable — or, where the store KEPT hearings for it, names
    them beside why it cannot judge now — and the read returns why (hfm #9)."""
    from utils import inbox_legs
    sends = [m for t in threads if t.get("network") == "meshtastic" and t.get("kind") == "channel"
             for m in t["messages"]
             if m.get("direction") == "out" and m.get("packet_id") is not None
             and m.get("state") in ("handed_off", "radio_echo", UNKNOWN)]
    if not sends:
        return None
    now = time.time()
    errors = []
    # BIC-2 11-23: verdicts judged while a box's 24 h ring still covered the
    # send are KEPT in the store and merged back (inbox_heard.merge_frozen) —
    # never re-judged blind. A store that cannot read them says so; the live
    # judgement still shows. Read FIRST, before any exit that cannot judge
    # now (seam 11-24): every such exit goes through ``inbox_legs.blind_heard``
    # so none drops what the store kept (r1 11-24 no list; the damaged-list
    # and per-send exits dropped them until this seam).
    try:
        kept, refused = messaging.kept_heard([(m["id"], m["packet_id"]) for m in sends])
        if refused:
            errors.append(f"{refused} kept heard-by row(s) refused (not a kept hearing)")
    except Exception as e:
        logger.warning("inbox: kept heard-by verdicts unreadable: %s", e)
        kept = None
        errors.append(f"kept heard-by verdicts unreadable: {type(e).__name__}: {e}")

    def blind(m: Dict[str, Any], line: str, why: str) -> Dict[str, Any]:
        # runs inside except handlers: a kept row it cannot read falls back
        # to the exit's blind line and is witnessed — never a dead read (r1 nit 2)
        try:
            return inbox_legs.blind_heard((kept or {}).get(m["id"], []), line=line, why=why)
        except Exception as e:
            logger.warning("inbox: kept heard-by rows unreadable for send %s: %s", m.get("id"), e)
            errors.append(f"send {m.get('id')}: kept heard-by row(s) unreadable: "
                          f"{type(e).__name__}: {e}")
            return {"line": line}

    try:
        sections = inbox_legs.load_sections(now)
    except Exception as e:
        logger.warning("inbox: fleet evidence unreadable: %s", e)
        for m in sends:
            m["heard"] = blind(m, HEARD_UNREADABLE, UNREADABLE_WHY)
        errors.insert(0, f"fleet evidence unreadable: {e}")
        return "; ".join(errors)
    if sections is None:
        # no target list (standalone, or a non-center fleet box): the
        # blindness is SAID on each send (BIC-2 one-box, 11-24); kept
        # hearings still show. Nothing failed → no heard_error of its own.
        for m in sends:
            m["heard"] = blind(m, inbox_legs.NO_FLEET_LINE, inbox_legs.NO_TARGETS)
        return "; ".join(errors) or None
    # cannot_hear (BIC-2, 11-16): the DECLARED segments. Absent file = inert;
    # an unreadable or wrong one = no segments AND the read says why (never a
    # silent "nothing declared").
    from utils import rf_segments
    try:
        decl = rf_segments.load()
    except Exception as e:   # r1 H1: guarded like every other step here; never a dead read
        decl = rf_segments.Declared({}, None,
                                    f"declared segments unreadable ({type(e).__name__})")
    if decl.error:
        logger.warning("inbox: %s", decl.error)
        errors.append(decl.error)
    # r1 M1: a declared alias the fleet does not list (a typo) left its box
    # silently undeclared. SAY it; the valid declarations still apply.
    # r2 MED: the sender is exempt. parse() requires send_from in segments,
    # and the target list is opt-in, so a center need not list itself.
    stray = sorted(a for a in decl.segments if a not in sections and a != decl.send_from)
    if stray:
        errors.append(f"declared segments name box(es) not in the fleet list: {', '.join(stray)}")
    to_keep = []
    for m in sends:   # each send guarded on its own: one bad box never breaks the read (r5)
        sent = _epoch(m.get("ts"))
        try:
            frozen = {b["alias"]: BoxHeard(b["alias"], b["state"],
                                           b["reason"] + KEPT_NOTE,
                                           rx_ts=b["rx_ts"], skewed=b["skewed"], kept=True)
                      for b in (kept or {}).get(m["id"], [])}
            heard = inbox_legs.heard_from(m["packet_id"], sent if sent is not None
                                          else float("nan"), sections, now=now,
                                          segments=decl.segments,
                                          send_segment=decl.send_segment,
                                          frozen=frozen)
            freeze = heard.pop("freeze")
            m["heard"] = heard
            if kept is not None and freeze:
                to_keep.append((m["id"], m["packet_id"],
                                [{k: v for k, v in asdict(b).items() if k != "kept"}
                                 for b in freeze]))
        except Exception as e:
            logger.warning("inbox: heard-by failed for send %s: %s", m.get("id"), e)
            errors.append(f"send {m.get('id')}: {type(e).__name__}: {e}")
            m["heard"] = blind(m, HEARD_SEND_UNJUDGED, SEND_UNJUDGED_WHY)
    if to_keep:
        try:
            messaging.keep_heard(to_keep, now=now)
        except Exception as e:
            logger.warning("inbox: keeping heard-by verdicts failed: %s", e)
            errors.append(f"heard-by not kept for {len(to_keep)} send(s): "
                          f"{type(e).__name__}: {e}")
    contradicted = _declaration_contradictions(sends, decl)
    if contradicted:
        errors.append("declared on another preset/slot but decoded a send in its window "
                      "(the declaration is wrong, or the box changed segment since that send): "
                      f"{', '.join(contradicted)}")
    return "; ".join(errors) or None


def _declaration_contradictions(sends: List[Dict[str, Any]], decl) -> List[str]:
    """r3 MED (11-16): a bridged copy carries a NEW packet id, so a box declared
    on another segment that decoded THIS id in its join window is measured
    proof that the declaration is wrong (e.g. a send_from copied from another
    center). The hearing already wins for that box on that send; this SAYS so
    once per read. A skewed hearing is excluded: it may be an unrelated packet
    that reused the id."""
    send_seg = decl.send_segment
    if not send_seg:
        return []
    out = set()
    for m in sends:
        for b in (m.get("heard") or {}).get("boxes") or []:
            seg = decl.segments.get(b.get("alias"))
            # r2 L-A: a KEPT hearing is history — the box may have moved since,
            # correctly re-declared; only a live hearing contradicts today
            if (b.get("state") == "heard" and not b.get("skewed") and not b.get("kept")
                    and seg and seg != send_seg):
                out.add(b["alias"])
    return sorted(out)


def _unseen(rx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The downlink gap (11-17): texts the radio heard that never reached the
    MQTT uplink this page reads (``inbox_unseen``), with the page's ``line``
    and ``tone`` built here (tested here; r1: the page's tri-state was
    unpinned). None where this box does not read MQTT — there an unpublished
    text still reaches the page, so the count would mean nothing. Guarded: a
    witness never takes the read down — it says it could not look."""
    if not str((rx or {}).get("subscription") or "").startswith("mqtt "):
        return None
    try:
        from utils import inbox_unseen
        u = inbox_unseen.read_unseen()
        u["line"], u["tone"] = inbox_unseen.describe(u)
        return u
    except Exception as e:
        logger.warning("inbox: unseen witness raised: %s", e)
        return {"state": "unobservable", "error": f"{type(e).__name__}: {e}", "tone": "warn",
                "line": f"Radio journal: unobservable ({type(e).__name__}) — this page cannot "
                        "count texts the radio heard that are not on this page."}


def _rx_coverage() -> Dict[str, Any]:
    """What the receive path can actually hear (2026-10-13): an empty inbox
    beside a radio that journals texts is a blind listener, not a quiet mesh.
    The page names heard vs not-heard channels; unknown is said, not assumed."""
    try:
        from utils.message_listener import get_listener_status
        st = get_listener_status()
        # own_key: the encrypted leg's counters on this radio's channels
        # (slice 1) -- None = unknown here, never "0 filed"
        out = {k: st.get(k) for k in ("state", "messages_received", "channels_seen",
                                      "subscription", "connected_since", "error",
                                      "own_key", "store_failed")}
        # ...and whether that leg is ON: a count beside unread keys is not
        # "nothing arrived", it is "this leg is off" (Fable r3)
        out["own_key_keys"] = _own_key_keys_state()
        # THE sentence (r3+r4 were both the page saying something untrue,
        # in JS nothing here could run -- the seam: built once, here, tested)
        try:
            out["own_key_line"] = own_key_line(out["own_key"], out["own_key_keys"],
                                               envelopes=_witness_envelopes())
        except Exception as e:
            # r8 N3: a line fault says unknown for THIS line only -- never
            # blanks state / store_failed / channels_seen with it
            logger.warning("inbox: own-key line builder raised: %s", type(e).__name__)
            out["own_key_line"] = _OWN_KEY_HEAD + "unknown here."
        return out
    except Exception as e:
        logger.debug("inbox: listener status unreadable: %s", e)
        return {"state": "unknown"}


_OWN_KEY_HEAD = "Encrypted uplink on this radio's channels: "
_OWN_KEY_OFF = {
    "never": "OFF here — this radio's channel keys were not read on this box.",
    "stale": "OFF here — this radio's channel keys were read too long ago to use.",
}


def own_key_line(counts: Optional[Dict[str, Any]], keys: str,
                 envelopes: Optional[int] = None) -> str:
    """The inbox's one sentence for the own-key text leg (slice 1).

    r8 seam (r4-r7 were each the line claiming what this leg cannot know):
    a CLOSED grammar -- every clause is a count THIS leg measured, phrased
    as what THIS leg did ("opened", "handed on", "not handed on"). No clause
    speaks for another leg (never "shown", never which key another path
    tries); test-pinned clause by clause over every count combination.

    * keys never read / stale -> OFF, with why, and no count (Fable r3);
    * anything it cannot tell -> unknown, never "0";
    * routine telemetry (``own_key_not_text``) is not on the line (r4 I2);
    * ``envelopes`` = the ``/e/`` witness's count of EVERY encrypted envelope
      this listener received (None = not listening / unreadable). Exactly 0
      adds the blind clause (live 11-30, moc4/kiai: MQTT uplink off on the
      radio read as "0 opened" = a quiet mesh, hfm #2). It states the
      witness's COUNT, never a claim about the wire -- never inferred
      from this leg's own counters (Fable r1 I1: texts before the key read,
      stale keys, PKI, unheld channels all leave them at zero).
    Counts only -- never a key, a channel name or a text."""
    if keys in _OWN_KEY_OFF:
        return _OWN_KEY_HEAD + _OWN_KEY_OFF[keys]
    if keys != "fresh" or not isinstance(counts, dict):
        return _OWN_KEY_HEAD + "unknown here."

    def n(k: str) -> int:
        v = counts.get(k, 0)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    parts = [f"{n('own_key_texts')} text(s) opened and handed on"]
    # a zero wire beside a counted arrival is a contradiction, not a claim
    if type(envelopes) is int and envelopes == 0 and not any(
            n(k) for k in counts if isinstance(k, str) and k.startswith("own_key_")):
        # r2 seam (r1+r2 were both the WORDING outrunning the counter): say
        # only what the counter is -- what this listener COUNTED -- plus the
        # settings a ham checks, never "of any kind arrived" (oversize/odd
        # topics bypass the count) and never ONE knob as the whole story
        parts[0] += (" — this listener counted 0 encrypted uplink packet(s) "
                     "(check the radio's MQTT module: uplink on its channels; "
                     "this box's broker address; root topic msh)")
    if n("own_key_not_opened"):
        parts.append(f"{n('own_key_not_opened')} packet(s) its keys did not open")
    if n("own_key_index_ambiguous"):
        # per EVENT, past tense (r10 I2): a cumulative count never carries a
        # present-tense state ("is on two slots") that a rename makes untrue
        parts.append(f"{n('own_key_index_ambiguous')} text(s) not handed on — each "
                     "arrived while its channel name was on two radio slots")
    if n("own_key_bad_ids"):
        parts.append(f"{n('own_key_bad_ids')} text(s) not handed on — impossible node ids")
    faults = n("own_key_leg_errors") + n("own_key_callback_errors")
    if faults:
        parts.append(f"{faults} FAULT(S) in this leg")
    return _OWN_KEY_HEAD + ", ".join(parts) + " (since the listener started)."


def _witness_envelopes() -> Optional[int]:
    """Every ``/e/`` envelope this process's witness received, or None when
    it is not listening (``since`` None) or cannot be read -- None never
    becomes a "nothing arrived" claim."""
    try:
        from utils import dm_ack_witness
        snap = dm_ack_witness.get_witness().snapshot()
        if snap["witness"].since is None:
            return None
        v = snap["counts"].get("envelopes")
        return v if type(v) is int and v >= 0 else None
    except Exception as e:
        logger.debug("inbox: witness envelopes unreadable: %s", type(e).__name__)
        return None


def _own_key_keys_state() -> str:
    """``fresh`` / ``stale`` / ``never`` from the registry's status (counts
    and age only, never a key); ``unknown`` when it cannot be read."""
    try:
        from utils import own_channel_keys as ock
        s = ock.status().get("state")
        return s if s in ("fresh", "stale", "never") else "unknown"
    except Exception:
        return "unknown"


def validate_send(data: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return (params, None) for a sendable request, or (None, reason)."""
    if not isinstance(data, dict):
        return None, "body must be a JSON object"
    network = data.get("network")
    if network == "rns":
        return None, RNS_SEND_BLOCKED
    if network != "meshtastic":
        return None, "network must be 'meshtastic'"
    text = data.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        return None, f"text is required (1-{MAX_TEXT_BYTES} bytes)"
    channel = data.get("channel", 0)
    if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel <= MAX_CHANNEL:
        return None, f"channel must be an integer 0-{MAX_CHANNEL}"
    # Everyone only when asked for by name: missing, null and blank are in
    # BROADCAST_IDS for the READERS, and are refused here (SEND-1).
    destination = data.get("destination")
    if destination in (None, ""):
        return None, "destination is required: '^all' for everyone, or a node id like !a1b2c3d4"
    if destination in BROADCAST_IDS:
        return {"text": text, "channel": channel, "dest_num": None, "to_id": None}, None
    if not isinstance(destination, str) or not _NODE_ID.fullmatch(destination):
        return None, "destination must be '^all' or a node id like !a1b2c3d4"
    if len(destination) != 9:      # a dropped digit is another node's id
        return None, "a node id has 8 digits after the '!', like !a1b2c3d4"
    num = int(destination[1:], 16)
    if num == 0xFFFFFFFF:          # any spelling of broadcast is a broadcast
        return {"text": text, "channel": channel, "dest_num": None, "to_id": None}, None
    if num == 0:
        return None, "destination !00000000 is not a node"
    # stored canonically (r7 #1): one spelling for every reader of to_id
    return {"text": text, "channel": channel, "dest_num": num, "to_id": f"!{num:08x}"}, None


def _send_stamp(own: Dict[str, Any], dest_num: Optional[int]) -> Optional[int]:
    """The own id a DM's row carries. An id that may rule a self-DM out is
    stamped; an ASSERTED (never corroborated) configured id only on a DM to
    that very id -- it then reads self, never delivered (Fable r1 I2)."""
    if own.get("num") is not None:
        return own["num"]
    so = own.get("self_only")
    return so if so is not None and so == dest_num else None


def _guarded_send_stamp(resolve, dest_num: Optional[int]) -> Optional[int]:
    """Slice-2 r7 nit 8: the stamp is computed AFTER the transmit -- a fault
    here must never cost the send's record. A fault = no stamp (unknown:
    the header-only rule, never "delivered"), logged."""
    try:
        return _send_stamp(resolve(), dest_num)
    except Exception as e:
        logger.warning("own-id stamp skipped for a sent DM (%s); row kept, origin unknown",
                       type(e).__name__)
        return None


def send(params: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Transmit a validated Meshtastic message and record it. Returns (HTTP status, body)."""
    from gateway.meshtastic_protobuf_client import send_text_direct_with_id
    try:
        result = send_text_direct_with_id(
            text=params["text"], destination=params["dest_num"],
            channel_index=params["channel"],
            want_ack=params["dest_num"] is not None)
    except Exception as e:
        logger.warning("inbox: transmit raised: %s", e)
        result = SendResult.not_sent(str(e))
    unknown = result.state == UNKNOWN
    # only a real radio id is a hand-off: 0 / False / out-of-range are not
    # (INBOX-T F3) — the same validator the store applies
    packet_id = messaging.valid_packet_id(result.packet_id)
    handed_off = packet_id is not None and not unknown
    # BIC-2 DM r5 #1 + slice 2: this box's own radio id AT SEND -- the
    # configured id beside one a connection re-read recently; never inferred,
    # never a new radio session; the two disagreeing -> none (header alone)
    from utils.own_radio import resolve_own
    rec = messaging.store_outgoing(
        content=params["text"], network="meshtastic", to_id=params["to_id"],
        channel=params["channel"], delivered=None if unknown else handed_off, packet_id=packet_id,
        own_id=_guarded_send_stamp(resolve_own, params["dest_num"])
        if params["to_id"] is not None else None)
    body = {
        "state": UNKNOWN if unknown else "handed_off" if handed_off else "not_sent",
        "detail": (UNKNOWN_TEXT if unknown
                   else "Handed to the radio. Delivery is unconfirmed." if handed_off
                   else "The radio did not accept the message (is meshtasticd running?)."),
        "recorded": bool(rec.success),
        # r8 #1: the page re-keys its draft to the id the server stored
        "to_id": params["to_id"],
    }
    if not rec.success:
        body["record_error"] = rec.message
    elif (getattr(rec, "data", None) or {}).get("stamped") is False:
        # r7 #3: said, never a silent fall-back to header-only judging
        body["stamp_error"] = ("this box's radio id was not recorded with the send "
                               "(see the map log); its delivery is judged from the "
                               "DM's header alone")
    return (504 if unknown else 200 if handed_off else 502), body
