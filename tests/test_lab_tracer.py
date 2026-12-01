"""Tests for src/lab/lxmf_tracer.py — sender / ACK matcher.

Unit-only. The end-to-end run_trace() requires RNS, so we cover its
component pieces (peer parsing, ACK matching) and reserve integration
testing for live-fleet smoke (box-a self-loopback).
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


# --------------------------------------------------------- peer file parsing


def test_parse_peers_file_basic():
    from lab.lxmf_tracer import parse_peers_file

    text = """
        # Lab peers — one per line
        box-a=0123456789abcdef0123456789abcdef
        moc=fedcba9876543210fedcba9876543210
    """
    peers = parse_peers_file(text)
    names = [p.name for p in peers]
    assert names == ["box-a", "moc"]
    assert peers[0].dest_hash == bytes.fromhex(
        "0123456789abcdef0123456789abcdef"
    )


def test_parse_peers_file_preserves_order():
    """Operator can put the slow link last; tracer must respect order."""
    from lab.lxmf_tracer import parse_peers_file

    text = (
        "moc3=" + "11" * 16 + "\n"
        "moc=" + "22" * 16 + "\n"
        "moc1=" + "33" * 16 + "\n"
    )
    peers = parse_peers_file(text)
    assert [p.name for p in peers] == ["moc3", "moc", "moc1"]


def test_parse_peers_file_skips_invalid_lines():
    from lab.lxmf_tracer import parse_peers_file

    text = (
        "good=" + "ab" * 16 + "\n"
        "bare-line-no-equals\n"
        "noname=" + "cd" * 16 + "\n"  # ok actually
        "badhash=not-hex\n"
        "shorthash=abcd\n"
        "=" + "ef" * 16 + "\n"        # empty name
        "# only=ignored=comment\n"
    )
    peers = parse_peers_file(text)
    names = [p.name for p in peers]
    assert "good" in names
    assert "noname" in names
    assert "badhash" not in names
    assert "shorthash" not in names
    assert "" not in names


def test_parse_peers_file_handles_inline_comments():
    from lab.lxmf_tracer import parse_peers_file

    text = "moc=" + "aa" * 16 + "   # canonical gateway\n"
    peers = parse_peers_file(text)
    assert len(peers) == 1
    assert peers[0].name == "moc"


def test_parse_peers_file_normalizes_hash_case():
    from lab.lxmf_tracer import parse_peers_file

    text = "MOC=AABBCCDDEEFF00112233445566778899\n"
    peers = parse_peers_file(text)
    assert len(peers) == 1
    assert peers[0].hash_hex == "aabbccddeeff00112233445566778899"


# ----------------------------------------------------------- ACK matching


def _pending(seq, name="peer"):
    from lab.lxmf_tracer import _PendingPing

    p = _PendingPing(
        seq=seq, peer_name=name,
        sent_at_monotonic=time.monotonic(),
    )
    return p


def test_match_ack_to_pending_happy_path():
    from lab.lxmf_tracer import match_ack_to_pending

    p1 = _pending(7, "moc")
    pending = {7: p1}

    body = "ACK seq=7 orig=box-a recv_at=2026-05-12T03:00:00Z"
    match = match_ack_to_pending(body, "box-a", pending)
    assert match is not None
    seq, returned = match
    assert seq == 7
    assert returned is p1


def test_match_ack_ignores_other_origin():
    """An ACK destined for a different tracer instance must not match."""
    from lab.lxmf_tracer import match_ack_to_pending

    pending = {3: _pending(3, "peer")}
    body = "ACK seq=3 orig=other-box recv_at=2026-05-12T03:00:00Z"
    assert match_ack_to_pending(body, "box-a", pending) is None


def test_match_ack_ignores_unknown_seq():
    """Late ACK after the seq has been timed out and pruned must not match."""
    from lab.lxmf_tracer import match_ack_to_pending

    pending = {3: _pending(3)}
    body = "ACK seq=99 orig=box-a recv_at=2026-05-12T03:00:00Z"
    assert match_ack_to_pending(body, "box-a", pending) is None


def test_match_ack_handles_out_of_order_seq():
    """Two PINGs out, ACK for the later one arrives first — must match correctly."""
    from lab.lxmf_tracer import match_ack_to_pending

    p1 = _pending(1, "a")
    p2 = _pending(2, "b")
    pending = {1: p1, 2: p2}

    # ACK for seq=2 arrives while seq=1 is still pending.
    body2 = "ACK seq=2 orig=box-a recv_at=2026-05-12T03:00:01Z"
    match = match_ack_to_pending(body2, "box-a", pending)
    assert match is not None
    assert match[0] == 2
    assert match[1] is p2

    # Then seq=1 arrives.
    body1 = "ACK seq=1 orig=box-a recv_at=2026-05-12T03:00:02Z"
    match = match_ack_to_pending(body1, "box-a", pending)
    assert match is not None
    assert match[0] == 1
    assert match[1] is p1


def test_match_ack_rejects_garbage_body():
    from lab.lxmf_tracer import match_ack_to_pending

    pending = {1: _pending(1)}
    assert match_ack_to_pending("hello", "box-a", pending) is None
    assert match_ack_to_pending("", "box-a", pending) is None
    assert match_ack_to_pending(
        "PING seq=1 from=moc", "box-a", pending,
    ) is None


# --------------------------------------------- _PendingPing event signalling


def test_pending_ping_event_is_thread_safe():
    """RTT measurement uses Event for cross-thread signaling — verify shape."""
    from lab.lxmf_tracer import _PendingPing

    p = _PendingPing(seq=1, peer_name="x", sent_at_monotonic=time.monotonic())
    assert not p.ack_event.is_set()

    def _signal_later():
        time.sleep(0.05)
        p.rtt_ms = 42
        p.ack_event.set()

    t = threading.Thread(target=_signal_later)
    t.start()
    assert p.ack_event.wait(1.0) is True
    t.join()
    assert p.rtt_ms == 42


# --------------------------------------- load_peers reads from default path


def test_load_peers_returns_empty_when_file_absent(tmp_path):
    from lab.lxmf_tracer import load_peers

    missing = tmp_path / "nonexistent_peers"
    assert load_peers(missing) == []


def test_load_peers_reads_from_explicit_path(tmp_path):
    from lab.lxmf_tracer import load_peers

    peers_file = tmp_path / "peers"
    peers_file.write_text("moc=" + "ab" * 16 + "\n")
    peers = load_peers(peers_file)
    assert len(peers) == 1
    assert peers[0].name == "moc"


# ---------------------------------------------------------- state file writes


def test_write_state_file_round_trip(tmp_path):
    """One JSON object per file, single-line, newline-terminated.

    The rollup ssh-fans `cat tracer-*.json` across the fleet; the result
    is one JSONL stream. The single-line + newline shape is load-bearing.
    """
    import json
    from lab.lxmf_tracer import TraceResult, write_state_file

    results = [
        TraceResult(seq=1, peer="box-a", result="ok", rtt_ms=42),
        TraceResult(seq=2, peer="box-b", result="timeout", rtt_ms=0),
        TraceResult(seq=3, peer="box-c", result="no-route", rtt_ms=0),
    ]
    path = write_state_file(
        results, fire_at_unix=1_700_000_000.0,
        self_short="test-host", state_dir=tmp_path,
    )
    assert path is not None
    assert path.name == "tracer-1700000000.json"

    raw = path.read_text()
    assert raw.endswith("\n"), "trailing newline required for cat-concat JSONL"
    assert "\n" not in raw.rstrip("\n"), "must be single-line"

    doc = json.loads(raw)
    assert doc["schema_version"] == 1
    assert doc["self_short"] == "test-host"
    assert doc["fire_at_unix"] == 1_700_000_000.0
    assert doc["fire_at_iso"].endswith("Z")
    assert len(doc["results"]) == 3
    assert doc["results"][0] == {
        "seq": 1, "peer": "box-a", "result": "ok", "rtt_ms": 42,
        "path_retries_used": 1,
    }


def test_write_state_file_creates_dir(tmp_path):
    """First fire creates the state dir; we don't expect operator to mkdir."""
    from lab.lxmf_tracer import write_state_file

    nested = tmp_path / "does" / "not" / "yet" / "exist"
    assert not nested.exists()
    path = write_state_file(
        [], fire_at_unix=1.0, self_short="x", state_dir=nested,
    )
    assert path is not None
    assert nested.is_dir()


