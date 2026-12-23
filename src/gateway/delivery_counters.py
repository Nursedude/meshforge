"""Honest delivery lifecycle counters — Fork C of the federation→DB
pressure→wedge stability arc.

The existing ``PersistentMessageQueue._stats`` tracks queue *operations*
(``enqueued`` / ``delivered`` / ``failed`` / ``retried`` / ``shed`` /
``deduplicated``), which conflates two things operators actually want
separated:

* **Sent** — message was handed off to the destination network. For RNS
  this is ``LXMRouter.handle_outbound`` returning without raising; for
  Meshtastic this is the toRadio POST succeeding. Today's
  ``_stats["delivered"]`` measures this — but the name is misleading
  because actual end-to-end delivery is not yet known.
* **Confirmed** — the *receiver* signaled receipt. For RNS this is the
  ``register_delivery_callback`` firing (LXMF delivery proof); for
  Meshtastic this is the wantAck path returning a proof. The bridge
  tracks this via ``bridge_health.DeliveryTracker.confirm_delivery``
  but never aggregates it into the queue-level stats. So
  ``_stats["delivered"]`` is structurally optimistic.

Fork C adds a parallel set of counters that *don't* conflate the two,
indexed by a single ``DeliveryState`` enum and a ``DropReason``
taxonomy. Each lifecycle event carries the message id (CanonicalMessage
.id when available, the queue's auto-generated id otherwise) so an
operator following one message can find every counter bump it caused.

Storage: SQLite-backed at
``~/.local/share/meshforge/delivery_counters.db`` (WAL via
``utils.db_helpers.connect_tuned``, DBSpec entry in
``utils.db_inventory``). The gateway daemon writes; the map daemon
serves ``/api/gateway/delivery`` from a read of the same file. This
closes the per-process gap that an in-memory singleton can't bridge
without losing the architectural separation between the two daemons.
Counters become true monotonic across the gateway's lifetime — restart
no longer zeroes the operator's view. The events ring is FIFO-bounded
via prune-on-insert in three pools (judged terminals and other rows at
``RING_BUFFER_CAP`` each, refusals at ``REFUSAL_RING_CAP``; 2026-11-07).

Scope: this module is **observability only** — it does not change
control flow, never validates state transitions, never raises. A
caller that bumps ``confirmed`` without an earlier ``sent`` is fine
from this module's perspective; the queue's lifecycle history table
(``record_lifecycle_event``) is the validator. These counters are the
operator-facing aggregate.

Wiring: see ``record(state, msg_id, ...)`` call sites in
``message_queue.py`` (queue transitions) and ``rns_bridge.py`` (LXMF
delivery callbacks).

Surface: ``snapshot()`` returns a JSON-serializable dict suitable for
splicing into ``/api/status.delivery`` or a dedicated
``/api/gateway/delivery`` endpoint. Operators read it; nothing else
depends on its shape.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gateway import bridge_trace
from gateway import delivery_legs
from gateway.delivery_content_id_view import (  # noqa: F401 — re-export (MF025 split)
    CONTENT_ID_VIEW_PAIR_CAP,
    compute_content_id_view,
)
from utils._delivery_confirmation_window import (  # the ONE judged-terminal predicate
    JUDGED_TERMINAL_ARGS,
    JUDGED_TERMINAL_SQL,
    is_judged_terminal,
)
from utils.db_helpers import connect_tuned
from utils.delivery_labels import canonical_protocol, lane_of
from utils.paths import atomic_write_text, get_real_user_home
from utils.live_store_guard import refuse_live_store


logger = logging.getLogger(__name__)


# ── State + reason taxonomy ──────────────────────────────────────────


class DeliveryState(Enum):
    """The four states a message visits in its delivery lifecycle.

    Deliberately coarse — the queue's ``MessageLifecycleState`` keeps
    the fine-grained CREATED/QUEUED/SENT/RELAYED/DELIVERED/ACK trace.
    These four are the operator-relevant rollups.
    """

    QUEUED = "queued"
    """Message entered the persistent queue. Includes initial enqueue
    plus re-queue after a transient failure (a single message can
    transition into QUEUED multiple times; the counter is per-event,
    not per-id)."""

    SENT = "sent"
    """Handed off to the destination network. Subprocess / RPC returned
    success; the network has the bytes. Does NOT imply the receiver
    got them."""

    CONFIRMED = "confirmed"
    """Receiver confirmed receipt — LXMF delivery proof, Meshtastic
    wantAck proof, MQTT broker QoS-1 PUBACK. Final positive outcome."""

    DROPPED = "dropped"
    """Final negative outcome. Always carries a ``DropReason`` so the
    operator can answer "why did we lose this message?" without
    digging into logs."""


class DropReason(Enum):
    """Why a message reached the DROPPED terminal state.

    Intentionally a closed taxonomy — adding a new reason is a
    deliberate code change, not an ad-hoc string. New entries should
    name the *cause* (not the symptom): ``CIRCUIT_OPEN`` is the
    circuit breaker's decision; ``DESTINATION_UNREACHABLE`` is the
    routing layer's decision; both might apply to the same outage but
    they're separate stories.
    """

    DEDUP = "dedup"
    QUEUE_PRESSURE = "queue_pressure"
    QUEUE_SHED = "queue_shed"
    RETRIES_EXHAUSTED = "retries_exhausted"
    NON_RETRIABLE_ERROR = "non_retriable_error"
    CIRCUIT_OPEN = "circuit_open"
    WEDGED = "wedged"
    DESTINATION_UNREACHABLE = "destination_unreachable"
    RNS_DELIVERY_FAILED = "rns_delivery_failed"
    DELIVERY_TIMEOUT = "delivery_timeout"
    EVICTED_OVERFLOW = "evicted_overflow"
    INVALID_PAYLOAD = "invalid_payload"
    # 2026-10-24 (operator, MeshAnchor lead): the destination's own gate
    # refused a message the gateway had ACCEPTED, as not sendable as
    # addressed (MeshCore: no slot 0..255). Lost, so a delivery failure —
    # unlike INVALID_PAYLOAD, which stays benign. MeshForge producer:
    # meshcore_handler's channel-broadcast refusal (no outbound slot routing).
    UNSENDABLE = "unsendable"
    # ROADMAP 6f: a queued row outlived its destination's max age undelivered.
    EXPIRED = "expired"
    # 2026-10-29 (BIC-2 gate 3, review #4): the RNS→RF ingress gate refused
    # a message LXMF had ALREADY proven delivered to the gateway, so the
    # sender reads "delivered". A policy decision, not an attempted delivery
    # that failed — never in DELIVERY_FAILURE_REASONS (a stranger must not
    # page or move the confirmation rate) — and not benign either: it counts
    # as its own leg outcome, ``refused``.
    INGRESS_REFUSED = "ingress_refused"
    UNKNOWN = "unknown"


# Drop reasons that mean a delivery was ATTEMPTED and FAILED — the
# denominator-mates of `confirmed` for a confirmable protocol. Benign
# drops (dedup, capacity shedding, invalid payload) are NOT delivery
# failures and must never count against the confirmation rate. Kept
# byte-for-byte in sync with
# ``utils.watchdog_probes_gateway._DELIVERY_FAILURE_REASONS`` by test
# (``TestDeliveryFailureReasonsParity``): the watchdog can't import this
# module — ``gateway/__init__`` pulls RNS into the sandboxed probe loop —
# so honest_failure_modes #5 is satisfied by test-pin, not shared import.
DELIVERY_FAILURE_REASONS = frozenset({
    DropReason.RNS_DELIVERY_FAILED.value,
    DropReason.RETRIES_EXHAUSTED.value,
    DropReason.DESTINATION_UNREACHABLE.value,
    DropReason.DELIVERY_TIMEOUT.value,
    DropReason.NON_RETRIABLE_ERROR.value,
    DropReason.CIRCUIT_OPEN.value,
    DropReason.WEDGED.value,
    DropReason.EXPIRED.value,
    DropReason.UNSENDABLE.value,
})


def _add_column(conn: sqlite3.Connection, table: str, col: str) -> None:
    """Additive ``TEXT NOT NULL DEFAULT ''`` column; a lost race is not an error.

    PRAGMA-then-ALTER is not atomic: the gateway and the map daemon migrate
    the same DB together on a deploy, and the loser's ALTER raises
    "duplicate column name" out of the constructor (MA review F1, 10-23).
    Any OTHER error still raises."""
    try:
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise


def _is_benign_drop(reason: Optional[str]) -> bool:
    return reason == DropReason.DEDUP.value


def _leg_outcome(event: "DeliveryEvent") -> str:
    """The ``delivery_legs.OUTCOMES`` word for one event."""
    if event.state != DeliveryState.DROPPED:
        return event.state.value
    if event.drop_reason == DropReason.INGRESS_REFUSED:
        return "refused"
    if event.drop_reason and event.drop_reason.value in DELIVERY_FAILURE_REASONS:
        return "failed"
    return "dropped_other"


def compute_confirmation_view(
    state_totals: Dict[str, int],
    state_by_protocol: Dict[str, Dict[str, int]],
    drop_reasons: Dict[str, int],
    drop_reasons_by_protocol: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Any]:
    """Honest confirmation accounting from raw counters (Issue #74 display fix).

    The pre-2026-06-15 ``confirmed / sent`` was a CROSS-POPULATION ratio:
    ``confirmed`` only exists for protocols with a confirmation mechanism
    (RNS — LXMF delivery proofs), while ``sent`` is dominated by
    fire-and-forget mesh sends that can NEVER confirm (no ACK consumption
    yet). The quotient exceeded 1.0 on every mesh-heavy gateway (observed
    1.64) and an operator read it as ">100% confirmed" while the mesh
    direction had ZERO delivery proof — a valid-looking value masking a
    blind spot (the #80 defect class; a dishonest operator display IS an
    app failure, MF018).

    Honest replacement:
      - ``confirmation_rate`` = confirmed / (confirmed + delivery-failures)
        over the confirmable population only — bounded [0,1], None when
        there are no confirmable terminal events yet (no data must NOT read
        as 0% = total failure). Delivery-failures come from the global
        failure-reason drops; if the mesh direction ever exhausts retries
        those count too, biasing the rate DOWN (the safe, problem-surfacing
        direction), never up.
      - ``unconfirmable_sent`` = sends on protocols with NO confirmed event
        (the mesh direction) — surfaced so the blind spot is VISIBLE, never
        averaged into a healthy-looking scalar.
      - ``confirmable_protocols`` = the protocols that record confirmations,
        so the operator knows exactly what the rate covers.
    """
    def _pos_int(v) -> int:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0

    confirmed = _pos_int((state_totals or {}).get(DeliveryState.CONFIRMED.value, 0))
    confirmed_by_proto = (state_by_protocol or {}).get(
        DeliveryState.CONFIRMED.value, {}) or {}
    sent_by_proto = (state_by_protocol or {}).get(
        DeliveryState.SENT.value, {}) or {}

    confirmable = sorted(p for p, c in confirmed_by_proto.items() if _pos_int(c) > 0)
    confirmable_set = set(confirmable)
    global_failures = {
        r: _pos_int((drop_reasons or {}).get(r, 0)) for r in DELIVERY_FAILURE_REASONS
    }
    if drop_reasons_by_protocol and confirmable_set:
        # Judge only protocols that can confirm: a failure on one that never
        # confirms has no CONFIRMED counterpart, so it is the blind spot,
        # surfaced separately — not the denominator (MeshAnchor review A_2 +
        # its correction d97a4a6b, 2026-09-23; moc counted 143 `secondary`
        # retries_exhausted against RNS). Drops recorded before drop_proto.*
        # keys existed carry no protocol and STAY in the denominator:
        # forgiving them would pair lifetime confirmations with post-patch
        # failures only. Unattributed = global minus attributed.
        attributed = dict.fromkeys(DELIVERY_FAILURE_REASONS, 0)
        failures = 0
        for p, reasons in drop_reasons_by_protocol.items():
            for r, v in (reasons or {}).items():
                if r in attributed:
                    attributed[r] += _pos_int(v)
                    if p in confirmable_set:
                        failures += _pos_int(v)
        failures += sum(max(0, global_failures[r] - attributed[r])
                        for r in DELIVERY_FAILURE_REASONS)
    else:
        # No per-protocol keys yet, or nothing has confirmed: the global sum,
        # so "attempted and failed, none confirmed" still reads 0.0.
        failures = sum(global_failures.values())
    terminal = confirmed + failures
    rate = confirmed / terminal if terminal > 0 else None
    unconfirmable_sent = sum(
        _pos_int(v) for p, v in sent_by_proto.items() if p not in confirmable_set
    )
    return {
        "confirmation_rate": rate,
        "confirmable_protocols": confirmable,
        "unconfirmable_sent": unconfirmable_sent,
    }


# ── Event record ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class DeliveryEvent:
    """One transition observation.

    ``id`` is whatever string the caller has at the call site: the
    queue's auto-generated msg_id, the CanonicalMessage.id (uuid4),
    or — for bare-protocol paths that don't use either — a synthesized
    "lxmf-<ts>" / similar.

    ``protocol`` is the destination network ("meshtastic" / "rns" /
    "meshcore" / "mqtt"). None for transitions that don't have one
    (a dedup drop at enqueue may not know the protocol).

    ``drop_reason`` is required when ``state == DROPPED``. The
    constructor accepts it for any state — non-drop states ignore it.

    ``note`` is operator-friendly free text (e.g. "rc=1 unit not
    found", "circuit half-open"). Kept short — this rides in the
    events table that operators scrape.
    """

    ts: float
    id: str
    state: DeliveryState
    protocol: Optional[str] = None
    drop_reason: Optional[DropReason] = None
    note: str = ""
    # dedup/identity arc STEP 4a (measure-only): the logical content_id and the
    # delivery recipient. '' when not threaded through this lifecycle path yet.
    content_id: str = ""
    recipient: str = ""
    # BIC-2: the transport the message came FROM; with ``protocol`` it names
    # the leg (``source>protocol``). None = the call site did not say.
    source: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "ts": self.ts,
            "id": self.id,
            "state": self.state.value,
            "protocol": self.protocol,
            "drop_reason": self.drop_reason.value if self.drop_reason else None,
        }
        if self.content_id:
            d["content_id"] = self.content_id
        if self.recipient:
            d["recipient"] = self.recipient
        if self.source:
            d["source"] = self.source
        if self.note:
            d["note"] = self.note
        return d


# ── Defaults ─────────────────────────────────────────────────────────


RING_BUFFER_CAP = 500
# Ingress refusals keep their OWN pool in the events table, pruned apart
# from the delivery rows (re-review 2026-10-29 #1): a stranger flood under
# one shared cap deleted the confirmed terminals the stall probe judges.
# RING_BUFFER_CAP bounds EACH delivery pool (terminal, in-flight — split
# 2026-11-07); the table holds at most 2×RING_BUFFER_CAP + REFUSAL_RING_CAP.
# The exact refusal COUNT lives in the leg buckets, not here.
REFUSAL_RING_CAP = 50
"""Maximum rows retained PER DELIVERY POOL of the events table (judged
terminals, other — split 2026-11-07; the table holds ≤ 2× this + the refusal
cap). Originally sized for ~1 hour of
healthy gateway traffic on a 5-box fleet (a few dozen msgs/min peak);
enough forensic context for incident investigation without bloating
the DB. Per-id history rolls into the queue's durable
``message_lifecycle`` SQLite table — this events table is the fast
"what just happened?" view for ``/api/gateway/delivery``.

Pruned on insert via ``DELETE FROM events WHERE rowid IN (oldest)``,
so the cap is enforced even when the gateway runs for weeks."""


#: Pool predicates for the prune-on-insert (2026-11-07). Disjoint and
#: exhaustive: refusal (``drop_reason = 'ingress_refused'``, any state) ·
#: judged terminal (JUDGED_TERMINAL_SQL) · other (neither). NULL-safe.
_OTHER_POOL_SQL = ("COALESCE(drop_reason, '') != ? AND NOT ("
                   + JUDGED_TERMINAL_SQL + ")")
_OTHER_POOL_ARGS = (DropReason.INGRESS_REFUSED.value,) + JUDGED_TERMINAL_ARGS

SNAPSHOT_RECENT_LIMIT = 200
"""Events served in the snapshot's ``recent`` ring (must stay ≤
``RING_BUFFER_CAP``). Was 50 until 2026-08-10, which starved
``probe_delivery_confirmation_stall`` on mesh-heavy gateways: moc's
50-event ring (~100 min of traffic) held only ~15 RNS terminal events
against the probe's ``min_terminal=20`` sample floor, so the probe sat
indeterminate — flapping blind/clean since 07-26 on the busiest
confirming box in the fleet. At 200 the same ~30% confirmable-terminal
density yields ~60 judgeable events per window. A cross-constant test
pins the ratio to the probe's floor (honest_failure_modes #5)."""


def default_db_path() -> Path:
    """Resolve the counters DB path.

    Env var ``MESHFORGE_DELIVERY_COUNTERS_DB`` wins (test seam; also
    useful for ops who want the DB on a different volume). Otherwise
    matches the standard MeshForge data dir layout per
    ``utils.db_inventory._meshforge_data_dir``.
    """
    override = os.environ.get("MESHFORGE_DELIVERY_COUNTERS_DB")
    if override:
        return Path(override)
    return get_real_user_home() / ".local" / "share" / "meshforge" / "delivery_counters.db"


# ── Counters (DB-backed) ─────────────────────────────────────────────


class DeliveryCounters:
    """Cross-process delivery lifecycle counters + events ring.

    SQLite-backed at ``db_path``. The gateway daemon and map daemon
    point at the same file: gateway writes, map reads. Counters are
    monotonic across process lifecycle — restart no longer zeroes the
    operator's view.

    Two tables:

    * ``counters`` — KV pairs. State totals
      (``state.<value>``), drop-reason histogram
      (``drop.<value>``), per-protocol breakdown
      (``state_proto.<state>.<protocol>``), first/last event ts
      (``meta.first_event_ts``, ``meta.last_event_ts``). KV shape
      keeps the schema sparse — a protocol we've never seen doesn't
      occupy a row.
    * ``events`` — FIFO ring. INTEGER PRIMARY KEY rowid orders
      chronologically; prune-on-insert keeps row count at
      ``ring_cap``.

    Concurrency: a per-instance ``threading.Lock`` serializes writes
    within one process. SQLite's WAL mode + per-connection
    ``busy_timeout`` (30 s from ``connect_tuned``) handles cross-
    process contention between the gateway writer and the map reader.

    Each ``record()`` opens + closes a connection (cheap on a WAL DB).
    The alternative — a long-lived connection — would require
    ``check_same_thread=False`` plus an explicit GIL-aware locking
    discipline; the open-per-call pattern matches the rest of
    MeshForge (PersistentMessageQueue, NodeHistoryDB).
    """

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        ring_cap: int = RING_BUFFER_CAP,
        run_preflight: bool = True,
    ) -> None:
        self._db_path = db_path or default_db_path()
        # A Claude-session driver outside pytest must not write the live DB
        # (10-17: ~1,000 fabricated rows read as conf_rate 0.0 for 10 days).
        refuse_live_store(self._db_path, "MESHFORGE_DELIVERY_COUNTERS_DB")
        self._ring_cap = int(ring_cap)
        self._lock = threading.Lock()
        # Write-path health (Issue #63 / reliability backlog #2).
        # `preflight_ok` reflects the at-construction write+read canary;
        # the `_write_error_*` fields track runtime regressions caught
        # during real record() calls. Surfaced via snapshot().health
        # so /api/gateway/delivery shows "writes are broken" without
        # operators having to grep journald.
        self._preflight_ok: bool = False
        self._preflight_ts: Optional[float] = None
        self._preflight_error: Optional[str] = None
        self._consecutive_write_errors: int = 0
        self._last_write_error_ts: Optional[float] = None
        self._last_write_error: Optional[str] = None
        self._init_db()
        if run_preflight:
            self._run_preflight()

    # ── schema ──────────────────────────────────────────────────

    def _init_db(self) -> None:
        """Create the schema. Idempotent; safe to call from multiple
        processes (CREATE TABLE IF NOT EXISTS guards both sides)."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS counters ("
                " key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0"
                ")"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                " ts REAL NOT NULL,"
                " id TEXT NOT NULL DEFAULT '',"
                " state TEXT NOT NULL,"
                " protocol TEXT,"
                " drop_reason TEXT,"
                # dedup/identity arc STEP 4a: the stable logical content_id and
                # the delivery recipient — together they key honest dup/miss
                # accounting (a content_id alone false-alarms on the by-design
                # M→R fan-out to many recipients).
                " content_id TEXT NOT NULL DEFAULT '',"
                " recipient TEXT NOT NULL DEFAULT '',"
                # BIC-2: the leg's origin transport, for the per-message trace.
                " source TEXT NOT NULL DEFAULT '',"
                " note TEXT NOT NULL DEFAULT ''"
                ")"
            )
            # Additive migration for pre-existing fleet DBs (the CREATE above is
            # a no-op when the table exists, so the new columns need ALTER).
            existing = {row[1] for row in
                        conn.execute("PRAGMA table_info(events)")}
            for col in ("content_id", "recipient", "source", "trace_id"):
                if col not in existing:
                    _add_column(conn, "events", col)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_id ON events(id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_content_id "
                "ON events(content_id)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_trace "
                         "ON events(trace_id)")
            delivery_legs.init_schema(conn)
            bridge_trace.init_schema(conn)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        """Open a tuned connection. Caller owns lifecycle."""
        return connect_tuned(self._db_path)

    # ── preflight / health canary (Issue #63) ──────────────────────────

    def _run_preflight(self) -> None:
        """One-shot write+read at construction. Catches the Issue #58
        class — sandbox path drift, schema corruption, disk full, or any
        other write-path failure — before natural traffic flows hours
        later.

        Persists `meta.preflight_ts` (ms) and `meta.preflight_ok` (1/0)
        in the counters table so a reader (the map daemon) can include
        them in its `/api/gateway/delivery.health` snapshot. The writer
        ALSO holds the result in instance state for ERROR-level logging.

        Failure is NOT fatal — the gateway keeps running; observability
        just becomes degraded. Sandbox-path drift was already cured
        loudly in Issue #60 (`assert_writable_or_exit`); this is a
        defense-in-depth for the silent-failure classes that don't trip
        `assert_writable_or_exit` (e.g. mid-run permission change, disk
        full, schema corruption from an aborted upgrade).
        """
        canary_ts = time.time()
        canary_ms = int(canary_ts * 1000)
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO counters(key, value) "
                    "VALUES('meta.preflight_ts', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (canary_ms,),
                )
                conn.execute(
                    "INSERT INTO counters(key, value) "
                    "VALUES('meta.preflight_ok', 1) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                )
                conn.commit()
                # Read back to confirm — catches the (rare) class where
                # the write returns success but the value doesn't land
                # (e.g. a stale WAL on a read-only mount).
                row = conn.execute(
                    "SELECT value FROM counters WHERE key = 'meta.preflight_ts'"
                ).fetchone()
                if row is None or row[0] != canary_ms:
                    raise RuntimeError(
                        f"readback mismatch: wrote={canary_ms}, got={row}"
                    )
            self._preflight_ok = True
            self._preflight_ts = canary_ts
            self._preflight_error = None
            logger.info(
                "delivery_counters preflight OK at %s", self._db_path,
            )
        except (sqlite3.Error, OSError, RuntimeError) as e:
            # Best-effort: persist the FAILED preflight state too, so the
            # map daemon's snapshot reflects reality. If even THIS write
            # fails (worst case: read-only filesystem), the local
            # instance state + ERROR log are the canonical signals.
            try:
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "INSERT INTO counters(key, value) "
                        "VALUES('meta.preflight_ts', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (canary_ms,),
                    )
                    conn.execute(
                        "INSERT INTO counters(key, value) "
                        "VALUES('meta.preflight_ok', 0) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    )
                    conn.commit()
            except Exception:  # pragma: no cover — degenerate case
                pass
            self._preflight_ok = False
            self._preflight_ts = canary_ts
            self._preflight_error = str(e)
            logger.error(
                "delivery_counters preflight FAILED at %s: %s — "
                "operator visibility into delivery events will silently "
                "degrade until fixed. Check the database path, "
                "permissions, and disk space.",
                self._db_path, e,
            )

    # ── ingest ──────────────────────────────────────────────────

    def record(
        self,
        state: DeliveryState,
        msg_id: str,
        *,
        protocol: Optional[str] = None,
        drop_reason: Optional[DropReason] = None,
        note: str = "",
        ts: Optional[float] = None,
        content_id: str = "",
        recipient: str = "",
        source: Optional[str] = None,
    ) -> DeliveryEvent:
        """Record one lifecycle transition.

        Never raises (silently coerces unknown enums, swallows DB
        errors after logging) — the gateway's hot paths must not
        crash because a counter call site has a typo or the disk
        is full.

        Returns the constructed event so callers can inspect it in
        tests without a second timestamp call.
        """
        if not isinstance(state, DeliveryState):
            logger.warning(
                "delivery_counters.record: bad state %r — ignoring", state,
            )
            return DeliveryEvent(
                ts=ts if ts is not None else time.time(),
                id=str(msg_id) if msg_id is not None else "",
                state=DeliveryState.DROPPED,
                drop_reason=DropReason.UNKNOWN,
                note=f"bad_state:{state!r}",
            )
        if drop_reason is not None and not isinstance(drop_reason, DropReason):
            logger.warning(
                "delivery_counters.record: bad drop_reason %r — coercing to UNKNOWN",
                drop_reason,
            )
            drop_reason = DropReason.UNKNOWN
        if state == DeliveryState.DROPPED and drop_reason is None:
            drop_reason = DropReason.UNKNOWN
        # A routing lane (dual-radio primary/secondary) is not a transport:
        # count it under the transport, keep the lane in the note (review C F7).
        lane = lane_of(protocol)
        protocol = canonical_protocol(protocol)
        if lane:
            note = f"lane={lane} {note}".strip()

        event = DeliveryEvent(
            ts=ts if ts is not None else time.time(),
            id=str(msg_id) if msg_id is not None else "",
            state=state,
            protocol=protocol,
            drop_reason=drop_reason,
            note=note,
            content_id=str(content_id or ""),
            recipient=str(recipient or ""),
            source=canonical_protocol(source) or None,
        )

        try:
            self._persist(event)
            # Successful write → clear runtime error state. If we had
            # been failing, log the recovery so it's visible without
            # operators having to diff timestamps.
            with self._lock:
                prior_errors = self._consecutive_write_errors
                if prior_errors > 0:
                    logger.info(
                        "delivery_counters: write-path recovered after "
                        "%d consecutive errors", prior_errors,
                    )
                self._consecutive_write_errors = 0
                self._last_write_error = None
                self._last_write_error_ts = None
            if prior_errors > 0:
                # Clear the persisted count too so cross-process
                # readers see the recovery (Issue #74).
                self._persist_write_error_state(0, None)
        except sqlite3.Error as e:
            bridge_trace.note_lost()
            with self._lock:
                self._consecutive_write_errors += 1
                self._last_write_error_ts = time.time()
                self._last_write_error = str(e)
                error_count = self._consecutive_write_errors
                error_ts_ms = round(self._last_write_error_ts * 1000)
            # First failure logs ERROR (operator-visible). Subsequent
            # failures throttle to DEBUG to avoid flooding journald —
            # snapshot.health.consecutive_write_errors keeps the count.
            if error_count == 1:
                logger.error(
                    "delivery_counters: DB write FAILED (%s) — event "
                    "lost. snapshot.health.last_write_error tracks this; "
                    "next successful write logs recovery.", e,
                )
            else:
                logger.debug(
                    "delivery_counters: write failure #%d: %s",
                    error_count, e,
                )
            self._persist_write_error_state(error_count, error_ts_ms)
        return event

    def _persist_write_error_state(
        self, count: int, ts_ms: Optional[int]
    ) -> None:
        """Best-effort UPSERT of the runtime write-error state (Issue #74).

        Cross-process honesty: the map daemon serves ``snapshot()`` to
        the watchdog's delivery_write_canary probe, but the in-memory
        error counters live in the WRITER (gateway) process — before
        this persist, the probe's degraded branch always read 0 from
        the map daemon's reader instance and could never fire on a
        mid-run write regression. Wrapped in its own try/except so a
        failure here can't recurse or mask the original error (this is
        often called BECAUSE a write just failed — when the DB is fully
        down, the local fields plus ``last_successful_write_ts``
        staleness still carry the signal).
        """
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO counters(key, value) "
                    "VALUES('meta.consecutive_write_errors', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (count,),
                )
                if ts_ms is not None:
                    conn.execute(
                        "INSERT INTO counters(key, value) "
                        "VALUES('meta.last_write_error_ts', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (ts_ms,),
                    )
                else:
                    # Recovery: clear the persisted ts too — the
                    # health contract is "no error state after a
                    # successful write" (see
                    # test_runtime_write_recovery_clears_error_state).
                    conn.execute(
                        "DELETE FROM counters "
                        "WHERE key = 'meta.last_write_error_ts'"
                    )
                conn.commit()
        except sqlite3.Error as e:
            logger.debug(
                "delivery_counters: could not persist write-error "
                "state (%s) — local fields carry it", e,
            )

    def _persist(self, event: DeliveryEvent) -> None:
        """Single-transaction write: bump counters + insert event +
        prune oldest row(s) if over cap.

        Held under ``self._lock`` so we don't issue overlapping
        UPSERTs from the same process; cross-process serialization
        is SQLite's busy_timeout."""
        with self._lock, self._connect() as conn:
            # Counter bumps via UPSERT. SQLite's ON CONFLICT clause is
            # the idiomatic atomic increment.
            counter_keys: List[str] = [f"state.{event.state.value}"]
            if event.drop_reason is not None:
                counter_keys.append(f"drop.{event.drop_reason.value}")
            if event.protocol:
                counter_keys.append(
                    f"state_proto.{event.state.value}.{event.protocol}"
                )
                if event.drop_reason is not None:
                    # Per-protocol drop reasons feed the confirmation view's
                    # confirmable-only denominator (2026-09-23).
                    counter_keys.append(
                        f"drop_proto.{event.drop_reason.value}.{event.protocol}"
                    )
            for key in counter_keys:
                conn.execute(
                    "INSERT INTO counters(key, value) VALUES(?, 1) "
                    "ON CONFLICT(key) DO UPDATE SET value = value + 1",
                    (key,),
                )
            # Meta: first/last ts. first_event_ts is set only on first
            # write; last_event_ts is overwritten every time.
            conn.execute(
                "INSERT INTO counters(key, value) VALUES('meta.first_event_ts', ?) "
                "ON CONFLICT(key) DO NOTHING",
                (round(event.ts * 1000),),
            )
            conn.execute(
                "INSERT INTO counters(key, value) VALUES('meta.last_event_ts', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (round(event.ts * 1000),),
            )
            # Event row.
            conn.execute(
                "INSERT INTO events("
                "ts, id, state, protocol, drop_reason, content_id, recipient, "
                "source, note, trace_id"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.ts,
                    event.id,
                    event.state.value,
                    event.protocol,
                    event.drop_reason.value if event.drop_reason else None,
                    event.content_id,
                    event.recipient,
                    event.source or "",
                    event.note,
                    bridge_trace.for_event(event.source),
                ),
            )
            outcome = _leg_outcome(event)
            leg = delivery_legs.leg_for(event.source, event.protocol, outcome)
            if leg:
                # Fenced in a SAVEPOINT (reviews R7, F1/F2): legs are
                # measure-only, so a failure undoes the leg write WHOLE and
                # keeps the core event. If SQLite already rolled back the
                # whole transaction (FULL/IOERR), ROLLBACK TO raises and the
                # core write fails loudly instead of committing a witness
                # over a lost event. The witness is on disk so the map
                # daemon can read it.
                conn.execute("SAVEPOINT legs")
                try:
                    delivery_legs.bump(conn, event.ts, leg, outcome)
                    conn.execute("RELEASE legs")
                except sqlite3.Error as e:
                    if not conn.in_transaction:
                        # SQLite already rolled back the WHOLE transaction:
                        # the core event is gone. Say why — ROLLBACK TO would
                        # raise "no such savepoint" and bury the cause
                        # (MA review F2, 10-23).
                        raise sqlite3.OperationalError(
                            f"leg write failed ({e}); transaction already "
                            "rolled back, event lost") from e
                    conn.execute("ROLLBACK TO legs")
                    conn.execute("RELEASE legs")
                    logger.warning("delivery_counters: leg count failed: %s", e)
                    conn.execute(
                        "INSERT INTO counters(key, value) "
                        "VALUES('legs.write_errors', 1) "
                        "ON CONFLICT(key) DO UPDATE SET value = value + 1")
                    conn.execute(
                        "INSERT INTO counters(key, value) "
                        "VALUES('legs.last_write_error_ts', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (round(time.time() * 1000),))
            # Ring cap via prune-on-insert. SELECT COUNT(*) is an unindexed
            # scan on EVERY insert over ≤ ~1050 rows: measured 2026-11-07 at
            # ~1 ms on moc3's Pi 3 (~135 µs on a Pi 5) — ~11 ms/hour at moc3's
            # write rate. Cheap enough not to index.
            # Two pools, each pruned only by its own inserts: a refusal can
            # never delete a delivery row, nor a delivery row a refusal.
            # 2026-11-07: THREE disjoint pools. JUDGED terminals (a
            # confirmation, or a drop for a real delivery failure — the rows
            # the #74 stall probe judges) are split from everything else: on
            # moc3 Meshtastic queued/sent filled the one shared pool in ~26 h
            # and deleted the RNS terminals, so the probe sat blind on 2 of
            # 20 events. Benign drops stay with in-flight rows so a dedup
            # burst cannot evict a judged row either (review r1 #1). Each
            # delivery pool is capped at ring_cap; refusals (any state) keep
            # their own small pool. One predicate: is_judged_terminal() /
            # JUDGED_TERMINAL_SQL, pinned equal by test.
            dr = event.drop_reason.value if event.drop_reason else None
            if dr == DropReason.INGRESS_REFUSED.value:
                pool, cap = "COALESCE(drop_reason, '') = ?", REFUSAL_RING_CAP
                args: Tuple[Any, ...] = (DropReason.INGRESS_REFUSED.value,)
            elif is_judged_terminal(event.state.value, dr):
                pool, cap = JUDGED_TERMINAL_SQL, self._ring_cap
                args = JUDGED_TERMINAL_ARGS
            else:
                pool, cap = _OTHER_POOL_SQL, self._ring_cap
                args = _OTHER_POOL_ARGS
            count = conn.execute(
                f"SELECT COUNT(*) FROM events WHERE {pool}", args,
            ).fetchone()[0]
            if count > cap:
                conn.execute(
                    "DELETE FROM events WHERE rowid IN "
                    f"(SELECT rowid FROM events WHERE {pool} "
                    "ORDER BY rowid ASC LIMIT ?)",
                    args + (count - cap,),
                )
            conn.commit()

    # ── operator surface ───────────────────────────────────────

    def snapshot(
        self, recent_limit: int = SNAPSHOT_RECENT_LIMIT,
    ) -> Dict[str, Any]:
        """Operator-readable aggregate. Same shape as the in-memory
        predecessor — switching backends is invisible at the
        ``/api/gateway/delivery`` boundary.

        Reads happen via the same WAL DB the gateway is writing into;
        SQLite's snapshot isolation gives a consistent view. The
        ``recent_limit`` argument caps the JSON size (default
        ``SNAPSHOT_RECENT_LIMIT``).
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key, value FROM counters"
                ).fetchall()
                events_rows = conn.execute(
                    "SELECT ts, id, state, protocol, drop_reason, "
                    "content_id, recipient, source, note "
                    "FROM events ORDER BY rowid DESC "
                    "LIMIT ?",
                    (max(0, recent_limit),),
                ).fetchall()
                # dedup/identity arc STEP 4b: aggregate the WHOLE ring (not
                # just recent_limit) by (content_id, recipient, state) so the
                # content_id_view counts dups/misses across the full window.
                # Bounded — ≤ 2×RING_BUFFER_CAP + REFUSAL_RING_CAP rows.
                agg_rows = conn.execute(
                    "SELECT content_id, recipient, state, COUNT(*) "
                    "FROM events GROUP BY content_id, recipient, state"
                ).fetchall()
                # 2026-09-10: TERMINAL events across the WHOLE ring, not just
                # the newest `recent_limit` slots. `recent` is a general-purpose
                # FIFO, so on a gateway whose traffic is mostly a protocol that
                # can never confirm, the confirmable events a judgement needs
                # get evicted by ones it must ignore. Measured on moc3: 200
                # slots spanning 17.7 h held 196 meshtastic queued/sent and 4
                # rns confirmed, against a probe needing 20 — so
                # `delivery_confirmation_stall` could not judge, and a TOTAL
                # confirmation collapse would have read the same. The same ring
                # held 49 rns terminals over 25.9 h. Bounded by the same limit.
                terminal_rows = conn.execute(
                    "SELECT ts, id, state, protocol, drop_reason "
                    # The SAME predicate the prune pool uses (2026-11-07): a
                    # refusal (10-29 #1) and a benign drop are not outcomes the
                    # #74 probe judges, so they never take a served slot.
                    f"FROM events WHERE {JUDGED_TERMINAL_SQL} "
                    "ORDER BY rowid DESC LIMIT ?",
                    JUDGED_TERMINAL_ARGS + (max(0, recent_limit),),
                ).fetchall()
                ring_capacity = self._ring_cap
                legs_view = delivery_legs.read(conn, time.time())
                traces = bridge_trace.read(
                    conn, self._ring_cap, _is_benign_drop,
                    (_OTHER_POOL_SQL, _OTHER_POOL_ARGS),
                    (JUDGED_TERMINAL_SQL, JUDGED_TERMINAL_ARGS))
        except sqlite3.Error as e:
            logger.warning(
                "delivery_counters: snapshot read failed (%s) — "
                "returning empty defaults", e,
            )
            rows = []
            events_rows = []
            agg_rows = []
            terminal_rows = []
            ring_capacity = self._ring_cap
            legs_view = (None, None, None, None, None)
            traces = None   # unobservable, never "no messages"
            # G3 (2026-07-18, honest_failure_modes #2): a DB that became
            # unreadable AFTER startup must not serve a healthy-looking
            # health block (stale startup preflight True + local write
            # errors 0) — mark the snapshot unobservable so the watchdog
            # canary reads indeterminate, not clean.
            snapshot_failed = True
        else:
            snapshot_failed = False

        state_totals: Dict[str, int] = {s.value: 0 for s in DeliveryState}
        drop_reasons: Dict[str, int] = {r.value: 0 for r in DropReason}
        state_by_protocol: Dict[str, Dict[str, int]] = {
            s.value: {} for s in DeliveryState
        }
        drop_reasons_by_protocol: Dict[str, Dict[str, int]] = {}
        first_event_ts: Optional[float] = None
        last_event_ts: Optional[float] = None
        # Cross-process health fields (set by the last writer's
        # preflight / write-error persist; see `_run_preflight` and
        # `_persist_write_error_state`). May be None when no writer
        # has touched this DB yet.
        db_preflight_ok: Optional[bool] = None
        db_preflight_ts: Optional[float] = None
        db_write_errors: Optional[int] = None
        db_write_error_ts: Optional[float] = None

        for key, value in rows:
            if key.startswith("state."):
                state_totals[key[6:]] = value
            elif key.startswith("drop."):
                drop_reasons[key[5:]] = value
            elif key.startswith("state_proto."):
                _, state_v, proto = key.split(".", 2)
                # Pre-F7 history carries lane labels; merge them into the
                # transport (+=, several keys can map to one protocol).
                by = state_by_protocol.setdefault(state_v, {})
                proto = canonical_protocol(proto)
                by[proto] = by.get(proto, 0) + value
            elif key.startswith("drop_proto."):
                _, reason_v, proto = key.split(".", 2)
                by = drop_reasons_by_protocol.setdefault(canonical_protocol(proto), {})
                by[reason_v] = by.get(reason_v, 0) + value
            elif key == "meta.first_event_ts":
                first_event_ts = value / 1000.0
            elif key == "meta.last_event_ts":
                last_event_ts = value / 1000.0
            elif key == "meta.preflight_ts":
                db_preflight_ts = value / 1000.0
            elif key == "meta.preflight_ok":
                db_preflight_ok = bool(value)
            elif key == "meta.consecutive_write_errors":
                db_write_errors = int(value)
            elif key == "meta.last_write_error_ts":
                db_write_error_ts = value / 1000.0

        # Honest confirmation accounting (Issue #74 display residual fixed
        # 2026-06-15). The old cross-population `confirmed / sent` read as
        # ">100% confirmed" (observed 1.64) while the mesh direction had zero
        # delivery proof — a valid-looking value masking a blind spot.
        confirmation = compute_confirmation_view(
            state_totals, state_by_protocol, drop_reasons,
            drop_reasons_by_protocol=drop_reasons_by_protocol)

        # dedup/identity arc STEP 4b (measure-only): per-box dup/miss
        # aggregation keyed by (content_id, recipient) — the first consumer
        # of the content_id substrate. The 4c federation rollup joins each
        # box's ``confirmed`` pairs to detect the cross-gateway dup-A.
        content_id_view = compute_content_id_view(agg_rows)

        # events_rows comes back newest-first from the DESC ORDER BY;
        # the snapshot contract is newest-LAST so the operator can
        # tail a JSON dump and read the latest at the bottom.
        recent: List[Dict[str, Any]] = []
        for (ts, msg_id, state, protocol, drop_reason,
                content_id, recipient, source, note) in reversed(events_rows):
            d: Dict[str, Any] = {
                "ts": ts,
                "id": msg_id,
                "state": state,
                "protocol": canonical_protocol(protocol),
                "drop_reason": drop_reason,
            }
            if content_id:
                d["content_id"] = content_id
            if recipient:
                d["recipient"] = recipient
            if source:
                d["source"] = source
            if note:
                d["note"] = note
            recent.append(d)

        # Newest-LAST, same contract as `recent`. Compact by design: a consumer
        # judging confirmation rates needs state/protocol/drop_reason, not the
        # identity columns.
        recent_terminal: List[Dict[str, Any]] = [
            {"ts": ts, "id": msg_id, "state": state,
             "protocol": canonical_protocol(protocol), "drop_reason": drop_reason}
            for (ts, msg_id, state, protocol, drop_reason)
            in reversed(terminal_rows)
        ]

        # Health block (Issue #63 / reliability backlog #2; #74
        # cross-process write-error truth). The cross-process truth is
        # what's persisted in the DB (`db_preflight_*` and
        # `db_write_errors*` — set by the last writer). Before #74 the
        # runtime write-error fields were local-only, so a READER
        # (the map daemon serving the watchdog probe) always saw 0 and
        # the probe's degraded branch could never fire. Now the count
        # merges via max(local, persisted): the reader (local 0) gets
        # the writer's persisted truth; the writer wins when its own
        # error-state persist also failed (DB fully down). The error
        # STRING stays local-only (counters values are numeric).
        # Operators interpret: `db_preflight_ok=false` → the last
        # writer failed at startup. `consecutive_write_errors>0` →
        # mid-run write regression (also: `last_event_ts` stale
        # relative to expected traffic).
        with self._lock:
            write_errors = max(
                self._consecutive_write_errors, db_write_errors or 0
            )
            # ts only meaningful alongside a nonzero count — a healed
            # write path reports no error state at all.
            write_error_ts = None if write_errors == 0 else max(
                (t for t in (self._last_write_error_ts, db_write_error_ts)
                 if t is not None),
                default=None,
            )
            health = {
                "db_path": str(self._db_path),
                "preflight_ok": (
                    db_preflight_ok if db_preflight_ok is not None
                    else self._preflight_ok
                ),
                "preflight_ts": (
                    db_preflight_ts if db_preflight_ts is not None
                    else self._preflight_ts
                ),
                "preflight_error": self._preflight_error,
                "last_successful_write_ts": last_event_ts,
                "consecutive_write_errors": write_errors,
                "last_write_error_ts": write_error_ts,
                "last_write_error": self._last_write_error,
            }
            if snapshot_failed:
                # The DB could not be read THIS call: the preflight value
                # above is the reader's stale startup state, not an
                # observation. Emit an honest unobservable marker and
                # withhold the stale preflight instead of letting a dead
                # DB read healthy (#63's exact class). Healthy-path shape
                # is unchanged (no db_unobservable key).
                health["db_unobservable"] = True
                health["preflight_ok"] = None

        (legs, legs_since_ts, legs_partial, legs_write_errors,
         legs_last_error_ts) = legs_view

        return {
            "state_totals": state_totals,
            "drop_reasons": drop_reasons,
            "state_by_protocol": state_by_protocol,
            "confirmation_rate": confirmation["confirmation_rate"],
            "confirmable_protocols": confirmation["confirmable_protocols"],
            "unconfirmable_sent": confirmation["unconfirmable_sent"],
            "content_id_view": content_id_view,
            "recent": recent,
            "recent_terminal": recent_terminal,
            "first_event_ts": first_event_ts,
            "last_event_ts": last_event_ts,
            "ring_capacity": ring_capacity,
            "legs": legs,
            "legs_since_ts": legs_since_ts,
            "legs_bucket_s": delivery_legs.BUCKET_S,   # readers derive reach
            "legs_partial_windows": legs_partial,
            "legs_write_errors": legs_write_errors,
            "legs_last_write_error_ts": legs_last_error_ts,
            "traces": traces,
            "health": health,
        }

    def recent(self, limit: Optional[int] = None) -> List[DeliveryEvent]:
        """Return recent events (newest last). ``limit`` clamps the
        returned list; ``None`` returns everything in the events
        table."""
        try:
            with self._connect() as conn:
                if limit is None:
                    cursor = conn.execute(
                        "SELECT ts, id, state, protocol, drop_reason, note, "
                        "source "
                        "FROM events ORDER BY rowid ASC"
                    )
                elif limit <= 0:
                    return []
                else:
                    cursor = conn.execute(
                        "SELECT ts, id, state, protocol, drop_reason, note, "
                        "source "
                        "FROM events ORDER BY rowid DESC LIMIT ?",
                        (limit,),
                    )
                rows = cursor.fetchall()
        except sqlite3.Error:
            return []
        if limit is not None and limit > 0:
            rows = list(reversed(rows))
        return [self._row_to_event(r) for r in rows]

    def history_for(self, msg_id: str) -> List[DeliveryEvent]:
        """All retained events for one message id, oldest first.

        Bounded by the ring cap — older events may have aged out. The
        durable trace lives in
        ``PersistentMessageQueue.message_lifecycle``; this is the
        fast in-memory-ish lookup."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT ts, id, state, protocol, drop_reason, note, source "
                    "FROM events WHERE id = ? ORDER BY rowid ASC",
                    (str(msg_id),),
                ).fetchall()
        except sqlite3.Error:
            return []
        return [self._row_to_event(r) for r in rows]

    @staticmethod
    def _row_to_event(
        row: Tuple[float, str, str, Optional[str], Optional[str], str, str],
    ) -> DeliveryEvent:
        ts, msg_id, state, protocol, drop_reason, note, source = row
        try:
            state_enum = DeliveryState(state)
        except ValueError:
            state_enum = DeliveryState.DROPPED
        dr_enum: Optional[DropReason] = None
        if drop_reason:
            try:
                dr_enum = DropReason(drop_reason)
            except ValueError:
                dr_enum = DropReason.UNKNOWN
        return DeliveryEvent(
            ts=ts, id=msg_id, state=state_enum,
            protocol=canonical_protocol(protocol), drop_reason=dr_enum,
            note=note or "", source=source or None,
        )

    # ── test helpers ───────────────────────────────────────────

    def _reset_for_tests(self) -> None:
        """Drop all rows. Production code must never call."""
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM counters")
                conn.execute("DELETE FROM events")
                conn.execute("DELETE FROM leg_buckets")
                conn.execute("DELETE FROM leg_meta")
                conn.commit()
        except sqlite3.Error:
            pass


