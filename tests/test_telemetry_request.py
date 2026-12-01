"""One manual telemetry request, with an honest outcome (MAP-H H9, re-scoped 2026-12-01).

The retired ``TelemetryPoller`` ran ``meshtastic --host localhost`` in the
background: a SECOND PhoneAPI client on a single-consumer stream (#17), from a
loop that also read a missing node tracker as "no silent nodes". What stays is
the operator's own request from the TUI, which:

* never connects while the :4403 slot is held, or while it cannot tell;
* names the outcome the CLI actually reported. In meshtastic 2.7.11 (pinned
  source, ``mesh_interface.py:740-800`` + ``__main__.py:1204-1207``) the CLI
  WAITS for the reply for ``--timeout`` seconds (default 300 — we pass our
  own, Fable r3): "Telemetry received:" = a reply;
  "Timed out waiting for telemetry" = none. An exit 0 WITHOUT the reply
  marker is never read as a reply ("unconfirmed" — a CLI that does not wait).
"""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from utils import telemetry_request as tr  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

FREE = lambda: ("free", "no client on :4403")  # noqa: E731


class _Lock:
    def __init__(self, free=True):
        self.free, self.held, self.released = free, False, 0

    def acquire(self, blocking=True):
        assert blocking is False, "a busy radio must refuse, never wait"
        self.held = self.free
        return self.free

    def release(self):
        self.held = False
        self.released += 1


@pytest.fixture(autouse=True)
def _mock_daemon_allowed(request):
    """The CLI is a stub here: say so to tx_guard, the sanctioned way.
    The real-guard test runs with nothing allowlisted."""
    if request.node.name == "test_the_real_tx_guard_refusal_propagates_and_nothing_runs":
        yield
        return
    from utils import tx_guard
    with tx_guard.allow_targets("127.0.0.1:4403"):
        yield


class _Runner:
    def __init__(self, rc=0, out="", err="", exc=None):
        self.rc, self.out, self.err, self.exc = rc, out, err, exc
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.exc:
            raise self.exc
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr=self.err)


def _req(node="!ba4bf9d0", runner=None, slot=FREE, cli="/usr/bin/meshtastic",
         lock=None):
    runner = runner or _Runner()
    lock = lock or _Lock()
    res = tr.request_telemetry(node, runner=runner, slot=slot,
                               cli_finder=lambda: cli, lock_factory=lambda: lock)
    return res, runner


REPLY_OUT = ("Connected to radio\n"
             "Sending device_metrics telemetry request to !ba4bf9d0 on channelIndex:0 "
             "(this could take a while)\n"
             "Telemetry received:\nBattery level: 91.00%\nVoltage: 4.10 V\n"
             "Uptime: 3600 s\n")


# -- outcomes from the CLI ----------------------------------------------------

def test_exit0_with_reply_marker_is_a_reply_and_carries_the_metrics():
    res, runner = _req(runner=_Runner(0, REPLY_OUT))
    assert res.outcome == "reply"
    assert "Battery level: 91.00%" in res.reply_lines
    assert "Uptime: 3600 s" in res.reply_lines
    assert not any("Sending" in l for l in res.reply_lines)
    cmd = runner.calls[0][0]
    assert cmd == ["/usr/bin/meshtastic", "--host", "localhost",
                   "--timeout", str(tr.CLI_REPLY_WAIT_S),
                   "--request-telemetry", "--dest", "!ba4bf9d0"]
    assert tr.UNSET_AS_ZERO in res.detail        # the CLI prints unset as 0


def test_exit0_without_reply_marker_is_never_a_reply():
    res, _ = _req(runner=_Runner(0, "Connected to radio\nSending ... request\n"))
    assert res.outcome == "unconfirmed"
    assert res.reply_lines == ()


