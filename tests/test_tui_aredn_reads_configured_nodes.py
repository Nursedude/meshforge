"""The TUI AREDN menu reads the SAME configured node list the map uses.

Deferred `tui-aredn-node-ip-ignores-config-2026-12-01`: the TUI's
`_aredn_get_node_ip` probed only localnode.local.mesh / 10.0.0.1 / localnode
and ignored `aredn_node_ips` in map_settings.json, so a LAN-IP hAP read
"No AREDN node found" in the TUI while the map collected it (standalone-user
bar). Two consumers of one setting share ONE reader (honest_failure_modes
#5): `configured_aredn_targets()` — names-first translated, as the map's
collect path always did.
"""
import contextlib
import io
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "launcher_tui"))

from utils import _map_collector_aredn as mca  # noqa: E402

NODE = "198.51.100.7"  # TEST-NET-2, a LAN-IP hAP stand-in


def _no_registry():
    # names-first translation off: identity, as with a missing registry
    return patch("utils.fleet_naming.connect_target", lambda e, reg: (e, None))


def test_configured_targets_accepts_list_string_and_empty():
    with _no_registry():
        assert mca.configured_aredn_targets({"aredn_node_ips": [NODE]}) == [NODE]
        assert mca.configured_aredn_targets({"aredn_node_ips": NODE}) == [NODE]
        assert mca.configured_aredn_targets({"aredn_node_ips": []}) == []
        assert mca.configured_aredn_targets({}) == []
        assert mca.configured_aredn_targets(None) == []


def test_configured_targets_are_names_first_translated():
    with patch("utils.fleet_naming.connect_target",
               lambda e, reg: ("203.0.113.9", "fallback") if e == "hap" else (e, None)):
        assert mca.configured_aredn_targets({"aredn_node_ips": ["hap"]}) == ["203.0.113.9"]


def test_map_collector_probes_what_the_shared_reader_returns():
    c = mca.ARENDataCollectorMixin()
    c._settings = {"aredn_node_ips": ["x"]}
    c._info_log_rate_limited = lambda *a, **k: None
    c._record_diagnostic = lambda *a, **k: None
    seen = {}
    with patch.object(mca, "configured_aredn_targets", lambda s: ["shared-reader"]), \
         patch.object(c, "_get_aredn_node_ip", create=True,
                      side_effect=lambda t: seen.update(t=t) or (None, "unreachable")):
        c._collect_aredn()
    assert seen["t"] == ["shared-reader"]


def _handler():
    import handlers.aredn as ah
    h = ah.AREDNHandler()
    h.ctx = MagicMock()
    return ah, h


def test_tui_finds_a_configured_lan_ip_node():
    ah, h = _handler()
    probed = []

    def check_port(port, host="localhost", timeout=2):
        probed.append(host)
        return host == NODE

    with patch.object(ah, "_configured_aredn_targets", lambda: [NODE]), \
         patch("utils.service_check.check_port", check_port):
        assert h._aredn_get_node_ip() == NODE
    assert probed[0] == NODE  # configured first, before the default names


def test_tui_not_found_message_names_what_was_tried():
    ah, h = _handler()
    h.ctx.wait_for_enter = lambda: None
    buf = io.StringIO()
    with patch.object(ah, "_configured_aredn_targets", lambda: [NODE]), \
         patch.object(ah, "_HAS_AREDN", True), \
         patch.object(ah, "clear_screen", lambda: None), \
         patch("utils.service_check.check_port", lambda *a, **k: False), \
         contextlib.redirect_stdout(buf):
        h._aredn_node_status()
    out = buf.getvalue()
    assert NODE in out and "localnode.local.mesh" in out
    assert "aredn_node_ips" in out  # tells a standalone user where to set it


# --- Fable review r2 (2026-12-20): the TUI read is READ-ONLY and honest

def _tui_read(tmp_path, text):
    import handlers.aredn as ah
    if text is not None:
        (tmp_path / "map_settings.json").write_text(text)
    with patch.object(ah, "_map_settings_path", lambda: tmp_path / "map_settings.json"), \
         _no_registry():
        return ah._configured_aredn_targets_state(), sorted(os.listdir(tmp_path))


def test_tui_read_of_a_corrupt_config_renames_nothing_and_says_unreadable(tmp_path):
    (targets, problem), files = _tui_read(tmp_path, "{not json")
    assert files == ["map_settings.json"]           # never moved aside
    assert targets == [] and problem and "unreadable" in problem


def test_tui_read_wrong_type_is_a_problem_not_unconfigured(tmp_path):
    (targets, problem), _ = _tui_read(tmp_path, '{"aredn_node_ips": 5}')
    assert targets == [] and problem and "aredn_node_ips" in problem


def test_tui_read_absent_file_is_not_a_problem(tmp_path):
    (targets, problem), _ = _tui_read(tmp_path, None)
    assert targets == [] and problem is None


def test_tui_read_ok(tmp_path):
    (targets, problem), _ = _tui_read(tmp_path, '{"aredn_node_ips": ["%s"]}' % NODE)
    assert targets == [NODE] and problem is None


def test_targets_drop_blanks_and_duplicates_and_strip():
    with _no_registry():
        got = mca.configured_aredn_targets(
            {"aredn_node_ips": ["", " %s " % NODE, NODE, "localnode", None]})
    assert got == [NODE, "localnode"]


def test_not_found_screen_shows_the_config_problem(tmp_path):
    import handlers.aredn as ah
    _, h = _handler()
    h.ctx.wait_for_enter = lambda: None
    buf = io.StringIO()
    with patch.object(ah, "_configured_aredn_targets_state",
                      lambda: ([], "map_settings.json unreadable: boom")), \
         patch.object(ah, "_HAS_AREDN", True), \
         patch.object(ah, "clear_screen", lambda: None), \
         patch("utils.service_check.check_port", lambda *a, **k: False), \
         contextlib.redirect_stdout(buf):
        h._aredn_node_status()
    assert "unreadable: boom" in buf.getvalue()
