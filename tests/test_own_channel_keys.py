"""BIC-2 DM step 2: this radio's own channel keys, memory only.

Firmware rules from the pinned source (meshtastic/firmware 54e0d8d,
Channels.cpp getKey/getName, DisplayFormatters.cpp). Channel shapes are the
real protobufs the meshtastic library hands the map's TCP drain.
"""

import base64
import os
import pickle
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from utils import own_channel_keys as ock  # noqa: E402

channel_pb2 = pytest.importorskip("meshtastic.protobuf.channel_pb2")
config_pb2 = pytest.importorskip("meshtastic.protobuf.config_pb2")

DEFAULT = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
SECRET = bytes(range(0x40, 0x50))          # a 16-byte "private" key
M0 = 10_000.0


@pytest.fixture(autouse=True)
def _clean():
    ock._reset()
    yield
    ock._reset()


def _ch(index, role, name="", psk=b"", settings=True):
    c = channel_pb2.Channel()
    c.index = index
    c.role = role
    if settings:
        c.settings.name = name
        c.settings.psk = psk
    return c


def _lora(use_preset=True, preset="LONG_FAST"):
    lc = config_pb2.Config.LoRaConfig()
    lc.use_preset = use_preset
    lc.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value(preset)
    return lc


def _iface(channels, lora=None, host="localhost", port=4403, **extra):
    ln = SimpleNamespace(channels=channels,
                         localConfig=SimpleNamespace(lora=lora if lora is not None else _lora()))
    return SimpleNamespace(localNode=ln, hostname=host, portNumber=port, **extra)


P, S, D = 1, 2, 0   # PRIMARY, SECONDARY, DISABLED


class TestFirmwareKey:

    def test_one_byte_index_advances_the_default_key(self):
        assert ock.firmware_key(b"\x01", P, None) == DEFAULT
        assert ock.firmware_key(b"\x02", P, None) == DEFAULT[:15] + bytes([DEFAULT[15] + 1])

    def test_index_zero_and_empty_primary_are_encryption_off(self):
        assert ock.firmware_key(b"\x00", P, None) == b""
        assert ock.firmware_key(b"", P, None) == b""

    def test_empty_secondary_uses_the_primarys_key(self):
        assert ock.firmware_key(b"", S, SECRET) == SECRET
        assert ock.firmware_key(b"", S, b"\x01") == DEFAULT
        assert ock.firmware_key(b"", S, b"\x00") == b""

    def test_short_keys_are_zero_padded_like_the_firmware(self):
        assert ock.firmware_key(b"\xaa" * 5, P, None) == b"\xaa" * 5 + bytes(11)
        assert ock.firmware_key(b"\xbb" * 20, P, None) == b"\xbb" * 20 + bytes(12)
        assert ock.firmware_key(b"\xcc" * 32, P, None) == b"\xcc" * 32

    def test_disabled_is_no_key(self):
        assert ock.firmware_key(SECRET, D, None) is None


class TestChannelName:

    def test_settings_name_wins(self):
        assert ock.mqtt_channel_name("meshforge", True, "LONG_FAST") == "meshforge"

    def test_unnamed_on_a_preset_is_the_preset_display_name(self):
        assert ock.mqtt_channel_name("", True, "LONG_FAST") == "LongFast"
        assert ock.mqtt_channel_name("", True, "SHORT_TURBO") == "ShortTurbo"
        assert ock.mqtt_channel_name("", True, "LONG_MODERATE") == "LongMod"

    def test_unknown_preset_is_invalid_and_no_preset_is_custom(self):
        assert ock.mqtt_channel_name("", True, "VERY_LONG_SLOW") == "Invalid"
        assert ock.mqtt_channel_name("", False, "LONG_FAST") == "Custom"


