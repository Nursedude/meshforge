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
import time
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


def _bound_loopback(host: str) -> bool:
    """is_loopback_host for an address mosquitto BINDS from a config token.
    ipaddress takes ANY scope id (``::1%#x`` reads loopback), but a host
    holding ``#`` or whitespace is comment text mosquitto kept in the token
    (r13 N3) — never a loopback bind (Fable r2 N2: numeric getaddrinfo fails
    on every such shape; bind_address then refuses the config, :925-927)."""
    return not re.search(r"[#\s]", host) and is_loopback_host(host)


#: _port_refusal's one NON-refusal reason: outside C int, atoi is undefined
#: (glibc aarch64 reads 4294969179 as 1883 — Fable r2 F2, measured). It may
#: open a real port: never "refused", never hides a measured lan (hfm #5)
PORT_UNDEFINED = "port outside C int — what mosquitto's atoi reads there is undefined"


def _port_refusal(tok: List[str]) -> Optional[str]:
    """THE refused-port-value rule — why mosquitto REFUSES this ``listener`` /
    ``port`` line's port, or None when it reads one. Pinned mosquitto 2.0.21
    conf.c: no value (:1482, :2366); ``listener`` atoi < 0 or > 65535 (:1389,
    WITH_UNIX_SOCKETS) or 0 with no host token — a ``#…`` one is dropped,
    :1399 — (:1403); ``port`` atoi < 1 or > 65535 (:1833). C atoi: no digits
    = 0 (Fable r2 N4); outside C int it is undefined — UNKNOWN, never guessed
    (r6 N3) — PORT_UNDEFINED, the one reason that is NOT a refusal. A refused
    config starts no listener. installed_listener asks what IS bound, so a
    refusal on a non-torn line (a torn one is UNKNOWN unless a lan is
    measured — Fable r2 F3) makes it UNKNOWN even beside a measured lan;
    port_claim asks what would clash once the config loads, so a measured
    listener still wins there (code-review r1: two questions, two orders)."""
    if len(tok) < 2:
        return "no port"
    v = _atoi(tok[1])
    v = 0 if v is None else v
    if not -(1 << 31) <= v < (1 << 31):
        return PORT_UNDEFINED
    if not (1 if tok[0] == "port" else 0) <= v <= 65535:
        return "invalid port value"
    if tok[0] == "listener" and v == 0 and (len(tok) < 3 or tok[2].startswith("#")):
        return "port 0 without a Unix socket path"   # :1403's own words
    return None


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
    text, err = (_read_conf(path, _ScanBudget()) if kind in ("file", "missing")
                 else (None, [(str(path), f"{UNREADABLE}{why})")]))
    if text is None:
        if not err:
            return "absent", str(path)
        return "unreadable", _printable(f"{path}: {err[0][1][len(UNREADABLE):-1]}")
    lines = _conf_lines(text)
    listeners = [(tok, torn) for tok, torn in lines if tok and tok[0] == "listener"]
    clean = [tok for tok, torn in listeners if not torn]
    dl = _default_listener(lines, None)    # per_listener_settings lives elsewhere
    shown = _shown("; ".join(                # O(_CLIP), not O(text) (r3 F2)
        [" ".join(tok) for tok, torn in lines
         if tok and not torn and tok[0] in ("listener", "port", "bind_address")]
        + ([dl.opener] if dl.opener and dl.opener.split()[0] not in ("port", "bind_address")
           else [])))
    why = [(_port_refusal(tok), tok) for tok, torn in lines
           if not torn and tok[:1] in (["listener"], ["port"])]
    refused = next((f"{w}: {' '.join(tok)}" for w, tok in why
                    if w and w != PORT_UNDEFINED), None)
    if refused:                             # :1389 / :1403 / :1833 — all fatal;
        return "unknown", _shown(           # _shown: O(_CLIP), never O(line) (r1)
            f"{path}: mosquitto refuses this config — {refused}")
    for tok in clean:                       # a MEASURED lan wins over a torn line (r2 N-b)
        if len(tok) < 3:
            return "lan", shown             # no address = every interface
        if _atoi(tok[1]) in (0, None):      # port 0 + a token = a unix socket path
            continue                        # (:1473-1474), never TCP (r2 N4)
        # port > 0: the token is the TCP bind HOST, even "/run/m.sock"
        # (:1473-1478 — only port 0 makes it a socket path; the old "/…"
        # exception read that loopback, Fable r2-r4). conf.c:1399 drops a
        # host token STARTING with '#' (every interface); _bound_loopback
        # reads any '#' host as not loopback (r2 N2)
        if not _bound_loopback(tok[2]):
            return "lan", shown
    if dl.opener and (not dl.hosts or not all(_bound_loopback(h) for h in dl.hosts)):
        return "lan", shown                 # the DEFAULT listener (r2 I-2, r3 F1, r4)
    undefined = next((" ".join(tok) for w, tok in why if w == PORT_UNDEFINED), None)
    if undefined:                           # after every measured lan (Fable r2 F2)
        return "unknown", _shown(     # reason BEFORE the token: the clip cuts digits (R3-2)
            f"{path}: {PORT_UNDEFINED} — UNKNOWN: {undefined}")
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


