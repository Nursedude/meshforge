"""``@name text`` from RNS is for ONE mesh node: him, or nobody.

Until 2026-12-23 a name no node answered to, or several did, "fell through"
to a broadcast: the channel read a message its author had addressed to one
person. Short names are 4 characters and anyone may pick the same one, so
that was ordinary use, not an edge case. Such a message is now refused; its
verified author is told why and how to post publicly (chat users read
``@name`` as a public mention). Rule agreed with the operator 2026-12-23.

A message that HAS its receiver is relayed to peer gateways under his node
id (``relay_text``), never as typed: a peer matched a bare name again among
its own contacts (a stranger on MeshCore), and a routed reply carries no
address in its text at all, so a peer put it on its channel.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from gateway import bridge_trace

logger = logging.getLogger(__name__)

NAME_SHOWN_MAX = 32
TELL_AGAIN_S = 60.0
"""One notice per sender per window: a bot that answers a notice with another
``@name`` line must not start a loop."""
_TOLD_MAX = 64
RELAY_WHY = "private, and its receiver is not known"


def relay_text(original: str, body: str,
               destination: Optional[str]) -> Optional[str]:
    """What the peer gateways are sent: the exact node for a private message,
    the original for a public one. None = private with no text, not relayed:
    a peer reads the lone id as public text and airs it."""
    if not destination:
        return original
    return f"@{destination} {body}" if body.strip() else None


class PrivateAddressMixin:
    """Mixed into MessageTransformMixin; uses the bridge's node_tracker,
    stats, ``send_to_rns`` and ``_reply_excluded``."""

    def _typed_name(self, token: str) -> str:
        """``@BORG: text`` as chat users type it means BORG — but only when
        NOBODY has the name as typed: with one holder it is his, with several
        it is refused, never a third node's."""
        bare = token.rstrip(":,")
        if not bare or bare == token:
            return token
        return token if self.node_tracker.get_nodes_by_short_name(token) else bare

    def _refuse_unresolved_address(self, msg, name: str, *,
                                   tell: bool) -> None:
        """The one end of an addressed message with no single receiver."""
        name = name[:NAME_SHOWN_MAX]
        n = 0
        if not name.startswith("!"):
            try:
                n = len(self.node_tracker.get_nodes_by_short_name(name))
            except Exception as e:  # noqa: BLE001 — only the wording needs it
                logger.debug("short name count failed: %s", type(e).__name__)
        with self._stats_lock:
            self.stats["rns_to_mesh_address_refused"] = (
                self.stats.get("rns_to_mesh_address_refused", 0) + 1)
        self._relay_skipped = RELAY_WHY
        bridge_trace.mark("not_sent", "meshtastic", reason=(
            "private: more than one node has that name" if n > 1
            else "private: no node with that name"))
        logger.warning("RNS→Mesh: message from %s to %r REFUSED: %d nodes "
                       "with that name; not broadcast",
                       (msg.source_id or "?")[:8], name, n)
        if not tell or not self._may_tell(msg.source_id):
            return
        who = (f"{n} Meshtastic nodes are called {name}" if n > 1 else
               f"this gateway knows no Meshtastic node called {name}")
        try:
            self.send_to_rns(
                f"✗ Not sent: {who}. A message that starts with @name is "
                f"private, so it was not put on any channel. Use the node's "
                f"id, like @!b29fa244, or put a word before the @ to post it "
                f"for everyone.",
                bytes.fromhex(msg.source_id), title="MeshForge Gateway",
                source="local")
        except Exception as e:  # noqa: BLE001 — the refusal stands
            logger.warning("refusal notice not sent: %s", type(e).__name__)

    def _may_tell(self, source_id) -> bool:
        if not source_id:
            return False
        told = self.__dict__.setdefault("_address_told", {})
        now = time.monotonic()
        for k in [k for k, t in told.items() if now - t >= TELL_AGAIN_S]:
            del told[k]
        if source_id in told or len(told) >= _TOLD_MAX:
            return False
        told[source_id] = now
        return True
