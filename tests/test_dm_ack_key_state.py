"""BIC-2: the ack witness's per-channel key state is MEASURED, three-state.

Measured on a fleet box 2026-11-28: 290 envelopes, 269 broadcasts. ``observe()``
returned on a broadcast BEFORE trying any key, so a channel could only be
proven readable by a DIRECTED packet; on a quiet box the regional primary (which the
default key opened, 1/1 + 1/1 broadcasts) read "seen but unreadable (key not
held)" -- a cause nothing measured (hfm #2).

Three states, each from evidence:
  visible        -- a directed packet opened, or >= BCAST_PROOF_N distinct
                    broadcasts opened with a KNOWN portnum (a wrong key
                    "opens" ~5e-5 of 12-byte packets with a known portnum,
                    r5 measured 11-28; two together ~never);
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
from utils.dm_ack_witness import BCAST_PROOF_N, COUNTERS, AckWitness  # noqa: E402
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


# --- review r2 (Fable by running, 9a01249b) folds, red first ----------------

def _directed(pid, channel, key_b64=None):
    kw = {} if key_b64 is None else {"key_b64": key_b64}
    return _env(frm=P5, to=ME, pid=pid, portnum=1, channel=channel,
                gateway="!b03da894", **kw)


def _cap_n():
    return getattr(dm_ack_witness, "CHANNEL_CAP", 256)


class TestR2OneRecordPerChannel:
    """r2 #1 (CONFIRMED by the reviewer): maps capped apart lost a proof and
    kept a failure -> a false "key not held", uncounted."""

    def test_sequence_a_directed_never_reads_key_not_held(self):
        w = _live()
        w.observe("t", _directed(0x1001, "X"), now=T0 + 1)
        w.observe("t", _directed(0x1002, "X", CUSTOM), now=T0 + 2)
        for i in range(_cap_n()):
            w.observe("t", _directed(0x2000 + i, f"o{i}"), now=T0 + 3 + i * 0.01)
        w.observe("t", _directed(0x1003, "X", CUSTOM), now=T0 + 11)
        out = _wline(w, T0 + 12)
        assert "X" not in out["unreadable"]
        assert w.snapshot(now=T0 + 12)["counts"]["channel_evicted"] >= 1

    def test_sequence_b_broadcast_mixed_never_reads_key_not_held(self):
        w = _live()
        w.observe("t", _bcast(0x3001, "M"), now=T0)
        w.observe("t", _bcast(0x3002, "M", key_b64=CUSTOM), now=T0 + K)
        for i in range(_cap_n()):
            w.observe("t", _bcast(0x4000 + i, f"b{i}"), now=T0 + 2 * K + i * 0.01)
        w.observe("t", _bcast(0x3003, "M", key_b64=CUSTOM), now=T0 + 4 * K)
        assert "M" not in _wline(w, T0 + 5 * K)["unreadable"]

    def test_a_record_born_long_after_an_eviction_can_say_key_not_held(self):
        w = _live()
        for i in range(_cap_n() + 1):
            w.observe("t", _directed(0x5000 + i, f"e{i}"), now=T0 + i * 0.01)
        later = T0 + getattr(dm_ack_witness, "KEY_EVIDENCE_WINDOW_S", 1800) + 10
        w.observe("t", _directed(0x5900, "Late", CUSTOM), now=later)
        assert _wline(w, later + 1)["unreadable"] == ["Late"]

    def test_the_evidence_windows_are_one_number(self):
        assert dm_ack_witness.KEY_EVIDENCE_WINDOW_S == inbox_api.DM_CHANNELS_RECENT_S


class TestR2ClockBack:
    """r2 #3 -> r3 seam: key evidence is MONOTONIC. A wall step either way
    moves neither a proof nor a failure (hfm #6). ``now`` = wall, ``mono`` =
    the monotonic reading, given apart."""

    def _w(self, w, wall, mono):
        return inbox_api._witness_line(w.snapshot(now=wall, mono=mono), wall, 0)

    def test_a_fresh_proof_survives_a_wall_step_back(self):
        w = _live()
        M = 5000.0
        for i in range(BCAST_PROOF_N):
            w.observe("t", _bcast(0x6000 + i, "F"), now=T0 + 3 * 3600 + i * K, mono=M + i * K)
        for i in range(5):    # wall stepped back 2 h; real time moved on
            w.observe("t", _bcast(0x6100 + i, "F", key_b64=CUSTOM),
                      now=T0 + 3600 + i * K, mono=M + (2 + i) * K)
        out = self._w(w, T0 + 3600 + 300, M + 8 * K)
        assert out["channels"] == ["F"] and out["unreadable"] == []

    def test_a_proof_older_than_the_window_in_real_time_is_not_visible(self):
        w = _live()
        M = 5000.0
        for i in range(BCAST_PROOF_N):
            w.observe("t", _bcast(0x6200 + i, "G"), now=T0 + i * K, mono=M + i * K)
        win = inbox_api.DM_CHANNELS_RECENT_S
        # the wall clock says 1 s later; real time says the window passed
        out = self._w(w, T0 + K + 1, M + K + win + 1)
        assert "G" not in out["channels"]


class TestR3Monotonic:
    """r3 #1 (important, CONFIRMED) + #2 (pre_existing): one foreign-key
    packet after a wall step must never read "key not held"."""

    def _w(self, w, wall, mono):
        return inbox_api._witness_line(w.snapshot(now=wall, mono=mono), wall, 0)

    def test_step_back_then_one_failure_is_not_key_not_held(self):
        w = _live()
        w.observe("t", _directed(0x8001, "X"), now=T0 + 1000, mono=100.0)
        w.observe("t", _directed(0x8002, "X", CUSTOM), now=T0 + 5, mono=105.0)
        out = self._w(w, T0 + 5, 106.0)
        assert "X" not in out["unreadable"] and out["channels"] == ["X"]

    def test_step_forward_then_one_failure_is_not_key_not_held(self):
        w = _live()
        w.observe("t", _directed(0x8101, "Y"), now=T0, mono=100.0)
        w.observe("t", _directed(0x8102, "Y", CUSTOM), now=T0 + 3605, mono=105.0)
        out = self._w(w, T0 + 3606, 106.0)
        assert "Y" not in out["unreadable"] and out["channels"] == ["Y"]

    def test_production_default_reads_the_monotonic_clock(self):
        from unittest.mock import patch
        w = _live()
        with patch.object(dm_ack_witness.time, "monotonic", return_value=100.0), \
             patch.object(dm_ack_witness.time, "time", return_value=T0 + 9999):
            w.observe("t", _directed(0x8201, "P"))
        with patch.object(dm_ack_witness.time, "monotonic", return_value=101.0), \
             patch.object(dm_ack_witness.time, "time", return_value=T0):
            snap = w.snapshot()
        assert snap["decrypted"]["P"] == T0 - 1.0      # 1 s old, whatever the wall said


    def test_the_production_call_shape_lists_a_fresh_channel(self):
        """inbox_api calls snapshot(now=time.time()) against stamps taken with
        no clock argument: the fold's first cut read that wall `now` as a
        monotonic reading and the page went BLIND (caught by a live drill)."""
        import time as _t
        w = AckWitness()
        w.started()
        for i in range(BCAST_PROOF_N):
            w.observe("t", _bcast(0x8F00 + i, "Live"), mono=_t.monotonic() - (BCAST_PROOF_N - i) * K)
        w.observe("t", _directed(0x8F10, "Dir"))
        now = _t.time()
        out = inbox_api._witness_line(w.snapshot(now=now), now, 0)
        assert "Live" in out["channels"] and "Dir" in out["channels"]


class TestR3DirectedProof:
    """r3 #3: a single directed open proves the key only with a known portnum."""

    def test_an_unknown_portnum_directed_open_proves_nothing(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x8301, portnum=99, channel="U",
                            gateway="!b03da894"), now=T0)
        s = w.snapshot(now=T0 + 1)
        assert s["counts"]["decrypted"] == 1          # the ack path counted it
        assert _wline(w, T0 + 1)["channels"] == []

    def test_a_directed_ack_is_still_recorded(self):
        w = _live()
        w.observe("t", _env(frm=P5, to=ME, pid=0x8302, request_id=0x77, channel="U",
                            gateway="!b03da894"), now=T0)
        (r,) = w.snapshot(now=T0 + 1)["replies"]
        assert r.request_id == 0x77
        assert _wline(w, T0 + 1)["channels"] == ["U"]   # ROUTING is a known portnum


