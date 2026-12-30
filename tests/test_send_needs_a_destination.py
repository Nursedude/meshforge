"""SEND-1: a send with no destination, or one that cannot be read, is refused.
It never becomes a message to everyone.

Before 2026-12-26 a mistyped node id in Messaging > Send ("!a1b2c3dz", or a
name such as "kiai") parsed to "no destination", and the private message went
out to everybody on channel 0.

Identical in MeshForge and MeshAnchor.
"""
import io
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from utils.radio_send import SendResult

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from commands import meshtastic, messaging  # noqa: E402
from commands.base import CommandResult  # noqa: E402
from gateway.wire_ids import send_target  # noqa: E402

UNREADABLE = ["!a1b2c3dz", "kiai", "!", "fade", "123", "!123456789", "!00000000", "!a1b2c3d", "!abc",
              "a1b2c3d4e", "! a1b2c3", "^al", "~x", "0xa1b2c3d4"]
BLANK = [None, "", "   "]


@pytest.fixture(autouse=True)
def own_db(tmp_path, monkeypatch):
    monkeypatch.setattr(messaging, "_get_db_path", lambda: tmp_path / "messages.db")


@pytest.fixture
def air():
    """Everything that could key a radio, recorded instead."""
    direct = MagicMock(return_value=SendResult.sent(0x1234))
    cli = MagicMock(return_value=CommandResult.ok("sent"))
    gw = MagicMock()
    gw.get_status.return_value = CommandResult.ok("ok", data={"running": False})
    with patch("gateway.meshtastic_protobuf_client.send_text_direct_with_id", direct), \
         patch("commands.meshtastic._run_command", cli), \
         patch.object(messaging, "cmd_gateway", gw):
        yield direct, cli, gw


def _silent(air):
    direct, cli, gw = air
    return not (direct.called or cli.called or gw.send_to_meshtastic.called)


# ── the one rule ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("dest", UNREADABLE + BLANK + [7, True, ["^all"]])
def test_the_rule_refuses_and_says_why(dest):
    target, problem = send_target(dest)
    assert target is None and problem


@pytest.mark.parametrize("dest", ["^all", "!ffffffff", "!FFFFFFFF", " ^all "])
def test_everyone_is_asked_for_by_name(dest):
    assert send_target(dest) == (None, None)


@pytest.mark.parametrize("dest,node", [("!A1b2c3d4", "!a1b2c3d4"), ("a1b2c3d4", "!a1b2c3d4"),
                                       (" !a1b2c3d4 ", "!a1b2c3d4"), ("!0000ABCD", "!0000abcd")])
def test_a_node_id_gets_one_spelling(dest, node):
    assert send_target(dest) == (node, None)


# ── the send commands ─────────────────────────────────────────────────────

@pytest.mark.parametrize("dest", UNREADABLE)
def test_an_unreadable_dm_never_reaches_a_radio(air, dest):
    assert not meshtastic.send_message("private", dest=dest).success
    assert not meshtastic.send_dm("private", dest=dest).success
    assert not messaging.send_message("private", destination=dest, network="meshtastic").success
    assert _silent(air)


@pytest.mark.parametrize("dest", ["", "  ", "^all", "!ffffffff"])
def test_a_dm_to_nobody_or_everybody_is_not_a_dm(air, dest):
    assert not meshtastic.send_dm("private", dest=dest).success
    assert _silent(air)


@pytest.mark.parametrize("dest", BLANK)
@pytest.mark.parametrize("network", ["auto", "meshtastic", "rns"])
def test_no_destination_is_refused_and_leaves_no_row(air, dest, network):
    res = messaging.send_message("hello", destination=dest, network=network)
    assert not res.success and "^all" in res.message
    assert _silent(air)
    assert messaging.get_messages().data["count"] == 0


