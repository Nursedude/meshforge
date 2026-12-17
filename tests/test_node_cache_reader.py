"""load_node_cache — the ONE reader seam for the gateway node cache.

REL-1 SD budget (12-16): the gateway will rewrite only recently-changed
nodes to a small hot sibling every 300 s and the full file every 1800 s.
Every reader goes through this seam, which overlays hot on full, so no
reader sees last_seen staler than today. Slice 1: the seam exists and the
readers use it; with no hot file the result is byte-for-byte today's data.
"""
import json
import os

from utils.node_cache_reader import load_node_cache


def _write(path, data):
    """Write a cache doc. A ``*.hot.json`` dict without ``base`` gets the
    GENERATION MARKER the real writer always stamps (slice 3): ``base`` = the
    full sibling's ``saved_at``, read from disk now — so write the full file
    first. Tests about a missing/mismatched base write raw text instead."""
    if (path.name.endswith(".hot.json") and isinstance(data, dict)
            and "base" not in data):
        full = path.with_name(path.name.replace(".hot.json", ".json"))
        try:
            saved = json.loads(full.read_text(encoding="utf-8")).get("saved_at")
        except (OSError, ValueError, AttributeError):
            saved = None
        if saved is not None:
            data = dict(data, base=saved)
    path.write_text(json.dumps(data), encoding="utf-8")


def _node(nid, last_seen, **kw):
    d = {"id": nid, "network": "rns", "name": nid, "last_seen": last_seen}
    d.update(kw)
    return d


def test_no_cache_file_is_absent(tmp_path):
    r = load_node_cache(tmp_path / "node_cache.json")
    assert r.state == "absent"
    assert r.data is None


def test_full_file_alone_reads_exactly_as_today(tmp_path):
    full = {"version": 1, "saved_at": "2026-12-16T23:00:00",
            "nodes": [_node("rns_a", "2026-12-16T22:59:00"),
                      _node("rns_b", "2026-12-10T08:00:00")]}
    p = tmp_path / "node_cache.json"
    _write(p, full)
    r = load_node_cache(p)
    assert r.state == "ok"
    assert r.data == full
    assert r.hot_error is None


def test_hot_sibling_overlays_full_by_id(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"version": 1, "saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="old"),
                         _node("rns_b", "2026-12-10T08:00:00")]})
    _write(tmp_path / "node_cache.hot.json",
           {"version": 1, "saved_at": "2026-12-16T22:55:00",
            "nodes": [_node("rns_a", "2026-12-16T22:54:00", name="new"),
                      _node("rns_c", "2026-12-16T22:50:00")]})
    r = load_node_cache(p)
    assert r.state == "ok"
    by_id = {n["id"]: n for n in r.data["nodes"]}
    assert set(by_id) == {"rns_a", "rns_b", "rns_c"}
    assert by_id["rns_a"]["name"] == "new"
    assert by_id["rns_a"]["last_seen"] == "2026-12-16T22:54:00"
    assert by_id["rns_b"]["last_seen"] == "2026-12-10T08:00:00"
    # A freshness judge (the LXMF probe) reads saved_at: it is the HOT save.
    assert r.data["saved_at"] == "2026-12-16T22:55:00"


def test_web_twin_overlays_its_own_hot_sibling(tmp_path):
    p = tmp_path / "rns_nodes.json"
    _write(p, {"saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00")]})
    _write(tmp_path / "rns_nodes.hot.json",
           {"saved_at": "2026-12-16T22:55:00",
            "nodes": [_node("rns_a", "2026-12-16T22:54:00")]})
    r = load_node_cache(p)
    assert r.data["nodes"][0]["last_seen"] == "2026-12-16T22:54:00"


def test_same_generation_hot_wins_even_with_an_older_or_garbled_stamp(tmp_path):
    """Slice-3 Fable r1 #6: within ONE generation the hot entry IS the
    gateway's later state by construction (written after that full save
    from the same memory). A stamp comparison could only reject good data —
    a backward wall-clock step (RTC-less Pis, honest_failure_modes #6) made
    the full entry 'newer' and hid the live one for up to 30 min."""
    p = tmp_path / "node_cache.json"
    _write(p, {"saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:20:00", name="full"),
                         _node("rns_b", "2026-12-16T22:20:00", name="full")]})
    _write(tmp_path / "node_cache.hot.json",
           {"saved_at": "2026-12-16T22:35:00",
            "nodes": [_node("rns_a", "2026-12-16T22:10:00", name="older"),
                      _node("rns_b", "not-a-time", name="garbled")]})
    by_id = {n["id"]: n for n in load_node_cache(p).data["nodes"]}
    assert by_id["rns_a"]["name"] == "older"
    assert by_id["rns_b"]["name"] == "garbled"


