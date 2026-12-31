"""The inbox's encrypted ``/e/`` text leg under THIS radio's own channel keys.

Inbox slice 1 (operator GO 2026-11-29): the local subscriber decoded only its
configured channel, under the default key, and filed every text as channel 0
with to_id "". With JSON uplink OFF on the radio (typical on the fleet) a
text on a channel the radio holds under its own key (moc1: ``meshforge``)
never reached the inbox -- and nothing said so.

Here, for an envelope on a channel the radio HOLDS (``own_channel_keys``
fresh), the text is opened with that channel's key(s), filed under the
radio's OWN channel index, with the packet's real destination. Every other
case returns :data:`NOT_MINE` and the caller keeps today's path unchanged:
no fresh registry (gateway-owned :4403, any other process) or a channel name
the radio does not hold.

Keys pass to the decoder only -- this module never logs (test-pinned); the
outcomes are a closed vocabulary the caller counts (hfm #7, #9).
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

#: Outcomes (closed). NOT_MINE = the caller's existing path owns it.
NOT_MINE = "not_mine"
TEXT = "text"                      # opened; fields carry the text to file
NOT_OPENED = "not_opened"          # held channel, its key(s) proved nothing
INDEX_AMBIGUOUS = "index_ambiguous"  # one name on two indices: not filed
#: opened, but not a text: another port, empty/oversized, not strict UTF-8,
#: control bytes -- and the rare wrong-key chance open (~9.4e-5 of random
#: ciphertext lands on SOME portnum, Fable r1 N4), which is why a text must
#: pass every check above before it is filed
NOT_TEXT = "not_text"
BAD_IDS = "bad_ids"                # from/to 0, or from broadcast: not a node
LEG_ERROR = "leg_error"            # this leg faulted (r1 I1): counted, then
#                                    the caller's existing path runs
OUTCOMES = (NOT_MINE, TEXT, NOT_OPENED, INDEX_AMBIGUOUS, NOT_TEXT, BAD_IDS, LEG_ERROR)

#: the stats key the caller bumps per outcome (NOT_MINE is not counted here;
#: test-pinned to cover every other outcome -- hfm #7)
STAT = {TEXT: "own_key_texts", NOT_OPENED: "own_key_not_opened",
        INDEX_AMBIGUOUS: "own_key_index_ambiguous", NOT_TEXT: "own_key_not_text",
        BAD_IDS: "own_key_bad_ids", LEG_ERROR: "own_key_leg_errors"}

#: THE one map from the decoder's closed WHY (``meshtastic_se_crypto``
#: ``NO_KEY_OPENED`` / ``WHY_NOT_TRIED``) to an outcome -- total, and
#: test-pinned to the decoder's vocabulary, so a reason added there fails a
#: test here (Fable r2 I1: every None read as "wrong key"). Only
#: NO_KEY_OPENED is a statement about the key; a fault is a LEG_ERROR.
WHY_OUTCOME = {
    "no_key_opened": NOT_OPENED,   # the held key(s) tried, none proved it
    "no_ciphertext": NOT_TEXT,     # an envelope with nothing to open
    "pki": NOT_MINE,               # curve25519 DM: no channel key opens it (slice 2)
    "parse": NOT_MINE,             # unparseable / no packet: the witness counts it
    "no_packet": NOT_MINE,
    "no_crypto": LEG_ERROR,        # this box cannot decrypt -- not the key's fault
    "crypto_error": LEG_ERROR,
    "build": LEG_ERROR,
    "no_usable_key": LEG_ERROR,    # the registry handed over no usable key
}

_TEXT_PORTNUM = 1                 # portnums.proto TEXT_MESSAGE_APP
_MAX_TEXT_BYTES = 2048
_BROADCAST = 0xFFFFFFFF
#: C0 controls a typed text never carries (tab, LF, CR are ordinary; BEL
#: 0x07 is Meshtastic's alert bell -- ExternalNotification rings on it, the
#: apps append it, the JSON leg files it: r7 N1)
_CONTROL = frozenset(range(0x20)) - {0x07, 0x09, 0x0A, 0x0D}

#: NO JSON cover (operator 11-29, after Fable r8/r9/r10 each lost a text a
#: different way -- foreign gateway, JSON-shaped "73", the radio's queued
#: drain): this leg never withholds an opened text on the belief that the
#: JSON uplink carries it. Its JSON twin, when one exists, is folded at READ
#: time (``inbox_api._fold_duplicates`` step c: sender + packet id + text).
#: A visible double is the cost; a lost text never is.


def _channel_of(payload: bytes) -> Optional[str]:
    try:
        from meshtastic.protobuf import mqtt_pb2
        se = mqtt_pb2.ServiceEnvelope()
        se.ParseFromString(payload)
        return str(se.channel_id)[:32]
    except Exception:
        return None


def heard_someone(payload: bytes) -> bool:
    """True when a radio reports a packet that ANOTHER node sent: that radio hears
    its mesh. gateway_id == from is no proof: a radio reporting its own packet, or
    our gateway's injected message (``gateway.mqtt_downlink_inject``)."""
    try:
        from meshtastic.protobuf import mqtt_pb2
        se = mqtt_pb2.ServiceEnvelope()
        se.ParseFromString(payload)
        sender = int(getattr(se.packet, "from"))
        return sender != 0 and str(se.gateway_id).lower() not in ("", f"!{sender:08x}")
    except Exception:
        return False