# ── Process-wide singleton ───────────────────────────────────────────


_singleton: Optional[DeliveryCounters] = None
_singleton_lock = threading.Lock()


def get_singleton() -> DeliveryCounters:
    """Return the process-wide counter handle.

    All call sites in one process share this handle; multiple
    processes (gateway daemon + map daemon) construct independent
    handles that point at the same SQLite DB."""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = DeliveryCounters()
        return _singleton


def record(
    state: DeliveryState,
    msg_id: str,
    *,
    protocol: Optional[str] = None,
    drop_reason: Optional[DropReason] = None,
    note: str = "",
    content_id: str = "",
    recipient: str = "",
    source: Optional[str] = None,
) -> DeliveryEvent:
    """Module-level convenience — bumps the singleton's counters."""
    return get_singleton().record(
        state, msg_id,
        protocol=protocol, drop_reason=drop_reason, note=note,
        content_id=content_id, recipient=recipient, source=source,
    )


def snapshot(recent_limit: int = SNAPSHOT_RECENT_LIMIT) -> Dict[str, Any]:
    """Module-level convenience for the HTTP handler."""
    return get_singleton().snapshot(recent_limit=recent_limit)


# ── content_id_view state-file producer (dedup/identity arc STEP 4c) ──
#
# The 4b ``content_id_view`` rides ``/api/gateway/delivery`` for boxes that
# run a map daemon. But the cross-box JOIN's whole point is the active-active
# gateways — and one of them (moc3) is gateway-only and serves NO HTTP (the
# moc3 hardware constraint). So each active gateway PUBLISHES its view to an
# operator-owned state file the JOIN can ssh-collect (the lab-rollup ssh+cat
# pattern). The producer MUST run as the operator: root can't safely open the
# operator's WAL DB (its -wal/-shm would land root-owned and break writes),
# so the gateway process — which already owns the counters — writes the file.

