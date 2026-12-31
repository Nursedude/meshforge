"""Mesh ↔ RNS message transformation for RNSMeshtasticBridge.

Extracted from rns_bridge.py for file size compliance (CLAUDE.md #6).

Owns the bidirectional message conversion between Meshtastic and RNS/LXMF:
identity surfacing in LXMF envelopes, ``@address`` directed downlink
parsing, and persistent-queue requeuing on send failure.

Host class must provide:
- self.config (GatewayConfig)
- self.node_tracker (UnifiedNodeTracker)
- self.stats, self._stats_lock
- self.health (BridgeHealthMonitor)
- self._persistent_queue (PersistentMessageQueue or None)
- self.send_to_rns(content, destination_hash, *, title, fields)
- self.send_to_meshtastic(content, destination, channel)
- self._get_rns_destination(meshtastic_id) (defined here; override-able)
- self._reply_context (ReplyContextStore — Theme-A reply routing cache)
- self._identity_binder (IdentityBinder — Theme-A identity SSOT)
- self._correlation (BridgeCorrelationStore — Thread-2 durable reply mapping)
"""

import logging
from datetime import datetime
import re
import time
from typing import Optional

from utils.lxmface import seed_string_for_node

from .base_handler import (
    UNKNOWN_ORIGIN, chunk_for_mesh, dual_path_dedup_enabled, mesh_text_budget,
    dual_path_dedup_window_s, get_rf_tx_registry, is_already_bridged,
    mesh_origin_content_id, true_origin_downlink_enabled,
)
from .canonical_message import (
    compute_content_id, format_reply_token, parse_reply_token,
)
from gateway import bridge_trace
from .message_queue import MessagePriority
from ._peer_relay import PeerRelayMixin
from ._private_address import PrivateAddressMixin, relay_text
from utils.radio_send import SendUnknown

logger = logging.getLogger(__name__)

# Bridge matrix F14 (operator 2026-10-16): a DM is never fanned to the
# default LXMF list. When it was addressed to the gateway itself, the sender
# gets ONE short on-air notice per window — truth told in-app, never the
# content. <=200 bytes (one Meshtastic frame), no [RNS:] tag needed: it is a
# DM to one node, and its MQTT echo is addressed to the SENDER, not to us.
PRIVATE_REFUSED_NOTICE = (
    "MeshForge gateway: your DM was not delivered - no open RNS conversation. "
    "Post on the channel to reach RNS"
)
# Only TRUE where a session can open (rns.sessions_enabled) — on a
# sessions-off box this advice is impossible (non-author read W2).
PRIVATE_REFUSED_NOTICE_SESSIONS = ", or reply after an RNS user messages you"
PRIVATE_NOTICE_WINDOW_S = 600.0

# Synthetic / bridge-tag content prefixes excluded from reply routing.
# [delivered:/[failed:/[timeout: are Issue #66 ACK synthetics; [Mesh:/[MC:/
# [ch are sibling-bridge injection tags (MeshAnchor re-emit shapes). None of
# these is a human reply, so they must neither seed the reply-context memory
# nor be auto-directed as a downlink ([RNS: is covered separately by
# is_already_bridged).
#: "@everyone text" is public whatever the gateway remembers. No Meshtastic short
#: name is longer than 4 characters, so it can hide nobody's.
EVERYONE_WORD = "@everyone"

_REPLY_EXCLUDED_PREFIXES = (
    "[delivered:", "[failed:", "[timeout:", "[Mesh:", "[MC:", "[ch",
    "✗ Not sent",      # a gateway's own notice (_private_address.py)
    "Sent privately to",   # likewise (_say_it_went_privately)
)


