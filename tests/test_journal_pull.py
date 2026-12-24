"""scripts/journal_pull.py — the center-side relay of the SSH journal pull.

Pins the honesty contract after the 12-09 seam (operator: resume by the box's
EXACT cursor). OUR FILE is the one source of resume truth: every relayed
entry carries the box's own cursor + journal id; the request is
`--after-cursor=<our newest entry's box cursor>`, and what is already held is
decided per box journal by the highest seqnum our files hold — no clock is
read. When the box no longer holds the cursor's journal (RAM reboot) and its
seek falls back to realtime, the relay REWINDS once to the empty request.
Continuity is MEASURED on every entry; state.json is display only.

No ssh, no journald, no systemd-journal-remote: the relay test runs a fake
ssh that prints export bytes per request and a fake journal-remote that
appends stdin; the fake read-back parses those bytes.
"""

import importlib.util
import io
import json
import os
import re
import stat
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("journal_pull", REPO / "scripts" / "journal_pull.py")
jp = importlib.util.module_from_spec(_spec)
sys.modules["journal_pull"] = jp          # dataclasses resolve their module
_spec.loader.exec_module(jp)

SID = "4da582e163274c8188d20e8cd6cbd450"
SID2 = "b" * 32
BOOT = "6dfbadfa6b5a404687e767b032c354bb"
RT0 = 1796814346902586


def cursor(seq, sid=SID, rt=None, x=0):
    rt = RT0 + seq * 1000 if rt is None else rt
    return f"s={sid};i={seq:x};b={BOOT};m={seq * 7:x};t={rt:x};x={x:x}"


def entry(seq, *, sid=SID, rt=None, msg="hello", binary=None, cur=True, x=0):
    rt = RT0 + seq * 1000 if rt is None else rt
    lines = []
    if cur:
        lines.append(f"__CURSOR={cursor(seq, sid, rt, x)}".encode())
    lines += [f"__REALTIME_TIMESTAMP={rt}".encode(),
              f"__MONOTONIC_TIMESTAMP={seq * 7}".encode(),
              f"__SEQNUM={seq}".encode(), f"__SEQNUM_ID={sid}".encode(),
              f"_BOOT_ID={BOOT}".encode(), f"MESSAGE={msg}".encode()]
    out = b"\n".join(lines) + b"\n"
    if binary is not None:
        out += b"BLOB\n" + struct.pack("<Q", len(binary)) + binary + b"\n"
    return out + b"\n"


def entries(stream: bytes, from_box=True):
    return list(jp.read_entries(io.BytesIO(stream), from_box=from_box))


def as_file(box_bytes: bytes) -> bytes:
    """What our center file holds for these box entries: tagged, and with no
    __CURSOR (journal-remote drops it)."""
    return b"".join(re.sub(rb"__CURSOR=[^\n]*\n", b"", e.tagged())
                    for e in entries(box_bytes))


def _file_entries(file_bytes: bytes):
    return [e for e in entries(file_bytes, from_box=False) if e.ident() is not None]


def held_of(file_bytes: bytes):
    """The fake read-back, like the real one: our newest entry's box cursor
    (TAG only) and its direct predecessor's, if held."""
    es = _file_entries(file_bytes)
    if not es:
        return jp.Held(None)
    prev = None
    if len(es) > 1:
        (s1, n1), (s0, n0) = es[-1].ident(), es[-2].ident()
        if s0 == s1 and n0 == n1 - 1:
            prev = es[-2].cursor
    return jp.Held(es[-1].cursor, prev)


def top_from(file_bytes: bytes):
    """The fake journal_top: the highest seqnum held per journal."""
    def top_of(sid):
        ns = [e.ident()[1] for e in _file_entries(file_bytes) if e.ident()[0] == sid]
        return max(ns) if ns else None
    return top_of


# ── parser ────────────────────────────────────────────────────────────────

def test_parser_round_trips_bytes_exactly_including_binary_fields():
    blob = b"multi\nline\x00with=equals\n"
    raw = entry(1) + entry(2, binary=blob) + entry(3)
    es = entries(raw)
    assert [e.ident()[1] for e in es] == [1, 2, 3]
    assert b"".join(e.raw for e in es) == raw
    assert es[1].ident() == (SID, 2) and es[1].realtime == RT0 + 2000


def test_parser_drops_a_partial_trailing_entry():
    assert len(entries(entry(1) + entry(2)[:-30])) == 1


def test_parser_drops_a_cut_binary_field():
    assert len(entries(entry(1) + entry(2, binary=b"x" * 100)[:-50])) == 1


@pytest.mark.parametrize("bad", [
    b"lower=case\n\n",
    b"SPACE NAME=x\n\n",
    b"BLOB\n" + struct.pack("<Q", 3) + b"abcX",
    b"BLOB\n" + struct.pack("<Q", 2 ** 40) + b"x\n",
])
def test_parser_refuses_what_is_not_export_format(bad):
    with pytest.raises(jp.StreamError):
        entries(entry(1) + bad)


def test_tagging_adds_exactly_our_two_fields_before_the_blank_line():
    e = entries(entry(3))[0]
    t = e.tagged()
    assert t == (entry(3)[:-1] + b"MESHFORGE_SRC_CURSOR=" + cursor(3).encode() + b"\n"
                 + b"MESHFORGE_SRC_JOURNAL=" + SID.encode() + b"\n\n")
    back = entries(t)[0]
    assert back.cursor == e.cursor and back.ident() == (SID, 3)


def test_the_cursor_carries_seqnum_on_a_box_without___SEQNUM():
    """systemd 252 (moc4) exports no __SEQNUM — its cursor still has s=/i=."""
    raw = (f"__CURSOR={cursor(0x2a)}\n__REALTIME_TIMESTAMP={RT0}\nMESSAGE=x\n\n").encode()
    assert entries(raw)[0].ident() == (SID, 42)


@pytest.mark.parametrize("rt", ["1" * 20, "1" * 400, "-5", "12a", ""])
def test_an_absurd_realtime_is_no_clock(rt):
    """Fable r3: a 400-digit realtime crashed `status` for every box."""
    raw = f"__CURSOR={cursor(1)}\n__REALTIME_TIMESTAMP={rt}\n\n".encode()
    assert entries(raw)[0].realtime is None


@pytest.mark.parametrize("c", [b"s=x;i=1", cursor(1).encode() + b";y=1",
                               cursor(1).encode().replace(b"i=1", b"i=")])
def test_a_malformed_cursor_is_no_identity(c):
    raw = b"__CURSOR=" + c + f"\n__REALTIME_TIMESTAMP={RT0}\n\n".encode()
    assert entries(raw)[0].ident() is None


# ── the request comes from what the file holds ───────────────────────────

def test_request_empty_file_is_everything():
    assert jp.request_for(jp.Held.empty()) == ""


