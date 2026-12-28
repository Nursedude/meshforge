"""The map collector's per-source reason vocabulary -- ONE table.

Every map source records a ``reason_if_zero`` with its diagnostic (see
``MapDataCollector._record_diagnostic``). The browser turns that reason into a
health badge and a source dot. Until 2026-11-06 the browser kept its own short
list and drew any reason it did not know as healthy, so ``collect_timeout``,
``lock_contended``, ``stale_cached`` and ``slow_sysinfo`` all rendered as
``ok`` (maps audit H2).

This table is the vocabulary. ``web/node_map.html`` carries a byte-equal copy
(``SOURCE_REASON_STATE``), pinned by ``tests/test_map_source_honesty.py``,
which also fails when a collector emits a reason this table lacks.

States:
  ok           -- the source answered (an empty answer can still be healthy)
  inactive     -- off by design (not configured, disabled, deferred to the
                  gateway that owns the radio) -- not a fault
  stale        -- the source FAILED and the map is holding its last-known data
  warn         -- the source failed or could not be read in time
  unobservable -- the reason is not in this table: we do not know what it
                  means, so we never say healthy
"""
from typing import Any, Dict, Iterable, List, Mapping, Optional

STATES = ("ok", "inactive", "stale", "warn", "unobservable")

#: The meshtasticd leg's reason when the map hands the radio to the gateway
#: (#17). Federation reads it to say a gateway box's map is not a radio
#: witness by design. The collector writes it as a LITERAL so
#: test_map_source_honesty's scan sees it; a test pins the two equal.
DEFERRED_TO_GATEWAY = "deferred_to_gateway"

# Written as plain string pairs so the JS copy can be strict JSON.
SOURCE_REASON_STATE: Dict[str, str] = {
    "ok": "ok",
    "no_positions": "ok",
    "no_data": "ok",
    "not_configured": "inactive",
    "source_disabled": "inactive",
    "deferred_to_gateway": "inactive",
    "stale_cached": "stale",
    "unreachable": "warn",
    "collect_timeout": "warn",
    "lock_contended": "warn",
    "slow_sysinfo": "warn",
    "sysinfo_error": "warn",
    "neighbors_unread": "warn",
}


def reason_state(reason: Optional[str]) -> str:
    """State for a reason; anything outside the vocabulary is unobservable."""
    if not reason:
        return "unobservable"
    return SOURCE_REASON_STATE.get(reason, "unobservable")


def is_known_reason(reason: Optional[str]) -> bool:
    return bool(reason) and reason in SOURCE_REASON_STATE


#: MAP-H H12 (review F1/F3, MEASURED on the manager 2026-11-20): sources that
#: cannot TESTIFY that this box sees, so they never vote on "blind". Every
#: source ``_collect_locked`` runs must be a voter or listed here with why
#: (``tests/test_map_all_dark_is_blind.py`` fails on a new unlisted source).
NON_WITNESS_SOURCES: Dict[str, str] = {
    "unified_tracker": "derived: an in-memory tracker fed by the other sources",
    "node_tracker": "replay of this box's own last-known cache",
    "public_fallback": "records no diagnostic of its own (H10)",
}


def _is_lit(diag: Mapping[str, Any]) -> bool:
    """A source LIT this cycle: it answered (state ok, an empty answer counts),
    or it yielded features and is not merely holding last-known data."""
    state = reason_state(diag.get("reason_if_zero"))
    yielded = diag.get("yielded")
    has_yield = (isinstance(yielded, int) and not isinstance(yielded, bool)
                 and yielded > 0)
    return state == "ok" or (has_yield and state != "stale")


def all_dark_reason(diagnostics: Mapping[str, Mapping[str, Any]],
                    attempted: Iterable[str]) -> Optional[str]:
    """MAP-H H12: why this collect cycle is BLIND, or None when it is not.

    Judges only the sources ATTEMPTED THIS CYCLE (diagnostics carry the last
    cycle's values for sources that did not run). Sources ``inactive`` by
    design and ``NON_WITNESS_SOURCES`` do not vote. Blind = at least one voter and none lit. A source
    attempted with no diagnostic at all is dark (it left no witness). Nothing
    attempted, or every source inactive, is not blind -- a different question.
    """
    dark = []
    for src in sorted(set(attempted)):
        if src in NON_WITNESS_SOURCES:
            continue
        diag = diagnostics.get(src) or {}
        reason = diag.get("reason_if_zero")
        if reason_state(reason) == "inactive":
            continue
        if _is_lit(diag):
            return None
        dark.append(f"{src} {reason or 'no reason'}")
    if not dark:
        return None
    return "every map source dark: " + ", ".join(dark)


#: What a person calls each source, for a map saved to a file.
_SOURCE_NAMES = {
    "meshtasticd": "Meshtastic radio here", "mqtt": "MQTT", "rns_direct": "RNS here",
    "aredn": "AREDN nodes here", "aredn_worldmap": "AREDN world map",
    "meshcore_public": "MeshCore public map",
}
_NOT_READ = {"warn": "not read", "stale": "not fresh, an older list",
             "unobservable": "not known if it was read"}


def unread_sources(properties: Any) -> List[str]:
    """What was missing when these nodes were collected, one plain line each.

    ``properties`` is the node collection's own report. [] = nothing was missing
    as far as it says; a collection without a report (a node file) says nothing.
    """
    if not isinstance(properties, dict):
        return []
    diagnostics = properties.get("source_diagnostics")
    diagnostics = {str(k): v for k, v in diagnostics.items() if isinstance(v, dict)} \
        if isinstance(diagnostics, dict) else {}
    lines = []
    for source, diag in sorted(diagnostics.items()):
        if source in NON_WITNESS_SOURCES or source == "direct_radio":
            continue
        reason = diag.get("reason_if_zero")
        state = reason_state(reason if isinstance(reason, str) else None)
        if source == "meshtasticd" and state == "warn" \
                and _usb_radio_answers_for(diag, diagnostics.get("direct_radio")):
            continue
        yielded = diag.get("yielded")
        words = _NOT_READ.get(state)
        if state == "warn" and isinstance(yielded, int) and yielded > 0:
            words = "only partly read"
        if words:
            lines.append(f"{_SOURCE_NAMES.get(source, source)}: {words}")
    federation = properties.get("federation")
    if isinstance(federation, dict) and federation.get("enabled"):
        peers, rows = federation.get("peers"), federation.get("peer_status")
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        total = max(len(peers) if isinstance(peers, list) else 0, len(rows))
        silent = total - sum(1 for r in rows if r.get("last_sync"))
        if silent > 0:
            lines.append(f"Other boxes: {silent} of {total} not read")
    return lines


def _usb_radio_answers_for(meshtasticd: Mapping[str, Any], usb: Any) -> bool:
    """An unread meshtasticd leaves nothing out: the USB radio stood in for it,
    or this box has no radio. The USB leg reports only where no meshtasticd is
    installed, and says so when there is no USB radio either. Anything else it
    says, or leaves blank, is a radio that was not read."""
    if not isinstance(usb, dict):
        return False
    reason = usb.get("reason_if_zero")
    if reason == "ok":
        return True
    here = str(meshtasticd.get("notes") or "").startswith(("localhost:", "127.0.0.1:"))
    return here and reason == "not_configured"