def test_a_gateway_that_refuses_does_not_fall_through_to_everyone(air):
    direct, cli, gw = air
    gw.get_status.return_value = CommandResult.ok(
        "ok", data={"running": True, "meshtastic_connected": True})
    assert not messaging.send_message("private", destination="!a1b2c3dz",
                                      network="meshtastic").success
    assert _silent(air)


def test_a_good_dm_still_goes_to_its_node(air):
    direct, _, _ = air
    assert messaging.send_message("hi", destination="!a1b2c3d4").data["delivered"]
    kw = direct.call_args.kwargs
    assert kw["destination"] == 0xA1B2C3D4 and kw["channel_index"] == 0


@pytest.mark.parametrize("slot,wire", [(None, 1), (0, 0), (3, 3)])
def test_everyone_goes_out_on_the_slot_that_was_named(air, slot, wire):
    direct, _, _ = air
    kw = {} if slot is None else {"channel": slot}
    assert messaging.send_message("net", destination="^all", network="meshtastic", **kw).success
    sent = direct.call_args.kwargs
    assert sent["destination"] is None and sent["channel_index"] == wire
    row, = messaging.get_messages().data["messages"]
    assert row["to_id"] is None and not row["is_dm"]


# ── the gateway's own senders ─────────────────────────────────────────────

def test_the_mqtt_bridge_refuses_an_id_it_cannot_read():
    from gateway.mqtt_bridge_handler import MQTTBridgeHandler as H
    h = MagicMock(spec=H)
    h._truncate_if_needed.side_effect = lambda m, destination=None: m
    h._node_id_to_num.side_effect = H._node_id_to_num
    assert H.send_text(h, "private", "!a1b2c3dz") is False
    h._send_via_http_protobuf.assert_not_called()
    h._send_via_cli.assert_not_called()


def test_the_preset_bridge_refuses_an_id_it_cannot_read():
    import gateway._mesh_bridge_mqtt as m
    cls = next(c for c in vars(m).values()
               if isinstance(c, type) and "sendText" in vars(c))
    iface = MagicMock(spec=cls)
    iface._name, iface._config = "t", MagicMock()
    iface._node_id_to_num.side_effect = cls._node_id_to_num
    with patch("gateway.meshtastic_protobuf_client.send_text_direct") as direct:
        assert cls.sendText(iface, "private", destinationId="!a1b2c3dz") is False
    direct.assert_not_called()


# ── the web ───────────────────────────────────────────────────────────────

def _post(body):
    from utils.map_http_handler import MapRequestHandler as H
    raw = json.dumps(body).encode()
    h = MagicMock(spec=H)
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    h._MAX_MESSAGE_BODY = H._MAX_MESSAGE_BODY
    h._reject_cross_site_write.return_value = False
    if hasattr(H, "_reject_if_untrusted"):
        h._reject_if_untrusted.return_value = False
    with patch("gateway.meshtastic_protobuf_client.send_text_direct",
               return_value=SendResult.sent(7)) as direct:
        H._handle_send_message(h)
    return h._serve_json.call_args, direct


@pytest.mark.parametrize("body", [{}, {"destination": None}, {"destination": ""},
                                  {"dest": "!a1b2c3d4"}, {"destination": 7}]
                         + [{"destination": d} for d in UNREADABLE])
def test_the_web_send_refuses(body):
    call, direct = _post(dict(body, text="private"))
    assert call.kwargs["status"] == 400 and "destination" in call.args[0]["error"].lower()
    direct.assert_not_called()


@pytest.mark.parametrize("dest,num", [("^all", None), ("!a1b2c3d4", 0xA1B2C3D4)])
def test_the_web_send_still_sends(dest, num):
    call, direct = _post({"text": "hi", "destination": dest})
    assert call.args[0]["success"] is True
    assert direct.call_args.kwargs["destination"] == num


# ── the screen ────────────────────────────────────────────────────────────

