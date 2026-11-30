"""BIC-2 step 2, Fable r1 folds (2026-11-29, NOT CLEAN on 7bd1c95d).

I1 an encryption-off channel's envelope carries PLAINTEXT Data in the
   ``encrypted`` field (CryptoEngine::encryptPacket is a no-op at key length
   0; Router::perhapsEncode still sets encrypted_tag) -- the witness must read
   it, and never call it "encrypted traffic".
I2 an envelope stamped just before a collector re-read must use the table
   (a negative monotonic age is the race, not staleness).
I3 the collector's TCP drain is the registry's ONLY writer -- pinned.
Plus the r1 mutation survivors (fault layers, bcast_opens drop, AES-256,
preset names, primary role, use_preset, counters, registry exception).
"""

import base64
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from utils import dm_ack_witness, inbox_api  # noqa: E402
from utils import own_channel_keys as ock  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

pytestmark = pytest.mark.skipif(
    not crypto_available(),
    reason="meshtastic protobufs / cryptography not installed (minimal-deps)")

from tests.test_dm_ack_witness import DM_ID, ME, P5, T0, _env  # noqa: E402

SECRET = bytes(range(0x40, 0x50))
SECRET_B64 = base64.b64encode(SECRET).decode()
K256 = bytes(range(0x10, 0x30))


@pytest.fixture(autouse=True)
def _clean():
    ock._reset()
    yield
    ock._reset()


def _ch(index, role, name="", psk=b""):
    from meshtastic.protobuf import channel_pb2
    c = channel_pb2.Channel(index=index, role=role)
    c.settings.name, c.settings.psk = name, psk
    return c


def _lora(use_preset=True, preset="LONG_FAST"):
    from meshtastic.protobuf import config_pb2
    lc = config_pb2.Config.LoRaConfig(use_preset=use_preset)
    lc.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value(preset)
    return lc


def _iface(chans, lora=None, **kw):
    return SimpleNamespace(hostname="localhost", portNumber=4403, localNode=SimpleNamespace(
        channels=chans, localConfig=SimpleNamespace(lora=lora or _lora())), **kw)


def _live():
    w = dm_ack_witness.AckWitness(mono_from_now=True)
    w.started(now=T0 - 60)
    return w


def _clear_ack(channel, pid=0x6161):
    """What the firmware uplinks on an encryption-off channel: the Data bytes
    UNENCRYPTED in the ``encrypted`` field."""
    from meshtastic.protobuf import mesh_pb2, mqtt_pb2
    r = mesh_pb2.Routing()
    data = mesh_pb2.Data(portnum=5, payload=r.SerializeToString(), request_id=DM_ID)
    pkt = mesh_pb2.MeshPacket(id=pid, to=ME)
    setattr(pkt, "from", P5)
    pkt.encrypted = data.SerializeToString()
    se = mqtt_pb2.ServiceEnvelope(channel_id=channel, gateway_id="!b03da894")
    se.packet.CopyFrom(pkt)
    return se.SerializeToString()


def _line(w, now):
    return inbox_api._witness_line(w.snapshot(now=now), now, 0)["line"]


class TestI1EncryptionOffIsRead:

    def test_the_clear_ack_is_seen(self):
        ock.note_channels(_iface([_ch(0, 1, "hamnet", b"")]), mono=T0)
        w = _live()
        w.observe("t", _clear_ack("hamnet"), now=T0 + 1)
        s = w.snapshot(now=T0 + 2)
        assert [r.request_id for r in s["replies"]] == [DM_ID]
        assert "hamnet" in s["decrypted"]

    def test_garbage_on_a_clear_channel_is_unreadable_and_never_called_encrypted(self):
        ock.note_channels(_iface([_ch(0, 1, "hamnet", b"")]), mono=T0)
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x6262, request_id=DM_ID,
                            channel="hamnet", key_b64=SECRET_B64), now=T0 + 1)
        line = _line(w, T0 + 2)
        assert "seen but unreadable" in line and "hamnet" in line
        assert "encrypted traffic" not in line
        assert inbox_api.OWN_CLEAR_NOT_OPENED_WHY in line

    def test_a_licensed_radio_has_every_channel_clear(self):
        ock.note_channels(_iface([_ch(0, 1, "", b""), _ch(1, 2, "hamnet", b"")]), mono=T0)
        assert ock.keys_for("LongFast", mono=T0)[0] == ock.OWN_NO_CRYPTO
        assert ock.keys_for("hamnet", mono=T0)[0] == ock.OWN_NO_CRYPTO

    def test_one_name_clear_and_keyed_tries_both(self):
        ock.note_channels(_iface([_ch(0, 1, "dup", b""), _ch(1, 2, "dup", SECRET)]), mono=T0)
        st, keys, _ = ock.keys_for("dup", mono=T0)
        assert st == ock.OWN and {k.raw for k in keys} == {b"", SECRET}
        w = _live()
        w.observe("t", _clear_ack("dup"), now=T0 + 1)
        assert w.snapshot(now=T0 + 2)["replies"]