CONTENT_ID_VIEW_STATE_SCHEMA = 2
"""Bump when the published envelope shape changes so a collector reading an
old file can tell. The inner ``content_id_view`` is versioned implicitly by
``compute_content_id_view``'s field set.

  schema 2 (STEP 6): added ``infra_hashes`` — the box's own gateway LXMF hash
  + its ``peer_gateway_destinations`` — so the cross-box JOIN can classify a
  dup to a gateway/peer recipient as infra-to-infra (benign, structurally
  residual) vs human-facing. A schema-1 file simply omits it; the JOIN then
  treats the recipient as unclassifiable = page-worthy "human" (never
  silently benign — honest_failure_modes #2)."""


def _sanitize_infra_hashes(value: Any) -> List[str]:
    """Normalize a published infra-hash list: lowercase, drop blanks /
    non-strings, order-stable dedupe. A non-list is treated as absent ([])."""
    if not isinstance(value, list):
        return []
    seen: set = set()
    out: List[str] = []
    for h in value:
        if not isinstance(h, str):
            continue
        norm = h.strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def content_id_view_state_path() -> Path:
    """``~/.local/share/meshforge/content_id_view.json`` — CO-LOCATED with
    ``delivery_counters.db`` (``default_db_path``'s dir).

    NOT ``~/.local/state`` (the lab-tooling convention): the gateway service
    runs under ``ProtectHome=read-only`` and its ``ReadWritePaths`` covers
    ``~/.local/share/meshforge`` (where the DB lives) but NOT ``~/.local/
    state`` — writing there hit ``Errno 30`` on every publish (the Issue #60
    sandbox-path-drift class, caught at live 4c activation: a silent write
    failure while the service stays active). Writing next to the DB inherits
    its already-proven-writable sandbox coverage. The lab tools live in
    ``~/.local/state`` only because they run as user-timer units without
    ``ProtectHome``.

    ``MESHFORGE_CONTENT_ID_VIEW_STATE`` (full path) overrides — a test seam
    (the suite points it at a tmp file so a test exercising the real gateway
    loop can't write the operator's actual data dir), also useful for ops.
    Mirrors ``MESHFORGE_DELIVERY_COUNTERS_DB``."""
    override = os.environ.get("MESHFORGE_CONTENT_ID_VIEW_STATE")
    if override:
        return Path(override)
    return (get_real_user_home() / ".local" / "share" / "meshforge"
            / "content_id_view.json")