def test_write_state_file_atomic_replace(tmp_path):
    """Write goes via tmp + os.replace — a partial file shouldn't be visible."""
    from lab.lxmf_tracer import write_state_file

    write_state_file([], fire_at_unix=1.0, self_short="x", state_dir=tmp_path)
    files = sorted(tmp_path.iterdir())
    # Only the final file should exist — no stray .tmp leftover.
    assert [p.name for p in files] == ["tracer-1.json"]


def test_prune_state_dir_removes_only_expired(tmp_path):
    """TTL is mtime-based; files newer than cutoff stay."""
    import os
    from lab.lxmf_tracer import prune_state_dir

    now = 2_000_000_000.0
    fresh = tmp_path / "tracer-1999999999.json"
    stale = tmp_path / "tracer-100.json"
    other = tmp_path / "not-a-tracer.json"
    for p in (fresh, stale, other):
        p.write_text("{}\n")
    # Force mtimes (write_text sets to current time otherwise).
    os.utime(fresh, (now - 60, now - 60))
    os.utime(stale, (now - 30 * 86400, now - 30 * 86400))
    os.utime(other, (now - 30 * 86400, now - 30 * 86400))

    deleted = prune_state_dir(tmp_path, ttl_days=7, now_unix=now)
    assert deleted == 1
    assert fresh.exists()
    assert not stale.exists()
    # Unrelated files in the dir must be untouched — only tracer-*.json
    # matches the prune glob.
    assert other.exists()


def test_prune_state_dir_handles_missing_dir(tmp_path):
    from lab.lxmf_tracer import prune_state_dir

    assert prune_state_dir(tmp_path / "nope", ttl_days=7) == 0


def test_write_state_file_returns_none_on_oserror(tmp_path, monkeypatch):
    """A write failure must not propagate — tracer is observability, not gating."""
    from lab.lxmf_tracer import write_state_file

    # Point at a path where mkdir will fail (parent is a file, not a dir).
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir")
    result = write_state_file(
        [], fire_at_unix=1.0, self_short="x",
        state_dir=blocker / "child",
    )
    assert result is None


# --------------------------------- _resolve_path retries (today's symptom)


class _FakeTransport:
    """Stand-in for RNS.Transport with controllable path availability.

    has_path() returns True only after ``request_path`` has been called
    ``required_calls`` times. Simulates the path-table cold-start:
    first request_path triggers an announce flood, but the path only
    populates after a second/third pass.
    """
    def __init__(self, required_calls: int):
        self._required = required_calls
        self._request_calls = 0
        self.has_path_calls = 0

    def has_path(self, _dest_hash):
        self.has_path_calls += 1
        return self._request_calls >= self._required

    def request_path(self, _dest_hash):
        self._request_calls += 1


class _FakeRNS:
    def __init__(self, required_calls: int):
        self.Transport = _FakeTransport(required_calls)


def test_resolve_path_succeeds_first_try():
    """Happy path: path_table already has the destination."""
    from lab.lxmf_tracer import _resolve_path
    fake = _FakeRNS(required_calls=0)
    fake.Transport._request_calls = 1  # already populated
    resolved, attempts = _resolve_path(
        fake, b"\x00" * 16, timeout_s=0.1, retries=3,
    )
    assert resolved is True
    assert attempts == 1


def test_resolve_path_retries_on_cold_start():
    """Today's symptom: first request_path hasn't propagated; second
    succeeds. Attempts counter must reflect the retry."""
    from lab.lxmf_tracer import _resolve_path
    # Path becomes available after the second request_path. The wait
    # loop checks has_path immediately after request_path, so attempt 1
    # bumps request_calls to 1 (still needs 2), attempt 2 bumps to 2
    # → has_path() returns True.
    fake = _FakeRNS(required_calls=2)
    resolved, attempts = _resolve_path(
        fake, b"\x00" * 16,
        timeout_s=0.05,
        retries=3,
        retry_backoff_s=0.01,
    )
    assert resolved is True
    assert attempts == 2


def test_resolve_path_exhausts_all_retries_on_persistent_outage():
    """Real outage: path never populates. All retries must be used,
    then return (False, retries). The watchdog uses this to classify
    persistent-vs-transient."""
    from lab.lxmf_tracer import _resolve_path
    fake = _FakeRNS(required_calls=99999)  # never populates
    resolved, attempts = _resolve_path(
        fake, b"\x00" * 16,
        timeout_s=0.02,
        retries=3,
        retry_backoff_s=0.001,
    )
    assert resolved is False
    assert attempts == 3


def test_resolve_path_request_path_error_does_not_crash():
    """RNS bug or transient — request_path raising mid-retry must not
    propagate; we just count the attempt as failed and try again."""
    from lab.lxmf_tracer import _resolve_path

    class _CrashyTransport:
        def __init__(self):
            self.has_path_calls = 0
            self.request_path_calls = 0
        def has_path(self, _h):
            self.has_path_calls += 1
            return False
        def request_path(self, _h):
            self.request_path_calls += 1
            raise RuntimeError("simulated RNS hiccup")

    fake = type("F", (), {})()
    fake.Transport = _CrashyTransport()
    resolved, attempts = _resolve_path(
        fake, b"\x00" * 16,
        timeout_s=0.01, retries=2, retry_backoff_s=0.001,
    )
    assert resolved is False
    assert attempts == 2
    assert fake.Transport.request_path_calls == 2


# --------------------------------- --peer-timeout CLI override parser


def test_parse_peer_timeout_overrides_basic():
    from lab.lxmf_tracer import parse_peer_timeout_overrides
    overrides = parse_peer_timeout_overrides(["moc1=12", "moc2=6.5"])
    assert overrides == {"moc1": 12.0, "moc2": 6.5}