def test_unreadable_full_file_is_unreadable_never_empty(tmp_path):
    p = tmp_path / "node_cache.json"
    p.write_text('{"nodes": [', encoding="utf-8")   # torn write
    r = load_node_cache(p)
    assert r.state == "unreadable"
    assert r.data is None


def test_unreadable_hot_is_degraded_with_the_full_data(tmp_path):
    """Operator ruling 12-16: the full file is real data, so return it — but
    never as ``ok``: it may be a full-save interval stale, and a verdict
    reader (the LXMF propagation probe) must HOLD on it."""
    full = {"saved_at": "2026-12-16T22:30:00",
            "nodes": [_node("rns_a", "2026-12-16T22:20:00")]}
    p = tmp_path / "node_cache.json"
    _write(p, full)
    (tmp_path / "node_cache.hot.json").write_text("{torn", encoding="utf-8")
    r = load_node_cache(p)
    assert r.state == "degraded"
    assert r.data == full
    assert r.hot_error


# ── Seam 3: consumers whose VERDICT depends on freshness ──────────────────

def _home_with_cache(tmp_path, full, hot=None):
    d = tmp_path / ".config" / "meshforge"
    d.mkdir(parents=True)
    _write(d / "rns_nodes.json", full)
    if hot is not None:
        _write(d / "rns_nodes.hot.json", hot)
    return str(tmp_path)


def _epoch_of(iso):
    import datetime as dt
    return dt.datetime.fromisoformat(iso).timestamp()


def test_lxmf_propagation_probe_sees_the_hot_hear(tmp_path):
    """The full snapshot says the propagation node was heard 6 h 20 m ago
    (past the 6 h dark line); the hot sibling holds its hear 10 min ago.
    Reading the full file alone would call a live node dark."""
    from utils.watchdog_probes_gateway_lxmf import _read_propagation_liveness
    now = _epoch_of("2026-12-17T06:00:00")
    pn = dict(_node("rns_" + "ab" * 8, "2026-12-16T23:40:00"),
              rns_hash="ab" * 16, service_type="LXMF_PROPAGATION")
    pn_hot = dict(pn, last_seen="2026-12-17T05:50:00")
    home = _home_with_cache(
        tmp_path,
        {"saved_at": "2026-12-17T05:31:00", "nodes": [pn]},
        {"saved_at": "2026-12-17T05:56:00", "nodes": [pn_hot]})
    ages, _freshest, state = _read_propagation_liveness(home, now)
    assert state == "ok"
    assert ages["ab" * 16] == 600.0


def test_lxmf_propagation_probe_holds_on_degraded_cache(tmp_path):
    from utils.watchdog_probes_gateway_lxmf import _read_propagation_liveness
    now = _epoch_of("2026-12-17T06:00:00")
    pn = dict(_node("rns_" + "ab" * 8, "2026-12-17T05:00:00"),
              rns_hash="ab" * 16, service_type="LXMF_PROPAGATION")
    home = _home_with_cache(
        tmp_path, {"saved_at": "2026-12-17T05:31:00", "nodes": [pn]})
    (tmp_path / ".config/meshforge/rns_nodes.hot.json").write_text("{torn")
    _ages, _freshest, state = _read_propagation_liveness(home, now)
    assert state == "unreadable"     # indeterminate: HOLD, never judge


