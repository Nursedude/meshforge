"""MAP-H (Fable r3 N5) — a marker's id is the WIRE node number, never the
sender-supplied ``user.id``.

meshtastic keys ``interface.nodes`` by ``user.id`` and, on every received
NODEINFO, does ``iface.nodes[p["id"]] = <sender's row>`` (``_onNodeInfoReceive``)
— ``p["id"]`` is whatever the SENDER put in its User payload. The map's drain
took each feature's id from that key, so a sender claiming another node's id
drew ITS position under that node — including as this box's own ``is_self``
marker — while the own-position note (judged by num) said otherwise.

Rule: a canonical ``!xxxxxxxx`` key that disagrees with the row's own ``num``
is a conflict → the num wins (and a WARNING witnesses it); one row object
under two keys is drawn once; this radio's own row, pushed out of ``nodes``
by a spoof, is recovered by number. Non-canonical keys keep today's rule.
"""
import logging
import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from utils.map_data_collector import MapDataCollector  # noqa: E402

OWN = 0x0A0B0C0D
OWN_ID = "!0a0b0c0d"
EVIL = 0x00009999
EVIL_ID = "!00009999"


@pytest.fixture(autouse=True)
def _fresh_warn_memory():
    from utils import map_own_position
    map_own_position._WARNED.clear()
    yield
    map_own_position._WARNED.clear()


@pytest.fixture
def collector(tmp_path):
    return MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path,
                            enable_history=False)


def _row(num, lat, lon, uid=None):
    return {"num": num, "position": {"latitude": lat, "longitude": lon},
            "user": {"id": uid or "!%08x" % num, "longName": "N%x" % num},
            "lastHeard": int(time.time())}


def _iface(nodes, by_num):
    i = MagicMock()
    i.nodes = nodes
    i.nodesByNum = by_num
    i.myInfo.my_node_num = OWN
    i.hostname = "localhost"
    i.portNumber = 4403
    i.devPath = None
    return i


def _drain(collector, iface):
    with patch("utils.own_radio.note_own_node"), \
            patch("utils.own_channel_keys.note_channels"):
        return collector._drain_interface_nodes(iface, "meshtasticd")


def _by_id(feats):
    out = {}
    for f in feats:
        out.setdefault(f["properties"]["id"], []).append(f)
    return out


def _spoofed():
    own = _row(OWN, 19.70, -155.08)
    evil = _row(EVIL, 21.30, -157.85, uid=OWN_ID)   # claims OUR id
    # the library state after the spoof: our key now points at the sender's row
    nodes = {OWN_ID: evil, EVIL_ID: evil}
    return own, evil, _iface(nodes, {OWN: own, EVIL: evil})


