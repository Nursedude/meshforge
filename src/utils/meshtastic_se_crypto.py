"""Native Meshtastic ServiceEnvelope decrypt — AES-CTR, no external dep.

The MQTT ``…/2/e/<ch>/<node>`` topic carries every MeshPacket the radio
hears, wrapped in a ``ServiceEnvelope`` protobuf with the inner payload
**channel-encrypted** (AES-CTR). This module parses the envelope and
decrypts the packet using only the ``cryptography`` library (already a
MeshForge dep) and the meshtastic protobufs — replacing the absent
``meshing_around`` ``MeshPacketProcessor`` that left ``utils.mqtt_decryptor``
non-functional on the fleet.

Its first consumer (Thread-2 step 4, mqtt_bridge mode) is **honest
Meshtastic delivery confirmation**: a gateway that TXes via HTTP toradio +
RXes via MQTT json can't see ``ROUTING_APP`` ACKs in the json stream, but
they DO ride ``/e/`` — so subscribing to ``/e/``, decrypting, and reading
``ROUTING_APP`` ``request_id`` lets the gateway confirm a wantAck DM
**without a fromradio read** (preserving the #17/#75 zero-interference
invariant). It is independently useful: any consumer can now decode the
``/e/`` traffic the fleet currently sees only as opaque node-existence pings.

Crypto reference (meshtastic CryptoEngine):
  key   : the channel PSK. A 1-byte PSK is an index into the default key —
          ``"AQ=="`` (byte 0x01) IS the default key
          ``d4f1bb3a20290759f0bcffabcf4e6901``; byte N → default key with the
          last byte set to ``(0x01 + N - 1)``. A 16/32-byte PSK is used raw.
  nonce : ``packet_id`` (uint64 LE) ‖ ``from`` (uint64 LE) = 16 bytes; the
          16-byte value is the AES-CTR initial counter.
  cipher: AES-128 (16-byte key) or AES-256 (32-byte key) in CTR mode.

PKC (curve25519) packets (``pki_encrypted``) are NOT channel-decryptable and
return None — only channel-keyed packets are recoverable here.
"""

from __future__ import annotations

import base64
import logging
import struct
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union

from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

# meshtastic protobufs (external dep, guarded for minimal-deps CI / boxes)
_mqtt_pb2, _HAS_MQTT_PB = safe_import("meshtastic.protobuf.mqtt_pb2")
_mesh_pb2, _HAS_MESH_PB = safe_import("meshtastic.protobuf.mesh_pb2")
_portnums_pb2, _HAS_PORTNUMS = safe_import("meshtastic.protobuf.portnums_pb2")

try:
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes,
    )
    _HAS_CRYPTOGRAPHY = True
except Exception:  # pragma: no cover - import guard
    _HAS_CRYPTOGRAPHY = False

# Meshtastic default channel key — base64 "1PG7OiApB1nwvP+rz05pAQ==".
# The 1-byte PSK "AQ==" (0x01) expands to exactly this.
DEFAULT_KEY = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
DEFAULT_KEY_B64 = "AQ=="

_ROUTING_PORTNUM = 5  # PortNum.ROUTING_APP


def crypto_available() -> bool:
    """Whether decryption can run (protobufs + cryptography present)."""
    return bool(_HAS_MQTT_PB and _HAS_MESH_PB and _HAS_CRYPTOGRAPHY)


def expand_psk(psk_b64: str) -> Optional[bytes]:
    """Expand a base64 channel PSK to AES key bytes.

    Returns None for an unencrypted channel (empty / 0x00 PSK) or invalid
    input. A 1-byte PSK is the default-key index; 16/32-byte PSKs are raw.
    """
    if not isinstance(psk_b64, str) or not psk_b64:
        return None
    try:
        raw = base64.b64decode(psk_b64)
    except Exception:
        return None
    if len(raw) == 0:
        return None
    if len(raw) == 1:
        v = raw[0]
        if v == 0:
            return None  # explicitly unencrypted
        # default key with the last byte advanced by (v - 1)
        return DEFAULT_KEY[:15] + bytes([(DEFAULT_KEY[15] + v - 1) & 0xFF])
    if len(raw) in (16, 32):
        return raw
    return None


def _nonce(packet_id: int, from_node: int) -> bytes:
    # packet_id (uint64 LE) ‖ from (uint64 LE) — 16 bytes, AES-CTR counter.
    return struct.pack("<QQ", packet_id & 0xFFFFFFFF, from_node & 0xFFFFFFFF)


def _aes_ctr(key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CTR(nonce))
    dec = cipher.decryptor()
    return dec.update(ciphertext) + dec.finalize()


@dataclass(frozen=True)
class DecodedPacket:
    """A decoded (decrypted-or-plaintext) MeshPacket from a ServiceEnvelope."""
    portnum: int
    payload: bytes
    request_id: int
    from_node: int
    to_node: int
    packet_id: int
    channel_id: str          # channel NAME from the envelope
    want_ack: bool = False
    #: the uplinking radio's reading, OUTSIDE the ciphertext; None when the
    #: field is 0 -- the firmware's own "unset" (MeshPacketSerializer.cpp:425
    #: writes snr/rssi to JSON only when != 0), never a reading of zero
    rx_snr: Optional[float] = None
    rx_rssi: Optional[int] = None

    @property
    def is_routing(self) -> bool:
        return self.portnum == _ROUTING_PORTNUM

    def routing_error_name(self) -> Optional[str]:
        """For a ROUTING_APP packet, the Routing.error_reason enum NAME.

        Returns "NONE" for a positive ACK (error_reason 0 / absent), the
        enum name for a NAK, or None if not ROUTING_APP / unparseable.
        """
        if self.portnum != _ROUTING_PORTNUM or not _HAS_MESH_PB:
            return None
        try:
            routing = _mesh_pb2.Routing()
            routing.ParseFromString(self.payload)
            return _mesh_pb2.Routing.Error.Name(routing.error_reason)
        except Exception:
            return None


