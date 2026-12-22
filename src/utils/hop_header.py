"""Hops a Meshtastic packet took, read from its header, or None = UNKNOWN.

0 is a MEASUREMENT ("heard direct") and screens draw a direct link from it,
so a header that cannot say must never read as 0 (MAP-H H16).

Byte-identical in MeshForge and MeshAnchor (scripts/parity_check.py).
"""
from typing import Optional

# hopStart/hopLimit are 3-bit header fields
MAX_HOPS = 7


def hop_field(value) -> Optional[int]:
    """A header hop field as an int in 0..MAX_HOPS, else None (bool is not a count)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_HOPS else None


def hops_from_header(hop_start, hop_limit) -> Optional[int]:
    """hopStart - hopLimit, or None when the header cannot say.

    None: hopStart missing or 0 (pre-2.3 firmware / stripped header), either
    field out of range or the wrong type, or hopLimit above hopStart.
    """
    start, limit = hop_field(hop_start), hop_field(hop_limit)
    if not start or limit is None or limit > start:
        return None
    return start - limit


def hops_text(hops) -> str:
    """A hop count for a screen; None is said, never shown as 0."""
    return "unknown" if hops is None else str(hops)


def packet_hops(packet: dict) -> Optional[int]:
    """The same, from a meshtastic-python packet dict.

    hopLimit is proto3 implicit-presence and the library omits zeros, so an
    ABSENT hopLimit is the wire value 0 (last hop spent). An absent hopStart
    stays unknown.
    """
    return hops_from_header(packet.get('hopStart'), packet.get('hopLimit', 0))