def test_cli_timeout_waiting_for_telemetry_is_no_reply():
    res, _ = _req(runner=_Runner(
        1, "Sending ...\nAborting due to: Timed out waiting for telemetry\n"))
    assert res.outcome == "no_reply"
    assert f"{tr.CLI_REPLY_WAIT_S} s" in res.detail


# The REAL 2.7.11 shape (Fable r2, reproduced offline against the pipx CLI):
# our_exit() on the reader thread ends only that thread, so the main thread
# still times out — BOTH lines, rc 1. The mesh answered; "no reply in N s" would be false.
NO_RESPONSE_2711 = ("No response from node. At least firmware 2.1.22 is required "
                    "on the destination node.\n"
                    "Aborting due to: Timed out waiting for telemetry\n")


@pytest.mark.parametrize("out", [NO_RESPONSE_2711, NO_RESPONSE_2711.splitlines()[0] + "\n"])
def test_no_response_routing_error_is_no_reply_and_says_why(out):
    res, _ = _req(runner=_Runner(1, out))
    assert res.outcome == "no_reply"
    assert "NO_RESPONSE" in res.detail
    assert f"{tr.CLI_REPLY_WAIT_S} s" not in res.detail


def test_the_reply_marker_is_a_reply_whatever_the_exit_code():
    res, _ = _req(runner=_Runner(1, REPLY_OUT + "Aborting due to: socket closed\n"))
    assert res.outcome == "reply"
    assert "Battery level: 91.00%" in res.reply_lines
    assert not any("Aborting" in l for l in res.reply_lines)   # not a metric


def test_the_reply_marker_counts_only_on_stdout_where_the_cli_prints_it():
    res, _ = _req(runner=_Runner(1, "", "Telemetry received:\nBattery level: 9%\n"))
    assert res.outcome != "reply"


def test_a_reply_with_no_metric_lines_says_so():
    res, _ = _req(runner=_Runner(0, "Telemetry received:\nWarning: foo\n"))
    assert res.outcome == "reply" and res.reply_lines == ()
    assert "no metric lines" in res.detail


def test_no_reply_names_a_taken_connection_as_a_cause():
    res, _ = _req(runner=_Runner(1, "Aborting due to: Timed out waiting for telemetry\n"))
    assert "took our connection" in res.detail


def test_reply_lines_and_details_are_capped():
    many = "Telemetry received:\n" + "".join(f"k{i}: {i}\n" for i in range(40))
    res, _ = _req(runner=_Runner(0, many))
    assert len(res.reply_lines) == 12
    res, _ = _req(runner=_Runner(2, "x" * 5000 + "\n"))
    assert len(res.detail) < 260


def test_unconfirmed_never_claims_the_request_went_out():
    res, _ = _req(runner=_Runner(0, "Connected to radio\n"))
    assert "sent" not in res.line().lower().replace("not shown", "")


def test_the_default_lock_is_the_one_every_local_4403_client_takes():
    from utils.meshtastic_connection import MESHTASTIC_CONNECTION_LOCK
    assert tr._connection_lock() is MESHTASTIC_CONNECTION_LOCK


def test_other_failure_is_an_error_with_the_cli_words_from_stdout():
    # our_exit prints to STDOUT; the old poller read stderr -> "Unknown error"
    res, _ = _req(runner=_Runner(1, "Error connecting to localhost:[Errno 111] refused\n", ""))
    assert res.outcome == "error"
    assert "Errno 111" in res.detail


def test_failure_with_no_words_still_says_the_exit_code():
    res, _ = _req(runner=_Runner(3, "", ""))
    assert res.outcome == "error"
    assert "3" in res.detail


def test_our_own_deadline_is_an_error_and_is_longer_than_the_cli_wait():
    res, runner = _req(runner=_Runner(exc=subprocess.TimeoutExpired("m", 45)))
    assert res.outcome == "error"
    assert "did not finish" in res.detail
    assert runner.calls[0][1]["timeout"] == tr.CLI_DEADLINE_S
    # --timeout bounds the config download AND the reply wait, one after the
    # other: our kill must come after BOTH, or it eats the CLI's verdict (r3 #1)
    assert tr.CLI_DEADLINE_S >= 2 * tr.CLI_REPLY_WAIT_S + 10