def test_parse_peer_timeout_overrides_skips_garbage():
    from lab.lxmf_tracer import parse_peer_timeout_overrides
    overrides = parse_peer_timeout_overrides([
        "moc1=12",
        "missing-equals",          # skipped
        "=5",                       # empty name
        "moc2=not-a-float",         # bad seconds
        "moc3=-1",                  # non-positive
        "moc4=8",
    ])
    assert overrides == {"moc1": 12.0, "moc4": 8.0}


def test_parse_peer_timeout_overrides_empty_input():
    from lab.lxmf_tracer import parse_peer_timeout_overrides
    assert parse_peer_timeout_overrides([]) == {}
    assert parse_peer_timeout_overrides(None) == {}


# --------------------------------- TraceResult includes retries field


def test_trace_result_path_retries_used_default_is_one():
    """TraceResult should default path_retries_used=1 so legacy callers
    that don't pass it still write a coherent state file."""
    from lab.lxmf_tracer import TraceResult
    r = TraceResult(seq=1, peer="x", result="ok", rtt_ms=42)
    assert r.path_retries_used == 1


def test_run_trace_labels_rns_init_failure_as_observer_side(monkeypatch, tmp_path):
    """An RNS init failure (incl. the #69 join-only refusal) is about THIS
    box, not the peers: every row says rns-init-error, never send-error."""
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # run_trace sweeps the tempdir
    import lab._lab_common as common
    from lab import lxmf_tracer as t
    monkeypatch.setitem(sys.modules, "RNS", MagicMock())
    monkeypatch.setitem(sys.modules, "LXMF", MagicMock())

    def boom(configdir, **kw):
        raise RuntimeError("@rns/x disappeared ... (join-only, Issue #69)")
    monkeypatch.setattr(common, "init_reticulum_with_watchdog", boom)
    peers = [t.Peer(name="moc1", hash_hex="00" * 16),
             t.Peer(name="moc2", hash_hex="11" * 16)]
    results = t.run_trace(peers)
    assert [r.result for r in results] == [t.RESULT_RNS_INIT_ERROR] * 2
    assert t.RESULT_RNS_INIT_ERROR != "send-error"


# --------------------------------- path-at-timeout witness (2026-11-30)
# the hub's probes to the lab Pi timed out 15:41-16:10 with a path PRESENT
# (timeout, never no-route) and healed at the 16:15 echo re-announce; which
# leg the stale path used was unrecoverable because the announce overwrote
# it. On every timeout the tracer now logs what rnsd ITSELF holds for that
# destination, so the next event names the leg. Tri-state: found / absent /
# UNKNOWN — a failed RPC must never read as "no path".

_DEST = bytes.fromhex("57a7f1400c1015d8907ff177daf89081")


class _PathRet:
    def __init__(self, table=None, exc=None):
        self._table, self._exc, self.calls = table, exc, 0

    def get_path_table(self, max_hops=None):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._table


def test_describe_path_found_names_hops_via_iface_and_ages():
    from lab.lxmf_tracer import describe_path
    ret = _PathRet([
        {"hash": b"\x01" * 16, "via": b"\x02" * 16, "hops": 4,
         "interface": "WRONG", "timestamp": 0, "expires": 0},
        {"hash": _DEST, "via": bytes.fromhex("a5010dc43044000457bb811c2c5dcf19"),
         "hops": 1, "interface": "AutoInterfacePeer[eth0/fe80::1]",
         "timestamp": 1000.0, "expires": 1000.0 + 7 * 86400},
    ])
    s = describe_path(ret, _DEST, now=1600.0)
    assert "expires_in_s=604200" in s
    assert "hops=1" in s
    assert "via=a5010dc4" in s
    assert "iface=AutoInterfacePeer[eth0/fe80::1]" in s
    assert "learned_s_ago=600" in s
    assert "WRONG" not in s


def test_describe_path_absent_is_not_unknown():
    from lab.lxmf_tracer import describe_path
    s = describe_path(_PathRet([]), _DEST, now=1.0)
    assert s == "path=absent"


def test_describe_path_rpc_failure_is_unknown_never_absent():
    from lab.lxmf_tracer import describe_path
    s = describe_path(_PathRet(exc=OSError("rpc wedged")), _DEST, now=1.0)
    assert s.startswith("path=UNKNOWN")
    assert "OSError" in s
    assert "absent" not in s


def test_describe_path_non_list_answer_is_unknown():
    from lab.lxmf_tracer import describe_path
    assert describe_path(_PathRet(None), _DEST, now=1.0).startswith("path=UNKNOWN")


def test_describe_path_clock_skew_is_flagged_not_negative():
    """rnsd's timestamp newer than our clock (NTP step, RTC-less Pi):
    say so, never print a negative age (honest_failure_modes #6)."""
    from lab.lxmf_tracer import describe_path
    ret = _PathRet([{"hash": _DEST, "via": _DEST, "hops": 2, "interface": "X",
                     "timestamp": 5000.0, "expires": 9000.0}])
    s = describe_path(ret, _DEST, now=1000.0)
    assert "learned_s_ago=clock?" in s
    assert "learned_s_ago=-" not in s


def test_run_trace_logs_path_at_timeout(monkeypatch, tmp_path, caplog):
    """Wiring: a PING that never ACKs logs ONE path-at-timeout line carrying
    rnsd's own view of that peer's path."""
    import logging
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    import lab._lab_common as common
    from lab import lxmf_tracer as t
    monkeypatch.setitem(sys.modules, "RNS", MagicMock())
    monkeypatch.setitem(sys.modules, "LXMF", MagicMock())
    ret = _PathRet([{"hash": _DEST, "via": _DEST, "hops": 3,
                     "interface": "TCPInterface[Client on X]",
                     "timestamp": time.time() - 60, "expires": time.time() + 60}])
    monkeypatch.setattr(common, "init_reticulum_with_watchdog", lambda configdir, **kw: ret)
    monkeypatch.setattr(common, "load_or_create_identity", lambda name: (MagicMock(), None))
    monkeypatch.setattr(t, "assert_rns_tx_allowed", lambda **kw: None, raising=False)
    monkeypatch.setattr(t, "teardown_active_links", lambda rns: 0)
    peers = [t.Peer(name="peer-a", hash_hex=_DEST.hex())]
    with caplog.at_level(logging.INFO, logger="lab.tracer"):
        results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05,
                              path_retries=1)
    assert [r.result for r in results] == ["timeout"]
    lines = [r.getMessage() for r in caplog.records if "path-at-timeout" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "peer=peer-a" in lines[0]
    assert "hops=3" in lines[0] and "iface=TCPInterface[Client on X]" in lines[0]
    assert ret.calls == 1


def test_run_trace_asks_rnsd_once_however_many_peers_time_out(monkeypatch, tmp_path, caplog):
    """A wedged rnsd costs RPC_TIMEOUT per ask; N timeouts must cost ONE
    ask (inside the bounded post-init region), and a failed ask reads
    UNKNOWN on every line — never absent."""
    import logging
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    import lab._lab_common as common
    from lab import lxmf_tracer as t
    monkeypatch.setitem(sys.modules, "RNS", MagicMock())
    monkeypatch.setitem(sys.modules, "LXMF", MagicMock())
    ret = _PathRet(exc=TimeoutError("rnsd wedged"))
    monkeypatch.setattr(common, "init_reticulum_with_watchdog", lambda configdir, **kw: ret)
    monkeypatch.setattr(common, "load_or_create_identity", lambda name: (MagicMock(), None))
    monkeypatch.setattr(t, "assert_rns_tx_allowed", lambda **kw: None, raising=False)
    monkeypatch.setattr(t, "teardown_active_links", lambda rns: 0)
    peers = [t.Peer(name="p%d" % i, hash_hex=("%02x" % i) * 16) for i in range(3)]
    with caplog.at_level(logging.INFO, logger="lab.tracer"):
        results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05,
                              path_retries=1)
    assert [r.result for r in results] == ["timeout"] * 3
    lines = [r.getMessage() for r in caplog.records if "path-at-timeout" in r.getMessage()]
    assert len(lines) == 3
    assert all("path=UNKNOWN (TimeoutError)" in ln for ln in lines), lines
    assert ret.calls == 1


