"""BIC-2: the ack witness's per-channel key state is MEASURED, three-state.

Measured on a fleet box 2026-11-28: 290 envelopes, 269 broadcasts. ``observe()``
returned on a broadcast BEFORE trying any key, so a channel could only be
proven readable by a DIRECTED packet; on a quiet box the regional primary (which the
default key opened, 1/1 + 1/1 broadcasts) read "seen but unreadable (key not
held)" -- a cause nothing measured (hfm #2).

Three states, each from evidence:
  visible        -- a directed packet opened, or >= BCAST_PROOF_N distinct
                    broadcasts opened with a KNOWN portnum (a wrong key
                    "opens" ~5e-6 of packets with a known portnum, measured
                    offline 11-28 over 1e6; two together ~never);
  key not held   -- the key was TRIED here and nothing proved it;
  not yet tested -- seen, but nothing the key could be tried on (or too few
                    opens to prove it). Never "key not held".
"""

import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.dirname(__file__))

from test_dm_ack_witness import ME, P5, T0, _env, _live  # noqa: E402

from utils import dm_ack_witness, inbox_api  # noqa: E402
from utils.dm_ack_witness import BCAST_PROOF_N, COUNTERS  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

pytestmark = pytest.mark.skipif(
    not crypto_available(),
    reason="meshtastic protobufs / cryptography not installed (minimal-deps)")

BCAST = 0xFFFFFFFF
CUSTOM = base64.b64encode(bytes(range(16))).decode()
#: broadcasts are key-tested at most once per channel per K seconds (r1)
K = getattr(dm_ack_witness, "KEY_TEST_EVERY_S", 5.0)


def _bcast(pid, channel, key_b64=None, portnum=3):
    kw = {} if key_b64 is None else {"key_b64": key_b64}
    return _env(frm=P5, to=BCAST, pid=pid, portnum=portnum, channel=channel,
                gateway="!b03da894", **kw)


def _wline(w, now):
    return inbox_api._witness_line(w.snapshot(now=now), now, 0)


class TestWitnessKeyEvidence:

    def test_default_keyed_broadcasts_prove_the_channel(self):
        w = _live()
        for i in range(BCAST_PROOF_N):
            w.observe("msh/2/e/Regional/!b03da894", _bcast(0x100 + i, "Regional"),
                      now=T0 + i * K)
        out = _wline(w, T0 + BCAST_PROOF_N * K)
        assert out["channels"] == ["Regional"]
        assert "Regional" not in out["unreadable"]
        assert "key not held" not in out["line"]

    def test_a_broadcast_is_still_never_a_reply_or_a_copy(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=BCAST, pid=0x9, portnum=5, request_id=0x77,
                            gateway="!b03da894"), now=T0)
        s = w.snapshot(now=T0)
        assert s["replies"] == [] and s["tx"] == {} and s["tx_from"] == {}
        assert s["counts"]["broadcast"] == 1 and s["counts"]["broadcast_opened"] == 1
        assert s["counts"]["decrypted"] == 0      # directed-only, as before

    def test_one_broadcast_open_is_not_proof_and_not_key_not_held(self):
        w = _live()
        w.observe("t", _bcast(0x100, "Regional"), now=T0)
        out = _wline(w, T0 + 1)
        assert out["channels"] == [] and out["unreadable"] == []
        assert out["untested"] == ["Regional"]
        assert "key not held" not in out["line"]
        assert "not yet tested here: Regional" in out["line"]

    def test_the_same_packet_twice_is_one_proof_not_two(self):
        w = _live()
        p = _bcast(0x100, "Regional")
        w.observe("a", p, now=T0)
        w.observe("b", p, now=T0 + K)          # another gateway's copy
        assert _wline(w, T0 + 2 * K)["channels"] == []

    def test_custom_keyed_broadcasts_are_key_not_held(self):
        w = _live()
        for i in range(4):
            w.observe("t", _bcast(0x200 + i, "meshforge", key_b64=CUSTOM), now=T0 + i * K)
        out = _wline(w, T0 + 4 * K)
        assert out["unreadable"] == ["meshforge"] and out["channels"] == []
        assert "seen but unreadable (key not held): meshforge" in out["line"]
        assert w.snapshot(now=T0 + 4 * K)["counts"]["broadcast_unopened"] == 4

    def test_seen_with_nothing_to_try_is_untested(self):
        w = _live()
        w.observe("t", b"\xff\x00garbage", now=T0)   # no channel, unparseable
        w.observe("msh/2/e/Quiet/!b03da894",
                  _env(frm=P5, to=ME, pid=0x31, portnum=1, pki=True, channel="Quiet"),
                  now=T0)
        out = _wline(w, T0 + 1)
        assert out["untested"] == ["Quiet"] and out["unreadable"] == []
        assert "key not held" not in out["line"]

    def test_counters_stay_a_closed_vocabulary(self):
        assert {"broadcast_opened", "broadcast_unopened"} <= set(COUNTERS)
        assert set(_live().snapshot(now=T0)["counts"]) == set(COUNTERS)