class TestR3Reasons:
    """r3 #4: an untested channel says its REAL reason."""

    def test_evicted_evidence_is_named_with_the_count(self):
        w = _live()
        w.observe("t", _directed(0x8401, "X"), now=T0)
        for i in range(_cap_n()):
            w.observe("t", _directed(0x8500 + i, f"o{i}"), now=T0 + 1 + i * 0.01)
        w.observe("t", _directed(0x8402, "X", CUSTOM), now=T0 + 30)
        line = _wline(w, T0 + 31)["line"]
        assert "X" in _wline(w, T0 + 31)["untested"]
        assert "may have been dropped" in line and "evicted for room" in line

    def test_mixed_evidence_is_named(self):
        w = _live()
        w.observe("t", _bcast(0x8601, "M2"), now=T0)
        w.observe("t", _bcast(0x8602, "M2", key_b64=CUSTOM), now=T0 + K)
        assert "two keys under one name" in _wline(w, T0 + 2 * K)["line"]

    def test_nothing_tried_keeps_the_plain_reason(self):
        w = _live()
        w.observe("msh/2/e/Q/!b03da894",
                  _env(frm=P5, to=ME, pid=0x8701, portnum=1, pki=True, channel="Q"), now=T0)
        assert f"not yet tested here: Q ({inbox_api.UNTESTED_WHY})" in _wline(w, T0 + 1)["line"]