def build_content_id_view_state(
    view: Dict[str, Any],
    *,
    host: Optional[str] = None,
    now: Optional[float] = None,
    unconfirmable_sent: Any = 0,
    infra_hashes: Any = None,
) -> Dict[str, Any]:
    """Pure: wrap a ``content_id_view`` in the published envelope.

    ``host`` lets the collector attribute a confirmed pair to the box that
    delivered it (the JOIN keys fleet dups on >1 DISTINCT host). ``ts`` lets
    the collector treat a stale file as a coverage gap rather than reading a
    frozen view as live (honest_failure_modes #2: absence != healthy).
    ``unconfirmable_sent`` (the mesh blind spot — sends on protocols with no
    delivery proof) rides alongside so the JOIN can keep it on its OWN line,
    never averaged into the dup/miss numbers (the #74 lesson).

    ``infra_hashes`` (STEP 6) is this box's known gateway/peer hashes — its
    own LXMF source hash + ``peer_gateway_destinations`` — so the JOIN can
    classify a dup whose recipient is itself a gateway (e.g. MeshAnchor
    ``58cecbd0``, in both gateways' peer lists) as infra-to-infra (benign,
    structurally residual) rather than a human-facing dup. Sanitized so junk
    can never crash the JOIN; defaults to an empty list (schema-2 always
    emits the key)."""
    usent = (int(unconfirmable_sent)
             if isinstance(unconfirmable_sent, (int, float))
             and not isinstance(unconfirmable_sent, bool) else 0)
    return {
        "schema": CONTENT_ID_VIEW_STATE_SCHEMA,
        "host": host if host is not None else socket.gethostname(),
        "ts": float(now) if now is not None else time.time(),
        "content_id_view": view,
        "unconfirmable_sent": usent,
        "infra_hashes": _sanitize_infra_hashes(infra_hashes),
    }


