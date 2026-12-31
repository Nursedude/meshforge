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

``@mt:name`` says Meshtastic, ``@mc:`` and ``@rns:`` the other two
(net_prefix.py). This gateway can address one Meshtastic node only, so the
other two are refused with the way that works. A bare name that a Meshtastic
node AND a MeshCore node have is refused too: nobody is picked for him.
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

from gateway import bridge_trace, notice_limit
from gateway.canonical_message import format_reply_token
from gateway.meshcore_contact_match import norm_name
from gateway.net_prefix import incomplete_text, rns_text, split_net
from gateway.notice_limit import NoticeLimit, reverified, route_known

logger = logging.getLogger(__name__)

NAME_SHOWN_MAX = 32
TELL_AGAIN_S = 60.0
"""How soon a sender's key may be asked for again."""
SAME_NOTICE_AGAIN_S = 600.0
NOTICES_PER_HOUR = 3
LAST_NOTICE = " (This is the last such notice for this hour.)"
"""Each different mistake is answered, the same one once in ten minutes, and one
person at most three times an hour: a bot that answers a notice with another
``@name`` line must not start a loop (REPLY-1; numbers: operator 2026-12-30)."""
KEY_WAIT_S = 60.0
"""How long a refused message waits for its sender's key."""
KEY_ASKS_PER_HOUR = 6
UNLISTED_AGAIN_S = 86400.0
UNLISTED_PER_HOUR = 6
UNLISTED_TEXT = (
    "✗ Not sent: this gateway only accepts messages from senders on its "
    "list, and you're not on it. Ask its operator to add your address.")
KEY_HERE_NOW_TEXT = (
    "✗ Not sent: this gateway did not have your key yet, so it could not "
    "check who you are. It has it now: please send the message again.")
TITLE = "MeshForge Gateway"
SOURCE_UNKNOWN = 0x01          # LXMF.LXMessage.SOURCE_UNKNOWN (test-pinned)
RELAY_WHY = "private, and its receiver is not known"


def relay_text(original: str, body: str,
               destination: Optional[str]) -> Optional[str]:
    """What the peer gateways are sent: the exact node for a private message,
    the original for a public one. None = private with no text, not relayed:
    a peer reads the lone id as public text and airs it."""
    if not destination:
        return original
    return f"@{destination} {body}" if body.strip() else None


class PersonNotices:
    """How many notices one person may still get. In memory: a restart forgets
    it, which costs a few more notices. At most ``cap`` people are remembered;
    a new one beyond that is not told rather than an old one forgotten early."""

    def __init__(self, cap: int = 256):
        self._cap = cap
        self._told: dict = {}            # person -> [(when, text)]
        self._lock = threading.Lock()

    def nth(self, who: str, text: str) -> int:
        """1, 2, 3 = tell them, this is the nth in the hour; 0 = do not."""
        now = notice_limit._mono()
        with self._lock:
            for k in list(self._told):
                self._told[k] = [e for e in self._told[k] if now - e[0] < notice_limit.HOUR_S]
                if not self._told[k]:
                    del self._told[k]
            mine = self._told.get(who, [])
            if (not who or len(mine) >= NOTICES_PER_HOUR
                    or any(t == text and now - ts < SAME_NOTICE_AGAIN_S for ts, t in mine)
                    or (not mine and len(self._told) >= self._cap)):
                return 0
            self._told[who] = mine + [(now, text)]
            return len(mine) + 1