class TestR3MutantGaps:
    """r3 #7: behaviour-changing survivors."""

    def test_a_recently_seen_channel_survives_churn_lru_not_fifo(self):
        w = _live()
        w.observe("t", _directed(0x8801, "Keep"), now=T0)
        for i in range(_cap_n() - 1):
            w.observe("t", _directed(0x9000 + i, f"a{i}"), now=T0 + 1 + i * 0.01)
        w.observe("t", _directed(0x8802, "Keep"), now=T0 + 10)       # touched again
        for i in range(5):
            w.observe("t", _directed(0x9500 + i, f"z{i}"), now=T0 + 11 + i * 0.01)
        assert "Keep" in w.snapshot(now=T0 + 12)["channels"]

    def test_broadcast_proofs_per_channel_are_bounded(self):
        w = _live()
        for i in range(BCAST_PROOF_N + 5):
            w.observe("t", _bcast(0x9600 + i, "B"), now=T0 + i * K)
        assert len(w.snapshot(now=T0 + 9 * K)["bcast_opens"]["B"]) == BCAST_PROOF_N

    def test_an_empty_channel_broadcast_is_never_decrypted(self):
        w = _live()
        w.observe("t", _bcast(0x9700, ""), now=T0)
        c = w.snapshot(now=T0)["counts"]
        assert c["broadcast"] == 1 and c["broadcast_opened"] == 0 and c["key_untried"] == 0

    def test_a_stale_failure_is_not_key_not_held(self):
        w = _live()
        w.observe("t", _directed(0x9801, "S", CUSTOM), now=T0)
        win = inbox_api.DM_CHANNELS_RECENT_S
        w.observe("msh/2/e/S/!b03da894",                   # seen again, nothing tried
                  _env(frm=P5, to=ME, pid=0x9802, portnum=1, pki=True, channel="S"),
                  now=T0 + win + 5)
        out = _wline(w, T0 + win + 6)
        assert out["unreadable"] == [] and out["untested"] == ["S"]

    def test_a_birth_before_the_last_drop_on_a_test_clock_is_lost(self):
        w = _live()
        for i in range(_cap_n() + 1):
            w.observe("t", _directed(0x9900 + i, f"d{i}"), now=T0 + 100 + i * 0.01)
        w.observe("t", _directed(0x9F00, "Early", CUSTOM), now=T0 + 50)   # clock earlier
        assert "Early" not in _wline(w, T0 + 51)["unreadable"]