# --------------------------------- path witness: review r1 folds (2026-11-30)


def _trace_harness(monkeypatch, tmp_path, ret, n_peers=2):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    import lab._lab_common as common
    from lab import lxmf_tracer as t
    lxmf = MagicMock()
    monkeypatch.setitem(sys.modules, "RNS", MagicMock())
    monkeypatch.setitem(sys.modules, "LXMF", lxmf)
    monkeypatch.setattr(common, "init_reticulum_with_watchdog", lambda configdir, **kw: ret)
    monkeypatch.setattr(common, "load_or_create_identity", lambda name: (MagicMock(), None))
    monkeypatch.setattr(common, "short_name", lambda: "me")
    monkeypatch.setattr(t, "assert_rns_tx_allowed", lambda **kw: None, raising=False)
    monkeypatch.setattr(t, "teardown_active_links", lambda rns: 0)
    # The real bound os._exit()s the whole pytest process on overrun: a
    # regression must FAIL a named test, never kill the session.
    import contextlib
    bounds = []

    @contextlib.contextmanager
    def _record_bound(timeout_s, *, label):
        bounds.append(timeout_s)
        yield
    monkeypatch.setattr(common, "bounded_block", _record_bound)
    monkeypatch.setattr(t, "_test_bounds", bounds, raising=False)
    peers = [t.Peer(name="p%d" % i, hash_hex=("%02x" % (i + 1)) * 16) for i in range(n_peers)]
    return t, lxmf, peers


def test_witness_never_turns_a_late_ack_into_ok(monkeypatch, tmp_path):
    """ACKs landing WHILE the witness asks rnsd are late: every result is
    decided before the witness runs, so both pings stay timeouts."""
    from lab._lab_common import make_ack_body
    holder = {}

    class _AckDuringAsk(_PathRet):
        def get_path_table(self, max_hops=None):
            self.calls += 1
            cb = holder["lxmf"].LXMRouter.return_value.register_delivery_callback.call_args[0][0]
            for seq in range(0, 20):
                cb(MagicMock(content=make_ack_body(seq, "me")))
            return []

    ret = _AckDuringAsk()
    t, lxmf, peers = _trace_harness(monkeypatch, tmp_path, ret)
    holder["lxmf"] = lxmf
    results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    assert [r.result for r in results] == ["timeout", "timeout"]
    assert ret.calls == 1


def test_witness_on_a_wedged_rnsd_is_bounded_and_unknown(monkeypatch, tmp_path):
    """An ask that never returns must not hold the fire (bounded_block's
    overrun is os._exit — the whole fire lost): bounded join, UNKNOWN."""
    import threading as _th
    release = _th.Event()

    class _Wedged(_PathRet):
        def get_path_table(self, max_hops=None):
            self.calls += 1
            # Well under CI's --timeout=30 (thread method): a regression that
            # blocks on this must FAIL by name, never kill the CI session.
            release.wait(3)
            return []

    ret = _Wedged()
    t, _lxmf, peers = _trace_harness(monkeypatch, tmp_path, ret)
    monkeypatch.setattr(t, "PATH_WITNESS_JOIN_S", 0.2, raising=False)
    t0 = time.monotonic()
    try:
        results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
        witness = [th for th in __import__("threading").enumerate()
                   if th.name == "tracer-path-witness" and th.is_alive()]
        # still blocked in the ask -> must be a daemon, or process exit hangs
        assert witness and all(th.daemon for th in witness)
    finally:
        release.set()
    assert time.monotonic() - t0 < 5
    assert [r.result for r in results] == ["timeout", "timeout"]
    assert all(r.path_at_timeout.startswith("path=UNKNOWN") for r in results)
    assert ret.calls == 1


def test_describe_path_non_finite_times_degrade_never_raise():
    from lab.lxmf_tracer import describe_path
    for bad in (float("inf"), float("-inf"), float("nan")):
        ret = _PathRet([{"hash": _DEST, "via": _DEST, "hops": 1, "interface": "X",
                         "timestamp": bad, "expires": bad}])
        s = describe_path(ret, _DEST, now=1000.0)
        assert "learned_s_ago=?" in s and "expires_in_s=?" in s


def test_describe_path_expired_entry_says_expired_not_clock():
    from lab.lxmf_tracer import describe_path
    ret = _PathRet([{"hash": _DEST, "via": _DEST, "hops": 1, "interface": "X",
                     "timestamp": 100.0, "expires": 970.0}])
    s = describe_path(ret, _DEST, now=1000.0)
    assert "expires_in_s=expired:30s_ago" in s
    assert "clock?" not in s


def test_witness_rides_the_state_file_and_the_fires_reader(monkeypatch, tmp_path):
    """The journal rotates on small boxes: the witness must survive in the
    per-fire JSON and reach /fleet/tracer-fires."""
    import json as _json
    from lab import lxmf_tracer as t
    rows = [t.TraceResult(seq=1, peer="p1", result="timeout", rtt_ms=0,
                          path_at_timeout="hops=2 via=ab iface=X"),
            t.TraceResult(seq=2, peer="p2", result="ok", rtt_ms=40)]
    path = t.write_state_file(rows, time.time(), "me", state_dir=tmp_path)
    data = _json.loads(Path(path).read_text())
    by = {r["peer"]: r for r in data["results"]}
    assert by["p1"]["path_at_timeout"] == "hops=2 via=ab iface=X"
    assert "path_at_timeout" not in by["p2"]
    # ...and the fleet reader (/fleet/tracer-fires) carries it per fire.
    from utils import tracer_fires
    monkeypatch.setattr(tracer_fires, "_tracer_dir", lambda: tmp_path)
    fires = tracer_fires.get_recent_fires(peer="p1", since_unix=time.time() - 3600)["fires"]
    # the un-gated reader never serves a name/address it cannot vouch for:
    # "X" is no RNS interface type and carries no tag -> relabelled
    assert fires and fires[0]["path_at_timeout"] == "hops=2 via=ab iface=?#?"