class TestI2RefreshRace:

    def test_an_envelope_stamped_just_before_a_reread_uses_the_table(self):
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=100.0)
        w = dm_ack_witness.AckWitness(mono_from_now=True)
        w.started(now=50.0)
        w.observe("t", _env(frm=P5, to=ME, pid=0x71, request_id=DM_ID,
                            channel="meshforge", key_b64=SECRET_B64), now=100.5)
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=160.0)
        w.observe("t", _env(frm=P5, to=ME, pid=0x72, request_id=4242,
                            channel="meshforge", key_b64=SECRET_B64), now=159.9999)
        s = w.snapshot(now=161.0)
        assert s["key_src"]["meshforge"] == ock.OWN
        assert {r.request_id for r in s["replies"]} == {DM_ID, 4242}
        assert "meshforge" not in s["failed"] and s["counts"]["key_changed"] == 0

    def test_status_is_fresh_for_a_reading_newer_than_the_question(self):
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=160.0)
        assert ock.status(mono=159.0)["state"] == "fresh"


class TestI3CollectorIsTheWriter:

    def _collector(self):
        from utils._map_collector_meshtastic import MeshtasticDataCollectorMixin as M
        return type("X", (M,), {"get_meshtasticd_host": lambda s: "localhost",
                                "get_meshtasticd_port": lambda s: 4403})()

    def test_the_drain_reads_this_radios_channels(self):
        iface = _iface([_ch(0, 1, "meshforge", SECRET)],
                       myInfo=SimpleNamespace(my_node_num=0x6201CE25))
        self._collector()._own_node_id(iface)
        assert ock.keys_for("meshforge")[0] == ock.OWN

    def test_the_drain_never_reads_another_radio(self):
        iface = _iface([_ch(0, 1, "meshforge", SECRET)],
                       myInfo=SimpleNamespace(my_node_num=0x6201CE25))
        iface.portNumber = 4404
        self._collector()._own_node_id(iface)
        assert ock.keys_for("meshforge")[0] == ock.UNREAD


