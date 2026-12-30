"""Send/queue mixin for :class:`RNSMeshtasticBridge`.

Part of the 2026-06-09 ``rns_bridge.py`` split (1,500-line rule,
``CLAUDE.md``). Pure code motion — no behaviour change.
``RNSMeshtasticBridge`` in ``rns_bridge.py`` is the only consumer.

Provided methods: ``send_to_rns``, ``_queue_send_rns``,
``_dispatch_rns_xform_spill``, ``enqueue_message``, ``get_queue_stats``,
``_drain_persistent_queue``.
"""

import logging
from dataclasses import dataclass
from typing import Dict, Optional

from gateway import bridge_trace
from gateway.bounded_rpc import bounded_call, default_on_wedge
from gateway.message_queue_models import (
    AGE_SANITY_CAP_S,
    M2R_MAX_AGE_S,
    SendDeferred,
)
from gateway import delivery_counters as _dc
from gateway import delivery_legs
from utils.radio_send import SendUnknown
from utils.tx_guard import assert_rns_tx_allowed

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RnsSendResult:
    """Outcome of :meth:`BridgeSendMixin.send_to_rns` — a bool that can explain
    itself (structural-dark row 2, ``oracle_rns_send_blind``).

    The old bare ``bool`` collapsed five distinct outcomes into one ``False``, so
    a real send exception was indistinguishable from a benign no-path at the
    call site and landed in the mesh oracle's *benign* bucket — under-counting
    real failures (honest_failure_modes #1: a degraded state mapped to a
    valid-looking value). ``__bool__`` keeps every existing truthiness call site
    working unchanged; ``reason`` is the new information.
    """

    ok: bool
    #: One of RNS_SEND_REASONS below.
    reason: str = ""
    #: exception text for ``send_error``; "" otherwise
    detail: str = ""

    def __bool__(self) -> bool:
        return self.ok


#: Closed reason vocabulary for :class:`RnsSendResult`. The oracle-delivery
#: probe's classifier consumes these (two consumers, one constant —
#: honest_failure_modes #5): grow BOTH together, pinned by
#: tests/test_oracle_delivery_probe.py::test_reason_vocabulary_lockstep_*.
RNS_SEND_REASONS = ("", "no_path", "circuit_open", "not_connected",
                    "no_lxmf_source", "broadcast_unsupported", "send_error")


