"""The one reading of a Meshtastic battery level.

0-100 is a percent. 101 is the firmware's "powered" flag, and it is not proof
of external power: a board with no USB sense sends it whenever the cell is
above 4.2 V. web/node_map.html ``batteryText`` says the same words.

Byte-identical in MeshForge and MeshAnchor (scripts/parity_check.py).
"""
import math

BATTERY_MAX_REAL = 100
POWERED_TEXT = "Powered or full"


def is_powered_flag(level) -> bool:
    """True for the firmware's 101, which is not a percent."""
    return _number(level) and level > BATTERY_MAX_REAL


def battery_text(level) -> str:
    """``55%``, ``Powered or full``, or ``--`` when it is not a number."""
    if not _number(level):
        return "--"
    return POWERED_TEXT if is_powered_flag(level) else f"{max(0, level):.4g}%"


def _number(level) -> bool:
    return (isinstance(level, (int, float)) and not isinstance(level, bool)
            and math.isfinite(level))