def test_request_asks_after_the_PREDECESSOR_so_the_join_is_checkable():
    """Fable r7 #1: the box must re-send our newest entry — measured, not assumed."""
    h = held_of(as_file(E(4, 5)))
    assert jp.request_for(h) == "--after-cursor=" + cursor(4)
    assert h.journal == SID and h.seqnum == 5


def test_request_after_the_newest_when_no_direct_predecessor_is_held():
    assert jp.request_for(held_of(as_file(E(2, 5)))) == "--after-cursor=" + cursor(5)
    assert jp.request_for(held_of(as_file(E(4, sid=SID2) + E(5)))) == "--after-cursor=" + cursor(5)


@pytest.mark.parametrize("bad", [b"s=1", cursor(5).encode() + b"\n", cursor(5).encode() + b";x=1",
                                 cursor(5).upper().encode()])
def test_request_never_carries_what_the_box_would_refuse(bad):
    with pytest.raises(ValueError):
        jp.request_for_cursor(bad)


# ── continuity verdicts ──────────────────────────────────────────────────

def join(box_bytes_held, stream_bytes, may_rewind=False):
    f = as_file(box_bytes_held)
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=may_rewind)
    kept = [e.ident()[1] if e.ident() else None
            for e in entries(stream_bytes) if j.accept(e)]
    return j, kept


def kinds(j):
    return [ev["kind"] for ev in j.events]


def E(*seqs, **kw):
    return b"".join(entry(s, **kw) for s in seqs)


def test_initial_takes_everything():
    j, kept = join(b"", E(1, 2, 3))
    assert kept == [1, 2, 3] and kinds(j) == ["initial"]


def test_initial_pull_through_older_journals_records_no_loss():
    j, kept = join(b"", E(90, 91, sid=SID2) + E(1, 2))
    assert kept == [90, 91, 1, 2] and kinds(j) == ["initial"]


def test_contiguous_drops_exactly_what_the_file_holds():
    j, kept = join(E(1, 2, 3, 4, 5), E(2, 3, 4, 5, 6, 7))
    assert kept == [6, 7] and kinds(j) == ["contiguous"] and j.dropped == 4


def test_gap_counts_the_lost_entries():
    j, kept = join(E(1, 5), E(9, 10))
    assert kept == [9, 10] and j.verdict["kind"] == "gap" and j.verdict["lost"] == 3


def test_a_gap_MID_stream_is_measured_too():
    j, kept = join(E(5), E(6, 7, 12, 13))
    assert kept == [6, 7, 12, 13]
    assert kinds(j) == ["contiguous", "gap"] and j.events[1]["lost"] == 4


def test_held_is_decided_by_seqnum_never_by_clock():
    """Fable r5 #1 (reproduced on the old tree): after a backward clock step
    the realtime seek re-sent 30 held entries. Seqnum decides now."""
    def rt(s_):                                         # the clock ran BACKWARD
        return RT0 + (100 - s_) * 1000
    held = b"".join(entry(s_, rt=rt(s_)) for s_ in range(1, 6))
    stream = b"".join(entry(s_, rt=rt(s_)) for s_ in range(3, 6)) + \
        b"".join(entry(s_, rt=RT0 - s_) for s_ in range(6, 9))
    j, kept = join(held, stream)
    assert kept == [6, 7, 8] and j.dropped == 3 and kinds(j) == ["contiguous"]


def test_same_microsecond_runs_dedupe_exactly():
    """Fable r3 #1: 14.5% of real entries share (realtime, mono, boot). The
    cursor tells them apart; nothing is dropped twice or re-sent."""
    same = RT0 + 77_000
    run = b"".join(entry(s, rt=same, x=s) for s in (3, 4, 5))
    file_ = E(1, 2) + entry(3, rt=same, x=3)
    j, kept = join(file_, run + E(6))
    assert kept == [4, 5, 6] and j.dropped == 1


def test_journal_restart_at_the_join_says_old_tail_unknown():
    j, kept = join(E(500, sid=SID2), E(1, 2))
    assert kept == [1, 2]
    v = j.verdict
    assert v["kind"] == "journal_restarted" and v["old_tail"] == "UNKNOWN"
    assert v["old_journal"] == SID2


def test_journal_restart_not_from_one_counts_the_missed_start():
    j, _ = join(E(500, sid=SID2), E(40, 41))
    assert j.verdict["kind"] == "journal_restarted_gap" and j.verdict["lost"] == 39


def test_an_older_journal_the_file_holds_is_dropped_by_its_top():
    """A rewind (or a merge across journals) re-reads an older journal: its
    top decides — never a false restart, never re-sent."""
    file_ = E(89990, 90000, sid=SID2, rt=RT0) + E(499, 500)
    stream = E(89990, 90000, sid=SID2, rt=RT0) + E(499, 500, 501)
    j, kept = join(file_, stream)
    assert kept == [501] and kinds(j) == ["contiguous"] and j.dropped == 4


# ── the rewind: the box seeked by its CLOCK ───────────────────────────────

def test_a_join_outside_the_cursor_journal_past_seqnum_1_rewinds():
    """Fable r5 #2: a RAM box rebooted with its clock behind — the cursor's
    journal is gone, journalctl compares realtime, the new journal's start
    is skipped. Never relayed as a 'gap': the relay asks again from ''."""
    j, kept = join(E(500, sid=SID2), E(40, 41), may_rewind=True)
    assert kept == [] and j.rewind and "seqnum 40" in j.rewind and j.events == []


def test_a_fresh_journal_from_seqnum_1_is_a_restart_not_a_rewind():
    j, kept = join(E(500, sid=SID2), E(1, 2), may_rewind=True)
    assert kept == [1, 2] and j.rewind is None and kinds(j) == ["journal_restarted"]


def test_a_gap_INSIDE_the_cursor_journal_is_real_not_a_rewind():
    """Same journal = the seek was by seqnum: a jump is the box's own loss."""
    j, kept = join(E(1, 2), E(9), may_rewind=True)
    assert kept == [9] and j.rewind is None and j.verdict["lost"] == 6


def test_a_join_in_another_KNOWN_journal_rewinds_too():
    j, kept = join(E(7, sid=SID2) + E(3), E(8, sid=SID2), may_rewind=True)
    assert kept == [] and j.rewind


def test_after_a_rewind_the_box_journal_is_deduped_by_its_top():
    """The '' stream of a box that kept the old journal: everything held is
    dropped, the rest is relayed with honest continuity."""
    j, kept = join(E(1, 2, 3, sid=SID2), E(1, 2, 3, 4, sid=SID2) + E(1, 2))
    assert kept == [4, 1, 2] and j.dropped == 3
    assert kinds(j) == ["contiguous", "new_journal"]


def test_top_is_asked_once_per_journal():
    asked = []
    f = as_file(E(5))

    def top_of(sid):
        asked.append(sid)
        return top_from(f)(sid)
    j = jp.Joiner(held_of(f), top_of)
    for e in entries(E(4, 5, 6, 7) + E(1, 2, sid=SID2)):
        j.accept(e)
    assert asked == [SID, SID2] and j.top == {SID: 7, SID2: 2}