def write_content_id_view_state(
    *,
    view: Optional[Dict[str, Any]] = None,
    path: Optional[Path] = None,
    host: Optional[str] = None,
    now: Optional[float] = None,
    infra_hashes: Any = None,
) -> bool:
    """Best-effort: publish this process's ``content_id_view`` to the state
    file (atomic). NEVER raises — a publish failure must never touch the
    bridge. Returns True on success.

    ``view`` defaults to the live singleton's view (the gateway's own
    counters); tests pass it explicitly. A non-dict view (snapshot returned
    no block) is NOT published — an absent file is honestly "no data" to the
    collector, never a forged healthy zero.

    ``infra_hashes`` (STEP 6) is supplied by the gateway publish hook (own
    LXMF hash + ``peer_gateway_destinations``); the JOIN uses it to classify
    a dup's recipient infra-vs-human."""
    try:
        usent: Any = 0
        if view is None:
            snap = snapshot()
            view = snap.get("content_id_view")
            usent = snap.get("unconfirmable_sent", 0)
        payload_view = view
        if not isinstance(payload_view, dict):
            return False
        payload = build_content_id_view_state(
            payload_view, host=host, now=now, unconfirmable_sent=usent,
            infra_hashes=infra_hashes)
        target = Path(path) if path is not None else content_id_view_state_path()
        atomic_write_text(target, json.dumps(payload, separators=(",", ":")),
                          durable=False)  # regenerable, ts-enveloped (REL-1 SD)
        return True
    except Exception:
        logger.debug("content_id_view state publish failed", exc_info=True)
        return False