def test_gateway_restart_restores_hot_nodes(tmp_path):
    """A gateway restart between a hot save and the next full save must not
    lose the hot-only nodes or the hot updates (acceptance: restart loses no
    more than today)."""
    from unittest.mock import patch
    from gateway.node_tracker import UnifiedNodeTracker
    p = tmp_path / "node_cache.json"
    _write(p, {"version": 1, "saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="old")]})
    _write(tmp_path / "node_cache.hot.json",
           {"version": 1, "saved_at": "2026-12-16T22:55:00",
            "nodes": [_node("rns_a", "2026-12-16T22:54:00", name="new"),
                      _node("rns_c", "2026-12-16T22:50:00", name="only-hot")]})
    with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=p):
        t = UnifiedNodeTracker()
    assert t._nodes["rns_a"].name == "new"
    assert t._nodes["rns_c"].name == "only-hot"


def test_gateway_backs_up_a_corrupt_cache_but_never_an_unopenable_one(tmp_path):
    from unittest.mock import patch
    from gateway.node_tracker import UnifiedNodeTracker
    corrupt = tmp_path / "a" / "node_cache.json"
    corrupt.parent.mkdir()
    corrupt.write_text("not valid json {{{")
    with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=corrupt):
        UnifiedNodeTracker()
    assert (corrupt.parent / "node_cache.json.bak").exists()

    if os.geteuid() == 0:
        return                     # root reads mode-000 files; nothing to pin
    locked = tmp_path / "b" / "node_cache.json"
    locked.parent.mkdir()
    _write(locked, {"nodes": [_node("rns_a", "2026-12-16T22:00:00")]})
    locked.chmod(0)
    try:
        with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=locked):
            t = UnifiedNodeTracker()
        assert t._nodes == {}
        assert locked.exists()                       # not moved aside
        assert not (locked.parent / "node_cache.json.bak").exists()
    finally:
        locked.chmod(0o600)


def test_legacy_list_shaped_cache_reads_as_nodes(tmp_path):
    """The map collectors have always tolerated a bare-list cache; routing
    them through the seam must not drop it (slice 1 = no behavior change)."""
    p = tmp_path / "rns_nodes.json"
    nodes = [_node("rns_a", "2026-12-16T22:00:00")]
    _write(p, nodes)
    r = load_node_cache(p)
    assert r.state == "ok"
    assert r.data["nodes"] == nodes


# ── Fable r1 IMPORTANT: a parseable but wrong-SHAPED file must not raise ──

import pytest  # noqa: E402

_FULL = {"saved_at": "2026-12-16T22:30:00",
         "nodes": [_node("rns_a", "2026-12-16T22:20:00", name="full")]}


@pytest.mark.parametrize("hot", [
    {"nodes": 5},                       # nodes not a list
    {"nodes": {"rns_a": {}}},           # nodes a dict
    "just a string",                    # top level neither list nor object
])
def test_wrong_shaped_hot_is_degraded_never_raises(tmp_path, hot):
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    _write(tmp_path / "node_cache.hot.json", hot)
    r = load_node_cache(p)
    assert r.state == "degraded"
    assert r.data == _FULL
    assert r.hot_error


def test_bad_hot_entries_are_skipped_not_fatal(tmp_path):
    """Per-entry garbage (unhashable id, absurd stamp) is skipped; the rest of
    the hot file still overlays."""
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    _write(tmp_path / "node_cache.hot.json",
           {"saved_at": "2026-12-16T22:55:00",
            "nodes": [{"id": ["x"], "last_seen": 1},
                      _node("rns_a", 10 ** 400, name="overflow"),
                      _node("rns_c", "2026-12-16T22:50:00", name="good")]})
    r = load_node_cache(p)
    assert r.state == "ok"
    by_id = {n["id"]: n for n in r.data["nodes"]}
    # Same generation: hot wins without a stamp comparison (slice-3 Fable r1
    # #6); an absurd stamp merges WITHOUT raising — parse_epoch reads it None.
    assert by_id["rns_a"]["name"] == "overflow"
    assert by_id["rns_c"]["name"] == "good"
    assert len(r.data["nodes"]) == 2


def test_wrong_shaped_full_is_unreadable(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"nodes": 5})
    _write(tmp_path / "node_cache.hot.json", {"nodes": []})
    r = load_node_cache(p)
    assert r.state == "unreadable"
    assert r.data is None


def test_nan_full_stamp_is_displaced_by_a_real_hot_stamp(tmp_path):
    p = tmp_path / "node_cache.json"
    p.write_text('{"saved_at": "2026-12-16T22:30:00", "nodes": [{"id": "rns_a", "last_seen": NaN, "name": "full"}]}')
    _write(tmp_path / "node_cache.hot.json",
           {"nodes": [_node("rns_a", "2026-12-16T22:50:00", name="hot")]})
    assert load_node_cache(p).data["nodes"][0]["name"] == "hot"


