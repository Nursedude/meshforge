"""The mosquitto CONFIG SCAN — what mosquitto's files say, read-only.

Split out of broker_profiles.py (MF025, 2026-12-04) as one unit: the installed
meshforge.conf reader (``installed_listener``), who else claims a port
(``sibling_listeners`` / ``port_claim``) and the loopback rule. Everything here
READS; broker_profiles.install_mosquitto_config is the one writer, and it
writes ``MESHFORGE_CONF_PATH`` from THIS module (hfm #5: one constant).
"""
import ipaddress
import os
import re
import stat
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple


LOOPBACK_NAMES = ("localhost", "localhost.", "ip6-localhost", "ip6-loopback")


def is_loopback_host(host: str) -> bool:
    """THE loopback rule for broker hosts and listener addresses (profile
    reconnect, S2 ask, installed_listener): a loopback NAME, or an address
    that IS loopback (127.0.0.0/8, ::1 in any spelling) — never a prefix
    match (r2 #3: "127.example.com" is a hostname)."""
    h = (host or "").strip().lower()
    if (host or "").isascii() and h in LOOPBACK_NAMES:   # lower() folds Kelvin K → k (r11)
        return True
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


#: THE installed config path — install writes it, installed_listener reads it
MESHFORGE_CONF_PATH = Path("/etc/mosquitto/conf.d/meshforge.conf")


def installed_listener(path: Optional[Path] = None) -> Tuple[str, str]:
    """What the INSTALLED meshforge.conf listens on, read from the file.

    The profile's ``lan_listener`` is INTENT; this is the installed fact
    (a pre-0.8.0 file, or a toggle not yet installed, differ): "loopback" |
    "lan" | "absent" | "unreadable" | "unknown". This one file only — other
    conf.d files can add listeners. Default path resolved at CALL time
    (Fable r3 P-1: a def-time default read the box's real /etc in 8 tests).
    """
    path = path or (_default_conf_dir() / MESHFORGE_CONF_PATH.name)
    # ONE reader with the sibling scan (Fable r6 N1: a FIFO here blocked the
    # screen forever); _probe keeps a dangling link from reading absent (N4)
    kind, why, _ = _probe(path)
    text, err = (_read_conf(path) if kind in ("file", "missing")
                 else (None, [(str(path), f"{UNREADABLE}{why})")]))
    if text is None:
        if not err:
            return "absent", str(path)
        return "unreadable", _printable(f"{path}: {err[0][1][len(UNREADABLE):-1]}")
    lines = _conf_lines(text)
    listeners = [(tok, torn) for tok, torn in lines if tok and tok[0] == "listener"]
    clean = [tok for tok, torn in listeners if not torn]
    dl = _default_listener(lines, None)    # per_listener_settings lives elsewhere
    shown = _clip(_printable("; ".join(
        [" ".join(tok) for tok, torn in lines
         if tok and not torn and tok[0] in ("listener", "port", "bind_address")]
        + ([dl.opener] if dl.opener and dl.opener.split()[0] not in ("port", "bind_address")
           else []))))
    if any(len(tok) < 2 for tok in clean):
        return "unknown", _clip(_printable(   # conf.c:1482 "Empty listener value": fatal
            f"a listener line in {path} has no port — mosquitto refuses this config"))
    for tok in clean:                       # a MEASURED lan wins over a torn line (r2 N-b)
        if len(tok) < 3:
            return "lan", shown             # no address = every interface
        if not tok[2].startswith("/") and not is_loopback_host(tok[2]):   # "/…" = unix socket (r2 #4)
            return "lan", shown
    if dl.opener and (not dl.hosts or not all(is_loopback_host(h) for h in dl.hosts)):
        return "lan", shown                 # the DEFAULT listener (r2 I-2, r3 F1, r4)
    if len(clean) < len(listeners) or dl.torn:
        return "unknown", _printable(   # one torn rule with the scan (r1 review)
            f"a listener/port/bind_address line in {path} holds whitespace "
            "other than a space, which mosquitto does not split on — UNKNOWN")
    if any(tok[:1] == ["bind_interface"] for tok, t in lines):   # torn too (r7 N-1)
        return "unknown", _clip(_printable(
            f"bind_interface in {path}: which addresses mosquitto binds then is "
            "decided outside conf.c (net.c, not pinned here) — UNKNOWN"))
    if dl.unsure:
        return "unknown", _clip(_printable(
            f"'{dl.unsure}' before the first listener line in {path} opens "
            "mosquitto's default listener on every interface if another file "
            "sets per_listener_settings — UNKNOWN from this file"))
    if not clean and not dl.opener:
        return "unknown", _printable(f"no listener line in {path}")
    return "loopback", shown


