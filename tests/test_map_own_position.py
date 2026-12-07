"""MAP-H — the map SAYS when its own radio reports no position.

12-02: the center box's radio had no position; the map drew no self marker (right)
and said nothing (the gap). Learning why took four hand-run reads. The map's
own TCP drain already sees this radio's own nodedb row; this pins that it
turns that reading into a tri-state the page and /api/status can show.

Contract (honest_failure_modes #1/#2/#6):
- judged ONLY when the own id comes from THIS connection's handshake
  (``myInfo.my_node_num``) AND the interface is this box's local radio;
  anything else is no observation, never "positioned";
- a missed cycle HOLDS the last reading (bounded, monotonic), never clears it;
- never observed → ``unobserved`` (unknown is not "no position").
"""
import os
import re
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from utils import map_own_position as mop  # noqa: E402
from utils.map_data_collector import MapDataCollector  # noqa: E402

HTML_PATH = os.path.join(os.path.dirname(__file__), "..", "web", "node_map.html")
with open(HTML_PATH, encoding="utf-8") as _f:
    HTML = _f.read()

OWN = 0x0A0B0C0D
OWN_ID = "!0a0b0c0d"


# ---- pure classification -------------------------------------------------

class TestOwnRowByNum:
    """Fable r2 F1: the nodes-dict KEY is user.id (sender-supplied on a
    NODEINFO); only the row's own ``num`` identifies this radio's row."""

    def _i(self, nodes, by_num=None):
        i = MagicMock()
        i.nodes = nodes
        i.nodesByNum = by_num if by_num is not None else MagicMock()
        return i

    def test_found_by_num_under_any_key(self):
        row = {"num": OWN}
        assert mop.own_row_by_num(self._i({"!elsewhere": row}), OWN) is row

    def test_foreign_row_under_own_key_is_not_ours(self):
        assert mop.own_row_by_num(self._i({OWN_ID: {"num": 0x99999999}}), OWN) is None

    def test_nodes_by_num_preferred_when_it_agrees(self):
        row = {"num": OWN}
        assert mop.own_row_by_num(self._i({}, {OWN: row}), OWN) is row

    def test_nodes_by_num_row_with_wrong_num_rejected(self):
        assert mop.own_row_by_num(self._i({}, {OWN: {"num": 7}}), OWN) is None


# ---- witness: hold, bound, monotonic --------------------------------------

