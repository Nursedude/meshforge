"""Message text out of a journal entry, before the center stores it.

The journal pull (``scripts/journal_pull.py``) copies whole journals to one
box. meshtasticd at LogLevel info writes every text it receives into its
journal, and both gateways print the first words of what they bridge, so the
copy held private messages. The text goes; ids, times, sizes, topics stay.
The box's own journal is NOT changed: its detectors read those lines.

What is known to carry text (MEASURED on moc 2026-12-23, every line of 3 days
that repeated a received text, plus our own log calls):

  * meshtasticd ``Received text msg … msg=<text>``, ``serialized json
    message: {…}``, ``JSON publish message to <topic>, N bytes: {…}``;
  * gateway lines (``_SHAPES``). ``tests/test_journal_redact.py`` scans
    MeshForge's gateway source for log and print calls that touch a variable
    NAMED like a message; MeshAnchor's lines are listed there by hand;
  * the FURTHER LINES of a text: journald stores each line of stdout as its
    own entry, with no log prefix. After a blanked line, every line of that
    stream is blanked until one that starts like a log line. Joining a stream
    in the middle (a resume) counts as inside a text.

A traceback logged right after a blanked line goes with it.

Doubt blanks: JSON that does not parse or has an unknown type, a loose line
of a message-carrying unit right after we join. NOT covered: positions,
names and telemetry (not message text); a sender who types a line that looks
exactly like a log line of that unit shows it and the rest of that text; a
text of the map's own listener cut in two by a resume; a second stream of one unit that was already
inside a text when we joined; a program with a line shape nobody listed.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from typing import List, Optional, Set, Tuple

#: streams remembered; past it the oldest is forgotten and new ones start closed
STREAMS_KEPT = 1024

#: units that print message text — a loose line of theirs at the join is
#: blanked. The map, SDR and mini services log without a prefix, so there the
#: rule would blank every line (measured 2026-12-23); the map's fallback radio
#: listener does print texts — its lines are a shape, and so are blanked
_MESSAGE_UNIT = re.compile(
    r"meshtasticd|(?:meshforge|meshanchor)(?:-gateway|-daemon)?\.service")
#: how a log line starts: meshtasticd's (its clock may read ??), or python
#: logging's with the logger name (both apps' formats, with or without ms)
_LOG_START = re.compile(
    r"\A(?:(?:TRACE|DEBUG|INFO|WARN|ERROR|CRIT|HEAP) *\| [\d?]{2}:[\d?]{2}:[\d?]{2} \d+ "
    r"|\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d{3})? "
    r"(?:\| \S+ *\| |\[\S+\] [A-Z]+: |- \S+ - [A-Z]+ - ))")
#: JSON message types that carry no text; any other type is blanked
_NO_TEXT_TYPES = frozenset((
    "position", "telemetry", "nodeinfo", "neighborinfo", "traceroute",
    "paxcounter", "remotehw", ""))
_META_INT = ("channel", "from", "hop_start", "hops_away", "id", "rssi", "snr", "timestamp", "to")
_SENDER = re.compile(r"![0-9a-f]{8}")
_TYPE = re.compile(r"[a-z_]{1,24}")

#: up to the next ": ". BOUNDED: an unbounded `.*?` tried at every start made a
#: crafted 6 KB line take 11 s (review 12-23) and would hold a box's pull. A
#: head longer than the bound is cut where it is, never kept
_TO = r"(?:[^\n]{0,300}?: |(?=[^\n]{300}))"

_JSON_LEAD = re.compile(
    r"serialized json message: |JSON publish message to [^\n]{1,300}?, \d{1,9} bytes: ")
#: each match ends where the text starts
_SHAPES = re.compile("|".join((
    # meshtasticd
    r"Received [^\"{\n]{0,160}?\bmsg=",
    r"Send message id=[^\n]{0,80}?\bmsg=",
    r"JSON publish message to ",             # a lead whose size we could not find
    r"(?i:json payload:? )",
    r"received text message (?=')",
    # the gateways, both apps
    r"Bridge \S{1,16}→" + _TO + r"(?:\d+/\d+ dest\(s\) — )?",
    r"Bridged \S{1,64} -> " + _TO,
    r"Message bridged: (?:[^\n>]{0,80}> [^\n:]{0,80}: )?",
    r"Cross-preset (?:hand-off(?:s: | noted: | confirmed: | untracked: )?|copy dropped from )"
    + _TO + r"(?:content_id already claimed [^\n]{0,120}?: )?",
    r"Sent (?:text|message)\b" + _TO,
    r"Failed to bridge " + _TO,
    r"Mesh→RNS broadcast not delivered: ",
    r"Not re-bridging " + _TO,
    r"Message content: ",
    r"Queue dispatch suppressed " + _TO,
    r"queue full and persistent spill unavailable" + _TO,
    r"Sent to Meshtastic via CLI: ",
    r"Sending to Meshtastic: [^\n]{0,200}?\bmsg=",
    r"Invalid JSON from client: ",
    r"\btext=(?=['\"])",
    r"\bclaimed command ",
    r"echo suppressed " + _TO,
    r"line not fanned out " + _TO,
    r"Already-bridged content dropped " + _TO,
    r"dropping synth-ACK shaped content " + _TO,
    r"RX: [^\n>]{1,80}> [^\n\]]{1,160}\]: ",
    r"could not be displayed; its text was: ",
    r"mesh_bridge (?:\S{1,16} (?:leg|dest)=|(?:secondary )?forward suppressed)" + _TO,
    r"Forward to \S{1,64} REFUSED(?:: DM with no destination)?" + _TO,
    r"cid-only drop " + _TO,
    r"Poll discovered channel message " + _TO,
    r"MeshCore channel rx [^\n]{0,300}?text=",
    r"MeshCore (?:channel )?TX: ",
    # anyone's command line
    r"--sendtext[= ]",
)))
#: whole lines that look like a shape above and carry no text — matched to
#: their END, so a text that starts the same way is still blanked
_NO_TEXT_LINE = re.compile(
    r"(?:Bridge \S{1,16}→MC: refusing a PRIVATE message \(DM\) — it would go out on "
    r"MeshCore channel; not sent"
    r"|Bridge \S{1,16}→MC: no valid channel \(config\.meshcore\.bridge_target_channel unset "
    r"or not 0\.\.255\); dropping rather than leaking to slot 0 \(Public\)\. Set "
    r"config\.meshcore\.bridge_target_channel to a slot to enable\."
    r"|Bridge RNS→MC DM @[^\n]{1,12} REFUSED: unverified sender \S{1,40} \(never announced, "
    r"or a bad signature\) — not sent"
    r"|Bridge Mesh→RNS \(session\): [^\n:]{1,120} -> [0-9a-f]{8} \(\d{1,6} chars\))\Z")

Field = Tuple[bytes, bytes, bool]


def split_fields(raw: bytes) -> List[Field]:
    """One whole export entry → [(name, value, binary)], in order. The caller
    (read_entries) has already checked the format."""
    out: List[Field] = []
    i, end = 0, len(raw)
    while i < end:
        nl = raw.index(b"\n", i)
        line = raw[i:nl]
        i = nl + 1
        if not line:
            continue
        name, eq, value = line.partition(b"=")
        if eq:
            out.append((name, value, False))
        else:
            n = int.from_bytes(raw[i:i + 8], "little")
            out.append((name, raw[i + 8:i + 8 + n], True))
            i += 8 + n + 1
    return out


def _join(fields: List[Field]) -> bytes:
    return b"".join(
        n + b"\n" + len(v).to_bytes(8, "little") + v + b"\n" if binary
        else n + b"=" + v + b"\n" for n, v, binary in fields) + b"\n"


def _removed(text: str) -> str:
    return f"[text removed, {len(text.encode('utf-8', 'surrogateescape'))} bytes]"


def _has_text_key(v) -> bool:
    if isinstance(v, dict):
        return "text" in v or any(_has_text_key(x) for x in v.values())
    return isinstance(v, list) and any(_has_text_key(x) for x in v)


def _json_part(body: str) -> Optional[str]:
    """What may stay of a meshtasticd JSON message; None = all of it."""
    try:
        d = json.loads(body)
        if (isinstance(d, dict) and isinstance(d.get("type"), str)
                and d["type"] in _NO_TEXT_TYPES and not _has_text_key(d)):
            return None
    except (ValueError, RecursionError):
        d = None
    if not isinstance(d, dict):
        return _removed(body)
    meta = {k: d[k] for k in _META_INT if type(d.get(k)) in (int, float)}
    for k, ok in (("sender", _SENDER), ("type", _TYPE)):
        if isinstance(d.get(k), str) and ok.fullmatch(d[k]):
            meta[k] = d[k]
    return json.dumps(meta, separators=(",", ":")) + " " + _removed(body)


def blank_line(line: str) -> Optional[str]:
    """The line without its message text, or None when it carries none."""
    j, s = _JSON_LEAD.search(line), _SHAPES.search(line)
    if j is not None and (s is None or j.start() <= s.start()):
        part = _json_part(line[j.end():])
        return None if part is None else line[:j.end()] + part
    if s is not None:
        if _NO_TEXT_LINE.match(line, s.start()):
            return None
        return line[:s.end()] + _removed(line[s.end():])
    return None


class Redactor:
    """Per connection: remembers which streams are inside a removed text."""

    def __init__(self) -> None:
        self.blanked = 0                 # entries whose text was removed
        self.forget()

    def forget(self) -> None:
        """A new stream of entries: nothing before it is known."""
        self._open: "OrderedDict[Tuple[bytes, bytes], bool]" = OrderedDict()
        self._units: Set[bytes] = set()
        self._evicted = False

    def _inside_text(self, unit: bytes, key: Tuple[bytes, bytes], prints: bool) -> bool:
        if key in self._open:
            return self._open[key]
        if not prints:
            return False
        return self._evicted or unit not in self._units

    def entry(self, raw: bytes) -> bytes:
        """The entry without message text; the SAME object when it has none."""
        fields = split_fields(raw)
        f = {n: v for n, v, _ in fields}
        unit = f.get(b"_SYSTEMD_USER_UNIT") or f.get(b"_SYSTEMD_UNIT") or b""
        key = (unit, f.get(b"_STREAM_ID") or f.get(b"_PID") or b"")
        prints = _MESSAGE_UNIT.match(unit.decode("ascii", "replace")) is not None
        inside = self._inside_text(unit, key, prints)
        out: List[Field] = []
        changed = False
        for name, value, binary in fields:
            if name in (b"MESSAGE", b"_CMDLINE"):
                text = value.decode("utf-8", "surrogateescape")
                new = blank_line(text)
                if name == b"MESSAGE":
                    if new is None and inside and not _LOG_START.match(text):
                        new = _removed(text)
                    else:
                        inside = new is not None
                if new is not None:
                    value, changed = new.encode("utf-8", "surrogateescape"), True
            out.append((name, value, binary))
        if prints or inside:             # nobody else needs remembering
            self._open[key] = inside
            self._open.move_to_end(key)
            self._units.add(unit)
        else:
            self._open.pop(key, None)
        if len(self._open) > STREAMS_KEPT:
            self._open.popitem(last=False)
            self._evicted = True
        if not changed:
            return raw
        self.blanked += 1
        # SYSLOG_RAW is the same line again, unparsed
        return _join([x for x in out if x[0] != b"SYSLOG_RAW"])