def _screen(answers, network="meshtastic", result=None):
    from launcher_tui.handlers import messaging as tui
    h = tui.MessagingHandler()
    h.ctx = MagicMock()
    h.ctx.dialog.inputbox.side_effect = answers
    h.ctx.dialog.menu.return_value = network
    svc = MagicMock()
    svc.send_message.return_value = result or CommandResult.ok("sent")
    with patch.object(tui, "_messaging", lambda: svc), patch.object(tui, "clear_screen"):
        h._messaging_send()
    return svc.send_message, h.ctx.dialog


@pytest.mark.parametrize("slot", [None, "", "9", "x", "-1"])
def test_a_blank_on_the_screen_asks_and_a_no_sends_nothing(slot):
    send, dialog = _screen(["", slot, "hello"])
    send.assert_not_called()
    assert "everyone" in dialog.inputbox.call_args_list[1].args[1].lower()


@pytest.mark.parametrize("first", ["", "^all"])
def test_the_screen_sends_to_everyone_on_the_slot_named(first):
    send, _ = _screen([first, "2", "hello"])
    assert send.call_args.kwargs["destination"] == "^all"
    assert send.call_args.kwargs["channel"] == 2


def test_the_screen_sends_a_dm_as_typed():
    send, _ = _screen([" !a1b2c3d4 ", "hello"])
    assert send.call_args.kwargs["destination"] == "!a1b2c3d4"


def test_an_unknown_shape_is_passed_on_for_the_send_to_judge():
    """An RNS hash or a MeshCore contact is not a node id, and a MeshCore key
    prefix of 8 digits only LOOKS like one: the screen must not add the "!"
    that sends it to a Meshtastic node instead."""
    for typed in ("ab" * 16, "a1b2c3d4", "bob"):
        send, _ = _screen([typed, "hello"], network="auto")
        assert send.call_args.kwargs["destination"] == typed


def test_everyone_on_a_slot_is_never_offered_rns():
    _, dialog = _screen(["^all", "2", "hello"])
    assert "rns" not in [c[0] for c in dialog.menu.call_args.args[2]]
    _, dialog = _screen(["ab" * 16, "hello"])
    assert "rns" in [c[0] for c in dialog.menu.call_args.args[2]]


@pytest.mark.parametrize("delivered,word", [(False, "NOT sent"), (True, "Sent"), (None, "?")])
def test_the_screen_never_calls_an_unsent_message_sent(capsys, delivered, word):
    data = {"delivered": delivered, **({"state": "unknown"} if delivered is None else {})}
    _screen(["!a1b2c3d4", "hi"], result=CommandResult.ok("m", data=data))
    out = capsys.readouterr().out
    assert word in out and (delivered or "\033[0;32mSent" not in out)


@pytest.mark.parametrize("dest", [7, ["^all"], True])
def test_a_destination_that_is_not_text_is_refused_not_a_crash(air, dest):
    assert not messaging.send_message("hi", destination=dest).success
    assert _silent(air)


def _radio_screen(answers):
    from launcher_tui.handlers import radio_menu as tui
    h = tui.RadioMenuHandler()
    h.ctx = MagicMock()
    h.ctx.dialog.inputbox.side_effect = answers
    with patch.object(tui, "assert_tx_allowed"), patch.object(h, "_radio_run") as run:
        h._radio_send_message()
    return run


@pytest.mark.parametrize("answers", [
    ["private", None],              # Cancel used to send it to everyone
    ["private", "", None], ["private", "", ""], ["private", "kiai"], ["private", "!a1b2c3dz"]])
def test_the_radio_menu_sends_nothing_without_a_destination(answers):
    _radio_screen(answers).assert_not_called()


def test_the_radio_menu_sends_to_the_node_or_the_slot_named():
    assert _radio_screen(["hi", "a1b2c3d4"]).call_args.args[0][-2:] == ["--dest", "!a1b2c3d4"]
    assert _radio_screen(["hi", "^all", "2"]).call_args.args[0][-2:] == ["--ch-index", "2"]