class TestR2MutantGaps:
    """r2 #6: lines the reviewer's mutants broke with the suite still green."""

    def test_broadcast_proof_expires_with_the_window(self):
        w = _live()
        for i in range(BCAST_PROOF_N):
            w.observe("t", _bcast(0x7000 + i, "Old"), now=T0 + i * K)
        win = inbox_api.DM_CHANNELS_RECENT_S
        assert _wline(w, T0 + K)["channels"] == ["Old"]
        assert "Old" not in _wline(w, T0 + K + win + 1)["channels"]

    def test_the_pki_topic_is_never_listed(self):
        from utils.dm_delivery import Witness
        snap = {"witness": Witness(T0 - 60), "replies": [], "tx": {}, "tx_from": {},
                "channels": {"PKI": T0}, "decrypted": {}, "failed": {"PKI": T0},
                "counts": {}}
        out = inbox_api._witness_line(snap, T0 + 1, 0)
        assert out["untested"] == [] and out["unreadable"] == []

    def test_a_blind_witness_says_no_untested_channel(self):
        from utils.dm_delivery import Witness
        snap = {"witness": Witness(None, "stopped"), "replies": [], "tx": {},
                "tx_from": {}, "channels": {"Q": T0}, "decrypted": {}, "counts": {}}
        assert "not yet tested" not in inbox_api._witness_line(snap, T0 + 1, 0)["line"]

    def test_a_blind_witness_adds_no_untested_clause_to_a_row(self, tmp_db):
        from test_inbox_dm_delivery import StubWitness, _dm, _read, _sent
        from utils.dm_delivery import WAITING_S
        mid = _dm()
        t = _sent(mid)
        w = StubWitness(since=None, why="stopped", channels={"Quiet": t})
        _, msgs, _ = _read(t + WAITING_S + 5, w)
        assert "cannot be checked yet" not in msgs[mid]["delivery"]["detail"]

    def test_untested_why_never_asserts_a_cause_beside_decode_faults(self):
        assert inbox_api._untested_why({"counts": {"decode_error": 2}}).startswith(
            "cause unknown")
        assert inbox_api._untested_why({"counts": {}}) == inbox_api.UNTESTED_WHY

    def test_a_raising_decoder_on_a_broadcast_stamps_no_failure(self):
        from unittest.mock import patch
        w = _live()
        with patch("utils.meshtastic_se_crypto.decode_service_envelope_why",
                   side_effect=RuntimeError("library fault")):
            w.observe("t", _bcast(0x7100, "R"), now=T0)
        s = w.snapshot(now=T0 + 1)
        assert s["counts"]["decode_error"] == 1 and "R" not in s["failed"]

    def test_a_zero_packet_id_broadcast_proves_nothing(self):
        # one real open + pid-0 opens must not add up to BCAST_PROOF_N
        w = _live()
        w.observe("t", _bcast(0x7500, "Z"), now=T0)
        for i in range(1, BCAST_PROOF_N + 1):
            w.observe("t", _bcast(0, "Z"), now=T0 + i * K)
        assert _wline(w, T0 + 4 * K)["channels"] == []


class TestR2DecoderReasons:
    """r2 #5/#6: every reason is the true one."""

    def test_no_usable_key_is_its_own_reason(self):
        from utils.meshtastic_se_crypto import decode_service_envelope_why
        assert decode_service_envelope_why(_bcast(0x7200, "x"), ["!!"])[1] == "no_usable_key"

    def test_a_cipher_fault_is_never_a_failed_key(self):
        from unittest.mock import patch
        from utils import meshtastic_se_crypto as se
        with patch.object(se, "_aes_ctr", side_effect=RuntimeError("openssl")):
            assert se.decode_service_envelope_why(_bcast(0x7300, "x"))[1] == "crypto_error"

    def test_a_pki_packet_is_pki(self):
        from utils.meshtastic_se_crypto import decode_service_envelope_why
        env = _env(frm=P5, to=ME, pid=0x7400, portnum=1, pki=True, channel="PKI")
        assert decode_service_envelope_why(env)[1] == "pki"


# --- review r4 (Fable by running, b6670bc6) folds, red first ----------------

U_PN = 300          # a private-app portnum outside the pinned table


