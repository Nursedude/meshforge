"""The kernel's table of open sockets — the ONE reader of listening addresses.

``/proc/net/tcp`` + ``tcp6``, and ``udp`` + ``udp6``: no root, no tool, no connection made. Used by
utils.broker_exposure (one port) and utils.service_exposure (every service).

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import ipaddress
import sys
from typing import List, NamedTuple, Optional, Tuple

PROC_TCP = ("/proc/net/tcp", "/proc/net/tcp6")
PROC_UDP = ("/proc/net/udp", "/proc/net/udp6")
_LISTEN = "0A"        # TCP, waiting for connections
_UNCONNECTED = "07"   # UDP, takes packets from anybody


class Listener(NamedTuple):
    addr: str       # an IPv4-mapped address is given as IPv4
    port: int
    inode: str      # the socket, as /proc/<pid>/fd names it: "socket:[inode]"
    proto: str = "TCP"

    @property
    def lan(self) -> bool:
        """Reachable from outside this box (bound to more than loopback)."""
        return not ipaddress.ip_address(self.addr).is_loopback


def listeners(paths: Tuple[str, ...] = PROC_TCP) -> Optional[List[Listener]]:
    """Every listening TCP socket; None = the table could not be read."""
    return _read(paths, _LISTEN, "TCP")


def udp_receivers(paths: Tuple[str, ...] = PROC_UDP) -> Optional[List[Listener]]:
    """Every UDP socket that takes packets from anybody; None = not read."""
    return _read(paths, _UNCONNECTED, "UDP")


def _read(paths: Tuple[str, ...], state: str, proto: str) -> Optional[List[Listener]]:
    found = []
    for i, name in enumerate(paths):
        try:
            with open(name, encoding="ascii") as f:
                rows = f.read().splitlines()[1:]
        except FileNotFoundError:
            if i == 0:
                return None
            continue                            # a kernel without IPv6
        except (OSError, ValueError):
            return None
        for row in rows:
            col = row.split()
            try:
                if col[3] != state:
                    continue
                addr, _, port = col[1].partition(":")
                raw = b"".join(int(addr[j:j + 8], 16).to_bytes(4, sys.byteorder)
                               for j in range(0, len(addr), 8))
                ip = ipaddress.ip_address(raw)
                found.append(Listener(str(getattr(ip, "ipv4_mapped", None) or ip),
                                      int(port, 16), col[9], proto))
            except (IndexError, ValueError, OverflowError):
                return None                     # not the table we know
    return found
