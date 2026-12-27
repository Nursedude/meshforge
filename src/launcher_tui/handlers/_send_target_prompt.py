"""Who is this message for? The ONE question every screen that sends asks.

Everyone is only ever chosen on purpose. Before 2026-12-26 (SEND-1) a blank
answer was a broadcast on both screens, and on the Radio menu so was Cancel.
"""
from typing import Optional, Tuple

from gateway.wire_ids import send_target


def ask_send_target(dialog, node_only: bool = True) -> Optional[Tuple[str, Optional[int]]]:
    """``(destination, None)`` for one node, ``("^all", slot)`` for everyone on
    a channel slot, or ``None`` = send nothing (the user has been told why).

    ``node_only=False`` passes every address on exactly as typed (an RNS hash,
    a MeshCore contact, whose key prefix can look like a node id): the send
    picks the network and judges it.
    """
    typed = dialog.inputbox(
        "Destination",
        "Node ID (e.g. !abcd1234), or ^all for everyone on a channel:", "")
    if typed is None:
        return None
    dest = typed.strip()
    node, problem = send_target(dest)
    if node:
        return (node if node_only else dest), None
    if dest and problem:
        if not node_only:
            return dest, None
        dialog.msgbox("Nothing sent", problem)
        return None
    slot = dialog.inputbox(
        "Send to everyone?",
        ("" if dest else "You gave no node ID.\n\n")
        + "EVERYONE on the channel will read this.\n"
        "Which channel slot, 0 to 7? (0 = the primary channel)\n\n"
        "Leave blank to send nothing.", "")
    slot = (slot or "").strip()
    if slot in tuple("01234567"):
        return "^all", int(slot)
    if slot:
        dialog.msgbox("Nothing sent", f"{slot} is not a slot from 0 to 7.")
    return None