def test_undecodable_cli_output_is_an_error_not_an_escape():
    res, _ = _req(runner=_Runner(exc=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")))
    assert res.outcome == "error"
    assert "decoded" in res.detail


def test_the_connection_lock_is_held_for_the_whole_run_and_released():
    lock = _Lock()
    seen = []

    def runner(cmd, **kw):
        seen.append(lock.held)
        return SimpleNamespace(returncode=0, stdout=REPLY_OUT, stderr="")
    res, _ = _req(runner=runner, lock=lock)
    assert res.outcome == "reply" and seen == [True]
    assert lock.released == 1 and not lock.held


def test_a_busy_connection_lock_refuses_without_reading_or_running():
    calls = []
    res, runner = _req(lock=_Lock(free=False),
                       slot=lambda: calls.append(1) or ("free", ""))
    assert res.outcome == "refused"
    assert runner.calls == [] and calls == []


def test_the_lock_is_released_on_every_early_return():
    for kw in ({"slot": lambda: ("held", "x")}, {"slot": lambda: ("down", "x")},
               {"runner": _Runner(exc=OSError("x"))}):
        lock = _Lock()
        _req(lock=lock, **kw)
        assert lock.released == 1 and not lock.held


def test_os_error_running_the_cli_is_an_error():
    res, _ = _req(runner=_Runner(exc=OSError("exec format error")))
    assert res.outcome == "error"
    assert "exec format error" in res.detail


# -- refusals before anything connects ----------------------------------------

@pytest.mark.parametrize("slot_state", ["held", "unknown"])
def test_held_or_unknown_slot_refuses_without_running_the_cli(slot_state):
    res, runner = _req(slot=lambda: (slot_state, "meshforge-gateway holds it"))
    assert res.outcome == "refused"
    assert "meshforge-gateway holds it" in res.detail
    assert runner.calls == []


def test_nothing_listening_is_an_error_without_running_the_cli():
    res, runner = _req(slot=lambda: ("down", "nothing listening on :4403"))
    assert res.outcome == "error"
    assert runner.calls == []


def test_missing_cli_is_an_error_without_running():
    res, runner = _req(cli=None)
    assert res.outcome == "error"
    assert "CLI not found" in res.detail
    assert runner.calls == []


@pytest.mark.parametrize("bad", ["", "!", "!xyz", "!ba4bf9d0; rm", "!123456789", "^all",
                                 "!ffffffff", "FFFFFFFF", "ffffffff\n", "!00000000"])
def test_a_string_that_is_not_a_node_id_is_refused(bad):
    res, runner = _req(node=bad)
    assert res.outcome == "refused"
    assert runner.calls == []


def test_bare_hex_id_is_normalised():
    res, runner = _req(node="BA4BF9D0", runner=_Runner(0, REPLY_OUT))
    assert res.node_id == "!ba4bf9d0"
    assert runner.calls[0][0][-1] == "!ba4bf9d0"


def test_the_real_tx_guard_refusal_propagates_and_nothing_runs():
    """Default guard = utils.tx_guard (refuses RF egress under pytest).
    The refusal must not be absorbed into an outcome."""
    from utils.tx_guard import TransmitBlocked
    runner, lock = _Runner(0, REPLY_OUT), _Lock()
    with pytest.raises(TransmitBlocked):
        tr.request_telemetry("!ba4bf9d0", runner=runner, slot=FREE,
                             cli_finder=lambda: "/usr/bin/meshtastic",
                             lock_factory=lambda: lock)
    assert runner.calls == []
    assert lock.released == 1      # a refusal never strands the radio lock


# -- the slot reader -----------------------------------------------------------

_HDR = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"


def _tcp(tmp_path, name, rows):
    p = tmp_path / name
    p.write_text(_HDR + "".join(f"   0: {l} {r} {st} 0:0 00:0 0 0\n" for l, r, st in rows))
    return str(p)


def _gw(state):
    return lambda: state


def test_slot_free_when_listening_and_no_established_server_socket(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [("00000000:1133", "00000000:0000", "0A"),
                                # a CLIENT socket TO :4403 is not a server socket
                                ("0100007F:A000", "0100007F:1133", "01"),
                                # a closed client's TIME_WAIT holds no stream
                                ("0100007F:1133", "0100007F:A002", "06")])
    state, _ = tr.phoneapi_slot(gateway_state=_gw("not_running"), proc_paths=(t4,))
    assert state == "free"


def test_slot_held_by_an_established_client(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [("00000000:1133", "00000000:0000", "0A"),
                                ("0100007F:1133", "0100007F:A000", "01")])
    state, detail = tr.phoneapi_slot(gateway_state=_gw("not_running"), proc_paths=(t4,))
    assert state == "held"
    assert "1 client" in detail


def test_slot_held_when_the_gateway_runs(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [("00000000:1133", "00000000:0000", "0A")])
    for gw in ("available", "degraded"):
        state, detail = tr.phoneapi_slot(gateway_state=_gw(gw), proc_paths=(t4,))
        assert state == "held" and "meshforge-gateway" in detail


def test_slot_unknown_when_gateway_state_cannot_be_read(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [("00000000:1133", "00000000:0000", "0A")])

    def boom():
        raise RuntimeError("dbus down")

    for gw in (_gw("unknown"), boom):
        state, _ = tr.phoneapi_slot(gateway_state=gw, proc_paths=(t4,))
        assert state == "unknown"


def test_slot_unknown_when_no_kernel_table_is_readable(tmp_path):
    state, _ = tr.phoneapi_slot(gateway_state=_gw("not_running"),
                                proc_paths=(str(tmp_path / "nope"),))
    assert state == "unknown"


def test_slot_down_when_readable_and_nothing_listens(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [])
    state, _ = tr.phoneapi_slot(gateway_state=_gw("not_running"),
                                proc_paths=(t4, str(tmp_path / "no_tcp6")))
    assert state == "down"


def test_slot_counts_the_ipv6_table_too(tmp_path):
    t4 = _tcp(tmp_path, "tcp", [])
    t6 = _tcp(tmp_path, "tcp6", [
        ("00000000000000000000000000000000:1133", "00000000000000000000000000000000:0000", "0A"),
        ("0000000000000000FFFF00000100007F:1133", "0000000000000000FFFF00000100007F:B000", "01")])
    state, _ = tr.phoneapi_slot(gateway_state=_gw("not_running"), proc_paths=(t4, t6))
    assert state == "held"


# -- the TUI's "no telemetry heard" list ----------------------------------------

def _decoder_node(device_metrics=None, other=None):
    """Feed ONE telemetry message through the real decoder; return its node."""
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"root_topic": "msh/US/2/e", "channel": "LongFast"})
    payload = {}
    if device_metrics is not None:
        payload["device_metrics"] = device_metrics
    if other:
        payload.update(other)
    sub._handle_telemetry({"from": "!0a0b0c0d", "payload": payload})
    return {n.node_id: n for n in sub.get_nodes()}.get("!0a0b0c0d")