class _Clock:
    """Production shape: wall and monotonic patched APART, AckWitness() with
    no flag, snapshot(now=wall) like inbox_api's caller (r4 #3)."""
    def __init__(self):
        self.wall, self.mono = T0, 5000.0

    def adv(self, s):
        self.wall += s
        self.mono += s

    def __enter__(self):
        from unittest.mock import patch
        self._p = [patch.object(dm_ack_witness.time, "time", lambda: self.wall),
                   patch.object(dm_ack_witness.time, "monotonic", lambda: self.mono)]
        for p in self._p:
            p.start()
        w = AckWitness()
        w.started()
        return self, w

    def __exit__(self, *a):
        for p in self._p:
            p.stop()

    def line(self, w):
        return inbox_api._witness_line(w.snapshot(now=self.wall), self.wall, 0)


def _dpn(pid, channel, portnum, key_b64=None):
    kw = {} if key_b64 is None else {"key_b64": key_b64}
    return _env(frm=P5, to=ME, pid=pid, portnum=portnum, channel=channel,
                gateway="!b03da894", **kw)


class TestR4UnjudgedOpen:
    """r4 #1 (important, CONFIRMED) + #2: an open this box cannot JUDGE is
    still an open -- beside a failure it is untested, never "key not held"."""

    def test_the_test_portnum_is_outside_the_table(self):
        assert dm_ack_witness._known_portnum(U_PN) is False

    def test_unknown_portnum_open_then_failure_is_not_key_not_held(self):
        w = _live()
        w.observe("t", _dpn(0xA001, "U", U_PN), now=T0)
        w.observe("t", _directed(0xA002, "U", CUSTOM), now=T0 + 1)
        out = _wline(w, T0 + 2)
        assert out["unreadable"] == [] and out["untested"] == ["U"]
        assert "cannot judge" in out["line"]

    def test_failure_then_unknown_portnum_open_is_not_key_not_held(self):
        w = _live()
        w.observe("t", _directed(0xA011, "U", CUSTOM), now=T0)
        w.observe("t", _dpn(0xA012, "U", U_PN), now=T0 + 1)
        assert _wline(w, T0 + 2)["unreadable"] == []

    def test_many_unjudged_opens_never_make_visible(self):
        w = _live()
        for i in range(20):
            w.observe("t", _dpn(0xA100 + i, "U", U_PN), now=T0 + i)
        out = _wline(w, T0 + 30)
        assert out["channels"] == [] and out["untested"] == ["U"]
        assert w.snapshot(now=T0 + 30)["counts"]["opened_unjudged"] == 20

    def test_broadcast_unknown_portnum_beside_a_failure(self):
        w = _live()
        w.observe("t", _bcast(0xA201, "B", portnum=U_PN), now=T0)
        w.observe("t", _bcast(0xA202, "B", key_b64=CUSTOM), now=T0 + K)
        assert _wline(w, T0 + 2 * K)["unreadable"] == []

    def test_broadcast_zero_pid_beside_a_failure(self):
        w = _live()
        w.observe("t", _bcast(0, "Z"), now=T0)
        w.observe("t", _bcast(0xA302, "Z", key_b64=CUSTOM), now=T0 + K)
        out = _wline(w, T0 + 2 * K)
        assert out["unreadable"] == [] and out["channels"] == []

    def test_table_unavailable_open_beside_a_failure(self, monkeypatch):
        monkeypatch.setattr(dm_ack_witness, "_KNOWN_PORTNUMS", None)
        w = _live()
        w.observe("t", _directed(0xA401, "T"), now=T0)
        w.observe("t", _directed(0xA402, "T", CUSTOM), now=T0 + 1)
        s = w.snapshot(now=T0 + 2)
        assert s["counts"]["portnum_check_error"] == 1
        assert _wline(w, T0 + 2)["unreadable"] == []

    def test_an_unjudged_open_expires_with_the_window(self):
        w = _live()
        win = inbox_api.DM_CHANNELS_RECENT_S
        w.observe("t", _dpn(0xA501, "E", U_PN), now=T0)
        w.observe("t", _directed(0xA502, "E", CUSTOM), now=T0 + win + 10)
        assert _wline(w, T0 + win + 11)["unreadable"] == ["E"]

    def test_the_counter_is_in_the_closed_vocabulary(self):
        assert "opened_unjudged" in COUNTERS


