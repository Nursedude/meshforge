"""
Messaging Handler — Send/receive messages, view history, conversations.

Converted from messaging_mixin.py as part of the mixin-to-registry migration.
"""

import logging

from backend import clear_screen
from ._send_target_prompt import ask_send_target
from handler_protocol import BaseHandler
from utils.event_bus import event_bus

logger = logging.getLogger(__name__)

def _messaging():
    """Deferred import: commands.messaging pulls the meshtastic package
    (~200 ms) — resolved at menu time, never at TUI startup. Returns the
    module, or None when unavailable."""
    try:
        from commands import messaging
        return messaging
    except ImportError:
        return None


def own_id_summary(own) -> str:
    """The Own Radio ID screen, from ``own_radio.resolve_own`` (pure). Says
    the id AND where it came from, or that it is unknown and what that costs;
    a refused or contradicted config value is always said (hfm #3)."""
    own = own if isinstance(own, dict) else {}
    num = own.get("num")
    lines = []
    if isinstance(num, int) and not isinstance(num, bool):
        lines.append(f"This box's radio id: !{num:08x}  (from {own.get('source') or 'a connection'})")
    else:
        lines.append("This box's radio id: UNKNOWN")
        so = own.get("self_only")
        if isinstance(so, int) and not isinstance(so, bool):
            lines.append(f"Configured: !{so:08x}. It only marks a DM to that id as 'to myself'")
            lines.append("(never delivered). Config alone never rules a self-DM out; the map")
            lines.append("measures the id from its own radio connection (not where the gateway owns it).")
        lines.append("A DM to this box's own radio is then ruled out only by the DM's own")
        lines.append("uplinked header; without it a real delivery can stay 'unconfirmed'.")
    if own.get("note"):
        lines.append("")
        lines.append(f"WARNING: {own['note']}")
    if own.get("config") == "unset":
        lines.append("")
        lines.append("Not configured. Set [meshtastic] own_node_id = !xxxxxxxx (8 hex digits,")
        lines.append("as your radio prints it). Empty = unknown, never a guess.")
    lines.append("")
    lines.append("(This screen sees the config only; the map's /inbox status line is the")
    lines.append(" live view, with any radio connection read and contradiction.)")
    return "\n".join(lines)