def test_an_unreadable_top_stops_the_join_never_guesses():
    def top_of(sid):
        raise jp.HeldUnreadable("journalctl warned")
    j = jp.Joiner(held_of(as_file(E(5))), top_of)
    with pytest.raises(jp.HeldUnreadable):
        j.accept(entries(E(6))[0])


def test_new_journal_mid_stream_is_clean_and_its_missed_start_is_counted():
    j, _ = join(E(5), E(6) + E(1, sid="c" * 32) + E(7, sid="d" * 32))
    assert kinds(j) == ["contiguous", "new_journal", "new_journal_gap"]
    assert j.events[2]["lost"] == 6 and "old_tail" not in j.events[1]


def test_a_duplicate_inside_one_stream_is_dropped():
    j, kept = join(E(1), E(2, 3, 3, 4))
    assert kept == [2, 3, 4] and j.dropped == 1


def test_an_entry_with_no_clock_is_rejected_not_relayed():
    raw = f"__CURSOR={cursor(2)}\n__REALTIME_TIMESTAMP={'9' * 30}\n\n".encode()
    j, kept = join(E(1), raw + E(3))
    assert kept == [3] and j.rejected == 1


def test_an_entry_with_no_cursor_is_relayed_and_counted():
    j, kept = join(E(1), E(2, cur=False) + E(2))
    assert kept == [None, 2] and j.unidentified == 1


def test_events_are_bounded():
    stream = b"".join(entry(s) for s in range(3, 3 + 2 * (jp.EVENTS_KEPT + 50), 2))
    j, _ = join(E(1), stream)
    assert len(j.events) == jp.EVENTS_KEPT and j.counted == jp.EVENTS_KEPT + 50


# ── state.json: display only, typed or a named problem ───────────────────

@pytest.mark.parametrize("state", [
    {"totals": [1]}, {"totals": {"gap": "1"}}, {"gaps": 5}, {"gaps": ["x"]},
    {"gaps": [{"kind": "gap", "lost": "3"}]}, {"join": "x"}, {"join": {}},
    {"phase": 3}, {"ssh_rc": "255"}, {"relayed": True},
    {"last_realtime": 10 ** 400}, {"last_realtime": -1}, {"last_realtime": 1.5},
    {"state_reset": "x"}, {"state_reset": {}}, {"rewound": {"why": 1}},
    {"rewound": {"why": "x", "at": "now"}}, {"forged_tags": "2"},
])
def test_a_mis_shaped_state_is_a_named_problem(state, tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps(state))
    st, problem = jp.load_state(str(p))
    assert st is None and problem