def test_gateway_survives_a_wrong_shaped_hot_file(tmp_path):
    from unittest.mock import patch
    from gateway.node_tracker import UnifiedNodeTracker
    p = tmp_path / "node_cache.json"
    _write(p, {"version": 1, "saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache.hot.json", {"nodes": 5})
    with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=p):
        t = UnifiedNodeTracker()
    assert t._nodes["rns_a"].name == "full"


# ── Fable r2 IMPORTANT, same KIND as r1 → pin the CLASS: the seam is TOTAL ──

_HOSTILE = [
    "[" * 50000 + "]" * 50000,                  # RecursionError in json.load
    '{"nodes": [' + "[" * 50000 + "]" * 50000 + "]}",
    "{" + '"a":{' * 60000 + "}" * 60001,
    "\x00\xff\xfe binary",
    "1" * 5000,                                 # int too large for the parser
    '{"nodes": null}',
    '{"nodes": [{"id": "rns_a", "last_seen": 1e400}]}',
    "",
]


@pytest.mark.parametrize("bad", _HOSTILE, ids=range(len(_HOSTILE)))
def test_seam_never_raises_on_a_hostile_full_file(tmp_path, bad):
    p = tmp_path / "node_cache.json"
    p.write_text(bad, encoding="utf-8", errors="surrogateescape")
    r = load_node_cache(p)                      # must not raise, whatever the bytes
    assert r.state in ("ok", "unreadable")
    if r.state == "unreadable":
        assert r.data is None


@pytest.mark.parametrize("bad", _HOSTILE, ids=range(len(_HOSTILE)))
def test_seam_never_raises_on_a_hostile_hot_file(tmp_path, bad):
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    (tmp_path / "node_cache.hot.json").write_text(bad, encoding="utf-8",
                                                  errors="surrogateescape")
    r = load_node_cache(p)
    assert r.state in ("ok", "degraded")
    assert {n["id"] for n in r.data["nodes"]} >= {"rns_a"}


def test_gateway_survives_a_deeply_nested_cache(tmp_path):
    """Base logged and constructed with 0 nodes; r1-fold raised RecursionError."""
    from unittest.mock import patch
    from gateway.node_tracker import UnifiedNodeTracker
    p = tmp_path / "node_cache.json"
    p.write_text("[" * 50000 + "]" * 50000)
    with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=p):
        t = UnifiedNodeTracker()
    assert t._nodes == {}


def test_null_nodes_in_hot_is_degraded(tmp_path):
    """honest_failure_modes #3: null for a list is not 'no hot nodes'."""
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    _write(tmp_path / "node_cache.hot.json", {"nodes": None})
    assert load_node_cache(p).state == "degraded"