class MessagingHandler(BaseHandler):
    """TUI handler for messaging operations."""

    handler_id = "messaging"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("messaging", "Messaging           Send/receive messages", None),
        ]

    def execute(self, action):
        if action == "messaging":
            self._messaging_menu()

    def _messaging_menu(self):
        while True:
            choices = [
                ("send", "Send Message        Send to node or broadcast"),
                ("live", "Live Feed           Real-time message stream"),
                ("messages", "View Messages       Recent message history"),
                ("convos", "Conversations       Message threads by node"),
                ("dmdeliv", "DM Delivery         Did my DMs arrive?"),
                ("ownid", "Own Radio ID        Set it for DM delivery checks"),
                ("stats", "Statistics          Message counts & rates"),
                ("rx", "RX Control          Start/stop listener"),
                ("diagnose", "Diagnose            Check messaging health"),
                ("routing", "Routing Info        Hop limits & device role"),
                ("cleanup", "Cleanup             Purge old messages"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Messaging",
                "Mesh network messaging:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "send": ("Send Message", self._messaging_send),
                "live": ("Live Feed", self._messaging_live_feed),
                "messages": ("View Messages", self._messaging_view),
                "convos": ("Conversations", self._messaging_conversations),
                "dmdeliv": ("DM Delivery", self._messaging_dm_delivery),
                "ownid": ("Own Radio ID", self._messaging_own_id),
                "stats": ("Statistics", self._messaging_stats),
                "rx": ("RX Control", self._messaging_rx_control),
                "diagnose": ("Diagnose", self._messaging_diagnose),
                "routing": ("Routing Info", self._messaging_routing),
                "cleanup": ("Cleanup", self._messaging_cleanup),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "MessagingHandler._messaging_menu")

    def _messaging_live_feed(self):
        import threading

        clear_screen()
        print("=== Live Message Feed ===")
        print("  Listening for mesh messages via event bus...")
        print("  Press Enter to stop.\n")
        print(f"  {'Time':<10} {'Dir':<4} {'From':<14} {'Ch':<4} {'Net':<6} Message")
        print(f"  {'-'*65}")

        msg_count = [0]

        def _on_message(event):
            direction = getattr(event, 'direction', '?')
            arrow = '<-' if direction == 'rx' else '->'
            ts = getattr(event, 'timestamp', None)
            time_str = ts.strftime("%H:%M:%S") if ts else "??:??:??"
            node = getattr(event, 'node_name', '') or getattr(event, 'node_id', '') or '?'
            if len(node) > 12:
                node = node[:12]
            channel = getattr(event, 'channel', 0)
            network = getattr(event, 'network', '?')
            content = getattr(event, 'content', '')
            if len(content) > 35:
                content = content[:32] + "..."

            print(f"  {time_str:<10} {arrow:<4} {node:<14} {channel:<4} {network:<6} {content}")
            msg_count[0] += 1

        event_bus.subscribe('message', _on_message)

        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            event_bus.unsubscribe('message', _on_message)

        print(f"\n  Stopped. {msg_count[0]} messages received during session.")
        print()
        self.ctx.wait_for_enter()

    def _messaging_send(self):
        if _messaging() is None:
            self.ctx.dialog.msgbox("Unavailable", "Messaging module not available.\nFile: src/commands/messaging.py")
            return

        target = ask_send_target(self.ctx.dialog, node_only=False)
        if target is None:
            return
        dest, slot = target

        text = self.ctx.dialog.inputbox("Message", "Enter message text:")
        if not text:
            return

        net_choices = [
            ("auto", "Auto-detect         Choose best path"),
            ("meshtastic", "Meshtastic          Direct LoRa radio"),
            ("rns", "RNS / Reticulum     Via RNS transport"),
        ]
        if slot is not None:       # a channel slot is a radio's; RNS has none
            net_choices = [c for c in net_choices if c[0] != "rns"]
        network = self.ctx.dialog.menu(
            "Network",
            "Send via which network?",
            net_choices
        )
        if not network:
            return

        clear_screen()
        print("=== Sending Message ===\n")
        dest_display = dest if slot is None else f"everyone on channel slot {slot}"
        print(f"  To:      {dest_display}")
        print(f"  Network: {network}")
        print(f"  Text:    {text[:60]}{'...' if len(text) > 60 else ''}")
        print()

        result = _messaging().send_message(
            content=text,
            destination=dest,
            network=network,
            channel=slot,
        )

        unsent = isinstance(result.data, dict) and result.data.get("delivered") is False
        if isinstance(result.data, dict) and result.data.get("state") == "unknown":
            print(f"  \033[0;33m?\033[0m {result.message}")
        elif result.success and not unsent:
            print(f"  \033[0;32mSent\033[0m: {result.message}")
        elif result.success:       # saved, but no radio or gateway took it
            print(f"  \033[0;31mNOT sent\033[0m: {result.message}")
        else:
            print(f"  \033[0;31mFailed\033[0m: {result.message}")
            if result.error:
                print(f"  Error: {result.error}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_view(self):
        clear_screen()
        print("=== Recent Messages ===\n")

        if _messaging() is None:
            print("  Messaging module not available.")
            self.ctx.wait_for_enter()
            return

        result = _messaging().get_messages(limit=20)

        if not result.success:
            print(f"  Error: {result.message}")
            self.ctx.wait_for_enter()
            return

        messages = result.data.get('messages', [])
        if not messages:
            print("  No messages recorded yet.")
            # The map daemon's listener already runs on boxes with a map; an
            # empty history on a quiet uplinked channel is normal, not a fault
            # (live-truth pass 2026-09-25 — this used to say "start the listener").
            print(f"  {_RECORDING_NOTE}")
            print(f"  Listener: {_listener_line()}")
            print(f"  {_INBOX_NOTE}")
            self.ctx.wait_for_enter()
            return

        print(f"  Showing {len(messages)} most recent — newest "
              f"{_age_line(messages[0].get('timestamp'))}")
        print(f"  {_RECORDING_NOTE}")
        print(f"  Listener: {_listener_line()}")
        print(f"  {_INBOX_NOTE}\n")
        print(f"  {'Time':<20} {'From':<12} {'To':<12} {'Net':<6} Message")
        print(f"  {'-'*70}")

        for msg in messages:
            ts = msg.get('timestamp', '?')[:19]
            from_id = msg.get('from_id', '?')[:10]
            to_id = msg.get('to_id', 'bcast')[:10] if msg.get('to_id') else 'bcast'
            net = msg.get('network', '?')[:5]
            content = msg.get('content', '')
            if len(content) > 30:
                content = content[:27] + "..."
            print(f"  {ts:<20} {from_id:<12} {to_id:<12} {net:<6} {content}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_dm_delivery(self):
        clear_screen()
        print("=== DM Delivery ===\n")
        for line in dm_delivery_lines(_fetch_inbox()):
            print(f"  {line}")
        print()
        self.ctx.wait_for_enter()

    def _messaging_conversations(self):
        clear_screen()
        print("=== Conversations ===\n")

        if _messaging() is None:
            print("  Messaging module not available.")
            self.ctx.wait_for_enter()
            return

        result = _messaging().get_conversations()

        if not result.success:
            print(f"  Error: {result.message}")
            self.ctx.wait_for_enter()
            return

        convos = result.data.get('conversations', [])
        if not convos:
            print("  No conversations found.")
            self.ctx.wait_for_enter()
            return

        print(f"  {'Node':<16} {'Messages':>8} {'Last Message':<20} Network")
        print(f"  {'-'*55}")

        for convo in convos:
            node = convo.get('node_id', '?')[:14]
            count = convo.get('message_count', 0)
            last = convo.get('last_message', '?')[:19]
            net = convo.get('network', '?')
            print(f"  {node:<16} {count:>8} {last:<20} {net}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_stats(self):
        clear_screen()
        print("=== Messaging Statistics ===\n")

        if _messaging() is None:
            print("  Messaging module not available.")
            self.ctx.wait_for_enter()
            return

        result = _messaging().get_stats()

        if not result.success:
            print(f"  Error: {result.message}")
            self.ctx.wait_for_enter()
            return

        data = result.data
        # Required keys read strictly: this screen read 'total_messages' (the
        # command returns 'total'), and .get(..., 0) printed "Total: 0" beside
        # "Received: 19185" (live-truth pass 2026-09-25).
        print(f"  Total messages:       {data['total']}")
        print(f"  Sent:                 {data['sent']}")
        print(f"  Received:             {data['received']}")
        print(f"  Last 24h:             {data['last_24h']}")
        print(f"  Newest message:       {_age_line(data.get('newest'))}")
        print(f"  Listener:             {_listener_line()}")
        print()
        print(f"  {_RECORDING_NOTE}")
        print()

        by_net = data.get('by_network', {})
        if by_net:
            print("  By network:")
            for net, count in by_net.items():
                print(f"    {net:<20} {count}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_rx_control(self):
        if _messaging() is None:
            self.ctx.dialog.msgbox("Unavailable", "Messaging module not available.")
            return

        status = _messaging().get_rx_status()
        is_running = status.data.get('running', False) if status.success else False

        if is_running:
            action = self.ctx.dialog.yesno(
                "RX Listener Active",
                "Message receiver is running.\n\nStop listening?"
            )
            if action:
                result = _messaging().stop_receiving()
                self.ctx.dialog.msgbox("RX Stopped", result.message)
        else:
            action = self.ctx.dialog.yesno(
                "RX Listener Stopped",
                "Message receiver is not running.\n\nStart listening for messages?"
            )
            if action:
                result = _messaging().start_receiving()
                if result.success:
                    self.ctx.dialog.msgbox("RX Started", result.message)
                else:
                    self.ctx.dialog.msgbox("RX Failed", f"{result.message}\n\n{result.error or ''}")

    def _messaging_own_id(self):
        """BIC-2 DM slice 2: show + edit ``[meshtastic] own_node_id`` (global.ini)
        IN-APP (MF018, standalone user bar). The map reads it per request, so a
        save takes effect on the next send/inbox read -- no restart."""
        from utils import global_config, own_radio
        self.ctx.dialog.msgbox("Own Radio ID", own_id_summary(own_radio.resolve_own(fresh=False)))
        if not self.ctx.dialog.yesno(
                "Own Radio ID",
                f"Edit [meshtastic] {global_config.OWN_NODE_ID_KEY} in\n"
                f"{global_config.global_config_path()} ?", default_no=True):
            return
        try:
            path = global_config.ensure_own_node_id_section()
        except OSError as e:
            self.ctx.dialog.msgbox("Own Radio ID", f"Could not prepare the file:\n{e}")
            return
        from config_edit import edit_config_in_app
        edit_config_in_app(self.ctx, path, title="Own radio id (global.ini)")
        self.ctx.dialog.msgbox("Own Radio ID", own_id_summary(own_radio.resolve_own(fresh=False)))

    def _messaging_diagnose(self):
        clear_screen()
        print("=== Messaging Diagnostics ===\n")

        if _messaging() is None:
            print("  Messaging module not available.")
            self.ctx.wait_for_enter()
            return

        result = _messaging().diagnose()

        if result.success:
            print(f"  Status: \033[0;32mHealthy\033[0m")
        else:
            print(f"  Status: \033[0;31mIssues Found\033[0m")

        print(f"  {result.message}\n")

        data = result.data or {}
        for key, val in data.items():
            label = key.replace('_', ' ').title()
            if isinstance(val, bool):
                indicator = "\033[0;32mYes\033[0m" if val else "\033[0;31mNo\033[0m"
                print(f"  {label:<25} {indicator}")
            else:
                print(f"  {label:<25} {val}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_routing(self):
        clear_screen()
        print("=== Messaging Routing Info ===\n")

        if _messaging() is None:
            print("  Messaging module not available.")
            self.ctx.wait_for_enter()
            return

        result = _messaging().get_routing_info()

        if not result.success:
            print(f"  Error: {result.message}")
            self.ctx.wait_for_enter()
            return

        data = result.data or {}
        for key, val in data.items():
            label = key.replace('_', ' ').title()
            print(f"  {label:<25} {val}")

        print()
        self.ctx.wait_for_enter()

    def _messaging_cleanup(self):
        if _messaging() is None:
            self.ctx.dialog.msgbox("Unavailable", "Messaging module not available.")
            return

        confirm = self.ctx.dialog.yesno(
            "Cleanup Messages",
            "Delete messages older than 30 days?\n\n"
            "This removes old message history from the local database.\n"
            "Recent messages are preserved."
        )

        if not confirm:
            return

        result = _messaging().clear_messages(older_than_days=30)
        if result.success:
            self.ctx.dialog.msgbox("Cleanup Complete", result.message)
        else:
            self.ctx.dialog.msgbox("Cleanup Failed", result.message)


# What this history IS: the map daemon's listener records via MQTT, so only
# channels the radio uplinks to MQTT arrive here (measured 2026-09-25: one
# channel of four; the store's newest row was 50 days old).
_RECORDING_NOTE = ("Recorded by the map daemon's MQTT listener: only channels with "
                   "MQTT uplink enabled on the radio.")


def _age_line(stamp) -> str:
    """'<timestamp> (N d ago)' — a history's age is part of what it says.

    Rows carry SQLite ``CURRENT_TIMESTAMP``: UTC with NO zone. Compared with
    local ``now()`` the age was off by the UTC offset (HST: a 2 h old row read
    "0.0 h ago"), and a future stamp read fresh (non-author review 2026-10-08)."""
    if not stamp:
        return "none"
    from datetime import datetime, timezone
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return f"{stamp} (age unknown)"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - then).total_seconds()
    if secs < -60:
        return f"{stamp} (in the future by {-secs / 3600:.1f} h — clock skew; age unknown)"
    if secs >= 86400:
        return f"{stamp} ({secs / 86400:.0f} d ago)"
    return f"{stamp} ({max(secs, 0) / 3600:.1f} h ago)"


RX_STATUS_URL = "http://127.0.0.1:5000/api/messages/rx-status"
_INBOX_NOTE = ("Browser inbox: http://<this-box>:5000/inbox — read, reply, or start a "
               "channel/DM message (sending needs an operator login)")


def _listener_line(timeout: float = 3.0) -> str:
    """The recorder's own state, from the map daemon that runs it.

    On a quiet channel an empty history looks the same whether the listener is
    working or dead; this says which (2026-09-25). Unreachable is UNKNOWN,
    never "idle"."""
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(RX_STATUS_URL, timeout=timeout) as r:
            st = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as e:
        return f"UNKNOWN — map daemon not reachable ({e.__class__.__name__}); nothing is recorded without it"
    if st.get("state") != "connected":
        return f"NOT RECORDING — state {st.get('state')!r}" + (f": {st['error']}" if st.get("error") else "")
    since = str(st.get("connected_since") or "?")[:16].replace("T", " ")
    last = st.get("last_message_time")
    last_txt = f"last message {str(last)[:16].replace('T', ' ')}" if last else "none since connecting"
    line = f"connected since {since}, {st.get('messages_received', 0)} received ({last_txt})"
    # WHICH channels it hears (2026-10-13): "connected, 0 received" beside a
    # radio journaling texts was a listener deaf to un-uplinked channels.
    seen = st.get("channels_seen")
    if isinstance(seen, dict):
        heard = ", ".join(f"ch {k} ({v})" for k, v in sorted(seen.items(), key=lambda kv: int(kv[0])))
        line += f"; hearing {heard}" if heard else "; no channel heard yet"
    if str(st.get("subscription") or "").startswith("mqtt"):
        line += " — MQTT uplink only: a channel without uplink never reaches the inbox"
    return line


INBOX_URL = "http://127.0.0.1:5000/api/inbox"
#: Newest outbound DMs shown -- the screen is a glance, the web page the list.
DM_DELIVERY_SHOWN = 15


def _fetch_inbox(timeout: float = 5.0):
    """(doc, None) from the map daemon that runs the ack witness, or (None,
    why). The witness lives in the MAP's process: the TUI never judges."""
    import json
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(INBOX_URL, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")), None
    except urllib.error.HTTPError as e:
        # The map ANSWERED (e.g. 503 store unavailable): its body is the
        # truth, not "unreachable" (r1 F7).
        try:
            doc = json.loads(e.read().decode("utf-8", "replace"))
            if isinstance(doc, dict):
                return doc, None
        except (OSError, ValueError):
            pass
        return {"state": "unavailable", "error": f"HTTP {e.code}"}, None
    except (OSError, ValueError) as e:
        return None, f"{e.__class__.__name__}"


def dm_delivery_lines(fetched) -> list:
    """BIC-2 DM slice 1: the same per-DM verdict the web /inbox shows, read
    from the map. Unreachable / unavailable is UNKNOWN, never "no DMs"."""
    doc, why = fetched
    if doc is None:
        return [f"UNKNOWN — map daemon not reachable ({why}); DM delivery is "
                f"judged by the map's ack witness, not shown without it"]
    if not isinstance(doc, dict):
        # Fable r4 #6: a 200 whose JSON is not an object is not an inbox
        return [f"UNKNOWN — the map answered with a {type(doc).__name__}, not an inbox"]
    if doc.get("state") != "ok":
        return [f"UNKNOWN — inbox unavailable: {doc.get('error') or doc.get('state')}"]
    out = []
    w = doc.get("dm_witness") or {}
    out.append(w.get("line") or "DM acks: UNKNOWN — the map sent no witness line")
    # slice 2: can a DM sent to this radio appear here (the map builds it)
    out.append(w.get("dm_line") or "DMs to this radio: UNKNOWN — the map sent no line")
    if w.get("late_acks"):
        out.append(f"{w['late_acks']} ack(s) arrived after the waiting window "
                   f"(the window may be too short)")
    if doc.get("delivery_error"):
        out.append(f"⚠ {doc['delivery_error']}")
    sends = [(m.get("ts") or "", t.get("partner") or "?", m)
             for t in doc.get("threads") or []
             # the same scope the map judges (inbox_api._dm_sends) -- r1 F8
             if t.get("kind") == "dm" and t.get("network") == "meshtastic"
             for m in t.get("messages") or []
             if m.get("direction") == "out"]
    if not sends:
        out.append("No DMs sent from this box yet.")
        return out
    sends.sort(key=lambda x: x[0], reverse=True)
    out.append("")
    for ts, partner, m in sends[:DM_DELIVERY_SHOWN]:
        d = m.get("delivery")
        if isinstance(d, dict) and d:
            verdict = d.get("detail") or "UNKNOWN — delivery verdict malformed (no detail)"
        else:
            verdict = {"not_sent": "NOT SENT",
                       "unknown": "UNKNOWN, the radio did not answer"}.get(
                m.get("state"), "no delivery verdict (sent without a radio id)")
        text = (m.get("content") or "")[:20]
        out.append(f"{str(ts)[:16].replace('T', ' '):<16} → {partner:<10} "
                   f"{text!r:<24} {verdict}")
    if len(sends) > DM_DELIVERY_SHOWN:
        out.append(f"… {len(sends) - DM_DELIVERY_SHOWN} older — see /inbox")
    return out