class TestUnknownPortnumNeverProves:

    def test_an_open_with_an_unknown_portnum_is_no_proof(self):
        w = _live()
        for i in range(BCAST_PROOF_N + 2):
            w.observe("t", _bcast(0x300 + i, "Odd", portnum=99), now=T0 + i * K)
        out = _wline(w, T0 + 9 * K)
        assert out["channels"] == [] and "Odd" in out["untested"]


class TestRowDetail:

    def test_hand_built_snapshot_without_failed_never_says_key_not_held(self):
        from utils.dm_delivery import Witness
        snap = {"witness": Witness(T0 - 60), "replies": [], "tx": {}, "tx_from": {},
                "channels": {"Secret": T0}, "decrypted": {}, "counts": {}}
        out = inbox_api._witness_line(snap, T0 + 1, 0)
        assert "key not held" not in out["line"] and out["untested"] == ["Secret"]


# --- review r1 (35dcbd79) folds, red first -----------------------------------

from test_inbox_dm_delivery import tmp_db  # noqa: E402,F401  (fixture)

def _bare(channel, *, to=BCAST, pid=0x41):
    """An envelope whose packet carries NO ciphertext and no decoded body --
    nothing a key could be tried on."""
    from meshtastic.protobuf import mesh_pb2, mqtt_pb2
    pkt = mesh_pb2.MeshPacket()
    pkt.id, pkt.to = pid, to
    setattr(pkt, "from", P5)
    se = mqtt_pb2.ServiceEnvelope()
    se.packet.CopyFrom(pkt)
    se.channel_id, se.gateway_id = channel, "!b03da894"
    return se.SerializeToString()


class TestR1MixedEvidence:
    """r1 #1: a channel NAME is not a key -- an open beside a failure is
    mixed evidence, never "key not held"."""

    def test_one_open_beside_a_failure_is_untested(self):
        w = _live()
        w.observe("t", _bcast(0x500, "Regional"), now=T0)
        w.observe("t", _bcast(0x501, "Regional", key_b64=CUSTOM), now=T0 + K)
        out = _wline(w, T0 + 2 * K)
        assert out["unreadable"] == [] and out["untested"] == ["Regional"]
        assert "key not held" not in out["line"]

    def test_a_directed_open_beside_a_directed_failure_is_visible(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x61, portnum=1, channel="Mix",
                            gateway="!b03da894"), now=T0)
        w.observe("t", _env(frm=P5, to=ME, pid=0x62, portnum=1, channel="Mix",
                            key_b64=CUSTOM, gateway="!b03da894"), now=T0 + 1)
        out = _wline(w, T0 + 2)
        assert out["channels"] == ["Mix"] and out["unreadable"] == []


class TestR1NothingTriedIsNotAFailure:
    """r1 #2: only a key that was TRIED and failed stamps a failure."""

    def test_a_broadcast_with_no_ciphertext_is_untried(self):
        w = _live()
        w.observe("t", _bare("Empty"), now=T0)
        s = w.snapshot(now=T0 + 1)
        assert s["counts"]["key_untried"] == 1 and s["counts"]["broadcast_unopened"] == 0
        out = _wline(w, T0 + 1)
        assert out["unreadable"] == [] and out["untested"] == ["Empty"]

    def test_a_directed_packet_with_no_ciphertext_is_untried(self):
        w = _live()
        w.observe("t", _bare("Empty", to=ME, pid=0x42), now=T0)
        s = w.snapshot(now=T0 + 1)
        assert s["counts"]["key_untried"] == 1 and s["counts"]["decrypt_failed"] == 0
        assert _wline(w, T0 + 1)["unreadable"] == []

    def test_the_decoder_names_why(self):
        from utils.meshtastic_se_crypto import (
            NO_KEY_OPENED, WHY_NOT_TRIED, decode_service_envelope_why)
        assert decode_service_envelope_why(_bare("Empty"))[1] == "no_ciphertext"
        assert decode_service_envelope_why(
            _bcast(0x43, "x", key_b64=CUSTOM))[1] == NO_KEY_OPENED
        assert decode_service_envelope_why(b"\xff\x00garbage")[1] in WHY_NOT_TRIED
        assert NO_KEY_OPENED not in WHY_NOT_TRIED