def test_partial_hot_entry_merges_onto_the_full_entry(tmp_path):
    """Fable r2: a hot entry without 'network' REPLACED the full dict and the
    gateway restore aborted (0 of 5 nodes). Hot fields overlay full fields."""
    p = tmp_path / "node_cache.json"
    _write(p, {"saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache.hot.json",
           {"nodes": [{"id": "rns_a", "last_seen": "2026-12-16T22:55:00"}]})
    n = load_node_cache(p).data["nodes"][0]
    assert n["network"] == "rns" and n["name"] == "full"
    assert n["last_seen"] == "2026-12-16T22:55:00"


def test_equal_stamps_go_to_hot(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache.hot.json",
           {"nodes": [_node("rns_a", "2026-12-16T22:00:00", name="hot")]})
    assert load_node_cache(p).data["nodes"][0]["name"] == "hot"


# ── Fable r3 IMPORTANT, same KIND a third time: a SECOND timestamp parser ──
# The probe kept two private _epoch copies that only caught ValueError; the
# seam's own parser rejects overflow/non-finite. ONE parser now (hfm #5).

_BIG = int("1" + "0" * 400)


@pytest.mark.parametrize("where", ["hot_only_entry", "full_saved_at"])
def test_lxmf_probe_never_raises_on_an_unparseable_stamp(tmp_path, where):
    from utils.watchdog_probes_gateway_lxmf import (
        _read_fresh_propagation_nodes, _read_propagation_liveness)
    now = _epoch_of("2026-12-17T06:00:00")
    pn = dict(_node("rns_" + "ab" * 8, "2026-12-17T05:50:00"),
              rns_hash="ab" * 16, service_type="LXMF_PROPAGATION")
    full = {"saved_at": "2026-12-17T05:55:00", "nodes": [pn]}
    hot = None
    if where == "hot_only_entry":
        hot = {"saved_at": "2026-12-17T05:56:00",
               "nodes": [dict(_node("rns_new", _BIG), service_type="LXMF_PROPAGATION")]}
    else:
        full["saved_at"] = _BIG
    home = _home_with_cache(tmp_path, full, hot)
    _read_fresh_propagation_nodes(home, now)        # must not raise
    _read_propagation_liveness(home, now)           # must not raise


def test_the_probe_has_no_private_timestamp_parser():
    import inspect
    import utils.watchdog_probes_gateway_lxmf as probe
    assert "def _epoch" not in inspect.getsource(probe)


def test_seam_is_total_for_a_non_path_argument():
    assert load_node_cache(None).state == "unreadable"


def test_seam_warns_once_per_distinct_failure(tmp_path, caplog):
    """An SD-budget slice must not flood the journal: the probe ticks every
    cycle, so a degraded file would WARN on every read."""
    import logging
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    (tmp_path / "node_cache.hot.json").write_text("{torn")
    with caplog.at_level(logging.WARNING, logger="utils.node_cache_reader"):
        for _ in range(5):
            assert load_node_cache(p).state == "degraded"
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


# ── Slice 3: the GENERATION MARKER (Fable r1 must-handle a + b) ──────────
# The hot file extends ONE full snapshot: it carries ``base`` = that full
# file's ``saved_at``. A hot whose base is not the full file on disk is
# from another generation — left behind by a rollback to a full-only tree
# (which would resurrect evicted nodes as ok), or half of a torn pair read
# across a full save. It is IGNORED (the full file is self-consistent and
# newer), never overlaid; ``hot_ignored`` says why.

def test_hot_from_another_generation_is_ignored(tmp_path):
    p = tmp_path / "node_cache.json"
    full = {"version": 1, "saved_at": "2026-12-17T05:00:00",
            "nodes": [_node("rns_a", "2026-12-17T04:59:00", name="full")]}
    _write(p, full)
    (tmp_path / "node_cache.hot.json").write_text(json.dumps(
        {"version": 1, "saved_at": "2026-12-17T04:55:00",
         "base": "2026-12-17T04:30:00",
         "nodes": [_node("rns_a", "2026-12-17T04:54:00", name="stale-hot"),
                   _node("rns_evicted", "2026-12-17T04:50:00")]}))
    r = load_node_cache(p)
    assert r.state == "ok"
    assert r.data == full
    assert r.hot_ignored and "2026-12-17T04:30:00" in r.hot_ignored


def test_hot_without_a_base_is_ignored(tmp_path):
    """No writer produces a base-less hot (honest_failure_modes #3)."""
    p = tmp_path / "node_cache.json"
    full = {"saved_at": "2026-12-17T05:00:00",
            "nodes": [_node("rns_a", "2026-12-17T04:59:00")]}
    _write(p, full)
    (tmp_path / "node_cache.hot.json").write_text(json.dumps(
        {"saved_at": "2026-12-17T05:04:00",
         "nodes": [_node("rns_b", "2026-12-17T05:03:00")]}))
    r = load_node_cache(p)
    assert r.state == "ok" and r.data == full and r.hot_ignored


def test_matching_generation_is_overlaid_and_not_flagged(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"saved_at": "2026-12-17T05:00:00",
               "nodes": [_node("rns_a", "2026-12-17T04:59:00")]})
    (tmp_path / "node_cache.hot.json").write_text(json.dumps(
        {"saved_at": "2026-12-17T05:04:00", "base": "2026-12-17T05:00:00",
         "nodes": [_node("rns_b", "2026-12-17T05:03:00")]}))
    r = load_node_cache(p)
    assert r.state == "ok" and r.hot_ignored is None
    assert {n["id"] for n in r.data["nodes"]} == {"rns_a", "rns_b"}