def test_witness_names_EACH_timed_out_peer_own_leg_and_skips_ok(monkeypatch, tmp_path):
    """3 peers: p0 ACKs in time, p1/p2 time out with DIFFERENT path entries.
    Each timeout carries its OWN leg (never a neighbour's — the exact
    misattribution this witness exists to prevent); the ok row carries none."""
    from lab._lab_common import make_ack_body
    h1, h2 = bytes([2]) * 16, bytes([3]) * 16
    now = time.time()
    ret = _PathRet([
        {"hash": h2, "via": b"\xbb" * 16, "hops": 4, "interface": "IFACE-TWO",
         "timestamp": now - 10, "expires": now + 100},
        {"hash": h1, "via": b"\xaa" * 16, "hops": 1, "interface": "IFACE-ONE",
         "timestamp": now - 10, "expires": now + 100},
    ])
    t, lxmf, peers = _trace_harness(monkeypatch, tmp_path, ret, n_peers=3)
    router = lxmf.LXMRouter.return_value
    acked = []

    def _ack_first(_lxm):
        if not acked:  # only p0 is pending at its own send
            cb = router.register_delivery_callback.call_args[0][0]
            for seq in range(0, 20):
                cb(MagicMock(content=make_ack_body(seq, "me")))
            acked.append(True)
    router.handle_outbound.side_effect = _ack_first
    results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    by = {r.peer: r for r in results}
    assert by["p0"].result == "ok" and by["p0"].path_at_timeout == ""
    # stored (off-box) form: type + tag only, and each peer's OWN leg
    assert by["p1"].result == "timeout" and "iface=?#" in by["p1"].path_at_timeout
    assert "hops=1" in by["p1"].path_at_timeout and "via=aaaaaaaa" in by["p1"].path_at_timeout
    assert by["p2"].result == "timeout" and "hops=4" in by["p2"].path_at_timeout
    assert "IFACE" not in by["p1"].path_at_timeout + by["p2"].path_at_timeout
    tag = lambda s: s.split("iface=")[1].split()[0]  # noqa: E731
    assert tag(by["p1"].path_at_timeout) != tag(by["p2"].path_at_timeout)
    assert ret.calls == 1


def test_post_init_bound_budgets_the_witness_join(monkeypatch, tmp_path):
    """The witness's bounded join is ADDED to the post-init bound, never
    taken out of the 20 s buffer."""
    t, _lxmf, peers = _trace_harness(monkeypatch, tmp_path, _PathRet([]))
    monkeypatch.setattr(t, "PATH_WITNESS_JOIN_S", 0.0)
    t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    monkeypatch.setattr(t, "PATH_WITNESS_JOIN_S", 100.0)
    t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    b0, b100 = t._test_bounds[-2], t._test_bounds[-1]
    assert abs((b100 - b0) - 100.0) < 1e-6


def test_thread_start_failure_reads_unknown_same_reason_for_all(monkeypatch, tmp_path):
    """Can't start the witness thread: blind -> UNKNOWN with the SAME reason on
    every row, no RPC, never path=absent. (Test design: Fable review r3.)"""
    import threading as _th
    ret = _PathRet([])
    t, _l, peers = _trace_harness(monkeypatch, tmp_path, ret, n_peers=3)
    orig = _th.Thread.start

    def boom(self):
        if self.name == "tracer-path-witness":
            raise RuntimeError("can't start new thread")
        return orig(self)
    monkeypatch.setattr(_th.Thread, "start", boom)
    results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    assert [r.path_at_timeout for r in results] == ["path=UNKNOWN (RuntimeError)"] * 3
    assert ret.calls == 0


def test_send_error_row_carries_no_witness(monkeypatch, tmp_path):
    """Only a TIMEOUT is witnessed; a send-error row is about the sender.
    (Test design: Fable review r3.)"""
    ret = _PathRet([])
    t, lxmf, peers = _trace_harness(monkeypatch, tmp_path, ret, n_peers=2)
    n = []

    def first_fails(_lxm):
        n.append(1)
        if len(n) == 1:
            raise OSError("send")
    lxmf.LXMRouter.return_value.handle_outbound.side_effect = first_fails
    results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    by = {r.peer: r for r in results}
    assert by["p0"].result == "send-error" and by["p0"].path_at_timeout == ""
    assert by["p1"].result == "timeout" and by["p1"].path_at_timeout == "path=absent"


def test_late_answer_never_mixes_unknown_and_found_in_one_fire():
    """An ask that answers AFTER the join is still UNKNOWN for every later
    row of that fire — one table, one answer."""
    import threading as _th
    from lab.lxmf_tracer import _PathTableOnce, describe_path
    go = _th.Event()

    class _Slow(_PathRet):
        def get_path_table(self, max_hops=None):
            self.calls += 1
            go.wait(2)
            return [{"hash": _DEST, "via": _DEST, "hops": 1, "interface": "X",
                     "timestamp": 1.0, "expires": 9e9}]
    once = _PathTableOnce(_Slow(), join_s=0.05)
    first = describe_path(once, _DEST, now=10.0)
    go.set()
    once._thread.join(2)
    second = describe_path(once, _DEST, now=10.0)
    assert first.startswith("path=UNKNOWN") and second == first


def test_base_exception_in_the_ask_is_unknown_with_its_own_reason():
    from lab.lxmf_tracer import _PathTableOnce, describe_path
    s = describe_path(_PathTableOnce(_PathRet(exc=SystemExit(3)), join_s=1.0), _DEST, now=1.0)
    assert s == "path=UNKNOWN (SystemExit)"


# ------------- unit backstop vs the in-process bound (r1/r2 pre-existing, 11-30)

import os  # noqa: E402

_TEMPLATES = os.path.join(os.path.dirname(__file__), "..", "templates", "systemd")


def _unit_value(name, key):
    import re
    text = open(os.path.join(_TEMPLATES, name)).read()
    m = re.findall(r"^%s=(.+)$" % key, text, re.M)
    assert len(m) == 1, (name, key, m)
    return m[0].strip()


@pytest.fixture
def stock_init(monkeypatch):
    """Pin the env-overridable init constants (review r2 N2): the numbers
    below are hand-computed against THESE, never ambient env."""
    from lab import _lab_common
    from utils import rns_init
    monkeypatch.setattr(_lab_common, "RNS_INIT_TIMEOUT_S", 60.0)
    monkeypatch.setattr(rns_init, "DEFAULT_WAIT_FOR_RNSD_TIMEOUT_S", 30.0)


def test_unit_backstop_template_declares_one_value():
    """TimeoutStartSec, the Environment= line the fire reads, and the code
    constant are ONE value (hfm #5): editing one alone fails here."""
    from lab import lxmf_tracer as t
    svc = "meshforge-tracer-user.service"
    assert int(_unit_value(svc, "TimeoutStartSec")) == t.UNIT_TIMEOUT_START_S
    assert _unit_value(svc, "Environment") == "%s=%d" % (t.UNIT_TIMEOUT_ENV, t.UNIT_TIMEOUT_START_S)


def test_backstop_fits_inside_the_timer_cadence():
    from lab import lxmf_tracer as t
    assert _unit_value("meshforge-tracer-user.timer", "OnCalendar") == "*-*-* *:00/10:00"
    assert t.UNIT_TIMEOUT_START_S < 600


