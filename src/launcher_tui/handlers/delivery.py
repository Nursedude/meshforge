"""Delivery Handler — the domain's END on one screen: did messages arrive?

Renders ``utils.delivery_view`` for THIS box: the gateway's own delivery
record (windowed confirmation rate — the same count the stall probe judges —
plus lifetime totals and drops), its queue and dead letters, and the newest
synth / propagation soak round trips. Every number carries its source file
and age; a source that cannot be read says UNKNOWN and prints no number; an
organ absent by design (no gateway, no soak timer) says inert.

"Delivery legs" (BIC-2) is the per-route view of the same published record:
counts per ``<src>><dst>`` transport over 15m / 1h / 24h. It COUNTS and
judges no rate — the verdict stays on the Delivery screen.

"Bridged messages" (BIC-2) is the per-MESSAGE view of that record: one entry
per accepted message, one line per receiver.

⚠️ READ-ONLY. It reads files the gateway and the soak timers already publish
— never the delivery DB, never the radio, never a service. The TUI stays a
surface: acting on delivery stays in scripts run knowingly.
"""

import logging
import sys
from pathlib import Path

from handler_protocol import BaseHandler

logger = logging.getLogger(__name__)

_SRC = Path(__file__).resolve().parent.parent.parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


class DeliveryHandler(BaseHandler):
    """Did messages arrive on this box — with source and age per number."""

    handler_id = "delivery"
    menu_section = "dashboard"

    def menu_items(self):
        return [
            ("delivery", "Delivery            did messages arrive? (source+age)", None),
            ("delivery_legs", "Delivery legs       per route: 15m / 1h / 24h counts", None),
            ("delivery_messages", "Bridged messages    did THIS one arrive? per receiver", None),
        ]

    def execute(self, action):
        if action == "delivery":
            self._show()
        elif action == "delivery_legs":
            self._show_legs()
        elif action == "delivery_messages":
            self._show_messages()

    @staticmethod
    def _render_or_unknown(title, render, what):
        """One UNKNOWN fallback for both actions (review #8): a screen that
        could not see says so — it never shows nothing."""
        try:
            return render()
        except Exception as e:
            logger.warning("%s view failed: %s", title, e, exc_info=True)
            return (f"{title} — UNKNOWN\n\n{what} could not be read:\n"
                    f"  {type(e).__name__}: {e}\n\n"
                    "UNKNOWN is not a pass. This screen never changes anything.")

    def _show(self):
        def render():
            from utils.delivery_view import gather, render as _render
            return _render(gather())
        self.ctx.dialog.msgbox("Delivery", self._render_or_unknown(
            "Delivery", render, "The delivery sources on this box"))

    def _show_legs(self):
        def render():
            from utils.delivery_view import render_route_legs
            return render_route_legs()
        # textbox, not msgbox: routes x 3 windows scroll past one screen.
        self.ctx.dialog.textbox("Delivery legs", self._render_or_unknown(
            "Delivery legs", render, "The gateway's delivery record"))

    def _show_messages(self):
        def render():
            from utils.delivery_messages_view import render_messages
            return render_messages()
        self.ctx.dialog.textbox("Bridged messages", self._render_or_unknown(
            "Bridged messages", render, "The gateway's message record"))