class TestR4ProductionClock:
    """r4 #3: each exported stamp pinned in PRODUCTION shape."""

    def test_mixed_and_bad_read_apart(self):          # kills M24, M25, M26
        with _Clock() as (c, w):
            w.observe("t", _bcast(1, "Mixed"))
            c.adv(K + 1)
            w.observe("t", _bcast(2, "Mixed", key_b64=CUSTOM))
            w.observe("t", _directed(3, "Bad", CUSTOM))
            c.adv(1)
            out = c.line(w)
        assert out["unreadable"] == ["Bad"] and out["untested"] == ["Mixed"]

    def test_evicted_then_failed_is_not_key_not_held(self):   # kills M23
        with _Clock() as (c, w):
            w.observe("t", _directed(4, "X"))
            for i in range(_cap_n() + 1):
                w.observe("t", _directed(100 + i, f"o{i}"))
            c.adv(1)
            w.observe("t", _directed(5, "X", CUSTOM))
            c.adv(1)
            out = c.line(w)
        assert "X" not in out["unreadable"] and "X" in out["untested"]

    def test_a_stale_directed_failure_expires(self):          # kills M29
        win = inbox_api.DM_CHANNELS_RECENT_S
        with _Clock() as (c, w):
            w.observe("t", _directed(6, "S", CUSTOM))
            c.adv(win + 60)
            w.observe("msh/2/e/S/!b03da894",                   # seen again, untried
                      _env(frm=P5, to=ME, pid=7, portnum=1, pki=True, channel="S"))
            c.adv(1)
            out = c.line(w)
        assert out["unreadable"] == [] and out["untested"] == ["S"]


class TestR4Groups:
    """r4 #4: each _untested_groups predicate and its order pinned."""

    def _snap(self, **kw):
        base = {"history_lost": {}, "opened": {}, "failed": {}, "unjudged": {},
                "counts": {"channel_evicted": 3}}
        base.update(kw)
        return base

    def test_one_open_alone_is_not_two_keys(self):            # M15, M16
        g = inbox_api._untested_groups(self._snap(opened={"A": T0}), T0 + 1, ["A"])
        assert g == [(inbox_api.UNTESTED_WHY, ["A"])]

    def test_a_channel_lands_in_one_group_lost_first(self):   # M33, M34
        s = self._snap(history_lost={"A": T0 + 99}, opened={"A": T0}, failed={"A": T0})
        g = inbox_api._untested_groups(s, T0 + 1, ["A"])
        assert len(g) == 1 and g[0][1] == ["A"] and "evicted" in g[0][0]

    def test_the_evicted_count_is_said(self):                  # M35
        s = self._snap(history_lost={"A": T0 + 99})
        (why, _), = inbox_api._untested_groups(s, T0 + 1, ["A"])
        assert "3 channel record(s)" in why

    def test_a_row_never_says_see_above(self, tmp_db):         # M21
        from test_inbox_dm_delivery import StubWitness, _dm, _read, _sent
        from utils.dm_delivery import WAITING_S
        mid = _dm()
        t = _sent(mid)
        w = StubWitness(since=t - 60, channels={"Quiet": t})
        w.snap["decrypted"] = {}
        w.snap["counts"] = {"decode_error": 2}
        _, msgs, _ = _read(t + WAITING_S + 5, w)
        d = msgs[mid]["delivery"]["detail"]
        assert "cannot be checked yet" in d and "see above" not in d

    def test_an_unjudged_open_beside_a_failure_in_production_shape(self):   # F4
        with _Clock() as (c, w):
            w.observe("t", _dpn(8, "U", U_PN))
            c.adv(1)
            w.observe("t", _directed(9, "U", CUSTOM))
            c.adv(1)
            out = c.line(w)
        assert out["unreadable"] == [] and out["untested"] == ["U"]


