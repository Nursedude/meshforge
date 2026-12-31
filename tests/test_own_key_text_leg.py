"""Inbox slice 1 (operator GO 2026-11-29): the local subscriber's encrypted
``/e/`` text leg opens channel texts with THIS radio's own channel keys --
on every channel the radio holds, JSON uplink on or off.

Before: only the configured channel (LongFast) reached the text leg, under
the default key only, filed as channel index 0 with to_id "" (a DM). A text
on moc1's ``meshforge`` channel (own key) never reached the inbox with JSON
off -- the inbox was blind there and said nothing.

Contract pinned here:
* a channel the radio holds -> opened with ITS key(s), filed under the
  radio's OWN channel index, with the packet's real destination;
* a name the registry cannot place on ONE index is not filed (counted);
* no fresh registry (gateway-owned :4403, other processes) -> today's path,
  unchanged;
* the JSON leg, while measurably live, still covers it (no second copy);
* keys never reach a log line (the mqtt_decryptor init trap included).
"""
import base64
import logging
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from monitoring.mqtt_subscriber import create_local_subscriber  # noqa: E402
from utils import own_channel_keys as ock  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

pytestmark = pytest.mark.skipif(not crypto_available(),
                                reason="meshtastic protobufs / cryptography not installed")

SECRET = bytes(range(0xA0, 0xB0))
SECRET_B64 = base64.b64encode(SECRET).decode()
WRONG_B64 = base64.b64encode(bytes(range(0x10, 0x20))).decode()
ME = 0x6201CE25
P5 = 0xB03DA894
BCAST = 0xFFFFFFFF


def _forms():
    return [SECRET.hex(), SECRET.hex().upper(), SECRET_B64,
            base64.urlsafe_b64encode(SECRET).decode(), repr(SECRET)]


def _load(channels_spec):
    """[(index, role, name, psk)] -> the real registry, as the map's drain does."""
    from meshtastic.protobuf import channel_pb2, config_pb2
    chans = []
    for idx, role, name, psk in channels_spec:
        c = channel_pb2.Channel(index=idx, role=role)
        c.settings.name, c.settings.psk = name, psk
        chans.append(c)
    ock.note_channels(SimpleNamespace(
        hostname="localhost", portNumber=4403,
        localNode=SimpleNamespace(channels=chans, localConfig=SimpleNamespace(
            lora=config_pb2.Config.LoRaConfig(use_preset=True)))))


MOC1 = [(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET)]


@pytest.fixture(autouse=True)
def _clean_registry():
    ock._reset()
    yield
    ock._reset()


def _text_env(*, text=b"hello mesh", channel="meshforge", key_b64=SECRET_B64,
              frm=P5, to=BCAST, pid=0x7001):
    from tests.test_dm_ack_witness import _env
    return _env(frm=frm, to=to, pid=pid, portnum=1, raw_payload=text,
                channel=channel, key_b64=key_b64)


def _feed(sub, payload, channel="meshforge"):
    got = []
    sub.register_message_callback(got.append)
    msg = SimpleNamespace(topic=f"msh/2/e/{channel}/!6201ce25", payload=payload)
    sub._on_message(None, None, msg)
    return got


def _local():
    return create_local_subscriber(ack_witness=True)


class TestOwnKeyChannelText:

    def test_own_key_channel_text_reaches_the_inbox_on_its_own_index(self):
        _load(MOC1)
        sub = _local()
        got = _feed(sub, _text_env())
        assert [(m.text, m.channel, m.from_id, m.to_id) for m in got] == \
            [("hello mesh", 1, "!b03da894", "!ffffffff")]
        assert sub.get_stats().get("own_key_texts") == 1

    def test_a_direct_text_keeps_its_destination(self):
        _load(MOC1)
        got = _feed(_local(), _text_env(to=ME))
        assert [m.to_id for m in got] == ["!6201ce25"]

    def test_the_primary_opens_with_its_own_key_once_not_twice(self):
        # LongFast (preset name, PSK 0x01) is held -> the own-key leg handles
        # it; the old default-key path must not emit a second copy
        _load(MOC1)
        sub = _local()
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = {"text": "hello mesh", "sender": P5,
                                           "packet_id": 0x7001}
        with patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            got = _feed(sub, _text_env(channel="LongFast", key_b64="AQ=="),
                        channel="LongFast")
        assert [(m.text, m.channel) for m in got] == [("hello mesh", 0)]
        old.decrypt_packet.assert_not_called()

    def test_a_wrong_key_files_nothing_and_says_so(self):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(key_b64=WRONG_B64)) == []
        assert sub.get_stats().get("own_key_not_opened") == 1

    def test_a_name_on_two_indices_is_not_filed_on_a_guess(self):
        _load([(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET),
               (2, 2, "meshforge", SECRET)])
        sub = _local()
        assert _feed(sub, _text_env()) == []
        assert sub.get_stats().get("own_key_index_ambiguous") == 1

    def test_non_text_ports_file_nothing(self):
        _load(MOC1)
        from tests.test_dm_ack_witness import _env
        env = _env(frm=P5, to=BCAST, pid=0x7002, portnum=3, raw_payload=b"\x08\x01",
                   channel="meshforge", key_b64=SECRET_B64)
        assert _feed(_local(), env) == []

    def test_undecodable_text_bytes_file_nothing(self):
        _load(MOC1)
        assert _feed(_local(), _text_env(text=b"\xff\xfe\x80")) == []


class TestTodaysPathWhereKeysAreNotRead:

    def test_no_registry_keeps_other_channels_witness_only(self):
        sub = _local()
        assert _feed(sub, _text_env()) == []
        assert sub.get_stats().get("witness_only_envelopes") == 1
        assert "own_key_texts" not in sub.get_stats()

    def test_no_registry_keeps_the_default_key_leg_on_the_configured_channel(self):
        sub = _local()
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = {"text": "hi", "sender": P5, "packet_id": 9}
        with patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            got = _feed(sub, b"\x00envelope", channel="LongFast")
        assert [m.text for m in got] == ["hi"]

    def test_a_channel_the_radio_does_not_hold_stays_witness_only(self):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(channel="Elsewhere"), channel="Elsewhere") == []
        assert sub.get_stats().get("witness_only_envelopes") == 1


class TestNoJsonCover:
    """Operator 11-29 (after Fable r8/r9/r10 each lost a text a different
    way): a live JSON leg -- own gateway's or anyone's -- never withholds an
    opened text. The read fold joins the twin (TestR10TheAcceptedDuplicateIsFolded)."""

    def test_own_gateway_json_live_never_withholds(self):
        _load(MOC1)
        sub = _local()
        _own_json(sub)
        assert [m.text for m in _feed(sub, _text_env())] == ["hello mesh"]
        st = sub.get_stats()
        assert st.get("own_key_texts") == 1
        assert not [k for k in st if k.endswith("json_covered")]


class TestKeysNeverReachALog:

    def test_the_own_key_leg_logs_no_key(self, caplog):
        _load(MOC1)
        caplog.set_level(logging.DEBUG)
        sub = _local()
        _feed(sub, _text_env())
        _feed(sub, _text_env(key_b64=WRONG_B64, pid=0x7003))
        for form in _forms():
            assert form not in caplog.text

    def test_mqtt_decryptor_init_never_logs_its_key(self, caplog):
        from utils import mqtt_decryptor as md
        caplog.set_level(logging.DEBUG)
        proc = MagicMock()
        proc.return_value.set_channel_key.side_effect = RuntimeError(f"bad key {SECRET_B64}")
        with patch.object(md, "_HAS_CRYPTO", True), \
                patch.object(md, "_MeshPacketProcessor", proc):
            b = md.MQTTDecryptorBridge(default_key=SECRET_B64)
            assert b.is_available
            b.set_key(SECRET_B64)
            b.decrypt_packet(b"x", channel_key=SECRET_B64)
        assert SECRET_B64 not in caplog.text

    def test_the_guard_fails_on_a_planted_key_log(self, caplog):
        """A guard that never failed is not evidence."""
        caplog.set_level(logging.DEBUG)
        logging.getLogger("monitoring._mqtt_own_key_leg").debug("key=%s", SECRET_B64)
        with pytest.raises(AssertionError):
            for form in _forms():
                assert form not in caplog.text