#: THE work bound of ONE scan, in units, over everything it touches (r13 N2).
#: Measured on a Pi 5 before it: 8 × 4 MiB of "\n" took 26.89 s (one fgets
#: per skipped line — _MAX_CONF_LINES counts only PARSED lines). Review then
#: found the same kind of hole in every loop the budget did not see (r1 reads
#: COUNTED after a NUL; r2 bytes/tokens 8.04 s, directory entries 3.65 s,
#: include_dir targets 38.96 s) — so EVERY loop an input can size charges it:
#: an fgets 1 (~0.8 µs) · _BYTES_PER_UNIT bytes 1 (tokenising ~80 ms/MiB) ·
#: a directory entry _LIST_COST, plus _ENTRY_COST for a .conf probed/opened (~36 µs) ·
#: an include_dir target _TARGET_COST. ~0.1-0.4 s worst case on a Pi 5;
#: mosquitto's shipped example config (~900 lines) costs ~2% (r4: 1.7-1.9%).
_SCAN_BUDGET = 100_000
#: …and a DEADLINE behind the units (operator 2026-12-05, r4 F1): kernel path
#: walks are work no unit sees — 1,900 symlinks into a padded 39-hop chain
#: took 13.47 s at ~3.5 ms a stat. Monotonic (hfm #6); past it = UNKNOWN,
#: the safe side, so a loaded box can only lose a verdict, never gain one.
_SCAN_DEADLINE_S = 1.0
_now = time.monotonic                       # the clock, injectable for tests
_BYTES_PER_UNIT = 50
_LIST_COST = 1
_ENTRY_COST = 50
_TARGET_COST = 50


class _BudgetSpent(Exception):
    """The scan budget ran out: what was being read is UNKNOWN."""


class _ScanBudget:
    """ONE per scan (sibling_listeners / installed_listener), shared by every
    file, entry and target it touches. Every raise leaves it spent (sticky:
    nothing after is opened — r2 F1)."""

    def __init__(self) -> None:
        self.left = _SCAN_BUDGET
        self.deadline = _now() + _SCAN_DEADLINE_S

    @property
    def spent(self) -> bool:
        return self.left <= 0               # nothing left: the next file is not opened

    def take(self, n: int = 1) -> None:
        self.left -= n
        if self.left >= 0 and _now() > self.deadline:
            self.left = -1                  # past the deadline: spent, sticky
        if self.left < 0:
            raise _BudgetSpent()