class TestR5UnjudgedClock:
    """r5 F1 (W15): the ``unjudged`` stamp is MONOTONIC in production shape.
    A wall stamp exported as ``now - monotonic age`` lands far in the future
    -> fresh forever -> a missing key is suppressed from "key not held"
    permanently. Wall stepped APART from monotonic to tell them apart."""

    WIN = inbox_api.DM_CHANNELS_RECENT_S

    def _expires(self, first):
        with _Clock() as (c, w):
            first(w)
            c.mono += self.WIN + 10          # real time passes past the window
            c.wall -= 5 * 86400               # while the wall steps back 5 d
            w.observe("t", _directed(0xB002, "U", CUSTOM))
            c.adv(1)
            return c.line(w)

    def test_a_directed_unjudged_open_expires_in_real_time(self):
        out = self._expires(lambda w: w.observe("t", _dpn(0xB001, "U", U_PN)))
        assert out["unreadable"] == ["U"] and out["untested"] == []

    def test_a_broadcast_unjudged_open_expires_in_real_time(self):
        out = self._expires(
            lambda w: w.observe("t", _bcast(0xB011, "U", portnum=U_PN)))
        assert out["unreadable"] == ["U"] and out["untested"] == []

    def test_a_fresh_unjudged_open_survives_a_wall_step_forward(self):
        with _Clock() as (c, w):
            w.observe("t", _dpn(0xB021, "U", U_PN))
            c.adv(1)
            c.wall += 5 * 86400
            w.observe("t", _directed(0xB022, "U", CUSTOM))
            c.adv(1)
            out = c.line(w)
        assert out["unreadable"] == [] and out["untested"] == ["U"]


class TestR5TableUnavailable:
    """r5 F2 (W1) + F3 (W13, W7): with no PortNum table nothing is ever a
    proof -- directed or broadcast -- and every such open is counted."""

    def test_directed_opens_without_a_table_are_never_visible(self, monkeypatch):
        monkeypatch.setattr(dm_ack_witness, "_KNOWN_PORTNUMS", None)
        w = _live()
        for i in range(3):
            w.observe("t", _directed(0xB101 + i, "T"), now=T0 + i)
        s = w.snapshot(now=T0 + 5)
        out = _wline(w, T0 + 5)
        assert out["channels"] == [] and out["untested"] == ["T"]
        assert "T" not in s["decrypted"] and "T" not in s["opened"]
        assert s["counts"]["portnum_check_error"] == 3
        assert s["counts"]["opened_unjudged"] == 3

    def test_broadcast_opens_without_a_table_are_counted_unjudged(self, monkeypatch):
        monkeypatch.setattr(dm_ack_witness, "_KNOWN_PORTNUMS", None)
        w = _live()
        for i in range(3):
            w.observe("t", _bcast(0xB201 + i, "B"), now=T0 + i * K)
        s = w.snapshot(now=T0 + 3 * K)
        assert s["counts"]["opened_unjudged"] == 3
        assert s["counts"]["portnum_check_error"] == 3
        assert s["bcast_opens"] == {} and "B" in s["unjudged"]

    def test_a_broadcast_without_a_table_beside_a_failure(self, monkeypatch):
        monkeypatch.setattr(dm_ack_witness, "_KNOWN_PORTNUMS", None)
        w = _live()
        w.observe("t", _bcast(0xB301, "B"), now=T0)
        w.observe("t", _bcast(0xB302, "B", key_b64=CUSTOM), now=T0 + K)
        out = _wline(w, T0 + 2 * K)
        assert out["unreadable"] == [] and out["untested"] == ["B"]


class TestR5UnjudgedWording:
    """r5 F4: a missing table is said as THAT, never as "an unknown app";
    r5 F5: an unjudged open may be wrong-key noise -- never asserted as
    "the key opened traffic"."""

    def _why(self, counts):
        s = {"history_lost": {}, "opened": {}, "failed": {},
             "unjudged": {"U": T0}, "counts": counts}
        (why, chans), = inbox_api._untested_groups(s, T0 + 1, ["U"])
        assert chans == ["U"]
        return why

    def test_an_unavailable_table_is_named(self):
        why = self._why({"portnum_check_error": 2})
        assert "app type" in why and "unavailable" in why
        assert "unknown app" not in why

    def test_unknown_app_or_no_id_is_named_when_the_table_is_there(self):
        why = self._why({})
        assert "app type this box does not know" in why and "packet id" in why

    def test_the_reason_never_asserts_the_key_opened_it(self):
        for counts in ({}, {"portnum_check_error": 1}):
            why = self._why(counts)
            assert "the key opened" not in why
            assert "wrong key" in why and "not counted as proof" in why

    def test_the_line_still_says_cannot_judge(self):
        assert "cannot judge" in self._why({})
        assert "cannot judge" in self._why({"portnum_check_error": 1})