class TestWitness:
    def test_never_observed_is_unobserved_not_positioned(self):
        w = mop.OwnPositionWitness()
        snap = w.snapshot(now=100.0)
        assert snap["state"] == "unobserved"
        assert snap["own_id"] is None

    def test_observation_reported_with_age(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        snap = w.snapshot(now=160.0)
        assert snap["state"] == "no_position"
        assert snap["own_id"] == OWN_ID
        assert snap["observed_age_s"] == pytest.approx(60.0)
        assert snap["held"] is False

    def test_missed_cycle_holds_last_reading(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        w.missed("lock_contended", now=130.0)
        snap = w.snapshot(now=140.0)
        assert snap["state"] == "no_position"  # held, NOT cleared
        assert snap["held"] is True
        assert snap["last_miss_reason"] == "lock_contended"

    def test_fresh_observation_clears_held_flag(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        w.missed("collect_timeout", now=130.0)
        w.observe(OWN_ID, "positioned", now=160.0)
        snap = w.snapshot(now=161.0)
        assert snap["state"] == "positioned"
        assert snap["held"] is False

    def test_hold_is_bounded(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        snap = w.snapshot(now=100.0 + mop.HOLD_S + 1)
        assert snap["state"] == "unobserved"
        assert snap["last_state"] == "no_position"

    def test_backward_clock_never_makes_negative_age(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        snap = w.snapshot(now=50.0)
        assert snap["observed_age_s"] == 0.0
        assert snap["state"] == "no_position"

    def test_miss_records_when(self):
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        w.missed("unreachable", now=130.0)
        assert w.snapshot(now=140.0)["last_miss_age_s"] == pytest.approx(10.0)

    def test_old_reading_reads_held_without_any_miss(self):
        # review F1 backstop: a caller path that never reports a miss
        w = mop.OwnPositionWitness()
        w.observe(OWN_ID, "no_position", now=100.0)
        assert w.snapshot(now=100.0 + mop.FRESH_S + 1)["held"] is True
        assert w.snapshot(now=100.0 + mop.FRESH_S - 1)["held"] is False

    def test_unknown_state_rejected(self):
        w = mop.OwnPositionWitness()
        with pytest.raises(ValueError):
            w.observe(OWN_ID, "fine", now=1.0)


# ---- the real drain → collector getter -------------------------------------

@pytest.fixture
def collector(tmp_path):
    return MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path,
                            enable_history=False)


def _iface(nodes, *, num=OWN, host="localhost", port=4403, dev=None):
    iface = MagicMock()
    iface.nodes = nodes
    iface.myInfo.my_node_num = num
    iface.hostname = host
    iface.portNumber = port
    iface.devPath = dev
    return iface


def _pos(num):
    return {"num": num, "position": {"latitude": 19.7, "longitude": -155.0},
            "user": {"id": "!%08x" % num, "longName": "N"},
            "lastHeard": int(time.time())}


def _nopos(num):
    return {"num": num, "user": {"id": "!%08x" % num, "longName": "N"},
            "lastHeard": int(time.time())}


def _run(collector, iface, *, lock=True):
    manager = MagicMock()
    manager.acquire_lock.return_value = lock
    manager._create_interface.return_value = iface
    with patch("utils._map_collector_meshtastic.safe_close_interface"), \
            patch("utils.own_radio.note_own_node"), \
            patch("utils.own_channel_keys.note_channels"):
        return collector._collect_interface_bounded(manager, "meshtasticd", 5.0)


class TestDrainFeedsWitness:
    def test_own_row_without_position_reported(self, collector):
        _run(collector, _iface({OWN_ID: _nopos(OWN), "!b": _pos(0xB)}))
        snap = collector.get_own_position()
        assert snap["state"] == "no_position"
        assert snap["own_id"] == OWN_ID

    def test_own_row_with_position_reported(self, collector):
        _run(collector, _iface({OWN_ID: _pos(OWN)}))
        assert collector.get_own_position()["state"] == "positioned"

    def test_remote_host_is_not_this_radio(self, collector):
        _run(collector, _iface({OWN_ID: _nopos(OWN)}, host="10.0.0.9"))
        assert collector.get_own_position()["state"] == "unobserved"

    def test_serial_interface_is_not_judged(self, collector):
        _run(collector, _iface({OWN_ID: _nopos(OWN)}, dev="/dev/ttyUSB0"))
        assert collector.get_own_position()["state"] == "unobserved"

    def test_no_handshake_id_is_not_judged(self, collector):
        # localNode fallback tags the map row, but never judges this radio
        iface = _iface({OWN_ID: _nopos(OWN)}, num=None)
        iface.localNode.nodeNum = OWN
        _run(collector, iface)
        assert collector.get_own_position()["state"] == "unobserved"

    def test_spoofed_row_under_own_key_never_reads_positioned(self, collector):
        # Fable r2 F1 / probe P1: a foreign NODEINFO replaced nodes["!own"]
        foreign = _pos(0x99999999)
        _run(collector, _iface({OWN_ID: foreign}))
        assert collector.get_own_position()["state"] == "own_row_absent"

    def test_own_row_under_another_key_is_still_judged(self, collector):
        # probe P1b: own num keyed elsewhere (e.g. an uppercase/odd user.id)
        _run(collector, _iface({"!0A0B0C0D": _nopos(OWN)}))
        assert collector.get_own_position()["state"] == "no_position"

    def test_zero_zero_position_is_no_position(self, collector):
        row = _pos(OWN)
        row["position"] = {"latitude": 0.0, "longitude": 0.0}
        _run(collector, _iface({OWN_ID: row}))
        assert collector.get_own_position()["state"] == "no_position"

    def test_raising_collect_marks_held(self, collector):
        # Fable r2 F2
        mop.witness_for(collector).observe(OWN_ID, "no_position")
        with patch.object(collector, "_collect_via_http", side_effect=RuntimeError("x")):
            with pytest.raises(RuntimeError):
                collector._collect_meshtasticd()
        snap = collector.get_own_position()
        assert snap["held"] is True
        assert snap["last_miss_reason"].startswith("collect_error")

    def test_deadline_skip_marks_held(self, collector):
        # Fable r2 F3 (skip branch)
        mop.witness_for(collector).observe(OWN_ID, "no_position")
        collector._deadline_skip("meshtasticd", "previous fetch still running")
        assert collector.get_own_position()["last_miss_reason"] == "collect_deadline"

    def test_deadline_skip_of_other_source_leaves_witness(self, collector):
        mop.witness_for(collector).observe(OWN_ID, "no_position")
        collector._deadline_skip("mqtt", "x")
        assert collector.get_own_position()["held"] is False

    def test_deadline_abandon_marks_held(self, collector):
        # Fable r2 F3 (abandon branch)
        import threading
        mop.witness_for(collector).observe(OWN_ID, "no_position")
        release = threading.Event()
        collector._collect_deadline_at = time.monotonic() - 1.0
        with patch.object(collector, "SOURCE_FLOOR_SECONDS", 0.05):
            collector._bounded_source("meshtasticd", lambda: release.wait(5) and [])
        release.set()
        assert collector.get_own_position()["last_miss_reason"] == "collect_deadline"

    def test_one_witness_per_collector(self, collector):
        # Fable r2 F5: lazy creation is race-free (instance-dict setdefault)
        assert mop.witness_for(collector) is mop.witness_for(collector)

    def test_serial_reason_names_it_permanent(self, collector):
        _run(collector, _iface({OWN_ID: _nopos(OWN)}, dev="/dev/ttyUSB0"))
        assert collector.get_own_position()["last_miss_reason"].startswith(
            "not_local_tcp_radio")

    @pytest.mark.parametrize("branch,reason", [
        ("gateway", "deferred_to_gateway"),
        ("unreachable", "unreachable"),
        ("http", "via_http"),
    ])
    def test_early_return_branches_mark_held(self, collector, branch, reason):
        # review F1: these cycles returned before the drain and left an old
        # reading looking fresh
        mop.witness_for(collector).observe(OWN_ID, "no_position")
        mgr = MagicMock()
        mgr.is_available.return_value = branch != "unreachable"
        with patch.object(collector, "_collect_via_http",
                          return_value=([{"properties": {"id": "!h"}}]
                                        if branch == "http" else [])), \
                patch.object(collector, "_gateway_owns_phoneapi",
                             return_value=branch == "gateway"), \
                patch("utils._map_collector_meshtastic.get_connection_manager",
                      return_value=mgr):
            collector._collect_meshtasticd()
        snap = collector.get_own_position()
        assert snap["state"] == "no_position"
        assert snap["held"] is True
        assert snap["last_miss_reason"].startswith(reason)

    def test_lock_contended_cycle_holds_prior(self, collector):
        _run(collector, _iface({OWN_ID: _nopos(OWN)}))
        _run(collector, _iface({}), lock=False)
        snap = collector.get_own_position()
        assert snap["state"] == "no_position"
        assert snap["held"] is True
        assert snap["last_miss_reason"] == "lock_contended"


# ---- /api/status carries it ------------------------------------------------

class TestStatusBlock:
    def test_block_builder_passes_snapshot(self):
        coll = MagicMock()
        coll.get_own_position.return_value = {"state": "no_position"}
        assert mop.status_block(coll)["state"] == "no_position"

    def test_block_builder_error_is_unobservable(self):
        coll = MagicMock()
        coll.get_own_position.side_effect = RuntimeError("boom")
        assert mop.status_block(coll) == {"state": "unobservable",
                                          "error": "RuntimeError"}

    def test_no_collector_is_unobservable(self):
        assert mop.status_block(None)["state"] == "unobservable"

    def test_status_endpoint_wires_the_block(self):
        src = open(os.path.join(os.path.dirname(__file__), "..", "src", "utils",
                                "_map_status_endpoints.py"), encoding="utf-8").read()
        assert re.search(r'status\["own_radio_position"\]\s*=\s*own_position_status_block\(',
                         src)


# ---- the page says it (static; no JS runtime in the suite) -----------------

class TestPage:
    def _fn(self):
        m = re.search(r"function renderOwnPosition\(.*?\n    }\n", HTML, re.S)
        assert m, "renderOwnPosition missing"
        return m.group(0)

    def test_page_reads_the_status_field(self):
        assert "renderOwnPosition(data.own_radio_position)" in HTML

    def test_says_no_position_with_the_fix(self):
        fn = self._fn()
        assert "'no_position'" in fn
        assert "fixed position" in fn and "GPS" in fn

    def test_silent_for_positioned_and_unobserved(self):
        # only no_position draws the line; every other state removes it
        fn = self._fn()
        assert re.search(r"state\s*!==\s*'no_position'", fn)

    def test_held_reading_says_its_age(self):
        assert "held" in self._fn()

    def test_rendered_before_other_renderers(self):
        # review nit: a throwing renderSourcesList must not freeze the note
        i = HTML.index("renderOwnPosition(data.own_radio_position)")
        assert i < HTML.index("renderSourcesList(diagnostics, data);")

    def test_failed_status_fetch_marks_note_outdated(self):
        m = re.search(r"async function refreshSourceHealth\(\).*?\n    }\n", HTML, re.S)
        assert m and m.group(0).count("markOwnPositionOutdated()") == 2


class TestDashboardLine:
    SRC = open(os.path.join(os.path.dirname(__file__), "..", "src", "launcher_tui",
                            "handlers", "dashboard.py"), encoding="utf-8").read()

    def test_goes_through_the_unobservable_builder(self):
        assert "status_block(collector)" in self.SRC
        assert "collector.get_own_position()" not in self.SRC

    def test_own_row_absent_has_its_own_words(self):
        assert '"own_row_absent"' in self.SRC