def test_decoder_stamps_a_report_with_any_value_even_if_others_are_absent():
    n = _decoder_node({"air_util_tx": 0.4})
    assert n.device_metrics_at is not None and n.battery_level is None
    # out-of-range values are discarded, the ARRIVAL of a report still counts
    assert _decoder_node({"battery_level": 900}).device_metrics_at is not None


# A telemetry REQUEST carries empty device metrics; the firmware serializer
# writes voltage/ch-util/air-tx/uptime UNCONDITIONALLY, so it uplinks as zeros
# (MeshPacketSerializer.cpp v2.7.26 :69-72; Fable r4 #2). A running node's
# uptime is never 0: all-zero = a request, never a report.
FW_REQUEST_FLAT = {"voltage": 0, "channel_utilization": 0, "air_util_tx": 0,
                   "uptime_seconds": 0}


@pytest.mark.parametrize("payload", [{"device_metrics": {}}, FW_REQUEST_FLAT,
                                     {"device_metrics": dict(FW_REQUEST_FLAT)}])
def test_a_telemetry_request_is_not_a_report(payload):
    from monitoring._mqtt_message_decoder import device_report
    assert device_report(payload) is None
    n = _decoder_node(other=payload)
    assert n is None or n.device_metrics_at is None


def test_a_request_never_overwrites_real_metrics_and_is_counted():
    import json
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"root_topic": "msh/US/2/e", "channel": "LongFast"})
    real = {"voltage": 3.9, "channel_utilization": 31.5, "air_util_tx": 2.0,
            "uptime_seconds": 50}
    for payload in (real, FW_REQUEST_FLAT):
        sub._handle_telemetry({"from": "!0a0b0c01", "payload": payload})
    (n,) = sub.get_nodes()
    assert (n.voltage, n.channel_utilization) == (3.9, 31.5)
    assert sub.get_stats()["telemetry_not_reports"] == 1


