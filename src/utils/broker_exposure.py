"""Who can get into this box's MQTT broker — what the broker screens say.

Two facts, never mixed (Fable r1 I-3: one line judged the running broker's
reach from the files, and called an open LAN broker "this box only"):
  * the RUNNING broker, measured: the kernel says which addresses listen
    (listening_on) and one MQTT login without a password says whether it lets a
    client in (anonymous_login). No model of which config file wins.
  * the config FILES, which take effect when mosquitto next starts: every
    listener and every ``allow_anonymous true`` (mosquitto_conf_scan).

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import ipaddress
import os
import socket
import sys
import textwrap
import time
from typing import List, Optional, Tuple

from utils import mosquitto_conf_scan as _scan

#: one address, connect to answer; a local broker answers in milliseconds
PROBE_TIMEOUT_S = 1.0
#: …and one screen: past it the rest are counted as not tried (r1 N-4: 8 s)
SCREEN_TIMEOUT_S = 3.0
#: addresses one screen asks: our port first, then the other listeners
_MAX_PROBES = 4
#: MQTT 3.1.1 CONNACK: bad user name or password / not authorised
_LOGIN_REFUSED = (4, 5)
_PROC_TCP = ("/proc/net/tcp", "/proc/net/tcp6")
_WIDTH = 64

#: (address to ask, does it listen beyond this box — None = could not be read)
Target = Tuple[str, Optional[bool]]


def _sockets(port: int) -> Optional[List[str]]:
    """Addresses a TCP socket LISTENS on for ``port``, from the kernel's own
    table (no root, no tool). [] = none; None = the table could not be read."""
    found = []
    for name in _PROC_TCP:
        try:
            with open(name, encoding="ascii") as f:
                rows = f.read().splitlines()[1:]
        except FileNotFoundError:
            if name == _PROC_TCP[0]:
                return None
            continue                            # a kernel without IPv6
        except (OSError, ValueError):
            return None
        for row in rows:
            col = row.split()
            try:
                addr, _, p = col[1].partition(":")
                if col[3] != "0A" or int(p, 16) != port:        # 0A = LISTEN
                    continue
                raw = b"".join(int(addr[i:i + 8], 16).to_bytes(4, sys.byteorder)
                               for i in range(0, len(addr), 8))
                ip = ipaddress.ip_address(raw)
            except (IndexError, ValueError, OverflowError):
                return None                     # not the table we know
            found.append(str(getattr(ip, "ipv4_mapped", None) or ip))
    return found


def listening_on(port: int) -> List[Target]:
    """Who to ask for ``port``: this box's loopback once, and each address of
    its own a listener is bound to. [] = nothing listens."""
    socks = _sockets(port)
    if socks is None:
        return [("127.0.0.1", None)]
    ips = [ipaddress.ip_address(a) for a in socks]
    out: List[Target] = []
    if any(i.is_unspecified for i in ips):      # every interface, loopback too
        v4 = any(i.is_unspecified and i.version == 4 for i in ips)
        out.append(("127.0.0.1" if v4 else "::1", True))
    elif any(i.is_loopback for i in ips):
        v4 = [str(i) for i in ips if i.is_loopback and i.version == 4]
        out.append((v4[0] if v4 else "::1", False))
    out += [(str(i), True) for i in ips if not (i.is_unspecified or i.is_loopback)]
    return list(dict.fromkeys(out))


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((host, port), timeout=timeout)


def _try_login(host: str, port: int, end: float, user: bytes) -> Tuple[str, str]:
    """One CONNECT, never with a password. ``user`` empty = no user name."""
    cid = f"open-check-{os.getpid()}".encode()
    body = (b"\x00\x04MQTT\x04" + (b"\x82" if user else b"\x02") + b"\x00\x0a"
            + len(cid).to_bytes(2, "big") + cid
            + (len(user).to_bytes(2, "big") + user if user else b""))
    slow = ("unknown", "it did not answer in time")
    try:
        left = end - time.monotonic()
        if left <= 0:
            return slow
        with _connect(host, port, left) as s:
            s.sendall(bytes((0x10, len(body))) + body)
            got = b""
            while len(got) < 4:
                left = end - time.monotonic()
                if left <= 0:
                    return slow
                s.settimeout(left)
                chunk = s.recv(4 - len(got))
                if not chunk:
                    return "unknown", "it closed the connection without an answer"
                got += chunk
            if got[:2] != b"\x20\x02":
                return "unknown", "the answer is not plain MQTT (TLS or websockets?)"
            if got[3] == 0:
                s.sendall(b"\xe0\x00")          # DISCONNECT
                return "accepted", ""
    except socket.timeout:
        return slow
    except OSError as e:
        return "unknown", type(e).__name__
    if got[3] in _LOGIN_REFUSED:
        return "refused", ""
    return "unknown", f"it refused for another reason (code {got[3]})"


def anonymous_login(host: str, port: int,
                    timeout: float = PROBE_TIMEOUT_S) -> Tuple[str, str]:
    """Does a client get in without a password? ("accepted" | "refused" |
    "unknown", why). Tried with no user name, then with one and no password: a
    broker with ``use_username_as_clientid`` refuses only the first (measured,
    mosquitto 2.0.21, r1 I-2). "refused" is about THESE logins: a
    ``clientid_prefixes`` broker may let another client id in. Publishes and
    subscribes to nothing."""
    end = time.monotonic() + timeout
    state, why = _try_login(host, port, end, b"")
    if state == "refused":
        state, why = _try_login(host, port, end, b"open-check")
    return state, why


def _wrap(mark: str, text: str) -> List[str]:
    # a path stays whole, so it can be copied
    return textwrap.wrap(f"{mark} {text}", _WIDTH, subsequent_indent="   ",
                         break_on_hyphens=False, break_long_words=False) or [mark]


def _running_lines(ports: List[int], found: "_scan.Openings") -> List[str]:
    """What the running broker does, measured: one line per address asked."""
    out: List[str] = []
    end = time.monotonic() + SCREEN_TIMEOUT_S
    asked = skipped = 0
    allowed = any(r.port is None for r in found.rows)
    complete = found.unknown is None and not found.more
    for n in ports:
        targets = listening_on(n)
        if not targets:
            out += _wrap("Note:", f"no program listens on port {n} of this box now.")
        for host, lan in targets:
            if asked >= _MAX_PROBES or time.monotonic() >= end:
                skipped += 1
                continue
            asked += 1
            state, why = anonymous_login(host, n)
            at = f"port {n}" if host in ("127.0.0.1", "::1") else f"{host} port {n}"
            reach = {True: "it listens on the network, not only on this box",
                     False: "it listens on this box only",
                     None: "whether it listens beyond this box is UNKNOWN"}[lan]
            when = "(login tried just now)" if lan is None else "(both checked just now)"
            if state == "accepted":
                out += _wrap("Note:" if lan is False else "!!",
                             f"{at}: the running broker lets a client in WITHOUT a "
                             f"password, and {reach} {when}.")
                if complete and not allowed and any(r.port for r in found.rows):
                    out += _wrap("Note:" if lan is False else "!!",
                                 "No config file allows that: mosquitto may still be "
                                 "running an older config. Restart it to apply the files.")
            elif state == "refused":
                out += _wrap("OK:", f"{at}: the running broker refused a login without a "
                             f"password; {reach} {when}.")
            else:
                out += _wrap("!!" if lan is not False else "Note:",
                             f"{at}: whether a client gets in without a password is "
                             f"UNKNOWN ({why}); {reach}.")
    if skipped:
        out += _wrap("!!", f"{skipped} more listening address(es) were not tried.")
    return out


def exposure_lines(port: int, claim_shown: bool = True) -> List[str]:
    """Screen lines: can someone get in without a password, and where else does
    this broker listen? "!!" only for what the network may reach or what cannot
    be judged; "Note:" for this box only, or for this app's own listener.
    ``claim_shown``: the screen already names ``port``'s own listeners."""
    port = int(port)
    found = _scan.broker_openings()
    ports = list(dict.fromkeys([port] + [r.port for r in found.rows if r.port is not None]))
    out = _running_lines(ports, found)
    files: List[str] = []
    for r in found.rows:
        mark = "!!" if r.lan else "Note:"
        if r.port is None:
            files += _wrap(mark, f"{r.path} sets '{r.line}': clients may get in without a "
                           "password" + ("." if r.lan else ", on this box only."))
        elif r.port == port and claim_shown:
            continue
        elif r.ours:            # the operator's own choice, never an alarm (r2 N-1):
            # without a password the login above, or the allow_anonymous row, warns
            files += _wrap("Note:", f"this app's own config, {r.path}, opens a listener"
                           f"{' on the network' if r.lan else ' (this box only)'}: {r.line}")
        else:
            files += _wrap(mark, f"{r.path} opens a listener"
                           f"{'' if r.lan else ' (this box only)'}: {r.line}")
    if found.more:
        files += _wrap("!!", f"and {found.more} more such line(s), not shown.")
    if found.unknown:
        files += _wrap("!!", "Other listeners or password settings: UNKNOWN — could not "
                       f"be read in full ({found.unknown}).")
    if files:
        out += ["Config files, used when mosquitto next starts:"] + files
    return out


def exposure_warning(port: int) -> List[str]:
    """One line for a menu with no room for the detail; [] when nothing warns."""
    if any(line.startswith("!!") for line in exposure_lines(port)):
        return ["!! This broker may be open: see Broker Manager > Mosquitto Service > Status"]
    return []
