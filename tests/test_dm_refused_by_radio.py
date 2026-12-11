"""BIC-2 v0.8.0 known issue #1: a DM our OWN radio refused read "no ack seen".

Phone drill 2026-12-08 (review_provenance 12-08): two DMs from a LongFast
box to a SHORT_TURBO node (``0xc0683757``, ``0xc0683759``) were refused by
the sender's own radio --

    Unknown public key for destination node 0xa2e95ba4 (portnum 1), refusing to send legacy DM
    Alloc an err=39,to=0x6201ce25,idFrom=0xc0683757,id=0x...

-- the packet never left, and ``/inbox`` said "no ack seen: window closed":
a local refusal mapped to a believable unanswered send (hfm #1). The fix
(operator's known-issue text, 12-08): the row reads the radio's refusal BY
PACKET ID and says "failed — no public key".

The radio's ``Alloc an err=N,…,idFrom=<packet id>`` line is the one fact
used, parsed by ``box_truth_rx.parse_dm_journal`` (allowlisted ids only).
Every ``err`` seen on the manager box since 11-20 is 39 (MEASURED 12-10).
"""
from unittest.mock import patch

import pytest

from commands import messaging as messaging_mod
from utils import box_truth_rx, dm_ack_witness, inbox_api
from utils.dm_delivery import (
    REFUSED_BY, ROW_DELIVERED, ROW_FAILED, ROW_NO_ACK, ROW_WAITING, WAITING_S,
    RoutingReply, Send, Witness, row_verdict,
)

ME = 0x6201CE25
G2 = 0xA2E95BA4
DEST = "!a2e95ba4"
PID = 0xC0683757
T0 = 1_795_000_000.0
LIVE = Witness(since=T0 - 3600, why="")


# --------------------------------------------------------------------- judge

