"""This box's radio's OWN channel keys -- read from the map's EXISTING radio
connection, held in this process's memory ONLY.

BIC-2 DM step 2 (operator 2026-11-29, "go on step 2, keys in memory only"):
the ack witness tried only the default key, so a channel this radio holds
under its own key (moc1: ``meshforge``) read "unreadable" -- a statement
about the WITNESS's key list, never about the radio. This registry lets the
witness try the key the radio itself would use.

Key-material contract (the operator's condition, test-pinned):

* keys live in this module's memory only -- never logged, never written to a
  file or DB, never in a snapshot, an API body or an exception message;
* a key is held inside :class:`ChannelKey`, whose ``repr``/``str`` withhold it;
* the only readers are :func:`keys_for` (the witness's decrypt path),
  :func:`text_keys_for` (the inbox's ``/e/`` text leg, slice 1 --
  ``monitoring._mqtt_own_key_leg``) and the tests. :func:`status` exports
  COUNTS and AGE, never names-to-keys.

The one writer is the map collector's TCP drain, gated on the SAME wire fact
as the own-node id (``own_radio.interface_is_this_box_radio``: localhost,
primary port, not serial). Where the gateway owns :4403 the map defers (#17)
and this registry stays empty: the witness keeps the default key and says
that this radio's keys were not read here.

Firmware rules, from the pinned source (``meshtastic/firmware`` 54e0d8d,
``src/mesh/Channels.cpp`` ``getKey``/``getName``, ``src/DisplayFormatters.cpp``):

* MQTT ``channel_id`` = ``getGlobalId(i)`` = ``getName(i)``: the settings
  name; if empty, the modem preset's display name when ``use_preset``, else
  ``"Custom"`` (an unknown preset displays ``"Invalid"``);
* key: no settings or role DISABLED -> invalid (skipped); empty PSK ->
  SECONDARY uses the primary's key, PRIMARY has encryption off; 1-byte PSK ->
  0 = encryption off, else the default key with its last byte advanced by
  ``v - 1``; shorter than 16 -> zero-padded to 16; 17..31 -> zero-padded to 32.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

#: Same window the own-node id uses for a send (``own_radio.OWN_FRESH_S``):
#: the collector re-reads every cycle; a reading older than this is not THIS
#: radio's table any more (radio swapped, channels edited, map deferred).
from utils.own_radio import OWN_FRESH_S as KEYS_FRESH_S
from utils.own_radio import interface_is_this_box_radio

#: base64 "1PG7OiApB1nwvP+rz05pAQ==" -- the 1-byte PSK 0x01 (firmware defaultpsk)
_DEFAULT_PSK = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")

#: Channel.Role (channel.proto): DISABLED=0, PRIMARY=1, SECONDARY=2
_ROLE_DISABLED, _ROLE_PRIMARY, _ROLE_SECONDARY = 0, 1, 2

#: ``DisplayFormatters::getModemPresetDisplayName(preset, false, true)``,
#: keyed by the ModemPreset enum NAME (stable across protobuf versions).
#: Anything else displays "Invalid" in the firmware -- so it does here.
PRESET_DISPLAY = {
    "SHORT_TURBO": "ShortTurbo", "SHORT_SLOW": "ShortSlow",
    "SHORT_FAST": "ShortFast", "MEDIUM_SLOW": "MediumSlow",
    "MEDIUM_FAST": "MediumFast", "LONG_SLOW": "LongSlow",
    "LONG_FAST": "LongFast", "LONG_TURBO": "LongTurbo",
    "LONG_MODERATE": "LongMod",
}

#: :func:`keys_for` states (closed vocabulary -- hfm #7)
OWN = "own"              # this radio holds a channel by that name; try its key(s)
OWN_NO_CRYPTO = "own_no_crypto"  # ... with encryption OFF (tried as plaintext)
NOT_HELD = "not_held"    # a fresh table, and no channel by that name
UNREAD = "unread"        # no fresh table -- nothing is known about this radio
STATES = (OWN, OWN_NO_CRYPTO, NOT_HELD, UNREAD)

#: why the last read failed -- CLOSED sentences (the line's golden grammar)
FAULT_NO_TABLE = "the connection delivered no channel list"
FAULT_SHAPE = "its channel list could not be parsed"
FAULTS = (FAULT_NO_TABLE, FAULT_SHAPE)


class ChannelKey:
    """An AES key that never prints. Compare with ``==``; read ``.raw`` only
    to decrypt."""
    __slots__ = ("_raw",)

    def __init__(self, raw: bytes) -> None:
        self._raw = bytes(raw)

    @property
    def raw(self) -> bytes:
        return self._raw

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ChannelKey) and other._raw == self._raw

    def __hash__(self) -> int:
        return hash(self._raw)

    def __repr__(self) -> str:
        return f"<ChannelKey {len(self._raw) * 8}-bit, withheld>"

    __str__ = __repr__

    def __reduce__(self):            # never pickled into a file or a queue
        raise TypeError("ChannelKey is memory-only")


_LOCK = threading.Lock()
#: {"table": {name: (keys tuple, no_crypto bool)}, "mono": float,
#:  "gen": {name: int}} -- or None (never read)
_STATE: Optional[Dict[str, Any]] = None
#: per-name generation: bumps when that name's key set changes, so the
#: witness can drop evidence gathered under a different key
_GEN: Dict[str, int] = {}
#: last failed read (why), for :func:`status`; cleared by a good read
_LAST_FAULT: Optional[str] = None
#: closed vocabulary of read outcomes, counted (hfm #9)
COUNTERS = ("reads", "read_refused_not_this_box", "read_faulted",
            "channels_skipped_invalid")
_COUNTS = {k: 0 for k in COUNTERS}


def firmware_key(psk: bytes, role: int, primary_psk: Optional[bytes]) -> Optional[bytes]:
    """``Channels::getKey`` for one channel: the AES key bytes, ``b""`` for
    encryption off, or None for an invalid channel. ``primary_psk`` is the
    PRIMARY channel's raw PSK (for an empty SECONDARY)."""
    if role == _ROLE_DISABLED:
        return None
    k = bytes(psk or b"")
    if len(k) == 0:
        if role == _ROLE_SECONDARY:
            if primary_psk is None:
                return None
            return firmware_key(primary_psk, _ROLE_PRIMARY, None)
        return b""                               # PRIMARY: encryption off
    if len(k) == 1:
        if k[0] == 0:
            return b""
        return _DEFAULT_PSK[:15] + bytes([(_DEFAULT_PSK[15] + k[0] - 1) & 0xFF])
    if len(k) < 16:
        return k + bytes(16 - len(k))
    if len(k) == 16 or len(k) == 32:
        return k
    if len(k) < 32:
        return k + bytes(32 - len(k))
    return None                                  # firmware PSK is at most 32 B