def test_a_deeply_nested_state_is_a_named_problem(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("[" * 100000 + "]" * 100000)
    st, problem = jp.load_state(str(p))
    assert st is None and problem


def test_one_bad_state_never_blinds_the_other_boxes(tmp_path, capsys, monkeypatch):
    root = tmp_path / ".local/share/meshforge/journal_pull"
    for b in ("aaa", "bbb", "ccc"):
        (root / b).mkdir(parents=True)
    (root / "aaa/state.json").write_text(json.dumps({"totals": [1]}))
    (root / "bbb/state.json").write_text(json.dumps({"last_realtime": 10 ** 400}))
    (root / "ccc/state.json").write_text(json.dumps({"phase": "streaming",
                                                     "totals": {"initial": 1}}))
    monkeypatch.setattr(jp, "_unit_active", lambda box: "active")
    assert jp.status(str(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "aaa: active · state UNREADABLE" in out
    assert "bbb: active · state UNREADABLE" in out
    assert "ccc: active · streaming" in out


# ── the relay, end to end with fakes ──────────────────────────────────────

@pytest.fixture
def rig(tmp_path, monkeypatch):
    """run(stream, on_empty=None, stall=False): the fake box sends ``stream``
    for any request — except ``on_empty`` (when given) for the empty request,
    and NOTHING (sleeps) for a cursor request when ``stall``."""
    home = tmp_path / "home"
    home.mkdir()
    feed, empty, stall_f = tmp_path / "feed.bin", tmp_path / "empty.bin", tmp_path / "stall"
    asked = tmp_path / "asked"
    ssh = tmp_path / "fake_ssh"
    ssh.write_text(f"#!{sys.executable}\nimport os, sys, time\n"
                   "req = sys.argv[-1]\n"
                   f"open({str(asked)!r}, 'a').write(repr(req) + '\\n')\n"
                   f"if req == '' and os.path.exists({str(empty)!r}):\n"
                   f"    sys.stdout.buffer.write(open({str(empty)!r}, 'rb').read())\n"
                   f"elif req and os.path.exists({str(stall_f)!r}):\n"
                   "    time.sleep(30)\n"
                   "else:\n"
                   f"    sys.stdout.buffer.write(open({str(feed)!r}, 'rb').read())\n")
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    jr = tmp_path / "fake_jr"
    # like the real one: appends what it is given, minus the __CURSOR pseudo field
    jr.write_text('#!/bin/bash\n# args: -o FILE -\ngrep -av "^__CURSOR=" >> "$2"; exit 0\n')
    jr.chmod(jr.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(jp, "JOURNAL_REMOTE", str(jr))
    monkeypatch.setattr(jp, "ssh_argv", lambda cfg, box, req: [str(ssh), req])
    d = Path(jp.data_dir(str(home), "lab"))

    def file_bytes():
        f = d / "lab.journal"
        return f.read_bytes() if f.exists() else b""
    monkeypatch.setattr(jp, "read_held", lambda d_, run=None: (held_of(file_bytes()), None))
    monkeypatch.setattr(jp, "journal_top", lambda d_, sid, run=None: top_from(file_bytes())(sid))

    def run(stream, on_empty=None, stall=False):
        feed.write_bytes(stream)
        for p_, want in ((empty, on_empty), (stall_f, b"" if stall else None)):
            if want is None:
                p_.unlink(missing_ok=True)
            else:
                p_.write_bytes(want)
        rc = jp.relay("lab", home=str(home), cfg="unused", stall_s=1.0)
        st = json.loads((d / "state.json").read_text())
        return rc, st, file_bytes(), asked.read_text().splitlines() if asked.exists() else []
    run.home, run.dir = home, d
    return run


def untag(b):
    """Our file's bytes back to the box's, minus the __CURSOR journal-remote drops."""
    return re.sub(rb"MESHFORGE_SRC_(CURSOR|JOURNAL)=[^\n]*\n", b"", b)


def nocur(b):
    return re.sub(rb"__CURSOR=[^\n]*\n", b"", b)


def seqs_in(file_bytes):
    return [e.ident()[1] for e in entries(file_bytes, from_box=False)]


def test_relay_first_pull_then_contiguous_resume_without_duplicates(rig):
    rc, st, out, asked = rig(E(1, 2, 3))
    assert rc == 1                                  # a stream end is always rc 1
    assert untag(out) == nocur(E(1, 2, 3))
    assert out.count(b"MESHFORGE_SRC_CURSOR=") == 3
    assert st["join"]["kind"] == "initial" and st["phase"] == "disconnected"
    assert asked == ["''"]
    rc, st, out, asked = rig(E(2, 3, 4))            # a box that re-sends is deduped
    assert untag(out) == nocur(E(1, 2, 3, 4))
    assert st["join"]["kind"] == "contiguous" and st["dropped_overlap"] == 2
    assert asked[-1] == repr("--after-cursor=" + cursor(2))
    assert st["totals"] == {"initial": 1, "contiguous": 1}


def test_relay_records_a_gap(rig):
    rig(E(1, 2))
    _, st, _, _ = rig(E(7))
    assert st["join"]["kind"] == "gap" and st["join"]["lost"] == 4
    assert st["gaps"][-1]["kind"] == "gap"


def test_relay_a_torn_tail_is_simply_asked_for_again(rig):
    """Fable r3 #2: a half-written last entry was counted as committed. Now
    the file is read back: the cursor of its last WHOLE entry is asked after."""
    rig(E(1, 2, 3))
    f = rig.dir / "lab.journal"
    whole = f.read_bytes()
    f.write_bytes(whole[:whole.rindex(b"\n\n", 0, len(whole) - 2) + 2])   # entry 3 lost
    _, st, out, asked = rig(E(3, 4))
    assert asked[-1] == repr("--after-cursor=" + cursor(1))
    assert seqs_in(out) == [1, 2, 3, 4]


def test_relay_unreadable_state_is_moved_aside_and_said(rig):
    rig(E(1))
    (rig.dir / "state.json").write_text("{not json")
    _, st, out, _ = rig(E(1, 2))
    assert st["state_reset"]["kind"] == "state_reset"
    assert "RESET" in jp.render_box("lab", st, None, "active", len(out), NOW)[1]
    assert any(p.name.startswith("state.json.unreadable.") for p in rig.dir.iterdir())
    assert untag(out) == nocur(E(1, 2))            # the FILE decided the resume


def test_relay_refuses_when_our_file_cannot_be_read(rig, monkeypatch):
    monkeypatch.setattr(jp, "read_held", lambda d, run=None: (None, "journalctl -D rc 1"))
    rc, st, _, asked = rig(E(1))
    assert rc == 1 and st["phase"] == "refused" and asked == []


def test_relay_without_journal_remote_REFUSES_and_says_so(rig, monkeypatch):
    monkeypatch.setattr(jp, "JOURNAL_REMOTE", "/nonexistent/systemd-journal-remote")
    rc, st, out, asked = rig(E(1))
    assert rc == 1 and st["phase"] == "refused"
    assert "systemd-journal-remote" in st["end_why"] and asked == []


def test_relay_a_missing_ssh_still_closes_journal_remote_and_saves(rig, monkeypatch):
    monkeypatch.setattr(jp, "ssh_argv", lambda cfg, box, req: ["/nonexistent/ssh"])
    rc, st, _, _ = rig(E(1))
    assert rc == 1 and st["phase"] == "disconnected"
    assert st["end_why"].startswith("ssh cannot run") and st["jr_rc"] == 0


def test_relay_names_an_unreachable_box(rig, monkeypatch, tmp_path):
    fail = tmp_path / "ssh255"
    fail.write_text("#!/bin/bash\nexit 255\n")
    fail.chmod(0o755)
    monkeypatch.setattr(jp, "ssh_argv", lambda cfg, box, req: [str(fail)])
    _, st, _, _ = rig(b"")
    assert st["ssh_rc"] == 255 and "rc 255" in st["end_why"]
    lines = jp.render_box("lab", st, None, "not active", 0, RT0 / 1e6)
    assert "nothing pulled yet" in lines[1] and "rc 255" in lines[1]


def test_relay_entries_reach_journal_remote_unbuffered_and_whole(rig, monkeypatch):
    seen = {}
    real = jp.subprocess.Popen

    def spy(argv, **kw):
        if argv[0] == jp.JOURNAL_REMOTE:
            seen["bufsize"] = kw.get("bufsize")
        return real(argv, **kw)
    monkeypatch.setattr(jp.subprocess, "Popen", spy)
    _, _, out, _ = rig(E(1, binary=b"z" * 300_000) + E(2))
    assert seen["bufsize"] == 0
    assert seqs_in(out) == [1, 2]


def test_write_all_survives_partial_writes():
    class Slow:
        def __init__(self):
            self.got = b""

        def write(self, b):
            chunk = bytes(b[:3])
            self.got += chunk
            return len(chunk)
    s = Slow()
    jp._write_all(s, b"0123456789")
    assert s.got == b"0123456789"


def test_relay_REWINDS_once_when_the_box_seeked_by_its_clock(rig):
    """Fable r5 #2, end to end: the box rebooted (RAM journal: new journal
    id) with its clock behind; the cursor seek skipped seqnums 1-39. The
    relay drops that stream, asks '' once, and keeps everything."""
    rig(E(1, 2, 3, sid=SID2))
    rc, st, out, asked = rig(E(40, 41), on_empty=E(*range(1, 42)))
    assert asked[-2:] == [repr("--after-cursor=" + cursor(2, SID2)), "''"]
    assert [e.ident() for e in entries(out, from_box=False)][3:] == [(SID, n) for n in range(1, 42)]
    assert st["join"]["kind"] == "journal_restarted" and st["join"]["old_tail"] == "UNKNOWN"
    assert "seqnum 40" in st["rewound"]["why"] and st["totals"]["rewind"] == 1
    assert st["request"] == ""                     # Fable r6 #3: the LAST request
    assert "rewound once" in jp.render_box("lab", st, None, "active", len(out), NOW)[1]


def test_relay_rewinds_when_a_cursor_resume_STALLS(rig):
    """Fable r5 #2 (the silent half): the clock is so far behind that the box
    sends NOTHING. Our own login always writes its journal — silence is the
    sign. The relay rewinds after STALL_S instead of waiting for the clock."""
    rig(E(1, 2, 3, sid=SID2))
    rc, st, out, asked = rig(b"", on_empty=E(1, 2), stall=True)
    assert asked[-2:] == [repr("--after-cursor=" + cursor(2, SID2)), "''"]
    assert seqs_in(out)[3:] == [1, 2]
    assert "no entry within" in st["rewound"]["why"]
    assert "cause not measured" in st["rewound"]["why"]       # Fable r6 #2: silence only


def test_relay_rewinds_at_most_once(rig):
    rig(E(1, 2, 3, sid=SID2))
    _, st, out, asked = rig(E(40, 41), on_empty=E(40, 41))
    assert asked[-2:] == [repr("--after-cursor=" + cursor(2, SID2)), "''"]
    assert seqs_in(out)[3:] == [40, 41]
    assert st["join"]["kind"] == "journal_restarted_gap" and st["join"]["lost"] == 39


def test_the_first_pull_never_rewinds_or_stalls(rig):
    _, st, out, asked = rig(E(40, 41), stall=True)
    assert asked == ["''"] and seqs_in(out) == [40, 41] and st["rewound"] is None


def test_a_second_relay_of_one_box_refuses_and_leaves_its_state_alone(rig, capsys):
    """hfm #8 (Fable r5 nit): two relays interleaved writes into one file."""
    rig(E(1))
    before = (rig.dir / "state.json").read_bytes()
    fd = jp._lock(str(rig.dir))
    try:
        assert jp.relay("lab", home=str(rig.home), cfg="unused") == 1
    finally:
        os.close(fd)
    assert "another relay" in capsys.readouterr().err
    assert (rig.dir / "state.json").read_bytes() == before


def test_relay_an_unreadable_top_ends_the_stream_named(rig, monkeypatch):
    rig(E(1, 2))

    def bad(d, sid, run=None):
        raise jp.HeldUnreadable("journalctl warned")
    monkeypatch.setattr(jp, "journal_top", bad)
    _, st, out, _ = rig(E(3))
    assert "unreadable" in st["end_why"] and seqs_in(out) == [1, 2]


def test_state_is_saved_on_the_FIRST_entry(rig, monkeypatch):
    saved = []
    real = jp.write_state
    monkeypatch.setattr(jp, "write_state", lambda p, st: (saved.append(
        (st.get("phase"), st.get("relayed"))), real(p, st)))
    rig(E(1, 2))
    assert ("streaming", 1) in saved


def test_overlap_only_still_reads_connected(rig, monkeypatch):
    rig(E(1, 2))
    saved = []
    real = jp.write_state
    monkeypatch.setattr(jp, "write_state", lambda p, st: (saved.append(st.get("phase")),
                                                          real(p, st)))
    rig(E(1, 2))
    assert "streaming" in saved


def test_sigterm_before_ssh_spawns_never_starts_the_stream(rig, monkeypatch, tmp_path):
    marker = tmp_path / "ssh_ran"
    ssh = tmp_path / "ssh_marker"
    ssh.write_text(f"#!/bin/bash\ntouch {marker}\n")
    ssh.chmod(0o755)
    monkeypatch.setattr(jp, "ssh_argv", lambda cfg, box, req: [str(ssh)])
    real_popen = jp.subprocess.Popen

    def popen(argv, **kw):
        p = real_popen(argv, **kw)
        if argv[0] == jp.JOURNAL_REMOTE:
            os.kill(os.getpid(), jp.signal.SIGTERM)    # arrives before ssh
        return p
    monkeypatch.setattr(jp.subprocess, "Popen", popen)
    old = jp.signal.getsignal(jp.signal.SIGTERM)
    try:
        _, st, _, _ = rig(E(1))
    finally:
        jp.signal.signal(jp.signal.SIGTERM, old)
    assert not marker.exists()
    assert st["end_why"] == "stopped (SIGTERM)" and st["phase"] == "disconnected"


# ── read_held: our file, read back ────────────────────────────────────────

def _fake_run(outputs, calls=None):
    it = iter(outputs)

    def run(argv, **kw):
        assert argv[0] == "journalctl" and "--output-fields=MESHFORGE_SRC_CURSOR" in argv
        if calls is not None:
            calls.append(argv)
        rc, out = next(it)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=b"")
    return run


def tagged(*seqs, sid=SID):
    return b"".join(e.tagged() for e in entries(E(*seqs, sid=sid)))


def test_read_held_no_files_is_empty(tmp_path):
    assert jp.read_held(str(tmp_path), run=_fake_run([])) == (jp.Held.empty(), None)


def test_read_held_zero_entries_is_empty_not_a_wedge(tmp_path):
    (tmp_path / "lab.journal").write_bytes(b"x")
    assert jp.read_held(str(tmp_path), run=_fake_run([(0, b"")])) == (jp.Held.empty(), None)


def test_read_held_is_the_newest_entry_s_box_cursor(tmp_path):
    (tmp_path / "lab.journal").write_bytes(b"x")
    calls = []
    held, problem = jp.read_held(str(tmp_path), run=_fake_run([(0, tagged(5))], calls))
    assert problem is None and held.cursor == cursor(5).encode()
    assert calls[0][1] == f"--file={tmp_path / 'lab.journal'}" and "-n" in calls[0]


@pytest.mark.parametrize("outputs,want", [
    ([(1, b"")], "rc 1"),
    ([(0, b"lower=x\n\n")], "not export format"),
    ([(0, f"__REALTIME_TIMESTAMP={RT0}\nMESSAGE=x\n\n".encode())], "carries a box cursor"),
])
def test_read_held_problems_are_named_never_empty(tmp_path, outputs, want):
    (tmp_path / "lab.journal").write_bytes(b"x")
    held, problem = jp.read_held(str(tmp_path), run=_fake_run(outputs))
    assert held is None and want in problem


def test_journal_top_is_the_max_over_our_files_by_journal_field(tmp_path):
    """Per file the last match is that file's highest (we append each journal
    in seqnum order); across files the MAX — no clock read anywhere."""
    for n in ("lab.journal", "lab@0001.journal", "lab@0002.journal"):
        (tmp_path / n).write_bytes(b"x")
    calls = []
    run = _fake_run([(0, tagged(9)), (0, b""), (0, tagged(5))], calls)   # max is NOT last
    assert jp.journal_top(str(tmp_path), SID, run=run) == 9
    assert [c[1] for c in calls] == [f"--file={tmp_path / n}" for n in
                                     ("lab.journal", "lab@0001.journal", "lab@0002.journal")]
    assert all(c[-1] == f"MESHFORGE_SRC_JOURNAL={SID}" for c in calls)


def test_journal_top_none_when_no_file_holds_that_journal(tmp_path):
    (tmp_path / "lab.journal").write_bytes(b"x")
    assert jp.journal_top(str(tmp_path), SID, run=_fake_run([(0, b"")])) is None


@pytest.mark.parametrize("out,want", [(tagged(5, sid=SID2), "returned"),
                                      (b"lower=x\n\n", "not export format")])
def test_journal_top_a_wrong_answer_is_a_problem(tmp_path, out, want):
    (tmp_path / "lab.journal").write_bytes(b"x")
    with pytest.raises(jp.HeldUnreadable, match=want):
        jp.journal_top(str(tmp_path), SID, run=_fake_run([(0, out)]))


def test_journal_top_refuses_a_non_id_before_any_match(tmp_path):
    (tmp_path / "lab.journal").write_bytes(b"x")
    with pytest.raises(jp.HeldUnreadable):
        jp.journal_top(str(tmp_path), "x OR 1", run=lambda *a, **k: pytest.fail("ran"))


# ── status ────────────────────────────────────────────────────────────────

NOW = RT0 / 1e6 + 30


def test_status_line_healthy():
    st = {"phase": "streaming", "last_realtime": RT0, "join": {"kind": "contiguous"},
          "totals": {"initial": 1, "contiguous": 3}}
    head, second = jp.render_box("lab", st, None, "active", 3 * 2**20, NOW)
    assert head == "lab: active · streaming · last entry 30 s ago · join contiguous · 3.0 MB"
    assert "no break measured — 3 resume(s) measured contiguous" in second


def test_status_line_names_the_breaks_and_the_unknown_tail():
    st = {"phase": "streaming", "last_realtime": RT0, "join": {"kind": "journal_restarted"},
          "totals": {"contiguous": 2, "gap": 1, "journal_restarted": 1},
          "gaps": [{"kind": "gap", "lost": 3},
                   {"kind": "journal_restarted", "old_tail": "UNKNOWN"}]}
    _, second = jp.render_box("lab", st, None, "active", 10, NOW)
    assert "gap ×1" in second and "journal_restarted ×1" in second
    assert "old tail UNKNOWN" in second


@pytest.mark.parametrize("st,problem,active,size,want", [
    (None, "state unreadable: ValueError", "not active", 1, "state UNREADABLE"),
    (None, None, None, None, "unit state UNKNOWN"),
    (None, None, "active", None, "size ?"),
    ({}, None, "active", 0, "no pull state yet"),
    ({"phase": "streaming", "totals": {}}, None, "active", 8 << 20,
     "no pull recorded in this state — the file holds 8.0 MB"),
])
def test_status_never_blanks_what_it_cannot_see(st, problem, active, size, want):
    assert want in " ".join(jp.render_box("lab", st, problem, active, size, NOW))


@pytest.mark.parametrize("totals,want", [
    ({}, "nothing pulled yet"),
    ({"initial": 1}, "first pull only — no resume measured yet"),
    ({"initial": 1, "contiguous": 2}, "2 resume(s) measured contiguous"),
])
def test_status_never_claims_contiguous_over_zero_resumes(totals, want):
    st = {"phase": "streaming", "totals": totals}
    assert want in jp.render_box("lab", st, None, "active", 0, NOW)[1]


def test_status_shows_why_a_pull_refused():
    st = {"phase": "refused", "end_why": "no journal-remote", "totals": {}}
    assert "last end: no journal-remote" in jp.render_box("lab", st, None, "not active", 0, NOW)[1]


@pytest.mark.parametrize("rc,want", [(255, "unreachable, key not granted, or host key changed"),
                                     (126, "REFUSED"), (0, "stream ended"), (1, "ssh rc 1")])
def test_how_a_stream_ended_is_named_from_ssh_rc(rc, want):
    assert want in jp.ssh_end_why(rc)


def test_status_says_when_nothing_is_pulled_here(tmp_path, capsys):
    assert jp.status(str(tmp_path)) == 0
    assert "no journal pull on this host" in capsys.readouterr().out


def test_status_reads_the_unit_through_the_one_service_reader(monkeypatch):
    import utils.service_check as sc
    for got, want in ((True, "active"), (False, "not active"), (None, None)):
        monkeypatch.setattr(sc, "is_user_unit_active", lambda u, g=got: g)
        assert jp._unit_active("lab") == want


# ── Fable r4 folds ────────────────────────────────────────────────────────

def forged(seq, fake_i="ffffffffffff"):
    """A box entry whose MESSAGE-side data carries OUR tag name (any process
    can log any non-underscore field)."""
    raw = entry(seq)
    fake = f"s={SID};i={fake_i};b={BOOT};m=1;t=1;x=1".encode()
    return raw[:-1] + b"MESHFORGE_SRC_CURSOR=" + fake + b"\n\n"


def test_a_logged_tag_never_becomes_identity_and_is_renamed():
    e = entries(forged(3))[0]
    assert e.forged and e.ident() == (SID, 3)              # the REAL __CURSOR
    t = e.tagged()
    assert b"MESHFORGE_SRC_CURSOR_FORGED=s=" in t
    back = entries(t, from_box=False)[0]                    # our file's view
    assert back.ident() == (SID, 3)


def test_a_logged_tag_cannot_poison_the_gap_count():
    """Fable r4 (reproduced): a forged i=ffffffffffff read as a 2.8e14 gap and
    hid the next 50 real losses."""
    j, kept = join(E(1, 2), forged(3) + E(4) + E(60))
    assert kept == [3, 4, 60] and j.forged == 1
    assert kinds(j) == ["contiguous", "gap"] and j.events[1]["lost"] == 55


def test_a_binary_logged_tag_is_renamed_too():
    raw = entry(3)[:-1] + b"MESHFORGE_SRC_CURSOR\n" + struct.pack("<Q", 4) + b"evil\n\n"
    e = entries(raw)[0]
    assert e.forged and b"MESHFORGE_SRC_CURSOR_FORGED\n" in e.tagged()


def test_our_file_read_back_ignores_its_own___CURSOR():
    """An untagged file is not ours — its own __CURSOR is no box identity."""
    assert entries(entry(3), from_box=False)[0].ident() is None


def test_totals_count_every_event_past_the_display_cap(rig):
    """Fable r4 (reproduced): totals came from the 200-capped list."""
    n = jp.EVENTS_KEPT + 60
    rig(E(1))
    _, st, _, _ = rig(b"".join(entry(s) for s in range(3, 3 + 2 * n, 2)))
    assert st["totals"]["gap"] == n


def test_memory_is_one_int_per_journal():
    """Fable r4 asked for bounded memory: the dedupe is one top per journal."""
    j = jp.Joiner(jp.Held.empty(), lambda sid: None)
    for s_ in range(1, 5000):
        j.accept(entries(entry(s_))[0])
    assert j.top == {SID: 4999}


@pytest.mark.parametrize("stderr", [b"File /x/lab.journal uses an unsupported feature, ignoring file.",
                                    b"Journal file corrupted"])
def test_read_held_a_journalctl_warning_is_a_problem_not_empty(tmp_path, stderr):
    """Fable r4 (reproduced): a corrupt file → rc 0, empty stdout, a warning
    on stderr → read as EMPTY → initial pull, history silently dropped."""
    (tmp_path / "lab.journal").write_bytes(b"x")
    run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"", stderr=stderr)
    held, problem = jp.read_held(str(tmp_path), run=run)
    assert held is None and "warned" in problem


def test_read_held_a_zero_byte_file_is_damaged_not_empty(tmp_path):
    (tmp_path / "lab.journal").write_bytes(b"")
    held, problem = jp.read_held(str(tmp_path), run=lambda *a, **k: pytest.fail("ran"))
    assert held is None and "0 bytes" in problem


def test_status_shows_what_was_never_trusted_as_identity():
    """Fable r5 nit: the forged / unidentified / rejected counters were kept
    and never shown."""
    st = {"phase": "streaming", "totals": {"initial": 1}, "unidentified": 2,
          "forged_tags": 1, "rejected": 0}
    second = jp.render_box("lab", st, None, "active", 10, NOW)[1]
    assert "this connection: no cursor 2, forged tag 1" in second and "no clock" not in second


def test_our_journal_field_is_written_and_a_logged_one_renamed():
    e = entries(entry(3))[0]
    assert e.tagged().endswith(f"MESHFORGE_SRC_JOURNAL={SID}\n\n".encode())
    raw = entry(3)[:-1] + b"MESHFORGE_SRC_JOURNAL=" + b"c" * 32 + b"\n\n"
    f = entries(raw)[0]
    assert f.forged and b"MESHFORGE_SRC_JOURNAL_FORGED=" + b"c" * 32 in f.tagged()
    assert f.tagged().count(b"\nMESHFORGE_SRC_JOURNAL=") == 1


# ── Fable r6 #1: ONE file set for both readers ────────────────────────────

def test_both_readers_see_the_unclean_stop_file(tmp_path):
    """journal-remote renames a file left online by a hard stop to
    `<box>@….journal~` and starts a fresh one. The resume read and the top
    read must see the SAME files — a `~` file holding the top was seen by
    one and not the other (299,160 false losses on real files)."""
    (tmp_path / "lab@0006-0001.journal~").write_bytes(b"x")
    (tmp_path / "lab.journal").write_bytes(b"x")
    (tmp_path / "state.json").write_text("{}")
    (tmp_path / "lab.journal.tmp").write_bytes(b"x")       # not a journal
    want = [f"--file={tmp_path / n}" for n in ("lab.journal", "lab@0006-0001.journal~")]
    calls = []
    held, _ = jp.read_held(str(tmp_path), run=_fake_run([(0, tagged(9))], calls))
    assert [a for a in calls[0] if a.startswith("--file=")] == want
    calls.clear()
    top = jp.journal_top(str(tmp_path), SID, run=_fake_run([(0, tagged(3)), (0, tagged(9))], calls))
    assert [c[1] for c in calls] == want and top == 9
    assert held.cursor == cursor(9).encode()


def test_a_zero_byte_unclean_file_is_damaged_too(tmp_path):
    (tmp_path / "lab@x.journal~").write_bytes(b"")
    held, problem = jp.read_held(str(tmp_path), run=lambda *a, **k: pytest.fail("ran"))
    assert held is None and "0 bytes" in problem


def test_status_size_is_the_journal_files_only(tmp_path):
    """Fable r6 #4: state.json + its moved-aside copy + the lock read as
    'the file holds 435 B' over a 0-byte journal."""
    (tmp_path / "state.json").write_bytes(b"s" * 300)
    (tmp_path / "relay.lock").write_bytes(b"")
    (tmp_path / "lab.journal").write_bytes(b"j" * 10)
    (tmp_path / "lab@1.journal~").write_bytes(b"j" * 5)
    assert jp._dir_size(str(tmp_path)) == 15


# ── Fable r7 folds ────────────────────────────────────────────────────────

def test_the_join_is_VERIFIED_when_the_box_re_sends_our_last_entry():
    f = as_file(E(1, 2, 3))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    kept = [e.ident()[1] for e in entries(E(3, 4)) if j.accept(e)]
    assert kept == [4] and j.verified is True
    assert j.verdict == {"kind": "contiguous", "at_realtime": RT0 + 4000, "verified": True}
    line = jp.render_box("lab", {"phase": "streaming", "join": j.verdict}, None, "active", 1, NOW)[0]
    assert "contiguous (verified" in line


def test_a_RESTORED_journal_under_the_same_id_is_diverged_not_held():
    """Fable r7 #1 (reproduced): a persistent box restored from an image keeps
    its journal id and reuses seqnums. The box re-sends 'seqnum 10' with
    other content — never dropped as held, never read as contiguous."""
    f = as_file(E(*range(1, 11)))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    after = b"".join(entry(n, msg="AFTER-RESTORE", x=0xbad) for n in (10, 11, 12))
    kept = [e.ident()[1] for e in entries(after) if j.accept(e)]
    assert kept == [10, 11, 12] and j.verified is False and j.dropped == 0
    v = j.verdict
    assert v["kind"] == "journal_diverged" and v["lost"] == "UNKNOWN" and v["at_seqnum"] == 10
    assert "journal_diverged" not in jp.CLEAN_KINDS
    st = {"phase": "streaming", "join": v, "totals": {"journal_diverged": 1}, "gaps": [v]}
    assert "journal_diverged ×1" in jp.render_box("lab", st, None, "active", 1, NOW)[1]


def test_a_vacuumed_last_entry_leaves_the_join_UNVERIFIED_and_says_so():
    f = as_file(E(1, 2, 3))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    assert [e.ident()[1] for e in entries(E(7)) if j.accept(e)] == [7]
    assert j.verdict["kind"] == "gap" and j.verdict["verified"] is None
    line = jp.render_box("lab", {"phase": "streaming", "join": j.verdict}, None, "active", 1, NOW)[0]
    assert "unverified" in line and "did not re-send" in line


def test_a_join_with_no_predecessor_held_SAYS_unverified():
    """Fable r8 #2: newest-after-a-gap → no predecessor → the join read
    'contiguous' like a measured one."""
    f = as_file(E(1, 2, 3, 7))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    assert [e.ident()[1] for e in entries(E(8)) if j.accept(e)] == [8]
    line = jp.render_box("lab", {"phase": "streaming", "join": j.verdict}, None, "active", 1, NOW)[0]
    assert "contiguous (unverified: no direct predecessor held" in line


def test_the_first_pull_carries_no_verification_claim():
    j = jp.Joiner(jp.Held.empty(), lambda sid: None)
    j.accept(entries(E(1))[0])
    assert "verified" not in j.verdict


def test_relay_a_stall_rewind_never_re_sends_what_this_connection_wrote(rig, tmp_path, monkeypatch):
    """Fable r7 #2 (reproduced): entries still in the pipe when the stall fired
    were relayed, then the rewind deduped by the tops as FIRST read — the
    '' stream re-sent them."""
    rig(E(1, 2, 3))
    late = tmp_path / "late.bin"
    late.write_bytes(E(3, 4, 5))
    ssh = tmp_path / "late_ssh"
    ssh.write_text(f"#!{sys.executable}\nimport signal, sys, time\n"
                   "req = sys.argv[-1]\n"
                   "if req == '':\n"
                   f"    sys.stdout.buffer.write({E(*range(1, 7))!r}); sys.exit(0)\n"
                   "def late(*a):\n"
                   f"    sys.stdout.buffer.write(open({str(late)!r}, 'rb').read()); sys.stdout.flush(); sys.exit(0)\n"
                   "signal.signal(signal.SIGTERM, late)\n"
                   "time.sleep(30)\n")
    ssh.chmod(0o755)
    monkeypatch.setattr(jp, "ssh_argv", lambda cfg, box, req: [str(ssh), req])
    _, st, out, _ = rig(b"")
    assert seqs_in(out) == [1, 2, 3, 4, 5, 6]
    assert st["rewound"] and st["dropped_overlap"] >= 5


def test_read_held_skips_an_untagged_newest_entry():
    """Fable r7 #5: an entry relayed without a cursor was the newest → every
    start refused 'not ours?' until a human acted."""
    out = tagged(4, 5) + f"__REALTIME_TIMESTAMP={RT0}\nMESSAGE=x\n\n".encode()
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        Path(d, "lab.journal").write_bytes(b"x")
        held, problem = jp.read_held(d, run=_fake_run([(0, out)]))
    assert problem is None and held.cursor == cursor(5).encode() and held.prev == cursor(4).encode()


def test_a_directory_named_like_a_journal_is_not_a_file(tmp_path):
    """Fable r7 #4: `-D` skipped it; a --file= list refused forever."""
    (tmp_path / "sub.journal").mkdir()
    (tmp_path / "lab.journal").write_bytes(b"x")
    assert jp._journal_files(str(tmp_path)) == [str(tmp_path / "lab.journal")]


def test_journal_top_re_lists_when_journal_remote_moves_a_file_mid_read(tmp_path):
    """Fable r7 #3: journal-remote renames `<box>.journal` (rotation, or
    `…journal~` after an unclean stop) and reuses the name. A read of the
    NEW file under the old name is never kept: inodes are re-checked."""
    live = tmp_path / "lab.journal"
    live.write_bytes(b"old")
    answers = {}

    def run(argv, **kw):
        f = argv[1][len("--file="):]
        if f == str(live) and not answers:
            # the old file holds seqnum 9; it is set aside DURING this read
            answers["moved"] = True
            os.rename(live, tmp_path / "lab@0001-0002.journal~")
            live.write_bytes(b"new")                  # same name, new inode
            return SimpleNamespace(returncode=0, stdout=tagged(9), stderr=b"")
        held = {str(tmp_path / "lab@0001-0002.journal~"): tagged(9), str(live): b""}
        return SimpleNamespace(returncode=0, stdout=held[f], stderr=b"")
    assert jp.journal_top(str(tmp_path), SID, run=run) == 9
    assert answers == {"moved": True}


def test_journal_top_gives_up_loudly_when_files_never_settle(tmp_path):
    live = tmp_path / "lab.journal"
    live.write_bytes(b"x")

    n = [0]

    def run(argv, **kw):
        # set the old file ASIDE (it keeps its inode, as journal-remote's rename
        # does) and create a new one: a guaranteed new inode on any filesystem
        # (Fable r9 #1: unlink + create reused the inode on ext4)
        n[0] += 1
        os.rename(live, tmp_path / f"aside{n[0]}")
        live.write_bytes(b"x")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    with pytest.raises(jp.HeldUnreadable, match="kept moving"):
        jp.journal_top(str(tmp_path), SID, run=run)


def boot_entry(seq, boot, sid=SID):
    raw = entry(seq, sid=sid)
    return raw.replace(BOOT.encode(), boot.encode())


def test_a_journal_id_that_survives_a_reboot_is_SAID_to_be_a_disk_journal():
    """Fable r9 #3: a box flipped back to disk after install joined 'contiguous
    (verified)' across a reboot. Same journal id + new boot id cannot happen
    on a RAM journal — say it."""
    f = as_file(E(1, 2, 3))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    kept = [e.ident()[1] for e in entries(boot_entry(4, "c" * 32)) if j.accept(e)]
    assert kept == [4]
    assert [ev["kind"] for ev in j.events] == ["contiguous", "disk_journal_seen"]
    assert "disk_journal_seen" not in jp.CLEAN_KINDS


def test_the_same_boot_never_reads_as_a_disk_journal():
    f = as_file(E(1, 2, 3))
    j = jp.Joiner(held_of(f), top_from(f), may_rewind=True)
    for e in entries(E(3, 4, 5)):
        j.accept(e)
    assert [ev["kind"] for ev in j.events] == ["contiguous"]


def test_a_reboot_join_names_the_reboot_not_a_vacuum():
    """Fable r9 #6."""
    j, _ = join(E(500, sid=SID2), E(1, 2), may_rewind=True)
    assert j.verdict["kind"] == "journal_restarted"
    assert "gone on the box (rebooted)" in j.verdict["unverified_why"]


# ── message text never reaches our file (2026-12-23) ─────────────────────

def _mt(seq, msg):
    return entry(seq, msg=msg).replace(b"MESSAGE=", b"_SYSTEMD_UNIT=meshtasticd.service\nMESSAGE=")


def test_relay_writes_no_message_text_counts_it_and_still_resumes(rig):
    pfx = "INFO  | 02:43:29 310406 [Router] "
    feed = (_mt(1, pfx + "Lora RX (id=0x01)")
            + _mt(2, pfx + "Received text msg from=0x1, id=0x2, msg=SECRETWORD hi")
            + _mt(3, "SECRETWORD line two"))
    _, st, out, _ = rig(feed)
    assert b"SECRETWORD" not in out and b"Lora RX" in out
    assert seqs_in(out) == [1, 2, 3] and st["text_blanked"] == 2
    assert "message text removed 2" in jp.render_box("lab", st, None, "active", 9, NOW)[1]
    _, st, out, _ = rig(feed + _mt(4, "SECRETWORD line three"))       # a resume inside the text
    assert b"SECRETWORD" not in out and seqs_in(out) == [1, 2, 3, 4]
    assert st["join"]["kind"] == "contiguous"


def test_relay_blanks_an_entry_with_no_cursor_too(rig):
    raw = _mt(1, "INFO  | 02:43:29 1 Received text msg from=0x1, id=0x2, msg=SECRETWORD")
    assert b"SECRETWORD" not in rig(re.sub(rb"__CURSOR=[^\n]*\n", b"", raw))[2]


def test_a_rewind_forgets_which_texts_were_open(rig):
    """After a rewind we join the box's journal afresh: a loose line is doubtful
    again, even though the dropped connection had left that stream closed."""
    pfx = "INFO  | 02:43:29 310406 [Router] "
    rig(_mt(1, pfx + "Lora RX") + _mt(2, pfx + "Lora RX"))
    real, primed = jp.Redactor.forget, []

    def forget(self):
        if hasattr(self, "_open"):            # the rewind, not the construction
            self.entry(_mt(3, pfx + "Lora RX"))      # this stream reads "no text open"
            assert self.entry(_mt(4, "plain")) == _mt(4, "plain")
            primed.append(1)
        real(self)
    other = entry(9, sid=SID2, msg="x")
    loose = entry(10, sid=SID2, msg="SECRETWORD").replace(
        b"MESSAGE=", b"_SYSTEMD_UNIT=meshtasticd.service\nMESSAGE=")
    jp.Redactor.forget = forget
    try:
        _, st, out, _ = rig(other, on_empty=other + loose)
    finally:
        jp.Redactor.forget = real
    assert st["rewound"] and primed == [1]
    assert b"SECRETWORD" not in out
