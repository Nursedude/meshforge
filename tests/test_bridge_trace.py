"""BIC-2 bridged legs — one entry per accepted message, one verdict per
receiver (operator-accepted wording + test, 2026-12-22).

END: one mesh message with one RNS peer up and one off reads delivered for
the first and never for the second; the same text sent twice = two entries.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway import bridge_trace as bt
from gateway import delivery_counters as dc
from gateway.message_queue import PersistentMessageQueue
from tests.test_rns_bridge import bridge  # noqa: F401 — fixture
from tests.test_rns_bridge import TestSynAckCallbackSymmetry as _Sym
from utils import delivery_messages_view as view

UP, OFF = "aa" * 16, "bb" * 16


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("MESHFORGE_DELIVERY_COUNTERS_DB",
                       str(tmp_path / "delivery.db"))
    monkeypatch.setattr(bt, "_unsaved", 0)
    dc._reset_singleton_for_tests()
    yield
    dc._reset_singleton_for_tests()


@pytest.fixture
def queue(tmp_path):
    q = PersistentMessageQueue(db_path=str(tmp_path / "q.db"))
    yield q
    q.stop_processing()


def _msg(source_id="!a1b2c3d4"):
    return SimpleNamespace(source_id=source_id)


def _traces():
    return dc.get_singleton().snapshot()["traces"]


def _legs(n=0):
    return {(l["protocol"], l["recipient"]): l["state"]
            for l in _traces()["messages"][n]["legs"]}


# ── END: through the real bridge send path ───────────────────────────

def _mesh_message(text="test"):
    from gateway.rns_bridge import BridgedMessage
    return BridgedMessage(source_network="meshtastic", source_id="!a1b2c3d4",
                          destination_id=None, content=text, is_broadcast=True)


@pytest.fixture
def live(bridge):  # noqa: F811
    from utils.tx_guard import allow_rns_egress
    rns, lxmf, _ = _Sym._fake_rns_lxmf_modules()
    made = []

    def _lxm(dest, *a, **k):
        made.append(MagicMock())
        return made[-1]
    lxmf.LXMessage.side_effect = _lxm
    _Sym()._prime_bridge_for_send(bridge)
    bridge.config.rns.get_lxmf_destinations = lambda: [UP, OFF]
    bridge._stop_event.wait = lambda *_a: True   # no path wait in a test
    bridge.can_send_to = lambda *_a: True
    bridge.made, bridge.fake_rns = made, rns
    with patch.dict(sys.modules, {"RNS": rns, "LXMF": lxmf}), allow_rns_egress():
        yield bridge


def _bridge_one(b, msg):
    with bt.message(msg, b._leg_source(msg)):
        b._process_mesh_to_rns(msg)


def _prove(lxm):
    t = threading.Thread(target=lambda: lxm.register_delivery_callback
                         .call_args[0][0](MagicMock()))
    t.start()
    t.join(5)


def test_one_peer_up_one_silent(live):
    _bridge_one(live, _mesh_message())
    _prove(live.made[0])   # LXMF proves on ITS thread: no ambient trace there

    assert _legs() == {("rns", UP): "delivered", ("rns", OFF): "sent_no_proof"}


def test_one_peer_up_one_with_no_path(live):
    live.fake_rns.Transport.has_path.side_effect = lambda h: h.hex() == UP
    _bridge_one(live, _mesh_message())
    _prove(live.made[0])

    assert _legs() == {("rns", UP): "delivered", ("rns", OFF): "failed"}


def test_the_same_text_twice_is_two_entries_and_one_proof_covers_one(live):
    _bridge_one(live, _mesh_message())
    _bridge_one(live, _mesh_message())
    _prove(live.made[0])
    _prove(live.made[1])

    assert len(_traces()["messages"]) == 2
    assert set(_legs(0).values()) == {"sent_no_proof"}   # newest first
    assert set(_legs(1).values()) == {"delivered"}


def test_a_failed_proof_reads_failed(live):
    _bridge_one(live, _mesh_message())
    live.made[1].register_failed_callback.call_args[0][0](MagicMock())

    assert _legs()[("rns", OFF)] == "failed"


def test_no_destination_configured_is_said(live):
    live.config.rns.get_lxmf_destinations = lambda: []
    _bridge_one(live, _mesh_message())

    assert _traces()["messages"][0]["legs"][0]["reason"] == \
        "no RNS destination configured"


def test_the_failure_mark_does_not_move_the_delivery_counts(live):
    live.fake_rns.Transport.has_path.side_effect = lambda h: False
    before = dc.get_singleton().snapshot()["state_totals"]
    _bridge_one(live, _mesh_message())

    assert dc.get_singleton().snapshot()["state_totals"] == before


# ── across the persistent queue ──────────────────────────────────────

def test_a_queued_row_carries_its_trace_and_its_receiver(queue):
    with bt.message(_msg(), "mqtt"):
        mid = queue.enqueue({"message": "x", "destination_hash": OFF}, "rns",
                            source="mqtt")
    assert _legs() == {("rns", OFF): "queued"}
    queue.mark_delivered(mid)
    assert _legs() == {("rns", OFF): "sent_no_proof"}
    dc.record(dc.DeliveryState.CONFIRMED, mid, protocol="rns", source="mqtt")
    assert _legs() == {("rns", OFF): "delivered"}


def test_a_replay_continues_the_same_message(queue):
    with bt.message(_msg(), "mqtt"):
        queue.enqueue({"content": "x", "source_id": "!a"}, "rns_xform",
                      source="mqtt")
    assert _legs() == {("rns", ""): "queued"}

    def replay(_payload):
        dc.record(dc.DeliveryState.SENT, "lxmf-1", protocol="rns",
                  source="mqtt", recipient=UP)
        return True
    queue.register_sender("rns_xform", replay)
    queue.process_once()

    assert len(_traces()["messages"]) == 1
    assert _legs() == {("rns", UP): "sent_no_proof"}


def test_a_copy_suppressed_at_dispatch_is_not_sent(queue):
    with bt.message(_msg(), "rns"):
        queue.enqueue({"message": "x", "destination": None}, "meshtastic",
                      source="rns")

    def suppressed(payload):
        bt.mark("not_sent", "meshtastic", bt.BROADCAST, "already on the radio",
                event_id=payload["_queue_msg_id"])
        return True
    queue.register_sender("meshtastic", suppressed)
    queue.process_once()

    assert _legs() == {("meshtastic", "^all"): "not_sent"}


def test_the_trace_never_reaches_dedup(queue):
    payload = {"message": "same", "destination": "!1"}
    for _ in range(2):
        with bt.message(_msg(), "rns"):
            last = queue.enqueue(payload, "meshtastic", source="rns")
    assert last is None                       # still a duplicate
    assert bt.TRACE_KEY not in payload        # caller's dict untouched
    assert list(_legs(0).values()) == ["not_sent"]
    assert _legs(1) == {("meshtastic", "!1"): "queued"}


def test_untraced_traffic_makes_no_entry(queue):
    queue.enqueue({"message": "canary"}, "rns", source="local")
    assert _traces()["messages"] == []


def test_what_the_gateway_authors_is_not_a_leg_of_the_message():
    with bt.message(_msg(), "meshtastic"):
        dc.record(dc.DeliveryState.SENT, "notice", protocol="meshtastic",
                  source="local")
        bt.mark("failed", "meshtastic", source="local", reason="x")
    assert _traces()["messages"][0]["legs"] == []


def test_the_ambient_trace_ends_with_the_message():
    with bt.message(_msg(), "rns"):
        assert bt.for_event("rns")
    assert bt.for_event("rns") == ""


def test_a_second_hand_off_continues_the_trace():
    m = _msg()
    with bt.message(m, "rns"):
        first = bt.for_event("rns")
    with bt.message(m, "rns"):
        assert bt.for_event("rns") == first
    assert len(_traces()["messages"]) == 1


@pytest.mark.parametrize("dest,rcpt", [(None, "^all"), ("!0000000a", "!0000000a")])
def test_the_cli_fallback_send_names_its_receiver(dest, rcpt):
    from gateway.mqtt_bridge_handler import MQTTBridgeHandler
    h = MQTTBridgeHandler.__new__(MQTTBridgeHandler)
    h._truncate_if_needed = lambda m, destination=None: m
    h._send_via_http_protobuf = lambda *a, **k: False
    h._send_via_cli = lambda *a: True
    with bt.message(_msg(), "rns"):
        assert h.send_text("x", dest, 0, source="rns") is True
    assert list(_legs()) == [("meshtastic", rcpt)]


# ── the judge ────────────────────────────────────────────────────────

def _ev(i, state, rcpt=UP, proto="rns", drop=None, benign=False):
    return dict(id=i, state=state, protocol=proto, recipient=rcpt,
                drop_reason=drop, benign=benign)


def _mk(kind, rcpt=UP, proto="rns", reason="r", event_id=""):
    return dict(kind=kind, protocol=proto, recipient=rcpt, reason=reason,
                event_id=event_id)


def _judge(ev, mk=()):
    return [(l["recipient"], l["state"]) for l in bt.judge(list(ev), list(mk))]


def test_a_message_in_parts_is_delivered_only_when_every_part_is():
    assert _judge([_ev("1", "confirmed"), _ev("2", "sent")]) == [
        (UP, "sent_no_proof")]
    assert _judge([_ev("1", "confirmed"), _ev("2", "confirmed")]) == [
        (UP, "delivered")]


def test_order_of_arrival_does_not_matter():
    assert _judge([_ev("1", "confirmed"), _ev("1", "sent")]) == [(UP, "delivered")]


def test_a_requeued_failure_is_the_queue_rows_story():
    assert _judge([_ev("q", "queued")], [_mk("failed")]) == [(UP, "queued")]


def test_a_failure_nobody_requeued_stays_failed_beside_a_sent_part():
    assert _judge([_ev("1", "sent")], [_mk("failed")]) == [(UP, "failed")]


def test_one_requeue_answers_for_one_failure():
    assert _judge([_ev("q", "confirmed"), _ev("q", "queued")],
                  [_mk("failed"), _mk("failed")]) == [(UP, "failed")]


def test_a_broadcast_is_never_delivered_by_silence():
    assert _judge([_ev("1", "sent", "^all", "meshtastic")]) == [
        ("^all", "sent_broadcast")]


def test_a_receiver_not_recorded_is_not_called_a_broadcast():
    assert bt.recipient_of({"message": "x"}) == ""
    assert bt.recipient_of({"message": "x", "destination": None}) == "^all"
    assert _judge([_ev("1", "sent", "", "meshtastic")]) == [("", "sent_no_proof")]


def test_an_unrecognised_event_state_is_unknown():
    assert _judge([_ev("1", "teleported")]) == [(UP, "unknown")]


def test_a_hand_off_to_a_radio_worker_waits_for_its_own_event():
    hand = _mk("handed", "^all", "meshcore", "", event_id="m1")
    sent = lambda i: _ev(i, "sent", "^all", "meshcore")  # noqa: E731
    assert _judge([], [hand]) == [("^all", "queued")]
    assert _judge([sent("m1")], [hand]) == [("^all", "sent_broadcast")]
    assert _judge([sent("m2")], [hand]) == [("^all", "queued")]
    assert _judge([], [{**hand, "stale": True}]) == [("^all", "unknown")]


def test_a_queue_rows_sent_proves_nothing_until_the_radio_sent_it():
    hand = _mk("handed", "^all", "meshcore", "", event_id="q")
    row = [_ev("q", "queued", "^all", "meshcore"), _ev("q", "sent", "^all", "meshcore")]
    assert _judge(row, [hand]) == [("^all", "queued")]
    assert _judge(row, [{**hand, "stale": True}]) == [("^all", "unknown")]
    assert _judge(row, [hand, _mk("aired", "^all", "meshcore", "", "q")]) == [
        ("^all", "sent_broadcast")]
    assert _judge(row, [hand, _mk("lost", "^all", "meshcore", "r", "q")]) == [
        ("^all", "failed")]
    assert _judge(row + [_ev("q", "dropped", "^all", "meshcore", "x")], [hand]) == [
        ("^all", "failed")]


def test_a_receipt_mark_proves_its_own_event_and_no_other():
    proof = _mk("delivered", bt.CONTACT, "meshcore", "", event_id="m1")
    ev = lambda i: _ev(i, "sent", bt.CONTACT, "meshcore")  # noqa: E731
    assert _judge([ev("m1")], [proof]) == [(bt.CONTACT, "delivered")]
    assert _judge([ev("m2")], [proof]) == [(bt.CONTACT, "sent_no_proof")]
    assert _judge([ev("m2")], [{**proof, "event_id": ""}]) == [
        (bt.CONTACT, "sent_no_proof")]


@pytest.mark.parametrize("step", [bt.HANDOFF_WAIT_S + 1, -3600])
def test_a_hand_off_with_no_result_ends_as_unknown(monkeypatch, step):
    with bt.message(_msg(), "rns"):
        bt.plan("meshcore", [""])
        bt.mark("handed", "meshcore", "^all", event_id="m1")
    assert _legs() == {("meshcore", "^all"): "queued"}
    now = bt.time.time()
    monkeypatch.setattr(bt.time, "time", lambda: now + step)
    assert _legs() == {("meshcore", "^all"): "unknown"}


def test_a_gateway_that_traces_says_so():
    assert _traces()["since"] is None
    bt.say_tracing()
    assert _traces()["since"] > 0


# ── honesty of the reader ────────────────────────────────────────────

def test_a_message_older_than_the_ring_is_hidden_and_counted(monkeypatch):
    c = dc.get_singleton()
    monkeypatch.setattr(c, "_ring_cap", 3)
    with bt.message(_msg(), "rns"):
        dc.record(dc.DeliveryState.SENT, "old", protocol="rns", source="rns")
    for i in range(4):
        dc.record(dc.DeliveryState.SENT, f"n{i}", protocol="rns", source="local")
    assert _traces()["messages"] == [] and _traces()["hidden"] == 1


def test_an_unreadable_record_is_none_not_empty():
    with dc.get_singleton()._connect() as conn:
        conn.execute("DROP TABLE traces")
    assert _traces() is None


def test_a_failed_trace_write_never_raises_and_is_counted():
    with dc.get_singleton()._connect() as conn:
        conn.execute("DROP TABLE trace_marks")
        conn.commit()
    with bt.message(_msg(), "rns"):
        bt.mark("failed", "rns")
    with dc.get_singleton()._connect() as conn:
        bt.init_schema(conn)
        conn.commit()
    assert _traces()["write_errors"] == 2       # the mark, and the prune
    assert len(_traces()["messages"]) == 1      # the message is still there


def test_an_existing_db_gains_the_column(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE events (ts REAL NOT NULL, id TEXT NOT NULL "
              "DEFAULT '', state TEXT NOT NULL, protocol TEXT, drop_reason "
              "TEXT, note TEXT NOT NULL DEFAULT '')")
    c.commit()
    c.close()
    d = dc.DeliveryCounters(db_path=p)
    d.record(dc.DeliveryState.SENT, "x", protocol="rns")
    assert d.snapshot()["traces"]["messages"] == []
    assert d.snapshot()["recent"][-1]["id"] == "x"


def test_the_record_holds_no_text(live):
    _bridge_one(live, _mesh_message("a private sentence"))
    assert "a private sentence" not in json.dumps(dc.snapshot())


# ── the screen ───────────────────────────────────────────────────────

NOW = 1_800_000_000.0


def _screen(tmp_path, snap):
    p = tmp_path / view._DELIVERY_SNAPSHOT_SUBPATH
    os.makedirs(p.parent, exist_ok=True)
    p.write_text(json.dumps({"schema": 1, "ts": NOW - 5, "snapshot": snap}))
    return view.render_messages(home=str(tmp_path), now=NOW)


def test_the_screen_words_every_state():
    assert set(view.WORDS) == set(bt.STATES)


def test_the_screen_shows_the_real_snapshot(tmp_path, live):
    live.fake_rns.Transport.has_path.side_effect = lambda h: h.hex() == UP
    _bridge_one(live, _mesh_message())
    _prove(live.made[0])
    out = _screen(tmp_path, dc.snapshot())

    assert "from meshtastic !a1b2c3d4" in out
    assert "rns aaaaaaaa: delivered" in out
    assert "rns bbbbbbbb: FAILED: no path" in out


@pytest.mark.parametrize("snap,says", [
    ({}, "older than per-message tracing"),
    ({"traces": None}, "could not read its own message record"),
    ({"traces": {"messages": [], "hidden": 0, "write_errors": 0}},
     "No message has been bridged"),
    ({"traces": {"messages": [{"ts": NOW, "source": "rns", "legs": []}]}},
     "no send was recorded"),
    ({"traces": {"messages": [{"ts": NOW, "legs": [{"state": "new"}]}]}},
     "newer than this screen"),
    ({"traces": {"messages": ["junk"], "hidden": 7, "write_errors": 2}},
     "7 older message(s) not shown"),
])
def test_the_screen_never_passes_blindness_off_as_quiet(tmp_path, snap, says):
    out = " ".join(_screen(tmp_path, snap).split())
    assert says in out and "delivered:" not in out


def test_a_stale_record_is_unknown(tmp_path):
    _screen(tmp_path, {"traces": {"messages": []}})
    out = view.render_messages(home=str(tmp_path), now=NOW + 86400)
    assert "UNKNOWN" in out


# ── review r1 (Fable by running, 2026-12-22) ─────────────────────────

def _two(queue, first, second):
    """Newest first: (second message's legs, first message's legs)."""
    with bt.message(_msg(), "rns"):
        first()
    with bt.message(_msg(), "rns"):
        second()
    return _legs(0), _legs(1)


def test_a_shed_row_is_charged_to_its_own_message(tmp_path):
    from gateway.message_queue import MessagePriority
    q = PersistentMessageQueue(db_path=str(tmp_path / "s.db"), max_queue_size=1)
    new, old = _two(
        q,
        lambda: q.enqueue({"message": "a", "destination": "!1"}, "meshtastic",
                          source="rns", priority=MessagePriority.LOW),
        lambda: q.enqueue({"message": "b", "destination": "!2"}, "meshtastic",
                          source="rns", priority=MessagePriority.HIGH))
    q.stop_processing()
    assert old == {("meshtastic", "!1"): "failed"}
    assert new == {("meshtastic", "!2"): "queued"}


def test_a_stale_row_is_charged_to_its_own_message(queue):
    def _age_then_clean():
        with queue._get_connection() as conn:
            conn.execute("UPDATE messages SET status='in_progress', "
                         "retry_count=9, updated_at='2020-01-01T00:00:00'")
        queue.cleanup_stale()
    new, old = _two(
        queue,
        lambda: queue.enqueue({"message": "a", "destination": "!1"},
                              "meshtastic", source="rns"),
        _age_then_clean)
    assert old == {("meshtastic", "!1"): "failed"}
    assert new == {}


def test_a_clock_step_back_never_hides_a_silent_receiver(monkeypatch):
    c = dc.get_singleton()
    monkeypatch.setattr(c, "_ring_cap", 4)
    clock = [5000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    with bt.message(_msg(), "rns"):
        dc.record(dc.DeliveryState.SENT, "off", protocol="rns", source="rns",
                  recipient=OFF)
        dc.record(dc.DeliveryState.SENT, "up", protocol="rns", source="rns",
                  recipient=UP)
    dc.record(dc.DeliveryState.CONFIRMED, "up", protocol="rns", source="rns")
    clock[0] = 1000.0
    for i in range(3):
        with bt.message(_msg(), "rns"):
            dc.record(dc.DeliveryState.SENT, f"n{i}", protocol="rns",
                      source="rns", recipient=UP)
    assert "delivered" not in [l["state"] for m in _traces()["messages"]
                               for l in m["legs"]]
    assert _traces()["hidden"] >= 1


def test_a_receiver_never_tried_is_said(live):
    live._reply_routing_on = lambda: True
    live._reply_excluded = lambda *a, **k: False
    live._peer_gateway_hash_set = lambda: set()
    # an error after the first send: the step that follows each send raises
    live._sessions_on = MagicMock(side_effect=[False, RuntimeError("boom")])
    _bridge_one(live, _mesh_message())
    _prove(live.made[0])
    assert len(live.made) == 1
    assert _legs() == {("rns", UP): "delivered", ("rns", OFF): "failed"}


def test_failed_writes_are_counted_when_nothing_can_be_written(monkeypatch):
    c = dc.get_singleton()
    real = c._connect

    def read_only():
        conn = real()
        conn.execute("PRAGMA query_only=1")
        return conn
    monkeypatch.setattr(c, "_connect", read_only)
    with bt.message(_msg(), "rns"):
        bt.mark("failed", "rns")
    assert _traces()["write_errors"] >= 2


@pytest.mark.parametrize("traces,extra", [
    ({"messages": [], "hidden": 7, "write_errors": 0}, {}),
    ({"messages": [], "hidden": 0, "write_errors": 2}, {}),
    ({"messages": [], "hidden": 0, "write_errors": 0},
     {"health": {"consecutive_write_errors": 3}}),
])
def test_an_empty_list_with_known_gaps_is_not_quiet(tmp_path, traces, extra):
    out = _screen(tmp_path, {"traces": traces, **extra})
    assert "No message has been bridged" not in out and "UNKNOWN" in out


def test_a_refusal_on_a_replay_keeps_its_reason():
    legs = bt.judge([_ev("q", "queued", "", "rns_xform"),
                     _ev("q", "sent", "", "rns_xform")],
                    [_mk("failed", "", reason="private DM")])
    assert [(l["state"], l["reason"]) for l in legs] == [("failed", "private DM")]


def test_a_duplicate_names_its_receiver(queue):
    for _ in range(2):
        with bt.message(_msg(), "rns"):
            queue.enqueue({"message": "s", "destination": "!1"}, "meshtastic",
                          source="rns")
    assert _legs(0) == {("meshtastic", "!1"): "not_sent"}


# ── review r2 (Fable by running, 2026-12-22): the plan is written first ──

def _lose_one_event(monkeypatch, lost_id):
    import sqlite3
    c = dc.get_singleton()
    real = c._persist

    def flaky(event, *a, **k):
        if event.id == lost_id:
            raise sqlite3.OperationalError("database is locked")
        return real(event, *a, **k)
    monkeypatch.setattr(c, "_persist", flaky)


def test_a_lost_event_leaves_unknown_and_a_warning(monkeypatch, tmp_path):
    _lose_one_event(monkeypatch, "off")
    with bt.message(_msg(), "meshtastic"):
        bt.plan("rns", [UP, OFF])
        for i, r in (("off", OFF), ("up", UP)):
            dc.record(dc.DeliveryState.SENT, i, protocol="rns",
                      source="meshtastic", recipient=r)
    dc.record(dc.DeliveryState.CONFIRMED, "up", protocol="rns",
              source="meshtastic")
    assert _legs() == {("rns", UP): "delivered", ("rns", OFF): "unknown"}
    assert _traces()["write_errors"] == 1
    out = _screen(tmp_path, dc.get_singleton().snapshot())
    assert "1 record write(s) failed" in out


def test_the_real_fan_out_writes_its_plan(live, monkeypatch):
    monkeypatch.setattr(live, "send_to_rns", lambda *a, **k: True)
    _bridge_one(live, _mesh_message())   # sends that record nothing at all
    assert _legs() == {("rns", UP): "unknown", ("rns", OFF): "unknown"}


def test_a_transport_with_no_outcome_is_unknown_beside_a_delivered_one():
    with bt.message(_msg(), "rns", "meshtastic"):
        dc.record(dc.DeliveryState.SENT, "m", protocol="meshcore", source="rns")
    dc.record(dc.DeliveryState.CONFIRMED, "m", protocol="meshcore", source="rns")
    assert _legs() == {("meshcore", ""): "delivered",
                       ("meshtastic", ""): "unknown"}


@pytest.mark.parametrize("marks,legs", [
    # the whole message waits / failed: that verdict speaks for the receivers
    ([("planned", UP), ("failed", "")], [("", "failed")]),
    ([("planned", UP), ("failed", UP)], [(UP, "failed")]),
    ([("planned", ""), ("failed", UP)], [(UP, "failed")]),
    ([("planned", UP)], [(UP, "unknown")]),
])
def test_a_plan_is_answered_by_any_verdict_that_covers_it(marks, legs):
    got = bt.judge([], [_mk(k, r) for k, r in marks])
    assert [(l["recipient"], l["state"]) for l in got] == legs


def test_lost_writes_survive_in_the_record_once_it_works_again():
    bt.note_lost()
    with bt.message(_msg(), "rns"):
        pass
    assert bt._unsaved == 0
    assert _traces()["write_errors"] == 1


@pytest.mark.parametrize("down,want", [
    ("meshtastic", {("meshtastic", "^all"): "failed",
                    ("rns", UP): "sent_no_proof", ("rns", OFF): "sent_no_proof"}),
    ("rns", {("meshtastic", "^all"): "unknown", ("rns", UP): "failed",
             ("rns", OFF): "failed"}),
])
def test_a_meshcore_message_names_the_transport_it_skipped(live, down, want):
    from gateway.bridge_health import SubsystemState as S
    live.health.get_subsystem_state = lambda n: (
        S.DISCONNECTED if n == down else S.HEALTHY)
    live._mesh_handler = MagicMock()   # accepts, records nothing
    msg = SimpleNamespace(source_id="mc1", source_address="mc1", content="hi",
                          text="hi", metadata={}, is_broadcast=True)
    with bt.message(msg, "meshcore"):
        live._process_meshcore_to_bridge(msg)
    assert _legs() == want


def test_the_tcp_handler_marks_a_copy_it_suppresses(monkeypatch):
    from gateway import meshtastic_handler as mh
    monkeypatch.setattr(mh, "dual_path_dedup_enabled", lambda *_a: True)
    monkeypatch.setattr(mh, "dual_path_dedup_window_s", lambda *_a: 60)
    monkeypatch.setattr(mh, "get_rf_tx_registry", lambda: SimpleNamespace(
        seen_namespace_within=lambda *_a: "text"))
    h = MagicMock(stats={}, _stats_lock=threading.Lock())
    with bt.message(_msg(), "rns"):
        dc.record(dc.DeliveryState.QUEUED, "q1", protocol="meshtastic",
                  source="rns", recipient=bt.BROADCAST)
        assert mh.MeshtasticHandler.queue_send(
            h, {"message": "x", "destination": None, "_queue_msg_id": "q1"}) is True
    dc.record(dc.DeliveryState.SENT, "q1", protocol="meshtastic", source="rns")
    assert _legs() == {("meshtastic", "^all"): "not_sent"}


# ── review r3 (Fable by running, 2026-12-22): the MeshCore hand-off ──

@pytest.fixture
def with_meshcore(live):
    live._meshcore_handler = MagicMock(can_broadcast=True)
    while not live._bridge_to_meshcore_queue.empty():
        live._bridge_to_meshcore_queue.get_nowait()
    return live


def _fan_out(b, **over):
    msg = _mesh_message()
    for k, v in over.items():
        setattr(msg, k, v)
    with bt.message(msg, "meshtastic", "rns"):
        b._process_mesh_to_rns(msg)
        b._fan_out_to_meshcore(msg)


def test_a_meshcore_copy_nobody_picked_up_is_unknown(with_meshcore):
    _fan_out(with_meshcore)
    assert with_meshcore._bridge_to_meshcore_queue.qsize() == 1
    assert _legs()[("meshcore", "")] == "unknown"


def test_a_meshcore_send_that_raises_is_not_silent(with_meshcore, monkeypatch):
    b = with_meshcore
    monkeypatch.setattr(b, "send_to_meshcore",
                        MagicMock(side_effect=RuntimeError("boom")))
    _fan_out(b)
    msg = b._bridge_to_meshcore_queue.get_nowait()
    with bt.message(msg, "meshtastic"):
        b._process_bridge_to_meshcore(msg)
    assert _legs()[("meshcore", "")] == "unknown"


def test_internet_traffic_kept_off_meshcore_says_so(with_meshcore):
    _fan_out(with_meshcore, via_internet=True)
    assert with_meshcore._bridge_to_meshcore_queue.empty()
    assert _legs()[("meshcore", "")] == "not_sent"


def test_saving_the_lost_count_never_makes_another_thread_wait(monkeypatch):
    bt.note_lost()
    waited = []

    class Conn:
        def execute(self, *_a):
            t = threading.Thread(target=bt.note_lost, daemon=True)
            t.start()
            t.join(2)
            waited.append(t.is_alive())
            raise __import__("sqlite3").OperationalError("locked")
    bt._save_lost(Conn())   # a failed save is not another lost record
    assert waited == [False]
    assert bt._unsaved == 2


# ── review r4 (Fable by running, 2026-12-22): fourth of one class ──

def _unplanned_fan_outs(src, name="<src>"):
    """Loops that send to RNS receivers with no plan written before them."""
    import ast
    loops = (ast.For, ast.While, ast.ListComp, ast.SetComp, ast.DictComp,
             ast.GeneratorExp)

    def calls(node, attr):
        return [n.lineno for n in ast.walk(node) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute) and n.func.attr == attr]
    bad = []
    for fn in ast.walk(ast.parse(src)):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            plans = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Attribute)
                     and n.func.attr == "plan" and n.args
                     and getattr(n.args[0], "value", None) == "rns"]
            bad += [f"{name}:{n.lineno} {fn.name}" for n in ast.walk(fn)
                    if isinstance(n, loops) and calls(n, "send_to_rns")
                    and not any(p < n.lineno for p in plans)]
    return bad


def test_every_fan_out_to_rns_writes_its_plan_first():
    from pathlib import Path
    gw = Path(bt.__file__).parent
    found, bad = 0, []
    for p in sorted(gw.rglob("*.py")):
        src = p.read_text(encoding="utf-8")
        found += src.count("bridge_trace.plan(\"rns\"")
        bad += _unplanned_fan_outs(src, p.name)
    assert bad == []
    assert found >= 3   # the scan saw the real fan-outs, not an empty tree


@pytest.mark.parametrize("body,caught", [
    ("for d in ds:\n  self.send_to_rns(m, d)", True),
    ("n = sum(1 for d in ds if self.send_to_rns(m, d))", True),
    ("for d in ds:\n  bridge_trace.plan('rns', [d])\n  self.send_to_rns(m, d)", True),
    ("bridge_trace.plan('rns', ds)\n for d in ds:\n  self.send_to_rns(m, d)", False),
    ("self.send_to_rns(m, d)", False),
    ("bridge_trace.plan('meshtastic', ds)\n for d in ds:\n  self.send_to_rns(m, d)", True),
])
def test_the_fan_out_guard_can_fail(body, caught):
    assert bool(_unplanned_fan_outs("def f(self, m, ds):\n " + body)) is caught


def test_a_peer_gateway_whose_record_is_lost_is_unknown(live, monkeypatch):
    live.config.rns.get_peer_gateway_destinations = lambda: [UP, OFF, "junk"]
    live._lxmf_source = SimpleNamespace(hash=b"\x01" * 16)
    monkeypatch.setattr(live, "send_to_rns", lambda *a, **k: True)
    msg = SimpleNamespace(source_id="cc" * 16, title="t", metadata={},
                          source_network="rns", content_id="")
    with bt.message(msg, "rns"):
        live._maybe_relay_to_peers(msg, "hi")
    assert _legs() == {("rns", UP): "unknown", ("rns", OFF): "unknown"}


def test_an_echo_kept_off_meshcore_says_so(with_meshcore):
    _fan_out(with_meshcore, content="[RNS:abcd] hi")
    assert _legs()[("meshcore", "")] == "not_sent"


def test_any_failure_to_save_the_lost_count_keeps_it():
    for _ in range(5):
        bt.note_lost()
    bt._save_lost(MagicMock(execute=MagicMock(side_effect=RuntimeError("x"))))
    assert bt._unsaved == 5


# ── review r5 (Fable by running, 2026-12-22): every way out of RNS→mesh ──

NOT_RELAYED = {("rns", UP): "failed", ("rns", OFF): "failed"}


@pytest.fixture
def with_peers(live):
    from gateway.bridge_health import SubsystemState as S
    live.config.rns.get_peer_gateway_destinations = lambda: [UP, OFF]
    live._lxmf_source = SimpleNamespace(hash=b"\x01" * 16)
    live._mesh_handler = MagicMock()
    live.radio = S.HEALTHY
    live.health.get_subsystem_state = lambda n: live.radio
    return live


@pytest.fixture
def queue_mode(with_peers, queue):
    # patch(), not monkeypatch: the bridge fixture patches this same flag, and
    # monkeypatch undoes AFTER it, leaving the flag off for every later test.
    with patch("gateway.rns_bridge.HAS_PERSISTENT_QUEUE", True):
        with_peers._persistent_queue = queue
        with_peers.config.bridge_mode = "mqtt_bridge"
        yield with_peers


def _from_rns(b, **meta):
    _from_rns_text(b, "hi", **meta)


def _from_rns_text(b, text, **meta):
    from gateway.rns_bridge import BridgedMessage
    msg = BridgedMessage(source_network="rns", source_id="cc" * 16,
                         destination_id=None, content=text, is_broadcast=True,
                         title="t", metadata=meta)
    with bt.message(msg, "rns", "meshtastic"), b._peer_relay_owed(msg):
        b._handle_rns_to_mesh(msg)


def _rns_legs():
    return {k: v for k, v in _legs().items() if k[0] == "rns"}


def test_a_relayed_message_shows_each_peer(with_peers):
    _from_rns(with_peers)
    assert _rns_legs() == {("rns", UP): "sent_no_proof",
                           ("rns", OFF): "sent_no_proof"}


@pytest.mark.parametrize("how", ["refused", "raises", "down"])
def test_peers_never_relayed_to_read_failed(with_peers, how):
    from gateway.bridge_health import SubsystemState as S
    b = with_peers
    if how == "refused":
        b._mesh_handler.send_text.return_value = False
    elif how == "raises":
        b._mesh_handler.send_text.side_effect = RuntimeError("boom")
    else:
        b.radio = S.DISCONNECTED
    _from_rns(b)
    assert b.made == []          # the relay itself is unchanged: not tried
    assert _rns_legs() == NOT_RELAYED


def test_a_raise_after_the_relay_does_not_call_it_failed(with_peers, monkeypatch):
    b = with_peers
    real = b._maybe_relay_to_peers

    def then_boom(*a):
        real(*a)
        raise RuntimeError("after")
    monkeypatch.setattr(b, "_maybe_relay_to_peers", then_boom)
    _from_rns(b)
    assert set(_rns_legs().values()) == {"sent_no_proof"}


@pytest.mark.parametrize("meta,want", [
    ({"lxmf_fields": {"meshforge_relayed_by": UP}}, {}),
    ({"source_verified": False}, {("rns", ""): "not_sent"}),
])
def test_a_message_never_meant_for_peers_owes_them_nothing(with_peers, meta, want):
    with_peers._mesh_handler.send_text.return_value = False
    _from_rns(with_peers, **meta)
    assert _rns_legs() == want


def test_a_repeat_is_not_called_a_failed_relay(queue_mode):
    b = queue_mode
    _from_rns(b)
    assert set(_rns_legs().values()) == {"sent_no_proof"}
    _from_rns(b)
    assert set(_rns_legs().values()) == {"not_sent"}   # the second copy


def test_a_copy_already_on_the_radio_is_not_a_failed_relay(with_peers, monkeypatch):
    from gateway import _rns_bridge_xform as xf
    monkeypatch.setattr(with_peers, "_dual_path_dedup_on", lambda: True)
    monkeypatch.setattr(with_peers, "_dual_path_dedup_window", lambda: 60)
    monkeypatch.setattr(xf, "get_rf_tx_registry", lambda: SimpleNamespace(
        seen_namespace_within=lambda *_a: "text"))
    _from_rns(with_peers)
    assert set(_rns_legs().values()) == {"not_sent"}


@pytest.mark.parametrize("break_it", ["fields", "targets"])
def test_a_broken_record_never_stops_the_message(with_peers, monkeypatch, break_it):
    b, handled = with_peers, []
    monkeypatch.setattr(b, "_handle_rns_to_mesh", handled.append)
    if break_it == "targets":
        monkeypatch.setattr(b, "_relay_targets",
                            MagicMock(side_effect=RuntimeError("boom")))
    _from_rns(b, **({"lxmf_fields": "junk"} if break_it == "fields" else {}))
    assert len(handled) == 1
    assert _traces()["write_errors"] == 1


def test_an_empty_message_is_not_called_a_duplicate(queue_mode):
    # review r6: no chunk, so nothing was suppressed and nothing was sent
    from gateway.rns_bridge import BridgedMessage
    b = queue_mode
    msg = BridgedMessage(source_network="rns", source_id="cc" * 16, title="t",
                         destination_id=None, content="", is_broadcast=True,
                         metadata={})
    with bt.message(msg, "rns", "meshtastic"), b._peer_relay_owed(msg):
        b._handle_rns_to_mesh(msg)
    got = {(l["state"], l["reason"]) for l in _traces()["messages"][0]["legs"]
           if l["protocol"] == "rns"}
    assert got == {("not_sent", "empty message, nothing to send")}