def open_text(payload: bytes, *, mono: Optional[float] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
    """``(outcome, fields)``; fields only for :data:`TEXT`:
    ``{text, from_node, to_node, packet_id, channel_index, rx_snr, rx_rssi}``
    (rx_* None = unset). Never raises:
    a fault anywhere here is :data:`LEG_ERROR` (counted), never NOT_MINE --
    a broken leg must not read as "not this radio's channel" (r1 I1)."""
    try:
        return _open_text(payload, mono)
    except Exception:
        return LEG_ERROR, None


def _open_text(payload: bytes, mono: Optional[float]) -> Tuple[str, Optional[Dict[str, Any]]]:
    from utils import own_channel_keys as ock
    from utils import meshtastic_se_crypto as se
    name = _channel_of(payload)
    if not name:
        return NOT_MINE, None           # unparseable: the witness counts it
    state, keys, index = ock.text_keys_for(name, mono=mono)
    if state not in (ock.OWN, ock.OWN_NO_CRYPTO):
        return NOT_MINE, None
    # decode FIRST, judge the index LAST: "a text not shown" must be a TEXT
    # (Fable r5 -- refusing before decoding counted telemetry as texts)
    pkt, why = se.decode_service_envelope_why(payload, [k.raw for k in keys])
    if pkt is None:
        # a reason outside the table is a fault, never "wrong key"
        return WHY_OUTCOME.get(why, LEG_ERROR), None
    if pkt.portnum != _TEXT_PORTNUM or not pkt.payload \
            or len(pkt.payload) > _MAX_TEXT_BYTES:
        return NOT_TEXT, None
    try:
        text = pkt.payload.decode("utf-8")      # strict: noise is not a text
    except UnicodeDecodeError:
        return NOT_TEXT, None
    if any(b in _CONTROL for b in pkt.payload):  # r1 N6
        return NOT_TEXT, None
    if not pkt.from_node or pkt.from_node == _BROADCAST or not pkt.to_node:  # r1 N5
        return BAD_IDS, None
    if index is None:
        # a real text this radio holds under a name on two slots: which slot
        # it belongs to is not knowable from the envelope -- not filed on a
        # guess (counted; no cover -- the JSON leg may still file it)
        return INDEX_AMBIGUOUS, None
    return TEXT, {"text": text, "from_node": pkt.from_node, "to_node": pkt.to_node,
                  "packet_id": pkt.packet_id, "channel_index": index,
                  # the uplinking radio's reading (r12: survives the hand-off fold)
                  "rx_snr": pkt.rx_snr, "rx_rssi": pkt.rx_rssi}