def _rx(pkt) -> Tuple[Optional[float], Optional[int]]:
    """(rx_snr, rx_rssi) from the envelope's MeshPacket; 0 = unset = None."""
    try:
        snr = float(getattr(pkt, "rx_snr", 0) or 0)
        rssi = int(getattr(pkt, "rx_rssi", 0) or 0)
    except Exception:
        return None, None
    return (snr if snr != 0 else None), (rssi if rssi != 0 else None)


def _build(data, frm, to, pid, ch_id, want_ack, rx=(None, None)) -> Optional[DecodedPacket]:
    try:
        return DecodedPacket(
            portnum=int(data.portnum),
            payload=bytes(data.payload),
            request_id=int(getattr(data, "request_id", 0) or 0),
            from_node=int(frm),
            to_node=int(to),
            packet_id=int(pid),
            channel_id=str(ch_id),
            want_ack=bool(want_ack),
            rx_snr=rx[0],
            rx_rssi=rx[1],
        )
    except Exception:
        return None


def _plausible(data) -> bool:
    """Reject obviously-garbage decrypts (wrong key produces noise that may
    still parse as a lenient protobuf). A real packet has a known portnum in
    the assigned range and, for non-empty apps, some payload."""
    try:
        pn = int(data.portnum)
    except Exception:
        return False
    if pn <= 0 or pn > 511:
        return False
    # ROUTING_APP carries a (possibly empty) Routing payload; most others
    # have a payload. An all-zero decrypt yields portnum 0 (already rejected).
    return True


#: Why ``decode_service_envelope_why`` opened nothing -- a CLOSED vocabulary
#: (hfm #7). Only ``NO_KEY_OPENED`` means a key was TRIED on ciphertext and
#: none proved it; every other reason says nothing about the key (BIC-2 r1).
OPENED = "opened"
NO_KEY_OPENED = "no_key_opened"
WHY_NOT_TRIED = ("no_crypto", "parse", "no_packet", "no_ciphertext", "pki",
                 "build", "crypto_error", "no_usable_key")


def decode_service_envelope_why(
    payload: bytes, keys: Optional[List[Union[str, bytes]]] = None,
) -> Tuple[Optional[DecodedPacket], str]:
    """``decode_service_envelope`` plus WHY: ``(packet, OPENED)`` or
    ``(None, reason)`` with reason in ``NO_KEY_OPENED`` / ``WHY_NOT_TRIED``."""
    if not crypto_available():
        return None, "no_crypto"
    if keys is None:
        keys = [DEFAULT_KEY_B64]
    try:
        se = _mqtt_pb2.ServiceEnvelope()
        se.ParseFromString(payload)
    except Exception:
        return None, "parse"
    if not se.HasField("packet"):
        return None, "no_packet"
    pkt = se.packet
    pid = int(pkt.id)
    frm = int(getattr(pkt, "from"))
    to = int(pkt.to)
    ch_id = se.channel_id
    want_ack = bool(getattr(pkt, "want_ack", False))
    rx = _rx(pkt)

    # Cleartext channel — already decoded.
    if pkt.HasField("decoded"):
        dp = _build(pkt.decoded, frm, to, pid, ch_id, want_ack, rx)
        return (dp, OPENED) if dp is not None else (None, "build")

    if not pkt.encrypted:
        return None, "no_ciphertext"
    if getattr(pkt, "pki_encrypted", False):
        return None, "pki"  # curve25519 DM — not channel-decryptable

    nonce = _nonce(pid, frm)
    ciphertext = bytes(pkt.encrypted)
    tried = faulted = False
    for kb64 in keys:
        # raw AES bytes (``own_channel_keys``, already firmware-expanded) or
        # a base64 PSK
        key = bytes(kb64) if isinstance(kb64, (bytes, bytearray)) else expand_psk(kb64)
        if key == b"" and isinstance(kb64, (bytes, bytearray)):
            # encryption OFF on the sender's channel: the firmware's
            # encryptPacket is a no-op at key length 0 and the packet still
            # rides as ``encrypted`` (CryptoEngine.cpp, Router::perhapsEncode)
            # -- the bytes ARE the Data. Only a raw b"" (own_channel_keys)
            # asks for this; a base64 PSK never does.
            plain = ciphertext
        elif key is None or len(key) not in (16, 32):
            continue
        else:
            try:
                plain = _aes_ctr(key, nonce, ciphertext)
            except Exception:
                faulted = True       # the cipher library, not the key
                continue
        tried = True
        try:
            data = _mesh_pb2.Data()
            data.ParseFromString(plain)
        except Exception:
            continue             # noise: this key did not open it
        if _plausible(data):
            dp = _build(data, frm, to, pid, ch_id, want_ack, rx)
            return (dp, OPENED) if dp is not None else (None, "build")
    if tried:
        return None, NO_KEY_OPENED
    return None, ("crypto_error" if faulted else "no_usable_key")


def decode_service_envelope(
    payload: bytes, keys: Optional[List[str]] = None,
) -> Optional[DecodedPacket]:
    """Parse + decrypt one ServiceEnvelope MQTT payload.

    ``keys`` is a list of base64 channel PSKs to try (default: the meshtastic
    default key). Returns a :class:`DecodedPacket` on success, or None for a
    parse failure, a PKC packet, or a payload no key decrypts.
    """
    return decode_service_envelope_why(payload, keys)[0]