@pytest.mark.parametrize("payload", [None, "x", 7, ["a"]])
def test_a_malformed_payload_is_dropped_with_a_witness(payload):
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"root_topic": "msh/US/2/e", "channel": "LongFast"})
    sub._handle_telemetry({"from": "!0a0b0c01", "payload": payload})
    assert sub.get_stats()["telemetry_malformed"] == 1


def test_device_report_uptime_alone_is_a_report_and_bools_are_not_values():
    from monitoring._mqtt_message_decoder import device_report
    assert device_report({"channel_utilization": 0, "air_util_tx": 0,
                          "uptime_seconds": 12}) is not None
    assert device_report({"device_metrics": {"voltage": True}}) is None


# The firmware's OWN JSON uplink is flat (MeshPacketSerializer.cpp v2.7.26,
# TELEMETRY_APP): device variant = battery_level (if has_) + voltage +
# channel_utilization + air_util_tx + uptime_seconds, no device_metrics key.
FW_DEVICE_FLAT = {"battery_level": 87, "voltage": 4.05, "channel_utilization": 3.5,
                  "air_util_tx": 0.6, "uptime_seconds": 7200}
FW_ENV_FLAT = {"temperature": 21.5, "relative_humidity": 40.0, "voltage": 5.1}


def test_decoder_reads_the_firmware_flat_device_shape():
    n = _decoder_node(other=FW_DEVICE_FLAT)
    assert n.device_metrics_at is not None
    assert (n.battery_level, n.voltage, n.channel_utilization, n.air_util_tx) == \
        (87, 4.05, 3.5, 0.6)


def test_decoder_flat_environment_is_not_device_telemetry():
    n = _decoder_node(other=FW_ENV_FLAT)
    assert n is None or (n.device_metrics_at is None and n.voltage is None)


def test_decoder_ignores_a_non_dict_device_metrics():
    n = _decoder_node(other={"device_metrics": "garbage"})
    assert n is None or n.device_metrics_at is None