class TestConsumerPathToTheInbox:
    """The END, not the function: an own-key envelope -> the real subscriber
    -> the map listener's real store call -> SQLite -> ``read_inbox``: one
    channel-1 BROADCAST thread, not a DM, not channel 0."""

    def test_an_own_key_text_lands_in_the_inbox_as_a_channel_1_message(self, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        from utils import inbox_api
        from utils.message_listener import MessageListener, MODE_MQTT
        monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: tmp_path / "messages.db")
        monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
        _load(MOC1)
        sub = _local()
        listener = MessageListener(mode=MODE_MQTT, store_messages=True)
        sub.register_message_callback(listener._on_mqtt_message)
        _feed(sub, _text_env(text=b"aloha from the meshforge channel"))
        out = inbox_api.read_inbox()
        assert out["state"] == "ok", out
        rows = [(t.get("kind"), t.get("channel"), m["text"] if "text" in m else m.get("content"))
                for t in out["threads"] for m in t["messages"]]
        assert rows == [("channel", 1, "aloha from the meshforge channel")], out["threads"]


class TestR1Folds:
    """Fable r1 (by running): I1 + N1/N5/N6/N7 + P4."""

    def test_i1_a_fault_in_the_leg_is_counted_never_silent(self):
        _load(MOC1)
        sub = _local()
        with patch("monitoring._mqtt_own_key_leg.open_text", side_effect=RuntimeError("x")):
            _feed(sub, _text_env())
        assert sub.get_stats().get("own_key_leg_errors") == 1

    def test_i1_a_registry_fault_is_counted_never_not_mine(self):
        _load(MOC1)
        sub = _local()
        with patch.object(ock, "text_keys_for", side_effect=RuntimeError("x")):
            _feed(sub, _text_env())
        assert sub.get_stats().get("own_key_leg_errors") == 1

    def test_n1_a_subscriber_without_the_witness_never_runs_the_leg(self):
        _load(MOC1)
        sub = create_local_subscriber()            # not the map's inbox listener
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = None
        with patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            assert _feed(sub, _text_env(channel="LongFast", key_b64="AQ=="),
                         channel="LongFast") == []
        assert not [k for k in sub.get_stats() if k.startswith("own_key_")]
        old.decrypt_packet.assert_called_once()

    def test_n1_an_oversized_payload_is_not_a_text(self):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(text=b"a" * 2049)) == []
        assert sub.get_stats().get("own_key_not_text") == 1

    @pytest.mark.parametrize("frm,to", [(0, BCAST), (P5, 0), (BCAST, BCAST)])
    def test_n5_impossible_node_ids_are_not_filed(self, frm, to):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(frm=frm, to=to)) == []
        assert sub.get_stats().get("own_key_bad_ids") == 1
        assert "own_key_texts" not in sub.get_stats()

    @pytest.mark.parametrize("raw", [b"\x00\x01\x02", b"hi\x00there", b"a\x1bb"])
    def test_n6_control_bytes_are_not_a_text(self, raw):
        _load(MOC1)
        assert _feed(_local(), _text_env(text=raw)) == []

    def test_n6_ordinary_whitespace_is_still_a_text(self):
        _load(MOC1)
        assert [m.text for m in _feed(_local(), _text_env(text=b"line one\nline\ttwo"))] \
            == ["line one\nline\ttwo"]

    def test_n7_every_outcome_but_not_mine_has_a_counter(self):
        from monitoring import _mqtt_own_key_leg as leg
        assert set(leg.STAT) == set(leg.OUTCOMES) - {leg.NOT_MINE}

    def test_p4_the_listener_never_journals_message_text(self, caplog):
        from utils.message_listener import MessageListener, MODE_MQTT
        from monitoring._mqtt_types import MQTTMessage
        caplog.set_level(logging.DEBUG)
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._on_mqtt_message(MQTTMessage(message_id="1", from_id="!b03da894",
                                              to_id="!ffffffff", text="private words here",
                                              channel=1))
        assert "private words" not in caplog.text


class TestR2Folds:
    """Fable r2 (by running): I1 the decoder's closed WHY maps through ONE
    total table (same defect kind as r1 I1 -> the seam, not a patch); I2 the
    port gate and the fallback are pinned; N1 the counters have a reader."""

    def test_i1_every_decoder_reason_has_exactly_one_outcome(self):
        from monitoring import _mqtt_own_key_leg as leg
        from utils import meshtastic_se_crypto as se
        assert set(leg.WHY_OUTCOME) == set(se.WHY_NOT_TRIED) | {se.NO_KEY_OPENED}
        assert set(leg.WHY_OUTCOME.values()) <= set(leg.OUTCOMES)
        assert leg.WHY_OUTCOME[se.NO_KEY_OPENED] == leg.NOT_OPENED
        for fault in ("no_crypto", "crypto_error", "build", "no_usable_key"):
            assert leg.WHY_OUTCOME[fault] == leg.LEG_ERROR, fault

    def test_i1_a_cipher_fault_is_a_leg_error_and_falls_back(self):
        _load(MOC1)
        sub = _local()
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = {"text": "hello mesh", "sender": P5, "packet_id": 0x7001}
        with patch("utils.meshtastic_se_crypto._aes_ctr", side_effect=RuntimeError("x")), \
                patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            got = _feed(sub, _text_env(channel="LongFast", key_b64="AQ=="), channel="LongFast")
        st = sub.get_stats()
        assert st.get("own_key_leg_errors") == 1 and "own_key_not_opened" not in st
        assert [m.text for m in got] == ["hello mesh"]      # the old path ran
        old.decrypt_packet.assert_called_once()

    def test_i1_no_crypto_is_a_leg_error_not_a_wrong_key(self):
        _load(MOC1)
        sub = _local()
        with patch("utils.meshtastic_se_crypto.crypto_available", return_value=False):
            _feed(sub, _text_env())
        st = sub.get_stats()
        assert st.get("own_key_leg_errors") == 1 and "own_key_not_opened" not in st

    def test_i1_an_unknown_reason_is_a_leg_error(self):
        _load(MOC1)
        sub = _local()
        with patch("utils.meshtastic_se_crypto.decode_service_envelope_why",
                   return_value=(None, "a_reason_added_later")):
            _feed(sub, _text_env())
        assert sub.get_stats().get("own_key_leg_errors") == 1

    def test_i2_a_printable_non_text_port_is_counted_not_filed(self):
        _load(MOC1)
        from tests.test_dm_ack_witness import _env
        sub = _local()
        env = _env(frm=P5, to=BCAST, pid=0x7004, portnum=3, raw_payload=b"printable",
                   channel="meshforge", key_b64=SECRET_B64)
        assert _feed(sub, env) == []
        assert sub.get_stats().get("own_key_not_text") == 1

    def test_i2_a_leg_fault_falls_back_to_the_old_path(self):
        _load(MOC1)
        sub = _local()
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = {"text": "hi", "sender": P5, "packet_id": 9}
        with patch("monitoring._mqtt_own_key_leg.open_text", side_effect=RuntimeError("x")), \
                patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            got = _feed(sub, _text_env(channel="LongFast", key_b64="AQ=="), channel="LongFast")
        assert [m.text for m in got] == ["hi"]

    @pytest.mark.parametrize("env_kw", [dict(key_b64=WRONG_B64), dict(text=b"\x00\x01")])
    def test_i2_a_held_channels_refusal_stays_off_the_default_key_path(self, env_kw):
        _load(MOC1)
        sub = _local()
        old = MagicMock(is_available=True)
        old.decrypt_packet.return_value = {"text": "misfiled", "sender": P5, "packet_id": 9}
        kw = dict(channel="LongFast", key_b64="AQ==")
        kw.update(env_kw)
        with patch("utils.mqtt_decryptor.get_decryptor", return_value=old):
            assert _feed(sub, _text_env(**kw), channel="LongFast") == []
        old.decrypt_packet.assert_not_called()

    def test_n2_a_filing_fault_never_counts_as_filed(self):
        _load(MOC1)
        sub = _local()
        with patch.object(sub, "_ensure_node", side_effect=RuntimeError("x")):
            _feed(sub, _text_env())
        st = sub.get_stats()
        assert "own_key_texts" not in st and st.get("own_key_leg_errors") == 1

    def test_n3_a_callback_fault_is_counted(self):
        _load(MOC1)
        sub = _local()
        sub.register_message_callback(MagicMock(side_effect=RuntimeError("x")))
        _feed(sub, _text_env())
        assert sub.get_stats().get("own_key_callback_errors") == 1

    def test_n3_a_failed_processor_init_logs_no_key(self, caplog):
        from utils import mqtt_decryptor as md
        caplog.set_level(logging.DEBUG)
        proc = MagicMock(side_effect=RuntimeError(f"bad key {SECRET_B64}"))
        with patch.object(md, "_HAS_CRYPTO", True), patch.object(md, "_MeshPacketProcessor", proc):
            assert not md.MQTTDecryptorBridge(default_key=SECRET_B64).is_available
        assert SECRET_B64 not in caplog.text

    def test_n1_the_inbox_receive_line_carries_the_leg_counters(self):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        _load(MOC1)
        sub = _local()
        _feed(sub, _text_env())
        _feed(sub, _text_env(key_b64=WRONG_B64, pid=0x7005))
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener):
            rx = inbox_api._rx_coverage()
        assert rx["own_key"] == {"own_key_texts": 1, "own_key_not_opened": 1}

    def test_n1_no_subscriber_says_unknown_not_zero(self):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        with patch.object(ml, "_listener", listener):
            assert inbox_api._rx_coverage()["own_key"] is None


