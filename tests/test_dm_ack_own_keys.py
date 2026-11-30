"""BIC-2 DM step 2: the ack witness tries THIS radio's own channel keys.

Before: only the default key was tried, so moc1's ``meshforge`` channel
(its own key) read "unreadable" -- a claim about the witness, not the radio
(operator 2026-11-29). Now a name the radio holds is tried with the radio's
key (and ONLY that), any other name with the default key, and the line says
which.
"""

import base64
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from utils import own_channel_keys as ock  # noqa: E402
from utils.dm_ack_witness import AckWitness  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

pytestmark = pytest.mark.skipif(
    not crypto_available(),
    reason="meshtastic protobufs / cryptography not installed (minimal-deps)")

from tests.test_dm_ack_witness import ME, P5, DM_ID, T0, _env  # noqa: E402

SECRET = bytes(range(0x40, 0x50))
SECRET_B64 = base64.b64encode(SECRET).decode()


@pytest.fixture(autouse=True)
def _clean():
    ock._reset()
    yield
    ock._reset()


def _radio(*named, mono):
    """This box's radio holds PRIMARY LongFast (default) + the named SECRET channels."""
    from meshtastic.protobuf import channel_pb2, config_pb2
    chans = []
    c = channel_pb2.Channel(index=0, role=1)
    c.settings.psk = b"\x01"
    chans.append(c)
    for i, name in enumerate(named, start=1):
        c = channel_pb2.Channel(index=i, role=2)
        c.settings.name, c.settings.psk = name, SECRET
        chans.append(c)
    lora = config_pb2.Config.LoRaConfig(use_preset=True)
    ock.note_channels(SimpleNamespace(
        hostname="localhost", portNumber=4403,
        localNode=SimpleNamespace(channels=chans, localConfig=SimpleNamespace(lora=lora))),
        mono=mono)


def _live():
    w = AckWitness(mono_from_now=True)
    w.started(now=T0 - 60)
    return w


def _ack_on(channel, key_b64, pid=0x5151):
    return _env(frm=P5, to=ME, pid=pid, request_id=DM_ID, channel=channel,
                key_b64=key_b64)


def _obs(w, payload, t, channel="meshforge"):
    w.observe(f"msh/2/e/{channel}/!6201ce25", payload, now=t)


class TestOwnKeyIsTried:

    def test_an_ack_under_this_radios_own_key_is_seen(self):
        _radio("meshforge", mono=T0)
        w = _live()
        _obs(w, _ack_on("meshforge", SECRET_B64), T0 + 1)
        s = w.snapshot(now=T0 + 2)
        assert [r.request_id for r in s["replies"]] == [DM_ID]
        assert "meshforge" in s["decrypted"]
        assert s["key_src"]["meshforge"] == ock.OWN

    def test_a_held_name_is_never_tried_with_the_default_key(self):
        _radio("meshforge", mono=T0)
        w = _live()
        _obs(w, _ack_on("meshforge", "AQ=="), T0 + 1)
        s = w.snapshot(now=T0 + 2)
        assert s["replies"] == [] and "meshforge" in s["failed"]
        assert s["key_src"]["meshforge"] == ock.OWN

    def test_a_name_the_radio_does_not_hold_keeps_the_default_key(self):
        _radio("meshforge", mono=T0)
        w = _live()
        _obs(w, _ack_on("Other", "AQ=="), T0 + 1, channel="Other")
        s = w.snapshot(now=T0 + 2)
        assert [r.request_id for r in s["replies"]] == [DM_ID]
        assert s["key_src"]["Other"] == ock.NOT_HELD

    def test_unread_radio_keeps_the_default_key_and_says_unread(self):
        w = _live()
        _obs(w, _ack_on("meshforge", SECRET_B64), T0 + 1)
        s = w.snapshot(now=T0 + 2)
        assert s["replies"] == [] and "meshforge" in s["failed"]
        assert s["key_src"]["meshforge"] == ock.UNREAD

    def test_broadcasts_are_key_tested_with_the_own_key_too(self):
        _radio("meshforge", mono=T0)
        w = _live()
        for i, pid in enumerate((0x71, 0x72)):
            _obs(w, _env(frm=P5, to=0xFFFFFFFF, pid=pid, portnum=1,
                         channel="meshforge", key_b64=SECRET_B64),
                 T0 + 1 + i * 10)
        s = w.snapshot(now=T0 + 30)
        assert len(s["bcast_opens"]["meshforge"]) == 2
        assert "meshforge" not in s["failed"]

    def test_encryption_off_channel_is_tried_as_plaintext(self):
        """r1 I1: the firmware sends an encryption-off channel's Data bytes
        UNENCRYPTED in ``encrypted``; the witness reads them so. A packet
        that does not read as plaintext there is a tried-and-failed (the
        cause says encryption off), never "encrypted traffic"."""
        from meshtastic.protobuf import channel_pb2, config_pb2
        c = channel_pb2.Channel(index=0, role=1)
        c.settings.name, c.settings.psk = "open", b"\x00"
        ock.note_channels(SimpleNamespace(
            hostname="localhost", portNumber=4403,
            localNode=SimpleNamespace(channels=[c], localConfig=SimpleNamespace(
                lora=config_pb2.Config.LoRaConfig(use_preset=True)))), mono=T0)
        w = _live()
        _obs(w, _ack_on("open", SECRET_B64), T0 + 1, channel="open")
        s = w.snapshot(now=T0 + 2)
        assert "open" in s["failed"] and s["replies"] == []
        assert s["key_src"]["open"] == ock.OWN_NO_CRYPTO


class TestEvidenceFollowsTheKey:

    def test_evidence_under_another_key_is_dropped_when_the_key_changes(self):
        w = _live()
        _obs(w, _ack_on("meshforge", SECRET_B64), T0 + 1)      # unread: default fails
        assert "meshforge" in w.snapshot(now=T0 + 2)["failed"]
        _radio("meshforge", mono=T0 + 3)                          # now the own key is known
        _obs(w, _ack_on("meshforge", SECRET_B64, pid=0x5152), T0 + 4)
        s = w.snapshot(now=T0 + 5)
        assert "meshforge" not in s["failed"]                     # old key's failure gone
        assert "meshforge" in s["decrypted"]

    def test_a_reading_that_ages_out_falls_back_and_resets(self):
        _radio("meshforge", mono=T0)
        w = _live()
        _obs(w, _ack_on("meshforge", SECRET_B64), T0 + 1)
        assert "meshforge" in w.snapshot(now=T0 + 2)["decrypted"]
        late = T0 + ock.KEYS_FRESH_S + 10
        _obs(w, _ack_on("meshforge", SECRET_B64, pid=0x5153), late)
        s = w.snapshot(now=late + 1)
        assert s["key_src"]["meshforge"] == ock.UNREAD
        assert "meshforge" not in s["decrypted"]                  # never vouched by the old key


class TestNoKeyMaterialLeaves:

    def test_snapshot_carries_no_key(self):
        _radio("meshforge", mono=T0)
        w = _live()
        _obs(w, _ack_on("meshforge", SECRET_B64), T0 + 1)
        text = repr(w.snapshot(now=T0 + 2))
        for form in (SECRET.hex(), SECRET_B64, repr(SECRET), "ChannelKey"):
            assert form not in text
