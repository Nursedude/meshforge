"""Bridged messages, one entry each — did THIS one arrive? (BIC-2)

Renders ``snapshot.traces`` from the file the gateway already publishes. The
gateway judges (``gateway.bridge_trace.judge``); this only words it. A state
this screen does not know reads "unknown", never as a delivery.
"""
import os
import socket
import time
from typing import Any, List, Optional

from utils.delivery_view import (
    _DELIVERY_SNAPSHOT_SUBPATH, _gateway_state, _missing_record_leg,
    _read_published, _wrap, fmt_age)

TITLE = "BRIDGED MESSAGES"

#: Test-pinned to gateway.bridge_trace.STATES (hfm #7); operator wording
#: 2026-12-22. "{r}" = the reason.
WORDS = {
    "delivered": "delivered",
    "failed": "FAILED: {r}",
    "queued": "queued",
    "sent_broadcast": "sent, cannot be confirmed (mesh broadcast)",
    "sent_no_proof": "sent, no proof seen",
    "not_sent": "not sent: {r}",
    "unknown": "unknown: {r}",
}

NO_SEND = "unknown: accepted, but no send was recorded"


def _to(leg: dict) -> str:
    net, who = str(leg.get("protocol") or "?"), str(leg.get("recipient") or "")
    if who == "^all":
        return f"{net}, everyone"
    if not who:
        return net
    return f"{net} {who if who.startswith('!') else who[:8]}"


def leg_line(leg: Any) -> str:
    if not isinstance(leg, dict):
        return "unknown: misshaped record"
    state = leg.get("state")
    reason = str(leg.get("reason") or "").replace("_", " ")
    words = WORDS.get(state) if isinstance(state, str) else None
    if words is None:
        text = f"unknown: state {state!r} is newer than this screen"
    else:
        text = words.format(r=reason or "no reason recorded")
        if reason and "{r}" not in words:
            text += f" ({reason})"
    n, k = leg.get("parts"), leg.get("parts_in_state")
    if isinstance(n, int) and isinstance(k, int) and k < n:
        text += f" — {k} of {n} parts"
    return f"{_to(leg)}: {text}"


def entry_lines(entry: Any) -> List[str]:
    if not isinstance(entry, dict):
        return ["?  misshaped entry (not shown)"]
    ts = entry.get("ts")
    when = (time.strftime("%m-%d %H:%M:%S", time.localtime(ts))
            if isinstance(ts, (int, float)) else "time unknown")
    origin = str(entry.get("origin") or "")
    origin = origin if origin.startswith("!") else origin[:8]
    out = [f"{when}  from {entry.get('source') or '?'} {origin}".rstrip()]
    legs = entry.get("legs")
    if not isinstance(legs, list) or not legs:
        return out + ["    " + NO_SEND]
    for leg in legs:
        out += _wrap("-> " + leg_line(leg), indent="    ")
    return out


def render_messages(home: Optional[str] = None, now: Optional[float] = None,
                    gateway_resolver=None, unit_enabled_fn=None) -> str:
    now = time.time() if now is None else now
    if home is None:
        from utils.paths import get_real_user_home
        home = str(get_real_user_home())
    path = os.path.join(home, _DELIVERY_SNAPSHOT_SUBPATH)
    head = f"{TITLE} — {socket.gethostname()}"
    snap, age, why = _read_published(path, "snapshot", now)
    if snap is None:
        if why == "absent":
            leg = _missing_record_leg(
                TITLE, path, _gateway_state(gateway_resolver, unit_enabled_fn))
            return "\n".join([head, ""] + _wrap(f"{leg.status.upper()} — {leg.why}"))
        return "\n".join([head, ""] + _wrap(f"UNKNOWN — {why}"))
    if "traces" not in snap:
        return "\n".join([head, ""] + _wrap(
            "UNKNOWN — this gateway is older than per-message tracing. "
            "That is not the same as no messages."))
    traces = snap["traces"]
    if not isinstance(traces, dict) or not isinstance(traces.get("messages"), list):
        return "\n".join([head, ""] + _wrap(
            "UNKNOWN — the gateway could not read its own message record."))
    out = [f"{head}, record {fmt_age(age)}", ""]
    errors, hidden = traces.get("write_errors"), traces.get("hidden")
    errors = errors if isinstance(errors, int) else 0
    health = snap.get("health")
    lost = health.get("consecutive_write_errors") if isinstance(health, dict) else 0
    errors = max(errors, lost if isinstance(lost, int) else 0)
    hidden = hidden if isinstance(hidden, int) else 0
    if errors > 0:
        out += _wrap(f"⚠ {errors} record write(s) failed — an entry may be "
                     f"missing or incomplete.") + [""]
    if not traces["messages"]:
        out += (_wrap("UNKNOWN — messages were bridged, or records lost, but "
                      "none can be shown whole.") if errors > 0 or hidden > 0
                else ["No message has been bridged since tracing began."])
    for entry in traces["messages"]:   # newest first
        out += entry_lines(entry)
    if hidden > 0:
        out += [""] + _wrap(f"{hidden} older message(s) not shown.")
    out += [""] + _wrap("delivered = that receiver's own proof came back. "
                        "Nobody acknowledges a mesh broadcast.")
    return "\n".join(out)
