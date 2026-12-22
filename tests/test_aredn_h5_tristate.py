"""MAP-H H5 — AREDN: a field the node did not send is UNKNOWN, never 0;
a read that failed is never "no neighbours"; the neighbour walk is bounded
and counts what it could not read (honest_failure_modes #1, #2, #9).

Measured 2026-12-01 on the lab hAP (AREDN api 2.0): ``link_info`` was EMPTY
(0 links), so the per-link field shape could not be captured live — these
tests pin the tri-state contract, not one firmware's field set.
"""

import json
import os
import sys
import threading
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))

from utils import _map_collector_aredn
from utils.aredn import AREDNClient, AREDNLink, AREDNNode, LinkType
from utils.map_data_collector import MapDataCollector


def _client_with_payload(payload):
    def fake_urlopen(req, timeout=None):
        resp = MagicMock()
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        resp.read.return_value = json.dumps(payload).encode()
        return resp
    return patch("utils.aredn.urllib.request.urlopen", side_effect=fake_urlopen)


# --------------------------------------------------------------------------
# Parser: missing / non-numeric link fields are None
# --------------------------------------------------------------------------

class TestLinkFieldsTriState:

    def test_missing_link_fields_are_unknown_not_zero(self):
        payload = {"node": "N1", "api_version": "2.0",
                   "link_info": {"10.1.1.1": {"hostname": "n2", "linkType": "RF"}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality is None
        assert link.neighbor_link_quality is None
        assert link.signal is None
        assert link.noise is None
        assert link.snr is None
        assert link.tx_rate is None

    def test_link_types_and_interface_current_firmware_sends(self):
        """sysinfo.ut 4.26.10.0: linkType = uc(tracker.type), `interface`."""
        payload = {"node": "N1", "link_info": {
            "10.1.1.1": {"hostname": "a", "linkType": "WIREGUARD", "interface": "wgc1"},
            "10.1.1.2": {"hostname": "b", "linkType": "XLINK"}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        assert [(li.link_type.value, li.interface) for li in node.links] == [("TUN", "wgc1"), ("XLINK", "")]

    def test_non_numeric_field_is_unknown(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "linkQuality": "n/a", "signal": None}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality is None
        assert link.signal is None

    def test_present_fields_parse_and_zero_snr_is_a_value(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "linkQuality": 0.92,
            "neighborLinkQuality": 0.0, "signal": -90, "noise": -90, "tx_rate": 13}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality == pytest.approx(0.92)
        assert link.neighbor_link_quality == 0.0   # a measured 0 stays 0
        assert link.snr == 0                       # 0 dB is a reading, not "none"
        assert link.tx_rate == 13

    def test_snr_unknown_when_only_one_side_known(self):
        assert AREDNLink(ip="x", hostname="", link_type=LinkType.RF, signal=-80).snr is None
        assert AREDNLink(ip="x", hostname="", link_type=LinkType.RF,
                         signal=-80, noise=-95).snr == 15


# --------------------------------------------------------------------------
# Client: a failed read is None (with a reason), an answered empty list is []
# --------------------------------------------------------------------------

class TestNeighborsReadFailureIsNotEmpty:

    def test_unreachable_node_neighbors_is_none_with_reason(self):
        with patch("utils.aredn.urllib.request.urlopen",
                   side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "timeout"

    def test_refused_is_unreachable_reason(self):
        with patch("utils.aredn.urllib.request.urlopen",
                   side_effect=urllib.error.URLError(ConnectionRefusedError("refused"))):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "unreachable"

    def test_answered_with_no_links_is_empty_list(self):
        with _client_with_payload({"node": "N1", "link_info": {}}):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() == []
        assert client.last_error is None

    def test_tui_says_could_not_read_not_no_neighbors(self, capsys):
        from handlers.aredn import AREDNHandler
        h = AREDNHandler()
        h.set_context(MagicMock())
        client = MagicMock()
        client.get_neighbors.return_value = None
        client.last_error = "timeout"
        with patch("handlers.aredn._HAS_AREDN", True), \
                patch("handlers.aredn.clear_screen"), \
                patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="10.0.0.1"), \
                patch("handlers.aredn.AREDNClient", return_value=client):
            h._aredn_neighbors()
        out = capsys.readouterr().out
        assert "No neighbors found" not in out
        assert "Could not read" in out and "timeout" in out


# --------------------------------------------------------------------------
# Collector: bounded concurrent walk with a witness
# --------------------------------------------------------------------------

@pytest.fixture
def collector(tmp_path):
    c = MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path, enable_history=False)
    c._settings.set("aredn_node_ips", ["192.0.2.65"])

    def _blocked_socket(*_a, **_k):
        raise OSError("network blocked in unit test")

    with patch("socket.socket", _blocked_socket):
        yield c


def _node(name, lat=21.3, lon=-157.8, links=()):
    n = AREDNNode(hostname=name)
    n.latitude, n.longitude = lat, lon
    n.links = list(links)
    return n


def _link(ip, **kw):
    return AREDNLink(ip=ip, hostname=ip, link_type=LinkType.RF, **kw)


def _patched_clients(local, neighbor_fn):
    """AREDNClient(ip) → local node for the gate host, neighbor_fn(ip) else."""
    def factory(ip, timeout=None):
        m = MagicMock()
        if ip == "192.0.2.65":
            m.get_node_info.return_value = local
        else:
            m.get_node_info.side_effect = lambda: neighbor_fn(ip)
        return m
    return patch("utils._map_collector_aredn.AREDNClient", side_effect=factory)


def _aredn_diag(c):
    return c.get_source_diagnostics()["aredn"]


class TestNeighborWalk:

    def test_walk_is_concurrent(self, collector):
        """Four neighbours must be in flight together: a barrier of 4 only
        opens if they are. A serial walk breaks the barrier → 0 neighbours."""
        ips = [f"10.9.0.{i}" for i in range(1, 5)]
        barrier = threading.Barrier(4, timeout=5)

        def neighbor(ip):
            barrier.wait()
            return _node(ip)

        local = _node("LOCAL", links=[_link(ip) for ip in ips])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, neighbor):
            feats = collector._collect_aredn()
        assert len(feats) == 5

    def test_walk_budget_bounds_a_hung_neighbor_and_says_so(self, collector):
        release = threading.Event()

        def neighbor(ip):
            if ip == "10.9.0.2":
                release.wait(10)
                return None
            return _node(ip)

        local = _node("LOCAL", links=[_link("10.9.0.1"), _link("10.9.0.2")])
        try:
            with patch.object(MapDataCollector, "_get_aredn_node_ip",
                              return_value=("192.0.2.65", "ok")), \
                    patch.object(_map_collector_aredn, "AREDN_NEIGHBOR_WALK_BUDGET", 0.5), \
                    _patched_clients(local, neighbor):
                t0 = time.monotonic()
                feats = collector._collect_aredn()
                elapsed = time.monotonic() - t0
        finally:
            release.set()
        assert elapsed < 3
        assert {f["properties"]["name"] for f in feats} == {"LOCAL", "10.9.0.1"}
        notes = _aredn_diag(collector)["notes"]
        assert "neighbors 1/2 read" in notes
        assert "1 past" in notes

    def test_unread_neighbor_is_counted(self, collector):
        def neighbor(ip):
            if ip == "10.9.0.2":
                raise OSError("boom")
            return None if ip == "10.9.0.3" else _node(ip)

        local = _node("LOCAL", links=[_link(f"10.9.0.{i}") for i in (1, 2, 3)])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, neighbor):
            feats = collector._collect_aredn()
        assert len(feats) == 2
        notes = _aredn_diag(collector)["notes"]
        assert "neighbors 1/3 read" in notes
        assert "2 unread" in notes

    def test_feature_link_fields_unknown_stay_none_and_zero_snr_kept(self, collector):
        local = _node("LOCAL", links=[_link("10.9.0.1"),
                                      _link("10.9.0.2", signal=-90, noise=-90,
                                            link_quality=0.5)])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: _node(ip)):
            feats = collector._collect_aredn()
        props = {f["properties"]["name"]: f["properties"] for f in feats}
        assert props["10.9.0.1"]["link_quality"] is None
        assert props["10.9.0.1"]["snr"] is None
        assert props["10.9.0.2"]["link_quality"] == 0.5
        assert props["10.9.0.2"]["snr"] == 0