def _mosquitto_read(data: bytes, budget: Optional[_ScanBudget] = None
                    ) -> Tuple[List[bytes], int]:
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
    is DELIVERED). ``budget`` is the scan's time bound (r13 N2), charged one
    per fgets; None = unbounded, the pure port the differential tests run."""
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
        if budget is not None:
            budget.take()                   # raises _BudgetSpent (r13 N2)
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
        if budget is not None:              # ≥1 read per "\n": spent before the sum (r1),
            nls = data.count(b"\n", pos)    # and CHARGED so it stays spent (r2 F1)
            if nls > budget.left:
                budget.take(nls)
        segs = data[pos:].split(b"\n")
        reads = sum((len(sg) + _BUF_STEP) // _BUF_STEP for sg in segs[:-1])
        tail = len(segs[-1])
        reads += -(-tail // _BUF_STEP)
        got = tail % _BUF_STEP != 0         # EOF inside a read that returned data
        calls = reads + (0 if got else 1)   # else one more fgets returns NULL
        if budget is not None:
            budget.take(calls)              # counted, not run — charged all the same (r1)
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


def _mosquitto_lines(data: bytes, budget: Optional[_ScanBudget] = None
                     ) -> List[bytes]:
    """The lines mosquitto parses (see _mosquitto_read)."""
    return _mosquitto_read(data, budget)[0]


def _budget_why() -> str:
    return (f"the scan budget ({_SCAN_BUDGET} units over every line, byte, "
            f"file and include_dir of mosquitto's configs, or {_SCAN_DEADLINE_S:g} s) "
            "is spent — more than any real config; not scanned, UNKNOWN")


#: longest hit/detail text a screen gets — a 2 MiB port token never reaches
#: the dialog argv (E2BIG drops the whole msgbox; Fable r4 N-2)
_CLIP = 300


def _clip(s: str) -> str:
    return s if len(s) <= _CLIP else s[:_CLIP] + f"… (+{len(s) - _CLIP} chars)"


def _shown(s: str) -> str:
    """_printable + _clip in ONE pass that stops at _CLIP output chars: the
    cost is O(_CLIP), never O(len(s)) (r13 N2 r3 F1/F2: escaping a 3,700-char
    path per hit, or a 4 MiB token, BEFORE the clip took 24.8 s / 256 MB).
    Never splits an escape; the tail is counted in RAW chars."""
    if len(s) <= _CLIP and s.isprintable():   # C speed: the common case
        return s
    out, n = [], 0
    for i, c in enumerate(s):
        e = c if c.isprintable() else repr(c)[1:-1]
        if n + len(e) > _CLIP:
            return "".join(out) + f"… (+{len(s) - i} chars)"
        out.append(e)
        n += len(e)
    return "".join(out)


#: most hits per class (measured clash / UNREADABLE) sibling_listeners
#: FORMATS; the rest are counted in one row of the same class (r3 F1: ~80k
#: in-budget hits × a deep path). port_claim shows _MAX_HITS of them anyway.
_MAX_KEPT_HITS = 100


def _read_conf(path: Path, budget: Optional[_ScanBudget] = None
               ) -> Tuple[Optional[str], List[Tuple[str, str]]]:
    """THE one config-file read: (text, []) | (None, []) when missing |
    (None, [UNREADABLE hit]). ``text`` is exactly the lines mosquitto PARSES,
    one per "\\n" — read as BYTES through _mosquitto_lines, the port of its
    own reader (operator 2026-12-05: the reader drifted 3x — CR r1, NUL r7/
    r8, a 999-byte tail r10 — so it is ported, not modelled). ``budget``
    running out during the read = UNREADABLE (r13 N2; _scan_dir never opens
    a file once it is spent)."""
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
                if budget is not None:      # tokenising is per byte (r2 F3)
                    budget.take(len(data) // _BYTES_PER_UNIT)
                lines = _mosquitto_lines(data, budget)
            except _BudgetSpent:
                return unreadable(_budget_why())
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
#: a '#' that STARTS a token — strtok_r splits on " " only (conf.c:764)
_COMMENT_TOKEN = re.compile(r"(?:^| )#")


def _strtok_spaces(s: str) -> List[str]:
    """strtok_r(s, " ") — runs of non-space; a TAB stays inside its token.
    THE one past-cut tokenizer (its cost moved twice: r2 F1 a per-space list,
    43 MB / 0.15 s; r3 R3-1 findall, 0.32-0.39 s on tab-dense 4 MiB tails).
    Only spaces: str.split() agrees and is C. Else filter over split(" "):
    measured Pi 5 worst 0.10 s on 4 MiB (old split() was 0.02-0.06 s — a wrong
    tokenizing, bought back at ≤0.08 s of the 1.0 s scan deadline); pinned on
    every dense shape in tests/test_mosquitto_conf_hash.py."""
    if not _ODD_WS.search(s):
        return s.split()
    return list(filter(None, s.split(" ")))


def _conf_lines(text: str) -> List[Tuple[List[str], bool]]:
    """(tokens, torn) per line — THE one line rule for every reader (r1
    review: two NUL rules drifted). A ``#`` comments out a line only at its
    start (conf.c:752); MID-line it is token text, and each directive's
    consumer reads it as conf.c does (r13 N3: ``listener 1883 127.0.0.1#x``
    binds host ``127.0.0.1#x``). An INDENTED ``#`` line reads as a comment
    here; mosquitto refuses it as "Unknown configuration variable" (:2192)
    — a refused config, not modelled (r9 F4 class). Split on newline ONLY:
    str.splitlines also splits on \\f \\v \\x1c-\\x1e \\x85, which mosquitto
    does not (r5 nit). mosquitto drops trailing space/tab/CR and (BELIEVED,
    Fable r2 N-e: it may reject a leading tab instead — either way no LAN
    exposure is under-reported) leading space/tab; ``torn`` = the rest holds a NUL or other non-space
    whitespace, where str.split() and mosquitto read different tokens
    (``listener 1883\\r127.0.0.1`` is ONE token to mosquitto: no address)."""
    out = []
    for raw in text.split("\n"):
        body = raw.lstrip(" \t").rstrip(" \t\r")
        if body.startswith("#"):    # conf.c:752 — '#' is a comment ONLY at the line
            body = ""               # start; mid-line it stays in the token (r13 N3)
        # torn is judged up to the first SPACE-separated '#…' token: past it no
        # one-token reader reads (listener drops it, :1399), and a whole-rest
        # reader's verdict cannot turn on it (_bound_loopback refuses any host
        # holding '#' — Fable r2 N2: ipaddress alone takes '::1%#x'; cafile &
        # co open on any value) — review r1 I1
        cut = _COMMENT_TOKEN.search(body)
        head = body[:cut.start()] if cut else body
        torn = "\x00" in head or bool(_ODD_WS.search(head))
        # past the cut, tokens split on SPACE only, as strtok_r(" ") does:
        # `listener #<TAB>1883` is ONE token '#\t1883' — port 0, no socket
        # path, refused (:1403) — never port 0 + path '1883' (Fable r1 N3)
        body = body.replace("\x00", " ")
        toks = body[:cut.start()].split() if cut else body.split()
        if cut:
            tail = body[cut.start():]
            toks += _strtok_spaces(tail)
        out.append((toks, torn))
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


#: _OPENERS read through atoi (:1651 max_connections, :1658 conf__parse_int
#: for max_qos/maximum_qos): `max_qos 2#x` / `max_qos 02` ARE 2 (r13 N3)
_INT_OPENERS = ("max_connections", "max_qos", "maximum_qos")


def _opener_value(name: str, val: str) -> str:
    """The value mosquitto compares, as a string _OPENERS can hold: atoi for
    the int directives (no digits = 0, C atoi), the raw token otherwise."""
    if name not in _INT_OPENERS:
        return val
    v = _atoi(val)
    v = 0 if v is None else v
    if not -(1 << 31) <= v < (1 << 31):         # atoi undefined: never guessed —
        return val                              # the raw token opens (review r1 I2)
    if name == "max_connections" and v < 0:     # :1652 clamps every negative
        v = -1
    return str(v)


def _per_listener_settings(lines: List[Tuple[List[str], bool]]) -> bool:
    return any(tok[:1] == ["per_listener_settings"] and tok[1:2] in (["true"], ["1"])
               for tok, _ in lines)


class _DefaultListener(NamedTuple):
    opener: Optional[str]       # the first line that opens it (None = not opened)
    hosts: Tuple[str, ...]      # every bind_address value; () = every interface
    ports: Tuple[int, ...]      # every legacy port value; () = 1883
    unsure: Optional[str]       # a security opener when per_listener is unknown
    torn: bool                  # a torn port / bind_address / opener line
    torn_port: bool = False     # a torn or REFUSED `port` line: the only line that
    #                             leaves the default port unmeasured (r7 read)
    port_refused: Optional[str] = None   # first REFUSED or undefined `port` line


def _default_listener(lines: List[Tuple[List[str], bool]],
                      per_listener: Optional[bool]) -> _DefaultListener:
    """THE one reading of mosquitto's DEFAULT listener in one file (same kind
    three times: r2 ``port``, r3 ``bind_address``, r4 per_listener_settings —
    so it follows the source's own list, _OPENERS). ``per_listener`` None =
    not knowable from this file (installed_listener): a security opener
    before the first listener is then UNKNOWN."""
    opener = unsure = refused = None
    hosts: List[str] = []
    ports: List[int] = []
    torn, scoped, torn_port = False, True, False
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
                torn_port = torn_port or name == "port"
                continue
            why = _port_refusal(tok) if name == "port" else None
            if why:
                torn_port = True        # port unmeasured either way
                refused = refused or " ".join(tok)
                if why == PORT_UNDEFINED:   # may open SOME port (Fable r2 F2)
                    opener = opener or " ".join(tok)
                continue                # refused: opens nothing
            opener = opener or " ".join(tok)
            v = _atoi(val) if name == "port" else None
            if v is not None:
                ports.append(v)
            elif name == "bind_address" and val:
                # conf__parse_string (:2386): the WHOLE rest of the line, so
                # `bind_address 127.0.0.1 # lo` is that one host (r13 N3)
                hosts.append(" ".join(tok[1:]))
            continue
        if not scoped or (name not in _OPENERS and name not in _SECURITY_OPENERS):
            continue
        keep = _OPENERS.get(name, _SECURITY_OPENERS.get(name))
        if t:
            torn = True
        elif name in _SECURITY_OPENERS and not per_listener:
            if per_listener is None and (keep is None or val not in keep):
                unsure = unsure or name
        elif keep is None or _opener_value(name, val) not in keep:
            opener = opener or " ".join(tok)
    return _DefaultListener(opener, tuple(hosts), tuple(ports), unsure, torn, torn_port,
                            refused)


def _port_hits(path: Path, lines: List[Tuple[List[str], bool]], port: int
               ) -> List[Tuple[str, str]]:
    """``listener <port> …`` lines in one file. A torn listener / port /
    bind_address line, or a port _port_refusal refuses, is UNKNOWN (an
    UNREADABLE hit), never clear and never a measured clash. The DEFAULT
    listener (``port``, ``bind_address``, _OPENERS) spans files:
    sibling_listeners reads it once over all of them. ``lines`` = the
    file's _conf_lines, parsed ONCE as it was read (r6 F1)."""
    hits = []
    for tok, torn in lines:
        if not tok or tok[0] not in ("listener", "port", "bind_address"):
            continue
        line = " ".join(tok)
        if torn:
            hits.append((str(path), f"{UNREADABLE}torn line: {line})"))
            continue
        if tok[0] == "bind_address":
            continue
        why = _port_refusal(tok)            # a refused config: fatal, UNKNOWN
        if why:
            hits.append((str(path), f"{UNREADABLE}{why}: {line})"))
        elif _atoi(tok[1]) == port and tok[0] == "listener":
            hits.append((str(path), line))
    return hits


def _include_targets(text: str) -> List[str]:
    """``include_dir`` targets — the rest of the line (a path may hold spaces,
    r2 N-3). A ``#`` is a comment only at the line start (conf.c:752, READ
    r13 N3): a mid-line ``#`` stays in the path — a path mosquitto then tries
    to open, so the scan keeps UNKNOWN rather than model that open. Only a trailing CR is
    trimmed — str.strip() ate NBSP/FF/… and scanned a different directory
    (Fable r3 F2); sibling_listeners reports a path with ``#`` or edge/odd
    whitespace UNKNOWN rather than guess. RAW strings: the caller measures
    the length before building a Path (r7 F1)."""
    out = []
    for raw in text.split("\n"):
        if raw.lstrip(" \t").startswith("#"):
            continue
        m = re.match(r"[ \t]*include_dir[ \t]+(.*?)\r?$", raw, re.S)
        if m and m.group(1):
            out.append(m.group(1))
    return out


#: the kernel's PATH_MAX, NUL included: a longer include_dir path is
#: ENAMETOOLONG to mosquitto's opendir — refused by length, before any work
#: on it (r7 F1: one 3.7 MiB target cost 0.50-0.72 s uncharged)
_PATH_MAX = 4096


def _scan_dir(d: Path, skip: Optional[str] = None,
              budget: Optional[_ScanBudget] = None
              ) -> Tuple[List[Tuple[str, str]], List[Tuple[Path, List[Tuple[List[str], bool]]]]]:
    """(read-failure hits, [(path, _conf_lines)]) for every *.conf mosquitto loads
    from d. Once ``budget`` is spent the rest are COUNTED in one hit, never
    opened (r13 N2); every entry LISTED costs 1, every one probed
    _ENTRY_COST (r2 F4: 99,990 empty files read clear in 3.65 s)."""
    found = []
    try:
        if budget is not None:              # BEFORE the walk: opening d is itself
            budget.take(_LIST_COST)         # work, and the deadline must see it (r5 F1)
        with os.scandir(d) as it:
            for e in it:
                if budget is not None:
                    budget.take(_LIST_COST)
                if e.name.endswith(".conf") and e.name != ".conf":   # a bare ".conf"
                    found.append(e)         # is not loaded (mosquitto 2.0.21, r4 nit)
    except FileNotFoundError:
        return [], []                       # install creates it: nothing there
    except _BudgetSpent:
        return [(str(d), f"{UNREADABLE}not listed to the end: {_budget_why()})")], []
    except (OSError, ValueError) as e:
        return [(str(d), f"{UNREADABLE}{type(e).__name__})")], []
    hits: List[Tuple[str, str]] = []
    texts: List[Tuple[Path, List[Tuple[List[str], bool]]]] = []
    entries = sorted((e for e in found if e.name != skip),   # skip = ours
                     key=lambda e: e.name)
    for i, e in enumerate(entries):
        try:
            if budget is not None:
                if budget.spent:
                    raise _BudgetSpent()
                budget.take(_ENTRY_COST)
        except _BudgetSpent:
            hits.append((str(d), f"{UNREADABLE}{len(entries) - i} more file(s) "
                                 f"not opened: {_budget_why()})"))
            break
        p = Path(d) / e.name
        kind, why, _ = _probe(p)
        if kind != "file":                  # dangling / loop / dir / fifo / 000:
            hits.append((str(p), f"{UNREADABLE}{why})"))   # mosquitto still tries it
            continue
        text, err = _read_conf(p, budget)
        if text is None:
            hits += err
        else:                               # parsed HERE, inside the charged loop:
            texts.append((p, _conf_lines(text)))   # the next charge sees it (r6 F1)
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
    hits, parsed, unread = _loaded_files(conf_dir or _default_conf_dir(), _ScanBudget())
    per_listener = any(_per_listener_settings(ls) for _, ls in parsed)   # global (r4 I-1)
    opener, hosts, ports, torn_at, port_torn = None, set(), set(), None, False
    refused = None
    for p, ls in parsed:                    # ONE default listener over all files
        dl = _default_listener(ls, per_listener)
        opener = opener or (dl.opener and (str(p), dl.opener))
        hosts.update(dl.hosts)
        ports.update(dl.ports)
        torn_at = torn_at or (str(p) if dl.torn else None)
        port_torn = port_torn or dl.torn_port
        refused = refused or (dl.port_refused and (str(p), dl.port_refused))
    for p, ls in parsed:
        hits += _port_hits(p, ls, port)
    # mosquitto parses include_dir files INLINE (:1326-1349), so which `port`
    # is parsed last is not the scan order: EVERY port named is a candidate —
    # the safe side (Fable r5 I-2); none named = 1883 (:464-467)
    cand = ports or {1883}
    # PARTIAL: a file went unread, or a `port` line was read but torn (r7 F2:
    # `port 1884<TAB>x` is 1884 to mosquitto, unknown to us). ONLY a port line:
    # a torn opener / bind_address cannot move the port (non-author read of r7)
    partial = unread or port_torn
    if opener and port in cand and refused and not ports:   # MEASURED, not unread (r1)
        why = _port_refusal(refused[1].split(" "))
        said = (why if why == PORT_UNDEFINED else f"mosquitto refuses ({why})")
        hits.append((opener[0], f"{UNREADABLE}its port is UNKNOWN: {said} — "   # reason
                                f"{refused[0]}: '{refused[1]}'; {opener[1]} opens "   # first
                                "mosquitto's default listener)"))                     # (R3-2)
    elif opener and port in cand and partial and not ports:
        hits.append((opener[0], f"{UNREADABLE}{opener[1]} opens mosquitto's default "
                                f"listener — on port {port} unless a file the scan "
                                "could not read sets 'port')"))   # r6 F2: ASSUMED
    elif opener and port in cand:
        which = f"port {port}" if len(cand) == 1 and not partial else \
            f"port {port} if it is the last 'port' mosquitto parses"
        hits.append((opener[0], f"{opener[1]} (opens mosquitto's default listener, "
                                f"{which}, {', '.join(sorted(hosts)) or 'every interface'}"
                                f"{' as far as read' if unread or torn_at else ''})"))   # r7 F3:
    # the HOSTS caveat: a torn bind_address (or any torn line) may hold one
    elif torn_at and port in cand:
        hits.append((torn_at, f"{UNREADABLE}torn default-listener line)"))
    # deduped RAW in _kept (r3 N-4: include_dir of main's own dir); never
    # again after _shown — rows that RENDER alike are distinct lines, and
    # merging them made "and N more" undercount (r4 N1)
    return [(_shown(a), _shown(b)) for a, b in _kept(hits)]


def _loaded_files(conf_dir: Path, budget: _ScanBudget
                  ) -> Tuple[List[Tuple[str, str]],
                             List[Tuple[Path, List[Tuple[List[str], bool]]]], bool]:
    """THE one walk of what mosquitto loads, our own conf.d file left out:
    (read-failure hits, [(path, _conf_lines)], unread). ``unread`` = a file it
    may load was not read, so a verdict over the rest is PARTIAL.
    sibling_listeners and broker_openings both judge this one reading."""
    main = conf_dir.parent / "mosquitto.conf"
    hits: List[Tuple[str, str]] = []
    text: Optional[str] = None
    kind, why, _ = _probe(main)             # ``budget``: ONE time bound (r13 N2)
    if kind == "file":                      # ONE read of main for both parses
        text, hits = _read_conf(main, budget)
    elif kind != "missing":                 # a FIFO would block the screen (r5 nit)
        hits = [(str(main), f"{UNREADABLE}{why})")]
    # a file mosquitto LOADS that the scan did not read: the default listener
    # is then judged over a PARTIAL set — an assumed port is never a clash (r6 F2)
    unread = kind != "missing" and text is None
    main_lines = _conf_lines(text) if text is not None else None   # parsed as read (r6 F1)
    dirs = [conf_dir]
    conf_id = _probe(conf_dir)[2]
    seen_ids = {conf_id} - {None}           # same dir, other spelling: identity
    # only main's include_dir loads files (conf.c:1326-1349): a readable main
    # that never names conf.d means nothing there loads — ours included — so
    # its `port` lines must not move the default listener (Fable r9 F1). No
    # readable main (absent / unreadable): conf.d is scanned, the safe side.
    included = text is None
    times, undecided = 0, False             # conf.d inclusions; a target not judged
    dir_set = {conf_dir}                    # membership in O(1) (r2 F2: quadratic)
    for raw in (_include_targets(text) if text is not None else []):
        try:                                # every target, a duplicate too (r2 F2)
            budget.take(_TARGET_COST)
        except _BudgetSpent:
            hits.append((str(main), f"{UNREADABLE}include_dir targets not all "
                                    f"judged: {_budget_why()})"))
            undecided = True
            break
        # chars <= bytes (surrogateescape keeps 1 byte per raw byte): a long
        # str is long in bytes without encoding it (r7 F1)
        if len(raw) >= _PATH_MAX or len(os.fsencode(raw)) >= _PATH_MAX:
            hits.append((f"{main}: include_dir {raw}",   # _shown clips: count stays true
                         f"{UNREADABLE}path longer than PATH_MAX ({_PATH_MAX} bytes) — "
                         "mosquitto cannot open it)"))
            undecided = True
            continue
        d = Path(raw)
        ds = str(d)
        if "#" in ds:                    # comment or path? not measured (r2 N-d)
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
        if d in dir_set:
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
        dir_set.add(d)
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
    unread = unread or undecided            # a target not judged may load files
    parsed = [(main, main_lines)] if main_lines is not None else []
    for d in dirs:
        h, t = _scan_dir(d, MESHFORGE_CONF_PATH.name if d == conf_dir else None,
                         budget)
        unread = unread or bool(h)          # every _scan_dir hit is a read failure
        hits += h
        parsed += t
    return hits, parsed, unread


def _kept(hits: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Raw hits → at most _MAX_KEPT_HITS // 2 per class, deduped RAW (C-speed
    hashing, before any formatting), MeshAnchor's file first; the rest are
    COUNTED in one row of their class, so port_claim's state never shifts."""
    uniq = list(dict.fromkeys(hits))
    if len(uniq) <= _MAX_KEPT_HITS:
        return uniq
    uniq.sort(key=lambda h: os.path.basename(h[0]) != MESHANCHOR_CONF_NAME)   # stable
    half = _MAX_KEPT_HITS // 2
    kept: List[Tuple[str, str]] = []
    n = {False: 0, True: 0}
    more = {False: 0, True: 0}
    for h in uniq:
        u = h[1].startswith(UNREADABLE)
        if n[u] < half:
            kept.append(h)
            n[u] += 1
        else:
            more[u] += 1
    if more[False]:
        kept.append(_more_row(more[False], False))
    if more[True]:
        kept.append(_more_row(more[True], True))
    return kept


#: the path of a row that COUNTS hits instead of naming one — written by
#: _more_row, read by _more_count: one pair, one constant (hfm #4/#5)
_MORE_PATH = "…"
_MORE_RE = re.compile(r"(?:" + re.escape(UNREADABLE) + r")?and ([0-9]+) more")


def _more_row(n: int, unreadable: bool) -> Tuple[str, str]:
    text = f"and {n} more"
    return (_MORE_PATH, f"{UNREADABLE}{text})" if unreadable else text)


def _more_count(h: Tuple[str, str]) -> int:
    """How many hits a row stands for: n for a _more_row, else 1."""
    m = _MORE_RE.match(h[1]) if h[0] == _MORE_PATH else None
    return int(m.group(1)) if m else 1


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

#: the refusal's way out when that file holds the port. The ONE definition whose
#: text differs between the twins (parity_check RENAMED_TWINS)
MESHANCHOR_CONF_ADVICE = (
    "01-meshanchor.conf is MeshAnchor's broker and may be in use: "
    "point this profile at it rather than removing it. "
    "Give this profile another port, or remove that listener first.")

#: most hits a screen names — 150k sibling lines made a 15 MB refusal (r5 N-1)
_MAX_HITS = 12


def _cap(hits: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """The first _MAX_HITS, then one line counting the rest — in the same
    class (a read-failure list stays UNREADABLE), so the state never shifts."""
    if len(hits) <= _MAX_HITS:
        return hits
    hits = sorted(hits, key=lambda h: Path(h[0]).name != MESHANCHOR_CONF_NAME)   # stable
    # a _kept row already stands for many: the count stays TRUE (r3 fold)
    more = sum(_more_count(h) for h in hits[_MAX_HITS:])
    return hits[:_MAX_HITS] + [_more_row(more, hits[0][1].startswith(UNREADABLE))]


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
        return text + MESHANCHOR_CONF_ADVICE
    return text + ("Give this profile another port, or remove that listener "
                   "first.")


class Opening(NamedTuple):
    """One line that lets clients in: a TCP listener, or a file saying
    ``allow_anonymous true`` (``port`` None)."""
    path: str
    line: str
    port: Optional[int]
    lan: bool               # not loopback only; for allow_anonymous: a listener
    #                         it may apply to is not, or one could not be read
    ours: bool              # in the file Install writes


class Openings(NamedTuple):
    rows: Tuple[Opening, ...]   # LAN first, then allow_anonymous; at most _MAX_HITS
    more: int                   # rows left out
    unknown: Optional[str]      # why the list may be short (None = all read)


def broker_openings(conf_dir: Optional[Path] = None) -> Openings:
    """Every listener and every ``allow_anonymous true`` in the files mosquitto
    loads, ours included — on ANY port; port_claim judges one port.

    MEASURED 2026-12-25 (mosquitto 2.x, scratch broker): ours says
    ``allow_anonymous false``, a later conf.d file says true -> a client with no
    password gets in. This LISTS lines; which file wins (load order,
    per_listener_settings) is not modelled — utils.broker_exposure asks the
    running broker instead."""
    conf_dir = conf_dir or _default_conf_dir()
    budget = _ScanBudget()
    hits, parsed, _ = _loaded_files(conf_dir, budget)
    ours = conf_dir / MESHFORGE_CONF_PATH.name
    kind, why, _ = _probe(ours)
    if kind == "file":
        text, err = _read_conf(ours, budget)
        hits += err if text is None else []
        parsed += [(ours, _conf_lines(text))] if text is not None else []
    elif kind != "missing":
        hits.append((str(ours), f"{UNREADABLE}{why})"))
    rows: List[Opening] = []
    unsure = list(hits)
    per_listener = any(_per_listener_settings(ls) for _, ls in parsed)
    opener, hosts, ports = None, set(), set()
    anon: List[Tuple[Path, str, Optional[bool]]] = []   # (file, line, its listener's reach)
    for p, ls in parsed:
        here: Optional[bool] = None             # None = still the default listener
        for tok, torn in ls:
            if not tok or tok[0] not in ("listener", "port", "bind_address",
                                         "allow_anonymous"):
                continue
            line = " ".join(tok)
            why = None if tok[0] in ("bind_address", "allow_anonymous") else _port_refusal(tok)
            if torn or why:
                unsure.append((str(p), f"{UNREADABLE}{why or 'torn line'}: {line})"))
            elif tok[0] == "allow_anonymous":
                if tok[1:2] in (["true"], ["1"]):       # conf__parse_bool
                    anon.append((p, line, here))
            elif tok[0] == "listener":
                here = bool(_atoi(tok[1])) and (    # 0 = a unix socket: no TCP
                    len(tok) < 3 or not _bound_loopback(tok[2]))
                if _atoi(tok[1]):
                    rows.append(Opening(str(p), line, _atoi(tok[1]), here, p == ours))
        dl = _default_listener(ls, per_listener)
        opener = opener or (dl.opener and (p, dl.opener))
        hosts.update(dl.hosts)
        ports.update(dl.ports)
        if dl.torn:
            unsure.append((str(p), f"{UNREADABLE}torn default-listener line)"))
    lan = bool(opener) and (not hosts or not all(_bound_loopback(h) for h in hosts))
    if opener:                                  # ONE default listener, all files
        rows += [Opening(str(opener[0]), f"{opener[1]} (opens mosquitto's default "
                         f"listener, port {n})", n, lan, opener[0] == ours)
                 for n in sorted(ports or {1883})]
    # without per_listener_settings one allow_anonymous covers every listener;
    # with it, only the listener it stands under in its own file
    any_lan = bool(unsure) or any(r.lan for r in rows)
    # (mixed true/false: the last one parsed wins, and which is last is not
    # modelled — so the wide reading, measured open on 2.0.21, r3 I-1)
    alone = per_listener and not any(
        tok[:1] == ["per_listener_settings"] and tok[1:2] not in (["true"], ["1"])
        for _, ls in parsed for tok, _ in ls)
    rows += [Opening(str(p), line, None,
                     bool(unsure) or (lan if at is None else at) if alone else any_lan,
                     p == ours) for p, line, at in anon]
    rows = sorted(dict.fromkeys(rows), key=lambda r: (not r.lan, r.port is not None))
    shown = tuple(r._replace(path=_shown(r.path), line=_shown(r.line))
                  for r in rows[:_MAX_HITS])
    return Openings(shown, len(rows) - len(shown),
                    _shown(f"{unsure[0][0]}: {unsure[0][1][len(UNREADABLE):-1]}")
                    if unsure else None)