def test_firmware_flat_telemetry_through_the_real_json_path_reaches_the_screen():
    """End to end on the real JSON handler (Fable r3 #2): a /json subscriber
    receiving firmware-shaped telemetry must NOT read 'CANNOT TELL'."""
    import json
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"root_topic": "msh/US/2/e", "channel": "LongFast"})
    msg = {"from": 0x0a0b0c0d, "to": 0xffffffff, "type": "telemetry",
           "id": 12345, "sender": "!0a0b0c0d", "timestamp": 1764600000,
           "payload": FW_DEVICE_FLAT}
    sub._handle_json_message("msh/US/2/json/LongFast/!0a0b0c0d",
                             json.dumps(msg).encode())
    nodes = sub.get_nodes()
    assert any(n.device_metrics_at is not None for n in nodes), \
        [(n.node_id, n.device_metrics_at) for n in nodes]
    _, body = tr.telemetry_heard_screen(nodes)
    assert "CANNOT TELL" not in body


def test_decoder_does_not_stamp_other_telemetry_kinds():
    n = _decoder_node(other={"environment_metrics": {"temperature": 21.0}})
    assert n is None or n.device_metrics_at is None


def _node(nid, online=True, heard=None):
    return SimpleNamespace(node_id=nid, is_online=lambda: online,
                           device_metrics_at=heard)


def _snode(nid, online=True, heard=None, name=""):
    return SimpleNamespace(node_id=nid, is_online=lambda: online,
                           device_metrics_at=heard, long_name=name, short_name="",
                           get_age_string=lambda: "1m ago")


def test_screen_cannot_tell_when_no_node_was_ever_heard_sending_telemetry():
    title, body = tr.telemetry_heard_screen([_snode("!a"), _snode("!b")])
    assert "CANNOT TELL" in body
    assert "!a" not in body and "Request from Node" not in body


def test_screen_cannot_tell_on_a_real_deaf_subscriber():
    """Fable r2 #3 on the real decoder: an /e/-only subscriber decodes no
    telemetry, so its nodes must not be listed as quiet."""
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"root_topic": "msh/US/2/e", "channel": "LongFast"})
    sub._ensure_node("!0a0b0c0d")
    title, body = tr.telemetry_heard_screen(sub.get_nodes())
    assert "CANNOT TELL" in body


def test_screen_lists_quiet_nodes_once_telemetry_is_audible():
    from datetime import datetime
    title, body = tr.telemetry_heard_screen(
        [_snode("!a", name="Alpha"), _snode("!b", heard=datetime.now())])
    assert "!a" in body and "Alpha" in body and "!b" not in body
    assert "1 of 2" in body and "CANNOT TELL" not in body
    assert "encrypted (/e/)" in body       # per-node deafness, said (r4 nit)
    assert "not recently" in body          # 'heard' = ever, said plainly


def test_screen_deafness_is_judged_over_ALL_nodes_not_only_online_ones():
    """An OFFLINE node heard sending telemetry proves the subscriber can hear
    it — the policy is pinned, not incidental."""
    from datetime import datetime
    _, body = tr.telemetry_heard_screen(
        [_snode("!a"), _snode("!b", online=False, heard=datetime.now())])
    assert "CANNOT TELL" not in body and "!a" in body


def test_screen_says_how_many_it_did_not_list():
    from datetime import datetime
    nodes = [_snode(f"!{i:08x}") for i in range(25)] + [_snode("!h", heard=datetime.now())]
    _, body = tr.telemetry_heard_screen(nodes)
    assert "... and 5 more" in body


def test_screen_all_heard_and_none_online():
    from datetime import datetime
    _, body = tr.telemetry_heard_screen([_snode("!b", heard=datetime.now())])
    assert body.startswith("All 1 online node(s) have sent")
    _, body = tr.telemetry_heard_screen([_snode("!c", online=False)])
    assert "No node is online" in body


def test_no_device_telemetry_lists_online_nodes_never_heard_sending_it():
    from datetime import datetime
    now = datetime.now()
    nodes = [_node("!a"), _node("!b", heard=now), _node("!c", online=False)]
    assert tr.no_device_telemetry_heard(nodes) == ["!a"]


# -- every outcome renders; the retirement stays retired -------------------------