class PrivateAddressMixin:
    """Mixed into MessageTransformMixin; uses the bridge's node_tracker,
    stats, ``send_to_rns`` and ``_reply_excluded``."""

    def _address(self, body: str):
        """(network, name, node id, text) of an RNS-authored body, or None
        when it is ordinary public text. No node id = refuse it."""
        parts = body.split(None, 1)
        if not parts or not parts[0].startswith("@") or parts[0] == "@":
            return None
        net, name = split_net(parts[0][1:])
        text = parts[1] if len(parts) == 2 else ""
        if net is None and not text:
            return None
        if net in (None, "mt"):
            name = self._typed_name(name)
        node = None
        if text and (net == "mt" or (
                net is None and not self._also_on_meshcore(name))):
            node = self._resolve_mesh_destination(name)
        return net, name, node, text

    def _also_on_meshcore(self, name: str) -> bool:
        """Has a MeshCore node announced exactly this name? A node id is not
        a name."""
        if name.startswith("!"):
            return False
        try:
            return any(norm_name(n.name or "") == norm_name(name)
                       for n in self.node_tracker.get_meshcore_nodes())
        except Exception as e:  # noqa: BLE001 — his one node is still his
            logger.warning("MeshCore name lookup failed (%s): a clash would "
                           "not be seen", type(e).__name__)
            return False

    def _typed_name(self, token: str) -> str:
        """``@BORG: text`` as chat users type it means BORG — but only when
        NOBODY has the name as typed: with one holder it is his, with several
        it is refused, never a third node's."""
        bare = token.rstrip(":,")
        if not bare or bare == token:
            return token
        return token if self.node_tracker.get_nodes_by_short_name(token) else bare

    def _refusal_words(self, net: Optional[str], name: str, has_text: bool):
        """(reason for the record, notice to the author)."""
        if net and not (name and has_text):
            return "private: no name or no text", incomplete_text(net)
        if net == "rns":
            return "private: for an RNS address", rns_text(name)
        name = name[:NAME_SHOWN_MAX]
        if net == "mc":
            return "private: for a MeshCore contact", (
                f"✗ Not sent: this gateway cannot send a private message to "
                f"one MeshCore contact, and it was not put on any channel. "
                f"Send it as @mc:{name} through a MeshAnchor gateway.")
        n, on_mc = 0, False
        if not name.startswith("!"):
            try:
                n = len(self.node_tracker.get_nodes_by_short_name(name))
                on_mc = net is None and self._also_on_meshcore(name)
            except Exception as e:  # noqa: BLE001 — only the wording needs it
                logger.debug("short name count failed: %s", type(e).__name__)
        by_mc = f"@mc:{name} through a MeshAnchor gateway"
        if n == 1 and on_mc:
            return "private: that name is on two networks", (
                f"✗ Not sent: {name} is on both Meshtastic and MeshCore, and "
                f"it was not put on any channel. Write @mt:{name} for the "
                f"Meshtastic node, or {by_mc}.")
        who = (f"{n} Meshtastic nodes are called {name}" if n > 1 else
               f"this gateway knows no Meshtastic node called {name}")
        text = (f"✗ Not sent: {who}. A message that starts with @name is "
                f"private, so it was not put on any channel. Use the node's "
                f"id, like @!b29fa244")
        if net is None:
            if not name.startswith("!"):
                text += f". For a MeshCore contact write {by_mc}"
            text += ". Or put a word before the @ to post it for everyone"
        return ("private: more than one node has that name" if n > 1
                else "private: no node with that name"), text + "."

    def _refuse_unresolved_address(self, msg, name: str, *, tell: bool,
                                   recheck: bool = False,
                                   net: Optional[str] = None,
                                   has_text: bool = True) -> None:
        """The one end of an addressed message with no single receiver.
        ``recheck``: his key was unknown, so tell him once it is not."""
        reason, text = self._refusal_words(net, name, has_text)
        name = name[:NAME_SHOWN_MAX]
        with self._stats_lock:
            self.stats["rns_to_mesh_address_refused"] = (
                self.stats.get("rns_to_mesh_address_refused", 0) + 1)
        self._relay_skipped = RELAY_WHY
        bridge_trace.mark("not_sent", "meshtastic", reason=reason)
        logger.warning("RNS→Mesh: message from %s to %r REFUSED (%s); not "
                       "broadcast", (msg.source_id or "?")[:8], name, reason)
        packed = getattr(msg, "lxmf_recheck", None)
        if tell:
            self._tell_sender(msg.source_id, text)
        elif recheck and isinstance(packed, bytes):
            self._tell_when_proven(msg.source_id, packed, text)

    def _limit(self, name: str, *args, **kw) -> NoticeLimit:
        return self.__dict__.setdefault(name, NoticeLimit(*args, **kw))

    def _arm_private_answer(self, mesh_id: str, peer_hex: str, reply_token) -> None:
        """This person got a PRIVATE message from ``mesh_id``: their next plain
        text goes back to it. On disk too: forgotten at a restart, a private
        talk would go on in public."""
        if not self._reply_routing_on() or not reply_token:
            return
        self._reply_context.record(peer_hex, reply_token)
        self._correlation.record(mesh_id, peer_hex, direction="private")

    def _stored_private_answer(self, peer_hex: str):
        """The reply token from before a restart, or None. Before REPLY-1 B the
        private talks were not marked: a row of any node with a live private
        session with this person counts then, the newest session first. The
        newest ROW does not: that is nearly always someone on the channel."""
        token = self._correlation.lookup_reply_token(peer_hex)
        if token is None and self._sessions_on():
            for s in self._sessions.list_active():
                if (str(s.get("rns_peer_hash", "")).lower() == peer_hex
                        and self._correlation.has_row(s["mesh_id"], peer_hex, "m2r")):
                    return format_reply_token("meshtastic", s["mesh_id"])
        return token

    def _say_it_went_privately(self, msg, destination, route: str) -> None:
        """The gateway chose the receiver, not the person: say so, once an hour
        for each receiver."""
        if not destination or not route.startswith(("memory", "contact")):
            return
        if not self._limit("_private_said", 3600.0, cap=1024).allow(f"{msg.source_id}>{destination}"):
            return
        node = self.node_tracker.get_node_by_mesh_id(destination)
        name = str(getattr(node, "short_name", "") or "") if node else ""
        who = f"{name} ({destination})" if name else destination
        try:
            self.send_to_rns(
                f"Sent privately to {who}, as an answer to them. To write to "
                "everyone, start with @everyone.", bytes.fromhex(msg.source_id),
                title=TITLE, source="local")
        except Exception as e:  # noqa: BLE001 — the message itself is on its way
            logger.warning("private notice not sent: %s", type(e).__name__)

    def _tell_sender(self, source_id, text: str) -> None:
        nth = self.__dict__.setdefault("_person_notices", PersonNotices()).nth(
            source_id or "", text)
        if not nth:
            return
        if nth == NOTICES_PER_HOUR:
            text += LAST_NOTICE
        try:
            self.send_to_rns(text, bytes.fromhex(source_id), title=TITLE,
                             source="local")
        except Exception as e:  # noqa: BLE001 — the refusal stands
            logger.warning("refusal notice not sent: %s", type(e).__name__)

    # After a restart this process knows no sender's key until he announces
    # again (hourly), so his message reads unverified and was refused in
    # silence (live 2026-12-23 10:38). rnsd still has his announce: ask it
    # once, then let LXMF judge the original bytes again.

    def _tell_when_proven(self, source_id, packed: bytes, text: str) -> None:
        """Any thread; ``_drain_rechecks`` answers on the RNS loop."""
        if self._limit("_key_limit", TELL_AGAIN_S,
                       per_hour=KEY_ASKS_PER_HOUR).allow(source_id or ""):
            self.__dict__.setdefault("_rechecks", {})[source_id] = {
                "packed": packed, "text": text, "asked": False,
                "until": notice_limit._mono() + KEY_WAIT_S}

    def _drain_rechecks(self) -> None:
        """One tick over the messages waiting for a key. Never raises."""
        waiting = self.__dict__.get("_rechecks")
        for source_id, r in list((waiting or {}).items()):
            try:
                dest = bytes.fromhex(source_id)
                # a local dict read; the message is opened only once it hits
                key = self._rns_recall_identity(dest) is not None
                if not key and notice_limit._mono() < r["until"]:
                    if r["asked"]:
                        continue
                    r["asked"] = True
                    if self._has_rns_path(dest):
                        # own thread, as the allowlist's nudge does: this
                        # call has no abort and must not park the RNS loop
                        from gateway import bridge_rns_events_mixin as ev
                        ev._spawn(self._rns_request_path, dest)
                        continue
                waiting.pop(source_id, None)
                verdict = reverified(r["packed"]) if key else None
                if verdict is not True:
                    logger.info("refused sender %s not told: %s",
                                source_id[:8], "signature invalid"
                                if verdict is False else "key unknown")
                elif r["text"] is UNLISTED_TEXT:
                    self._tell_unlisted_once(source_id)
                else:
                    self._tell_sender(source_id, r["text"])
            except Exception as e:  # noqa: BLE001 — the refusal stands
                waiting.pop(source_id, None)
                logger.warning("refused sender not told: %s", type(e).__name__)

    def _has_rns_path(self, dest: bytes) -> bool:
        """Does rnsd already know the way? Never searches the network. A
        wedged rnsd ends the process, exactly as in ``send_to_rns``."""
        import RNS
        from gateway.bounded_rpc import bounded_call
        return bool(bounded_call(
            "rnsd.next_hop", route_known, RNS, dest,
            target=dest.hex()[:8], timeout_s=3.0))

    def _tell_unlisted(self, message, fields, body: str) -> None:
        """The allowlist stopped him, and LXMF showed him "delivered": say so
        (operator 2026-12-23). Only a proven sender, never a gateway or its
        copies. Just after a restart a LISTED sender lands here too."""
        source_id = message.source_hash.hex()
        if self._reply_excluded(body, fields, source_id):
            return
        if getattr(message, "signature_validated", None) is True:
            self._tell_unlisted_once(source_id)
            return
        packed = getattr(message, "packed", None)
        if (getattr(message, "unverified_reason", None) == SOURCE_UNKNOWN
                and isinstance(packed, bytes)):
            listed = source_id in {
                str(h).lower() for h in
                self.rns_ingress_posture()["identities"]}
            self._tell_when_proven(
                source_id, packed,
                KEY_HERE_NOW_TEXT if listed else UNLISTED_TEXT)

    def _tell_unlisted_once(self, source_id: str) -> None:
        """Once a day, and never a search for a route."""
        if not self._limit("_unlisted_limit", UNLISTED_AGAIN_S,
                           per_hour=UNLISTED_PER_HOUR).allow(source_id):
            return
        dest = bytes.fromhex(source_id)
        sent = self._has_rns_path(dest) and self.send_to_rns(
            UNLISTED_TEXT, dest, title=TITLE, source="local")
        logger.info("RNS ingress: unlisted sender %s %s", source_id,
                    "told" if sent else "could not be told")