def test_bounds_are_pinned_by_hand(stock_init):
    """Review r1/r2 I2: absolute numbers, every term live. Defaults: 3 retries
    x (8 + 1.5) = 28.5 s/peer; + 30 ack + 20 buffer + 5 witness join."""
    from lab import lxmf_tracer as t
    assert t.INIT_ALLOWANCE_S == 20.2 + 10.7
    assert t.init_bound_s() == 30.9 + 30.0 + 60.0
    assert t.post_init_bound_s(1) == 83.5
    assert t.post_init_bound_s(9) == 311.5
    assert t.fire_bound_s(9) == 120.9 + 311.5 + 10.0
    # 9 peers = both tester boxes' lab_peers (11-30); the old 120 s could not hold it
    assert t.fire_bound_s(9) > 120
    # headroom at the fleet's size, so a backstop trimmed toward the bound fails
    assert t.UNIT_TIMEOUT_START_S - t.fire_bound_s(9) >= 60


def test_init_bound_follows_its_constants(monkeypatch):
    from lab import _lab_common, lxmf_tracer as t
    from utils import rns_init
    monkeypatch.setattr(_lab_common, "RNS_INIT_TIMEOUT_S", 7.0)
    monkeypatch.setattr(rns_init, "DEFAULT_WAIT_FOR_RNSD_TIMEOUT_S", 3.0)
    assert t.init_bound_s() == t.INIT_ALLOWANCE_S + 10.0


def test_post_init_bound_terms():
    from lab import lxmf_tracer as t
    kw = dict(path_timeout_s=3.0, path_retries=2, path_retry_backoff_s=2.0, ack_timeout_s=11.0)
    tail = 11.0 + 20.0 + 5.0
    # the base uses backoff: 2 x (3 + 2) = 10 per peer
    assert t.post_init_bound_s(4, **kw) == 4 * 10.0 + tail
    # the WORST of several overrides wins: 2 x (30 + 2) = 64
    assert t.post_init_bound_s(4, peer_timeout_overrides={"a": 6.0, "b": 30.0}, **kw) \
        == 4 * 64.0 + tail
    # an override SMALLER than the base never shrinks it
    assert t.post_init_bound_s(4, peer_timeout_overrides={"a": 1.0}, **kw) == 4 * 10.0 + tail
    # --path-retries 0 still makes one attempt (_resolve_path clamps): never a 0 budget
    assert t.post_init_bound_s(4, **dict(kw, path_retries=0)) == 4 * 5.0 + tail
    # ... on the override branch too (review r3 N1): 1 x (30 + 2) = 32
    assert t.post_init_bound_s(4, peer_timeout_overrides={"a": 30.0},
                               **dict(kw, path_retries=0)) == 4 * 32.0 + tail


def test_fire_bound_carries_every_argument(stock_init):
    """Review r3 I1: hand-computed, n != 9, every argument non-default -- a
    fire_bound_s that drops n_peers or any kwarg fails here."""
    from lab import lxmf_tracer as t
    got = t.fire_bound_s(3, path_timeout_s=3.0, path_retries=2, path_retry_backoff_s=2.0,
                         ack_timeout_s=11.0, peer_timeout_overrides={"a": 30.0})
    # init 30.9 + 30 + 60; post 3 x 2 x (30 + 2) + 11 + 20 + 5; tail 10
    assert got == 120.9 + (3 * 64.0 + 36.0) + 10.0


def test_run_trace_bounds_with_the_one_formula(monkeypatch, tmp_path):
    """bounded_block gets post_init_bound_s(...) for the SAME args -- every
    one non-default, so dropping any of them from the call is caught."""
    t, _lxmf, peers = _trace_harness(monkeypatch, tmp_path, _PathRet([]), n_peers=3)
    kw = dict(path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=2,
              path_retry_backoff_s=0.7, peer_timeout_overrides={"p1": 2.0})
    t.run_trace(peers, **kw)
    assert abs(t._test_bounds[-1] - t.post_init_bound_s(3, **kw)) < 1e-9


@pytest.mark.parametrize("delta,warned", [(0.0, False), (-0.05, True)])
def test_the_warning_threshold_uses_every_argument(monkeypatch, tmp_path, caplog, delta, warned,
                                                   stock_init):
    """The warning is computed from THIS fire's real arguments against the
    backstop the INSTALLED unit declares -- exactly at the bound says
    nothing, 0.05 s under it warns (the override alone moves this bound
    0.12 s, so dropping it is caught)."""
    import logging
    t, _lxmf, peers = _trace_harness(monkeypatch, tmp_path, _PathRet([]), n_peers=3)
    kw = dict(path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=2,
              path_retry_backoff_s=0.002, peer_timeout_overrides={"p1": 0.03})
    # HAND-computed (review r3 I1: never derived from fire_bound_s itself),
    # against the PINNED init constants (r4 I2: never ambient env):
    # init 30.9 + 30 + 60 = 120.9; 3 peers x 2 x (0.03 + 0.002) = 0.192
    # + 0.05 ack + 20 buffer + 5 witness join = 25.242; + 10 tail
    want = 156.142
    monkeypatch.setenv(t.UNIT_TIMEOUT_ENV, repr(want + delta))
    with caplog.at_level(logging.WARNING, logger="lab.tracer"):
        t.run_trace(peers, **kw)
    got = [r.getMessage() for r in caplog.records if "TimeoutStartSec" in r.getMessage()]
    assert bool(got) is warned
    # r4 I1: the call site passes THIS fire's peer count
    assert all("(3 peers)" in m for m in got)


class TestBackstopWarning:
    """Review r2 I3: the comparison is against what systemd will enforce."""

    def test_a_unit_that_declares_nothing_under_systemd_is_said(self):
        from lab import lxmf_tracer as t
        w = t.backstop_warning(442.4, 9, {"SYSTEMD_EXEC_PID": "4242"}, 4242)
        assert w and "predates 2026-11-30" in w and "install_lab_traffic.sh" in w

    def test_a_child_of_some_unit_is_not_accused(self):
        """Review r3 N3: a process a unit spawned (virtual_fleet, a shell in a
        user service) inherits the unit's env, but is not its main process."""
        from lab import lxmf_tracer as t
        assert t.backstop_warning(442.4, 9, {"SYSTEMD_EXEC_PID": "4242",
                                             "INVOCATION_ID": "abc"}, 9999) is None

    def test_run_trace_passes_its_own_pid(self, monkeypatch, tmp_path, caplog):
        import logging
        t, _l, peers = _trace_harness(monkeypatch, tmp_path, _PathRet([]), n_peers=1)
        monkeypatch.delenv(t.UNIT_TIMEOUT_ENV, raising=False)
        monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
        with caplog.at_level(logging.WARNING, logger="lab.tracer"):
            t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
        assert [r for r in caplog.records if "predates 2026-11-30" in r.getMessage()]

    def test_a_hand_run_outside_systemd_says_nothing(self):
        from lab import lxmf_tracer as t
        assert t.backstop_warning(442.4, 9, {}, 4242) is None

    def test_a_fitting_unit_says_nothing(self):
        from lab import lxmf_tracer as t
        assert t.backstop_warning(442.4, 9, {t.UNIT_TIMEOUT_ENV: "540", "SYSTEMD_EXEC_PID": "4242"}, 4242) is None

    def test_a_small_declared_backstop_is_named(self):
        from lab import lxmf_tracer as t
        w = t.backstop_warning(442.4, 13, {t.UNIT_TIMEOUT_ENV: "120"}, 1)
        assert w and "442 s (13 peers)" in w and "TimeoutStartSec 120 s" in w

    @pytest.mark.parametrize("raw", ["junk", "nan", "0", "-5", ""])
    def test_an_unreadable_declaration_is_never_fits(self, raw):
        from lab import lxmf_tracer as t
        w = t.backstop_warning(1.0, 1, {t.UNIT_TIMEOUT_ENV: raw}, 1)
        assert w and "unreadable" in w