# --------------------------------------------------------------------------
# Review round 1 (2026-12-01) — each finding pinned
# --------------------------------------------------------------------------

class TestReviewRound1:

    def test_zero_zero_placeholder_is_unknown_not_0db(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "DTD", "signal": 0, "noise": 0}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert link.signal is None and link.noise is None and link.snr is None

    def test_numeric_strings_coerce_to_int_dbm(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "signal": "-78", "noise": "-95"}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert (link.signal, link.noise, link.snr) == (-78, -95, 17)
        assert all(isinstance(v, int) for v in (link.signal, link.noise, link.snr))

    def test_empty_reply_names_empty(self):
        with _client_with_payload({}):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "empty"

    @pytest.mark.parametrize("why,reason", [("timeout", "slow_sysinfo"),
                                            ("http_500", "sysinfo_error"),
                                            ("parse", "sysinfo_error"),
                                            ("empty", "sysinfo_error")])
    def test_local_detail_failure_reason_follows_last_error(self, collector, why, reason):
        def factory(ip, timeout=None):
            m = MagicMock()
            m.get_node_info.return_value = None
            m.last_error = why
            return m
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                patch("utils._map_collector_aredn.AREDNClient", side_effect=factory):
            assert collector._collect_aredn() == []
        d = _aredn_diag(collector)
        assert d["reason_if_zero"] == reason
        assert why in d["notes"]

    def test_no_gps_and_unread_neighbors_is_not_no_positions(self, collector):
        local = _node("LOCAL", lat=None, lon=None, links=[_link("10.9.0.1")])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: None):
            assert collector._collect_aredn() == []
        assert _aredn_diag(collector)["reason_if_zero"] == "neighbors_unread"

    def test_no_gps_anywhere_but_all_read_is_no_positions(self, collector):
        local = _node("LOCAL", lat=None, lon=None, links=[_link("10.9.0.1")])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: _node(ip, lat=None, lon=None)):
            assert collector._collect_aredn() == []
        assert _aredn_diag(collector)["reason_if_zero"] == "no_positions"

    def test_queued_never_started_are_not_counted_attempted(self, collector):
        release = threading.Event()

        def neighbor(ip):
            release.wait(10)
            return None

        local = _node("LOCAL", links=[_link(f"10.9.0.{i}") for i in range(1, 6)])
        try:
            with patch.object(MapDataCollector, "_get_aredn_node_ip",
                              return_value=("192.0.2.65", "ok")), \
                    patch.object(_map_collector_aredn, "AREDN_NEIGHBOR_WORKERS", 1), \
                    patch.object(_map_collector_aredn, "AREDN_NEIGHBOR_WALK_BUDGET", 0.3), \
                    _patched_clients(local, neighbor):
                collector._collect_aredn()
                workers = [t for t in threading.enumerate()
                           if t.name.startswith("aredn-neighbor")]
                assert workers and all(t.daemon for t in workers)
        finally:
            release.set()
        d = _aredn_diag(collector)
        assert d["attempted"] == 2            # local + the one started
        assert "1 past" in d["notes"] and "4 not contacted" in d["notes"]

    def test_lingering_cap_starts_no_new_workers(self, collector):
        local = _node("LOCAL", links=[_link("10.9.0.1")])
        called = []
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                patch.object(_map_collector_aredn, "_lingering_neighbor_workers",
                             return_value=_map_collector_aredn.AREDN_NEIGHBOR_MAX_LINGERING), \
                _patched_clients(local, lambda ip: called.append(ip)):
            feats = collector._collect_aredn()
        assert called == []
        assert len(feats) == 1
        assert "1 not contacted" in _aredn_diag(collector)["notes"]

    @pytest.mark.parametrize("reason", ["sysinfo_error", "neighbors_unread"])
    def test_probe_reads_reachable_reasons_as_alive_never_dark(self, tmp_path, reason):
        from utils.watchdog_probes_env import probe_aredn_source_dark
        diag = {"attempted": 1, "yielded": 0, "reason_if_zero": reason}
        kw = dict(configured_ips=["192.0.2.65"],
                  status_fetch_fn=lambda: {"source_diagnostics": {"aredn": diag}},
                  expectation_fn=lambda: (False, ""),
                  state_path=str(tmp_path / "asd.json"))
        for _ in range(4):
            assert probe_aredn_source_dark(**kw) is None

    @pytest.mark.parametrize("reason", ["sysinfo_error", "neighbors_unread"])
    def test_map_draws_new_reasons_warn(self, reason):
        from utils.map_source_reasons import reason_state
        assert reason_state(reason) == "warn"