def mqtt_channel_name(settings_name: str, use_preset: bool, preset_name: Optional[str]) -> str:
    """``Channels::getName``: what the radio puts in the envelope's ``channel_id``."""
    if settings_name:
        return settings_name
    if not use_preset:
        return "Custom"
    return PRESET_DISPLAY.get(preset_name or "", "Invalid")


def _preset_name(lora: Any) -> Optional[str]:
    try:
        v = int(getattr(lora, "modem_preset"))
        return lora.DESCRIPTOR.fields_by_name["modem_preset"].enum_type.values_by_number[v].name
    except Exception:
        return None


def _rows(channels: Any, lora: Any) -> Tuple[List[Tuple[str, bytes, int]], int]:
    """``([(mqtt name, firmware key, channel index)], skipped)`` -- THE one
    walk of a radio's channel list: the key table and the index map are both
    derived from it, so they can never disagree about which channels count
    (hfm #5). Raises on a shape it cannot read."""
    use_preset = bool(getattr(lora, "use_preset"))
    preset = _preset_name(lora) if use_preset else None
    chans = list(channels)
    primary_psk = None
    for ch in chans:
        if int(ch.role) == _ROLE_PRIMARY and ch.HasField("settings"):
            primary_psk = bytes(ch.settings.psk)
            break
    rows: List[Tuple[str, bytes, int]] = []
    skipped = 0
    for ch in chans:
        role = int(ch.role)
        if role == _ROLE_DISABLED:
            continue
        if not ch.HasField("settings"):
            skipped += 1
            continue
        key = firmware_key(bytes(ch.settings.psk), role, primary_psk)
        if key is None:
            skipped += 1
            continue
        name = mqtt_channel_name(str(ch.settings.name), use_preset, preset)
        rows.append((name, key, int(ch.index)))
    return rows, skipped


def build_index(rows: List[Tuple[str, bytes, int]]) -> Dict[str, Optional[int]]:
    """``{mqtt name: channel index}`` -- None where one name sits on two
    indices (the inbox then refuses to file a text there on a guess)."""
    out: Dict[str, Optional[int]] = {}
    for name, _key, idx in rows:
        out[name] = idx if name not in out or out[name] == idx else None
    return out


def build_table(channels: Any, lora: Any) -> Tuple[Dict[str, Tuple[Tuple[ChannelKey, ...], bool]], int]:
    """``({name: (keys, no_crypto)}, skipped)`` from a radio's channel list
    and its LoRa config. Raises on a shape it cannot read (the caller keeps
    the prior table and counts the fault)."""
    rows, skipped = _rows(channels, lora)
    return _table(rows), skipped


def _table(rows: List[Tuple[str, bytes, int]]) -> Dict[str, Tuple[Tuple[ChannelKey, ...], bool]]:
    table: Dict[str, Tuple[List[ChannelKey], bool]] = {}
    for name, key, _idx in rows:
        keys, nocrypto = table.get(name, ([], False))
        # r1 I1: encryption OFF is a key too -- the empty key, under which
        # the firmware's ``encrypted`` bytes ARE the Data (the decoder reads
        # a raw b"" as plaintext)
        if key == b"":
            nocrypto = True
        if ChannelKey(key) not in keys:
            keys = keys + [ChannelKey(key)]
        table[name] = (keys, nocrypto)
    return {n: (tuple(k), nc) for n, (k, nc) in table.items()}