class MessageTransformMixin(PrivateAddressMixin, PeerRelayMixin):
    """Mixin: bidirectional Mesh↔RNS message processing + queue requeue."""

    # --- Theme-A step 1: reply routing helpers ---

    def _reply_routing_on(self) -> bool:
        """Strict read of rns.reply_routing_enabled (default False).

        ``is True`` deliberately: MagicMock test configs and malformed
        gateway.json values are truthy-but-not-True and must read as OFF,
        preserving legacy broadcast behavior everywhere the flag wasn't
        explicitly enabled.
        """
        rns_cfg = getattr(self.config, 'rns', None)
        return getattr(rns_cfg, 'reply_routing_enabled', False) is True

    def _dual_path_dedup_on(self) -> bool:
        """Delegates to the base_handler SSOT read (strict is-True)."""
        return dual_path_dedup_enabled(self.config)

    def _dual_path_dedup_window(self) -> float:
        """Delegates to the base_handler SSOT read (TTL-clamped)."""
        return dual_path_dedup_window_s(self.config)

    def _identity_on(self) -> bool:
        """Strict read of rns.cross_protocol_identity_enabled (default False).

        Theme-A step 2. Same ``is True`` discipline as _reply_routing_on —
        MagicMock configs and malformed values read as OFF, keeping the
        identity SSOT (population + resolution) inert unless explicitly
        enabled.
        """
        rns_cfg = getattr(self.config, 'rns', None)
        return getattr(rns_cfg, 'cross_protocol_identity_enabled', False) is True

    def _sessions_on(self) -> bool:
        """Strict read of rns.sessions_enabled (default False).

        Theme-A step 3. Same ``is True`` discipline as the other gates —
        MagicMock configs and malformed values read as OFF, keeping the
        session layer (touches + DM-to-gateway routing + sweep) inert
        unless explicitly enabled.
        """
        rns_cfg = getattr(self.config, 'rns', None)
        return getattr(rns_cfg, 'sessions_enabled', False) is True

    def _own_mesh_node_id(self) -> Optional[str]:
        """The gateway's own Meshtastic node id, normalized ``!hex8``.

        Config-first: meshtastic.gateway_node_id (operator-supplied).
        None when unset/malformed — DM-to-gateway detection then no-ops
        and such traffic falls through to today's broadcast behavior.
        """
        mesh_cfg = getattr(self.config, 'meshtastic', None)
        raw = getattr(mesh_cfg, 'gateway_node_id', '') or ''
        if not isinstance(raw, str):
            return None
        norm = raw.strip().lower()
        return norm if re.match(r'^![0-9a-f]{8}$', norm) else None

    def _maybe_touch_session_r2m(self, msg, destination,
                                 original_body, lxmf_fields) -> None:
        """R→M directed delivery succeeded → open/refresh the session.

        Theme-A step 3. ``destination`` is the resolved ``!hex8`` mesh id;
        ``msg.source_id`` is the RNS peer hash. Carries its OWN exclusion
        check — the ``@addr`` rung resolves OUTSIDE the step-1 gated
        block, so peer-gateway sources / bridge-origin copies that used
        ``@addr`` must be excluded here too. Never raises.
        """
        try:
            if not (self._sessions_on() and destination and msg.source_id):
                return
            if self._reply_excluded(original_body, lxmf_fields,
                                    msg.source_id or ''):
                return
            self._sessions.touch(destination, msg.source_id)
        except Exception as e:
            logger.debug(f"session touch (r2m) failed: {e}")

    def _peer_gateway_hash_set(self) -> set:
        """Normalized lowercase set of peer gateway LXMF hashes."""
        try:
            peer_hexes = self.config.rns.get_peer_gateway_destinations()
        except (AttributeError, TypeError):
            return set()
        if not isinstance(peer_hexes, (list, tuple)):
            return set()
        return {
            h.lower() for h in peer_hexes
            if isinstance(h, str) and len(h) == 32
        }

    def _reply_excluded(self, body: str, lxmf_fields: dict,
                        source_id: str = '') -> bool:
        """True when a message must not participate in reply routing.

        Excludes anything that is not a human-authored original: content
        already carrying a bridge tag ([RNS: via is_already_bridged, plus
        the sibling-bridge / ACK-synthetic prefixes), gateway-bridged
        copies (any meshforge_source_network / meshforge_relayed_by marker
        — the M→R fan-out a PEER gateway receives is a broadcast to
        re-broadcast, never a reply to auto-direct), and traffic from a
        configured peer gateway hash (infrastructure, not a user).
        Genuine NomadNet/Sideband replies carry none of these.
        """
        stripped = (body or '').lstrip()
        if is_already_bridged(stripped):
            return True
        if stripped.startswith(_REPLY_EXCLUDED_PREFIXES):
            return True
        fields = lxmf_fields or {}
        if fields.get('meshforge_source_network'):
            return True
        if fields.get('meshforge_relayed_by'):
            return True
        if source_id and source_id.lower() in self._peer_gateway_hash_set():
            return True
        return False

    def _resolve_reply_token(self, token) -> Optional[str]:
        """Canonical reply token → validated Meshtastic node id, or None.

        Only the meshtastic protocol is honored this step; the address is
        re-validated through _resolve_mesh_destination (the token is
        untrusted wire data).
        """
        proto, addr = parse_reply_token(token)
        if proto != 'meshtastic' or not addr:
            return None
        return self._resolve_mesh_destination(addr)

    def _process_mesh_to_rns(self, msg):
        """Process message from Meshtastic to RNS.

        Identity is carried in the LXMF title and fields dict so that
        RNS peers (NomadNet etc.) can distinguish which Meshtastic node
        a bridged message originated from. Body stays clean.

        On send failure for non-broadcast messages, attempts to persist
        to the persistent queue for later retry.
        """
        # Every message ends in exactly ONE of delivered / dropped (see
        # _m2r_accounting). A replay of an attempted message claims its
        # origin: the attempt was already counted.
        meta0 = msg.metadata if isinstance(msg.metadata, dict) else {}
        attempt_counted = self._m2r_claim_replay(meta0.get('m2r_origin'))
        outcome_counted = False
        sent_count = 0  # read by the except path: never requeue a sent copy
        untried: list = []  # receivers a raise mid-fan-out would skip
        try:
            content = msg.content

            # Our OWN node's DM coming back — e.g. the MQTT echo of an F14
            # refusal notice. Not a user's DM: skip before any failure
            # accounting so mesh_to_rns_private_refused / the health record
            # mean "a user's DM was refused" (non-author read W1). Own-node
            # BROADCASTS (web UI sends) still bridge, deliberately.
            own = self._own_mesh_node_id()
            if (own and not msg.is_broadcast
                    and (msg.source_id or "").lower() == own):
                with self._stats_lock:
                    self.stats['mesh_to_rns_own_echo_skipped'] = (
                        self.stats.get('mesh_to_rns_own_echo_skipped', 0) + 1)
                logger.debug("Mesh→RNS: own-node DM echo skipped")
                bridge_trace.mark("not_sent", "rns", reason="this gateway's own DM")
                if attempt_counted:  # cannot happen in practice; never leak
                    self._m2r_count('dropped')
                return
            if not attempt_counted:  # an own echo is not a user message
                with self._stats_lock:
                    self.stats['mesh_to_rns_attempted'] += 1
                attempt_counted = True

            long_name = ""
            short_name = ""
            if msg.source_id and getattr(self, 'node_tracker', None):
                try:
                    node = self.node_tracker.get_node_by_mesh_id(msg.source_id)
                    if node:
                        long_name = node.name or ""
                        short_name = getattr(node, 'short_name', '') or ""
                except Exception as e:
                    logger.debug(f"node_tracker lookup failed for {msg.source_id}: {e}")

            source_id = msg.source_id or UNKNOWN_ORIGIN
            if long_name:
                title = f"{long_name} ({source_id}) via Meshtastic"
            else:
                title = f"{source_id} via Meshtastic"

            # Theme-A step 1: canonical reply token — always emitted (pure
            # metadata; lets compliant RNS clients/gateways address a reply
            # without the manual @id syntax).
            reply_token = format_reply_token("meshtastic", source_id)

            # Theme-A step 2: identity SSOT population (gated, throttled in
            # the binder). Active mesh talkers become contacts; re-bridged /
            # synthetic content never does.
            if (self._identity_on() and msg.source_id
                    and not self._reply_excluded(content, {})):
                self._identity_binder.populate(
                    'meshtastic', msg.source_id.lower(), long_name)

            fields = {
                "meshforge_from_id": source_id,
                "meshforge_from_long": long_name,
                "meshforge_from_short": short_name,
                "meshforge_channel": (msg.metadata or {}).get("channel", ""),
                "meshforge_source_network": "meshtastic",
                "meshforge_reply_to": reply_token,
                # Canonical LXMFace seed for the originating mesh node — pure
                # metadata, lets avatar-aware downstream clients render the
                # right face even though bridged messages aggregate under the
                # gateway's LXMF source hash (Issue #35).
                "meshforge_from_avatar_seed": seed_string_for_node(source_id),
                # Logical content identity (dedup/identity arc, STEP 2b —
                # measure-only): carry the id minted at the mesh ingress so the
                # SAME logical message is recognizable to the receiving RNS
                # client AND to a sibling gateway that re-injects it (the
                # cross-gateway dup-A correlation). '' when unminted.
                "meshforge_content_id": getattr(msg, 'content_id', '') or '',
            }
            # ROADMAP 6f: a replayed message says how long it waited.
            queued_s = (msg.metadata or {}).get('m2r_queued_s')
            if isinstance(queued_s, int) and not isinstance(queued_s, bool):
                fields["meshforge_queued_s"] = queued_s

            # Theme-A step 3: a Meshtastic DM addressed to the gateway's
            # OWN node is the private-reply channel. When sessions are on
            # and the sender has an active session, route the content as
            # a single private LXMF send to that peer instead of the
            # broadcast fan-out today's lookup miss would trigger. Flag
            # off / own-id unknown / synthetic content → fall through to
            # today's behavior unchanged. No-session → log + fall through
            # (the 06-03 'broadcast fallback' was REVERSED by the operator
            # 2026-10-16, bridge matrix F14: a no-session DM is refused below
            # and the sender told — never fanned to the default list).
            own_id = self._own_mesh_node_id() if self._sessions_on() else None
            if (own_id and not msg.is_broadcast and msg.destination_id
                    and msg.destination_id.lower() == own_id
                    and msg.source_id
                    and not self._reply_excluded(content, {})):
                peer_hex = self._sessions.lookup(msg.source_id)
                dest_bytes = None
                if peer_hex:
                    try:
                        dest_bytes = bytes.fromhex(peer_hex)
                    except (ValueError, TypeError):
                        dest_bytes = None
                if dest_bytes and self.send_to_rns(
                        content, dest_bytes, title=title, fields=fields,
                        source=self._leg_source(msg)):
                    sent_count = 1  # on the wire: a raise below must not requeue
                    self._sessions.touch(msg.source_id, peer_hex)
                    self._arm_private_answer(msg.source_id, peer_hex, reply_token)
                    with self._stats_lock:
                        self.stats['session_routed_m2r'] = (
                            self.stats.get('session_routed_m2r', 0) + 1)
                        self.stats['messages_mesh_to_rns'] += 1
                        self.stats['mesh_to_rns_delivered'] += 1
                    outcome_counted = True
                    self.health.record_message_sent("mesh_to_rns")
                    # No content in the journal: a session DM is private.
                    logger.info(
                        f"Bridge Mesh→RNS (session): {title} -> "
                        f"{peer_hex[:8]} ({len(content)} chars)")
                    return
                if dest_bytes:
                    # The session resolved a peer and its send failed: retry
                    # at THAT peer. Falling through would refuse it under F14
                    # and tell the sender there is no conversation (F1).
                    requeued = self._requeue_failed_message(
                        msg, "rns", rns_destinations=[dest_bytes],
                        title=title, fields=fields,
                        origin=self._m2r_new_origin(),
                        session=(msg.source_id, peer_hex, reply_token))
                    with self._stats_lock:
                        key = ('session_m2r_requeued' if requeued
                               else 'session_m2r_dropped')
                        self.stats[key] = self.stats.get(key, 0) + 1
                        self.stats['errors'] += 1
                        if not requeued:
                            self.stats['mesh_to_rns_dropped'] += 1
                    outcome_counted = True  # requeued = pending; never twice
                    logger.warning(
                        f"Mesh→RNS (session): send to {peer_hex[:8]} failed — "
                        f"{'requeued at that peer' if requeued else 'NOT requeued (dedup/queue)'}")
                    self.health.record_message_failed(
                        "mesh_to_rns", requeued=requeued)
                    return
                if not peer_hex:
                    with self._stats_lock:
                        self.stats['session_dm_no_session'] = (
                            self.stats.get('session_dm_no_session', 0) + 1)
                    logger.info(
                        f"Mesh→RNS DM-to-gateway from {msg.source_id} with "
                        f"no active session — refused, never fanned (F14)")
                # a corrupt session (bad hex) falls through to F14's refusal

            # Build destination list. Direct DM short-circuits to a single recipient;
            # broadcast fans out to every default_lxmf_destination configured.
            destinations: list = []
            directed_m2r_dest = None
            if msg.destination_id and not msg.is_broadcast:
                direct = self._get_rns_destination(msg.destination_id)
                if direct:
                    destinations.append(direct)
                    directed_m2r_dest = direct

            if not destinations and msg.destination_id and not msg.is_broadcast:
                # F14: a DM that resolved to no single recipient is REFUSED —
                # the default list includes peer gateways that re-emit on RF,
                # so a fan-out publishes it. (A non-broadcast with NO
                # destination carries no private fact and keeps the fan-out.)
                outcome_counted = True  # the refusal counts dropped itself
                self._refuse_private_fanout(msg, content)
                return

            if not destinations:
                for hex_str in self.config.rns.get_lxmf_destinations():
                    try:
                        destinations.append(bytes.fromhex(hex_str))
                    except ValueError:
                        logger.warning(f"Invalid default_lxmf_destination hex: {hex_str!r}")

            # REPLY-1 B: only a message for ONE person lets their plain answer
            # go back privately. The channel fan-out used to do it for every
            # receiver, so their next public words went to one node, unsaid
            # (live 2026-12-30). Never for synthetic content or peer gateways.
            record_ok = (
                directed_m2r_dest is not None
                and msg.source_id
                and not self._reply_excluded(content, {})
                and directed_m2r_dest.hex().lower() not in self._peer_gateway_hash_set()
            )

            if not destinations:
                bridge_trace.mark("failed", "rns", reason="no RNS destination configured")
            bridge_trace.plan("rns", [d.hex() for d in destinations])
            sent_count = 0
            failed_legs = []
            for n, dest_hash in enumerate(destinations, 1):
                untried = destinations[n:]
                if self.send_to_rns(content, dest_hash, title=title, fields=fields,
                                    source=self._leg_source(msg)):
                    sent_count += 1
                    if record_ok:
                        self._arm_private_answer(
                            msg.source_id, dest_hash.hex().lower(), reply_token)
                    # Theme-A step 3: a successful DIRECTED M→R DM opens/
                    # refreshes the session (broadcast fan-out never does).
                    if (self._sessions_on()
                            and directed_m2r_dest is not None
                            and dest_hash == directed_m2r_dest
                            and msg.source_id
                            and not self._reply_excluded(content, {})):
                        self._sessions.touch(
                            msg.source_id, dest_hash.hex().lower())
                else:
                    failed_legs.append(dest_hash)

            if sent_count and failed_legs:
                # F4 review R5: one leg landing must not erase a sibling's
                # retry — requeue only the legs that failed.
                if not self._requeue_failed_message(
                        msg, "rns", rns_destinations=failed_legs,
                        title=title, fields=fields):
                    # Dedup/queue-full drop: the message was partly delivered,
                    # so no health failure — but never silent (review F3).
                    with self._stats_lock:
                        self.stats['mesh_to_rns_requeue_dropped'] = (
                            self.stats.get('mesh_to_rns_requeue_dropped', 0) + 1)
                    logger.warning(
                        "Mesh→RNS: retry of failed leg(s) "
                        f"{[d.hex()[:8] for d in failed_legs]} NOT queued "
                        "(dedup/queue)")

            if sent_count:
                if len(destinations) > 1:
                    logger.info(f"Bridge Mesh→RNS: {title} → {sent_count}/{len(destinations)} dest(s) — {content[:50]}")
                else:
                    logger.info(f"Bridge Mesh→RNS: {title} — {content[:50]}")
                with self._stats_lock:
                    self.stats['messages_mesh_to_rns'] += 1
                    self.stats['mesh_to_rns_delivered'] += 1
                outcome_counted = True
                self.health.record_message_sent("mesh_to_rns")
            elif msg.is_broadcast:
                # Broadcast that didn't land — debug-only, not an error. Could be no
                # default_lxmf_destination configured, or all configured peers were
                # unreachable; either way, broadcast best-effort delivery is fine.
                logger.debug(f"Mesh→RNS broadcast not delivered: {content[:30]}...")
                with self._stats_lock:
                    self.stats['mesh_to_rns_dropped'] += 1
                outcome_counted = True
            else:
                logger.warning(f"Failed to bridge Mesh→RNS: {content[:30]}...")
                with self._stats_lock:
                    self.stats['errors'] += 1
                # F4: retry each failed leg at the hash it already resolved
                # to — never re-resolve, which could widen a DM's audience.
                # Requeued = PENDING (the queue reports the outcome); only an
                # un-queueable failure is dropped now.
                requeued = self._requeue_failed_message(
                    msg, "rns", rns_destinations=destinations,
                    title=title, fields=fields,
                    origin=self._m2r_new_origin())
                if not requeued:
                    self._m2r_count('dropped')
                outcome_counted = True
                self.health.record_message_failed("mesh_to_rns", requeued=requeued)

        except Exception as e:
            logger.error(f"Error bridging Mesh→RNS: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1
                if not attempt_counted:  # raised before the attempt count
                    self.stats['mesh_to_rns_attempted'] += 1
            try:
                self.health.record_error("rns", e)
            except Exception:  # noqa: BLE001 — the outcome below must land
                logger.exception("Mesh→RNS: health.record_error raised")
            requeued = False
            if sent_count:
                # Already on the wire: a retry would be a duplicate.
                logger.warning("Mesh→RNS: raised after a send — not requeued")
                for dest in untried:
                    bridge_trace.mark("failed", "rns", dest.hex(),
                                      "internal error before this receiver was tried")
                if not outcome_counted:
                    self._m2r_count('delivered')
            elif outcome_counted:
                pass
            elif (msg.metadata or {}).get('m2r_replay'):
                logger.warning("Mesh→RNS: replay raised again — not requeued")
                bridge_trace.mark("failed", "rns", reason="internal error on replay")
                self._m2r_count('dropped')
            else:
                requeued = self._requeue_failed_message(
                    msg, "rns", origin=self._m2r_new_origin())
                if not requeued:
                    self._m2r_count('dropped')
                    bridge_trace.mark("failed", "rns", reason="internal error, not queued")
            try:
                self.health.record_message_failed("mesh_to_rns",
                                                  requeued=requeued)
            except Exception:  # noqa: BLE001 — never escape after claiming
                logger.exception("Mesh→RNS: health.record_message_failed raised")

    def _get_rns_destination(self, meshtastic_id: str) -> Optional[bytes]:
        """Look up RNS destination hash for a Meshtastic node ID.

        node_tracker first (live discovery); Theme-A step 2 falls back to
        the identity SSOT (contact mapping) when gated on — an operator
        link or conservative auto-bind can route a directed M→R DM that
        discovery alone couldn't.
        """
        if hasattr(self, 'node_tracker') and self.node_tracker:
            node = self.node_tracker.get_node_by_mesh_id(meshtastic_id)
            if node and hasattr(node, 'rns_hash') and node.rns_hash:
                return node.rns_hash
        if self._identity_on() and meshtastic_id:
            rns_hex = self._identity_binder.resolve(
                'meshtastic', meshtastic_id.lower(), 'rns')
            if rns_hex:
                try:
                    dest = bytes.fromhex(rns_hex)
                except (ValueError, TypeError):
                    logger.warning(
                        f"identity rns address unconvertible: {rns_hex!r}")
                    return None
                with self._stats_lock:
                    self.stats['identity_resolved_m2r'] = (
                        self.stats.get('identity_resolved_m2r', 0) + 1)
                return dest
        return None

    @staticmethod
    def _leg_source(msg) -> str:
        """BIC-2: the transport a message came in on. source_network stays
        "meshtastic" for MQTT ingress (a routing input), so the leg reads the
        origin: a replayed spill carries it in metadata, a live MQTT message
        as origin=MQTT — both land on mqtt>rns (review F1). A leg is
        "came in on > went out on", so an MQTT-origin message relayed to
        peer gateways is mqtt>rns too (re-review #6, by design)."""
        leg = (msg.metadata or {}).get('m2r_leg_source')
        if leg:
            return leg
        origin = getattr(msg, 'origin', None)
        if getattr(origin, 'value', origin) == 'mqtt':   # enum or plain str
            return 'mqtt'
        return msg.source_network

    def _requeue_failed_message(self, msg, destination: str,
                                rns_destinations=None, title=None,
                                fields=None, origin=None,
                                session=None) -> bool:
        """Persist a failed message to the persistent queue for later retry.

        Args:
            msg: The message that failed to send (BridgedMessage or CanonicalMessage).
            destination: Target network ("rns" or "meshcore"). NOT
                "meshtastic": a raw row carries no receiver, and the radio
                sender reads that as everyone, so a private message went out
                as a broadcast. Use _requeue_failed_chunks.
            rns_destinations: for "rns", the LXMF hashes the send already
                resolved — one "rns" row each, in the shape _queue_send_rns
                reads (bridge matrix F4). Without them an "rns" message is
                replayed whole through _process_mesh_to_rns ("rns_xform"),
                so F14 and the broadcast fan-out decide again at retry time.
            title, fields: the LXMF title/fields the live send carried.
            origin, session: M→R outcome accounting (_m2r_accounting) — the
                rows carry ``origin`` and the message is tracked PENDING on
                as many rows as were actually persisted.

        Returns:
            True if message was successfully persisted, False otherwise.
        """
        if destination == "meshtastic":
            logger.error("Refused to queue a raw message for the radio: "
                         "its receiver would be lost")
            return False
        if not self._persistent_queue:
            return False

        try:
            # Handle both BridgedMessage (source_id) and CanonicalMessage (source_address)
            source_id = getattr(msg, 'source_id', None) or getattr(msg, 'source_address', '')
            dest_id = getattr(msg, 'destination_id', None) or getattr(msg, 'destination_address', '')
            # BridgedMessage.__post_init__ centralizes bytes→str (Hardening C);
            # CanonicalMessage may still arrive with non-str content, so guard.
            content = msg.content
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            elif not isinstance(content, str):
                content = ""
            # Phase-4 coordination key, recomputed HERE from the message's
            # own metadata (review 2026-07-01: this requeue previously
            # dropped it, leaving the dispatch-time cid re-check inert on
            # the subsystem-flap retry — a true-origin delivery of the same
            # logical message registers cid-only, so the retry transmitted
            # a duplicate). Recomputed rather than passed in because this
            # helper is also called from except handlers where the
            # enqueue-time cid may never have been computed.
            metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
            lxmf_fields = metadata.get('lxmf_fields') or {}
            dedup_cid = mesh_origin_content_id(
                lxmf_fields.get('meshforge_from_id')
                if isinstance(lxmf_fields, dict) else None,
                content)
            # ROADMAP 6f: M→R retry rows are NORMAL so a long single-peer
            # outage sheds its OWN oldest rows under pressure, never fresh
            # traffic (Q16), and a row continuing an older wait keeps its
            # first enqueue time (Q17).
            first_enqueued = None
            if destination == "rns":
                try:
                    first_enqueued = datetime.fromisoformat(
                        metadata.get('m2r_first_enqueued_at'))
                except (TypeError, ValueError):
                    first_enqueued = None
            if destination == "rns" and rns_destinations is not None:
                # Resolved legs, possibly none — an empty list has nothing
                # to retry at, and replaying it would only loop (review R3).
                fields = dict(fields or {})
                persisted = 0
                if origin:  # before the first row can reach a terminal
                    self._m2r_track(origin, len(rns_destinations) or 1, session)
                try:
                    for dest_hash in rns_destinations:
                        dest_hex = dest_hash.hex()
                        try:
                            persisted += bool(self._persistent_queue.enqueue(
                                payload={
                                    'message': content,
                                    # 'destination' keys the queue's dedup
                                    # hash — without it every leg of a
                                    # fan-out collapses into the first row.
                                    'destination': dest_hex,
                                    'destination_hash': dest_hex,
                                    'title': title,
                                    'fields': fields,
                                    'source_id': source_id,
                                    'content_id': (
                                        fields.get('meshforge_content_id')
                                        or dedup_cid),
                                    **({'m2r_origin': origin}
                                       if origin else {}),
                                },
                                destination="rns",
                                priority=MessagePriority.NORMAL,
                                created_at=first_enqueued,
                                source=self._leg_source(msg),
                            ))
                        except Exception as e:  # noqa: BLE001
                            # A raising enqueue (sqlite locked / disk I/O)
                            # is THIS leg not persisted — the legs already
                            # written are live rows and keep it pending.
                            with self._stats_lock:
                                self.stats['m2r_requeue_enqueue_errors'] = (
                                    self.stats.get(
                                        'm2r_requeue_enqueue_errors', 0) + 1)
                            logger.error(
                                f"Mesh→RNS requeue: enqueue for "
                                f"{dest_hex[:8]} raised: {e}")
                finally:
                    if origin:
                        self._m2r_settle(origin, persisted)
                # enqueue() returns None on a dedup/queue-full drop: True
                # here must mean a row exists (review R4).
                return persisted > 0
            elif destination == "rns":
                if origin:
                    metadata = {**metadata, 'm2r_origin': origin}
                    self._m2r_track(origin, 1, session)
                ok = False
                try:
                    ok = bool(self._persistent_queue.enqueue(
                    payload={
                        'source_id': source_id,
                        'destination_id': dest_id or "",
                        'content': content,
                        'title': getattr(msg, 'title', None),
                        'is_broadcast': bool(getattr(msg, 'is_broadcast', False)),
                        'content_id': getattr(msg, 'content_id', '') or '',
                        'metadata': metadata,
                    },
                    destination="rns_xform",
                    priority=MessagePriority.NORMAL,
                    # Always None today: the only no-hash requeue is the
                    # except path, which refuses replays — kept so a future
                    # caller cannot silently restart the 24 h.
                    created_at=first_enqueued,
                    source=self._leg_source(msg),
                    ))
                finally:
                    if origin:  # a raise below still releases the origin
                        self._m2r_settle(origin, 1 if ok else 0)
                return ok
            else:
                self._persistent_queue.enqueue(
                    payload={
                        'message': content,
                        'source_id': source_id,
                        'destination_id': dest_id or "",
                        'metadata': msg.metadata or {},
                        'content_id': dedup_cid,
                    },
                    destination=destination,
                    priority=MessagePriority.HIGH,
                    source=self._leg_source(msg),
                )
            logger.debug(f"Failed message re-queued to persistent storage ({destination})")
            return True
        except Exception as e:
            logger.error(f"Failed to persist message for retry: {e}")
            return False

    def _requeue_failed_chunks(self, chunks, destination_node,
                               target: str = "meshtastic",
                               content_id: str = "") -> bool:
        """Persist already-chunked, byte-bounded RNS→Mesh content for retry.

        Used by the direct-send path on PARTIAL failure. Each chunk is
        enqueued as its own ``message``-shaped item (key ``destination`` — what
        the queue's meshtastic sender reads to route a DM) so the retry ships
        bounded packets to the right target, rather than re-queuing the whole
        un-chunked original (which the retry would truncate and broadcast).
        Returns True if at least one chunk was persisted.

        Marks each chunk that could not be saved as lost: with no queue,
        or a write that raised, nothing else records it. (The
        queue records its own refusals: full, or a duplicate.)
        """
        if not chunks:
            return False
        who = bridge_trace.mesh_recipient(destination_node)
        if not self._persistent_queue:
            for _ in chunks:
                bridge_trace.mark("lost", "meshtastic", who,
                                  "not sent, no queue to retry from")
            return False
        requeued = 0
        for chunk in chunks:
            try:
                if self._persistent_queue.enqueue(
                    payload={
                        'message': chunk,
                        'channel': self.config.meshtastic.channel,
                        'source_id': '',
                        'destination': destination_node,
                        # Phase-4 coordination key — carried on the retry
                        # too (review 2026-07-01: dropping it here left the
                        # dispatch cid re-check inert on the partial-failure
                        # retry leg).
                        'content_id': content_id,
                    },
                    destination=target,
                    priority=MessagePriority.HIGH,
                    source="rns",
                ):
                    requeued += 1
            except Exception as e:
                logger.error(f"Failed to persist RNS→Mesh chunk for retry: {e}")
                bridge_trace.mark("lost", "meshtastic", who,
                                  "could not be saved for retry")
        return requeued > 0

    def _resolve_mesh_destination(self, addr_token: str) -> Optional[str]:
        """Resolve an ``@address`` token to a Meshtastic node id.

        Accepts ``!abcdef12`` (hex id) directly, or a short_name that
        node_tracker can uniquely resolve. Returns the canonical
        ``!xxxxxxxx`` form, or None when unresolvable or ambiguous — the
        caller refuses the message on None (_private_address.py).
        """
        if not addr_token:
            return None
        hex_match = re.match(r'^!([0-9a-fA-F]{8})$', addr_token)
        if hex_match:
            return f"!{hex_match.group(1).lower()}"
        if getattr(self, 'node_tracker', None):
            try:
                node = self.node_tracker.get_node_by_short_name(addr_token)
                if node and node.meshtastic_id:
                    return node.meshtastic_id
            except Exception as e:
                logger.debug(f"short_name resolve failed for {addr_token!r}: {e}")
        return None

    # ── true-origin R→M downlink (transport-truth arc Phase 3) ────────────
    #
    # A mesh-originated broadcast arriving R→M is normally re-injected as
    # ``[RNS:label] body`` — a transport artifact that reads as the gateway,
    # not the real sender (the "joke dup" mixed-attribution symptom). When this
    # box can inject a true-origin downlink (primary meshtastic leg
    # injection_mode='downlink' + PSK), deliver ``body`` AS the origin mesh node
    # (native e.g. BORG) instead. The [RNS:] tag ALSO served as the M→R loop
    # guard, so dropping it is only safe because the delivered content_id is
    # registered on the RF-TX registry and recognized on re-RX (Phase 2
    # is_bridge_loop). Genuine RNS/NomadNet content KEEPS [RNS:label] (there the
    # gateway IS the true mesh-side origin — truth preserved). Every uncertainty
    # falls back to the tag: never untagged-unguarded.

    def _true_origin_on(self) -> bool:
        """Strict read of rns.true_origin_downlink_enabled (default False)."""
        return true_origin_downlink_enabled(self.config)

    @staticmethod
    def _mesh_id_to_num(node_id: str):
        """'!a2e95ba4' -> 0xa2e95ba4 (int), or None if unparseable."""
        s = (node_id or "").strip().lstrip("!")
        if len(s) != 8:
            return None
        try:
            return int(s, 16)
        except ValueError:
            return None

    def _get_true_origin_injector(self):
        """Lazily build + cache the primary-radio DownlinkInjector, or None.

        None => no true-origin path on this box (caller keeps [RNS:label]).
        The None result is cached too, so a box that isn't downlink-configured
        doesn't re-attempt the build on every message.
        """
        if not hasattr(self, '_true_origin_injector'):
            self._true_origin_injector = self._build_true_origin_injector()
        return self._true_origin_injector

    def _build_true_origin_injector(self):
        """Mirror of mesh_bridge._build_downlink_injector for the RNS bridge's
        primary meshtastic leg. Returns a usable DownlinkInjector or None."""
        mcfg = getattr(self.config, 'meshtastic', None)
        if mcfg is None:
            return None
        if (getattr(mcfg, 'injection_mode', 'toradio') or 'toradio').lower() != 'downlink':
            return None
        psk = getattr(mcfg, 'downlink_psk', '') or ''
        if not psk:
            logger.warning(
                "RNS→Mesh true-origin: injection_mode=downlink but no "
                "downlink_psk — keeping [RNS:label]")
            return None
        try:
            from .mqtt_downlink_inject import DownlinkInjector
            injector = DownlinkInjector(
                broker=getattr(mcfg, 'mqtt_broker', 'localhost'),
                port=getattr(mcfg, 'mqtt_port', 1883),
                channel_name=getattr(mcfg, 'mqtt_channel', 'LongFast'),
                psk_b64=psk,
                root_topic="msh",
            )
            if not injector.usable:
                logger.warning(
                    "RNS→Mesh true-origin injector unusable: %s — keeping "
                    "[RNS:label]", injector.fatal_reason)
                return None
            logger.info(
                "RNS→Mesh true-origin downlink injection ENABLED (channel=%s)",
                getattr(mcfg, 'mqtt_channel', 'LongFast'))
            return injector
        except Exception as e:
            logger.warning(
                "RNS→Mesh true-origin injector init failed: %s — keeping "
                "[RNS:label]", e)
            return None

    def _deliver_true_origin(self, msg, body: str, lxmf_fields: dict) -> bool:
        """Try true-origin downlink delivery of a mesh-originated broadcast.

        Returns True ONLY when ``body`` was injected AS its true mesh origin
        (caller then skips the [RNS:label] path); False to fall back to the tag.
        On success, registers the delivered content_id on the primary RF
        registry so the Phase-2 M→R loop guard recognizes the re-heard echo (the
        tag no longer guards it). Best-effort nodeinfo first so the radio renders
        the origin's NAME not bare hex (the origin was heard on a DIFFERENT
        radio the primary may not know). Never raises.
        """
        injector = self._get_true_origin_injector()
        if injector is None:
            return False
        origin_id = (lxmf_fields.get('meshforge_from_id') or '').strip()
        origin_num = self._mesh_id_to_num(origin_id)
        if origin_num is None:
            return False   # origin unrecoverable -> keep the tag
        loop_cid = mesh_origin_content_id(origin_id, body)
        if not loop_cid:
            return False   # unidentifiable content -> keep the tag (never untagged-unguarded)
        # Teach the primary radio the origin's NAME once (best-effort): the
        # origin is heard on another radio (e.g. moc's ST leg), so the primary
        # LF radio would otherwise render bare hex instead of "BORG".
        sent = getattr(self, '_true_origin_nodeinfo_sent', None)
        if sent is None:
            sent = self._true_origin_nodeinfo_sent = set()
        if origin_num not in sent:
            try:
                long_name = (lxmf_fields.get('meshforge_from_long') or '').strip()
                short_name = (lxmf_fields.get('meshforge_from_short') or '').strip()
                if long_name or short_name:
                    injector.inject_nodeinfo(
                        origin_num,
                        long_name or short_name or origin_id.lstrip('!'),
                        short_name or origin_id.lstrip('!')[-4:],
                    )
            except Exception as e:
                logger.debug("true-origin nodeinfo inject skipped: %s", e)
            sent.add(origin_num)   # once-per-origin regardless (no retry-spam)
        if not injector.inject(body, origin_num):
            return False   # publish failed -> caller falls back to [RNS:label]
        # Delivered untagged as the true origin -> arm the loop guard so a
        # re-heard echo on the ingress paths that lack the via_mqtt loop-safety
        # (mesh_bridge / TCP) is recognized and not re-bridged.
        #
        # Deliberately cid-ONLY, never register(body): the namespaces carry
        # evidence tiers. The text namespace means "on RF" proven by an RF
        # RX or a radio-API-confirmed send; inject() truth is broker-publish
        # -only (QoS-0 to the local broker) and does NOT prove meshtasticd
        # decoded or transmitted the downlink. A stale downlink_psk (the
        # 06-04 re-key class) makes this a false "delivered", and this
        # registration then suppresses the surviving copies on the other
        # egress paths: message LOSS, not a dup. Keeping the weak-evidence
        # claim in the cid namespace ONLY is what lets every check site tag
        # a cid-only suppression with its *_cid_only witness stat (the
        # exposure meter for this class). Text-only checkers see this
        # delivery via the content_id carried in the queued payload. Root
        # fix (deferred, ledgered): a downlink-PSK canary that proves the
        # injector's envelope is decodable before trusting inject()==True.
        get_rf_tx_registry().register_content_id(loop_cid)
        with self._stats_lock:
            self.stats['rns_to_mesh_true_origin'] = (
                self.stats.get('rns_to_mesh_true_origin', 0) + 1)
        logger.info(
            f"Bridge RNS→Mesh (true-origin downlink as {origin_id}): {body[:50]}...")
        return True

    def _process_rns_to_mesh(self, msg, *, radio_down: bool = False):
        """Process message from RNS to Meshtastic.

        Supports directed downlink via a leading ``@!xxxxxxxx``,
        ``@shortname`` or ``@mt:shortname`` token — for RNS-AUTHORED originals ONLY (review
        2026-07-01). When resolvable, the token is stripped and the message
        is sent as a Meshtastic DM to that node; unresolvable = refused, its
        author is told (_private_address.py); absent = broadcast. MESH-originated relayed content always stays a broadcast:
        DM conversion would rewrite its mesh audience and bypass the
        broadcast-gated dedup/true-origin paths (see the guard below).

        In mqtt_bridge mode, routes through the persistent queue for
        reliable delivery with retry. Otherwise sends directly and
        persists to queue on failure.

        Phase 1 fluid bridge — relay-on-receive: after local TX,
        originals (no ``meshforge_relayed_by`` LXMF field) are
        forwarded to each peer gateway hash listed in
        ``rns.peer_gateway_destinations`` so a single NomadNet send
        reaches every RF preset the cluster covers. Relayed copies
        carry the origin marker so peers don't re-relay.

        ``radio_down``: everything up to the send is the same, then the
        chunks are queued with their receiver instead of being sent.
        """
        # Lazy import to keep mixin file slim and avoid circular import
        # back into rns_bridge for the HAS_PERSISTENT_QUEUE flag.
        from . import rns_bridge as _rns_bridge_module
        HAS_PERSISTENT_QUEUE = _rns_bridge_module.HAS_PERSISTENT_QUEUE

        if not radio_down:   # queued only: no attempt, so no outcome either
            with self._stats_lock:
                self.stats['rns_to_mesh_attempted'] += 1
        # Chunks not yet handed to the radio or the queue. None = the receiver
        # is not worked out yet, and a retry then could tell everyone.
        owed = None
        destination = None
        dedup_cid = ""
        # Private until its receiver is worked out: an error before that must
        # not leave the MeshCore fan-out to publish it.
        msg.mesh_private = True
        try:
            raw = msg.content
            if isinstance(raw, bytes):
                original_body = raw.decode("utf-8", errors="replace")
            elif isinstance(raw, str):
                original_body = raw
            else:
                original_body = ""
            body = original_body  # working copy; @addr parsing strips below

            lxmf_fields = (msg.metadata or {}).get('lxmf_fields') or {}
            # An UNVERIFIED source (LXMF could not validate its signature) is
            # a claim: it never binds a contact, never drives reply routing,
            # and its sender-supplied label fields are not trusted — its RF
            # tag reads [RNS:?xxxx] (non-author read 2026-10-15). Absent flag
            # = a producer that predates it: unchanged behaviour.
            unverified = (msg.metadata or {}).get('source_verified') is False
            if unverified:
                lxmf_fields = {}
                # the RF tag [RNS:?xxxx] carries the mark; drop the in-app one
                if original_body.startswith("[unverified] "):
                    original_body = original_body[len("[unverified] "):]
                    body = original_body
            relayed_by = lxmf_fields.get('meshforge_relayed_by')
            # Relayed copies carry the original NomadNet's hash so the
            # [RNS:xxxx] prefix still attributes the operator, not the
            # relaying gateway.
            if relayed_by:
                effective_source = (
                    lxmf_fields.get('meshforge_origin_source_id')
                    or msg.source_id
                )
            else:
                effective_source = msg.source_id

            # Theme-A step 2: identity SSOT population (gated, throttled).
            # Only human-authored RNS originals — peer gateways and
            # bridge-origin copies must never become contacts.
            if (self._identity_on() and msg.source_id and not unverified
                    and not self._reply_excluded(
                        original_body, lxmf_fields, msg.source_id or '')):
                rns_name = ""
                try:
                    node = self.node_tracker.get_node_by_rns_hash(
                        bytes.fromhex(msg.source_id))
                    if node:
                        rns_name = node.name or ""
                except (ValueError, TypeError, AttributeError):
                    pass
                self._identity_binder.populate(
                    'rns', msg.source_id.lower(), rns_name)

            destination = None
            reply_route = ""  # "field"|"memory"|"contact" when reply routing resolved it
            # @-directed downlink (#39) is for RNS-AUTHORED originals only.
            # A mesh-originated relayed broadcast whose body happens to start
            # with '@<name>' (e.g. a bot reply "@moc3 ACK!") must STAY a
            # broadcast: converting it to a DM would rewrite its mesh
            # audience AND bypass every broadcast-gated dedup/true-origin
            # path below — the resolved-DM leg neither checks nor registers
            # either RF-TX namespace, so it double-delivers against
            # mesh_bridge's forward of the same packet (review 2026-07-01;
            # the live 0743 shape escaped only because the name was
            # unresolved on that box).
            to_everyone = False
            words = body.split(None, 1)
            if (words and words[0].rstrip(":,").lower() == EVERYONE_WORD and not unverified
                    and not self._reply_excluded(original_body, lxmf_fields,
                                                 msg.source_id or '')):
                # the words go on without it: an older peer would refuse the name
                if len(words) < 2:
                    self._relay_skipped = "no text"
                    bridge_trace.mark("not_sent", "meshtastic", reason="no text")
                    self._tell_sender(msg.source_id, "\u2717 Not sent: write your "
                                      "text after @everyone, in the same message.")
                    return
                to_everyone = True
                original_body = body = words[1]
            elif (body.lstrip().startswith('@')
                    and lxmf_fields.get('meshforge_source_network')
                    != 'meshtastic'):
                address = self._address(body)
                if address:
                    net, addr_token, destination, text = address
                    if destination:
                        body = text
                    else:
                        # his fields as SENT: once proven, a gateway's copy
                        # must still read as one
                        his = not self._reply_excluded(
                            original_body,
                            (msg.metadata or {}).get('lxmf_fields') or {},
                            msg.source_id or '')
                        self._refuse_unresolved_address(
                            msg, addr_token, tell=his and not unverified,
                            recheck=his and unverified,
                            net=net, has_text=bool(text))
                        return

            # Theme-A step 1+2 — reply routing (gated, default off). Only
            # for human-authored originals (no bridge markers / synthetics);
            # precedence: explicit @addr (above, always wins) > echoed
            # meshforge_reply_to field > reply-context memory > identity
            # SSOT contact rung (step 2, needs its own flag too) > broadcast.
            if (destination is None and not to_everyone and not unverified
                    and self._reply_routing_on()
                    and not self._reply_excluded(
                        original_body, lxmf_fields, msg.source_id or '')):
                resolved = self._resolve_reply_token(
                    lxmf_fields.get('meshforge_reply_to'))
                if resolved:
                    destination = resolved
                    reply_route = "field"
                else:
                    # Reply-context: fast in-process cache first, then the
                    # durable correlation store (Thread-2) so the mapping
                    # survives a bridge restart — the property the in-memory
                    # cache loses. A DB hit warms the cache for next time.
                    key = (msg.source_id or '').lower()
                    token = self._reply_context.get(key)
                    db_hit = False
                    if token is None:
                        token = self._stored_private_answer(key)
                        if token:
                            db_hit = True
                            self._reply_context.record(key, token)
                    resolved = self._resolve_reply_token(token)
                    if resolved:
                        destination = resolved
                        reply_route = "memory_db" if db_hit else "memory"
                if destination is None and self._identity_on():
                    mesh_addr = self._identity_binder.resolve(
                        'rns', (msg.source_id or '').lower(), 'meshtastic')
                    if mesh_addr:
                        # Re-validate through the same path the token rungs
                        # use — the DB row is operator/heuristic data, not
                        # gospel.
                        resolved = self._resolve_mesh_destination(mesh_addr)
                        if resolved:
                            destination = resolved
                            reply_route = "contact"
                if reply_route:
                    with self._stats_lock:
                        skey = f'reply_routed_from_{reply_route}'
                        self.stats[skey] = self.stats.get(skey, 0) + 1

            msg.mesh_private = destination is not None
            relay_body = relay_text(original_body, body, destination)

            # Thread-2: durable r2m observability — record that this RNS
            # peer directed a message at a specific mesh node. NOT read for
            # routing in this slice; gated on reply_routing so flag-off
            # boxes never open the DB, and excludes synthetic / re-bridged
            # content (same gate as the reply-routing rungs above).
            if (destination is not None
                    and self._reply_routing_on()
                    and msg.source_id
                    and not self._reply_excluded(
                        original_body, lxmf_fields, msg.source_id or '')):
                self._correlation.record(
                    destination, msg.source_id, direction="r2m")

            # Dual-path dedup (gated; config default TRUE since Phase 4,
            # 2026-07-01). On a box whose LOCAL
            # mesh_bridge also carries this RF traffic, a broadcast the
            # mesh_bridge already transmitted onto the primary radio
            # (true-origin downlink or tagged toradio) arrives here a second
            # time via a peer gateway's RNS relay and would land on the
            # radio TWICE. Suppress ONLY on a registry hit — when the local
            # radio missed the message on RF (live trace 2026-06-04: ~40% of
            # relayed events), there is no hit and this copy still delivers,
            # preserving the relay's fallback value. Broadcasts only — a
            # resolved DM destination is never dual-path.
            # Shared Phase-4 coordination key for this logical message —
            # '' for genuine RNS-origin content (never registered/matched).
            # Computed once here; reused by the gate below and carried in
            # every queued chunk payload so the dispatch-time re-checks can
            # recognize a true-origin delivery of the same message (which
            # registers only its cid, never raw text).
            dedup_cid = mesh_origin_content_id(
                lxmf_fields.get('meshforge_from_id'), body)

            if destination is None and self._dual_path_dedup_on():
                # Unified intra-box dedup (transport-truth arc Phase 4): the
                # mesh_bridge ST→primary forward and this R→M downlink are
                # two egress paths to the SAME primary radio, coordinating
                # through the shared RF-TX registry. Two namespaces, one
                # gate — the canonical rationale lives on
                # mesh_bridge._send_to_primary; the shared check itself in
                # RecentRfTxRegistry.seen_namespace_within.
                hit = get_rf_tx_registry().seen_namespace_within(
                    body, dedup_cid, self._dual_path_dedup_window())
                if hit:
                    with self._stats_lock:
                        self.stats['rns_to_mesh_dual_path_suppressed'] = (
                            self.stats.get('rns_to_mesh_dual_path_suppressed', 0) + 1)
                        if hit == 'cid':
                            # Witness: suppression evidence is a broker-
                            # publish-only true-origin registration (see
                            # _deliver_true_origin) — the loss-exposure meter.
                            self.stats['rns_to_mesh_dual_path_suppressed_cid_only'] = (
                                self.stats.get(
                                    'rns_to_mesh_dual_path_suppressed_cid_only', 0) + 1)
                    logger.info(
                        f"Bridge RNS→Mesh suppressed (dual-path dedup [{hit}] — "
                        f"already on RF via mesh_bridge): {body[:50]}...")
                    self._relay_skipped = "already on the radio by the other path"
                    bridge_trace.mark("not_sent", "meshtastic", bridge_trace.BROADCAST,
                                      "already on the radio by the other path")
                    return

            # True-origin downlink (transport-truth arc Phase 3, flag-gated,
            # default off). A mesh-originated BROADCAST is delivered AS its real
            # mesh node via the downlink injector instead of [RNS:label]
            # (reliability + truth). Only broadcasts; genuine RNS content (no
            # meshtastic source_network) always keeps the tag. _deliver_true_origin
            # returns False on ANY failure (not configured / origin unrecoverable
            # / publish failed) and we fall through to the unchanged [RNS:label]
            # path below — never untagged-unguarded. On success it has already
            # registered the content_id for the M→R loop guard; here we only
            # replicate the delivery bookkeeping the tag path does (stats +
            # health + peer relay) and return.
            # Not while the radio is down: "delivered" there only means the
            # broker took it, and a radio that is down never hears the broker.
            if (destination is None and not radio_down
                    and self._true_origin_on()
                    and lxmf_fields.get('meshforge_source_network') == 'meshtastic'
                    and self._deliver_true_origin(msg, body, lxmf_fields)):
                bridge_trace.mark("sent", "meshtastic", bridge_trace.BROADCAST)
                with self._stats_lock:
                    self.stats['messages_rns_to_mesh'] += 1
                    self.stats['rns_to_mesh_delivered'] += 1
                self.health.record_message_sent("rns_to_mesh")
                # Relay originals onward to peer gateways (union coverage),
                # exactly as the [RNS:label] delivery paths do — a true-origin
                # LOCAL delivery does not change the peer fan-out contract.
                if not relayed_by:
                    self._maybe_relay_to_peers(msg, relay_body)
                return

            # Attribution label for the [RNS:xxxx] tag. When the LXMF
            # originated as a Meshtastic broadcast at a PEER gateway
            # (meshforge_source_network == "meshtastic"), surface the
            # ORIGINAL mesh node — otherwise every node a given gateway
            # relays collapses to that gateway's RNS hash (e.g. every bot
            # reply re-injected by moc showing [RNS:f68c] = moc3's hash
            # rather than the bot). For genuinely RNS-origin content
            # (NomadNet etc.) keep the source RNS hash. The "[RNS:" shape is
            # preserved either way so the self-echo loop filter
            # (startswith('[RNS:')) and the bot's leading-bracket strip both
            # still match.
            if lxmf_fields.get('meshforge_source_network') == 'meshtastic':
                label = (
                    (lxmf_fields.get('meshforge_from_short') or '').strip()
                    or (lxmf_fields.get('meshforge_from_long') or '').strip()
                    or (lxmf_fields.get('meshforge_from_id') or '').lstrip('!')
                    or (effective_source or '')[:4]
                )
                label = str(label)[:10]
            else:
                label = (effective_source or '')[:4]
            if unverified:
                label = "?" + (msg.source_id or '')[:4]
            prefix = f"[RNS:{label}] "
            content = prefix + body

            # Split oversize content into Meshtastic-byte-bounded packets.
            # Without this, content >228 bytes (e.g. a multi-line leaderboard
            # reply) was silently truncated to one packet by the handler's
            # _truncate_if_needed, dropping every line past the cap. The
            # [RNS:xxxx] prefix rides EVERY chunk (prefix= reserves its
            # bytes): the tag is the echo-loop invariant, and the original
            # chunk-0-only shape leaked untagged tail chunks through
            # is_already_bridged on every gateway — live 2026-06-04, a
            # dual-radio box re-bridged a peer's relayed tails back onto
            # its primary RF. A short message yields a single chunk ==
            # prefix+body, so the common path is unchanged.
            # A DM gets the smaller PKI-DM budget (bridge matrix F17).
            chunks = chunk_for_mesh(body, prefix=prefix,
                                    max_bytes=mesh_text_budget(destination))
            owed = list(chunks)
            if radio_down:
                if self._requeue_failed_chunks(owed, destination,
                                               content_id=dedup_cid):
                    self.health.record_message_queued_degraded()
                    logger.debug("RNS→Mesh: Meshtastic subsystem down, message queued")
                return
            if destination and reply_route:
                tag = f" -> {destination} (reply:{reply_route})"
            elif destination:
                tag = f" -> {destination}"
            else:
                tag = ""
            multi = f" [{len(chunks)} chunks]" if len(chunks) > 1 else ""
            shown = ("(private)" if destination   # the log is not its reader
                     else f"{content[:50]}...")

            # In mqtt_bridge mode, use persistent queue for reliable delivery.
            # Each chunk is enqueued as its own item (independent retry).
            # Dedup is LEFT ON (default): a byte-identical chunk already
            # queued/delivered within the dedup window is suppressed, so a
            # re-sent forecast/command (e.g. a wx command amplified upstream
            # into several copies) is not re-broadcast onto RF over and over.
            #
            # A falsy enqueue has TWO causes and they are NOT the same:
            #   - dedup suppression — benign: the chunk is already on its way,
            #     so it must not abort the others and is not a failure;
            #   - queue rejection (full + unsheddable) — a real DROP: that
            #     chunk's content is lost and must be counted as such, not
            #     silently booked as delivered. is_recent_duplicate() tells
            #     the two apart (enqueue checks dedup before the size limit, so
            #     a rejected chunk is by construction not a recent duplicate).
            # (Trade-off on the dedup side: a line that legitimately repeats
            # within one reply, arriving within the window, can be suppressed
            # too — the real cure is removing the upstream command duplication.)
            if (self._persistent_queue
                    and self.config.bridge_mode == "mqtt_bridge"
                    and HAS_PERSISTENT_QUEUE):
                enqueued = 0
                suppressed = 0
                rejected = 0
                for chunk in chunks:
                    payload = {
                        'message': chunk,
                        'channel': self.config.meshtastic.channel,
                        'source_id': msg.source_id,
                        'destination': destination,
                        # Phase-4 coordination key: lets the dispatch-time
                        # re-check recognize a true-origin delivery of this
                        # same logical message (cid-only registration the
                        # tagged chunk's text can never match — and chunked
                        # text can't match the full body either way).
                        'content_id': dedup_cid,
                    }
                    if self._persistent_queue.enqueue(
                        payload=payload,
                        destination="meshtastic",
                        priority=MessagePriority.NORMAL,
                        source=self._leg_source(msg),
                    ):
                        enqueued += 1
                    elif self._persistent_queue.is_recent_duplicate(
                            payload, "meshtastic"):
                        suppressed += 1
                    else:
                        rejected += 1
                    owed.remove(chunk)   # the queue has answered for it

                if rejected:
                    # At least one chunk was dropped under queue pressure —
                    # genuine data loss, not a benign duplicate. Surface it.
                    logger.warning(
                        f"Bridge RNS→Mesh dropped under queue pressure "
                        f"({rejected}/{len(chunks)} chunks rejected{tag}): "
                        f"{shown}"
                    )
                    with self._stats_lock:
                        self.stats['errors'] += 1
                        self.stats['rns_to_mesh_dropped'] += 1
                    self.health.record_message_failed(
                        "rns_to_mesh", requeued=False)
                    # Still relay whatever DID get queued so peers aren't
                    # starved of the chunks that made it.
                    if enqueued and not relayed_by:
                        self._maybe_relay_to_peers(msg, relay_body)
                    return

                # Every chunk was queued or benignly dedup-suppressed.
                with self._stats_lock:
                    self.stats['messages_rns_to_mesh'] += 1
                    self.stats['rns_to_mesh_delivered'] += 1
                self.health.record_message_sent("rns_to_mesh")
                # Theme-A step 3: directed delivery opens/refreshes the
                # session (gated + excluded inside the helper).
                self._maybe_touch_session_r2m(
                    msg, destination, original_body, lxmf_fields)
                if enqueued:
                    self._say_it_went_privately(msg, destination, reply_route)
                if enqueued:
                    note = f", {suppressed} dup-suppressed" if suppressed else ""
                    logger.info(
                        f"Bridge RNS→Mesh (queued{tag}{multi}{note}): {shown}"
                    )
                    # Relay originals onward only when something new was
                    # queued — a fully-suppressed duplicate was already relayed
                    # on its first pass.
                    if not relayed_by:
                        self._maybe_relay_to_peers(msg, relay_body)
                else:
                    self._relay_skipped = (
                        "duplicate of a message already handled" if suppressed
                        else "empty message, nothing to send")
                    logger.debug(
                        f"Bridge RNS→Mesh fully dup-suppressed: {shown}"
                    )
                return

            # Direct send (non-MQTT mode or queue unavailable). Send every
            # chunk; success requires all of them to go out.
            unknown = 0
            for chunk in chunks:
                try:
                    if self.send_to_meshtastic(
                        chunk,
                        destination=destination,
                        channel=self.config.meshtastic.channel,
                        source=self._leg_source(msg),
                    ):
                        owed.remove(chunk)
                except SendUnknown:   # SEND-2: never owed again, never "delivered"
                    owed.remove(chunk)
                    unknown += 1
            failed_chunks = list(owed)
            if unknown:
                logger.warning(f"Bridge RNS→Mesh UNKNOWN: the radio's answer was "
                               f"lost for {unknown}/{len(chunks)} chunks; not resent")
                with self._stats_lock:
                    self.stats['rns_to_mesh_unknown'] = (
                        self.stats.get('rns_to_mesh_unknown', 0) + 1)
            if unknown and not failed_chunks:
                if not relayed_by:   # the peers are other radios
                    self._maybe_relay_to_peers(msg, relay_body)
            elif not failed_chunks:
                logger.info(f"Bridge RNS→Mesh{tag}{multi}: {shown}")
                with self._stats_lock:
                    self.stats['messages_rns_to_mesh'] += 1
                    self.stats['rns_to_mesh_delivered'] += 1
                self.health.record_message_sent("rns_to_mesh")
                # Theme-A step 3: directed delivery opens/refreshes the
                # session (gated + excluded inside the helper).
                self._maybe_touch_session_r2m(
                    msg, destination, original_body, lxmf_fields)
                self._say_it_went_privately(msg, destination, reply_route)
                if not relayed_by:
                    self._maybe_relay_to_peers(msg, relay_body)
            else:
                sent = len(chunks) - len(failed_chunks) - unknown
                logger.warning(
                    f"Failed to bridge RNS→Mesh ({sent}/{len(chunks)} chunks sent)"
                )
                with self._stats_lock:
                    self.stats['errors'] += 1
                    self.stats['rns_to_mesh_dropped'] += 1
                # Re-queue ONLY the chunks that failed — each already
                # byte-bounded and carrying the resolved destination. Re-queuing
                # the whole un-chunked original (the old behavior) made the
                # retry exceed the byte cap → _truncate_if_needed dropped every
                # line past the cap, and the payload also lost the DM target
                # (broadcast to ^all). This preserves the full content and the
                # destination, and never re-sends the chunks that already went.
                owed = []
                requeued = self._requeue_failed_chunks(
                    failed_chunks, destination, "meshtastic",
                    content_id=dedup_cid)
                self.health.record_message_failed("rns_to_mesh", requeued=requeued)

        except Exception as e:
            logger.error(f"Error bridging RNS→Mesh: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1
                if not radio_down:   # no attempt was counted
                    self.stats['rns_to_mesh_dropped'] += 1
            self.health.record_error("meshtastic", e)
            requeued = False
            if owed is None:
                logger.error("RNS→Mesh: not sent and not retried — the error came "
                             "before its receiver was known")
                bridge_trace.mark("failed", "meshtastic", reason=(
                    "internal error before its receiver was known"))
            elif owed:
                requeued = self._requeue_failed_chunks(
                    owed, destination, content_id=dedup_cid)
            self.health.record_message_failed("rns_to_mesh", requeued=requeued)