class TestR3Folds:
    """Fable r3 (by running): the line said "0 text(s) filed" while the leg
    was OFF (keys unread/stale) -- absence read as health. The surface now
    carries the registry's own state; plus the surviving mutants pinned."""

    def _rx(self, sub):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener):
            return inbox_api._rx_coverage()

    def test_unread_keys_are_said_never_zero_filed(self):
        sub = _local()
        _feed(sub, _text_env())
        rx = self._rx(sub)
        assert rx["own_key_keys"] == "never"

    def test_stale_keys_are_said(self):
        _load(MOC1)
        sub = _local()
        _feed(sub, _text_env())
        later = __import__("time").monotonic() + ock.KEYS_FRESH_S + 5
        with patch("utils.own_channel_keys.time.monotonic", return_value=later):
            rx = self._rx(sub)
        assert rx["own_key_keys"] == "stale" and rx["own_key"] == {"own_key_texts": 1}

    def test_fresh_keys_are_said(self):
        _load(MOC1)
        assert self._rx(_local())["own_key_keys"] == "fresh"

    def test_a_registry_fault_is_unknown_not_fresh(self):
        with patch.object(ock, "status", side_effect=RuntimeError("x")):
            assert self._rx(_local())["own_key_keys"] == "unknown"

    def test_m17_an_encryption_off_held_channel_files_its_text(self):
        _load([(0, 1, "", b"\x01"), (1, 2, "open", b"\x00")])
        from meshtastic.protobuf import mesh_pb2, mqtt_pb2
        data = mesh_pb2.Data(portnum=1, payload=b"clear text")
        se = mqtt_pb2.ServiceEnvelope(channel_id="open", gateway_id="!6201ce25")
        se.packet.id, se.packet.to = 0x7010, BCAST
        setattr(se.packet, "from", P5)
        se.packet.encrypted = data.SerializeToString()   # key length 0: bytes ARE the Data
        got = _feed(_local(), se.SerializeToString(), channel="open")
        assert [(m.text, m.channel) for m in got] == [("clear text", 1)]

    def test_m28_m30_the_whole_table_is_pinned(self):
        from monitoring import _mqtt_own_key_leg as leg
        assert leg.WHY_OUTCOME == {
            "no_key_opened": leg.NOT_OPENED, "no_ciphertext": leg.NOT_TEXT,
            "pki": leg.NOT_MINE, "parse": leg.NOT_MINE, "no_packet": leg.NOT_MINE,
            "no_crypto": leg.LEG_ERROR, "crypto_error": leg.LEG_ERROR,
            "build": leg.LEG_ERROR, "no_usable_key": leg.LEG_ERROR}

    @pytest.mark.parametrize("raw", [b"\xff\xfe\x80", b"\x00\x01", b""])
    def test_m18b_refused_payloads_are_counted_as_not_text(self, raw):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(text=raw)) == []
        assert sub.get_stats().get("own_key_not_text") == 1

    def test_m34_a_filed_text_is_in_the_subscribers_messages(self):
        _load(MOC1)
        sub = _local()
        _feed(sub, _text_env())
        assert [m.text for m in sub.get_messages()] == ["hello mesh"]


