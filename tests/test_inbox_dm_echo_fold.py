"""BIC-2 v0.8.0 known issue #2: a sent DM's own uplink echo became a thread.

Phone drill 2026-12-08 09:21 HST: DM ``0xc068375a`` to kiai ``!851a9fe7``
was delivered (acked in 2.0 s) -- and ``/inbox`` ALSO showed a conversation
with this box's own radio ``!6201ce25``. The store held (allowlisted
columns, MEASURED 12-10):

    10573  local       -> !851a9fe7  pid 0xc068375a  snr/rssi None
    10574  !6201ce25   -> !851a9fe7  pid 0xc068375a  snr/rssi None  (same second)

Row 10574 is the radio's uplinked copy of row 10573. Broadcast echoes
already fold by packet id (``_fold_duplicates`` step b); DMs never did. The
fix (operator's known-issue text): fold the DM echo by the radio's own
packet id, as broadcasts already are.
"""
from utils.inbox_api import build_threads

PID = 0xC068375A
ME = "!6201ce25"
KIAI = "!851a9fe7"
TEXT = "Wx check"


def _send(rid=10573, pid=PID, to=KIAI, ts="2026-12-08 19:21:00", text=TEXT):
    return {"id": rid, "timestamp": ts, "network": "meshtastic", "from_id": "local",
            "to_id": to, "channel": 0, "delivered": 1, "packet_id": pid,
            "content": text, "snr": None, "rssi": None}


def _echo(rid=10574, pid=PID, frm=ME, to=KIAI, ts="2026-12-08 19:21:00", text=TEXT,
          snr=None, rssi=None):
    return {"id": rid, "timestamp": ts, "network": "meshtastic", "from_id": frm,
            "to_id": to, "channel": 0, "delivered": 1, "packet_id": pid,
            "content": text, "snr": snr, "rssi": rssi}


def _partners(threads):
    return sorted(t["partner"] for t in threads)


def test_the_12_08_echo_folds_into_the_sent_row():
    threads = build_threads([_send(), _echo()], era=1)
    assert _partners(threads) == [KIAI]
    (t,) = threads
    assert [m["direction"] for m in t["messages"]] == ["out"]
    assert t["messages"][0]["state"] == "radio_echo"


def test_a_real_reply_from_the_destination_is_never_folded():
    reply = _echo(rid=10580, pid=0x11223344, frm=KIAI, to=ME, text="ack!")
    threads = build_threads([_send(), _echo(), reply], era=1)
    (t,) = threads
    assert [m["direction"] for m in t["messages"]] == ["out", "in"]


def test_another_packet_id_is_never_folded():
    threads = build_threads([_send(), _echo(pid=PID + 1)], era=1)
    assert ME in _partners(threads)


def test_an_echo_to_another_destination_is_never_folded():
    threads = build_threads([_send(), _echo(to="!0badcafe")], era=1)
    assert ME in _partners(threads) or len(threads) == 2


def test_an_echo_outside_the_heard_window_is_never_folded():
    # a 32-bit id match an hour later is not proof (JOIN_AFTER_S bound)
    threads = build_threads([_send(), _echo(ts="2026-12-08 20:30:00")], era=1)
    assert ME in _partners(threads)


def test_different_text_under_the_same_id_is_never_folded():
    threads = build_threads([_send(), _echo(text="something else")], era=1)
    assert ME in _partners(threads)


def test_one_echo_folds_into_one_send_only():
    # two sends sharing an id (a reused id): one echo hides one row, never two
    a = _send(rid=1, ts="2026-12-08 19:21:00")
    b = _send(rid=2, ts="2026-12-08 19:21:05")
    threads = build_threads([a, b, _echo(rid=3)], era=1)
    states = sorted(m["state"] for t in threads for m in t["messages"])
    assert states.count("radio_echo") == 1


def test_an_id_less_dm_row_is_never_folded_by_text():
    # DMs carry ids since 11-08: no text-only fallback for them
    threads = build_threads([_send(pid=None), _echo(pid=None)], era=1)
    assert ME in _partners(threads)


def test_the_destination_is_compared_canonically():
    # Fable r2 F9: '!851A9FE7' and '!851a9fe7' are one node
    threads = build_threads([_send(to="!851A9FE7"), _echo()], era=1)
    assert ME not in _partners(threads)


def test_an_undelivered_send_absorbs_no_echo():
    # Fable r2 F1: a send the radio never took has no uplink copy
    s = _send()
    s["delivered"] = 0
    threads = build_threads([s, _echo()], era=1)
    assert ME in _partners(threads)


def test_the_fold_is_a_function_of_the_row_set_not_its_order():
    rows = [_send(), _echo()]
    assert _partners(build_threads(rows, era=1)) == _partners(
        build_threads(list(reversed(rows)), era=1))