class TestR1PortnumTable:
    """r1 #3 + #4: the table is built once; its absence is counted."""

    def test_an_unavailable_table_is_counted_and_proves_nothing(self):
        from unittest.mock import patch
        w = _live()
        with patch.object(dm_ack_witness, "_KNOWN_PORTNUMS", None, create=True):
            for i in range(3):
                w.observe("t", _bcast(0x600 + i, "Regional"), now=T0 + i * K)
        s = w.snapshot(now=T0 + 3 * K)
        assert s["counts"]["portnum_check_error"] == 3
        assert _wline(w, T0 + 3 * K)["channels"] == []

    def test_observe_never_rebuilds_the_table(self):
        from unittest.mock import patch
        from meshtastic.protobuf import portnums_pb2
        w = _live()
        with patch.object(portnums_pb2.PortNum, "values",
                          side_effect=AssertionError("rebuilt per packet")):
            for i in range(BCAST_PROOF_N):
                w.observe("t", _bcast(0x700 + i, "Regional"), now=T0 + i * K)
        assert _wline(w, T0 + BCAST_PROOF_N * K)["channels"] == ["Regional"]


class TestR1Sampling:
    """r1 #4: a busy broker pays one key test per channel per K seconds."""

    def test_a_burst_is_sampled_and_the_skips_counted(self):
        w = _live()
        for i in range(10):
            w.observe("t", _bcast(0x800 + i, "Busy"), now=T0 + i * 0.1)
        c = w.snapshot(now=T0 + 1)["counts"]
        assert c["broadcast_opened"] == 1 and c["broadcast_sampled_out"] == 9
        assert c["broadcast"] == 10

    def test_a_clock_step_back_tests_again(self):
        w = _live()
        w.observe("t", _bcast(0x900, "Back"), now=T0 + 100)
        w.observe("t", _bcast(0x901, "Back"), now=T0)          # clock went back
        assert w.snapshot(now=T0)["counts"]["broadcast_opened"] == 2


class TestR1Bounded:

    def test_per_channel_maps_are_capped(self):
        cap = getattr(dm_ack_witness, "CHANNEL_CAP", 256)
        w = _live()
        for i in range(cap + 40):
            w.observe("t", _bcast(0xA00 + i, f"c{i}", key_b64=CUSTOM), now=T0 + i)
        s = w.snapshot(now=T0 + cap + 41)
        assert len(s["channels"]) <= cap and len(s["failed"]) <= cap
        assert f"c{cap + 39}" in s["channels"]                  # newest kept


class TestR1Wording:

    def test_the_decode_fault_cause_is_said_once(self):
        from utils.dm_delivery import Witness
        snap = {"witness": Witness(T0 - 60), "replies": [], "tx": {}, "tx_from": {},
                "channels": {"Quiet": T0}, "decrypted": {}, "counts": {"decode_error": 1}}
        line = inbox_api._witness_line(snap, T0 + 1, 0)["line"]
        assert line.count("decode fault(s) seen") == 1
        assert "not yet tested here: Quiet" in line


class TestR1RowDetail:
    """r1 nit: the per-row untested clause, through the real reader."""

    def test_an_untested_channel_is_named_on_a_no_ack_row_never_while_waiting(
            self, tmp_db):
        from test_inbox_dm_delivery import StubWitness, _dm, _read, _sent
        from utils.dm_delivery import WAITING_S
        mid = _dm()
        t = _sent(mid)
        w = StubWitness(since=t - 60, channels={"Quiet": t})
        w.snap["decrypted"] = {}
        _, msgs, _ = _read(t + WAITING_S + 5, w)
        assert "acks on Quiet cannot be checked yet" in msgs[mid]["delivery"]["detail"]
        _, msgs, _ = _read(t + 1, w)
        assert "cannot be checked yet" not in msgs[mid]["delivery"]["detail"]