# ── Delivery snapshot state file — the map-less box's /api/gateway/delivery ──

DELIVERY_SNAPSHOT_STATE_SCHEMA = 1

#: One relative path shared by the WRITER (below) and the watchdog-probe
#: READER (``utils.watchdog_probes_gateway._DELIVERY_SNAPSHOT_SUBPATH``) —
#: two consumers of one artifact share ONE constant (honest_failure_modes
#: #5); a test pins the two equal. The reader cannot call
#: ``delivery_snapshot_state_path()``: it runs as root in the watchdog,
#: where ``get_real_user_home()`` is not the operator's home.
DELIVERY_SNAPSHOT_STATE_SUBPATH = os.path.join(
    ".local", "share", "meshforge", "delivery_snapshot.json")


def delivery_snapshot_state_path() -> Path:
    """Where this gateway publishes its full ``snapshot()`` (atomic JSON).

    Exists for the gateway-only box shape (moc3, found 2026-07-31): with
    meshforge-map disabled BY DESIGN nothing serves
    ``/api/gateway/delivery``, so the delivery watchdog probes sat
    permanently detector-blind on the one box whose delivery truth matters
    most. The probes cannot read the SQLite DB themselves — they run as
    root, and a root reader can strand root-owned WAL/SHM files in the
    operator's data dir (the #60-class trap) — so the gateway publishes,
    next to the DB (the same proven ``ReadWritePaths`` coverage as
    ``content_id_view.json``), and the probes fall back to this file when
    :5000 is unreachable.

    ``MESHFORGE_DELIVERY_SNAPSHOT_STATE`` (full path) overrides — a test
    seam, mirrors ``MESHFORGE_CONTENT_ID_VIEW_STATE``."""
    override = os.environ.get("MESHFORGE_DELIVERY_SNAPSHOT_STATE")
    if override:
        return Path(override)
    return get_real_user_home() / DELIVERY_SNAPSHOT_STATE_SUBPATH