class TestR4Folds:
    """Fable r4 (by running): I1 "filed" claimed a stored row it never saw --
    the listener now witnesses a store that did not save, and the line says
    "opened"; I2 the blind refusals are no longer summed with telemetry;
    N1 surviving mutants pinned."""

    def _listener_on(self, sub, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        from utils.message_listener import MessageListener, MODE_MQTT
        monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: tmp_path / "messages.db")
        monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
        listener = MessageListener(mode=MODE_MQTT, store_messages=True)
        listener._mqtt_subscriber = sub
        sub.register_message_callback(listener._on_mqtt_message)
        return listener

    def test_i1_a_store_that_raises_is_witnessed(self, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        _load(MOC1)
        sub = _local()
        listener = self._listener_on(sub, tmp_path, monkeypatch)
        monkeypatch.setattr(messaging_mod, "store_incoming", MagicMock(side_effect=RuntimeError("db locked")))
        _feed(sub, _text_env())
        assert listener.get_status().to_dict()["store_failed"] == 1

    def test_i1_a_store_that_returns_fail_is_witnessed(self, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        from commands.base import CommandResult
        _load(MOC1)
        sub = _local()
        listener = self._listener_on(sub, tmp_path, monkeypatch)
        monkeypatch.setattr(messaging_mod, "store_incoming",
                            MagicMock(return_value=CommandResult.fail("disk full")))
        _feed(sub, _text_env())
        assert listener.get_status().to_dict()["store_failed"] == 1

    def test_i1_a_saved_text_is_not_a_failure(self, tmp_path, monkeypatch):
        _load(MOC1)
        sub = _local()
        listener = self._listener_on(sub, tmp_path, monkeypatch)
        _feed(sub, _text_env())
        assert listener.get_status().to_dict()["store_failed"] == 0

    def test_i1_the_receive_line_carries_store_failed(self):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._status.store_failed = 3
        with patch.object(ml, "_listener", listener):
            assert inbox_api._rx_coverage()["store_failed"] == 3

    def test_i2_the_counters_keep_blind_refusals_apart_from_telemetry(self):
        _load([(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET), (2, 2, "meshforge", SECRET)])
        sub = _local()
        _feed(sub, _text_env())
        from tests.test_dm_ack_witness import _env
        _load(MOC1)
        _feed(sub, _env(frm=P5, to=BCAST, pid=0x7006, portnum=3, raw_payload=b"pos",
                        channel="meshforge", key_b64=SECRET_B64))
        assert sub.get_stats().get("own_key_index_ambiguous") == 1
        assert sub.get_stats().get("own_key_not_text") == 1

    def test_n1_112_the_index_is_the_channels_own_not_its_position(self):
        # a DISABLED slot at index 1: the named channel is slot 2, listed 2nd
        _load([(0, 1, "", b"\x01"), (1, 0, "", b""), (2, 2, "meshforge", SECRET)])
        from meshtastic.protobuf import channel_pb2  # noqa: F401
        got = _feed(_local(), _text_env())
        assert [m.channel for m in got] == [2]

    def test_n1_112b_a_sparse_list_keeps_real_indices(self):
        _load([(0, 1, "", b"\x01"), (3, 2, "meshforge", SECRET)])
        assert [m.channel for m in _feed(_local(), _text_env())] == [3]

    def test_n1_105_the_default_key_never_opens_a_private_channel(self):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(key_b64="AQ==")) == []
        assert sub.get_stats().get("own_key_not_opened") == 1

    def test_n1_108_the_packet_id_reaches_the_store(self, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        _load(MOC1)
        sub = _local()
        self._listener_on(sub, tmp_path, monkeypatch)
        _feed(sub, _text_env(pid=0x7007))
        rows = messaging_mod.get_messages(limit=10, network="all").data["messages"]
        assert [r.get("packet_id") for r in rows] == [0x7007]

    def test_n1_32_unreadable_stats_are_unknown_not_zero(self):
        from utils.message_listener import MessageListener, MODE_MQTT
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = MagicMock(get_stats=MagicMock(side_effect=RuntimeError("x")))
        assert listener.own_key_counts() is None


class TestTheSentence:
    """The seam (r3 + r4 were both the page's line saying something untrue,
    in JS nothing here could run): ``inbox_api.own_key_line`` builds it once."""

    def _line(self, counts, keys, **kw):
        from utils.inbox_api import own_key_line
        return own_key_line(counts, keys, **kw)

    @pytest.mark.parametrize("keys", ["never", "stale"])
    def test_off_is_said_and_carries_no_count(self, keys):
        line = self._line({"own_key_texts": 7}, keys)
        assert "OFF here" in line and "7" not in line and "opened" not in line

    @pytest.mark.parametrize("counts,keys", [(None, "fresh"), ({}, "unknown"),
                                             ({"own_key_texts": 2}, "bogus"), ("x", "fresh")])
    def test_what_it_cannot_tell_is_unknown_never_zero(self, counts, keys):
        line = self._line(counts, keys)
        assert line.endswith("unknown here.") and "0" not in line

    def test_fresh_and_quiet_says_zero_opened(self):
        assert "0 text(s) opened" in self._line({}, "fresh")

    # live 11-30 (moc4, kiai): keys fresh, listener ~2 h, ZERO envelopes on
    # the wire while moc1 counted 142 (radio MQTT uplink off -- a posture,
    # operator 11-30) -- "0 text(s) opened" read as a quiet mesh (hfm #2).
    # Fable r1 I1: gate on the WIRE count (the /e/ witness's envelopes),
    # never on this leg's counters (pre-key / stale-key / PKI / unheld
    # channels all arrive and leave them at zero).
    BLIND = ("0 text(s) opened and handed on — this listener counted 0 encrypted uplink "
             "packet(s) (check the radio's MQTT module: uplink on its channels; this box's "
             "broker address; root topic msh)")

    def test_zero_envelopes_on_the_wire_is_said(self):
        assert self.BLIND in self._line({}, "fresh", envelopes=0)

    @pytest.mark.parametrize("env", [None, 1, 142, True, False, -1, 0.0, "0"])
    def test_anything_but_a_measured_zero_adds_no_blind_clause(self, env):
        assert "counted 0 encrypted" not in self._line({}, "fresh", envelopes=env)

    def test_the_default_is_no_claim(self):
        assert "counted 0 encrypted" not in self._line({}, "fresh")

    @pytest.mark.parametrize("keys", ["never", "stale", "unknown"])
    def test_off_or_unknown_never_carries_the_clause(self, keys):
        assert "counted 0 encrypted" not in self._line({}, keys, envelopes=0)

    @pytest.mark.parametrize("key", ["own_key_texts", "own_key_not_opened",
                                     "own_key_index_ambiguous", "own_key_bad_ids",
                                     "own_key_leg_errors", "own_key_callback_errors",
                                     "own_key_not_text", "own_key_future"])
    def test_r2_n1_a_zero_wire_beside_any_counted_arrival_is_no_claim(self, key):
        assert "counted 0 encrypted" not in self._line({key: 3}, "fresh", envelopes=0)

    @pytest.mark.parametrize("snap", ["raise", {"witness": None, "counts": {}},
                                      "missing", "str", "bool", "neg"])
    def test_r2_i2_an_unreadable_witness_is_none_never_zero(self, snap):
        from utils import dm_ack_witness, inbox_api
        from utils.dm_delivery import Witness
        w = MagicMock()
        listening = Witness(since=1.0)
        if snap == "raise":
            w.snapshot.side_effect = RuntimeError("x")
        elif snap == "missing":
            w.snapshot.return_value = {"witness": listening, "counts": {}}
        elif snap in ("str", "bool", "neg"):
            v = {"str": "0", "bool": False, "neg": -1}[snap]
            w.snapshot.return_value = {"witness": listening, "counts": {"envelopes": v}}
        else:
            w.snapshot.return_value = snap
        with patch.object(dm_ack_witness, "_WITNESS", w):
            assert inbox_api._witness_envelopes() is None

    def test_r2_a_listening_witness_count_is_read_as_is(self):
        from utils import dm_ack_witness, inbox_api
        from utils.dm_delivery import Witness
        w = MagicMock()
        w.snapshot.return_value = {"witness": Witness(since=1.0), "counts": {"envelopes": 0}}
        with patch.object(dm_ack_witness, "_WITNESS", w):
            assert inbox_api._witness_envelopes() == 0

    def _rx_line(self, sub, witness):
        from utils import message_listener as ml, dm_ack_witness, inbox_api
        from utils.message_listener import MessageListener, MODE_MQTT
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener), \
                patch.object(dm_ack_witness, "_WITNESS", witness):
            return inbox_api._rx_coverage()["own_key_line"]

    def _witness(self, started=True):
        from utils.dm_ack_witness import AckWitness
        w = AckWitness()
        if started:
            w.started()
        return w

    def test_consumer_blind_listener_says_it(self):
        _load(MOC1)
        assert self.BLIND in self._rx_line(_local(), self._witness())

    def test_consumer_r1_case_a_texts_before_the_key_read_are_arrivals(self):
        # Fable r1 I1 case A: texts arrive before the keys are read -> every
        # own_key_* counter stays 0, yet packets DID arrive: no blind clause
        from utils import dm_ack_witness
        w = self._witness()
        sub = _local()
        with patch.object(dm_ack_witness, "_WITNESS", w):
            for pid in range(3):
                _feed(sub, _text_env(pid=0x7500 + pid))
        _load(MOC1)
        assert not sub.get_stats().get("own_key_texts")
        line = self._rx_line(sub, w)
        assert "counted 0 encrypted" not in line and line.startswith(
            "Encrypted uplink on this radio's channels: 0 text(s) opened")

    def test_consumer_unheld_channel_envelopes_are_arrivals(self):
        # r1 case E: a channel this radio does not hold -- NOT_MINE, uncounted
        from utils import dm_ack_witness
        _load(MOC1)
        w = self._witness()
        sub = _local()
        with patch.object(dm_ack_witness, "_WITNESS", w):
            _feed(sub, _text_env(channel="Other"), channel="Other")
        assert "counted 0 encrypted" not in self._rx_line(sub, w)

    def test_consumer_witness_not_listening_is_no_claim(self):
        _load(MOC1)
        assert "counted 0 encrypted" not in self._rx_line(_local(), self._witness(False))

    def test_routine_telemetry_is_not_a_refusal_on_the_line(self):
        line = self._line({"own_key_not_text": 50}, "fresh")
        assert "50" not in line

    def test_a_blinded_channel_is_named_on_its_own(self):
        line = self._line({"own_key_index_ambiguous": 5, "own_key_not_text": 50}, "fresh")
        assert "5 text(s) not handed on" in line and "two radio slots" in line and "50" not in line

    def test_never_says_filed_or_saved(self):
        line = self._line({"own_key_texts": 3}, "fresh")
        assert "opened" in line and "filed" not in line and "saved" not in line

    def test_faults_and_bad_ids_are_said(self):
        line = self._line({"own_key_leg_errors": 1, "own_key_callback_errors": 2,
                           "own_key_bad_ids": 4, "own_key_not_opened": 6}, "fresh")
        assert "3 FAULT(S)" in line and "4 text(s) not handed on — impossible" in line and "6 packet(s)" in line

    @pytest.mark.parametrize("bad", [-1, True, "9", 1.5])
    def test_junk_counts_read_as_zero_not_as_numbers(self, bad):
        line = self._line({"own_key_texts": bad}, "fresh")
        assert "0 text(s) opened" in line

    def test_the_rx_body_carries_the_line(self):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        _load(MOC1)
        sub = _local()
        _feed(sub, _text_env())
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener):
            rx = inbox_api._rx_coverage()
        assert rx["own_key_line"].startswith("Encrypted uplink on this radio's channels: 1 text(s) opened")

    def test_the_page_renders_the_servers_line_not_its_own(self):
        page = open(os.path.join(os.path.dirname(__file__), "..", "web", "inbox.html"),
                    encoding="utf-8").read()
        assert "rx.own_key_line" in page and "ownKeyLine" not in page
        assert "store_failed" in page