# ------------- trust split: raw iface to the journal, Type#tag off-box (item 2, 11-30/12-01)
# rnsd's str(interface) carries addresses (RNS TCPInterface.py:456 and the
# other IP interfaces; I2PInterfacePeer names its peer). The journal (local,
# trust-gated /fleet/logs) keeps it raw; the state JSON and the un-gated
# /fleet/tracer-fires carry only the RNS TYPE + a per-box keyed tag.

_RAW_IFACES = [
    "TCPInterface[Client on moc hub/203.0.113.9:51234]",
    "TCPInterface[hub6/[2001:db8::5]:4242]",
    "TCPServerInterface[srv/0.0.0.0:4242]",
    "BackboneInterface[bb/198.51.100.1:4242]",
    "UDPInterface[udp/10.1.2.3:4242]",
    "AutoInterfacePeer[wlan0/fe80::1234:5678%wlan0]",
    "I2PInterfacePeer[i2p to ukeu3k5oabcdefghij.b32.i2p]",
    "WeaveInterfacePeer[aa:bb:cc:dd:ee:ff]",
    "RNodeInterface[wan_203.0.113.9]",
]
_KEY = b"k" * 32


@pytest.mark.parametrize("raw", _RAW_IFACES)
def test_public_iface_is_type_and_tag_only(raw):
    import re
    from utils.tracer_fires import public_iface
    out = public_iface(raw, _KEY)
    kind = raw[:raw.index("[")]
    assert re.fullmatch(re.escape(kind) + r"#[0-9a-f]{6}", out), out
    inner = raw[raw.index("[") + 1:-1]
    for piece in re.split(r"[/ :\[\]%]+", inner):
        if len(piece) >= 3:
            assert piece not in out, (piece, out)


def test_the_tag_tells_legs_apart_and_is_stable_per_key():
    from utils.tracer_fires import public_iface
    a = "TCPInterface[Client on hub/203.0.113.9:1]"
    b = "TCPInterface[Client on hub/203.0.113.10:1]"
    assert public_iface(a, _KEY) == public_iface(a, _KEY)
    assert public_iface(a, _KEY) != public_iface(b, _KEY)      # same name, other leg
    assert public_iface(a, _KEY) != public_iface(a, b"j" * 32)  # keyed: not a bare hash


@pytest.mark.parametrize("raw", ["203.0.113.9[sub0]", "parent.name[x]", "Shared Instance",
                                 "", "WDCL over /dev/ttyACM0", "Evil[x"])
def test_an_unknown_type_never_names_itself(raw):
    import re
    from utils.tracer_fires import public_iface
    out = public_iface(raw, _KEY)
    assert re.fullmatch(r"\?#[0-9a-f]{6}", out), out


@pytest.mark.parametrize("raw", [None, 7, b"TCPInterface[x/1.2.3.4:1]"])
def test_a_non_string_is_a_question_mark(raw):
    from utils.tracer_fires import public_iface
    assert public_iface(raw, _KEY) == "?"


def test_no_key_means_no_tag_never_an_unkeyed_hash():
    """An unkeyed hash of an IPv4 interface string is brute-forceable."""
    from utils.tracer_fires import public_iface
    assert public_iface("TCPInterface[x/203.0.113.9:1]", None) == "TCPInterface#?"


@pytest.mark.parametrize("frag,want", [
    ("hops=2 via=ab iface=AutoInterfacePeer[wlan0/fe80::1] learned_s_ago=4 expires_in_s=9",
     "hops=2 via=ab iface=AutoInterfacePeer#? learned_s_ago=4 expires_in_s=9"),
    ("hops=2 via=ab iface=TCPInterface#0a1b2c learned_s_ago=4 expires_in_s=9",
     "hops=2 via=ab iface=TCPInterface#0a1b2c learned_s_ago=4 expires_in_s=9"),
    ("hops=2 via=ab iface=TCPInterface[n learned_s_ago=1/203.0.113.9:1] learned_s_ago=4 expires_in_s=9",
     "hops=2 via=ab iface=TCPInterface#? learned_s_ago=4 expires_in_s=9"),
    ("hops=2 via=ab iface=TCPInterface[x/203.0.113.9:1]", "hops=2 via=ab iface=TCPInterface#?"),
    ("path=absent", "path=absent"),
    ("path=UNKNOWN (TimeoutError)", "path=UNKNOWN (TimeoutError)"),
    (None, None),
])
def test_the_reader_relabels_what_it_cannot_vouch_for(frag, want):
    """Records written before this change (one exists on the lab Pi, 11-30
    21:00) carry the raw string: the fires reader relabels at read time."""
    from utils.tracer_fires import relabel_fragment
    assert relabel_fragment(frag) == want


def test_a_non_string_fragment_is_dropped():
    from utils.tracer_fires import relabel_fragment
    assert relabel_fragment(["iface=TCPInterface[x/203.0.113.9:1]"]) is None


class TestIfaceKey:
    def _at(self, monkeypatch, tmp_path):
        from lab import lxmf_tracer as t
        p = tmp_path / "cfg" / "tracer_iface_key"
        monkeypatch.setattr(t, "_iface_key_path", lambda: p)
        return t, p

    def test_created_once_private_and_reused(self, monkeypatch, tmp_path):
        t, p = self._at(monkeypatch, tmp_path)
        k1 = t._iface_key()
        assert isinstance(k1, bytes) and len(k1) == 32
        assert (p.stat().st_mode & 0o777) == 0o600
        assert t._iface_key() == k1

    def test_a_wrong_length_key_is_refused_never_overwritten(self, monkeypatch, tmp_path, caplog):
        import logging
        t, p = self._at(monkeypatch, tmp_path)
        p.parent.mkdir()
        p.write_bytes(b"short")
        with caplog.at_level(logging.WARNING, logger="lab.tracer"):
            assert t._iface_key() is None
        assert p.read_bytes() == b"short"
        assert [r for r in caplog.records if "tracer_iface_key" in r.getMessage()]

    def test_an_unwritable_home_is_no_key_and_said(self, monkeypatch, tmp_path, caplog):
        import logging
        t, p = self._at(monkeypatch, tmp_path)
        p.parent.write_text("a FILE where the config dir should be")  # fails as root too
        with caplog.at_level(logging.WARNING, logger="lab.tracer"):
            assert t._iface_key() is None
        assert [r for r in caplog.records if "tracer_iface_key" in r.getMessage()]


