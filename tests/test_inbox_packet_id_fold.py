"""BIC-2 step 1 — the inbox joins one send to its copies on the radio's PACKET ID.

INBOX-T findings (`.claude/research/landscape_2026_11_09.md` §C):
  F1  ``_fold_duplicates`` matched an echo on channel + text + <= 10 s, with no
      sender and no wire fact: a STRANGER posting the same text on the same
      channel inside the window (an MQTT-heard row has no SNR) vanished, and
      my send was upgraded to ``radio_echo`` on someone else's packet.
  F2  ``/api/inbox`` rows carried no ``packet_id`` — the heard-by join had
      nothing to join on.
  F3  ``send()`` treated a packet id of ``0`` / ``False`` as handed off.

The cure is a wire fact (memory: composable — decide on a slot/identity, never
text): received rows keep the radio's packet id, and when BOTH rows carry one
the fold matches on the id alone. A row with no id (stored before this change)
keeps the legacy text/time match — those age out of the store.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from utils.radio_send import SendResult

from commands import messaging
from commands.base import CommandResult
from utils import inbox_api
from utils import message_listener as ml


def _db(**kw):
    base = {"id": 1, "timestamp": "2026-10-22 03:21:08", "network": "meshtastic",
            "from_id": "!6201ce25", "to_id": None, "content": "Hey there ",
            "channel": 1, "is_dm": False, "snr": None, "rssi": None,
            "delivered": True, "packet_id": None}
    base.update(kw)
    return base


# ── F1: the fold decides on the packet id ────────────────────────────────

def test_a_strangers_same_text_with_its_own_packet_id_is_never_folded():
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, from_id="!0000beef", packet_id=0x2002)]   # MQTT-heard, no SNR
    (t,) = inbox_api.build_threads(rows)
    assert [(m["direction"], m["state"]) for m in t["messages"]] == \
        [("out", "handed_off"), ("in", "received")]


def test_the_echo_with_my_packet_id_folds_even_past_the_text_window():
    # the id is the proof; a slow uplink (30 s) does not un-prove it
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, packet_id=0x1001, timestamp="2026-10-22 03:21:38")]
    (t,) = inbox_api.build_threads(rows)
    assert [(m["direction"], m["state"]) for m in t["messages"]] == [("out", "radio_echo")]


def test_one_echo_upgrades_only_the_send_that_owns_its_id():
    # two identical sends in one second: the echo of the SECOND must not
    # confirm the first
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, from_id="local", packet_id=0x1002),
            _db(id=3, packet_id=0x1002)]
    (t,) = inbox_api.build_threads(rows)
    assert [(m["id"], m["state"]) for m in t["messages"]] == \
        [(1, "handed_off"), (2, "radio_echo")]


def test_legacy_rows_without_ids_keep_the_old_text_match():
    rows = [_db(id=1, from_id="local"), _db(id=2)]
    (t,) = inbox_api.build_threads(rows)
    assert [m["state"] for m in t["messages"]] == ["radio_echo"]


def test_an_id_on_only_one_side_never_falls_back_to_text():
    # the received row carries a wire id that is not my send's → it is a
    # different packet, even though my (pre-step-1) send has no id to compare
    rows = [_db(id=1, from_id="local"), _db(id=2, packet_id=0x2002)]
    (t,) = inbox_api.build_threads(rows)
    assert [m["state"] for m in t["messages"]] == ["handed_off", "received"]


def test_encrypted_leg_twins_with_different_ids_are_two_messages():
    rows = [_db(id=1, from_id="!851a9fe7", content="ola", packet_id=0x3003),
            _db(id=2, from_id="!851a9fe7", content="ola", to_id="", channel=0,
                is_dm=True, packet_id=0x3004)]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


def test_encrypted_leg_twin_with_the_same_id_is_dropped():
    rows = [_db(id=1, from_id="!851a9fe7", content="ola", packet_id=0x3003),
            _db(id=2, from_id="!851a9fe7", content="ola", to_id="", channel=0,
                is_dm=True, packet_id=0x3003)]
    (t,) = inbox_api.build_threads(rows)
    assert t["key"] == "meshtastic:channel:1" and t["count"] == 1


# ── F2: the row says its packet id ────────────────────────────────────────

def test_every_message_row_carries_its_packet_id_or_none():
    rows = [_db(id=1, from_id="local", packet_id=0x79C4A807),
            _db(id=2, from_id="!0000beef", content="other")]
    (t,) = inbox_api.build_threads(rows)
    assert [m["packet_id"] for m in t["messages"]] == [0x79C4A807, None]


# ── F3: only a real packet id is a hand-off ───────────────────────────────

@pytest.mark.parametrize("bogus", [0, False, -5, 2 ** 32, "4242"])
def test_a_bogus_packet_id_is_not_a_hand_off(bogus):
    stored = []
    with patch("gateway.meshtastic_protobuf_client.send_text_direct_with_id",
               lambda **k: SendResult.sent(bogus)), \
         patch.object(inbox_api.messaging, "store_outgoing",
                      lambda **k: stored.append(k) or SimpleNamespace(success=True)):
        status, body = inbox_api.send({"text": "x", "dest_num": None,
                                       "to_id": None, "channel": 0})
    assert status == 502 and body["state"] == "not_sent"
    assert stored[0]["delivered"] is False and stored[0]["packet_id"] is None


# ── the listener legs store the wire id ───────────────────────────────────

def _capture_store():
    seen = []
    return seen, (lambda **k: seen.append(k) or SimpleNamespace(success=True))


def test_tcp_leg_stores_the_packets_id():
    seen, fake = _capture_store()
    lst = ml.MessageListener(store_messages=True)
    pkt = {"id": 0x79C4A807, "fromId": "!a1b2c3d4", "toId": "^all", "channel": 1,
           "decoded": {"portnum": "TEXT_MESSAGE_APP", "payload": b"hi"}}
    with patch("commands.messaging.store_incoming", fake):
        lst._handle_text_message(pkt, pkt["decoded"], "!a1b2c3d4")
    assert seen and seen[0]["packet_id"] == 0x79C4A807


def _mqtt(message_id):
    import datetime
    return SimpleNamespace(message_id=message_id, from_id="!a1b2c3d4", to_id="^all",
                           text="hi", channel=1, snr=None, rssi=None, hop_start=3,
                           timestamp=datetime.datetime.now())


@pytest.mark.parametrize("message_id, expect", [
    ("2042931207", 2042931207),          # the JSON leg's str(id)
    ("1731600000.123", None),            # the decoder's time.time() fallback
    ("", None),                          # encrypted leg with no id
    ("abc", None),
])
def test_mqtt_leg_stores_only_a_real_wire_id(message_id, expect):
    seen, fake = _capture_store()
    lst = ml.MessageListener(store_messages=True)
    with patch("commands.messaging.store_incoming", fake):
        lst._on_mqtt_message(_mqtt(message_id))
    assert seen and seen[0]["packet_id"] == expect


# ── one packet stored twice → one row (operator 11-14 20:12: "Oops doubled") ──
# Rows 6087/6088, 6089/6090, 6095/6096: this radio's own texts, sent from
# another client, stored twice 2-8 s apart. With ids kept, the wire fact
# (sender, packet id) merges them; without an id nothing does.

def test_one_packet_stored_twice_shows_once():
    rows = [_db(id=6089, content="Oops doubled", packet_id=0x4004),
            _db(id=6090, content="Oops doubled", packet_id=0x4004,
                timestamp="2026-10-22 03:21:16")]
    (t,) = inbox_api.build_threads(rows)
    assert [m["id"] for m in t["messages"]] == [6089]


def test_same_id_from_two_senders_is_two_messages():
    # a packet id is unique per SENDER, not per mesh
    rows = [_db(id=1, from_id="!0000beef", packet_id=0x4004),
            _db(id=2, from_id="!0000cafe", packet_id=0x4004)]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


def test_identical_text_without_ids_is_never_merged():
    # no wire fact → a real resend and a storage double look the same; keep both
    rows = [_db(id=1, content="Oops doubled"),
            _db(id=2, content="Oops doubled", timestamp="2026-10-22 03:21:16")]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


def test_two_copies_of_my_echo_fold_into_one_send():
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, packet_id=0x1001),
            _db(id=3, packet_id=0x1001, timestamp="2026-10-22 03:21:11")]
    (t,) = inbox_api.build_threads(rows)
    assert [(m["id"], m["state"]) for m in t["messages"]] == [(1, "radio_echo")]


def test_dedupe_is_counted_as_folded():
    rows = [_db(id=1, packet_id=0x4004), _db(id=2, packet_id=0x4004)]
    with patch.object(inbox_api.messaging, "get_messages",
                      return_value=CommandResult.ok("ok", data={"messages": rows})), \
         patch("utils.message_listener.get_listener_status", return_value={}):
        out = inbox_api.read_inbox()
    assert (out["message_count"], out["shown_count"], out["folded_count"]) == (2, 1, 1)


# ── review r1 (non-author, 2026-11-14) ─────────────────────────────────────

@pytest.mark.parametrize("raw, expect", [
    (0x79C4A807, 0x79C4A807), ("2042931207", 2042931207),
    (0, None), ("0", None), ("", None), (None, None), (True, None),
    ("1731600000.123", None), ("abc", None), ("\u00b2", None),
])
def test_one_wire_id_parser_absent_means_none_quietly(raw, expect, caplog):
    # r1 F9: an encrypted-leg id of 0 became "0" and logged a WARNING per
    # packet; absent / zero is "the wire carried none", not an impossible id
    assert messaging.wire_packet_id(raw) == expect
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_every_meshtastic_writer_passes_the_wire_id():
    # r1 F1: two gateway writers stored rows with NO id → the text fold, F1
    # still live on gateway boxes. A NEW writer that forgets fails here.
    import ast
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "src"
    missing, seen = [], 0
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr",
                    getattr(node.func, "id", None)) == "store_incoming"):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            net = kw.get("network")
            if isinstance(net, ast.Constant) and net.value != "meshtastic":
                continue                       # RNS / other: no Meshtastic id
            seen += 1
            if "packet_id" not in kw:
                missing.append(f"{path.relative_to(src)}:{node.lineno}")
    assert seen >= 4, f"walker found only {seen} meshtastic writers — blind?"
    assert not missing, missing


def test_an_id_echo_far_outside_the_heard_window_is_not_mine():
    # r1 F4: the id match had no bound at all
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, packet_id=0x1001, timestamp="2026-10-22 03:41:08")]  # +20 min
    (t,) = inbox_api.build_threads(rows)
    assert [m["state"] for m in t["messages"]] == ["handed_off", "received"]


def test_a_reused_id_with_different_text_is_two_messages():
    # r1 F5: a rebooted node reusing an id days later for another text
    rows = [_db(id=1, content="first", packet_id=0x4004),
            _db(id=2, content="second", packet_id=0x4004)]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


def test_a_reused_id_far_apart_is_two_messages():
    rows = [_db(id=1, packet_id=0x4004),
            _db(id=2, packet_id=0x4004, timestamp="2026-10-25 03:21:08")]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


def test_the_dedupe_keeps_the_copy_that_carries_rx_evidence():
    # r1 F7: lowest row id first dropped the TCP copy's SNR/RSSI
    rows = [_db(id=1, from_id="!0000beef", packet_id=0x4004),
            _db(id=2, from_id="!0000beef", packet_id=0x4004, snr=-4.0, rssi=-90,
                timestamp="2026-10-22 03:21:10")]
    (t,) = inbox_api.build_threads(rows)
    assert [(m["id"], m["snr"], m["rssi"]) for m in t["messages"]] == [(2, -4.0, -90)]


# ── review r2 (Fable, by running, 2026-11-14) ──────────────────────────────

def test_an_id_less_stranger_beside_my_id_send_is_never_folded():
    # r2 MED: the text fallback keyed on "row has no id", so a stranger whose
    # wire id was absent / 0 / malformed (MQTT rows carry no SNR) still
    # vanished and my send read radio_echo. Mixed id-ness NEVER folds.
    rows = [_db(id=1, from_id="local", content="test", packet_id=0x1001),
            _db(id=2, from_id="!57a2a9e2", content="test", packet_id=None,
                timestamp="2026-10-22 03:21:10")]
    # the stranger is POST-era (r4: the era is the store's first received
    # id'd row — here row 1's era as a deployed store has it)
    (t,) = inbox_api.build_threads(rows, era=1)
    assert [(m["direction"], m["state"]) for m in t["messages"]] == \
        [("out", "handed_off"), ("in", "received")]


def test_encrypted_twins_far_apart_with_one_reused_id_are_two_messages():
    # r2 LOW: rule (a) had no bound when both rows carried ids
    rows = [_db(id=1, from_id="!851a9fe7", content="ola", packet_id=0x3003,
                timestamp="2026-10-22 01:00:00"),
            _db(id=2, from_id="!851a9fe7", content="ola", to_id="", channel=0,
                is_dm=True, packet_id=0x3003, timestamp="2026-10-22 03:00:00")]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 2


@pytest.mark.parametrize("raw", ["9" * 4301, "9" * 11], ids=["4301-digits", "11-digits"])
def test_an_absurdly_long_digit_id_is_none_not_a_crash(raw):
    # r2 LOW: int('9'*4301) raises inside the writer's try → the row was LOST
    assert messaging.wire_packet_id(raw) is None


def test_the_dedupe_does_not_depend_on_row_order():
    # r2 LOW: 3 copies at 0 / 500 / 1000 s collapsed to 1 or 2 by order
    rows = [_db(id=i, from_id="!0000beef", packet_id=0x4004,
                timestamp=f"2026-10-22 03:{m:02d}:{s:02d}")
            for i, (m, s) in enumerate([(0, 0), (8, 20), (16, 40)], 1)]
    import itertools

    def shown(order):
        return sorted(m["id"] for t in inbox_api.build_threads(list(order))
                      for m in t["messages"])
    results = {tuple(shown(p)) for p in itertools.permutations(rows)}
    assert results == {(1, 3)}, results   # a function of the SET of rows


def test_one_packet_means_within_the_window_of_its_first_copy():
    # the window is anchored at the FIRST copy, not the current winner: a
    # later copy that wins on rx evidence must not stretch the packet past
    # JOIN_AFTER_S from its first appearance (chained copies 0/500/1000 s)
    rows = [_db(id=1, from_id="!0000beef", packet_id=0x4004,
                timestamp="2026-10-22 03:00:00"),
            _db(id=2, from_id="!0000beef", packet_id=0x4004, snr=-3.0, rssi=-88,
                timestamp="2026-10-22 03:08:20"),
            _db(id=3, from_id="!0000beef", packet_id=0x4004,
                timestamp="2026-10-22 03:16:40")]
    (t,) = inbox_api.build_threads(rows)
    assert [m["id"] for m in t["messages"]] == [2, 3]


# ── review r3 (Fable, by running): the SEAM — hide only on a wire fact ─────
# Third finding of one kind (r1 F1, r2 MED, r3 MED): the text/time fallback
# hid another node's message whenever ids were missing. Operator 11-14
# ("era cutoff"): text matching survives ONLY for rows stored before this
# store began keeping ids — judged by row id (monotonic), never the clock.

def _era_row():
    # any row carrying an id marks the start of the id era (row id 10)
    return _db(id=10, from_id="!0badc0de", content="era", channel=5, packet_id=0x9999)


def test_post_era_id_less_stranger_beside_an_id_less_send_is_never_hidden():
    # r3 MED repro: TUI send (no id) + a stranger's id-less publish, same text
    rows = [_era_row(),
            _db(id=11, from_id="local", content="test", channel=0),
            _db(id=12, from_id="!0000beef", content="test", channel=0,
                timestamp="2026-10-22 03:21:09")]
    threads = {t["key"]: t for t in inbox_api.build_threads(rows)}
    assert [(m["id"], m["state"]) for m in threads["meshtastic:channel:0"]["messages"]] == \
        [(11, "handed_off"), (12, "received")]


def test_pre_era_pairs_still_fold_by_text():
    rows = [_db(id=1, from_id="local"), _db(id=2), _era_row()]
    threads = {t["key"]: t for t in inbox_api.build_threads(rows)}
    assert [m["state"] for m in threads["meshtastic:channel:1"]["messages"]] == ["radio_echo"]


def test_a_post_era_id_less_encrypted_copy_is_not_dropped_by_text():
    rows = [_era_row(),
            _db(id=11, from_id="!851a9fe7", content="ola"),
            _db(id=12, from_id="!851a9fe7", content="ola", to_id="", channel=0, is_dm=True)]
    assert sum(t["count"] for t in inbox_api.build_threads(rows)) == 3


def _random_world(rng, n):
    rows = []
    for i in range(1, n + 1):
        local = rng.random() < 0.3
        rows.append(_db(
            id=i,
            from_id="local" if local else rng.choice(["!0000beef", "!0000cafe", "!6201ce25"]),
            to_id=rng.choice([None, None, "", "!6201ce25"]) if not local else None,
            content=rng.choice(["test", "ola"]),
            channel=rng.choice([0, 1]),
            packet_id=rng.choice([None, 0x1001, 0x1002]),
            snr=rng.choice([None, -4.0]),
            delivered=True,
            timestamp=f"2026-10-22 03:21:{rng.randint(0, 20):02d}"))
    return rows


def test_property_post_era_rows_hide_only_on_a_wire_fact_and_order_never_matters():
    # the GATE for this class: random worlds, fixed seed. A shown-set that
    # changes with order, or a post-era row hidden with no same-id partner,
    # fails here — whichever patch reintroduces it.
    import itertools
    import random
    rng = random.Random(20261114)
    for _ in range(400):
        rows = _random_world(rng, rng.randint(2, 5))
        ided = [r["id"] for r in rows
                if r["packet_id"] is not None and r["from_id"] != "local"]
        era = min(ided) if ided else None
        shown_sets = set()
        for perm in itertools.permutations(rows):
            out = {m["id"]: m for t in inbox_api.build_threads(list(perm))
                   for m in t["messages"]}
            shown_sets.add(tuple(sorted((k, v["state"]) for k, v in out.items())))
            for r in rows:
                if r["id"] in out or era is None or r["id"] < era:
                    continue
                partners = [o for o in rows if o is not r
                            and o["packet_id"] is not None
                            and o["packet_id"] == r["packet_id"]]
                assert partners, f"post-era row {r} hidden with no wire-id partner in {rows}"
        assert len(shown_sets) == 1, f"order-dependent fold: {rows} -> {shown_sets}"


def test_a_row_with_no_store_id_is_never_judged_pre_era():
    # unknown position in the store = unknown era → no text fold (the
    # conservative side: a duplicate, never a hide)
    rows = [_era_row(),
            _db(id=None, from_id="local", content="test", channel=0),
            _db(id=None, from_id="!0000beef", content="test", channel=0)]
    threads = {t["key"]: t for t in inbox_api.build_threads(rows)}
    assert threads["meshtastic:channel:0"]["count"] == 2


# ── review r4 (Fable, by running): the era comes from the STORE's first
# RECEIVED row with an id — never the read window, never an outgoing row ──

def test_the_era_does_not_slide_with_the_read_window():
    # r4 F1 (a HIDE): rows 2/3 are post-era in the store, but the id'd row 1
    # fell out of the 500-row window → the read-set era made them "pre-era"
    rows = [_db(id=2, from_id="local", content="anyone on?", channel=0),
            _db(id=3, from_id="!0000beef", content="anyone on?", channel=0,
                timestamp="2026-10-22 03:21:09")] + \
        [_db(id=i, from_id="!0000cafe", content=f"n{i}", channel=0, packet_id=0x5000 + i)
         for i in range(4, 9)]
    threads = {t["key"]: t for t in inbox_api.build_threads(rows, era=1)}
    shown = [(m["id"], m["state"]) for m in threads["meshtastic:channel:0"]["messages"]
             if m["content"] == "anyone on?"]
    assert shown == [(2, "handed_off"), (3, "received")]


def test_an_id_send_with_a_pre_era_echo_still_folds_by_text():
    # r4 F2: sends kept ids from 11-08, received rows only from 11-14 20:16 —
    # the 4 transitional pairs (send 6072 / echo 6073 …) must fold again
    rows = [_db(id=6072, from_id="local", packet_id=0x7072),
            _db(id=6073),                                      # echo, no id
            _db(id=6098, from_id="!0000cafe", content="x", packet_id=0x6098)]
    threads = {t["key"]: t for t in inbox_api.build_threads(rows, era=6098)}
    assert [(m["id"], m["state"]) for m in threads["meshtastic:channel:1"]["messages"]
            if m["content"] == "Hey there "] == [(6072, "radio_echo")]


def test_an_outgoing_id_does_not_start_the_era():
    # pure fallback (no era given): only RECEIVED id'd rows start it
    rows = [_db(id=1, from_id="local", packet_id=0x1001),
            _db(id=2, from_id="local", content="t2"),
            _db(id=3, content="t2")]                           # id-less echo
    threads = {t["key"]: t for t in inbox_api.build_threads(rows)}
    assert [(m["id"], m["state"]) for m in threads["meshtastic:channel:1"]["messages"]
            if m["content"] == "t2"] == [(2, "radio_echo")]


def test_read_inbox_takes_the_era_from_the_store():
    rows = [_db(id=2, from_id="local", content="q", channel=0),
            _db(id=3, from_id="!0000beef", content="q", channel=0)]
    with patch.object(inbox_api.messaging, "get_messages",
                      return_value=CommandResult.ok("ok", data={"messages": rows})), \
         patch.object(inbox_api.messaging, "first_received_id_row", return_value=1), \
         patch("utils.message_listener.get_listener_status", return_value={}):
        out = inbox_api.read_inbox()
    assert out["shown_count"] == 2


def test_an_unreadable_era_folds_nothing_by_text_and_says_so():
    rows = [_db(id=2, from_id="local"), _db(id=3)]          # a pre-id-era pair
    with patch.object(inbox_api.messaging, "get_messages",
                      return_value=CommandResult.ok("ok", data={"messages": rows})), \
         patch.object(inbox_api.messaging, "first_received_id_row",
                      side_effect=OSError("db locked")), \
         patch("utils.message_listener.get_listener_status", return_value={}):
        out = inbox_api.read_inbox()
    assert out["shown_count"] == 2          # a duplicate, never a hide
    assert "db locked" in out["era_error"]


def test_an_over_long_digit_id_is_dropped_loudly(caplog):
    # r4 F4: an 11+ digit string is never an id — dropped, but WITNESSED
    assert messaging.wire_packet_id("1099511627776") is None
    assert [r for r in caplog.records if r.levelname == "WARNING"]