class TestR5Folds:
    """Fable r5 (by running): "N text(s) NOT SHOWN" counted every ENVELOPE on
    a duplicate-named channel (telemetry included, texts the JSON leg shows
    included) -- the leg now decodes first, so only a real text, not covered
    by JSON, is counted as not shown. Plus the store witness pinned on BOTH
    legs and the registry state pinned at the rx seam."""

    DUP = [(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET), (2, 2, "meshforge", SECRET)]

    def test_telemetry_on_a_duplicate_name_is_not_a_text_not_shown(self):
        _load(self.DUP)
        from tests.test_dm_ack_witness import _env
        sub = _local()
        for pid in range(5):
            _feed(sub, _env(frm=P5, to=BCAST, pid=0x7100 + pid, portnum=67,
                            raw_payload=b"\x08\x01", channel="meshforge", key_b64=SECRET_B64))
        st = sub.get_stats()
        assert "own_key_index_ambiguous" not in st and st.get("own_key_not_text") == 5

    def test_a_real_text_on_a_duplicate_name_is_counted_not_shown(self):
        _load(self.DUP)
        sub = _local()
        assert _feed(sub, _text_env()) == []
        assert sub.get_stats().get("own_key_index_ambiguous") == 1

    def test_live_json_never_hides_an_ambiguous_text_from_the_count(self):
        # no cover: the refusal is counted whatever the JSON leg does
        _load(self.DUP)
        sub = _local()
        _own_json(sub)
        assert _feed(sub, _text_env()) == []
        assert sub.get_stats().get("own_key_index_ambiguous") == 1

    def test_a_wrong_key_on_a_duplicate_name_is_not_opened_not_ambiguous(self):
        _load(self.DUP)
        sub = _local()
        _feed(sub, _text_env(key_b64=WRONG_B64))
        st = sub.get_stats()
        assert "own_key_index_ambiguous" not in st and st.get("own_key_not_opened") == 1

    @pytest.mark.parametrize("ret", ["raise", None, "fail"])
    def test_e2_m22_the_tcp_leg_witnesses_a_store_that_did_not_save(self, ret, monkeypatch):
        import commands.messaging as messaging_mod
        from commands.base import CommandResult
        from utils.message_listener import MessageListener
        listener = MessageListener(store_messages=True)
        mock = (MagicMock(side_effect=RuntimeError("x")) if ret == "raise"
                else MagicMock(return_value=None if ret is None else CommandResult.fail("x")))
        monkeypatch.setattr(messaging_mod, "store_incoming", mock)
        listener._store(lambda m: m.store_incoming(from_id="!b03da894", content="t"))
        assert listener.get_status().store_failed == 1

    def test_m27_a_store_error_logs_its_type_only(self, caplog):
        from utils.message_listener import MessageListener
        caplog.set_level(logging.DEBUG)
        listener = MessageListener(store_messages=True)

        def boom(m):
            raise RuntimeError("private words here")
        listener._store(boom)
        assert "private words" not in caplog.text and "RuntimeError" in caplog.text

    @pytest.mark.parametrize("state", ["never", "stale"])
    def test_i22_the_rx_seam_passes_the_registry_state_to_the_line(self, state):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = _local()
        with patch.object(ml, "_listener", listener), \
                patch.object(inbox_api, "_own_key_keys_state", return_value=state):
            rx = inbox_api._rx_coverage()
        assert "OFF here" in rx["own_key_line"]


class TestR6Folds:
    """Fable r6 (by running): "NOT SHOWN" was false when the JSON copy of an
    ambiguous text arrived AFTER its /e/ envelope (JSON not yet live) -- the
    line now says what this leg knows: not filed FROM HERE, JSON may show it.
    Plus the stale registry, cover-counting and sentence separation pinned."""

    def _line(self, counts, keys="fresh"):
        from utils.inbox_api import own_key_line
        return own_key_line(counts, keys)

    def test_an_ambiguous_text_never_claims_it_is_not_shown(self):
        line = self._line({"own_key_index_ambiguous": 1})
        assert "NOT SHOWN" not in line
        # r8: what THIS leg did, nothing about the JSON leg (r7 seam)
        # r10 I2: the cause, past tense -- no present-tense advice ("rename
        # one") that outlives the rename
        assert "1 text(s) not handed on" in line and "two radio slots" in line
        assert "JSON uplink" not in line

    def test_ambiguous_and_not_opened_are_never_summed(self):
        line = self._line({"own_key_index_ambiguous": 2, "own_key_not_opened": 3})
        assert "2 text(s) not handed on" in line and "3 packet(s)" in line and "5" not in line

    def test_an_unknown_registry_state_is_never_read_as_fresh(self):
        from utils import inbox_api
        with patch.object(ock, "status", return_value={"state": "weird"}):
            assert inbox_api._own_key_keys_state() == "unknown"

    def test_x8_stale_keys_are_never_used_to_open_texts(self):
        _load(MOC1)
        sub = _local()
        later = __import__("time").monotonic() + ock.KEYS_FRESH_S + 5
        with patch("utils.own_channel_keys.time.monotonic", return_value=later):
            assert _feed(sub, _text_env()) == []
        assert not [k for k in sub.get_stats() if k.startswith("own_key_")]

    def test_a3_json_cover_never_swallows_a_refusal(self):
        _load(MOC1)
        sub = _local()
        _own_json(sub)   # r8 P1: THIS radio's own gateway JSON
        _feed(sub, _text_env(key_b64=WRONG_B64))
        _feed(sub, _text_env(frm=0, pid=0x7201))
        st = sub.get_stats()
        assert st.get("own_key_not_opened") == 1 and st.get("own_key_bad_ids") == 1

    def test_z4_a_text_with_json_live_is_counted_opened_and_handed_on(self):
        _load(MOC1)
        sub = _local()
        _own_json(sub)
        assert len(_feed(sub, _text_env())) == 1
        assert sub.get_stats().get("own_key_texts") == 1