class BridgeSendMixin:
    """Mixin: RNS/LXMF send paths + persistent-queue enqueue/drain."""

    def send_to_rns(
        self,
        message: str,
        destination_hash: bytes = None,
        title: str = None,
        fields: dict = None,
        *,
        source: Optional[str] = None,
    ) -> RnsSendResult:
        """Send a message to RNS network via LXMF.

        Optional ``title`` and ``fields`` let the caller carry structured
        sender identity (Mesh→RNS path uses this to surface the originating
        Meshtastic node's long_name + full id). When omitted, falls back
        to the legacy gateway-branded title with no extra fields — keeps
        the persistent-queue retry call site behavior unchanged.

        Returns an :class:`RnsSendResult` — truthy exactly where the old bare
        ``bool`` was truthy, plus a ``reason`` the caller can classify on.

        ``source`` is the transport the message came from; it names the
        delivery leg (BIC-2). Omitted, the send counts under ``?>rns``.
        """
        result = self._send_to_rns_once(
            message, destination_hash, title, fields, source=source)
        if not result:   # it left no delivery event: say so on the trace
            bridge_trace.mark(
                "failed", "rns", source=source, reason=result.reason,
                recipient=destination_hash.hex() if destination_hash else "")
        return result

    def _send_to_rns_once(self, message, destination_hash, title, fields, *,
                          source: Optional[str] = None) -> RnsSendResult:
        """``send_to_rns``'s one attempt."""
        if not self._connected_rns:
            logger.warning("Not connected to RNS")
            return RnsSendResult(False, "not_connected")

        if self._lxmf_source is None:
            logger.warning("LXMF source not initialized (partial RNS init)")
            return RnsSendResult(False, "no_lxmf_source")

        try:
            import RNS
            import LXMF

            if destination_hash:
                # Direct message
                hash_short = destination_hash.hex()[:8]
                # Issue #74: gate on the per-destination circuit BEFORE
                # any RNS RPC. A tripped/open circuit means this
                # destination recently wedged or failed repeatedly —
                # diving back into has_path/handle_outbound defeats the
                # breaker (it was write-only before this gate).
                if not self.can_send_to(hash_short):
                    logger.warning(
                        f"Send to {hash_short} blocked: circuit open "
                        f"(recent wedge/failures; retry after recovery window)"
                    )
                    return RnsSendResult(False, "circuit_open")
                # On-wedge composite: trip the circuit breaker for this
                # destination THEN run the default publish-+-counter hook.
                # The watchdog calls `os._exit(2)` after we return, so the
                # trip_open effect is process-local + brief — but it
                # still produces an observable side effect during the
                # abort window that tests with `exit_on_wedge=False`
                # rely on.
                def _on_wedge(label, target, timeout_s,
                              _hash=hash_short):
                    try:
                        if self._circuit_breaker is not None:
                            self._circuit_breaker.trip_open(
                                _hash, f"wedge:{label}"
                            )
                    except Exception:
                        # Isolated so the default publish+counter+abort
                        # still run — but VISIBLY (Issue #74): with
                        # exit_on_wedge=False a broken trip_open would
                        # otherwise be undetectable.
                        logger.exception(
                            "circuit trip_open failed during wedge "
                            "for %s", _hash,
                        )
                    default_on_wedge(label, target, timeout_s)
                if not bounded_call("rnsd.has_path",
                                    RNS.Transport.has_path, destination_hash,
                                    target=hash_short,
                                    timeout_s=3.0,
                                    on_wedge=_on_wedge):
                    bounded_call("rnsd.request_path",
                                 RNS.Transport.request_path, destination_hash,
                                 target=hash_short,
                                 timeout_s=5.0,
                                 on_wedge=_on_wedge)
                    # Wait briefly for path (interruptible on shutdown)
                    for _ in range(50):
                        if RNS.Transport.has_path(destination_hash):
                            break
                        if self._stop_event.wait(0.1):
                            break

                if not RNS.Transport.has_path(destination_hash):
                    logger.warning("No path to destination")
                    # Per-destination failure: feeds the threshold-based
                    # OPEN transition so repeated no-path sends stop
                    # hammering path requests (Issue #74).
                    self.record_send_failure(hash_short, "no path")
                    return RnsSendResult(False, "no_path")

                dest_identity = bounded_call("rnsd.identity_recall",
                                             RNS.Identity.recall,
                                             destination_hash,
                                             target=hash_short,
                                             timeout_s=3.0,
                                             on_wedge=_on_wedge)
                destination = RNS.Destination(
                    dest_identity,
                    RNS.Destination.OUT,
                    RNS.Destination.SINGLE,
                    "lxmf",
                    "delivery"
                )
            else:
                # Broadcast not directly supported in LXMF
                logger.info(
                    "Broadcast to RNS dropped: set rns.default_lxmf_destination "
                    "in gateway config to route broadcasts to one (string) or "
                    "many (list) LXMF peer(s)"
                )
                return RnsSendResult(False, "broadcast_unsupported")

            lxm = bounded_call(
                "rnsd.lxmessage_ctor",
                LXMF.LXMessage,
                destination,
                self._lxmf_source,
                message,
                title or "MeshForge Gateway",
                fields=fields,
                desired_method=LXMF.LXMessage.DIRECT,   # explicit (F12)
                target=hash_short,
                timeout_s=5.0,
                on_wedge=_on_wedge,
            )

            msg_id = delivery_legs.synth_id("lxmf")
            self._register_lxmf_delivery_callbacks(
                lxm, msg_id, destination_hash, message[:50],
                content_id=(fields or {}).get('meshforge_content_id', '') or '',
                source=source,
            )

            assert_rns_tx_allowed(kind="lxmf_outbound",
                                  detail=f"send_to_rns -> {hash_short}")
            bounded_call("rnsd.handle_outbound",
                         self._lxmf_router.handle_outbound, lxm,
                         target=hash_short,
                         timeout_s=15.0,
                         on_wedge=_on_wedge)
            self.record_send_success(hash_short)
            # BIC-2: the direct path's SENT. Only the queue path recorded
            # one, so CONFIRMED outran SENT 4.6x on moc (10-23). Fenced: the
            # message is already out, and a bookkeeping error reported as a
            # send failure would requeue it — a duplicate on the air.
            try:
                _dc.record(_dc.DeliveryState.SENT, msg_id=msg_id,
                           protocol="rns", source=source,
                           recipient=destination_hash.hex())
            except Exception as e:  # noqa: BLE001
                logger.warning("delivery counter SENT not recorded: %s", e)
                with self._stats_lock:
                    self.stats['delivery_record_errors'] = (
                        self.stats.get('delivery_record_errors', 0) + 1)
            return RnsSendResult(True)

        except Exception as e:
            logger.error(f"Failed to send to RNS: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1
            if destination_hash:
                self.record_send_failure(
                    destination_hash.hex()[:8], str(e)
                )
            return RnsSendResult(False, "send_error", str(e))

    def _register_rns_queue_senders(self, queue) -> None:
        """Register the two M→R queue senders. Both are gated on RNS being
        connected, so rows wait out an outage instead of burning the
        queue's 3-try budget on it (F4 review R2). "rns_xform" carries
        Hardening B's queue-full spill and F4's whole-message replay; the
        worker re-runs it through _process_mesh_to_rns."""
        ready = lambda: bool(self._connected_rns)  # noqa: E731
        # ROADMAP 6f: deferred or gated M→R rows expire after M2R_MAX_AGE_S.
        # on_terminal: each row's final outcome resolves the message it
        # carries — delivered / dropped counted exactly once (_m2r_accounting).
        queue.register_sender("rns", self._queue_send_rns, ready_fn=ready,
                              max_age_s=M2R_MAX_AGE_S,
                              on_terminal=self._m2r_on_terminal)
        queue.register_sender("rns_xform", self._dispatch_rns_xform_spill,
                              ready_fn=ready, max_age_s=M2R_MAX_AGE_S,
                              on_terminal=self._m2r_on_xform_terminal)

    @staticmethod
    def _m2r_defer_delay(payload: Dict) -> float:
        """No-path backoff (ROADMAP 6f): 15 s doubling per deferral, 5 min cap."""
        try:
            n = max(0, int(payload.get('_deferrals', 0) or 0))
        except (TypeError, ValueError):
            n = 0
        return float(min(15 * (2 ** min(n, 10)), 300))

    def _circuit_recovery_s(self) -> float:
        value = getattr(self._circuit_breaker, 'recovery_timeout', None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and value > 0:
            return float(value)
        return 60.0

    @staticmethod
    def _queued_seconds(payload: Dict) -> Optional[int]:
        """How long this row waited (from the queue's _queue_created_at), or
        None when unknowable — a clock jump is never reported as a wait."""
        from datetime import datetime
        try:
            created = datetime.fromisoformat(payload['_queue_created_at'])
        except (KeyError, TypeError, ValueError):
            return None
        waited = (datetime.now() - created).total_seconds()
        if waited < 0 or waited > AGE_SANITY_CAP_S:
            return None
        return int(waited)

    def _queue_send_rns(self, payload: Dict) -> bool:
        """Send handler for persistent queue - RNS destination."""
        message = payload.get('message', '')
        destination_hash = payload.get('destination_hash')

        if not self._connected_rns:
            return False

        # Issue #74: circuit gate BEFORE the try block — the inner
        # except would swallow a raise into `return False`, which the
        # queue classifies as an unknown error (one short retry, then
        # dead-letter). Raising with a retriable-pattern message
        # ("temporarily unavailable") makes RetryPolicy back off and
        # retry after the circuit's recovery window instead.
        if destination_hash:
            _gate_key = (
                destination_hash.hex()[:8]
                if isinstance(destination_hash, bytes)
                else str(destination_hash).lower()[:8]
            )
            if not self.can_send_to(_gate_key):
                # ROADMAP 6f: defer to the circuit's recovery window — not an
                # attempt. (The #74 retriable raise assumed a RetryPolicy the
                # bridge queue never had, so it burned the 3-try budget.)
                raise SendDeferred(self._circuit_recovery_s(),
                                   f"circuit open for {_gate_key}")

        try:
            import RNS
            import LXMF

            if not destination_hash:
                return False

            if isinstance(destination_hash, str):
                destination_hash = bytes.fromhex(destination_hash)
            hash_short = destination_hash.hex()[:8]

            def _on_wedge(label, target, timeout_s, _hash=hash_short):
                try:
                    if self._circuit_breaker is not None:
                        self._circuit_breaker.trip_open(
                            _hash, f"wedge:{label}"
                        )
                except Exception:
                    # See send_to_rns counterpart — visible failure
                    # over silent fallback (Issue #74).
                    logger.exception(
                        "circuit trip_open failed during wedge "
                        "for %s", _hash,
                    )
                default_on_wedge(label, target, timeout_s)

            if not bounded_call("rnsd.has_path",
                                RNS.Transport.has_path, destination_hash,
                                target=hash_short,
                                timeout_s=3.0,
                                on_wedge=_on_wedge):
                bounded_call("rnsd.request_path",
                             RNS.Transport.request_path, destination_hash,
                             target=hash_short,
                             timeout_s=5.0,
                             on_wedge=_on_wedge)
                # ROADMAP 6f: no in-worker busy-wait (it stalled every other
                # destination) — the path request is out; come back later.
                self.record_send_failure(hash_short, "no path")
                raise SendDeferred(self._m2r_defer_delay(payload), "no path")

            dest_identity = bounded_call("rnsd.identity_recall",
                                         RNS.Identity.recall, destination_hash,
                                         target=hash_short,
                                         timeout_s=3.0,
                                         on_wedge=_on_wedge)
            destination = RNS.Destination(
                dest_identity, RNS.Destination.OUT,
                RNS.Destination.SINGLE, "lxmf", "delivery"
            )

            # F4: a requeued M→R row carries the origin title + fields the
            # live send had; without them the retry arrives as an anonymous
            # "MeshForge Gateway" message.
            fields = payload.get('fields') or None
            queued_s = self._queued_seconds(payload)
            if queued_s is not None:
                # Late delivery is still delivery; say how late (6f, Q3).
                fields = dict(fields or {})
                fields['meshforge_queued_s'] = queued_s
            lxm = bounded_call(
                "rnsd.lxmessage_ctor",
                LXMF.LXMessage,
                destination, self._lxmf_source, message,
                payload.get('title') or "MeshForge Gateway",
                fields=fields,
                desired_method=LXMF.LXMessage.DIRECT,   # explicit (F12)
                target=hash_short, timeout_s=5.0, on_wedge=_on_wedge,
            )

            # Carry the queue row's id through the syn/ack ledger so
            # history_for(msg_id) joins QUEUED (enqueue) → SENT
            # (mark_delivered) → CONFIRMED (LXMF delivery callback).
            # _queue_msg_id is injected at dispatch time by the queue's
            # _worker; fallback covers direct callers that bypass the
            # queue plumbing (mostly tests).
            msg_id = (
                payload.get('_queue_msg_id')
                or delivery_legs.synth_id("lxmf")
            )
            self._register_lxmf_delivery_callbacks(
                lxm, msg_id, destination_hash, message[:50],
                content_id=(payload.get('content_id')
                            or payload.get('meshforge_content_id') or ''),
                source=delivery_legs.payload_source(payload),
            )

            assert_rns_tx_allowed(kind="lxmf_outbound",
                                  detail=f"_queue_send_rns -> {hash_short}")
            bounded_call("rnsd.handle_outbound",
                         self._lxmf_router.handle_outbound, lxm,
                         target=hash_short,
                         timeout_s=15.0,
                         on_wedge=_on_wedge)
            self.record_send_success(hash_short)
            return True

        except SendDeferred:
            raise
        except Exception as e:
            logger.error(f"Queue send to RNS failed: {e}")
            if destination_hash:
                _fail_key = (
                    destination_hash.hex()[:8]
                    if isinstance(destination_hash, bytes)
                    else str(destination_hash).lower()[:8]
                )
                self.record_send_failure(_fail_key, str(e))
            return False

    def _dispatch_rns_xform_spill(self, payload: Dict) -> bool:
        """Persistent-queue sender for Hardening B's M→R spill.

        Reconstructs a BridgedMessage from the spilled payload and runs it
        through the standard _process_mesh_to_rns pipeline so it gets
        proper fan-out + attempted/delivered/dropped accounting. Returns
        True so the queue marks the row delivered after dispatch (the
        underlying xform will re-spill or count drops on its own failure
        paths — we don't re-loop overflow back into rns_xform).

        While RNS is disconnected it returns False instead, so the row
        waits out the queue's backoff rather than replaying into a pipeline
        that can only drop it (F4: the RNS-down requeue lands here).
        """
        # Lazy import — BridgedMessage is defined in rns_bridge, which
        # imports this mixin at module top (circular otherwise). Matches
        # the MessageTransformMixin idiom for the 2026-06-09 split.
        from . import rns_bridge as _rns_bridge_module
        BridgedMessage = _rns_bridge_module.BridgedMessage
        if not self._connected_rns:
            return False
        try:
            metadata = dict(payload.get('metadata') or {})
            # A replay that raises again must not requeue itself forever.
            metadata['m2r_replay'] = True
            # BIC-2: the real origin (e.g. mqtt) for the leg; source_network
            # below stays "meshtastic" because it is a routing input.
            leg_source = delivery_legs.payload_source(payload)
            if leg_source:
                metadata['m2r_leg_source'] = leg_source
            queued_s = self._queued_seconds(payload)
            if queued_s is not None:
                metadata['m2r_queued_s'] = queued_s
            # Q17: a failed replay's retry rows keep the FIRST enqueue time.
            if payload.get('_queue_created_at'):
                metadata.setdefault('m2r_first_enqueued_at',
                                    payload['_queue_created_at'])
            msg = BridgedMessage(
                source_network="meshtastic",
                source_id=payload.get('source_id', '') or '',
                destination_id=payload.get('destination_id') or None,
                content=payload.get('content', '') or '',
                title=payload.get('title'),
                is_broadcast=bool(payload.get('is_broadcast', False)),
                content_id=payload.get('content_id', '') or '',
                metadata=metadata,
            )
        except Exception as e:
            logger.error(f"rns_xform spill dispatch failed: {e}")
            return False
        try:
            self._process_mesh_to_rns(msg)
        except Exception as e:  # noqa: BLE001
            # The replay already claimed its origin: a retry of this row would
            # count the message a second time. Done — with a witness.
            with self._stats_lock:
                self.stats['m2r_replay_raised'] = (
                    self.stats.get('m2r_replay_raised', 0) + 1)
            logger.error(f"rns_xform replay raised (not retried): {e}")
        return True

    def enqueue_message(self, message: str, destination: str, dest_type: str = "meshtastic",
                        priority: str = "normal",
                        ack_required: bool = False,
                        ack_origin_network: Optional[str] = None,
                        ack_origin_address: Optional[str] = None,
                        ack_timeout_seconds: int = 300,
                        **kwargs) -> Optional[str]:
        """
        Enqueue a message for reliable delivery.

        Args:
            message: Message content
            destination: Destination ID/hash
            dest_type: "meshtastic" or "rns"
            priority: "low", "normal", "high", or "urgent"
            ack_required: Issue #66 — opt in to application-layer ack.
                When True (and both origin fields are set), a successful
                delivery callback emits a synthetic ACK CanonicalMessage
                back to (ack_origin_network, ack_origin_address). When
                the destination doesn't ack within ack_timeout_seconds
                the periodic sweep emits a TIMEOUT ACK instead.
            ack_origin_network: where to route the synthetic ACK back to
                ("meshtastic" / "meshcore" / "rns"). Required when
                ack_required=True.
            ack_origin_address: address on ack_origin_network. Required
                when ack_required=True.
            ack_timeout_seconds: how long before emitting a TIMEOUT ACK.
                Defaults to 5 minutes (PersistentMessageQueue default).
            **kwargs: Additional parameters (channel, etc.)

        Returns:
            Message ID if enqueued, None if queue unavailable
        """
        # BIC-2: the leg stamp only — never a raw 'source' key handed to
        # every sender as well (re-review #6).
        leg_source = kwargs.pop('source', None)
        if not self._persistent_queue:
            # Fall back to direct send. ack_required is silently ignored
            # here — direct sends bypass the queue's pending-ack table,
            # so there's nothing to register. The textual fall-back is
            # already best-effort.
            if dest_type == "meshtastic":
                try:
                    return "direct" if self.send_to_meshtastic(
                        message, destination, kwargs.get('channel', 0),
                        source=leg_source) else None
                except SendUnknown:
                    return "unknown"   # not None: that means "send it yourself"
            else:
                dest_hash = kwargs.get('destination_hash')
                if isinstance(dest_hash, str):
                    dest_hash = bytes.fromhex(dest_hash)
                return "direct" if self.send_to_rns(
                    message, dest_hash, source=leg_source) else None

        # Map priority string to enum. MessagePriority is read lazily off
        # gateway.rns_bridge (the safe_import result lives there) so the
        # test idiom patch("gateway.rns_bridge.MessagePriority") keeps
        # governing this method after the 2026-06-09 split.
        from . import rns_bridge as _rns_bridge_module
        MessagePriority = _rns_bridge_module.MessagePriority
        priority_map = {
            "low": MessagePriority.LOW,
            "normal": MessagePriority.NORMAL,
            "high": MessagePriority.HIGH,
            "urgent": MessagePriority.URGENT,
        }
        msg_priority = priority_map.get(priority, MessagePriority.NORMAL)

        payload = {
            'message': message,
            'destination': destination,
            **kwargs
        }

        msg_id = self._persistent_queue.enqueue(
            payload=payload,
            destination=dest_type,
            priority=msg_priority,
            source=leg_source,   # BIC-2: a caller may name its leg
        )

        # Issue #66: register the pending-ack record so the LXMF
        # delivery callback / overdue sweep can synthesize back to
        # origin. Both origin fields must be present — silent skip
        # otherwise keeps the contract simple (caller forgot one, no
        # ack tracking, no surprise side effects).
        if (msg_id
                and ack_required
                and ack_origin_network
                and ack_origin_address):
            try:
                self._persistent_queue.register_pending_ack(
                    msg_id,
                    origin_network=ack_origin_network,
                    origin_address=ack_origin_address,
                    timeout_seconds=ack_timeout_seconds,
                )
            except Exception as e:
                logger.warning(
                    f"register_pending_ack failed for {msg_id[:8]}: {e}"
                )

        return msg_id

    def get_queue_stats(self) -> Dict:
        """Get persistent queue statistics."""
        if self._persistent_queue:
            return self._persistent_queue.get_stats()
        return {}

    def _drain_persistent_queue(self) -> None:
        """Process pending messages from the persistent queue.

        Called periodically from _bridge_loop when subsystems are healthy.
        Only drains messages destined for currently-connected subsystems.
        """
        if not self._persistent_queue:
            return
        try:
            self._persistent_queue.process_once(batch_size=5)
        except Exception as e:
            logger.warning(f"Persistent queue drain error: {e}")
