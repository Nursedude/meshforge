"""Who may use the config API on 127.0.0.1:8081: this account, and no web page.

It listens on loopback only, but loopback is shared by every account on the box
and by every web page a browser on it opens. It hands out gateway.json (with
its passwords), changes it, and in MeshAnchor it transmits (SEC-3, 2026-12-30).

The kernel knows which account owns the other end of a local connection
(/proc/net/tcp), so no password or token is needed. Whatever cannot be read is
refused. Byte-identical in MeshForge and MeshAnchor.
"""
import ipaddress
import os
import re
import socket
import sys
from typing import Optional, Set, Tuple

_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_ESTABLISHED = "01"


def _hex_addresses(ip: str, port: int) -> Set[str]:
    """`ip:port` as the kernel tables print it, plain and IPv4-in-IPv6."""
    word = int.from_bytes(socket.inet_aton(ip), sys.byteorder)
    mapped = int.from_bytes(b"\x00\x00\xff\xff", sys.byteorder)
    return {f"{word:08X}:{port:04X}",
            f"{'0' * 16}{mapped:08X}{word:08X}:{port:04X}"}


def peer_uid(client: Tuple[str, int], server: Tuple[str, int],
             tables=_TABLES) -> Optional[int]:
    """The account that owns the client's end, or None when it is not known.

    Only a live connection counts: one its owner has already closed stays in
    the table under uid 0, so a caller could pass for root by hanging up.
    """
    try:
        near = _hex_addresses(client[0], client[1])
        far = _hex_addresses(server[0], server[1])
    except (OSError, TypeError, ValueError, IndexError):
        return None
    for table in tables:
        try:
            with open(table, encoding="ascii") as fh:
                rows = fh.readlines()[1:]
        except (OSError, UnicodeDecodeError):
            continue
        for row in rows:
            f = row.split()
            if (len(f) > 9 and f[1] in near and f[2] in far
                    and f[3] == _ESTABLISHED and f[9] != "0"):
                try:
                    return int(f[7])
                except ValueError:
                    return None
    return None


def allowed_uids() -> Set[int]:
    """root, the account this runs as, and whoever started it with sudo."""
    me = os.geteuid()
    uids = {0, me}
    sudo_uid = os.environ.get("SUDO_UID", "")
    if me == 0 and sudo_uid.isdigit():
        uids.add(int(sudo_uid))
    return uids


def _loopback_name(host: str) -> bool:
    m = re.fullmatch(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9.-]+))(?::\d{1,5})?", host.strip())
    if not m:
        return False
    name = m.group(1) or m.group(2)
    if name.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def refusal(client: Tuple[str, int], server: Tuple[str, int], headers) -> Optional[str]:
    """Why this request is refused, in words for the caller; None = let it in."""
    if (headers.get("Origin") is not None
            or any(v.strip().lower() != "none"
                   for v in headers.get_all("Sec-Fetch-Site") or [])):
        return "refused: this API does not answer web pages"
    hosts = headers.get_all("Host") or []
    if len(hosts) > 1 or (hosts and not _loopback_name(hosts[0])):
        return "refused: open it as 127.0.0.1 or localhost"
    uid = peer_uid(client, server)
    if uid is None:
        return "refused: could not tell which account is asking"
    if uid not in allowed_uids():
        return ("refused: only root and the account that runs this program may "
                "use it (try sudo)")
    return None