# --------------------------------------------------------------------------
# Review round 2 (Fable, 2026-12-01) — each finding pinned
# --------------------------------------------------------------------------

class TestReviewRound2:

    def test_f1_local_gps_with_unread_neighbors_is_not_ok(self, collector):
        from utils.map_source_reasons import reason_state
        local = _node("LOCAL", links=[_link(f"10.9.0.{i}") for i in (1, 2)])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: None):
            feats = collector._collect_aredn()
        assert len(feats) == 1
        d = _aredn_diag(collector)
        assert d["reason_if_zero"] == "neighbors_unread"
        assert reason_state(d["reason_if_zero"]) == "warn"

    def test_f1_all_neighbors_read_stays_ok(self, collector):
        local = _node("LOCAL", links=[_link("10.9.0.1")])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: _node(ip)):
            collector._collect_aredn()
        assert _aredn_diag(collector)["reason_if_zero"] == "ok"

    def test_f2_measured_empty_object_is_answered_no_links(self):
        # MEASURED 2026-12-01: the lab hAP sends link_info as {} for 0 links.
        with _client_with_payload({"node": "N1", "link_info": {}}):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() == []

    def test_f2_empty_list_is_answered_no_links(self):
        with _client_with_payload({"node": "N1", "link_info": []}):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() == []

    @pytest.mark.parametrize("payload", [{"node": "N1"},
                                         {"node": "N1", "link_info": None},
                                         {"node": "N1", "link_info": "x"},
                                         {"node": "N1", "link_info": [1]}])
    def test_f2_no_readable_link_table_is_unknown(self, payload):
        with _client_with_payload(payload):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "no_link_info"

    def test_f2_collector_says_link_table_unknown(self, collector):
        local = _node("LOCAL")
        local.links_reported = False
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                _patched_clients(local, lambda ip: None):
            feats = collector._collect_aredn()
        assert len(feats) == 1
        d = _aredn_diag(collector)
        assert d["reason_if_zero"] == "neighbors_unread"
        assert "link table not reported" in d["notes"]

    def test_f2_unparsable_entry_is_counted(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": "junk",
                                               "10.1.1.2": {"hostname": "ok", "linkType": "RF"}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        assert len(node.links) == 1 and node.links_unparsed == 1

    def test_f3_dequeued_link_is_never_reported_uncontacted(self, collector):
        """A Queue whose get_nowait() stalls after dequeue (stand-in for
        preemption): the link must be counted contacted, not skipped."""
        import queue as _q

        class SlowQueue(_q.Queue):
            def get_nowait(self):
                item = super().get_nowait()
                time.sleep(0.4)
                return item

        local = _node("LOCAL", links=[_link("10.9.0.1"), _link("10.9.0.2")])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                patch.object(_map_collector_aredn.queue, "Queue", SlowQueue), \
                patch.object(_map_collector_aredn, "AREDN_NEIGHBOR_WORKERS", 1), \
                patch.object(_map_collector_aredn, "AREDN_NEIGHBOR_WALK_BUDGET", 0.6), \
                _patched_clients(local, lambda ip: _node(ip)):
            collector._collect_aredn()
        d = _aredn_diag(collector)
        # The budget lands while the worker is mid-dequeue of 10.9.0.2: it is
        # in flight (past budget, contacted), never "not contacted".
        assert "neighbors 1/2 read" in d["notes"]
        assert "1 past" in d["notes"]
        assert "not contacted" not in d["notes"]
        assert d["attempted"] == 3

    def test_f4_thread_start_failure_keeps_local_and_says_so(self, collector):
        real_start = threading.Thread.start
        calls = {"n": 0}

        def flaky_start(self):
            if self.name.startswith("aredn-neighbor"):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise RuntimeError("can't start new thread")
            return real_start(self)

        local = _node("LOCAL", lat=None, lon=None,
                      links=[_link(f"10.9.0.{i}") for i in range(1, 7)])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                patch.object(threading.Thread, "start", flaky_start), \
                _patched_clients(local, lambda ip: _node(ip)):
            feats = collector._collect_aredn()
        d = _aredn_diag(collector)
        assert d["reason_if_zero"] != "unreachable"
        assert "worker start failed" in d["notes"]
        assert len(feats) == 6   # one worker drained the queue inside budget

    def test_f5_huge_int_is_unknown_not_a_crash(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "linkQuality": 10 ** 400}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert link.link_quality is None

    def test_f6_one_bad_neighbor_does_not_sink_the_walk(self, collector):
        real = MapDataCollector._aredn_node_to_feature

        def conv(self, node):
            if node.hostname == "10.9.0.2":
                raise ValueError("bad neighbour shape")
            return real(self, node)

        local = _node("LOCAL", links=[_link(f"10.9.0.{i}") for i in (1, 2, 3)])
        with patch.object(MapDataCollector, "_get_aredn_node_ip",
                          return_value=("192.0.2.65", "ok")), \
                patch.object(MapDataCollector, "_aredn_node_to_feature", conv), \
                _patched_clients(local, lambda ip: _node(ip)):
            feats = collector._collect_aredn()
        assert len(feats) == 3
        d = _aredn_diag(collector)
        assert d["reason_if_zero"] == "neighbors_unread"
        assert "1 unread" in d["notes"]

    def test_one_sided_zero_signal_is_placeholder(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "DTD", "signal": 0}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert link.signal is None and link.snr is None

    def test_tui_null_hostname_and_rate_only(self, capsys):
        from handlers.aredn import AREDNHandler
        h = AREDNHandler()
        h.set_context(MagicMock())
        client = MagicMock()
        client.get_neighbors.return_value = [
            AREDNLink(ip="10.1.1.1", hostname=None, link_type=LinkType.DTD, tx_rate=300)]
        with patch("handlers.aredn._HAS_AREDN", True), \
                patch("handlers.aredn.clear_screen"), \
                patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="10.0.0.1"), \
                patch("handlers.aredn.AREDNClient", return_value=client):
            h._aredn_neighbors()
        out = capsys.readouterr().out
        assert "Error" not in out
        assert "Rate:300Mbps" in out