def _own_json(sub, *, sender="!6201ce25", note_me=True):
    """The JSON leg as THIS radio's own gateway publishes it (``sender`` =
    the uplinking gateway); ``note_me`` = the own id the map's drain read."""
    from utils import own_radio
    if note_me:
        own_radio.note_own_node(ME, source="test drain")
    sub._handle_json_message(
        f"msh/2/json/meshforge/{sender}",
        b'{"type": "telemetry", "from": 1644285477, "sender": "'
        + sender.encode() + b'", "payload": {}}')


class TestNoCoverInAnyJsonState:
    """Every JSON state that once decided the cover (r8-r10) now hands on."""

    @pytest.mark.parametrize("sender,note_me", [("!6201ce25", True), ("!b03da894", True),
                                                ("!6201ce25", False)])
    def test_any_json_state_hands_the_text_on(self, sender, note_me):
        _load(MOC1)
        sub = _local()
        _own_json(sub, sender=sender, note_me=note_me)
        assert [m.text for m in _feed(sub, _text_env())] == ["hello mesh"]

    def test_the_old_default_key_path_still_counts_any_publisher(self):
        sub = _local()
        sub._handle_json_message("msh/2/json/LongFast/!b03da894",
                                 b'{"type": "telemetry", "from": 1, "sender": "!b03da894", "payload": {}}')
        assert sub._json_leg_covers() is True
        assert sub.get_stats().get("encrypted_text_json_covered") == 1


class TestR8SentenceGrammar:
    """r4-r7 were all the line claiming what this leg cannot know. The seam:
    a CLOSED grammar -- every clause is a count this leg measured, phrased as
    what THIS leg did. No clause may speak for another leg."""

    import re as _re
    CLAUSES = [
        _re.compile(r"\d+ text\(s\) opened and handed on"),
        # live 11-30: zero arrivals of ANY outcome = blind, said as measured
        _re.compile(r"0 text\(s\) opened and handed on — this listener counted 0 "
                    r"encrypted uplink packet\(s\) \(check the radio's MQTT module: "
                    r"uplink on its channels; this box's broker address; root topic msh\)"),
        _re.compile(r"\d+ packet\(s\) its keys did not open"),
        _re.compile(r"\d+ text\(s\) not handed on — each arrived while its channel "
                    r"name was on two radio slots"),
        _re.compile(r"\d+ text\(s\) not handed on — impossible node ids"),
        _re.compile(r"\d+ FAULT\(S\) in this leg"),
    ]
    HEAD = "Encrypted uplink on this radio's channels: "
    TAIL = " (since the listener started)."
    OTHER_LEGS = ("shown", "default key", "may still", "JSON uplink", "tried")

    def _line(self, counts, keys="fresh"):
        from utils.inbox_api import own_key_line
        return own_key_line(counts, keys)

    KEYS = ("own_key_texts", "own_key_not_opened",
            "own_key_index_ambiguous", "own_key_bad_ids", "own_key_leg_errors",
            "own_key_callback_errors", "own_key_not_text")
    #: no clause states a PRESENT state -- a cumulative count outlives it
    #: (r8 I2 "arrived in the last 15 min", r10 I2 "is on two slots")
    PRESENT_TENSE = (" is ", " are ", "now", "live", "rename")

    @pytest.mark.parametrize("envelopes", [None, 0, 9])
    @pytest.mark.parametrize("mask", range(1 << 7))
    def test_every_fresh_line_is_only_measured_clauses(self, mask, envelopes):
        from utils.inbox_api import own_key_line
        counts = {k: i + 1 for i, k in enumerate(self.KEYS) if mask >> i & 1}
        line = own_key_line(counts, "fresh", envelopes=envelopes)
        assert line.startswith(self.HEAD) and line.endswith(self.TAIL)
        for clause in line[len(self.HEAD):-len(self.TAIL)].split(", "):
            assert any(c.fullmatch(clause) for c in self.CLAUSES), clause
        for other in self.OTHER_LEGS + self.PRESENT_TENSE:
            assert other not in line

    def test_r10_i2_the_ambiguous_clause_stays_true_after_a_rename(self):
        """Fable r10 S3, end to end: duplicate name, a text, the slot renamed
        and re-read, a text -- the line must still be true (past tense)."""
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        _load([(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET), (2, 2, "meshforge", SECRET)])
        sub = _local()
        _feed(sub, _text_env())
        _load([(0, 1, "", b"\x01"), (1, 2, "meshforge", SECRET), (2, 2, "renamed", SECRET)])
        assert len(_feed(sub, _text_env(pid=0x7401))) == 1
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener):
            line = inbox_api._rx_coverage()["own_key_line"]
        assert "1 text(s) opened and handed on" in line
        assert "1 text(s) not handed on — each arrived while its channel name was on two" in line
        assert "is on two" not in line and "rename" not in line

    def test_i1_bad_ids_say_what_this_leg_did(self):
        line = self._line({"own_key_bad_ids": 4})
        assert "4 text(s) not handed on — impossible node ids" in line
        assert "not shown" not in line

    @pytest.mark.parametrize("keys", ["never", "stale"])
    def test_i3_off_speaks_for_no_other_leg(self, keys):
        line = self._line({}, keys)
        assert "OFF here" in line
        for other in self.OTHER_LEGS:
            assert other not in line


class TestR8Bell:
    """N1: Meshtastic's alert bell is an ASCII BEL (0x07) inside the text
    (ExternalNotification). The JSON leg files it; this leg must agree."""

    def test_a_text_with_the_alert_bell_is_handed_on(self):
        _load(MOC1)
        sub = _local()
        got = _feed(sub, _text_env(text=b"wake up \x07"))
        assert [m.text for m in got] == ["wake up \x07"]

    @pytest.mark.parametrize("ctl", [0x00, 0x01, 0x1B, 0x1F])
    def test_other_control_bytes_still_refused(self, ctl):
        _load(MOC1)
        sub = _local()
        assert _feed(sub, _text_env(text=b"x" + bytes([ctl]))) == []


