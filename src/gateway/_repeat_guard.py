"""Say so when the echo guard drops a repeated mesh message.

After bridging a broadcast mesh→RNS a gateway ignores the same text from the
same sender for a while (``true_origin_loop_guard_window_sec``), so a peer's
untagged copy of it is not bridged again. A person repeating themselves looks
the same. Until 2026-12-23 both vanished with only a debug line; the
operator's live drill found it. The drop is unchanged here: it is now shown as
its own entry, counted, and logged with its age (the measurement the window
must be judged by).
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from . import bridge_trace
from .base_handler import (
    get_rf_tx_registry, is_already_bridged, true_origin_loop_guard_window_s)

logger = logging.getLogger(__name__)

STAT = "mesh_repeat_not_bridged"


def note_repeat(handler, from_id: str, content_id: str, text: str,
                source: str, heard_by: str = "") -> None:
    """The guard just dropped this message: record it if it is a repeat.

    Only content THIS box handed to RNS counts, and never a tagged copy: a
    gateway put that on the air, not the sender. ``content_id`` is '' when the
    guard is off. ``text`` is never logged or stored. Never raises: bookkeeping must not undo the drop."""
    try:
        if is_already_bridged(text):
            return
        age = get_rf_tx_registry().handoff_age(content_id)
        if age is None or age > true_origin_loop_guard_window_s(handler.config):
            return   # not ours, or a later delivery of our own armed the guard
        with handler._stats_lock:
            handler.stats[STAT] = handler.stats.get(STAT, 0) + 1
        logger.info("Not bridged: same text from %s %.0f s ago (a repeat or an "
                    "echo, cannot tell); heard by %s", from_id, age,
                    ascii(heard_by[:12]) if heard_by else "this radio")
        with bridge_trace.message(SimpleNamespace(source_id=from_id), source):
            bridge_trace.mark("not_sent", "rns",
                              reason=f"same text from this sender {age:.0f} s ago")
    except Exception as e:  # noqa: BLE001 — see docstring
        bridge_trace.note_lost()
        logger.warning("Repeat not recorded: %s", e)