@pytest.mark.parametrize("outcome", tr.OUTCOMES)
def test_every_outcome_has_a_sentence(outcome):
    line = tr.TelemetryResult(outcome, "!ba4bf9d0", "why").line()
    assert "!ba4bf9d0" in line and "why" in line


def test_an_unknown_outcome_is_refused_at_construction():
    with pytest.raises(ValueError):
        tr.TelemetryResult("ok", "!ba4bf9d0", "x")


def test_the_background_poller_is_retired():
    assert not (REPO / "src/utils/telemetry_poller.py").exists()
    daemon_src = (REPO / "src/daemon.py").read_text()
    assert "TelemetryPoller" not in daemon_src
    mqtt_src = (REPO / "src/launcher_tui/handlers/mqtt.py").read_text()
    assert "telemetry_poller" not in mqtt_src
    assert "auto_start_telemetry" not in mqtt_src
    form_src = (REPO / "src/launcher_tui/handlers/_mqtt_config_form.py").read_text()
    assert "autotelem" not in form_src


def test_daemon_says_a_telemetry_setting_is_ignored(caplog):
    import daemon
    cfg = SimpleNamespace(telemetry_enabled=True)
    with caplog.at_level("WARNING"):
        daemon.warn_retired_settings(cfg)
    assert any("retired" in r.getMessage() and r.levelname == "WARNING"
               for r in caplog.records)
    caplog.clear()
    daemon.warn_retired_settings(SimpleNamespace(telemetry_enabled=False))
    assert not caplog.records


# -- the TUI consumer: what the operator actually reads --------------------------

def _tui(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "src" / "launcher_tui"))
    monkeypatch.syspath_prepend(str(REPO / "tests"))
    from handler_test_utils import make_handler_context
    from handlers.mqtt import MQTTHandler
    ctx = make_handler_context()
    h = MQTTHandler()
    h.set_context(ctx)
    return h, ctx


@pytest.mark.parametrize("outcome,title", [
    ("reply", "Telemetry Received"), ("no_reply", "No Reply"),
    ("unconfirmed", "Reply Not Confirmed"), ("refused", "Not Sent"),
    ("error", "Request Failed")])
def test_tui_single_request_shows_the_outcome_it_got(monkeypatch, outcome, title):
    h, ctx = _tui(monkeypatch)
    ctx.dialog._inputbox_returns = ["!ba4bf9d0"]
    lines = ("Battery level: 91.00%",) if outcome == "reply" else ()
    monkeypatch.setattr(tr, "request_telemetry",
                        lambda nid: tr.TelemetryResult(outcome, nid, "the why", lines))
    h._request_single_telemetry()
    assert ctx.dialog.last_msgbox_title == title
    assert "the why" in ctx.dialog.last_msgbox_text
    if outcome == "reply":
        assert "Battery level: 91.00%" in ctx.dialog.last_msgbox_text
    if outcome != "reply":
        assert "Telemetry Received" not in ctx.dialog.last_msgbox_title


def test_tui_menu_offers_no_batch_or_stats(monkeypatch):
    h, ctx = _tui(monkeypatch)
    ctx.dialog._menu_returns = ["back"]
    h._request_telemetry_menu()
    (menu,) = [c for c in ctx.dialog.calls if c[0] == "menu"]
    tags = [t for t, _ in menu[1][2]]
    assert tags == ["single", "silent", "back"]



# -- consumers: each one is driven, not just the function it calls (Fable r2 #2)

def test_tui_no_telemetry_screen_renders_the_seam_verbatim(monkeypatch):
    h, ctx = _tui(monkeypatch)
    nodes = [_snode("!a", name="Alpha")]
    h._mqtt_subscriber = SimpleNamespace(get_nodes=lambda: nodes)
    h._show_silent_nodes()
    assert (ctx.dialog.last_msgbox_title, ctx.dialog.last_msgbox_text) == \
        tr.telemetry_heard_screen(nodes)
    assert "CANNOT TELL" in ctx.dialog.last_msgbox_text