class TestR9Folds:
    """Fable r8 (by running): I1 the cover checked who sent the JSON, not who
    uplinked the ENVELOPE -- a foreign gateway's text, which this radio's
    JSON never carries, was dropped. I2 a cumulative count carried a
    present-tense reason ("arrived in the last 15 min") that goes untrue.
    N1 a fault in the cover dropped a text with no witness; N2 a junk JSON
    sender read as a FAULT of this leg; N3 a line-builder fault blanked the
    whole rx block."""

    def test_n3_a_line_fault_says_unknown_and_keeps_the_rx_block(self):
        from utils import message_listener as ml
        from utils.message_listener import MessageListener, MODE_MQTT
        from utils import inbox_api
        _load(MOC1)
        sub = _local()
        listener = MessageListener(mode=MODE_MQTT, store_messages=False)
        listener._mqtt_subscriber = sub
        with patch.object(ml, "_listener", listener), \
                patch.object(inbox_api, "own_key_line", side_effect=RuntimeError("x")):
            rx = inbox_api._rx_coverage()
        assert rx.get("state") not in (None, "unknown") and "store_failed" in rx
        assert rx["own_key_line"].endswith("unknown here.")


class TestR10JsonShapedTexts:
    """Fable r9 I1: firmware 2.7.26 ``MeshPacketSerializer.cpp:38-44`` sends a
    text ``JSON::Parse`` accepts as ``"payload": <value>`` (never ``{"text":
    ...}``), which this repo's JSON leg drops -- so "73" reaches the inbox
    ONLY through this leg. With no cover, every such text is handed on."""

    @pytest.mark.parametrize("text", [b"73", b"42", b"-1.5e3", b"true", b"TRUE", b"Null",
                                      b'"quoted"', b'{"a":1}', b"[1, 2]", b" 73 "])
    def test_a_json_shaped_text_is_handed_on_with_own_json_live(self, text):
        _load(MOC1)
        sub = _local()
        _own_json(sub)
        assert [m.text for m in _feed(sub, _text_env(text=text))] == [text.decode()]


class TestR10TheAcceptedDuplicateIsFolded:
    """With no JSON cover, both legs file a packet the JSON uplink carries as
    text; the inbox read folds the twin (``_fold_duplicates`` step c). Pinned
    END to end: a real store, ``read_inbox`` -- one row per packet, and no
    text lost in the shapes that sank the cover (r8 foreign gateway, r9
    JSON-shaped, r10 the radio's queued drain)."""

    def _json_text(self, sub, text, pid=0x7001):
        import json
        body = {"type": "text", "from": P5, "to": BCAST, "id": pid, "channel": 1,
                "sender": "!6201ce25", "payload": {"text": text}}
        sub._on_message(None, None, SimpleNamespace(
            topic="msh/2/json/meshforge/!6201ce25", payload=json.dumps(body).encode()))

    def _rows(self, tmp_path, monkeypatch, feed):
        import commands.messaging as messaging_mod
        from utils import inbox_api
        from utils.message_listener import MessageListener, MODE_MQTT
        monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: tmp_path / "messages.db")
        monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
        _load(MOC1)
        sub = _local()
        listener = MessageListener(mode=MODE_MQTT, store_messages=True)
        sub.register_message_callback(listener._on_mqtt_message)
        feed(sub)
        out = inbox_api.read_inbox()
        assert out["state"] == "ok", out
        return [m.get("text", m.get("content")) for t in out["threads"] for m in t["messages"]], sub

    def test_both_legs_filing_one_packet_show_one_row(self, tmp_path, monkeypatch):
        for envelope_first in (True, False):
            def feed(sub):
                _own_json(sub)                    # own JSON live: no cover anyway
                if envelope_first:
                    _feed(sub, _text_env())
                self._json_text(sub, "hello mesh")
                if not envelope_first:
                    _feed(sub, _text_env())
            d = tmp_path / str(envelope_first)
            d.mkdir()
            rows, sub = self._rows(d, monkeypatch, feed)
            assert sub.get_stats().get("own_key_texts") == 1
            assert rows == ["hello mesh"], envelope_first

    def test_r10_i1_the_radios_queued_drain_loses_no_text(self, tmp_path, monkeypatch):
        """Fable r10 S1: after a broker outage the radio publishes each queued
        /e/ envelope, then a JSON with ``"type": ""`` and no payload (firmware
        2.7.26 MQTT.cpp:726-759, the encrypted packet cannot be serialized).
        That JSON carries no text -- both queued texts must reach the inbox."""
        import json

        def feed(sub):
            _own_json(sub)
            for pid, text in ((0x7501, b"first queued text"), (0x7502, b"second queued text")):
                _feed(sub, _text_env(text=text, pid=pid))
                body = {"id": pid, "to": BCAST, "from": P5, "channel": 8, "type": "",
                        "sender": "!6201ce25"}
                sub._on_message(None, None, SimpleNamespace(
                    topic="msh/2/json/meshforge/!6201ce25", payload=json.dumps(body).encode()))
        rows, _ = self._rows(tmp_path, monkeypatch, feed)
        assert sorted(rows) == ["first queued text", "second queued text"]

    def test_a_json_shaped_text_reaches_the_inbox_once_with_json_live(self, tmp_path, monkeypatch):
        def feed(sub):
            _own_json(sub)
            # firmware sends "73" as "payload": 73 -- the JSON leg files nothing
            import json
            body = {"type": "text", "from": P5, "to": BCAST, "id": 0x7002, "channel": 1,
                    "sender": "!6201ce25", "payload": 73}
            sub._on_message(None, None, SimpleNamespace(
                topic="msh/2/json/meshforge/!6201ce25", payload=json.dumps(body).encode()))
            _feed(sub, _text_env(text=b"73", pid=0x7002))
        rows, _ = self._rows(tmp_path, monkeypatch, feed)
        assert rows == ["73"]


def _with_rx(env_bytes, snr=5.25, rssi=-90):
    """The gateway radio's rx_snr/rx_rssi ride OUTSIDE the ciphertext, on the
    envelope's MeshPacket (firmware MeshPacketSerializer.cpp:425 reads the same)."""
    from meshtastic.protobuf import mqtt_pb2
    se = mqtt_pb2.ServiceEnvelope()
    se.ParseFromString(env_bytes)
    se.packet.rx_snr, se.packet.rx_rssi = snr, rssi
    return se.SerializeToString()