def write_delivery_snapshot_state(
    *,
    snap: Optional[Dict[str, Any]] = None,
    path: Optional[Path] = None,
    host: Optional[str] = None,
    now: Optional[float] = None,
) -> bool:
    """Best-effort: publish the full ``snapshot()`` to the state file
    (atomic). NEVER raises — a publish failure must never touch the bridge.
    Returns True on success.

    The envelope carries ``ts`` so the reader can refuse a corpse: a stale
    file must read as "gateway not publishing" (indeterminate), never as a
    live observation (honest_failure_modes #2)."""
    try:
        if snap is None:
            snap = snapshot()
        if not isinstance(snap, dict):
            return False
        payload = {
            "schema": DELIVERY_SNAPSHOT_STATE_SCHEMA,
            "host": host if host is not None else socket.gethostname(),
            "ts": float(now) if now is not None else time.time(),
            "snapshot": snap,
        }
        target = (Path(path) if path is not None
                  else delivery_snapshot_state_path())
        atomic_write_text(target, json.dumps(payload, separators=(",", ":")),
                          durable=False)  # regenerable, ts-enveloped (REL-1 SD)
        return True
    except Exception:
        logger.debug("delivery snapshot state publish failed", exc_info=True)
        return False


def _reset_singleton_for_tests() -> None:
    """Test-only: drop the singleton. Production code must never call."""
    global _singleton
    with _singleton_lock:
        _singleton = None