class TestR5UnjudgedGroups:
    """r5 F6 (I4-I6): the unjudged group's place in the order, and expiry."""

    def _snap(self, **kw):
        base = {"history_lost": {}, "opened": {}, "failed": {}, "unjudged": {},
                "counts": {"channel_evicted": 1}}
        base.update(kw)
        return base

    def test_lost_beats_unjudged(self):                       # I4
        s = self._snap(history_lost={"A": T0 + 99}, unjudged={"A": T0})
        (why, _), = inbox_api._untested_groups(s, T0 + 1, ["A"])
        assert "evicted" in why

    def test_mixed_beats_unjudged(self):                      # I5
        s = self._snap(opened={"A": T0}, failed={"A": T0}, unjudged={"A": T0})
        (why, _), = inbox_api._untested_groups(s, T0 + 1, ["A"])
        assert "two keys" in why

    def test_a_stale_unjudged_falls_to_the_plain_reason(self):  # I6
        win = inbox_api.DM_CHANNELS_RECENT_S
        s = self._snap(unjudged={"A": T0})
        g = inbox_api._untested_groups(s, T0 + win + 1, ["A"])
        assert g == [(inbox_api.UNTESTED_WHY, ["A"])]

    def test_unjudged_beats_plain_and_each_channel_lands_once(self):
        s = self._snap(unjudged={"A": T0})
        g = inbox_api._untested_groups(s, T0 + 1, ["A", "B"])
        assert [c for _, cs in g for c in cs] == ["A", "B"]
        assert g[0][1] == ["A"] and "cannot judge" in g[0][0]
        assert g[1] == (inbox_api.UNTESTED_WHY, ["B"])


class TestR6Nits:
    """r6 (Fable CLEAN on 3649111f) nits N1-N3."""

    def test_an_unjudged_open_does_not_contradict_the_headline(self, monkeypatch):
        """N1: the line said "nothing decrypted here" and, in the same breath,
        "(something decrypted here that this box cannot judge)"."""
        monkeypatch.setattr(dm_ack_witness, "_KNOWN_PORTNUMS", None)
        w = _live()
        w.observe("t", _bcast(0xC601, "U"), now=T0)
        line = _wline(w, T0 + 1)["line"]
        assert "cannot judge" in line              # the unjudged group is there
        assert "nothing decrypted" not in line
        assert "something decrypted" not in line
        assert "no channel key proven here" in line
        assert "something opened here that this box cannot judge" in line

    def test_the_mixed_reason_never_asserts_the_key_opened_it(self):
        """N2 (F5's twin): a mixed channel has no directed open, so its open
        is at most one broadcast -- a wrong key's chance open fits too."""
        s = {"history_lost": {}, "opened": {"A": T0}, "failed": {"A": T0},
             "unjudged": {}, "counts": {}}
        (why, chans), = inbox_api._untested_groups(s, T0 + 1, ["A"])
        assert chans == ["A"]
        assert "the key opened" not in why
        assert "two keys under one name" in why and "wrong key" in why

    @pytest.mark.parametrize("age,fresh", [
        (0.0, True),
        (inbox_api.DM_CHANNELS_RECENT_S, True),          # the edge is inside,
        (inbox_api.DM_CHANNELS_RECENT_S + 0.001, False),  # like the ring's >=
    ])
    def test_the_window_edge_is_inclusive(self, age, fresh):
        """N3: ``_fresh`` keeps the exact edge, matching the witness ring's
        ``t >= now - window`` keep (dm_ack_witness RING prune)."""
        assert inbox_api._fresh(T0, T0 + age) is fresh
        assert (inbox_api._recent({"A": T0}, T0 + age) == ["A"]) is fresh