def test_tui_no_telemetry_screen_decides_nothing_itself():
    """Seam guard: the screen's words come from ONE function. A handler that
    reads the timestamp or the list helper itself is a second decider."""
    import inspect
    sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
    from handlers.mqtt import MQTTHandler
    src = inspect.getsource(MQTTHandler._show_silent_nodes)
    for word in ("device_metrics_at", "no_device_telemetry_heard",
                 "battery_level", "is_online"):
        assert word not in src, word


def test_daemon_startup_names_a_retired_telemetry_setting(caplog):
    from daemon import DaemonController, ServiceRegistry
    from daemon_config import DaemonConfig
    c = DaemonController()
    c._config = DaemonConfig(gateway_enabled=False, health_probe_enabled=False,
                             mqtt_enabled=False, config_api_enabled=False,
                             map_server_enabled=False, telemetry_enabled=True,
                             node_tracker_enabled=False)
    c._registry = ServiceRegistry()
    with caplog.at_level("WARNING"):
        c._register_services()
    assert any("retired" in r.getMessage() for r in caplog.records)
    assert "telemetry_poller" not in c._registry.get_all_status()


@pytest.mark.parametrize("enabled", [True, False])
def test_tui_daemon_config_screen_says_retired_only_when_set(monkeypatch, enabled):
    from unittest.mock import patch
    monkeypatch.syspath_prepend(str(REPO / "src" / "launcher_tui"))
    monkeypatch.syspath_prepend(str(REPO / "tests"))
    from handler_test_utils import make_handler_context
    from handlers.daemon import DaemonHandler
    from daemon_config import DaemonConfig
    h = DaemonHandler()
    h.set_context(make_handler_context())
    cfg = DaemonConfig(telemetry_enabled=enabled)
    with patch("daemon_config.DaemonConfig.load", return_value=cfg):
        h._daemon_view_config()
    text = h.ctx.dialog.last_msgbox_text
    assert h.ctx.dialog.last_msgbox_title == "Daemon Config"
    assert ("RETIRED" in text) is enabled
    assert "Telemetry" in text if enabled else "Telemetry" not in text



@pytest.mark.parametrize("typed", [None, "", "!"])
def test_tui_single_request_with_no_id_sends_nothing(monkeypatch, typed):
    h, ctx = _tui(monkeypatch)
    ctx.dialog._inputbox_returns = [typed]
    called = []
    monkeypatch.setattr(tr, "request_telemetry", lambda nid: called.append(nid))
    h._request_single_telemetry()
    assert called == []


def test_tui_menu_silent_opens_the_no_telemetry_screen(monkeypatch):
    h, ctx = _tui(monkeypatch)
    ctx.dialog._menu_returns = ["silent", "back"]
    opened = []
    monkeypatch.setattr(type(h), "_show_silent_nodes", lambda self: opened.append("silent"))
    monkeypatch.setattr(type(h), "_request_single_telemetry", lambda self: opened.append("single"))
    h._request_telemetry_menu()
    assert opened == ["silent"]


def test_tui_daemon_retired_row_is_neither_on_nor_off(monkeypatch):
    from unittest.mock import patch
    monkeypatch.syspath_prepend(str(REPO / "src" / "launcher_tui"))
    monkeypatch.syspath_prepend(str(REPO / "tests"))
    from handler_test_utils import make_handler_context
    from handlers.daemon import DaemonHandler
    from daemon_config import DaemonConfig
    h = DaemonHandler()
    h.set_context(make_handler_context())
    with patch("daemon_config.DaemonConfig.load",
               return_value=DaemonConfig(telemetry_enabled=True)):
        h._daemon_view_config()
    (row,) = [l for l in h.ctx.dialog.last_msgbox_text.splitlines() if "Telemetry" in l]
    assert row.split()[:2] == ["[--]", "Telemetry"]