class TestR12HandOffFold:
    """Fable r11 I1 (operator 11-30: "fold at listener hand-off"): with no
    JSON cover, a JSON-on radio handed EVERY text on twice -- stored twice,
    pushed twice; only /api/inbox folded. ONE seam in ``MessageListener``:
    the first copy of (sender, packet id, text) inside the inbox fold's own
    window (``inbox_heard.JOIN_AFTER_S``) is handed on; a twin is counted,
    never stored or pushed. Only a copy with a wire recipient absorbs a twin
    (the old default-key path's to_id "" copy never suppresses the JSON one,
    mirroring inbox fold a). RF evidence survives whichever copy is first."""

    def _json_twin(self, sub, text="hello mesh", pid=0x7001, snr=5.25, rssi=-90):
        import json
        body = {"type": "text", "from": P5, "to": BCAST, "id": pid, "channel": 1,
                "sender": "!6201ce25", "snr": snr, "rssi": rssi, "payload": {"text": text}}
        sub._on_message(None, None, SimpleNamespace(
            topic="msh/2/json/meshforge/!6201ce25", payload=json.dumps(body).encode()))

    def _wire(self, tmp_path, monkeypatch):
        import commands.messaging as messaging_mod
        from utils.message_listener import MessageListener, MODE_MQTT
        monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: tmp_path / "messages.db")
        monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
        _load(MOC1)
        sub = _local()
        listener = MessageListener(mode=MODE_MQTT, store_messages=True)
        listener._mqtt_subscriber = sub
        sub.register_message_callback(listener._on_mqtt_message)
        pushed = []
        listener.add_callback(pushed.append)
        return sub, listener, pushed

    def _stored(self):
        import commands.messaging as messaging_mod
        res = messaging_mod.get_messages(limit=50)
        return [(m.get("from_id"), m.get("content"), m.get("snr"), m.get("rssi"))
                for m in (res.data or {}).get("messages", [])]

    @pytest.mark.parametrize("envelope_first", [True, False])
    def test_one_packet_two_legs_is_stored_and_pushed_once(self, tmp_path, monkeypatch,
                                                            envelope_first):
        sub, listener, pushed = self._wire(tmp_path, monkeypatch)
        if envelope_first:
            _feed(sub, _with_rx(_text_env()))
        self._json_twin(sub)
        if not envelope_first:
            _feed(sub, _with_rx(_text_env()))
        assert self._stored() == [("!b03da894", "hello mesh", 5.25, -90)]
        assert len(pushed) == 1
        st = listener.get_status().to_dict()
        assert st["messages_received"] == 1 and st["handoff_twins"] == 1

    def test_the_envelope_carries_rx_evidence_when_it_is_first(self, tmp_path, monkeypatch):
        sub, _, pushed = self._wire(tmp_path, monkeypatch)
        _feed(sub, _with_rx(_text_env(), snr=-3.5, rssi=-112))
        assert pushed[0]["snr"] == -3.5 and pushed[0]["rssi"] == -112

    def test_zero_rx_fields_are_absent_not_zero(self, tmp_path, monkeypatch):
        # firmware writes snr/rssi only when != 0: 0 is "unset", never a reading
        sub, _, pushed = self._wire(tmp_path, monkeypatch)
        _feed(sub, _text_env())
        assert pushed[0]["snr"] is None and pushed[0]["rssi"] is None

    def test_a_recipientless_copy_never_absorbs_the_twin(self, tmp_path, monkeypatch):
        from monitoring._mqtt_types import MQTTMessage
        sub, listener, pushed = self._wire(tmp_path, monkeypatch)
        listener._on_mqtt_message(MQTTMessage(message_id=str(0x7001), from_id="!b03da894",
                                              to_id="", text="hello mesh", channel=0))
        self._json_twin(sub)
        assert len(pushed) == 2
        assert listener.get_status().to_dict()["handoff_twins"] == 0

    @pytest.mark.parametrize("change", ["text", "sender", "pid"])
    def test_a_different_packet_is_never_folded(self, tmp_path, monkeypatch, change):
        sub, listener, pushed = self._wire(tmp_path, monkeypatch)
        _feed(sub, _text_env())
        kw = {"text": "hello mesh", "pid": 0x7001}
        if change == "text":
            kw["text"] = "hello mesh!"
        elif change == "pid":
            kw["pid"] = 0x7002
        if change == "sender":
            import json
            body = {"type": "text", "from": 0x11223344, "to": BCAST, "id": 0x7001, "channel": 1,
                    "sender": "!6201ce25", "payload": {"text": "hello mesh"}}
            sub._on_message(None, None, SimpleNamespace(
                topic="msh/2/json/meshforge/!6201ce25", payload=json.dumps(body).encode()))
        else:
            self._json_twin(sub, **kw)
        assert len(pushed) == 2

    def test_a_twin_outside_the_shared_window_is_handed_on(self, tmp_path, monkeypatch):
        import time as _t
        from utils.inbox_heard import JOIN_AFTER_S
        sub, _, pushed = self._wire(tmp_path, monkeypatch)
        _feed(sub, _text_env())
        later = _t.monotonic() + JOIN_AFTER_S + 5
        assert JOIN_AFTER_S + 5 < ock.KEYS_FRESH_S
        with patch("time.monotonic", return_value=later):
            self._json_twin(sub)
        assert len(pushed) == 2

    def test_a_copy_without_a_packet_id_is_never_folded(self, tmp_path, monkeypatch):
        from monitoring._mqtt_types import MQTTMessage
        _, listener, pushed = self._wire(tmp_path, monkeypatch)
        for _ in range(2):
            listener._on_mqtt_message(MQTTMessage(message_id="not-an-id", from_id="!b03da894",
                                                  to_id="!ffffffff", text="x", channel=1))
        assert len(pushed) == 2

    def test_the_memory_is_bounded(self, tmp_path, monkeypatch):
        from monitoring._mqtt_types import MQTTMessage
        from utils import message_listener as ml
        _, listener, _ = self._wire(tmp_path, monkeypatch)
        for pid in range(1, ml.HANDOFF_SEEN_MAX + 50):
            listener._on_mqtt_message(MQTTMessage(message_id=str(pid), from_id="!b03da894",
                                                  to_id="!ffffffff", text="x", channel=1))
        assert len(listener._handoff_seen) <= ml.HANDOFF_SEEN_MAX


class TestR13RfRangeGate:
    """Fable r12 I1: rx_snr/rx_rssi ride OUTSIDE the ciphertext (forgeable
    with no key) and the own-key copy carried them ungated -- 77 dB / +12 dBm
    reached the store, inf reached /api/inbox as ``Infinity`` (not JSON). The
    gate is the JSON leg's own (``_safe_float``/``_safe_int`` with
    ``VALID_SNR_RANGE``/``VALID_RSSI_RANGE``): ONE rule, both legs."""

    @pytest.mark.parametrize("snr,rssi", [(77.0, 12), (float("inf"), -90),
                                          (float("nan"), -90), (5.0, -999)])
    def test_out_of_range_or_non_finite_rf_is_none(self, tmp_path, monkeypatch, snr, rssi):
        import json
        import math
        from monitoring._mqtt_types import VALID_SNR_RANGE, VALID_RSSI_RANGE
        _load(MOC1)
        sub = _local()
        got = _feed(sub, _with_rx(_text_env(), snr=snr, rssi=rssi))
        m = got[0]
        ok_snr = (math.isfinite(snr) and VALID_SNR_RANGE[0] <= snr <= VALID_SNR_RANGE[1])
        ok_rssi = VALID_RSSI_RANGE[0] <= rssi <= VALID_RSSI_RANGE[1]
        assert m.snr == (snr if ok_snr else None)
        assert m.rssi == (rssi if ok_rssi else None)
        json.dumps({"snr": m.snr, "rssi": m.rssi}, allow_nan=False)

    def test_in_range_rf_is_kept_exactly(self):
        _load(MOC1)
        sub = _local()
        m = _feed(sub, _with_rx(_text_env(), snr=-0.25, rssi=-120))[0]
        assert (m.snr, m.rssi) == (-0.25, -120)


@pytest.mark.parametrize("what, heard", [
    ("another node's packet", True), ("the radio's own packet", False),
    ("a message our own gateway injected", False), ("not an envelope", False)])
def test_other_channels_count_as_heard_only_when_a_radio_heard_someone(what, heard):
    """Fable R2-1, 2026-12-30: a mesh that is busy on other channels only read as
    silent, so the map said blind. Our gateway injects on these topics too (never
    counted here; on the subscriber's own channel they still are)."""
    from gateway.mqtt_downlink_inject import build_downlink_envelope
    payload = {"another node's packet": _text_env(),
               "the radio's own packet": _text_env(frm=ME),
               "a message our own gateway injected":
                   build_downlink_envelope("meshforge", SECRET * 2, P5, "from RNS")[1],
               "not an envelope": b"\xff\x00garbage"}[what]
    sub = _local()                                      # no key registry: witness only
    sub._heard_mono = time.monotonic() - 9000
    before = sub.get_stats().get("last_message_time")
    _feed(sub, payload)
    assert sub.get_stats().get("witness_only_envelopes") == 1
    assert (sub.silent_for_s() < 60) is heard
    assert sub.get_stats().get("last_message_time") == before
