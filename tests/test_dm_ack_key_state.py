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

from utils import inbox_api  # noqa: E402
from utils.dm_ack_witness import BCAST_PROOF_N, COUNTERS  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

pytestmark = pytest.mark.skipif(
    not crypto_available(),
    reason="meshtastic protobufs / cryptography not installed (minimal-deps)")

BCAST = 0xFFFFFFFF
CUSTOM = base64.b64encode(bytes(range(16))).decode()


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
                      now=T0 + i)
        out = _wline(w, T0 + 5)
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
        w.observe("b", p, now=T0 + 1)          # another gateway's copy
        assert _wline(w, T0 + 2)["channels"] == []

    def test_custom_keyed_broadcasts_are_key_not_held(self):
        w = _live()
        for i in range(4):
            w.observe("t", _bcast(0x200 + i, "meshforge", key_b64=CUSTOM), now=T0 + i)
        out = _wline(w, T0 + 5)
        assert out["unreadable"] == ["meshforge"] and out["channels"] == []
        assert "seen but unreadable (key not held): meshforge" in out["line"]
        assert w.snapshot(now=T0 + 5)["counts"]["broadcast_unopened"] == 4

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
            w.observe("t", _bcast(0x300 + i, "Odd", portnum=99), now=T0 + i)
        out = _wline(w, T0 + 9)
        assert out["channels"] == [] and "Odd" in out["untested"]


class TestRowDetail:

    def test_hand_built_snapshot_without_failed_never_says_key_not_held(self):
        from utils.dm_delivery import Witness
        snap = {"witness": Witness(T0 - 60), "replies": [], "tx": {}, "tx_from": {},
                "channels": {"Secret": T0}, "decrypted": {}, "counts": {}}
        out = inbox_api._witness_line(snap, T0 + 1, 0)
        assert "key not held" not in out["line"] and out["untested"] == ["Secret"]
