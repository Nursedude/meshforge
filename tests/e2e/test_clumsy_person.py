"""A clumsy person writes from NomadNet (REPLY-1; operator 2026-12-30: "us humans
are good at breaking things").

ONE rule: whatever they type reaches the mesh, or they are told why not. Real
gateway, real queue, a pretend radio. Every fault a person finds becomes a case.
The strict xfails are REPLY-1, known issues in v0.8.0: the fix turns each into a
failure here, and then its mark goes.
"""
from __future__ import annotations

import pytest

from tests.e2e.harness.pipeline import (
    build_bridge_with_real_pipeline, make_e2e_config, wait_for_queue_idle)
from tests.test_meshtastic_broadcast_bridge import (  # noqa: F401 — fixtures
    _allow_rns_tx_in_this_file, _make_bridge, fake_rns_lxmf)

ME = "ab" * 16
EVERYONE = 0xFFFFFFFF
NODE = 0x1234ABCD
reply_1 = pytest.mark.xfail(strict=True, raises=AssertionError, reason="REPLY-1, after v0.8.0")


class Person:
    """Types into NomadNet; sees only what comes back. ``mesh`` = what went out."""

    def __init__(self, bridge, radio):
        self.bridge, self.radio, self.told = bridge, radio, []
        bridge.send_to_rns = lambda text, dest=None, **kw: self.told.append(text) or True

    def hears(self, text, private):
        """A mesh node writes: on the channel, or to the gateway for ME alone."""
        from datetime import datetime
        from gateway.rns_bridge import BridgedMessage
        b, node = self.bridge, f"!{NODE:08x}"
        b._own_mesh_node_id = lambda: "!0000beef"
        b.config.rns.default_lxmf_destination = ME
        if private:
            b._sessions.touch(node, ME)
        b._process_mesh_to_rns(BridgedMessage(
            source_network="meshtastic", source_id=node, content=text,
            destination_id="!0000beef" if private else None, is_broadcast=not private,
            timestamp=datetime.now(), metadata={}))
        assert self.told.pop() == text and not self.told, self.told   # they did get it

    def types(self, *lines):
        from gateway.rns_bridge import BridgedMessage
        for line in lines:
            self.bridge._process_rns_to_mesh(BridgedMessage(
                source_network="rns", source_id=ME, destination_id=None, content=line))
        wait_for_queue_idle(self.bridge, timeout=20.0)  # parts leave 3 s apart
        return self

    @property
    def mesh(self):
        """[(to, text)] as the radio got it, without our [RNS:..] tag."""
        from meshtastic.protobuf import mesh_pb2
        out = []
        for body in self.radio.received_toradio:
            m = mesh_pb2.ToRadio()
            m.ParseFromString(body)
            text = m.packet.decoded.payload.decode()
            out.append((m.packet.to, text.split("] ", 1)[1] if text.startswith("[RNS:") else text))
        return out


@pytest.fixture
def person(mock_meshtasticd, gateway_identity_dir, queue_db_path):
    pytest.importorskip("meshtastic")
    cfg = make_e2e_config(gateway_identity_dir=gateway_identity_dir, queue_db_path=queue_db_path,
                          meshtasticd_url=mock_meshtasticd.url)
    cfg.rns.reply_routing_enabled = cfg.rns.sessions_enabled = True
    bridge = build_bridge_with_real_pipeline(config=cfg, mock_daemon=mock_meshtasticd)
    yield Person(bridge, mock_meshtasticd)
    bridge._persistent_queue.stop_processing()


def test_plain_text_goes_to_everyone(person):
    assert person.types("hello all").mesh == [(EVERYONE, "hello all")]


def test_two_messages_at_once_both_go(person):
    assert sorted(person.types("first", "second").mesh) == [(EVERYONE, "first"), (EVERYONE, "second")]


def test_a_very_long_message_arrives_whole(person):
    words = [f"word{i}" for i in range(60)]
    sent = person.types(" ".join(words)).mesh
    assert len(sent) > 1 and {to for to, _ in sent} == {EVERYONE}
    assert " ".join(t for _, t in sent).split() == words


def test_a_private_message_goes_to_one(person):
    assert person.types("@!1234abcd hello").mesh == [(0x1234ABCD, "hello")]


@pytest.mark.parametrize("line", ["@nobody hello", "@!12 hello"])
def test_a_wrong_address_is_refused_out_loud(person, line):
    person.types(line)
    assert person.mesh == [] and len(person.told) == 1 and "Not sent" in person.told[0]


def test_two_wrong_names_in_a_row_are_both_told(person):
    person.types("@nobody hello", "@noone hello")
    assert person.mesh == [] and len(person.told) == 2


def test_notices_stop_at_three_an_hour_and_the_third_says_so(person):
    """A bot that answers a notice with another @name must not start a loop."""
    person.types("@a x", "@a x", "@b x", "@c x", "@d x")
    assert person.mesh == [] and len(person.told) == 3        # the repeat of @a: one answer
    assert "last" in person.told[2] and not any("last" in t for t in person.told[:2])


@reply_1
def test_the_same_word_again_is_sent_or_explained(person):
    """Live 2026-12-30 14:01: 'ok' twice in 39 s, the second was lost, NomadNet said delivered."""
    person.types("ok").types("ok")
    assert len(person.mesh) + len(person.told) == 2


def test_plain_text_after_hearing_the_channel_is_public(person):
    """Live 2026-12-30 12:20: 'leaderboard' went privately to the node heard last."""
    person.hears("good morning", private=False)
    assert person.types("leaderboard").mesh == [(EVERYONE, "leaderboard")] and not person.told


def test_a_private_answer_stays_private_and_says_so_once(person):
    person.hears("just for you", private=True)
    person.types("thanks").types("see you")
    assert person.mesh == [(NODE, "thanks"), (NODE, "see you")]
    assert len(person.told) == 1 and "privately" in person.told[0] and "@everyone" in person.told[0]


def test_a_private_talk_does_not_become_public_after_a_restart(person):
    person.hears("just for you", private=True)
    person.bridge._reply_context.clear()          # what a gateway restart forgets
    assert person.types("my secret").mesh == [(NODE, "my secret")]


def test_everyone_gets_it_when_they_say_so(person):
    person.hears("just for you", private=True)
    assert person.types("@everyone net at 8").mesh == [(EVERYONE, "net at 8")]
    assert person.types("@Everyone: again").mesh[-1] == (EVERYONE, "again")


def test_everyone_without_a_text_goes_to_nobody(person):
    person.hears("just for you", private=True)
    person.types("@everyone")
    assert person.mesh == [] and len(person.told) == 1 and "Not sent" in person.told[0]


@pytest.mark.parametrize("word", ["help", "channels", "subscribe", "  Help ", "", "tide", "subcribe"])
def test_the_broadcast_address_answers_every_word(tmp_path, fake_rns_lxmf, word):  # noqa: F811
    b, said = _make_bridge(tmp_path, fake_rns_lxmf), []
    b._reply = lambda who, text: said.append((who, text)) or True
    b._handle_subscription_command(ME, word)
    assert [who for who, _ in said] == [ME]


def test_the_broadcast_address_says_it_did_not_go_out_and_never_loops(tmp_path, fake_rns_lxmf):  # noqa: F811
    b, said = _make_bridge(tmp_path, fake_rns_lxmf), []
    b._reply = lambda who, text: said.append(text) or True
    for word in ("tide", "\u2717 Not sent: x", "tide", "help"):
        b._handle_subscription_command(ME, word)
    assert len(said) == 2 and "did not go" in said[0] and "subscribe" in said[0]