class TestNoteChannels:

    def test_reads_this_radios_table(self):
        ock.note_channels(_iface([_ch(0, P, "", b"\x01"),
                                  _ch(1, S, "meshforge", SECRET),
                                  _ch(2, D, "old", SECRET)]), mono=M0)
        st, keys, _ = ock.keys_for("meshforge", mono=M0 + 1)
        assert st == ock.OWN and [k.raw for k in keys] == [SECRET]
        st, keys, _ = ock.keys_for("LongFast", mono=M0 + 1)
        assert st == ock.OWN and [k.raw for k in keys] == [DEFAULT]
        assert ock.keys_for("old", mono=M0 + 1)[0] == ock.NOT_HELD
        assert ock.keys_for("Regional", mono=M0 + 1)[0] == ock.NOT_HELD

    def test_encryption_off_channel_says_so(self):
        ock.note_channels(_iface([_ch(0, P, "open", b"\x00")]), mono=M0)
        assert ock.keys_for("open", mono=M0)[0] == ock.OWN_NO_CRYPTO

    def test_two_channels_one_name_keep_both_keys(self):
        ock.note_channels(_iface([_ch(0, P, "dup", b"\x01"),
                                  _ch(1, S, "dup", SECRET)]), mono=M0)
        st, keys, _ = ock.keys_for("dup", mono=M0)
        assert st == ock.OWN and {k.raw for k in keys} == {DEFAULT, SECRET}

    @pytest.mark.parametrize("extra", [dict(host="10.0.0.5"), dict(port=4404),
                                       dict(devPath="/dev/ttyACM0")])
    def test_only_this_boxs_radio_is_read(self, extra):
        kw = {k: v for k, v in extra.items() if k in ("host", "port")}
        rest = {k: v for k, v in extra.items() if k not in ("host", "port")}
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)], **kw, **rest), mono=M0)
        assert ock.keys_for("meshforge", mono=M0)[0] == ock.UNREAD
        assert ock.status(mono=M0)["counts"]["read_refused_not_this_box"] == 1

    def test_a_faulted_read_keeps_the_prior_table_and_says_why(self):
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)]), mono=M0)
        bad = _iface([])
        ock.note_channels(bad, mono=M0 + 10)
        assert ock.keys_for("meshforge", mono=M0 + 11)[0] == ock.OWN
        st = ock.status(mono=M0 + 11)
        assert st["counts"]["read_faulted"] == 1 and st["fault"]

    def test_never_raises_on_garbage(self):
        ock.note_channels(SimpleNamespace(hostname="localhost", portNumber=4403,
                                          localNode=SimpleNamespace(channels=[object()],
                                                                    localConfig=SimpleNamespace(lora=_lora()))),
                          mono=M0)
        assert ock.status(mono=M0)["counts"]["read_faulted"] == 1


class TestFreshness:

    def test_a_reading_ages_out(self):
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)]), mono=M0)
        assert ock.keys_for("meshforge", mono=M0 + ock.KEYS_FRESH_S)[0] == ock.OWN
        assert ock.keys_for("meshforge", mono=M0 + ock.KEYS_FRESH_S + 1)[0] == ock.UNREAD
        assert ock.status(mono=M0 + ock.KEYS_FRESH_S + 1)["state"] == "stale"

    def test_never_read_is_unread(self):
        assert ock.keys_for("LongFast", mono=M0)[0] == ock.UNREAD
        assert ock.status(mono=M0)["state"] == "never"

    def test_ident_changes_when_the_key_changes(self):
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)]), mono=M0)
        a = ock.keys_for("meshforge", mono=M0)[2]
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)]), mono=M0 + 5)
        assert ock.keys_for("meshforge", mono=M0 + 5)[2] == a      # same key: same ident
        ock.note_channels(_iface([_ch(0, P, "meshforge", b"\x01")]), mono=M0 + 9)
        assert ock.keys_for("meshforge", mono=M0 + 9)[2] != a


class TestKeysNeverPrint:

    def test_repr_str_and_pickle_withhold_the_key(self):
        k = ock.ChannelKey(SECRET)
        for text in (repr(k), str(k), f"{k}", repr((k,))):
            assert SECRET.hex() not in text and "withheld" in text
        with pytest.raises(TypeError):
            pickle.dumps(k)

    def test_status_carries_no_key_material(self):
        ock.note_channels(_iface([_ch(0, P, "meshforge", SECRET)]), mono=M0)
        text = repr(ock.status(mono=M0))
        for form in (SECRET.hex(), base64.b64encode(SECRET).decode(), repr(SECRET)):
            assert form not in text