def test_the_journal_gets_raw_and_the_state_gets_type_and_tag(monkeypatch, tmp_path, caplog):
    """End to end: the trusted journal line keeps the leg in full; the
    TraceResult that rides the state JSON and /fleet/tracer-fires does not."""
    import logging
    import re
    raw = "TCPInterface[Client on moc hub/203.0.113.9:51234]"
    ret = _PathRet([{"hash": _DEST, "via": b"\xaa" * 16, "hops": 2, "interface": raw,
                     "timestamp": time.time() - 4, "expires": time.time() + 600}])
    t, _lxmf, _ = _trace_harness(monkeypatch, tmp_path, ret, n_peers=1)
    monkeypatch.setattr(t, "_iface_key", lambda: _KEY)
    peers = [t.Peer(name="peer-a", hash_hex=_DEST.hex())]
    with caplog.at_level(logging.INFO, logger="lab.tracer"):
        results = t.run_trace(peers, path_timeout_s=0.01, ack_timeout_s=0.05, path_retries=1)
    lines = [r.getMessage() for r in caplog.records if "path-at-timeout" in r.getMessage()]
    assert len(lines) == 1 and ("iface=%s " % raw) in lines[0]
    stored = results[0].path_at_timeout
    assert re.search(r"iface=TCPInterface#[0-9a-f]{6} learned_s_ago=", stored), stored
    assert "203.0.113.9" not in stored and "moc hub" not in stored
    assert "hops=2" in stored and "via=aaaaaaaa" in stored
    from utils.tracer_fires import relabel_fragment
    assert relabel_fragment(stored) == stored   # the reader vouches for its own form



# ------------- trust split r1 folds (12-01)

def _all_types():
    from utils.tracer_fires import RNS_IFACE_TYPES
    return sorted(RNS_IFACE_TYPES)


@pytest.mark.parametrize("kind", _all_types())
def test_every_allowlisted_type_round_trips_writer_to_reader(kind):
    """Review r1 I1: the reader vouches for EVERY type the writer can emit
    (I2PInterface, I2PInterfacePeer, AX25KISSInterface carry digits)."""
    from lab.lxmf_tracer import describe_path
    from utils.tracer_fires import public_iface, relabel_fragment
    ret = _PathRet([{"hash": _DEST, "via": b"\xaa" * 16, "hops": 2,
                     "interface": "%s[leg/203.0.113.9:1]" % kind,
                     "timestamp": 1000.0, "expires": 2000.0}])
    stored = describe_path(ret, _DEST, now=1500.0, iface_render=lambda v: public_iface(v, _KEY))
    assert relabel_fragment(stored) == stored
    assert ("iface=%s#" % kind) in stored and "#?" not in stored


@pytest.mark.parametrize("frag,want", [
    # N1: a tag after a NON-RNS name is not vouched for
    ("hops=2 via=ab iface=Kitchen Tablet At Elm Street#abcdef learned_s_ago=1 expires_in_s=2",
     "hops=2 via=ab iface=?#? learned_s_ago=1 expires_in_s=2"),
    ("hops=2 via=ab iface=My Home Name#? learned_s_ago=1 expires_in_s=2",
     "hops=2 via=ab iface=?#? learned_s_ago=1 expires_in_s=2"),
    # N2: every field is rebuilt from its known shape, never passed
    ("hops=10.0.0.1 via=ab iface=TCPInterface#abcdef learned_s_ago=1 expires_in_s=2",
     "hops=? via=ab iface=TCPInterface#abcdef learned_s_ago=1 expires_in_s=2"),
    ("hops=1 iface=x learned_s_ago=1 learned_s_ago=10.0.0.1 secret",
     "hops=? via=? iface=?#? learned_s_ago=? expires_in_s=?"),
    ("hops=2 via=ab iface=TCPInterface#abcdef learned_s_ago=clock? expires_in_s=expired:5s_ago",
     "hops=2 via=ab iface=TCPInterface#abcdef learned_s_ago=clock? expires_in_s=expired:5s_ago"),
    ("iface=10.0.0.1 learned_s_ago=1", None),
    ("hops=1\tiface=10.0.0.1", None),
    ("10.0.0.1", None),
    ("path=UNKNOWN (answer dict)", "path=UNKNOWN (answer dict)"),
    ("path=UNKNOWN (203.0.113.9)", None),
    # N3: a trailing newline is not "already public"
    ("hops=1 via=ab iface=TCPInterface#abcdef\n", "hops=1 via=ab iface=?#?"),
])
def test_the_reader_rebuilds_from_known_fields(frag, want):
    from utils.tracer_fires import relabel_fragment
    assert relabel_fragment(frag) == want


class TestIfaceKeyR1:
    def _at(self, monkeypatch, tmp_path):
        from lab import lxmf_tracer as t
        p = tmp_path / "cfg" / "tracer_iface_key"
        monkeypatch.setattr(t, "_iface_key_path", lambda: p)
        return t, p

    def test_creation_leaves_no_temp_and_a_full_key(self, monkeypatch, tmp_path):
        t, p = self._at(monkeypatch, tmp_path)
        assert len(t._iface_key()) == 32
        assert sorted(x.name for x in p.parent.iterdir()) == ["tracer_iface_key"]

    def test_a_racing_writer_wins_and_its_key_is_read(self, monkeypatch, tmp_path):
        """N4: another fire links first -- this one reads THEIR key, whole."""
        t, p = self._at(monkeypatch, tmp_path)
        theirs = b"t" * 32
        real_link = os.link

        def _lose(src, dst):
            p.write_bytes(theirs)
            return real_link(src, dst)
        monkeypatch.setattr(os, "link", _lose)
        assert t._iface_key() == theirs
        assert sorted(x.name for x in p.parent.iterdir()) == ["tracer_iface_key"]

    def test_a_zero_byte_key_is_refused_and_said(self, monkeypatch, tmp_path, caplog):
        import logging
        t, p = self._at(monkeypatch, tmp_path)
        p.parent.mkdir()
        p.write_bytes(b"")
        with caplog.at_level(logging.WARNING, logger="lab.tracer"):
            assert t._iface_key() is None
        assert p.read_bytes() == b""

    def test_a_dangling_symlink_is_not_followed_into_creation(self, monkeypatch, tmp_path):
        t, p = self._at(monkeypatch, tmp_path)
        p.parent.mkdir()
        target = tmp_path / "elsewhere"
        p.symlink_to(target)
        assert t._iface_key() is None and not target.exists()

    def test_an_open_mode_is_said(self, monkeypatch, tmp_path, caplog):
        """N5"""
        import logging
        t, p = self._at(monkeypatch, tmp_path)
        p.parent.mkdir()
        p.write_bytes(b"k" * 32)
        p.chmod(0o644)
        with caplog.at_level(logging.WARNING, logger="lab.tracer"):
            assert t._iface_key() == b"k" * 32
        assert [r for r in caplog.records if "mode 644" in r.getMessage()]


def test_the_suite_never_resolves_the_real_key():
    """N6: the conftest gate is load-bearing -- if it goes, this fails before
    any test can write the operator's real key."""
    from lab import lxmf_tracer as t
    from utils.paths import get_real_user_home
    real = get_real_user_home() / ".config" / "meshforge" / "tracer_iface_key"
    assert t._iface_key_path() != real