class TestRowVerdict:

    def test_refused_by_our_radio_reads_failed_not_no_ack(self):
        v = row_verdict(Send(T0, PID, G2, sender=None, own=ME), [], LIVE,
                        now=T0 + WAITING_S + 60, refused=39)
        assert v.state == ROW_FAILED
        assert v.said_by == REFUSED_BY
        assert v.reason == "PKI_SEND_FAIL_PUBLIC_KEY"
        assert "refused" in v.detail and "no public key" in v.detail
        assert "no ack seen" not in v.detail

    def test_refusal_is_failed_at_once_never_waiting(self):
        # the radio's refusal is its final word: there is nothing to wait for
        v = row_verdict(Send(T0, PID, G2, own=ME), [], LIVE, now=T0 + 2, refused=39)
        assert v.state == ROW_FAILED

    def test_refusal_is_said_even_when_the_ack_witness_is_blind(self):
        v = row_verdict(Send(T0, PID, G2, own=ME), [], Witness(None, "not started"),
                        now=T0 + 999, refused=39)
        assert v.state == ROW_FAILED

    def test_a_destination_ack_still_outranks_a_refusal_line(self):
        # cannot happen for one packet id; if it ever reads so, the
        # destination's own answer wins (the source-authority rule)
        acks = [RoutingReply(T0 + 2, G2, PID, "NONE")]
        v = row_verdict(Send(T0, PID, G2, sender=ME, own=ME), acks, LIVE,
                        now=T0 + 99, refused=39)
        assert v.state == ROW_DELIVERED

    def test_an_unmeasured_error_number_is_a_hint_never_a_verdict(self):
        # r1 #1: only 39 was MEASURED as "the packet never left"; another
        # code may be logged for a DM that did go out (e.g. a give-up)
        v = row_verdict(Send(T0, PID, G2, own=ME), [], LIVE,
                        now=T0 + WAITING_S + 60, refused=5)
        assert v.state == ROW_NO_ACK
        assert "routing error 5" in v.detail and v.said_by != REFUSED_BY

    def test_refused_by_ranks_with_the_destination_one_constant(self):
        # r1 nit 6 (hfm #5): the store's upsert and the inbox's kept-failure
        # comparison read ONE terminal set
        from utils.dm_delivery import TERMINAL_SAID_BY
        assert REFUSED_BY in TERMINAL_SAID_BY

    def test_only_the_measured_code_decides(self):
        # Fable r2 V5: a code joins only by measurement, never by guess
        from utils.dm_delivery import REFUSAL_NAMES
        assert set(REFUSAL_NAMES) == {39}

    def test_a_dm_seen_leaving_demotes_a_refusal_line_to_a_hint(self):
        # Fable r2 #4: our gateway uplinked the DM's own header -> it LEFT;
        # a refusal line for it is then wrong evidence, never the verdict
        v = row_verdict(Send(T0, PID, G2, sender=ME, own=ME), [], LIVE,
                        tx_seen=2, now=T0 + WAITING_S + 60, refused=39)
        assert v.state != ROW_FAILED
        assert "refusal" in v.detail

    @pytest.mark.parametrize("reply", [
        RoutingReply(T0 + 3, 0xD8, PID, "NONE"),            # a relay's implicit ack
        RoutingReply(T0 + 30, 0xD8, PID, "MAX_RETRANSMIT"),  # a radio gave up
        RoutingReply(T0 + 4, G2, PID, "NO_CHANNEL"),         # the destination's NAK
    ])
    def test_any_ring_evidence_the_dm_left_demotes_a_refusal(self, reply):
        # Fable r3 #1: ONE rule -- a refusal decides only when the ack ring
        # holds NOTHING for this id (no header copy, no reply of any kind)
        v = row_verdict(Send(T0, PID, G2, sender=None, own=ME), [reply], LIVE,
                        tx_seen=0, now=T0 + WAITING_S + 60, refused=39)
        assert v.said_by != REFUSED_BY
        assert "refusal" in v.detail

    def test_another_gateways_copy_of_the_header_demotes_a_refusal(self):
        # Fable r4 #1: the DM's own header on the ring (any gateway: the
        # witness records it as ``sender``) IS a trace of it leaving
        v = row_verdict(Send(T0, PID, G2, sender=ME, own=ME), [], LIVE,
                        tx_seen=0, now=T0 + 200, refused=39)
        assert v.said_by != REFUSED_BY

    def test_a_header_is_ours_only_from_our_own_id(self):
        from utils.dm_delivery import OWN_UNREADABLE, header_is_ours
        assert header_is_ours(ME, ME)
        assert not header_is_ours(0x12345678, ME)     # another node reusing the id
        assert not header_is_ours(None, ME)
        assert header_is_ours(0x12345678, None)       # own unknown: cautious side
        assert header_is_ours(0x12345678, OWN_UNREADABLE)
        assert header_is_ours(ME, "!6201ce25")        # spellings of one node

    def test_the_ring_rule_is_one_function(self):
        from utils.dm_delivery import ring_saw_it_leave
        assert ring_saw_it_leave(T0, PID, [], 0) is False
        assert ring_saw_it_leave(T0, PID, [], 1) is True
        assert ring_saw_it_leave(T0, PID, [], 0, header_seen=True) is True
        # Fable r4 #6: the lower bound is the classify slop, both sides
        from utils.dm_delivery import REPLY_SLOP_S
        assert ring_saw_it_leave(T0, PID, [RoutingReply(T0 - REPLY_SLOP_S, 0xD8, PID, "NONE")], 0)
        assert not ring_saw_it_leave(
            T0, PID, [RoutingReply(T0 - REPLY_SLOP_S - 0.01, 0xD8, PID, "NONE")], 0)
        assert ring_saw_it_leave(T0, PID, [RoutingReply(T0 + 2, 0xD8, PID, "NONE")], 0) is True
        # another id, or a reply outside the classify window, is not this DM
        assert ring_saw_it_leave(T0, PID, [RoutingReply(T0 + 2, 0xD8, PID + 1, "NONE")], 0) is False
        assert ring_saw_it_leave(T0, PID, [RoutingReply(T0 + 99_999, 0xD8, PID, "NONE")], 0) is False

    def test_no_refusal_leaves_the_old_answer(self):
        v = row_verdict(Send(T0, PID, G2, own=ME), [], LIVE, now=T0 + WAITING_S + 60)
        assert v.state == ROW_NO_ACK


# --------------------------------------------------------------- end to end

def _alloc_line(t, pid, err=39):
    return (f"{t:.6f} box meshtasticd[812]: ERROR | 08:42:01 123 "
            f"Alloc an err={err},to=0x{ME:08x},idFrom=0x{pid:08x},id=0x{pid + 1:08x}")


class Journal:
    """A fake ``journalctl -u meshtasticd -o short-unix --show-cursor``."""

    def __init__(self, lines=(), rc=0, raises=None, stderr=""):
        self.lines, self.rc, self.raises, self.stderr = list(lines), rc, raises, stderr
        self.argv = []

    def __call__(self, argv, **kw):
        self.argv.append(argv)
        if self.raises:
            raise self.raises

        class P:
            pass
        p = P()
        p.returncode = self.rc
        p.stdout = "\n".join(self.lines + ["-- cursor: s=abc;i=1;b=d;m=1;t=2;x=3"]) + "\n"
        p.stderr = self.stderr
        return p