# ── Slice 3: freshness by mtime reads the NEWER of the pair (must-handle c) ──

def test_cache_mtime_is_the_newer_of_full_and_hot(tmp_path):
    from utils.node_cache_reader import node_cache_mtime
    p = tmp_path / "node_cache.json"
    assert node_cache_mtime(p) is None
    _write(p, _FULL)
    os.utime(p, (1000.0, 1000.0))
    assert node_cache_mtime(p) == 1000.0
    hot = tmp_path / "node_cache.hot.json"
    _write(hot, {"nodes": []})
    os.utime(hot, (2500.0, 2500.0))
    assert node_cache_mtime(p) == 2500.0
    os.utime(hot, (500.0, 500.0))             # an older hot never ages the full
    assert node_cache_mtime(p) == 1000.0


def test_cache_mtime_is_total(tmp_path):
    from utils.node_cache_reader import node_cache_mtime
    assert node_cache_mtime(None) is None


# ── Slice 3 must-handle (c): the TUI "saved N ago" reads the pair ──
# (The map collectors' mtime gates default to 24 h/48 h against a full
# file rewritten at least every 30 min — the split cannot trip them, so
# they are deliberately unchanged.)

def test_topology_source_age_reads_the_fresh_hot_sibling(tmp_path):
    import time as _t
    from unittest.mock import patch
    from launcher_tui.handlers.topology import TopologyHandler
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    _write(tmp_path / "node_cache.hot.json", {"nodes": []})
    now = _t.time()
    os.utime(p, (now - 54 * 86400, now - 54 * 86400))
    os.utime(tmp_path / "node_cache.hot.json", (now - 120, now - 120))
    with patch("gateway.node_tracker.UnifiedNodeTracker.get_cache_file",
               return_value=p):
        line = TopologyHandler._node_cache_source(TopologyHandler.__new__(TopologyHandler))
    assert "saved 2m ago" in line, line



# ── Slice-3 Fable r1 folds ──────────────────────────────────────────────

def test_hot_name_is_invisible_to_the_previous_reader():
    """Fable r1 #1 (IMPORTANT): the generation guard lives in the reader, so
    a ROLLBACK takes it away. The deployed slice-1 reader overlays
    ``<stem>_hot.json`` unconditionally; a hot file left by an unclean stop
    under that name resurrected evicted nodes as ok on every read. The hot
    sibling must be a name the previous reader never opens."""
    from pathlib import Path
    from utils.node_cache_reader import hot_sibling
    for name in ("node_cache.json", "rns_nodes.json"):
        p = Path("/x") / name
        assert hot_sibling(p).name != f"{p.stem}_hot{p.suffix}"
        assert hot_sibling(p).parent == p.parent


def test_hot_retired_between_check_and_open_is_no_hot_not_degraded(tmp_path, caplog):
    """Fable r1 #3: a full save unlinks hot every 1800 s; a reader caught
    between path_present(hot) and open(hot) read DEGRADED + WARNING."""
    import logging
    from unittest.mock import patch
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    with patch("utils.node_cache_reader.path_present", return_value=True), \
         caplog.at_level(logging.WARNING, logger="utils.node_cache_reader"):
        r = load_node_cache(p)
    assert r.state == "ok" and r.hot_error is None
    assert r.data == _FULL
    assert not [x for x in caplog.records if x.levelno >= logging.WARNING]



def test_null_base_never_matches_a_full_file_without_saved_at(tmp_path):
    """Slice-3 Fable r2 #3: dropping the str guard survived every test. The
    TUI creates a full file with no saved_at; a hot with base null must not
    'match' it (None == None is not a generation)."""
    p = tmp_path / "node_cache.json"
    p.write_text(json.dumps({"version": 1, "nodes": [_node("rns_a", "2026-12-17T04:00:00")]}))
    (tmp_path / "node_cache.hot.json").write_text(json.dumps(
        {"base": None, "nodes": [_node("rns_z", "2026-12-17T05:00:00")]}))
    r = load_node_cache(p)
    assert r.state == "ok" and r.hot_ignored
    assert {n["id"] for n in r.data["nodes"]} == {"rns_a"}