def note_channels(interface: Any, *, mono: Optional[float] = None) -> None:
    """Read this radio's channel table off an EXISTING connection. Only for
    this box's radio (the own-id gate); anything unreadable keeps the prior
    table (it ages out) and is counted. Never raises, never logs a key."""
    global _STATE, _LAST_FAULT
    m = time.monotonic() if mono is None else mono
    if not interface_is_this_box_radio(interface):
        with _LOCK:
            _COUNTS["read_refused_not_this_box"] += 1
        return
    why = FAULT_NO_TABLE
    try:
        ln = getattr(interface, "localNode", None)
        channels = getattr(ln, "channels", None)
        lora = getattr(getattr(ln, "localConfig", None), "lora", None)
        if not channels or lora is None:
            raise ValueError
        why = FAULT_SHAPE
        rows, skipped = _rows(channels, lora)
        table, index = _table(rows), build_index(rows)
    except Exception:
        # closed sentences only: an exception's own text never leaves here
        with _LOCK:
            _COUNTS["read_faulted"] += 1
            _LAST_FAULT = why
        return
    with _LOCK:
        _COUNTS["reads"] += 1
        _COUNTS["channels_skipped_invalid"] += skipped
        old = _STATE["table"] if _STATE is not None else {}
        for name in set(old) | set(table):
            if old.get(name) != table.get(name):
                _GEN[name] = _GEN.get(name, 0) + 1
        _STATE = {"table": table, "index": index, "mono": m}
        _LAST_FAULT = None


def _fresh_table(m: float) -> Optional[Dict[str, Any]]:
    """Caller holds the lock."""
    if _STATE is None:
        return None
    # r1 I2: a NEGATIVE age is the race (an envelope stamped just before a
    # re-read on the collector thread), never staleness: monotonic time
    # cannot step back, so the reading is simply newer than the question.
    if not (m - _STATE["mono"] <= KEYS_FRESH_S):
        return None
    return _STATE["table"]


def keys_for(name: str, *, mono: Optional[float] = None) -> Tuple[str, Tuple[ChannelKey, ...], Tuple[str, int]]:
    """``(state, keys, ident)`` for one envelope channel name. ``ident``
    changes whenever what would be tried there changes (source or key), so
    evidence gathered under another key is never carried over."""
    m = time.monotonic() if mono is None else mono
    with _LOCK:
        return _lookup(name, m)


def _lookup(name: str, m: float) -> Tuple[str, Tuple[ChannelKey, ...], Tuple[str, int]]:
    """Caller holds the lock -- the one verdict both readers share."""
    table = _fresh_table(m)
    if table is None:
        return UNREAD, (), (UNREAD, 0)
    gen = _GEN.get(name, 0)
    if name not in table:
        return NOT_HELD, (), (NOT_HELD, gen)
    keys, nocrypto = table[name]
    if all(not k.raw for k in keys):
        # only the clear "key": what is tried is the plaintext reading
        return OWN_NO_CRYPTO, keys, (OWN_NO_CRYPTO, gen)
    return OWN, keys, (OWN, gen)


def text_keys_for(name: str, *, mono: Optional[float] = None) -> Tuple[str, Tuple[ChannelKey, ...], Optional[int]]:
    """``(state, keys, index)`` for the inbox's text leg (slice 1): the
    same verdict as :func:`keys_for`, read in the SAME lock as this radio's
    channel index for that name (None = not held, or one name on two
    indices -- never a guess). Two keys under one name means two indices:
    the text leg decodes with them, then refuses to FILE a text there
    ("ambiguous", Fable r5), so key ORDER cannot change what is filed
    (Fable r1 N2 -- r2 nit R1 stays open on the witness)."""
    m = time.monotonic() if mono is None else mono
    with _LOCK:
        state, keys, _ident = _lookup(name, m)
        index = _STATE["index"].get(name) if state in (OWN, OWN_NO_CRYPTO) else None
    return state, keys, index


def status(*, mono: Optional[float] = None) -> Dict[str, Any]:
    """What the witness line says about this radio's keys -- NEVER a key or
    a name-to-key pairing. ``state``: ``fresh`` / ``stale`` / ``never``."""
    m = time.monotonic() if mono is None else mono
    with _LOCK:
        counts = dict(_COUNTS)
        if _STATE is None:
            return {"state": "never", "channels": 0, "age_s": None,
                    "fault": _LAST_FAULT, "counts": counts}
        age = max(0.0, m - _STATE["mono"])     # r1 I2: newer than asked = age 0
        fresh = age <= KEYS_FRESH_S
        return {"state": "fresh" if fresh else "stale",
                "channels": len(_STATE["table"]), "age_s": age,
                "fault": _LAST_FAULT, "counts": counts}


def _reset() -> None:
    """Tests only."""
    global _STATE, _LAST_FAULT
    with _LOCK:
        _STATE = None
        _LAST_FAULT = None
        _GEN.clear()
        for k in COUNTERS:
            _COUNTS[k] = 0