#: a sibling_listeners line that is a READ FAILURE, not a measured listener
UNREADABLE = "unreadable ("


#: a port token outside C int range: atoi is undefined there (glibc wraps per
#: the BINARY's long size) — UNKNOWN, never guessed (r6 N3 + r1 review)
_OUT_OF_RANGE = 1 << 40


def _atoi(tok: str) -> Optional[int]:
    """The port mosquitto reads from a token — C atoi: optional sign, leading
    digits, the rest ignored (Fable r2 N-2, measured 2.0.21: ``038831``,
    ``38832abc``, ``+38833`` each opened that port). Never raises: a
    5000-digit token would trip Python's int-string limit, so anything past
    11 digits reads as ±_OUT_OF_RANGE before int()."""
    m = re.match(r"([+-]?)0*([0-9]+)", tok)  # ASCII only: atoi (Fable r3 N-3)
    if not m:
        return None
    digits = m.group(2)
    v = int(digits) if len(digits) <= 11 else _OUT_OF_RANGE
    return -v if m.group(1) == "-" else v


#: every kind _probe returns — consumers test ``== "file"`` / ``== "missing"``
#: and treat the rest as unreadable; a new kind must keep that true (hfm #7)
PROBE_KINDS = ("file", "dir", "other", "missing", "dangling", "error")


def _probe(p: Path) -> Tuple[str, str, Optional[Tuple[int, int]]]:
    """THE one filesystem probe the scan makes, and it never raises (Fable r2
    I-1, r3 I-1, r4 I-1: DirEntry.is_file / Path.exists / Path.resolve let
    EACCES, ELOOP and an embedded NUL escape and crashed install + every TUI
    screen). Returns (kind, reason, identity): kind in PROBE_KINDS —
    "dangling" is a symlink to nothing, never read as absent (r6 N4);
    identity = (st_dev, st_ino) for "same directory" checks, so no second call is needed. Follows symlinks, as mosquitto does."""
    try:
        st = os.stat(p)
    except FileNotFoundError:
        try:
            os.lstat(p)                     # the link itself is there (r6 N4)
        except (OSError, ValueError):
            return "missing", "missing", None
        return "dangling", "dangling symlink", None
    except (OSError, ValueError) as e:      # ValueError: embedded NUL (torn write)
        return "error", type(e).__name__, None
    ident = (st.st_dev, st.st_ino)
    if stat.S_ISREG(st.st_mode):
        return "file", "", ident
    if stat.S_ISDIR(st.st_mode):
        return "dir", "is a directory", ident
    return "other", "not a regular file", ident


def _default_conf_dir() -> Path:
    """The conf.d the scan reads when none is given — at CALL time, so a
    patched MESHFORGE_CONF_PATH is honoured (tests/conftest.py isolates it)."""
    return MESHFORGE_CONF_PATH.parent


