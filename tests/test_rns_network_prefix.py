"""An RNS message that names its network: ``@mt:`` is delivered to that one
Meshtastic node, ``@mc:`` and ``@rns:`` are refused with the way to do it, and
a bare name two networks share is refused instead of picked."""
from types import SimpleNamespace

import pytest

from tests.test_bridge_trace import (  # noqa: F401 — fixtures
    _isolate, _legs, bridge, live, queue, queue_mode, with_peers, OFF, UP)
from tests.test_rns_private_address import (  # noqa: F401 — fixture
    NODE, RELAYED, _node, _run, gw)

HASH = "ab" * 16


@pytest.fixture
def mc(gw):  # noqa: F811
    """Names this gateway has heard on MeshCore."""
    names = []
    gw.node_tracker.get_meshcore_nodes = lambda: [
        SimpleNamespace(name=n, meshtastic_id=None) for n in names]
    return names


def _nowhere(out):
    assert (out.radio, out.peers, out.meshcore) == ([], [], 0)
    assert set(_legs().values()) == {"not_sent"}


@pytest.mark.parametrize("to", ["@mt:BORG", "@MT:borg", "@mt:BORG:",
                                f"@mt:{NODE}", f"  @mt:{NODE.upper()}"])
def test_mt_reaches_the_one_node_and_the_relay_names_him(gw, mc, to):
    gw.names["borg"] = [_node()]
    out = _run(gw, f"{to} the gate code")
    assert out.radio == [(NODE, "[RNS:cccc] the gate code")]
    assert {t for _d, t in out.peers} == {f"@{NODE} the gate code"}
    assert out.meshcore == 0 and out.told == []


@pytest.mark.parametrize("nodes,words", [
    ([], "no Meshtastic node"), ([_node(), _node("!11223344")], "2 Meshtastic nodes")])
def test_mt_with_no_single_node_is_refused(gw, mc, nodes, words):
    gw.names["borg"] = nodes
    out = _run(gw, "@mt:BORG the gate code")
    _nowhere(out)
    (text,) = out.told
    assert words in text and "called BORG" in text and "gate code" not in text


@pytest.mark.parametrize("to,words", [
    ("@mc:BORG", ("MeshAnchor", "@mc:BORG")),
    (f"@rns:{HASH}", (HASH, "directly")),
    ("@rns:Shawn", ("32",)),
    ("@rns:" + "ab" * 32, ("32 characters",)),
])
def test_another_network_is_refused_even_when_a_node_has_the_name(gw, mc, to, words):
    gw.names.update({"borg": [_node()], "shawn": [_node()]})
    out = _run(gw, f"{to} the gate code")
    _nowhere(out)
    (text,) = out.told
    assert "Not sent" in text and "gate code" not in text
    assert all(w in text for w in words), text


@pytest.mark.parametrize("text", ["@mt: BORG the gate code", "@mc:", "@mt:BORG",
                                  f"@mt:{NODE}", "@rns: x", "@mt:BORG  "])
def test_an_unfinished_address_is_not_chatter(gw, mc, text):
    gw.names["borg"] = [_node()]
    out = _run(gw, text)
    _nowhere(out)
    assert "gate code" not in out.told[0]
    assert "needs a name and then the text" in out.told[0]


def test_reply_routing_never_picks_up_a_refused_prefix(gw, mc):
    gw._reply_routing_on = lambda: True
    gw._resolve_reply_token = lambda _t: NODE
    _nowhere(_run(gw, "@mc:BORG the gate code"))


@pytest.mark.parametrize("name", ["BORG", "borg", " BORG "])
def test_a_name_on_both_networks_is_refused_and_teaches_both(gw, mc, name):
    gw.names["borg"] = [_node()]
    mc.append(name)
    out = _run(gw, "@BORG the gate code")
    _nowhere(out)
    (text,) = out.told
    assert "both" in text and "@mt:BORG" in text and "@mc:BORG" in text


def test_two_nodes_and_a_contact_are_not_told_to_write_a_name_that_fails(gw, mc):
    gw.names["borg"] = [_node(), _node("!11223344")]
    mc.append("BORG")
    out = _run(gw, "@BORG the gate code")
    _nowhere(out)
    assert "2 Meshtastic nodes" in out.told[0] and "@mt:BORG" not in out.told[0]


def test_a_failed_meshcore_lookup_does_not_lose_the_message(gw, caplog):
    def boom():
        raise RuntimeError("x")
    gw.node_tracker.get_meshcore_nodes = boom
    gw.names["borg"] = [_node()]
    assert _run(gw, "@BORG hi").radio == [(NODE, "[RNS:cccc] hi")]
    assert "MeshCore name lookup failed" in caplog.text


def test_a_failed_meshcore_lookup_still_tells_the_author(gw):
    def boom():
        raise RuntimeError("x")
    gw.node_tracker.get_meshcore_nodes = boom
    out = _run(gw, "@NOPE the gate code")
    _nowhere(out)
    assert len(out.told) == 1


@pytest.mark.parametrize("to", ["@mt:BORG", f"@{NODE}"])
def test_naming_the_network_or_the_id_settles_it(gw, mc, to):
    gw.names["borg"] = [_node()]
    mc.extend(["BORG", NODE])
    out = _run(gw, f"{to} hi")
    assert out.radio == [(NODE, "[RNS:cccc] hi")] and out.told == []


def test_a_name_only_meshcore_has_is_not_called_a_clash(gw, mc):
    mc.append("BORG")
    out = _run(gw, "@BORG the gate code")
    _nowhere(out)
    assert "both" not in out.told[0] and "@mc:BORG" in out.told[0]


def test_a_longer_meshcore_name_is_no_clash(gw, mc):
    gw.names["borg"] = [_node()]
    mc.append("BORG Cube")
    assert _run(gw, "@BORG hi").radio == [(NODE, "[RNS:cccc] hi")]


@pytest.mark.parametrize("meta", [RELAYED, {"source_verified": False}])
def test_only_the_verified_author_is_told(gw, mc, meta):
    out = _run(gw, "@mc:BORG the gate code", **meta)
    assert (out.radio, out.meshcore, out.told) == ([], 0, [])


def test_a_mesh_line_with_a_prefix_was_public_and_stays_public(gw, mc):
    out = _run(gw, "@mt:BORG hi", lxmf_fields={
        "meshforge_source_network": "meshtastic", "meshforge_from_id": "!0badcafe"})
    assert [d for d, _t in out.radio] == [None] and out.told == []


@pytest.mark.parametrize("text", ["ask @mt:BORG", "@ mt:BORG hi", "mt:BORG hi"])
def test_only_a_leading_address_is_one(gw, mc, text):
    assert [d for d, _t in _run(gw, text).radio] == [None]


def test_a_long_name_is_cut_in_the_notice(gw, mc):
    out = _run(gw, "@mc:" + "B" * 500 + " x")
    _nowhere(out)
    assert "B" * 33 not in out.told[0]


def test_the_log_never_carries_the_text(gw, mc, caplog):
    caplog.set_level("DEBUG")
    _run(gw, "@mc:BORG the gate code")
    assert "gate code" not in caplog.text