class TestFaultLayersAreBothClosed:
    """r1 M17 + inbox-I2 + W12: each layer alone must refuse open text."""

    def test_registry_fault_is_a_closed_sentence_even_when_the_exception_names_a_key(self, monkeypatch):
        def boom(*a, **k):
            raise ValueError(f"bad psk {SECRET.hex()}")
        # slice 1: the one walk of the channel list (table + index both
        # derive from it) is where a read now faults
        monkeypatch.setattr(ock, "_rows", boom)
        ock.note_channels(_iface([_ch(0, 1, "x", SECRET)]), mono=T0)
        st = ock.status(mono=T0)
        assert st["fault"] in ock.FAULTS and SECRET.hex() not in repr(st)

    def test_the_line_never_prints_a_fault_outside_the_vocabulary(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x73, request_id=DM_ID,
                            channel="meshforge", key_b64=SECRET_B64), now=T0 + 1)
        snap = w.snapshot(now=T0 + 2)
        snap["own_keys"] = {"state": "never", "fault": f"ValueError('{SECRET.hex()}')"}
        out = inbox_api._witness_line(snap, T0 + 2, 0)["line"]
        assert SECRET.hex() not in out

    def test_a_registry_crash_exports_no_text(self, monkeypatch):
        def boom(**k):
            raise RuntimeError(f"key {SECRET.hex()}")
        monkeypatch.setattr(ock, "status", boom)
        assert SECRET.hex() not in repr(dm_ack_witness._own_keys_status(1.0))

    def test_a_registry_crash_in_keys_for_is_unread_never_not_held(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("x")
        monkeypatch.setattr(ock, "keys_for", boom)
        assert dm_ack_witness._own_keys_for("meshforge", 1.0)[0] == ock.UNREAD

    def test_a_good_read_clears_the_old_fault(self):
        ock.note_channels(_iface([]), mono=T0)
        assert ock.status(mono=T0)["fault"]
        ock.note_channels(_iface([_ch(0, 1, "x", SECRET)]), mono=T0 + 1)
        assert ock.status(mono=T0 + 1)["fault"] is None


class TestEvidenceAndTable:

    def test_a_key_change_drops_broadcast_proofs_too(self):
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=T0)
        w = _live()
        for i, pid in enumerate((0x81, 0x82)):
            w.observe("t", _env(frm=P5, to=0xFFFFFFFF, pid=pid, portnum=1,
                                channel="meshforge", key_b64=SECRET_B64),
                      now=T0 + 1 + 10 * i)
        assert len(w.snapshot(now=T0 + 30)["bcast_opens"]["meshforge"]) == 2
        ock.note_channels(_iface([_ch(0, 1, "meshforge", K256)]), mono=T0 + 31)
        w.observe("t", _env(frm=P5, to=0xFFFFFFFF, pid=0x83, portnum=1,
                            channel="meshforge", key_b64=SECRET_B64), now=T0 + 40)
        s = w.snapshot(now=T0 + 41)
        assert "meshforge" not in s["bcast_opens"] and s["counts"]["key_changed"] == 1

    def test_an_aes256_own_key_opens_end_to_end(self):
        ock.note_channels(_iface([_ch(0, 1, "wide", K256)]), mono=T0)
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x91, request_id=DM_ID, channel="wide",
                            key_b64=base64.b64encode(K256).decode()), now=T0 + 1)
        assert w.snapshot(now=T0 + 2)["replies"]

    @pytest.mark.parametrize("preset,name", sorted(ock.PRESET_DISPLAY.items()))
    def test_every_preset_display_name(self, preset, name):
        ock.note_channels(_iface([_ch(0, 1, "", SECRET)], lora=_lora(True, preset)), mono=T0)
        assert ock.keys_for(name, mono=T0)[0] == ock.OWN

    def test_use_preset_off_is_custom(self):
        ock.note_channels(_iface([_ch(0, 1, "", SECRET)], lora=_lora(False)), mono=T0)
        assert ock.keys_for("Custom", mono=T0)[0] == ock.OWN
        assert ock.keys_for("LongFast", mono=T0)[0] == ock.NOT_HELD

    def test_an_empty_secondary_takes_the_primarys_key_not_another_secondarys(self):
        ock.note_channels(_iface([_ch(0, 2, "other", K256), _ch(1, 1, "prim", SECRET),
                                  _ch(2, 2, "inherits", b"")]), mono=T0)
        assert [k.raw for k in ock.keys_for("inherits", mono=T0)[1]] == [SECRET]

    def test_skipped_channels_are_counted(self):
        from meshtastic.protobuf import channel_pb2
        bare = channel_pb2.Channel(index=1, role=2)          # no settings
        ock.note_channels(_iface([_ch(0, 1, "x", SECRET), bare]), mono=T0)
        assert ock.status(mono=T0)["counts"]["channels_skipped_invalid"] == 1


class TestTheLineSaysWhatWasRead:
    """The app must SHOW the feature (operator: work lands in the app):
    counts and age only, never a name beside a key."""

    def _w(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0xA1, request_id=DM_ID,
                            channel="LongFast"), now=T0 + 1)
        return w

    def test_fresh(self):
        ock.note_channels(_iface([_ch(0, 1, "", b"\x01"), _ch(1, 2, "meshforge", SECRET)]), mono=T0)
        line = _line(self._w(), T0 + 125)
        assert "this radio's channel keys: read 2 min ago (2 channel name(s))" in line

    def test_never(self):
        assert ("this radio's channel keys: not read here — only the default key is tried"
                in _line(self._w(), T0 + 2))

    def test_fault_after_a_good_read_is_said(self):
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=T0)
        ock.note_channels(_iface([]), mono=T0 + 60)
        line = _line(self._w(), T0 + 61)
        assert ("; the last re-read failed — the connection delivered no channel list"
                in line)

    def test_the_segment_carries_no_key_and_no_name(self):
        ock.note_channels(_iface([_ch(0, 1, "meshforge", SECRET)]), mono=T0)
        seg = [s for s in _line(self._w(), T0 + 2).split(" · ")
               if s.startswith("this radio's channel keys")][0]
        assert "meshforge" not in seg and SECRET.hex() not in seg