class StubWitness:
    def __init__(self, since=0.0, why="", replies=(), tx_from=None, tx=None):
        self.snap = {"witness": Witness(since, why), "replies": list(replies),
                     "tx": dict(tx or {}),
                     "channels": {}, "tx_from": dict(tx_from or {}),
                     "counts": {"envelopes": 3}}

    def snapshot(self, now=None):
        return self.snap


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db_path = tmp_path / "messages.db"
    monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: db_path)
    monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
    return db_path


def _dm(packet_id=PID, own_id=None):
    r = messaging_mod.store_outgoing("Wx", "meshtastic", DEST, channel=0,
                                     delivered=True, packet_id=packet_id, own_id=own_id)
    assert r.success, r.message
    return r.data["message_id"]


@pytest.fixture(autouse=True)
def _covered(monkeypatch):
    # the coverage seam is fenced (None) in conftest; these tests assume an
    # unbroken journal unless they say otherwise
    monkeypatch.setattr(inbox_api, "_journal_coverage", lambda w: (True, "ok"))


def _read(now, witness, journal):
    with patch.object(inbox_api.time, "time", return_value=now), \
         patch("utils.message_listener.get_listener_status", return_value={}), \
         patch("utils.inbox_legs.load_sections", return_value=None), \
         patch.object(dm_ack_witness, "get_witness", return_value=witness), \
         patch.object(inbox_api, "_dm_journal_runner", journal):
        out = inbox_api.read_inbox()
    return out, {m["id"]: m for t in out["threads"] for m in t["messages"]}


def _sent(mid):
    _, msgs = _read(0, StubWitness(), Journal())
    return inbox_api._epoch(msgs[mid]["ts"])