def _printable(s: str) -> str:
    """Hit text the operator will SEE: a NUL or other control byte from a torn
    file is escaped, never passed on (Fable r5 I-1: a NUL reached the dialog
    argv and the named item became 'ValueError: embedded null byte')."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in s)


#: a mosquitto config larger than this is not read (r3 F5: no MemoryError)
_MAX_CONF_BYTES = 4 * 1024 * 1024


#: mosquitto's line buffer: 1000 bytes, fresh per FILE (conf.c:2226-2234),
#: grown by 1000 and kept across that file's lines (misc_mosq.c:274-275)
_BUF0 = _BUF_STEP = 1000
#: C's int buflen (misc_mosq.c:274): past this the reader is undefined
_INT_MAX = (1 << 31) - 1
def _realloc_floor(n: int) -> int:
    """The most a NUL-free file of at most ``n`` bytes grows mosquitto's line
    buffer. A line of L bytes leaves buflen = 1000 * ((L + 1) // 1000 + 1) —
    the +1 is a 999 (mod 1000) tail's extra realloc before the NULL read that
    drops it — monotone in L, so L = n is the max. Measured, not modelled:
    the compiled C, tests/fixtures/mosquitto_reader_buflen.json (r13 N1)."""
    return _BUF_STEP * ((n + 1) // _BUF_STEP + 1)


#: the largest buffer whose realloc we take as certain: EXACTLY what a
#: NUL-free capped file needs. Only a NUL line asks more.
_REALLOC_SURE = _realloc_floor(_MAX_CONF_BYTES)
#: more parsed lines than any real mosquitto config: UNKNOWN, not seconds of
#: per-line work downstream (Fable r12 N1: 4 MiB of "a\n" took 18.6 s, 662 MB)
_MAX_CONF_LINES = 20000


class _ReaderOverflow(Exception):
    """mosquitto's buffer would pass what realloc is sure to give (or a C
    int) — whether it delivers the line is box-dependent: UNKNOWN."""


def _mosquitto_read(data: bytes) -> Tuple[List[bytes], int]:
    """The lines mosquitto 2.0.21 hands its parser, byte for byte — a PORT of
    ``fgets_extending`` (lib/misc_mosq.c:247-282, glibc fgets semantics) and
    the conf.c:750-761 loop: a line is the buffer's C string (to its first
    NUL); one starting with '#', LF or CR, or empty, is skipped; trailing
    CR/LF are stripped. Differential-tested against that C compiled verbatim
    (tests/fixtures/mosquitto_reader_golden.json). Consequences it carries
    exactly: a NUL can drop the rest of a file or only its own line; a final
    unterminated line that exactly fills the buffer it entered with (E-1 +
    1000k bytes, E = 1000 in a fresh file — so 999 (mod 1000) only there) is
    dropped (Fable r7-r10; r13 r6 F1: a 999-byte tail after a 1500-byte line
    is DELIVERED)."""
    out: List[bytes] = []
    n, pos, eof = len(data), 0, False
    buflen = _BUF0
    # The buffer is NOT materialised (Fable r11 F1: 1 KB per line after a
    # NUL reached ~4 GB): only its C string matters — the bytes up to the
    # first NUL written since offset 0 — kept as chunks, plus buflen.
    parts: List[bytes] = []
    slen, last = 0, 0                       # strlen(buf), buf[strlen-1]

    def fgets(size: int) -> Optional[bytes]:   # None = NULL
        nonlocal pos, eof
        if pos >= n:
            eof = True
            return None
        limit = size - 1
        nl = data.find(b"\n", pos, pos + limit)   # never slice buflen bytes (r12 F2)
        end = nl + 1 if nl >= 0 else min(pos + limit, n)
        if nl < 0 and end - pos < limit:
            eof = True                      # read ran into EOF
        chunk = data[pos:end]
        pos += len(chunk)
        return chunk

    def _swallow_to_eof() -> bool:
        """A NUL fixed strlen mid-line, so no EOL is ever seen again: the loop
        extends (limit 1000 per fgets) to EOF. Count those reads instead of
        running them (r11 F1: 2M lines took 14 s). True iff the last fgets hit
        EOF with data (a final segment not a multiple of 1000 bytes)."""
        nonlocal pos, eof, buflen
        segs = data[pos:].split(b"\n")
        reads = sum((len(sg) + _BUF_STEP) // _BUF_STEP for sg in segs[:-1])
        tail = len(segs[-1])
        reads += -(-tail // _BUF_STEP)
        got = tail % _BUF_STEP != 0         # EOF inside a read that returned data
        calls = reads + (0 if got else 1)   # else one more fgets returns NULL
        # Delivering this line needs every realloc up to buflen to succeed
        # (misc_mosq.c:276-278: a failure returns NULL and DROPS it). Past what
        # any NUL-free 4 MiB file needs, that is box-dependent (Fable r12 F1:
        # 1 GB RLIMIT_AS dropped it) — UNKNOWN. A dropped line drops either way.
        if got and buflen + calls * _BUF_STEP > _REALLOC_SURE:
            raise _ReaderOverflow()
        buflen += calls * _BUF_STEP
        pos, eof = n, True
        return got

    def fgets_extending() -> bool:
        nonlocal buflen, slen, last
        offset, nul = 0, False
        parts.clear()
        slen = 0
        while True:
            chunk = fgets(buflen - offset)
            if chunk is None:
                return False
            if not nul:                     # written at offset == slen (contiguous)
                k = chunk.find(b"\x00")
                if k >= 0:
                    chunk, nul = chunk[:k], True
                if chunk:
                    parts.append(chunk)
                    slen += len(chunk)
                    last = chunk[-1]
            if eof:
                return True
            if slen == 0 or last == 0x0A:
                return True
            if nul:
                return _swallow_to_eof()    # the C string is fixed: skip the loop
            offset = buflen - 1             # no EOL: extend (misc_mosq.c:273-280)
            if buflen > _INT_MAX - _BUF_STEP:
                raise _ReaderOverflow()     # C: signed int overflow — not followable
            buflen += _BUF_STEP

    while fgets_extending():
        if slen == 0 or parts[0][0] in (0x23, 0x0A, 0x0D):   # conf.c:752-755
            continue
        line = b"".join(parts).rstrip(b"\r\n")
        if line:
            out.append(line)
    return out, buflen          # buflen: the final buffer, as C leaves it


def _mosquitto_lines(data: bytes) -> List[bytes]:
    """The lines mosquitto parses (see _mosquitto_read)."""
    return _mosquitto_read(data)[0]


#: longest hit/detail text a screen gets — a 2 MiB port token never reaches
#: the dialog argv (E2BIG drops the whole msgbox; Fable r4 N-2)
_CLIP = 300


def _clip(s: str) -> str:
    return s if len(s) <= _CLIP else s[:_CLIP] + f"… (+{len(s) - _CLIP} chars)"


def _read_conf(path: Path) -> Tuple[Optional[str], List[Tuple[str, str]]]:
    """THE one config-file read: (text, []) | (None, []) when missing |
    (None, [UNREADABLE hit]). ``text`` is exactly the lines mosquitto PARSES,
    one per "\\n" — read as BYTES through _mosquitto_lines, the port of its
    own reader (operator 2026-12-05: the reader drifted 3x — CR r1, NUL r7/
    r8, a 999-byte tail r10 — so it is ported, not modelled)."""
    def unreadable(why: str):
        return None, [(str(path), f"{UNREADABLE}{why})")]   # unknown ≠ clear
    try:
        # O_NONBLOCK + fstat of what was OPENED: a file swapped for a FIFO
        # after _probe can never block the screen (Fable r2 N-h)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, []
    except (OSError, ValueError) as e:
        return unreadable(type(e).__name__)
    try:                                    # until open() owns fd, WE close it
        st = os.fstat(fd)
        why = ("not a regular file" if not stat.S_ISREG(st.st_mode)
               else "too large" if st.st_size > _MAX_CONF_BYTES   # never a MemoryError (r3 F5)
               else "")
        f = None if why else open(fd, "rb")
    except (OSError, ValueError) as e:
        os.close(fd)
        return unreadable(type(e).__name__)
    if f is None:
        os.close(fd)
        return unreadable(why)
    with f:                                 # f owns fd: exactly one close (r3 F5)
        try:
            data = f.read(_MAX_CONF_BYTES + 1)   # cap what is READ, not the stat (r4 N-3)
            if len(data) > _MAX_CONF_BYTES:
                return unreadable("too large")
            try:
                lines = _mosquitto_lines(data)
            except _ReaderOverflow:
                return unreadable("mosquitto's line buffer would need to grow past "
                                  "what is certain to be allocated — UNKNOWN")
            if len(lines) > _MAX_CONF_LINES:
                return unreadable(f"more than {_MAX_CONF_LINES} lines — not scanned")
            if any(ln.startswith(b"\xef\xbb\xbf") for ln in lines):
                # a parsed line led by a BOM: it is part of the first token
                # (conf.c:764), an unknown variable, fatal (:2191-2192)
                return unreadable("a line starts with a BOM — mosquitto refuses it")
            # surrogateescape: an include_dir path keeps its RAW bytes for the
            # filesystem (r11 F2: 'replace' made a decoy directory reachable)
            return "\n".join(ln.decode("utf-8", "surrogateescape") for ln in lines), []
        except (OSError, ValueError, MemoryError) as e:
            return unreadable(type(e).__name__)


#: whitespace mosquitto does NOT split on: its tokenizer is strtok(" ")
#: (BELIEVED from mosquitto conf.c, not measured against the daemon)
_ODD_WS = re.compile(r"[^\S ]")


def _conf_lines(text: str) -> List[Tuple[List[str], bool]]:
    """(tokens, torn) per line, comments cut — THE one line rule for every
    reader (r1 review: two NUL rules drifted). Split on newline ONLY:
    str.splitlines also splits on \\f \\v \\x1c-\\x1e \\x85, which mosquitto
    does not (r5 nit). mosquitto drops trailing space/tab/CR and (BELIEVED,
    Fable r2 N-e: it may reject a leading tab instead — either way no LAN
    exposure is under-reported) leading space/tab; ``torn`` = the rest holds a NUL or other non-space
    whitespace, where str.split() and mosquitto read different tokens
    (``listener 1883\\r127.0.0.1`` is ONE token to mosquitto: no address)."""
    out = []
    for raw in text.split("\n"):
        body = raw.split("#", 1)[0].lstrip(" \t").rstrip(" \t\r")
        torn = "\x00" in body or bool(_ODD_WS.search(body))
        out.append((body.replace("\x00", " ").split(), torn))
    return out


#: What OPENS mosquitto's default listener — READ from the pinned source,
#: mosquitto 2.0.21 src/conf.c:424-454 (2026-12-04; never run here): directive
#: → the values that leave its field at the default (None = any value opens
#: it). ``port`` / ``bind_address`` set the default listener from ANY position
#: (:921, :1825); these set ``cur_listener``, which is the default listener
#: until the first ``listener`` line OF EACH FILE (:736 — a local per file).
_OPENERS = {
    "max_connections": ("-1",), "max_qos": ("2",), "maximum_qos": ("2",),
    "mount_point": None, "protocol": ("mqtt",), "socket_domain": None,
    "bind_interface": None, "use_username_as_clientid": ("false", "0"),
    "use_identity_as_username": ("false", "0"),
    "use_subject_as_username": ("false", "0"), "require_certificate": ("false", "0"),
    "tls_keyform": ("pem",), "cafile": None, "capath": None, "certfile": None,
    "keyfile": None, "tls_engine": None, "tls_engine_kpass_sha1": None,
    "ciphers": None, "dhparamfile": None,
    "ciphers_tls1.3": None,             # the DIRECTIVE (:1193), not the field ciphers_tls13
    "psk_hint": None, "crlfile": None,
}
#: …and these, ONLY under per_listener_settings true|1 — a GLOBAL flag, any
#: file (:76 cur_security_options, :2344 parse_bool). acl_file and
#: allow_anonymous never open it; nor do bridge or general options.
_SECURITY_OPENERS = {
    "password_file": None, "psk_file": None, "auth_plugin": None, "plugin": None,
    "allow_zero_length_clientid": ("true", "1"),
}


def _per_listener_settings(lines: List[Tuple[List[str], bool]]) -> bool:
    return any(tok[:1] == ["per_listener_settings"] and tok[1:2] in (["true"], ["1"])
               for tok, _ in lines)


class _DefaultListener(NamedTuple):
    opener: Optional[str]       # the first line that opens it (None = not opened)
    hosts: Tuple[str, ...]      # every bind_address value; () = every interface
    ports: Tuple[int, ...]      # every legacy port value; () = 1883
    unsure: Optional[str]       # a security opener when per_listener is unknown
    torn: bool                  # a torn port / bind_address / opener line


def _default_listener(lines: List[Tuple[List[str], bool]],
                      per_listener: Optional[bool]) -> _DefaultListener:
    """THE one reading of mosquitto's DEFAULT listener in one file (same kind
    three times: r2 ``port``, r3 ``bind_address``, r4 per_listener_settings —
    so it follows the source's own list, _OPENERS). ``per_listener`` None =
    not knowable from this file (installed_listener): a security opener
    before the first listener is then UNKNOWN."""
    opener = unsure = None
    hosts: List[str] = []
    ports: List[int] = []
    torn, scoped = False, True
    for tok, t in lines:
        if not tok:
            continue
        name, val = tok[0], (tok[1] if len(tok) >= 2 else "")
        if name == "listener":
            scoped = False              # cur_listener leaves the default (:1456)
            continue
        if name in ("port", "bind_address"):
            if t:
                torn = True
                continue
            opener = opener or " ".join(tok)
            v = _atoi(val) if name == "port" else None
            if v is not None:
                ports.append(v)
            elif name == "bind_address" and val:
                hosts.append(val)
            continue
        if not scoped or (name not in _OPENERS and name not in _SECURITY_OPENERS):
            continue
        keep = _OPENERS.get(name, _SECURITY_OPENERS.get(name))
        if t:
            torn = True
        elif name in _SECURITY_OPENERS and not per_listener:
            if per_listener is None and (keep is None or val not in keep):
                unsure = unsure or name
        elif keep is None or val not in keep:
            opener = opener or " ".join(tok)
    return _DefaultListener(opener, tuple(hosts), tuple(ports), unsure, torn)


def _port_hits(path: Path, text: str, port: int) -> List[Tuple[str, str]]:
    """``listener <port> …`` lines in one file. A torn listener / port /
    bind_address line, or a port outside C int range, is UNKNOWN (an
    UNREADABLE hit), never clear and never a measured clash. The DEFAULT
    listener (``port``, ``bind_address``, _OPENERS) spans files:
    sibling_listeners reads it once over all of them."""
    hits = []
    for tok, torn in _conf_lines(text):
        if not tok or tok[0] not in ("listener", "port", "bind_address"):
            continue
        line = " ".join(tok)
        if torn:
            hits.append((str(path), f"{UNREADABLE}torn line: {line})"))
            continue
        if tok[0] == "bind_address":
            continue
        if len(tok) < 2:                    # a listener / port with no port: fatal
            hits.append((str(path), f"{UNREADABLE}no port: {line})"))
            continue
        v = _atoi(tok[1])
        if v is not None and not -(1 << 31) <= v < (1 << 31):
            hits.append((str(path), f"{UNREADABLE}port out of range: {line})"))
        elif v == port and tok[0] == "listener":
            hits.append((str(path), line))
    return hits


def _include_targets(text: str) -> List[Path]:
    """``include_dir`` targets — the rest of the line (a path may hold spaces,
    r2 N-3). A ``#`` is a comment only at the line start (BELIEVED, mosquitto
    conf.c): a mid-line ``#`` stays in the path. Only a trailing CR is
    trimmed — str.strip() ate NBSP/FF/… and scanned a different directory
    (Fable r3 F2); sibling_listeners reports a path with ``#`` or edge/odd
    whitespace UNKNOWN rather than guess."""
    out = []
    for raw in text.split("\n"):
        if raw.lstrip(" \t").startswith("#"):
            continue
        m = re.match(r"[ \t]*include_dir[ \t]+(.*?)\r?$", raw, re.S)
        if m and m.group(1):
            out.append(Path(m.group(1)))
    return out


def _scan_dir(d: Path, skip: Optional[str] = None
              ) -> Tuple[List[Tuple[str, str]], List[Tuple[Path, str]]]:
    """(read-failure hits, [(path, text)]) for every *.conf mosquitto loads from d."""
    try:
        with os.scandir(d) as it:
            entries = sorted((e for e in it            # a bare ".conf" is not loaded
                              if e.name.endswith(".conf") and e.name != ".conf"),
                             key=lambda e: e.name)    # (mosquitto 2.0.21, r4 nit)
    except FileNotFoundError:
        return [], []                       # install creates it: nothing there
    except (OSError, ValueError) as e:
        return [(str(d), f"{UNREADABLE}{type(e).__name__})")], []
    hits: List[Tuple[str, str]] = []
    texts: List[Tuple[Path, str]] = []
    for e in entries:
        if e.name == skip:
            continue                        # ours
        p = Path(d) / e.name
        kind, why, _ = _probe(p)
        if kind != "file":                  # dangling / loop / dir / fifo / 000:
            hits.append((str(p), f"{UNREADABLE}{why})"))   # mosquitto still tries it
            continue
        text, err = _read_conf(p)
        if text is None:
            hits += err
        else:
            texts.append((p, text))
    return hits, texts


def sibling_listeners(port: int, conf_dir: Optional[Path] = None) -> List[Tuple[str, str]]:
    """OTHER mosquitto configs that claim ``port`` — (path, line) pairs.

    mosquitto loads mosquitto.conf and every ``include_dir`` *.conf: a second
    listener on one port stops the broker ("Address already in use").
    MEASURED 2026-12-04: the manager box carries MeshAnchor's live
    conf.d/01-meshanchor.conf on 1883 (twin of MA f4b36f82, port review r2
    M-3). Scans mosquitto.conf, conf_dir, and include_dir targets named in
    mosquitto.conf (one level). A read failure is a hit whose line starts
    with UNREADABLE — callers go through port_claim(), which keeps it apart
    from a measured clash. ``os.scandir``, never ``Path.glob``: on Python 3.13
    glob returns [] for an unreadable directory (measured), which reads clear.
    Conservative: any listener on the port counts, whatever its address.
    """
    port = int(port)                        # a str port never matches (r3 N-5)
    conf_dir = conf_dir or _default_conf_dir()
    main = conf_dir.parent / "mosquitto.conf"
    hits: List[Tuple[str, str]] = []
    text: Optional[str] = None
    kind, why, _ = _probe(main)
    if kind == "file":                      # ONE read of main for both parses
        text, hits = _read_conf(main)
    elif kind != "missing":                 # a FIFO would block the screen (r5 nit)
        hits = [(str(main), f"{UNREADABLE}{why})")]
    dirs = [conf_dir]
    conf_id = _probe(conf_dir)[2]
    seen_ids = {conf_id} - {None}           # same dir, other spelling: identity
    # only main's include_dir loads files (conf.c:1326-1349): a readable main
    # that never names conf.d means nothing there loads — ours included — so
    # its `port` lines must not move the default listener (Fable r9 F1). No
    # readable main (absent / unreadable): conf.d is scanned, the safe side.
    included = text is None
    times, undecided = 0, False             # conf.d inclusions; a target not judged
    for d in (_include_targets(text) if text is not None else []):
        ds = str(d)
        if "#" in ds:                       # comment or path? not measured (r2 N-d)
            hits.append((f"{main}: include_dir {d}", f"{UNREADABLE}'#' in the path)"))
            undecided = True
            continue
        if ds != ds.strip() or _ODD_WS.search(ds):   # trimmed or not? (r3 F2)
            hits.append((f"{main}: include_dir {d}", f"{UNREADABLE}whitespace in the path)"))
            undecided = True
            continue
        if not d.is_absolute():             # resolved against mosquitto's cwd (r2 N-4)
            hits.append((f"{main}: include_dir {d}", f"{UNREADABLE}relative path)"))
            undecided = True
            continue
        if d == conf_dir:
            included, times = True, times + 1
            continue
        if d in dirs:
            continue
        kind, why, ident = _probe(d)
        if kind != "dir":                   # mosquitto: fatal, rc 3 (r2 N-4)
            hits.append((str(d), f"{UNREADABLE}include_dir {why})"))
            undecided = True
            continue
        if conf_id is not None and ident == conf_id:
            included, times = True, times + 1
            continue
        if ident in seen_ids:
            continue
        seen_ids.add(ident)
        dirs.append(d)
    if not included and undecided:          # a target the scan could not judge may be
        hits.append((str(main), f"{UNREADABLE}whether mosquitto loads {conf_dir} is "
                                "UNKNOWN — an include_dir above could not be judged)"))
    elif not included:                      # conf.d: scanned anyway, the safe side (r10)
        hits.append((str(main), f"{UNREADABLE}no include_dir for {conf_dir}: mosquitto "
                                "never loads it, nor a MeshForge config there)"))
        dirs.remove(conf_dir)
    if times > 1:                           # conf.c:1335-1341: no dedupe (r10 nit 3)
        hits.append((str(main), f"{UNREADABLE}{conf_dir} is included {times} times — a "
                                "MeshForge listener there would load twice)"))
    files = [(main, text)] if text is not None else []
    for d in dirs:
        h, t = _scan_dir(d, MESHFORGE_CONF_PATH.name if d == conf_dir else None)
        hits += h
        files += t
    parsed = [(p, _conf_lines(t)) for p, t in files]
    per_listener = any(_per_listener_settings(ls) for _, ls in parsed)   # global (r4 I-1)
    opener, hosts, ports, torn_at = None, set(), set(), None
    for p, ls in parsed:                    # ONE default listener over all files
        dl = _default_listener(ls, per_listener)
        opener = opener or (dl.opener and (str(p), dl.opener))
        hosts.update(dl.hosts)
        ports.update(dl.ports)
        torn_at = torn_at or (str(p) if dl.torn else None)
    for p, t in files:
        hits += _port_hits(p, t, port)
    # mosquitto parses include_dir files INLINE (:1326-1349), so which `port`
    # is parsed last is not the scan order: EVERY port named is a candidate —
    # the safe side (Fable r5 I-2); none named = 1883 (:464-467)
    cand = ports or {1883}
    if opener and port in cand:
        which = f"port {port}" if len(cand) == 1 else \
            f"port {port} if it is the last 'port' mosquitto parses"
        hits.append((opener[0], f"{opener[1]} (opens mosquitto's default listener, "
                                f"{which}, {', '.join(sorted(hosts)) or 'every interface'})"))
    elif torn_at and port in cand:
        hits.append((torn_at, f"{UNREADABLE}torn default-listener line)"))
    seen, out = set(), []                   # include_dir of main's own dir (r3 N-4)
    for h in ((_clip(_printable(a)), _clip(_printable(b))) for a, b in hits):
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def port_claim(port: int, conf_dir: Optional[Path] = None
               ) -> Tuple[str, List[Tuple[str, str]]]:
    """THE one read of who else holds ``port``: ("clear" | "clash" |
    "unknown", hits). A measured listener wins over a read failure; a read
    failure alone is UNKNOWN, never a clash and never clear (hfm #1/#2)."""
    hits = sibling_listeners(port, conf_dir)
    clashes = [h for h in hits if not h[1].startswith(UNREADABLE)]
    if clashes:
        return "clash", _cap(clashes)
    if hits:
        return "unknown", _cap(hits)
    return "clear", []


#: MeshAnchor's live broker drop-in (MEASURED on the manager box 2026-12-04):
#: the refusal names it, and the cap keeps it on screen (Fable r6 N-1)
MESHANCHOR_CONF_NAME = "01-meshanchor.conf"

#: most hits a screen names — 150k sibling lines made a 15 MB refusal (r5 N-1)
_MAX_HITS = 12


def _cap(hits: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """The first _MAX_HITS, then one line counting the rest — in the same
    class (a read-failure list stays UNREADABLE), so the state never shifts."""
    if len(hits) <= _MAX_HITS:
        return hits
    hits = sorted(hits, key=lambda h: Path(h[0]).name != MESHANCHOR_CONF_NAME)   # stable
    more = f"and {len(hits) - _MAX_HITS} more"
    if hits[0][1].startswith(UNREADABLE):
        more = f"{UNREADABLE}{more})"
    return hits[:_MAX_HITS] + [("…", more)]


def port_claim_refusal(port: int, claim: Tuple[str, List[Tuple[str, str]]]
                       ) -> Optional[str]:
    """Install's refusal text for a claim, or None when the port is clear."""
    state, hits = claim
    if state == "clear":
        return None
    named = "\n".join(f"  {path}: {line}" for path, line in hits)
    if state == "unknown":
        return (f"Refused: whether another mosquitto config uses port {port} "
                f"is UNKNOWN — could not be checked:\n{named}\n\nA second "
                f"listener on one port stops mosquitto. Nothing installed. "
                f"Resolve the item above, then install again.")
    text = (f"Refused: another mosquitto config already uses port {port}:\n"
            f"{named}\n\nTwo listeners on one port stop mosquitto with "
            f"'Address already in use'. Nothing installed.\n")
    if any(Path(p).name == MESHANCHOR_CONF_NAME for p, _ in hits):
        text += ("01-meshanchor.conf is MeshAnchor's broker and may be in use: "
                 "point this profile at it rather than removing it. ")
    return text + ("Give this profile another port, or remove that listener "
                   "first.")

