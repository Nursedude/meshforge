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
    _write(tmp_path / "node_cache_hot.json",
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
    _write(tmp_path / "rns_nodes_hot.json",
           {"saved_at": "2026-12-16T22:55:00",
            "nodes": [_node("rns_a", "2026-12-16T22:54:00")]})
    r = load_node_cache(p)
    assert r.data["nodes"][0]["last_seen"] == "2026-12-16T22:54:00"


def test_older_or_garbled_hot_entry_does_not_win(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:20:00", name="full"),
                         _node("rns_b", "2026-12-16T22:20:00", name="full")]})
    _write(tmp_path / "node_cache_hot.json",
           {"saved_at": "2026-12-16T22:35:00",
            "nodes": [_node("rns_a", "2026-12-16T22:10:00", name="older"),
                      _node("rns_b", "not-a-time", name="garbled")]})
    by_id = {n["id"]: n for n in load_node_cache(p).data["nodes"]}
    assert by_id["rns_a"]["name"] == "full"
    assert by_id["rns_b"]["name"] == "full"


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
    (tmp_path / "node_cache_hot.json").write_text("{torn", encoding="utf-8")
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
        _write(d / "rns_nodes_hot.json", hot)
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
    (tmp_path / ".config/meshforge/rns_nodes_hot.json").write_text("{torn")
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
    _write(tmp_path / "node_cache_hot.json",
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
    _write(tmp_path / "node_cache_hot.json", hot)
    r = load_node_cache(p)
    assert r.state == "degraded"
    assert r.data == _FULL
    assert r.hot_error


def test_bad_hot_entries_are_skipped_not_fatal(tmp_path):
    """Per-entry garbage (unhashable id, absurd stamp) is skipped; the rest of
    the hot file still overlays."""
    p = tmp_path / "node_cache.json"
    _write(p, _FULL)
    _write(tmp_path / "node_cache_hot.json",
           {"saved_at": "2026-12-16T22:55:00",
            "nodes": [{"id": ["x"], "last_seen": 1},
                      _node("rns_a", 10 ** 400, name="overflow"),
                      _node("rns_c", "2026-12-16T22:50:00", name="good")]})
    r = load_node_cache(p)
    assert r.state == "ok"
    by_id = {n["id"]: n for n in r.data["nodes"]}
    assert by_id["rns_a"]["name"] == "full"      # overflow stamp never wins
    assert by_id["rns_c"]["name"] == "good"
    assert len(r.data["nodes"]) == 2


def test_wrong_shaped_full_is_unreadable(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"nodes": 5})
    _write(tmp_path / "node_cache_hot.json", {"nodes": []})
    r = load_node_cache(p)
    assert r.state == "unreadable"
    assert r.data is None


def test_nan_full_stamp_is_displaced_by_a_real_hot_stamp(tmp_path):
    p = tmp_path / "node_cache.json"
    p.write_text('{"nodes": [{"id": "rns_a", "last_seen": NaN, "name": "full"}]}')
    _write(tmp_path / "node_cache_hot.json",
           {"nodes": [_node("rns_a", "2026-12-16T22:50:00", name="hot")]})
    assert load_node_cache(p).data["nodes"][0]["name"] == "hot"


def test_gateway_survives_a_wrong_shaped_hot_file(tmp_path):
    from unittest.mock import patch
    from gateway.node_tracker import UnifiedNodeTracker
    p = tmp_path / "node_cache.json"
    _write(p, {"version": 1, "saved_at": "2026-12-16T22:30:00",
               "nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache_hot.json", {"nodes": 5})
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
    (tmp_path / "node_cache_hot.json").write_text(bad, encoding="utf-8",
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
    _write(tmp_path / "node_cache_hot.json", {"nodes": None})
    assert load_node_cache(p).state == "degraded"


def test_partial_hot_entry_merges_onto_the_full_entry(tmp_path):
    """Fable r2: a hot entry without 'network' REPLACED the full dict and the
    gateway restore aborted (0 of 5 nodes). Hot fields overlay full fields."""
    p = tmp_path / "node_cache.json"
    _write(p, {"nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache_hot.json",
           {"nodes": [{"id": "rns_a", "last_seen": "2026-12-16T22:55:00"}]})
    n = load_node_cache(p).data["nodes"][0]
    assert n["network"] == "rns" and n["name"] == "full"
    assert n["last_seen"] == "2026-12-16T22:55:00"


def test_equal_stamps_go_to_hot(tmp_path):
    p = tmp_path / "node_cache.json"
    _write(p, {"nodes": [_node("rns_a", "2026-12-16T22:00:00", name="full")]})
    _write(tmp_path / "node_cache_hot.json",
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
    (tmp_path / "node_cache_hot.json").write_text("{torn")
    with caplog.at_level(logging.WARNING, logger="utils.node_cache_reader"):
        for _ in range(5):
            assert load_node_cache(p).state == "degraded"
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