class TestInbox:

    def test_the_12_08_drill_row_reads_failed_no_public_key(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        j = Journal([_alloc_line(t + 0.05, PID)])
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        d = msgs[mid]["delivery"]
        assert d["state"] == ROW_FAILED, d
        assert d["said_by"] == REFUSED_BY
        assert "no public key" in d["detail"]
        assert j.argv and j.argv[0][:3] == ["journalctl", "-u", "meshtasticd"]

    def test_the_refusal_is_kept_across_a_restart(self, tmp_db):
        # no /e/ header ever exists for a refused DM (it never left), so the
        # origin stays unknown -- the refusal is our radio's own word and is
        # kept anyway; a restarted map with no journal still shows it
        mid = _dm()
        t = _sent(mid)
        _read(t + 5, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))
        _, msgs = _read(t + 99_999, StubWitness(since=None, why="not started"),
                        Journal(raises=FileNotFoundError("journalctl")))
        d = msgs[mid]["delivery"]
        assert d["state"] == ROW_FAILED and d["kept"] is True

    def test_another_packets_refusal_is_not_lent_to_this_row(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        j = Journal([_alloc_line(t + 0.05, PID + 2)])
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        assert msgs[mid]["delivery"]["state"] == ROW_NO_ACK

    def test_a_refusal_stamped_long_before_the_send_is_not_this_one(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        j = Journal([_alloc_line(t - 3 * 3600, PID)])     # a reused id, hours ago
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        assert msgs[mid]["delivery"]["state"] == ROW_NO_ACK

    def test_unreadable_journal_is_said_on_the_row_never_silent(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        j = Journal(rc=1, stderr="Hint: You are currently not seeing messages "
                                 "from other users and the system.")
        out, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        d = msgs[mid]["delivery"]
        assert d["state"] == ROW_NO_ACK
        assert "refusal lines could not be read" in d["detail"]
        assert "unreadable here" not in d["detail"]     # the channel-key note's phrase
        assert "refusal" in (out.get("delivery_error") or "")

    def test_a_kept_refusal_is_replaced_by_a_later_destination_ack(self, tmp_db):
        # r1 #2: a refusal pinned on the wrong DM must not stay wrong forever
        mid = _dm()
        t = _sent(mid)
        _read(t + 5, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))
        acks = [RoutingReply(t + 2.0, G2, PID, "NONE")]
        _, msgs = _read(t + 30, StubWitness(since=t - 60, replies=acks, tx_from={PID: ME}),
                        Journal())
        assert msgs[mid]["delivery"]["state"] == ROW_DELIVERED

    def test_an_old_send_is_never_read_and_says_it_was_not_checked(self, tmp_db):
        # r1 #3 + #4: no journal read for a send past the read cap -- and the
        # row says the refusal check could not cover it (never a clean "none")
        mid = _dm()
        t = _sent(mid)
        j = Journal()
        _, msgs = _read(t + box_truth_rx.DM_READ_MAX_S + 600, StubWitness(since=t - 60), j)
        assert j.argv == []
        assert "refusal" in msgs[mid]["delivery"]["detail"]
        assert "not checked" in msgs[mid]["delivery"]["detail"]

    def test_polls_inside_the_memo_window_read_the_journal_once(self, tmp_db):
        # r1 #3: the page polls; one journalctl per memo window, not per poll
        mid = _dm()
        t = _sent(mid)
        j = Journal()
        _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        _read(t + WAITING_S + 70, StubWitness(since=t - 60), j)
        assert len(j.argv) == 1

    def test_an_unmeasured_code_first_never_hides_a_measured_refusal(self, tmp_db):
        # Fable r2 #1 (mutant R8): the measured code wins, whatever the order
        mid = _dm()
        t = _sent(mid)
        j = Journal([_alloc_line(t + 0.05, PID, err=9), _alloc_line(t + 0.06, PID)])
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        assert msgs[mid]["delivery"]["state"] == ROW_FAILED

    @pytest.mark.parametrize("dt", [-5.0, inbox_api.REFUSAL_AFTER_S + 5])
    def test_a_line_outside_the_send_window_is_not_this_sends(self, tmp_db, dt):
        # Fable r2 R2/R3/R4: both bounds pinned
        mid = _dm()
        t = _sent(mid)
        j = Journal([_alloc_line(t + dt, PID)])
        _, msgs = _read(t + WAITING_S + 600, StubWitness(since=t - 60), j)
        assert msgs[mid]["delivery"]["state"] == ROW_NO_ACK

    def test_a_routing_line_changes_no_row(self, tmp_db):
        # Fable r2 R5: only alloc_err lines are read (routing_from stays cut)
        mid = _dm()
        t = _sent(mid)
        routing = (f"{t + 1:.6f} box meshtasticd[812]: INFO | 08:42:02 124 [Router] "
                   f"Received routing from=0x{G2:08x}, id=0x{PID:08x}, portnum=5, payloadlen=2")
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), Journal([routing]))
        assert msgs[mid]["delivery"]["state"] == ROW_NO_ACK

    @pytest.mark.parametrize("trace", [
        dict(tx={PID: 2}, tx_from={PID: ME}),           # our own uplink
        dict(tx_from={PID: ME}),                        # r4 #1: another gateway's copy
        dict(replies="dest_nak"),                       # r4 #4: a reply alone
        dict(replies="relay_ack"),
        dict(replies="give_up"),
    ])
    def test_a_kept_refusal_contradicted_by_the_ring_is_dropped(self, tmp_db, trace):
        # Fable r3 #1 (A2): refused at once, then the ring shows the DM LEFT;
        # the kept refusal must not stand forever
        mid = _dm()
        t = _sent(mid)
        _read(t + 1, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))
        kw = dict(trace)
        r = kw.pop("replies", None)
        if r:
            kw["replies"] = [{"dest_nak": RoutingReply(t + 4, G2, PID, "NO_CHANNEL"),
                              "relay_ack": RoutingReply(t + 3, 0xD8, PID, "NONE"),
                              "give_up": RoutingReply(t + 30, 0xD8, PID, "MAX_RETRANSMIT"),
                              }[r]]
        out, msgs = _read(t + 200, StubWitness(since=t - 60, **kw), Journal())
        d = msgs[mid]["delivery"]
        assert d["said_by"] != REFUSED_BY
        assert "contradicted" in (out.get("delivery_error") or "")
        _, msgs = _read(t + 400, StubWitness(since=None, why="restart"), Journal())
        assert msgs[mid]["delivery"]["said_by"] != REFUSED_BY     # gone from the store

    def test_a_refusal_never_overwrites_a_kept_failure_from_the_mesh(self, tmp_db):
        # Fable r4 #2 variant: a kept relay NAK is the store's own proof the
        # DM LEFT -- a refusal line read later (e.g. after a restart) never
        # replaces it, in the inbox or in the store's ranking
        mid = _dm()
        t = _sent(mid)
        nak = [RoutingReply(t + 4, 0xD8, PID, "NO_CHANNEL")]
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60, replies=nak,
                                                        tx_from={PID: ME}), Journal())
        assert msgs[mid]["delivery"]["said_by"] == "!000000d8"
        _, msgs = _read(t + WAITING_S + 999, StubWitness(since=None, why="restart"),
                        Journal([_alloc_line(t + 0.05, PID)]))
        d = msgs[mid]["delivery"]
        assert d["said_by"] != REFUSED_BY
        kept, _ = messaging_mod.kept_dm([(mid, PID)])
        assert kept.get(mid, {}).get("said_by") != REFUSED_BY

    def test_a_failed_drop_is_said_and_the_row_judged_live(self, tmp_db, monkeypatch):
        # Fable r4 #5
        mid = _dm()
        t = _sent(mid)
        _read(t + 1, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))

        def locked(items):
            raise RuntimeError("database is locked")
        monkeypatch.setattr(messaging_mod, "drop_dm_kept", locked)
        out, msgs = _read(t + 200, StubWitness(since=t - 60, tx={PID: 1}, tx_from={PID: ME}),
                          Journal())
        assert msgs[mid]["delivery"]["said_by"] != REFUSED_BY
        assert "not dropped" in (out.get("delivery_error") or "")

    def test_a_kept_refusal_survives_an_origin_conflict(self, tmp_db):
        # Fable r2 #2: the refusal is origin-independent -- the refute path
        # must not drop it (it looped drop/re-keep, then lost it after 6 h).
        # r3 #2: stamp an own id so the origin IS conflict (else vacuous)
        from utils.dm_delivery import ORIGIN_CONFLICT, dm_origin
        assert dm_origin(DEST, ME, 0x12345678).state == ORIGIN_CONFLICT
        mid = _dm(own_id=ME)
        t = _sent(mid)
        _read(t + 5, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))
        out, msgs = _read(t + 7 * 3600, StubWitness(since=t - 60, tx_from={PID: 0x12345678}),
                          Journal())
        d = msgs[mid]["delivery"]
        assert d["state"] == ROW_FAILED and d["said_by"] == REFUSED_BY
        assert "refuted" not in (out.get("delivery_error") or "")

    def test_a_journal_that_does_not_reach_the_send_is_not_coverage(self, tmp_db,
                                                                       monkeypatch):
        # Fable r2 #3 (hfm #2): readable but starting after the send (RAM
        # journal + reboot) must say so -- ONE reader, utils.journal_coverage
        mid = _dm()
        t = _sent(mid)
        monkeypatch.setattr(inbox_api, "_journal_coverage",
                            lambda w: (False, "journal unbroken for only 1.0h — a hole"))
        out, msgs = _read(t + 2 * 3600, StubWitness(since=t - 60), Journal())
        d = msgs[mid]["delivery"]
        assert d["state"] == ROW_NO_ACK
        assert "refusal lines" in d["detail"] and "1.0h" in d["detail"]

    def test_the_read_and_the_coverage_window_start_at_the_oldest_send(self, monkeypatch):
        # Fable r3 #3 + r4 #3 (L6 survived: the sends were 0 s apart): two
        # sends an hour apart -> --since is the OLDER one minus the slop,
        # coverage is asked over now - since, and the older row is matched
        from utils.dm_delivery import REPLY_SLOP_S
        now = T0 + 7200
        old, new = {"id": 1, "packet_id": PID}, {"id": 2, "packet_id": PID + 8}
        asked = []
        monkeypatch.setattr(inbox_api, "_journal_coverage",
                            lambda w: asked.append(w) or (True, "ok"))
        j = Journal([_alloc_line(T0 + 0.05, PID)])
        monkeypatch.setattr(inbox_api, "_dm_journal_runner", j)
        got, why = inbox_api._dm_refusals([(new, T0 + 3600), (old, T0)], now)
        since = int([a for a in j.argv[0] if a.startswith("--since=@")][0][9:])
        assert since == int(T0 - REPLY_SLOP_S)
        assert asked and abs(asked[0] - (now - (T0 - REPLY_SLOP_S))) < 1.0
        assert got == {1: 39} and why is None

    @pytest.mark.parametrize("dt,hit", [(-1.99, True), (-2.01, False)])
    def test_the_line_lower_bound_is_the_slop(self, monkeypatch, dt, hit):
        # Fable r4 L8
        monkeypatch.setattr(inbox_api, "_dm_journal_runner",
                            Journal([_alloc_line(T0 + dt, PID)]))
        got, _ = inbox_api._dm_refusals([({"id": 1, "packet_id": PID}, T0)], T0 + 100)
        assert (1 in got) is hit

    def test_unobservable_coverage_is_said_as_unknown_not_as_short(self, tmp_db,
                                                                     monkeypatch):
        # Fable r3 M8 + nit 5: None is not "covered", and not "does not reach"
        mid = _dm()
        t = _sent(mid)
        monkeypatch.setattr(inbox_api, "_journal_coverage", lambda w: (None, "boots unreadable"))
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60), Journal())
        d = msgs[mid]["delivery"]["detail"]
        assert "coverage unknown (boots unreadable)" in d and "do not reach" not in d

    @pytest.mark.parametrize("cov", [(False, "only 0.1h — a hole"), (None, "x")])
    def test_a_found_refusal_stands_on_a_partial_journal(self, tmp_db, monkeypatch, cov):
        # Fable r3 M41
        mid = _dm()
        t = _sent(mid)
        monkeypatch.setattr(inbox_api, "_journal_coverage", lambda w: cov)
        _, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60),
                        Journal([_alloc_line(t + 0.05, PID)]))
        assert msgs[mid]["delivery"]["state"] == ROW_FAILED

    def test_a_raising_coverage_check_keeps_a_found_refusal(self, tmp_db, monkeypatch):
        # Fable r3 nit 7
        mid = _dm()
        t = _sent(mid)

        def boom(w):
            raise RuntimeError("cov boom")
        monkeypatch.setattr(inbox_api, "_journal_coverage", boom)
        out, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60),
                          Journal([_alloc_line(t + 0.05, PID)]))
        assert msgs[mid]["delivery"]["state"] == ROW_FAILED
        # r4 C4: the raise is SAID as unknown coverage, never read as covered
        assert "coverage unknown (RuntimeError: cov boom)" in (out.get("delivery_error") or "")

    def test_memo_from_the_future_is_not_reused(self, tmp_db):
        # Fable r3 M13: the clock went back since the memo (hfm #6)
        mid = _dm()
        t = _sent(mid)
        j = Journal()
        inbox_api._refusal_memo.update(since=t - 100, at=t + 9999, lines=[], why=None)
        _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        assert len(j.argv) == 1

    def test_a_raising_read_is_said_never_a_503(self, tmp_db):
        # Fable r2 A9
        mid = _dm()
        t = _sent(mid)
        out, msgs = _read(t + WAITING_S + 60, StubWitness(since=t - 60),
                          Journal(raises=RuntimeError("boom")))
        assert msgs[mid]["delivery"]["state"] == ROW_NO_ACK
        assert "could not be read" in msgs[mid]["delivery"]["detail"]

    def test_memo_is_not_reused_for_an_earlier_since_or_after_expiry(self, tmp_db):
        # Fable r2 O1/O3/O5
        a = _dm(packet_id=PID)
        t = _sent(a)
        j = Journal()
        inbox_api._refusal_memo.update(since=t + 100, at=t + WAITING_S + 60,
                                       lines=[], why=None)
        _read(t + WAITING_S + 61, StubWitness(since=t - 60), j)     # earlier since
        assert len(j.argv) == 1
        _read(t + WAITING_S + 61 + inbox_api.REFUSAL_MEMO_S + 1, StubWitness(since=t - 60), j)
        assert len(j.argv) == 2                                     # expired

    def test_no_journal_read_when_every_row_is_already_settled(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        _read(t + 5, StubWitness(since=t - 60), Journal([_alloc_line(t + 0.05, PID)]))
        j = Journal()
        _read(t + 50, StubWitness(since=t - 60), j)
        assert j.argv == []     # kept final rows cost no journal read

    def test_journal_read_starts_at_the_send(self, tmp_db):
        mid = _dm()
        t = _sent(mid)
        j = Journal()
        _read(t + WAITING_S + 60, StubWitness(since=t - 60), j)
        since = [a for a in j.argv[0] if a.startswith("--since=@")]
        assert since and int(t) - 5 <= int(since[0][9:]) <= int(t)


def test_conftest_fences_the_dm_journal_runner():
    # no test reads THIS box's live meshtasticd journal by accident
    with pytest.raises(FileNotFoundError):
        inbox_api._dm_journal_runner(["journalctl"])