# --------------------------------------------------------------------------
# Review round 3 (Fable) — same KIND twice (a flag one reader missed), so the
# fix is a SEAM: AREDNNode.links_complete, and a guard that keeps it the seam.
# --------------------------------------------------------------------------

class TestReviewRound3Seam:

    @pytest.mark.parametrize("payload,why", [
        ({"node": "N1", "link_info": {"10.1.1.1": "junk"}}, "unparsable_links"),
        ({"node": "N1", "link_info": {"10.1.1.1": "junk",
                                      "10.1.1.2": {"hostname": "a", "linkType": "RF"}}},
         "unparsable_links"),
        ({"node": "N1", "link_info": {"": {"hostname": "a", "linkType": "RF"}}},
         "unparsable_links"),
        ({"node": "N1"}, "no_link_info"),
    ])
    def test_g1_partial_table_is_never_a_neighbor_list(self, payload, why):
        with _client_with_payload(payload):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == why

    def test_g1_tui_never_says_no_neighbors_for_partial_table(self, capsys):
        from handlers.aredn import AREDNHandler
        h = AREDNHandler()
        h.set_context(MagicMock())
        payload = {"node": "N1", "link_info": {"10.1.1.1": "junk"}}
        with _client_with_payload(payload), \
                patch("handlers.aredn._HAS_AREDN", True), \
                patch("handlers.aredn.clear_screen"), \
                patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="10.0.0.1"):
            h._aredn_neighbors()
        out = capsys.readouterr().out
        assert "No neighbors found" not in out
        assert "unparsable_links" in out

    def test_g2_map_screen_says_unknown_not_zero(self, capsys):
        from handlers.aredn import AREDNHandler
        h = AREDNHandler()
        h.set_context(MagicMock())
        node = _node("N1")
        node.links_reported = False
        with patch("handlers.aredn._HAS_AREDN", True), \
                patch("handlers.aredn.clear_screen"), \
                patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="10.0.0.1"), \
                patch("handlers.aredn.get_aredn_node", return_value=node):
            h._aredn_map()
        out = capsys.readouterr().out
        assert "Neighbors:  0" not in out
        assert "Neighbors:  UNKNOWN" in out
        assert "neighbor table incomplete" in out

    def test_g2_to_dict_carries_completeness(self):
        node = _node("N1")
        node.links_unparsed = 2
        d = node.to_dict()
        assert d["links_complete"] is False and "2 link entr" in d["links_gap"]
        assert _node("N2").to_dict()["links_complete"] is True

    def test_noise_side_one_sided_zero_is_placeholder(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "DTD", "noise": 0}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert link.noise is None and link.snr is None

    def test_measured_pair_with_one_zero_side_is_kept(self):
        # -0 noise is absurd but signal is a real reading: only BOTH-in-{0,None}
        # with at least one 0 is the placeholder.
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "signal": -70, "noise": 0}}}
        with _client_with_payload(payload):
            (link,) = AREDNClient("10.0.0.1").get_node_info().links
        assert link.signal == -70

    def test_seam_guard_no_reader_bypasses_links_complete(self):
        """The raw flags are the parser's; every other reader asks
        links_complete / links_gap. A new reader of the raw flags is how
        G1/G2 happened twice (F2 fold → r3)."""
        import pathlib
        src = pathlib.Path(__file__).resolve().parents[1] / "src"
        offenders = []
        for f in src.rglob("*.py"):
            if f.name == "aredn.py" and f.parent.name == "utils":
                continue
            text = f.read_text(errors="replace")
            if ".links_reported" in text or ".links_unparsed" in text:
                offenders.append(str(f.relative_to(src)))
        assert offenders == [], offenders
