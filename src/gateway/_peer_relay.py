"""Relay-on-receive: one RNS original to every peer gateway (split from
``_rns_bridge_xform`` 2026-12-22, file-size limit), and its trace record."""
from __future__ import annotations

import contextlib
import logging
from typing import Optional

from gateway import bridge_trace

logger = logging.getLogger(__name__)


class PeerRelayMixin:
    """Mixed into MessageTransformMixin; uses the bridge's config, stats,
    ``_lxmf_source``, ``send_to_rns`` and ``_leg_source``."""

    _relay_reached = False   # bridge thread only, both
    _relay_skipped = ""      # why the relay was skipped ON PURPOSE

    @contextlib.contextmanager
    def _peer_relay_owed(self, msg):
        """Hold the record to the relay while an RNS message is handled.

        The relay runs only after the local send went through, so every other
        way out (radio down, refused, queue full, a raise) used to leave the
        peers off the message's entry, beside a local leg that later read
        sent (review r5). Recording only: what is relayed does not change."""
        owed = []
        try:
            owed = self._relay_owed_to(msg)
        except Exception as e:  # noqa: BLE001 — a record never stops a message
            bridge_trace.note_lost()
            logger.warning("peer relay record not written: %s", e)
        self._relay_reached, self._relay_skipped = False, ""
        yield
        if not self._relay_reached:
            why = self._relay_skipped
            for peer in owed:
                bridge_trace.mark(
                    "not_sent" if why else "failed", "rns", peer,
                    why or "not relayed, the first local send did not go through")

    def _relay_owed_to(self, msg) -> list:
        meta = getattr(msg, 'metadata', None) or {}
        if meta.get('source_verified') is False:
            if self._peer_gateway_hash_set():
                bridge_trace.mark("not_sent", "rns", reason=(
                    "sender not verified, never relayed to peer gateways"))
            return []
        if (meta.get('lxmf_fields') or {}).get('meshforge_relayed_by'):
            return []
        owed = [d.hex() for d in self._relay_targets(msg, logger.debug)]
        bridge_trace.plan("rns", owed)
        return owed

    def _relay_targets(self, msg, warn=logger.warning) -> list:
        """The peers this message is relayed to, as hash bytes. Empty when it
        is not relayed at all: a claim, no peers, or it came FROM a peer."""
        # A CLAIM is never relayed: its fields (incl. the relayed_by loop
        # marker) are not trusted, so a relayed unverified copy would go out
        # again as an original, signed by us (delta review 2026-10-15).
        if (getattr(msg, 'metadata', None) or {}).get('source_verified') is False:
            return []
        try:
            peer_hexes = list(self.config.rns.get_peer_gateway_destinations())
        except (AttributeError, TypeError):
            # AttributeError: older config object missing the helper.
            # TypeError: MagicMock or non-iterable return — defensive.
            return []
        if not peer_hexes:
            return []

        own_src = getattr(self, '_lxmf_source', None)
        own_hash_attr = getattr(own_src, 'hash', None) if own_src else None
        own_hex = own_hash_attr.hex().lower() if own_hash_attr else ''
        if not own_hex:
            logger.debug("Relay-on-receive skipped: own LXMF hash unknown")
            return []

        # Skip relay when the LXMF arrived from a peer gateway (either via
        # M→R fan-out across the broadcast list OR a prior relay). The
        # ``meshforge_relayed_by`` field gate already catches explicit
        # relays; this catches mesh-sourced fan-outs whose peer didn't set
        # the marker but whose source IS in the peer set. Without it,
        # every mesh-sourced message (already delivered to all gateways
        # via M→R fan-out) would be re-relayed → duplicates on every preset.
        peer_hex_set = {
            h.lower() for h in peer_hexes
            if isinstance(h, str) and len(h) == 32
        }
        src_id = (msg.source_id or '').lower()
        if src_id and src_id in peer_hex_set:
            logger.debug(
                f"Relay-on-receive skipped: source {src_id[:8]} is a peer gateway"
            )
            return []

        dests = []
        for peer_hex in peer_hexes:
            if not isinstance(peer_hex, str) or len(peer_hex) != 32:
                warn(
                    f"Skipping invalid peer_gateway_destinations entry: {peer_hex!r}"
                )
                continue
            if peer_hex.lower() == own_hex:
                continue  # defensive: own hash listed in peer set
            try:
                dests.append(bytes.fromhex(peer_hex))
            except ValueError:
                warn(
                    f"Skipping non-hex peer_gateway_destinations entry: {peer_hex!r}"
                )
        return dests

    def _maybe_relay_to_peers(self, msg, body: Optional[str]) -> None:
        """Relay an originally-NomadNet-sourced LXMF to peer gateways.

        Phase 1 of the fluid bridge roadmap. When ``rns.peer_gateway_destinations``
        is configured, originals (no ``meshforge_relayed_by`` field) are
        forwarded to each peer gateway hash so a single NomadNet send into
        one gateway thread reaches every RF preset the cluster covers.

        Each relay carries:
        - ``meshforge_relayed_by``: this gateway's LXMF hash hex — the
          loop-prevention marker. Receiving gateways skip re-relay when set.
        - ``meshforge_origin_source_id``: the original NomadNet's hash hex —
          preserves the [RNS:xxxx] attribution at the receiving gateway.
        - ``meshforge_origin_title``: the original LXMF title — best-effort
          audit.

        Failures are logged and counted; they never propagate to the local
        R→M code path. The persistent-queue dedup window catches multi-path
        duplicates at receiving gateways.
        """
        if body is None:   # _private_address.relay_text
            self._relay_skipped = "private, with no text"
            return
        self._relay_reached = True
        dests = self._relay_targets(msg)
        if not dests:
            return
        own_hex = self._lxmf_source.hash.hex().lower()
        relay_fields = {
            'meshforge_relayed_by': own_hex,
            'meshforge_origin_source_id': msg.source_id or '',
            'meshforge_origin_title': msg.title or '',
            # Preserve the logical content_id across the peer-gateway relay so
            # a relayed copy stays correlatable (the meshforge_* namespace
            # survives the RNS hop; dedup/identity arc STEP 2b, measure-only).
            'meshforge_content_id': getattr(msg, 'content_id', '') or '',
        }
        title = msg.title or 'MeshForge Gateway (relay)'

        relayed = 0
        attempted = len(dests)
        bridge_trace.plan("rns", [d.hex() for d in dests])
        for dest_bytes in dests:
            peer_hex = dest_bytes.hex()
            try:
                ok = self.send_to_rns(
                    body, dest_bytes, title=title, fields=relay_fields,
                    source=self._leg_source(msg),
                )
            except Exception as e:
                logger.warning(f"Relay to peer {peer_hex[:8]} raised: {e}")
                ok = False
            if ok:
                relayed += 1
            else:
                logger.warning(f"Relay to peer {peer_hex[:8]} failed")

        if attempted:
            logger.info(
                f"Phase-1 relay: forwarded R→M origin to "
                f"{relayed}/{attempted} peer gateway(s)"
            )
            with self._stats_lock:
                self.stats['relay_to_peers_attempted'] = (
                    self.stats.get('relay_to_peers_attempted', 0) + attempted
                )
                self.stats['relay_to_peers_delivered'] = (
                    self.stats.get('relay_to_peers_delivered', 0) + relayed
                )
