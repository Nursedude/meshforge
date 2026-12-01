"""Inbox slice 2: can a DM sent to THIS radio appear on this box?

Measured per packet id from two copies the radio uplinks (firmware
v2.7.26 54e0d8d, read at source 2026-11-30): the SEALED PKI envelope on
``/e/PKI/`` (always, while MQTT + any uplink are on) and the READABLE JSON
copy on ``/json/PKI/`` (only with ``mqtt.json_enabled``). Only THIS radio's
own uplinks count; the own id comes from the reader, never from traffic.
"""

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from utils import dm_reach  # noqa: E402
from utils.dm_reach import GRACE_S, GW_CAP, CAP, DmReach, dm_line, KNOB  # noqa: E402

ME = 0x6201CE25
ME_ID = "!6201ce25"
P5 = 0xB03DA894
P5_ID = "!b03da894"
OTHER = 0x5F01371F
PID = 0xAB3C8AC3


def _r():
    return DmReach()


def _pf(summary):
    return [(p, f) for p, f, _ in summary["unpaired"]]


class TestSummary:
    """note_*(pid, frm, to, gateway)."""

    def test_unknown_own_id_is_none_never_zero(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        s = r.summary(None, mono=100)
        assert s["sealed"] is None and s["readable"] is None and s["unpaired"] is None

    def test_sealed_with_no_readable_copy_after_grace_is_unpaired(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME_ID, mono=0)
        s = r.summary(ME, mono=GRACE_S + 1)
        assert (s["sealed"], s["readable"], _pf(s), s["pending"]) == (1, 0, [(PID, P5)], 0)

    def test_inside_grace_is_pending_not_judged(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME_ID, mono=0)
        s = r.summary(ME, mono=GRACE_S)          # edge: not yet past
        assert (_pf(s), s["pending"]) == ([], 1)

    def test_own_readable_copy_pairs_it(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME_ID, mono=0)
        r.note_readable(PID, P5_ID, ME_ID, ME_ID, mono=1)
        s = r.summary(ME, mono=1000)
        assert (s["sealed"], s["readable"], _pf(s)) == (1, 1, [])

    def test_readable_before_sealed_still_pairs(self):
        r = _r()
        r.note_readable(PID, P5, ME, ME, mono=0)
        r.note_sealed(PID, P5, ME, ME, mono=1)
        assert _pf(r.summary(ME, mono=1000)) == []

    def test_the_senders_readable_copy_is_not_this_radios(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        r.note_readable(PID, P5, ME, P5, mono=1)
        s = r.summary(ME, mono=1000)
        assert (s["readable"], _pf(s)) == (0, [(PID, P5)])

    def test_another_gateways_sealed_copy_is_not_counted(self):
        r = _r()
        r.note_sealed(PID, P5, ME, OTHER, mono=0)
        assert r.summary(ME, mono=1000)["sealed"] == 0

    def test_grace_runs_from_the_own_radios_stamp(self):
        # r1 #10: another gateway's earlier copy never shortens the grace
        r = _r()
        r.note_sealed(PID, P5, ME, OTHER, mono=0)
        r.note_sealed(PID, P5, ME, ME, mono=100)
        s = r.summary(ME, mono=100.1)
        assert (s["pending"], _pf(s)) == (1, [])

    def test_first_stamp_per_gateway_wins(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        r.note_sealed(PID, P5, ME, ME, mono=1000)     # a repeat never restarts grace
        assert _pf(r.summary(ME, mono=1000.1)) == [(PID, P5)]
        r2 = _r()
        r2.note_readable(PID, P5, ME, OTHER, mono=0)
        r2.note_readable(PID, P5, ME, ME, mono=1)
        r2.note_sealed(PID, P5, ME, ME, mono=1)
        assert r2.summary(ME, mono=1000)["readable"] == 1

    def test_a_dm_this_radio_sent_is_not_to_it(self):
        r = _r()
        r.note_sealed(PID, ME, P5, ME, mono=0)
        assert r.summary(ME, mono=1000)["sealed"] == 0

    def test_a_self_dm_is_not_counted(self):
        r = _r()
        r.note_sealed(PID, ME, ME, ME, mono=0)
        assert r.summary(ME, mono=1000)["sealed"] == 0

    def test_a_dm_to_another_node_is_not_to_it(self):
        r = _r()
        r.note_sealed(PID, P5, OTHER, ME, mono=0)
        assert r.summary(ME, mono=1000)["sealed"] == 0

    def test_a_reused_id_is_another_packet_never_an_overwrite(self):
        # r1 #7: a same-id packet from/to others never erases ours
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        r.note_sealed(PID, OTHER, P5, OTHER, mono=1)
        r.note_readable(PID, OTHER, ME, ME, mono=1)     # another sender's packet
        s = r.summary(ME, mono=1000)
        assert (s["sealed"], s["readable"]) == (1, 0) and _pf(s) == [(PID, P5)]
        assert s["readable_only"] == 1      # the other sender's packet, own copy

    def test_eviction_is_counted_and_lru(self):
        r = _r()
        r.note_sealed(1, P5, ME, ME, mono=0)
        for i in range(2, CAP + 1):
            r.note_sealed(i, P5, ME, ME, mono=0)
        r.note_sealed(1, P5, ME, ME, mono=0)            # touched: newest now
        r.note_sealed(CAP + 1, P5, ME, ME, mono=0)      # evicts id 2, not 1
        assert r.summary(ME, mono=1000)["evicted"] == 1
        assert (2, P5, ME) not in r._e and (1, P5, ME) in r._e

    def test_gateway_stamps_are_bounded_and_counted(self):
        r = _r()
        for g in range(1, GW_CAP + 5):
            r.note_sealed(PID, P5, ME, g, mono=0)
        assert len(r._e[(PID, P5, ME)]["sealed"]) == GW_CAP
        assert r.summary(ME, mono=0)["gw_dropped"] == 4

    def test_reset_starts_a_new_epoch(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        r.note_sealed(0, P5, ME, ME, mono=0)
        r.reset(base_envelopes=7)
        s = r.summary(ME, mono=1000)
        assert (s["sealed"], s["ignored"], s["base_envelopes"]) == (0, 0, 7)

    @pytest.mark.parametrize("pid,frm,to,gw", [
        (0, P5, ME, ME), (True, P5, ME, ME), (0x1_0000_0000, P5, ME, ME),
        (PID, P5, 0, ME), (PID, P5, 0xFFFFFFFF, ME),
        (PID, None, ME, ME), (PID, P5, ME, "6201ce25"), (PID, P5, "!zz01ce25", ME),
        (PID, P5, "!6201ce25ab", ME), (PID, P5, "!0000000001", ME), ("12", P5, ME, ME),
        (PID, P5, "!+201ce25", ME), (PID, P5, "! 201ce25", ME), (PID, P5, "!-201ce25", ME), (PID, P5, True, ME)])
    def test_bad_ids_are_counted_never_recorded(self, pid, frm, to, gw):
        r = _r()
        r.note_sealed(pid, frm, to, gw, mono=0)
        r.note_readable(pid, frm, to, gw, mono=0)
        s = r.summary(ME, mono=1000)
        assert s["ignored"] == 2 and s["sealed"] == 0 and s["readable"] == 0

    def test_records_hold_ids_and_clocks_only(self):
        r = _r()
        r.note_sealed(PID, P5, ME, ME, mono=0)
        r.note_readable(PID, P5, ME, ME, mono=1)
        for k, e in r._e.items():
            assert all(isinstance(x, int) for x in k)
            for stamps in e.values():
                assert all(isinstance(g, int) and isinstance(t, (int, float))
                           for g, t in stamps.items())


class TestR2Folds:
    def test_unpaired_is_never_capped(self):
        # r2 #4: every unpaired packet is checked, none silently dropped
        r = _r()
        for i in range(1, 101):
            r.note_sealed(i, P5, ME, ME, mono=0)
        assert len(r.summary(ME, mono=1000)["unpaired"]) == 100

    def test_own_json_survives_eviction_of_every_record(self):
        # r2 #1: the JSON-on measure is epoch-wide, not the record LRU
        r = _r()
        r.note_json(ME, mono=5)
        for i in range(1, CAP + 10):
            r.note_sealed(i, OTHER, P5, OTHER, mono=0)
        assert r.summary(ME, mono=1000)["own_json_last"] == 5

    def test_json_stamps_are_last_seen_recency_bounded_and_reset(self):
        r = _r()
        r.note_json(ME_ID, mono=1)
        r.note_json(ME_ID, mono=9)
        assert r.summary(ME, mono=10)["own_json_last"] == 9
        for g in range(1, GW_CAP):                   # fills the rest: no drop
            r.note_json(g + 1000, mono=10)
        r.note_json(ME, mono=20)                     # touched: newest now
        r.note_json(5000, mono=21)                   # drops the OLDEST (1001)
        s = r.summary(ME, mono=30)
        assert s["own_json_last"] == 20 and s["json_dropped_at"] == 21
        assert 1001 not in r._json_last and len(r._json_last) == GW_CAP
        r.note_json("junk", mono=1)
        s = r.summary(ME, mono=30)
        assert s["json_unusable"] == 1 and s["ignored"] == 0     # r3 #5
        r.reset()
        s = r.summary(ME, mono=30)
        assert s["own_json_last"] is None and s["json_dropped_at"] is None \
            and s["json_unusable"] == 0

    def test_a_crowded_out_own_stamp_is_unmeasured_never_absent(self):
        # r3 #1: 32+ other gateways publish after the own radio -> its
        # stamp leaves by a TIMED drop; absence then proves nothing
        r = _r()
        r.note_json(ME, mono=100)
        for g in range(GW_CAP):
            r.note_json(g + 1000, mono=101 + g)
        assert ME not in r._json_last
        assert dm_reach.json_absent(r.summary(ME, mono=200), 120) is None
        # a drop BEFORE the window: absence is measured
        assert dm_reach.json_absent(r.summary(ME, mono=300), 200 + GRACE_S) is True
        # present and old / present and recent
        r.note_json(ME, mono=250)
        assert dm_reach.json_absent(r.summary(ME, mono=300), 300 + GRACE_S) is True
        assert dm_reach.json_absent(r.summary(ME, mono=300), 260) is False

    @pytest.mark.parametrize("last,dropped,want", [
        (None, None, True), (5.0, None, True), (95.0, None, False), (5.0, 500.0, True),
        (None, 60.0, True), (None, 80.0, None), (None, 70.0, None), (None, 95.0, None),
        (True, None, None),
        ("x", None, None), (None, "x", None), (None, True, None)])
    def test_json_absent_table(self, last, dropped, want):
        # t = 100 - GRACE_S = 70
        assert dm_reach.json_absent({"own_json_last": last, "json_dropped_at": dropped},
                                    100.0) is want

    def test_readable_counts_only_sealed_ones(self):
        # r2 #5: "M of them" is a subset of the sealed count
        r = _r()
        r.note_readable(PID, P5, ME, ME, mono=0)
        s = r.summary(ME, mono=1000)
        assert (s["sealed"], s["readable"], s["readable_only"]) == (0, 0, 1)

    def test_the_own_sealed_stamp_survives_other_gateways(self):
        # r2 #6: room for a local broker's radio + bridges
        r = _r()
        for g in range(1, 9):
            r.note_sealed(PID, P5, ME, g + 100, mono=0)
        r.note_sealed(PID, P5, ME, ME, mono=0)
        assert r.summary(ME, mono=1000)["sealed"] == 1


SINCE = "04:50"


def _s(sealed=0, readable=0, unpaired=(), pending=0, evicted=0, ignored=0, gw_dropped=0,
       readable_only=0, own_json_last=None, plain=0):
    return {"sealed": sealed, "readable": readable, "unpaired": list(unpaired), "plain": plain,
            "plain_ids": [],
            "pending": pending, "evicted": evicted, "ignored": ignored,
            "gw_dropped": gw_dropped, "base_envelopes": 0,
            "readable_only": readable_only, "own_json_last": own_json_last}


U2 = [(1, P5, 100.0), (2, P5, 200.0)]


class TestTheLine:
    def test_not_listening_is_unknown_with_why(self):
        assert dm_line(_s(1), listening=False, why="MQTT disconnected") == \
            "DMs to this radio: unknown here — MQTT disconnected."

    def test_own_id_unknown_is_unknown(self):
        line = dm_line(None, listening=True, own_known=False, envelopes=9)
        assert line == "DMs to this radio: unknown here — this box has not read its radio's id."

    def test_a_blind_epoch_is_unknown_never_zero(self):
        line = dm_line(_s(), listening=True, envelopes=0, since=SINCE)
        assert "unknown here" in line and "arrived" not in line

    @pytest.mark.parametrize("env", [None, -1, True, "3"])
    def test_an_unreadable_envelope_count_is_unknown(self, env):
        assert "unknown here" in dm_line(_s(1, 1), listening=True, envelopes=env)

    @pytest.mark.parametrize("bad", [None, {}, dict(_s(), sealed="1"), dict(_s(), sealed=True),
                                     dict(_s(), unpaired=None), dict(_s(), pending=None),
                                     dict(_s(), readable_only=None)])
    def test_unreadable_counts_are_unknown(self, bad):
        assert dm_line(bad, listening=True, envelopes=9) == "DMs to this radio: unknown here."

    def test_counts_and_no_knob_when_all_paired(self):
        line = dm_line(_s(2, 2), listening=True, since=SINCE, envelopes=9)
        assert line == ("DMs to this radio: 2 sealed (PKI) packet(s) arrived from this "
                        "radio's uplink since 04:50; 2 of them with the radio's readable copy.")

    def test_knob_only_when_the_radio_published_no_json_after(self):
        line = dm_line(_s(2, 0, U2), listening=True, envelopes=9, missing=U2)
        assert "2 with no readable copy and no row in this inbox" in line
        assert "published no JSON copy of anything" in line and KNOB in line
        # JSON last seen long before the newest missing DM: still off
        assert KNOB in dm_line(_s(2, 0, U2, own_json_last=200.0 - GRACE_S - 1),
                               listening=True, envelopes=9, missing=U2)

    @pytest.mark.parametrize("last", [200.0, 200.0 - GRACE_S, 500.0])
    def test_any_own_json_near_or_after_means_cause_not_measured(self, last):
        # r2 #1/#2/#3: JSON evidently on -> never blame the knob
        line = dm_line(_s(2, 0, U2, own_json_last=last), listening=True, envelopes=9,
                       missing=U2)
        assert KNOB not in line and "cause is not measured" in line

    def test_the_newest_missing_one_decides(self):
        # own JSON at 150: before the newest missing (200) - grace -> knob;
        # judged on the older one alone (100) it is after -> not measured
        assert KNOB in dm_line(_s(2, 0, U2, own_json_last=150.0), listening=True,
                               envelopes=9, missing=U2)
        assert KNOB not in dm_line(_s(2, 0, U2, own_json_last=150.0), listening=True,
                                   envelopes=9, missing=[U2[0]])

    def test_crowded_out_is_said_as_unmeasured(self):
        line = dm_line(_s(2, 0, U2, own_json_last=None) | {"json_dropped_at": 300.0},
                       listening=True, envelopes=9, missing=U2)
        assert KNOB not in line and "crowded out" in line and "not measured" in line

    def test_json_before_the_dm_is_not_called_after(self):
        # r3 #3: inside the window but BEFORE the DM -- the words fit that
        line = dm_line(_s(2, 0, U2, own_json_last=200.0 - 20), listening=True,
                       envelopes=9, missing=U2)
        assert "within 30 s of the newest of them or later" in line and "after it" not in line

    def test_faults_are_said(self):
        line = dm_line(_s(1, 1), listening=True, envelopes=9, faults=2)
        assert "2 fault(s) recording DMs here, so these counts may be incomplete" in line
        assert "fault" not in dm_line(_s(1, 1), listening=True, envelopes=9, faults=True)

    def test_a_row_by_another_path_is_said_never_called_lost(self):
        line = dm_line(_s(2, 0, U2), listening=True, envelopes=9, missing=[])
        assert "2 reached this inbox by another path" in line
        assert "no row" not in line and KNOB not in line

    def test_mixed_rows_split_the_count(self):
        line = dm_line(_s(2, 0, U2), listening=True, envelopes=9, missing=[U2[1]])
        assert "1 with no readable copy and no row" in line and \
            "1 reached this inbox by another path" in line

    def test_store_unreadable_is_unknown_for_that_clause(self):
        line = dm_line(_s(2, 0, U2), listening=True, envelopes=9, missing=None,
                       store_why="the inbox store could not be read (OSError)")
        assert "in this inbox or not: unknown" in line and "OSError" in line
        assert KNOB not in line

    def test_pending_is_said_never_called_unpaired(self):
        line = dm_line(_s(1, 0, (), pending=1), listening=True, envelopes=9)
        assert "1 inside the 30 s wait for a readable copy" in line
        assert "no readable copy" not in line.replace("wait for a readable copy", "")

    def test_readable_only_is_said(self):
        line = dm_line(_s(0, 0, readable_only=3), listening=True, envelopes=9)
        assert "0 sealed" in line and "3 readable cop(ies) arrived with no sealed" in line

    def test_drops_are_said(self):
        line = dm_line(_s(1, 1, evicted=5, ignored=2, gw_dropped=3), listening=True, envelopes=9)
        assert "(5 dropped)" in line and "2 record(s) with unusable ids" in line \
            and "3 gateway stamp(s)" in line

    @pytest.mark.parametrize("kw", [
        dict(s=None, listening=False), dict(s=None, listening=True, own_known=False),
        dict(s=_s(), listening=True, envelopes=0),
        dict(s=_s(4, 0, U2), listening=True, envelopes=9, missing=U2),
        dict(s=_s(4, 1, U2, own_json_last=900.0), listening=True, envelopes=9, missing=U2[:1]),
        dict(s=_s(1, 1), listening=True, since=SINCE, envelopes=9)])
    def test_closed_grammar_no_claims_about_delivery(self, kw):
        s = kw.pop("s")
        line = dm_line(s, **kw)
        assert line.startswith("DMs to this radio: ") and line.endswith(".")
        for banned in ("delivered", "cannot appear", "will appear", "is shown", "always"):
            assert banned not in line


# -- the wiring: the two copies reach the record from the real paths --------

from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

needs_pb = pytest.mark.skipif(not crypto_available(),
                              reason="meshtastic protobufs not installed")


@pytest.fixture
def fresh_reach(monkeypatch):
    r = DmReach()
    monkeypatch.setattr(dm_reach, "_REACH", r)
    return r


def _env(*, frm, to, pid, gateway, pki=False, channel="PKI", decoded=False):
    """The envelope AS UPLINKED. Default = the RECEIVER's own copy of a DM to
    it, measured live 2026-11-30 08:05 + 08:08 on two fleet boxes: topic
    ``e/PKI``, channel_id "PKI", variant encrypted, **pki_encrypted False**
    (firmware copies the packet before decoding sets the flag; Fable r4 I1).
    ``pki=True`` = a sender's / a relay's copy (measured True on both)."""
    from meshtastic.protobuf import mesh_pb2, mqtt_pb2
    pkt = mesh_pb2.MeshPacket()
    pkt.id, pkt.to = pid, to
    setattr(pkt, "from", frm)
    if decoded:
        pkt.decoded.portnum = 1
        pkt.decoded.payload = b"x"
    else:
        pkt.encrypted = b"\x99" * 24
    pkt.pki_encrypted = pki
    se = mqtt_pb2.ServiceEnvelope()
    se.packet.CopyFrom(pkt)
    se.channel_id = channel
    se.gateway_id = gateway
    return se.SerializeToString()


def _witness():
    from utils.dm_ack_witness import AckWitness
    w = AckWitness(mono_from_now=True)
    w.started(now=0)
    return w


@needs_pb
class TestWitnessWiring:
    def test_the_witness_records_a_sealed_dm(self, fresh_reach):
        w = _witness()
        w.observe(f"msh/2/e/PKI/{ME_ID}", _env(frm=P5, to=ME, pid=PID, gateway=ME_ID), now=10)
        assert w.snapshot(now=10)["counts"]["pki_skipped"] == 1
        assert _pf(fresh_reach.summary(ME, mono=10 + GRACE_S + 1)) == [(PID, P5)]

    def test_a_sealed_broadcast_is_not_a_dm(self, fresh_reach):
        _witness().observe(f"msh/2/e/PKI/{ME_ID}",
                           _env(frm=P5, to=0xFFFFFFFF, pid=PID, gateway=ME_ID), now=10)
        assert dict(fresh_reach._e) == {}

    def test_a_channel_keyed_directed_packet_is_not_sealed(self, fresh_reach):
        # r1 #6: the PKI gate pinned (the own-key leg owns these)
        _witness().observe(f"msh/2/e/LongFast/{ME_ID}",
                           _env(frm=P5, to=ME, pid=PID, gateway=ME_ID, pki=False,
                                channel="LongFast"), now=10)
        assert dict(fresh_reach._e) == {}

    def test_a_restart_is_a_new_epoch(self, fresh_reach):
        # r1 #4: "since" is the restart; the gap is never folded in
        w = _witness()
        w.observe(f"msh/2/e/PKI/{ME_ID}", _env(frm=P5, to=ME, pid=PID, gateway=ME_ID), now=10)
        w.stopped("MQTT disconnected")
        w.started(now=7200)
        s = fresh_reach.summary(ME, mono=9999)
        assert s["sealed"] == 0 and s["base_envelopes"] == 1

    def test_a_reach_fault_is_witnessed_not_swallowed(self, monkeypatch):
        class Boom:
            def note_sealed(self, *a, **k):
                raise RuntimeError("x")

            def reset(self, **k):
                raise RuntimeError("x")
        monkeypatch.setattr(dm_reach, "get_reach", lambda: Boom())
        w = _witness()                                   # reset fault: 1
        w.observe(f"msh/2/e/PKI/{ME_ID}", _env(frm=P5, to=ME, pid=PID, gateway=ME_ID), now=10)
        c = w.snapshot(now=10)["counts"]
        assert c["dm_reach_error"] == 2 and c["pki_skipped"] == 1


def _sub():
    from monitoring.mqtt_subscriber import create_local_subscriber
    return create_local_subscriber(ack_witness=True)


def _json(sub, topic, doc):
    """Through the REAL dispatch (``_on_message``), which catches handler
    faults -- the pre-existing text-handler crash on a non-dict payload
    (Fable r1 #12, recorded) happens AFTER the copy is recorded."""
    from types import SimpleNamespace
    sub._on_message(None, None, SimpleNamespace(topic=topic, payload=json.dumps(doc).encode()))


DOC = {"id": PID, "from": P5, "to": ME, "sender": ME_ID, "type": "text",
       "payload": {"text": "x"}}


class TestJsonWiring:
    def test_the_radios_readable_copy_is_recorded(self, fresh_reach):
        _json(_sub(), f"msh/2/json/PKI/{ME_ID}", DOC)
        fresh_reach.note_sealed(PID, P5, ME, ME, mono=0)
        s = fresh_reach.summary(ME, mono=10_000)
        assert (s["readable"], _pf(s)) == (1, [])

    def test_no_sender_falls_back_to_the_topic_gateway(self, fresh_reach):
        # r1 #3: a copy with no sender is still the topic's gateway's
        _json(_sub(), f"msh/2/json/PKI/{ME_ID}", {k: v for k, v in DOC.items() if k != "sender"})
        s = fresh_reach.summary(ME, mono=0)
        assert s["readable_only"] == 1 and s["own_json_last"] is not None

    @pytest.mark.parametrize("payload", ["0", "", {}, 0])
    def test_a_falsy_payload_is_still_a_copy(self, fresh_reach, payload):
        _json(_sub(), f"msh/2/json/PKI/{ME_ID}", dict(DOC, payload=payload))
        assert fresh_reach.summary(ME, mono=0)["readable_only"] == 1

    @pytest.mark.parametrize("topic,doc", [
        (f"msh/2/json/PKI/{ME_ID}", {k: v for k, v in DOC.items() if k != "payload"}),
        (f"msh/2/json/PKI/{ME_ID}", dict(DOC, type="")),            # header-only
        (f"msh/2/json/PKI/{ME_ID}", {k: v for k, v in DOC.items() if k != "type"}),
        (f"msh/2/json/LongFast/{ME_ID}", DOC),                      # not the PKI topic
    ])
    def test_not_a_readable_pki_copy(self, fresh_reach, topic, doc):
        _json(_sub(), topic, doc)
        assert dict(fresh_reach._e) == {}

    def test_a_json_leg_fault_is_counted(self, monkeypatch):
        monkeypatch.setattr(dm_reach, "get_reach", lambda: 1 / 0)
        sub = _sub()
        _json(sub, f"msh/2/json/PKI/{ME_ID}", DOC)
        assert sub._stats.get("dm_reach_error") == 2       # stamp + readable


# -- the consumer path: read_inbox -> dm_witness.dm_line ---------------------

@pytest.fixture
def inbox(tmp_path, monkeypatch, fresh_reach):
    from types import SimpleNamespace
    from unittest.mock import patch
    from commands import messaging
    from utils import dm_ack_witness, inbox_api, own_radio
    monkeypatch.setattr(messaging, "_get_db_path", lambda: tmp_path / "m.db")

    class W:
        def __init__(self, since=1.0, why="", envelopes=5):
            self.snap = {"witness": SimpleNamespace(since=since, why=why), "replies": [],
                         "tx": {}, "channels": {}, "tx_from": {},
                         "counts": {"envelopes": envelopes}}

        def snapshot(self, now=None):
            return self.snap

    def read(witness=None, own=ME):
        with patch("utils.message_listener.get_listener_status", return_value={}), \
             patch("utils.inbox_legs.load_sections", return_value=None), \
             patch.object(own_radio, "resolve_own",
                          return_value={"num": own, "source": "test"}), \
             patch.object(dm_ack_witness, "get_witness", return_value=witness or W()):
            return inbox_api.read_inbox()["dm_witness"]
    return SimpleNamespace(read=read, W=W, reach=fresh_reach, store=messaging)


class TestConsumerPath:
    def _sealed(self, inbox, pid=PID):
        inbox.reach.note_sealed(pid, P5, ME, ME, mono=time.monotonic() - GRACE_S - 5)

    def test_a_sealed_dm_with_no_row_is_counted_with_the_knob(self, inbox):
        self._sealed(inbox)
        w = inbox.read()
        assert w["dm_reach"]["sealed"] == 1
        assert "1 with no readable copy and no row in this inbox" in w["dm_line"]
        assert KNOB in w["dm_line"]

    def test_a_row_filed_by_another_leg_is_said(self, inbox):
        self._sealed(inbox)
        assert inbox.store.store_incoming(P5_ID, "hi", "meshtastic", to_id=ME_ID,
                                          packet_id=PID).success
        line = inbox.read()["dm_line"]
        assert "1 reached this inbox by another path" in line and KNOB not in line

    def test_a_row_from_another_sender_is_not_this_packet(self, inbox):
        self._sealed(inbox)
        inbox.store.store_incoming("!5f01371f", "hi", "meshtastic", to_id=ME_ID, packet_id=PID)
        assert "no row in this inbox" in inbox.read()["dm_line"]

    def test_unknown_own_id_is_unknown(self, inbox):
        self._sealed(inbox)
        line = inbox.read(own=None)["dm_line"]
        assert "has not read its radio's id" in line

    def test_a_stopped_witness_is_unknown_with_why(self, inbox):
        self._sealed(inbox)
        w = inbox.read(inbox.W(since=None, why="MQTT disconnected (rc=7)"))
        assert w["dm_line"] == "DMs to this radio: unknown here — MQTT disconnected (rc=7)."
        assert w["listening"] is False and w["acks_visible"] is False

    def test_this_epochs_envelopes_gate_blindness(self, inbox):
        inbox.reach.reset(base_envelopes=5)       # 5 lifetime, 0 this epoch
        assert "counted 0 encrypted" in inbox.read(inbox.W(envelopes=5))["dm_line"]

    def test_since_is_the_witness_start(self, inbox):
        from datetime import datetime
        self._sealed(inbox)
        t = time.time()               # today: the time alone
        want = datetime.fromtimestamp(t).strftime("%H:%M")
        assert f"since {want};" in inbox.read(inbox.W(since=t))["dm_line"]

    def test_a_store_fault_is_unknown_for_that_clause(self, inbox, monkeypatch):
        self._sealed(inbox)
        monkeypatch.setattr(inbox.store, "rows_with_packet_ids",
                            lambda p: (_ for _ in ()).throw(OSError("x")))
        line = inbox.read()["dm_line"]
        assert "in this inbox or not: unknown" in line and KNOB not in line

    def test_a_view_fault_is_unknown_for_this_line_only(self, inbox, monkeypatch):
        monkeypatch.setattr(dm_reach, "get_reach", lambda: 1 / 0)
        w = inbox.read()
        assert w["dm_line"] == "DMs to this radio: unknown here." and "line" in w


class TestConsumerPathR2:
    def _sealed(self, inbox, pid=PID):
        inbox.reach.note_sealed(pid, P5, ME, ME, mono=time.monotonic() - GRACE_S - 5)

    def test_a_header_only_own_copy_proves_json_on(self, inbox):
        # r2 #2: the real JSON path stamps the own radio even with no payload
        self._sealed(inbox)
        _json(_sub(), f"msh/2/json/PKI/{ME_ID}", dict(DOC, type=""))
        line = inbox.read()["dm_line"]
        assert KNOB not in line and "cause is not measured" in line

    def test_a_pruned_row_with_json_on_never_blames_the_knob(self, inbox):
        # r2 #3: no row (pruned/cleared) beside JSON evidence -> not measured
        self._sealed(inbox)
        inbox.reach.note_json(ME)
        line = inbox.read()["dm_line"]
        assert "no row in this inbox" in line and KNOB not in line

    @pytest.mark.parametrize("from_id", ["!B03DA894", str(P5), f" {P5} "])
    def test_store_rows_match_every_id_spelling(self, inbox, from_id):
        # r2 #7 + the case-insensitive mutant
        self._sealed(inbox)
        inbox.store.store_incoming(from_id, "hi", "meshtastic", to_id=ME_ID, packet_id=PID)
        assert "1 reached this inbox by another path" in inbox.read()["dm_line"]

    def test_a_base_past_the_lifetime_count_is_unknown(self, inbox):
        inbox.reach.reset(base_envelopes=50)
        line = inbox.read(inbox.W(envelopes=5))["dm_line"]
        assert "envelope count is unreadable" in line

    def test_an_old_epoch_carries_its_date(self, inbox):
        from datetime import datetime
        t = 1_795_000_000.0          # 2026-11-17: not today
        want = datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
        assert f"since {want};" in inbox.read(inbox.W(since=t))["dm_line"]


class TestConsumerPathR3:
    def _sealed(self, inbox, pid=PID):
        inbox.reach.note_sealed(pid, P5, ME, ME, mono=time.monotonic() - GRACE_S - 5)

    def test_any_own_json_topic_after_the_dm_proves_json_on(self, inbox):
        # r3 #2 (M5b): a LongFast telemetry JSON, real handler, not PKI
        self._sealed(inbox)
        _json(_sub(), f"msh/2/json/LongFast/{ME_ID}",
              {"type": "telemetry", "from": ME, "sender": ME_ID, "payload": {}})
        line = inbox.read()["dm_line"]
        assert KNOB not in line and "cause is not measured" in line

    def test_an_unparseable_own_json_still_stamps(self, inbox):
        # r3 #4: published is published, parsed or not
        from types import SimpleNamespace
        self._sealed(inbox)
        _sub()._on_message(None, None, SimpleNamespace(
            topic=f"msh/2/json/LongFast/{ME_ID}", payload=b"\xff\xfe not json"))
        assert KNOB not in inbox.read()["dm_line"]

    def test_the_topic_gateway_decides_never_the_sender_field(self, inbox):
        # r3 #6 / M12: one rule -- the publishing topic
        self._sealed(inbox)
        _json(_sub(), f"msh/2/json/LongFast/{ME_ID}",
              {"type": "telemetry", "from": ME, "sender": "gw-alias", "payload": {}})
        assert KNOB not in inbox.read()["dm_line"]
        r = inbox.reach
        r.reset()
        self._sealed(inbox)
        _json(_sub(), f"msh/2/json/LongFast/{P5_ID}",
              {"type": "telemetry", "from": ME, "sender": ME_ID, "payload": {}})
        assert KNOB in inbox.read()["dm_line"]

    def test_downlink_topics_are_not_dm_records(self, inbox):
        # r3 #5: "msh/2/json/mqtt/" -- no node gateway; never "ids not counted"
        _json(_sub(), "msh/2/json/mqtt/", {"type": "sendtext", "payload": "x"})
        s = inbox.read()["dm_reach"]
        assert s["ignored"] == 0 and s["json_unusable"] == 1

    def test_a_negative_base_is_unknown(self, inbox):
        # r3 #7 / M7
        inbox.reach.reset(base_envelopes=-1)
        assert "envelope count is unreadable" in inbox.read(inbox.W(envelopes=5))["dm_line"]

    def test_only_the_senders_copy_is_not_readable_only(self, inbox):
        # r3 #7 / M14: a to-own record with neither own stamp
        inbox.reach.note_readable(PID, P5, ME, P5)
        inbox.reach.note_sealed(PID + 1, P5, ME, OTHER)
        s = inbox.read()["dm_reach"]
        assert (s["sealed"], s["readable"], s["readable_only"]) == (0, 0, 0)

    def test_witness_faults_reach_the_line(self, inbox):
        w = inbox.W()
        w.snap["counts"]["dm_reach_error"] = 3
        assert "3 fault(s) recording DMs here" in inbox.read(w)["dm_line"]


@needs_pb
class TestLiveEnvelopeShapes:
    """r4 I1/I2 from the 11-30 live drill, through the real witness."""

    @pytest.mark.parametrize("flag", [False, True])
    def test_a_pki_topic_dm_to_own_is_sealed_whatever_the_flag(self, fresh_reach, flag):
        w = _witness()
        w.observe(f"msh/2/e/PKI/{ME_ID}",
                  _env(frm=P5, to=ME, pid=PID, gateway=ME_ID, pki=flag), now=10)
        assert _pf(fresh_reach.summary(ME, mono=10 + GRACE_S + 1)) == [(PID, P5)]
        c = w.snapshot(now=10)["counts"]
        assert c["pki_skipped"] == 1 and c["decrypt_failed"] == 0   # never tried

    def test_a_decoded_pki_envelope_is_plain_never_sealed(self, fresh_reach):
        # r4 I2: MQTT encryption off on the radio -> the DM is on the broker
        # in plain; never "sealed", never the knob's privacy cost
        w = _witness()
        w.observe(f"msh/2/e/PKI/{ME_ID}",
                  _env(frm=P5, to=ME, pid=PID, gateway=ME_ID, decoded=True), now=10)
        s = fresh_reach.summary(ME, mono=10 + GRACE_S + 1)
        assert s["sealed"] == 0 and s["plain"] == 1 and _pf(s) == []

    def test_the_plain_count_is_said_as_the_privacy_fact_it_is(self):
        line = dm_line(_s(0, 0, plain=2), listening=True, envelopes=9)
        assert "2 arrived on the PKI topic decoded" in line
        assert "plain text" in line and KNOB not in line


class TestR4Folds:
    def test_the_LAST_drop_time_is_kept(self):
        # r4 I4 (M16): an early drop, then a later crowd-out of the own stamp
        r = _r()
        for g in range(GW_CAP + 1):                 # early drop at mono 1
            r.note_json(g + 1000, mono=1)
        r.note_json(ME, mono=100)
        for g in range(GW_CAP):                     # own crowded out at 200+
            r.note_json(g + 5000, mono=200 + g)
        assert ME not in r._json_last
        assert dm_reach.json_absent(r.summary(ME, mono=300), 150 + GRACE_S) is None

    def test_a_json_leg_fault_reaches_the_line_counter(self, monkeypatch):
        # r4 I3: the decoder's fault lands where the inbox line reads
        from utils import dm_ack_witness
        w = dm_ack_witness.AckWitness()
        monkeypatch.setattr(dm_ack_witness, "get_witness", lambda: w)
        monkeypatch.setattr(dm_reach, "get_reach", lambda: 1 / 0)
        _json(_sub(), f"msh/2/json/LongFast/{ME_ID}", {"type": "", "from": ME})
        assert w.snapshot()["counts"]["dm_reach_error"] == 1

    def test_one_pki_topic_name(self):
        from utils import dm_ack_witness, inbox_api
        assert inbox_api.PKI_TOPIC == dm_ack_witness.PKI_CHANNEL == "PKI"


class TestR5Folds:
    def test_the_knob_is_scoped_to_texts(self):
        # r5 #1: a sealed telemetry/admin request never gets a row either way
        line = dm_line(_s(2, 0, U2), listening=True, envelopes=9, missing=U2)
        assert f"if they were texts, {KNOB}" in line
        assert "a packet that is not a text (a telemetry or admin request) gets no row " \
               "either way" in line

    def test_another_gateways_decoded_copy_is_not_this_radios(self):
        # r5 #4 (mutant): "the radio's MQTT encryption is off" is about OUR radio
        r = _r()
        r.note_plain(PID, P5, ME, OTHER, mono=0)
        s = r.summary(ME, mono=100)
        assert (s["plain"], s["plain_ids"]) == (0, [])
        r.note_plain(PID, P5, ME, ME, mono=0)
        s = r.summary(ME, mono=100)
        assert (s["plain"], s["plain_ids"]) == (1, [(PID, P5)])

    @pytest.mark.parametrize("pm,want", [(None, "(in this inbox or not: unknown — "),
                                          (1, "1 of them with no row in this inbox")])
    def test_plain_rows_are_said(self, pm, want):
        line = dm_line(_s(0, 0, plain=1), listening=True, envelopes=9, plain_missing=pm)
        assert want in line
        assert "no row" not in dm_line(_s(0, 0, plain=1), listening=True, envelopes=9,
                                       plain_missing=0)

    def test_pki_is_never_listed_as_an_untested_channel(self):
        # r5 #5 (mutant): the PKI topic is never a channel-key verdict
        from types import SimpleNamespace
        from utils import inbox_api
        snap = {"witness": SimpleNamespace(since=1.0, why=""), "counts": {"envelopes": 3},
                "channels": {"PKI": 10.0, "LongFast": 10.0}, "replies": [], "tx": {},
                "tx_from": {}}
        _, _, untested = inbox_api._key_states(snap, 20.0)
        assert "PKI" not in untested and "LongFast" in untested


class TestConsumerPathR5:
    def test_a_plain_dm_with_no_row_is_said_end_to_end(self, inbox):
        inbox.reach.note_plain(PID, P5, ME, ME)
        line = inbox.read()["dm_line"]
        assert "plain text" in line and "1 of them with no row in this inbox" in line
        inbox.store.store_incoming(P5_ID, "hi", "meshtastic", to_id=ME_ID, packet_id=PID)
        assert "no row" not in inbox.read()["dm_line"]


def _store_fault(inbox, monkeypatch):
    monkeypatch.setattr(inbox.store, "rows_with_packet_ids",
                        lambda p: (_ for _ in ()).throw(OSError("x")))


class TestStoreFaultR6Nits:
    """Slice 2 r6 N1 + N2: a store that cannot be read is UNKNOWN for the
    plain clause too, with the reason -- never a count, never a bare unknown."""

    def test_n1_plain_only_store_fault_is_unknown_never_a_count(self, inbox, monkeypatch):
        # N1 (mutant survived r6): plain_missing must stay None on a store error
        inbox.reach.note_plain(PID, P5, ME, ME)
        _store_fault(inbox, monkeypatch)
        line = inbox.read()["dm_line"]
        assert "plain text" in line and "in this inbox or not: unknown" in line
        assert "no row in this inbox" not in line

    def test_n2_plain_only_store_fault_says_why(self, inbox, monkeypatch):
        # N2: the plain-only path had no other clause to carry the reason
        inbox.reach.note_plain(PID, P5, ME, ME)
        _store_fault(inbox, monkeypatch)
        assert "the inbox store could not be read (OSError)" in inbox.read()["dm_line"]

    def test_n2_line_says_the_reason_or_its_absence(self):
        line = dm_line(_s(0, 0, plain=1), listening=True, envelopes=9,
                       plain_missing=None, store_why="the inbox store could not be read (OSError)")
        assert "(in this inbox or not: unknown — the inbox store could not be read (OSError))" in line
        line = dm_line(_s(0, 0, plain=1), listening=True, envelopes=9, plain_missing=None)
        assert "(in this inbox or not: unknown — the store could not say)" in line

    def test_sealed_and_plain_store_fault_both_unknown(self, inbox, monkeypatch):
        inbox.reach.note_sealed(PID, P5, ME, ME, mono=time.monotonic() - GRACE_S - 5)
        inbox.reach.note_plain(PID + 1, P5, ME, ME)
        _store_fault(inbox, monkeypatch)
        line = inbox.read()["dm_line"]
        assert line.count("in this inbox or not: unknown") == 2
        assert "no row in this inbox" not in line and KNOB not in line


class TestConsumerPathR4:
    def test_a_readable_copy_is_the_topics_gateways_not_the_sender_fields(self, inbox):
        # r4 I4 (M13): one rule for stamps AND readable copies
        inbox.reach.note_sealed(PID, P5, ME, ME, mono=time.monotonic() - GRACE_S - 5)
        _json(_sub(), f"msh/2/json/PKI/{ME_ID}", dict(DOC, sender=P5_ID))
        assert inbox.read()["dm_reach"]["readable"] == 1


@needs_pb
class TestEpochR2:
    def test_a_repeat_start_never_wipes_the_epoch(self, fresh_reach):
        w = _witness()
        w.observe(f"msh/2/e/PKI/{ME_ID}", _env(frm=P5, to=ME, pid=PID, gateway=ME_ID), now=10)
        w.started(now=20)                          # still live: same epoch
        assert fresh_reach.summary(ME, mono=99)["sealed"] == 1


class TestSurfaces:
    def test_tui_shows_the_line_or_unknown(self):
        from launcher_tui.handlers.messaging import dm_delivery_lines
        doc = {"state": "ok", "threads": [],
               "dm_witness": {"line": "DM acks: x", "dm_line": "DMs to this radio: y."}}
        assert "DMs to this radio: y." in dm_delivery_lines((doc, None))
        doc["dm_witness"].pop("dm_line")
        assert any(l.startswith("DMs to this radio: UNKNOWN")
                   for l in dm_delivery_lines((doc, None)))

    def test_web_page_renders_the_server_line(self):
        page = open(os.path.join(os.path.dirname(__file__), "..", "web", "inbox.html")).read()
        assert "if (res.j.dm_witness && res.j.dm_witness.dm_line) " \
               "blindBits.push(res.j.dm_witness.dm_line);" in page
