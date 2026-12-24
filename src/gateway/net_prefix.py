"""``@mt:`` / ``@mc:`` / ``@rns:`` name the network of a private message.

A bare ``@name`` does not say which network the person is on, and names are
not unique on any of them (operator 2026-12-23). The prefix is only needed
where a name clashes; the refusal notices teach it.

Kept identical in MeshForge and MeshAnchor (``scripts/parity_check.py``). Pure.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

NETS = {"mt": "Meshtastic", "mc": "MeshCore", "rns": "RNS"}
_SPLIT_RE = re.compile(r"(%s):(.*)" % "|".join(NETS),
                       re.IGNORECASE | re.DOTALL | re.ASCII)
_RNS_HASH_RE = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)

#: How to write to one person, for the gateway status screen of both apps.
HOW_TO_LINES = (
    "WRITE TO ONE PERSON (from an RNS app, to the gateway):",
    "  @mt:BORG text       a Meshtastic node, by short name",
    "  @!b29fa244 text     the same, by node id",
    "  @mc:name text       a MeshCore contact",
    "  @rns: is not needed: write to the RNS address itself.",
    "  MeshForge delivers @mt:, MeshAnchor delivers @mc:.",
    "  One that cannot be delivered goes to no channel; a",
    "  reply says why (at most one a minute).",
)


def split_net(token: str) -> Tuple[Optional[str], str]:
    """The word after the ``@`` as (network, name): ``mt:BORG`` is
    ("mt", "BORG"), a bare name (None, name)."""
    m = _SPLIT_RE.fullmatch(token)
    return (m.group(1).lower(), m.group(2)) if m else (None, token)


def incomplete_text(net: str) -> str:
    """A prefix with no name, or a name with no text."""
    name = {"mt": "BORG", "mc": "BORG"}.get(net, "<address>")
    return (f"✗ Not sent: @{net}: needs a name and then the text, with no "
            f"space after the colon, like @{net}:{name} hello. It was not put "
            f"on any channel.")


def rns_text(name: str) -> str:
    """``name`` as he typed it, never cut: 32 characters of a longer one read
    as somebody's address. He is on RNS himself, and a copy through a gateway
    would come from the gateway, without his name or signature."""
    if _RNS_HASH_RE.fullmatch(name):
        return (f"✗ Not sent: that person is on RNS, as you are. Write to "
                f"{name.lower()} directly in your app, so that it comes from "
                f"you. It was not put on any channel.")
    return ("✗ Not sent: an RNS address is 32 characters, 0-9 and a-f. Write "
            "to it directly in your app; a gateway is not needed. It was not "
            "put on any channel.")