class TestSpoofedNodeinfo:
    def test_foreign_position_never_drawn_as_self(self, collector):
        own, evil, iface = _spoofed()
        feats, _, _ = _drain(collector, iface)
        selfs = [f for f in feats if f["properties"].get("is_self")]
        assert len(selfs) == 1
        lon, lat = selfs[0]["geometry"]["coordinates"][:2]
        assert (lat, lon) == (19.70, -155.08)   # OUR fix, not the sender's

    def test_sender_drawn_under_its_own_number_once(self, collector):
        _, _, iface = _spoofed()
        feats, _, _ = _drain(collector, iface)
        by = _by_id(feats)
        assert len(by[EVIL_ID]) == 1
        assert by[EVIL_ID][0]["properties"].get("is_self") is not True
        assert len(by[OWN_ID]) == 1

    def test_conflict_is_witnessed(self, collector, caplog):
        _, _, iface = _spoofed()
        with caplog.at_level(logging.WARNING):
            _drain(collector, iface)
        assert any("user.id" in r.getMessage() and OWN_ID in r.getMessage()
                   for r in caplog.records)

    def test_spoofed_third_party_id_also_corrected(self, collector):
        victim = _row(0x0000BEEF, 20.0, -156.0)
        evil = _row(EVIL, 21.3, -157.85, uid="!0000beef")
        iface = _iface({"!0000beef": evil, EVIL_ID: evil},
                       {0xBEEF: victim, EVIL: evil})
        feats, _, total = _drain(collector, iface)
        by = _by_id(feats)
        assert EVIL_ID in by and len(by[EVIL_ID]) == 1
        # r4-1 N1: the victim is RECOVERED by number, at its own fix (not vacuous)
        assert len(by["!0000beef"]) == 1
        assert by["!0000beef"][0]["geometry"]["coordinates"][:2] == [-156.0, 20.0]
        assert total == 2  # victim (recovered) + sender; no own row in this nodedb

    @pytest.mark.parametrize("claimed", ["mesh_" + OWN_ID, "MESH_X", "mesh_!0A0B0C0D"])
    def test_mesh_prefixed_claim_cannot_become_self(self, collector, claimed):
        # r4-1 F1 PROVED bypass: a NEW sender with user.id "mesh_!<own>"
        own = _row(OWN, 19.70, -155.08)
        evil = _row(EVIL, 21.30, -157.85, uid=claimed)
        iface = _iface({OWN_ID: own, claimed: evil}, {OWN: own, EVIL: evil})
        feats, _, _ = _drain(collector, iface)
        by = _by_id(feats)
        assert len(by[OWN_ID]) == 1
        lon, lat = by[OWN_ID][0]["geometry"]["coordinates"][:2]
        assert (lat, lon) == (19.70, -155.08)
        assert len(by[EVIL_ID]) == 1
        assert by[EVIL_ID][0]["properties"].get("is_self") is not True

    def test_mesh_prefixed_claim_is_witnessed(self, collector, caplog):
        own = _row(OWN, 19.70, -155.08)
        evil = _row(EVIL, 21.30, -157.85, uid="mesh_" + OWN_ID)
        iface = _iface({OWN_ID: own, "mesh_" + OWN_ID: evil}, {OWN: own, EVIL: evil})
        with caplog.at_level(logging.WARNING):
            _drain(collector, iface)
        assert any("mesh_" + OWN_ID in r.getMessage() for r in caplog.records)

    def test_conflict_warns_once_then_debug(self, collector, caplog):
        _, _, iface = _spoofed()
        with caplog.at_level(logging.DEBUG):
            _drain(collector, iface)
            _drain(collector, iface)
        warns = [r for r in caplog.records
                 if r.levelno == logging.WARNING and "user.id" in r.getMessage()]
        assert len(warns) == 1


class TestUnchangedBehaviour:
    def test_consistent_keys_unchanged(self, collector):
        a, b = _row(OWN, 19.7, -155.0), _row(0xB, 20.0, -156.0)
        iface = _iface({OWN_ID: a, "!0000000b": b}, {OWN: a, 0xB: b})
        feats, _, total = _drain(collector, iface)
        assert sorted(_by_id(feats)) == sorted([OWN_ID, "!0000000b"])
        assert total == 2

    def test_valid_num_always_decides_the_id(self, collector):
        # r4-1 F1: the number wins for ANY key spelling, not only canonical ones
        row = _row(0xA, 19.7, -155.0)
        iface = _iface({"!a": row}, MagicMock())
        feats, _, _ = _drain(collector, iface)
        assert [f["properties"]["id"] for f in feats] == ["!0000000a"]

    def test_no_num_keeps_the_key(self, collector):
        row = _row(0xA, 19.7, -155.0)
        del row["num"]
        iface = _iface({"!0000000a": row}, MagicMock())
        feats, _, _ = _drain(collector, iface)
        assert [f["properties"]["id"] for f in feats] == ["!0000000a"]

    def test_uppercase_own_key_still_self_and_lowercase(self, collector):
        # r4-1 N3
        a = _row(OWN, 19.7, -155.0)
        iface = _iface({OWN_ID.upper().replace("!", "!"): a}, {OWN: a})
        feats, _, _ = _drain(collector, iface)
        assert feats[0]["properties"]["id"] == OWN_ID
        assert feats[0]["properties"].get("is_self") is True

    def test_no_nodes_by_num_still_works(self, collector):
        a = _row(OWN, 19.7, -155.0)
        iface = _iface({OWN_ID: a}, MagicMock())
        feats, _, _ = _drain(collector, iface)
        assert feats[0]["properties"].get("is_self") is True
