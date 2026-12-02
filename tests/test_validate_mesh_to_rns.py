"""REL-1 step 2: the mesh→RNS probe (scripts/validate_mesh_to_rns.py).

The probe is only worth its exit 0 if the gateway REALLY accepts what it
publishes. So the two contract tests run the gateway's own code: the topic
must match the subscriptions MQTTBridgeHandler._on_connect makes, and the
payload must flow through the real _bridge_text_message into the RNS queue.
The rest pin the refusals and that a missing config is never "defaults".
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "validate_mesh_to_rns.py"
sys.path.insert(0, str(ROOT / "src"))

from gateway.config import GatewayConfig  # noqa: E402
from gateway.mqtt_bridge_handler import MQTTBridgeHandler  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("validate_mesh_to_rns", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _cfg(region: str = "", channel: str = "meshforge", index: int = 2,
         dest: str = "ab" * 16) -> GatewayConfig:
    cfg = GatewayConfig()
    cfg.mqtt_bridge.root_topic = "msh"
    cfg.mqtt_bridge.region = region
    cfg.mqtt_bridge.channel = channel
    cfg.mqtt_bridge.json_enabled = True
    cfg.meshtastic.channel = index
    cfg.rns.default_lxmf_destination = dest
    return cfg


def _subscriptions(cfg) -> list[str]:
    """The topics the REAL gateway subscribes to for this config."""
    h = MQTTBridgeHandler.__new__(MQTTBridgeHandler)
    h.config = cfg
    h._connected = False
    client = MagicMock()
    h._on_connect(client, None, {}, 0)
    return [c.args[0] for c in client.subscribe.call_args_list]


@pytest.mark.parametrize("region", ["", "US"])
def test_probe_topic_is_one_the_gateway_subscribes_to(region):
    # CI's test job installs no paho (raw log 46844472916); the gateway needs it
    topic_matches_sub = pytest.importorskip("paho.mqtt.client").topic_matches_sub
    mod = _load()
    cfg = _cfg(region=region)
    plan = mod.probe_plan(cfg, "n0nce")
    subs = _subscriptions(cfg)
    assert any(topic_matches_sub(s, plan["topic"]) for s in subs), (plan["topic"], subs)
    assert "/json/" in plan["topic"]  # the JSON reader, not the protobuf one


def test_probe_payload_reaches_the_rns_queue_through_the_real_handler():
    mod = _load()
    cfg = _cfg()
    plan = mod.probe_plan(cfg, "n0nce42")
    h = MQTTBridgeHandler.__new__(MQTTBridgeHandler)
    h.config = cfg
    h._message_queue = MagicMock()
    h._stats_lock = MagicMock()
    h._stats_lock.__enter__ = lambda _s: None
    h._stats_lock.__exit__ = lambda _s, *a: False
    h.stats = {"errors": 0}
    h._should_bridge = None
    h._message_callback = None
    h._is_duplicate = MagicMock(return_value=False)
    # never the live messages DB (a test must not write live state)
    with patch("commands.messaging.store_incoming"):
        h._bridge_text_message(plan["payload"], plan["topic"])
    assert h._message_queue.put.called, "the gateway dropped the probe's text"
    msg = h._message_queue.put.call_args.args[0]
    assert "n0nce42" in msg.content
    assert msg.content == plan["text"]
    assert not plan["text"].startswith("[RNS:")  # the loop guard would drop it


def test_probe_payload_is_meshtasticd_json_shape():
    mod = _load()
    p = mod.probe_plan(_cfg(index=5), "x")["payload"]
    assert p["type"] == "text" and p["channel"] == 5 and p["to"] == 0xFFFFFFFF
    assert p["from"] not in (0, 0xFFFFFFFF) and p["sender"] == f"!{p['from']:08x}"
    assert isinstance(p["id"], int) and p["id"] > 0
    json.dumps(p)  # serialisable as published


def test_two_probes_never_share_an_id():
    mod = _load()
    ids = {mod.probe_plan(_cfg(), "x")["payload"]["id"] for _ in range(50)}
    assert len(ids) > 45  # the gateway dedups on id; a fixed id would read NOT ARRIVED


def test_nomadnet_pids_reads_proc(tmp_path):
    mod = _load()
    for pid, argv in ((101, [b"/usr/bin/python3", b"/home/h/.local/bin/nomadnet"]),
                      (102, [b"nomadnet", b"--daemon"]),
                      (103, [b"/usr/bin/vim", b"nomadnet.txt"]),
                      (104, [b"/usr/bin/python3", b"scripts/validate_mesh_to_rns.py"]),
                      (105, [b"python3", b"-m", b"nomadnet"]),
                      # r1: a later WORD is not NomadNet running
                      (106, [b"man", b"nomadnet"]),
                      (107, [b"pgrep", b"nomadnet"]),
                      (108, [b"/usr/bin/tmux", b"new-session", b"-d", b"-s", b"nomadnet"]),
                      (109, [b"python3", b"-m", b"monitoring.nomadnet_silence_watch"])):
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(argv) + b"\0")
    (tmp_path / "self").mkdir()
    pids, unreadable = mod.nomadnet_pids(tmp_path)
    assert sorted(pids) == [101, 102, 105] and unreadable == 0


def test_an_unreadable_process_is_counted_and_refuses(tmp_path, monkeypatch, capsys):
    # r1: an unreadable cmdline is "could not see", never "not NomadNet"
    mod = _load()
    d = tmp_path / "201"
    d.mkdir()
    (d / "cmdline").mkdir()  # reading a directory raises IsADirectoryError (OSError)
    assert mod.nomadnet_pids(tmp_path) == ([], 1)
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"mqtt_bridge": {"json_enabled": True}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(mod, "nomadnet_pids", lambda: ([], 3))
    assert mod.main([]) == mod.UNKNOWN
    assert "3 process" in capsys.readouterr().err


def test_missing_gateway_config_is_unknown_never_defaults(tmp_path, monkeypatch):
    mod = _load()
    monkeypatch.setattr(GatewayConfig, "get_config_path",
                        classmethod(lambda cls: tmp_path / "gateway.json"))
    cfg, why = mod.load_gateway_config()
    assert cfg is None and "no gateway config" in why


def test_running_nomadnet_is_refused(tmp_path, monkeypatch, capsys):
    mod = _load()
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"mqtt_bridge": {"json_enabled": True}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(mod, "nomadnet_pids", lambda: ([4242], 0))
    assert mod.main([]) == mod.REFUSED
    assert "4242" in capsys.readouterr().err


def test_identity_that_is_not_the_gateway_destination_is_refused(tmp_path, monkeypatch, capsys):
    RNS = pytest.importorskip("RNS")
    mod = _load()
    ident = RNS.Identity()
    id_path = tmp_path / "identity"
    ident.to_file(str(id_path))
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"mqtt_bridge": {"json_enabled": True},
                                "rns": {"default_lxmf_destination": "cd" * 16}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(mod, "nomadnet_pids", lambda: ([], 0))
    assert mod.main(["--identity", str(id_path)]) == mod.REFUSED
    err = capsys.readouterr().err
    assert "cd" * 16 in err
    # the key never leaves the process: only hashes are printed
    assert ident.get_private_key().hex() not in err


def test_missing_destination_is_unknown(tmp_path, monkeypatch):
    mod = _load()
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"mqtt_bridge": {"json_enabled": True}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(mod, "nomadnet_pids", lambda: ([], 0))
    assert mod.main([]) == mod.UNKNOWN


def test_exit_code_reaches_the_shell_without_a_config(tmp_path):
    # the twin measured RNS's atexit turning a failure into 0; the process
    # exit code is the contract a drill gates on
    env = dict(os.environ, HOME=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    # get_real_user_home reads SUDO_USER, then LOGNAME, before HOME (r1): with
    # LOGNAME left, the subprocess read the REAL user's gateway.json — on a
    # gateway box it would have announced and published live traffic
    env.pop("SUDO_USER", None)
    env.pop("LOGNAME", None)
    p = subprocess.run([sys.executable, str(SCRIPT), "--timeout", "1"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 2, (p.returncode, p.stderr[-400:])
    assert "UNKNOWN" in p.stderr


def _readme_gateway_commands() -> list[str]:
    """Commands in the README's gateway block, continuations joined."""
    text = (ROOT / "README.md").read_text()
    start = text.index("### Bridge your mesh to Reticulum (gateway)")
    block = text[start:].split("```bash", 1)[1].split("```", 1)[0]
    cmds, cur = [], ""
    for line in block.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        cur = f"{cur} {s.rstrip(chr(92)).strip()}".strip()
        if not s.endswith("\\"):
            cmds.append(" ".join(cur.split()))
            cur = ""
    return cmds


def test_the_drill_runs_every_readme_gateway_command():
    # two consumers of one artifact (hfm #5): a README step the drill does not
    # run is a step no stranger-drill ever checked
    wf = " ".join((ROOT / ".github/workflows/stranger_drill.yml").read_text().split())
    cmds = _readme_gateway_commands()
    assert len(cmds) >= 7, cmds
    # every command runs, step 2 included (sim radio, drill 46822809424); the
    # one substitution is the channel index N, read back from the node
    missing = [c for c in cmds if c.replace(" N ", " ${CH:-N} ") not in wf]
    assert missing == [], missing
    assert "scripts/validate_mesh_to_rns.py" in wf  # and the END check runs


def test_the_service_installer_refuses_before_installing_without_a_config():
    # drill 46821821539: the unit was installed + started with no gateway.json.
    # The installer needs root, so this pins the ORDER statically: the config
    # guard exits before the unit is written or enabled.
    sh = (ROOT / "scripts" / "install_gateway_service.sh").read_text()
    guard = sh.index('if [[ ! -f "$GATEWAY_CONFIG" ]]; then')
    assert 'GATEWAY_CONFIG="$TARGET_HOME/.config/meshforge/gateway.json"' in sh
    for later in ('install -m 0644 "$TMP_UNIT" "$UNIT_PATH"',
                  "systemctl enable meshforge-gateway.service",
                  "systemctl restart meshforge-gateway.service"):
        assert guard < sh.index(later), later
    assert "configure_gateway.sh" in sh[guard:guard + 300]



def test_nomadnet_presentation_is_what_nomadnet_announces(tmp_path):
    pytest.importorskip("RNS")  # CI minimal profile: no RNS (the probe needs it)
    from RNS.vendor import umsgpack
    mod = _load()
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "peersettings").write_bytes(umsgpack.packb({"display_name": "KH6 Ham"}))
    cfg = tmp_path / "config"
    cfg.write_text("[logging]\nloglevel = 4\n[client]\n  required_stamp_cost = 8 # note\n")
    shown, why = mod.nomadnet_presentation(storage, cfg, "ab" * 16)
    assert why is None
    name, cost, ratchets = shown
    assert (name, cost) == ("KH6 Ham", 8)
    assert ratchets == storage / "lxmf" / "ratchets" / f"{'ab' * 16}.ratchets"
    cfg.write_text("[client]\nrequired_stamp_cost = None\n")
    assert mod.nomadnet_presentation(storage, cfg, "ab" * 16)[0][1] is None
    (tmp_path / "config").unlink()  # absent key/file = NomadNet's default: none
    assert mod.nomadnet_presentation(storage, cfg, "ab" * 16)[0][1] is None


def test_unreadable_presentation_is_never_substituted(tmp_path):
    pytest.importorskip("RNS")
    mod = _load()
    shown, why = mod.nomadnet_presentation(tmp_path, tmp_path / "config", "ab" * 16)
    assert shown is None and "display name" in why


@pytest.mark.parametrize("mode,enabled", [("message_bridge", True), ("mqtt_bridge", False)])
def test_a_gateway_without_the_mqtt_rns_leg_is_unknown(tmp_path, monkeypatch, mode, enabled):
    # r1: nobody subscribes in these modes; NOT ARRIVED would be a verdict
    # about a path that does not exist
    mod = _load()
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"bridge_mode": mode, "rns_bridge_enabled": enabled,
                                "mqtt_bridge": {"json_enabled": True}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    cfg, why = mod.load_gateway_config()
    assert cfg is None and "no MQTT" in why


def test_any_escape_from_main_is_unknown_never_zero(monkeypatch, capsys):
    # r1: an exception reaching RNS's atexit ended in os._exit(0) = ARRIVED
    mod = _load()

    def boom(argv=None):
        raise RuntimeError("LXMRouter exploded")
    monkeypatch.setattr(mod, "main", boom)
    assert mod.run([]) == mod.UNKNOWN
    assert "UNKNOWN" in capsys.readouterr().err


def test_missing_paho_is_a_reason_not_an_exception(monkeypatch):
    mod = _load()
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", None)
    why = mod.publish(_cfg(), "msh/2/json/meshforge/!x", {"type": "text"})
    assert why and "paho" in why


def _probe_world(tmp_path, monkeypatch, *, switch=True, on_publish=None, router_init=None):
    """main() against mocked RNS/LXMF/broker, real config + identity files."""
    import tempfile
    RNS = pytest.importorskip("RNS")  # first: CI's minimal profile has no RNS
    from RNS.vendor import umsgpack
    mod = _load()
    ident = RNS.Identity()
    storage = tmp_path / "storage"
    storage.mkdir()
    id_path = storage / "identity"
    ident.to_file(str(id_path))
    (storage / "peersettings").write_bytes(umsgpack.packb({"display_name": "KH6 Ham"}))
    (tmp_path / "config").write_text("[client]\nrequired_stamp_cost = 8\n")
    own = RNS.Destination.hash(ident, "lxmf", "delivery").hex()
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"mqtt_bridge": {"json_enabled": True},
                                "rns": {"default_lxmf_destination": own}}))
    monkeypatch.setattr(GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(mod, "nomadnet_pids", lambda: ([], 0))
    monkeypatch.setattr(mod, "publish", on_publish or (lambda *a: None))
    rt = tmp_path / "probe-rt"
    rt.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(rt))  # r2: no /tmp leak

    order = []
    dest = MagicMock()
    dest.hash = bytes.fromhex(own)
    dest.ratchets_path = "/tmp/not-nomadnets"

    def _enable(p):
        order.append(("ratchets", p))
        if switch:
            dest.ratchets_path = p
        return True  # what RNS returns even when it kept the old file
    dest.enable_ratchets.side_effect = _enable
    router = MagicMock()
    router.register_delivery_identity.return_value = dest
    router.announce.side_effect = lambda h: order.append(("announce", h))
    reticulum = MagicMock(is_connected_to_shared_instance=True)
    import LXMF
    import utils.rns_init
    import validate_rns_to_mesh as twin

    def _router(**kw):
        if router_init:
            router_init()
        return router
    monkeypatch.setattr(LXMF, "LXMRouter", _router)
    monkeypatch.setattr(utils.rns_init, "open_reticulum", lambda *a, **k: reticulum)
    monkeypatch.setattr(twin, "_build_client_config", lambda d: None)
    monkeypatch.setattr(twin, "_teardown", lambda *a: None)
    argv = ["--identity", str(id_path), "--timeout", "0", "--settle", "0"]
    return mod, argv, router, order, own, storage


def test_the_probe_announces_as_nomadnet_with_its_own_ratchets(tmp_path, monkeypatch):
    # r1: register with NomadNet's name + stamp cost, and switch the delivery
    # destination to NomadNet's ratchet file BEFORE announcing
    mod, argv, router, order, own, storage = _probe_world(tmp_path, monkeypatch)
    assert mod.main(argv) == mod.NOT_ARRIVED
    _, kw = router.register_delivery_identity.call_args
    assert kw == {"display_name": "KH6 Ham", "stamp_cost": 8}
    want = str(storage / "lxmf" / "ratchets" / f"{own}.ratchets")
    assert order == [("ratchets", want), ("announce", bytes.fromhex(own))]


def test_a_ratchet_switch_that_did_not_take_never_announces(tmp_path, monkeypatch, capsys):
    # r2: enable_ratchets() returned True while keeping the TEMP file
    mod, argv, router, order, own, _ = _probe_world(tmp_path, monkeypatch, switch=False)
    assert mod.main(argv) == mod.UNKNOWN
    assert not router.announce.called
    assert "stand-in ratchet" in capsys.readouterr().err


def test_a_signal_during_the_wait_is_unknown_never_zero(tmp_path, monkeypatch):
    # r2: LXMRouter() installs SIGINT/SIGTERM handlers ending in os._exit(0);
    # the probe must replace them AFTER constructing the router
    import signal
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    lxmf_exit = []

    def lxmf_like_init():  # what LXMRouter.__init__ does (LXMRouter.py:290)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *a: lxmf_exit.append("os._exit(0)"))
    try:
        mod, argv, *_ = _probe_world(
            tmp_path, monkeypatch, router_init=lxmf_like_init,
            on_publish=lambda *a: os.kill(os.getpid(), signal.SIGTERM))
        assert mod.run(argv) == mod.UNKNOWN
        assert lxmf_exit == []
    finally:
        for sig, h in saved.items():
            signal.signal(sig, h)


def test_help_is_not_a_failure():
    # r2: --help printed a traceback and exited 2
    mod = _load()
    assert mod.run(["--help"]) == 0


def test_stamp_cost_is_read_the_way_nomadnet_reads_it(tmp_path):
    # r2: ConfigObj, NomadNet's parser — quoted values are values
    pytest.importorskip("RNS")
    from RNS.vendor import umsgpack
    mod = _load()
    (tmp_path / "peersettings").write_bytes(umsgpack.packb({"display_name": "x"}))
    for text, want in (("[client]\nrequired_stamp_cost = '8'\n", 8),
                       ('[client]\nrequired_stamp_cost = "12"\n', 12),
                       ("[client]\nrequired_stamp_cost = 0\n", None),
                       ("[client]\nrequired_stamp_cost = 999\n", 255),
                       ("[node]\n[[client]]\nrequired_stamp_cost = 8\n", None)):
        (tmp_path / "config").write_text(text)
        shown, why = mod.nomadnet_presentation(tmp_path, tmp_path / "config", "ab" * 16)
        assert why is None and shown[1] == want, (text, shown, why)


def _child(tmp_path, body: str) -> list[str]:
    f = tmp_path / f"child_{abs(hash(body))}.py"
    f.write_text("import os, sys, time\n" + body + "\n")
    return [sys.executable, str(f)]


@pytest.mark.parametrize("body,want", [
    # r3: RNS's own handlers end in os._exit(0) with NO verdict — UNKNOWN
    ("os._exit(0)", 2),
    # a printed verdict is the measurement, whatever exit RNS forces after it
    ("print('MF-PROBE-VERDICT 1', flush=True); os._exit(0)", 1),
    ("print('MF-PROBE-VERDICT 0', flush=True); os._exit(0)", 0),
    ("print('MF-PROBE-VERDICT 3', flush=True); os._exit(3)", 3),
    ("print('MF-PROBE-VERDICT 01', flush=True); os._exit(0)", 2),  # malformed
    ("print('ARRIVED — but no marker', flush=True); os._exit(0)", 2),
    ("raise SystemExit(0)", 2),
])
def test_the_supervisor_returns_only_a_printed_verdict(tmp_path, body, want):
    mod = _load()
    assert mod.supervise([], cmd=_child(tmp_path, body)) == want


def test_a_signal_to_the_supervisor_is_unknown(tmp_path):
    import signal
    import threading
    mod = _load()
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        cmd = _child(tmp_path, "time.sleep(30); print('MF-PROBE-VERDICT 0', flush=True)")
        assert mod.supervise([], cmd=cmd, grace=5) == mod.UNKNOWN
    finally:
        for s, h in saved.items():
            signal.signal(s, h)


def test_the_supervisor_never_imports_rns(tmp_path):
    # the whole seam: nothing in the SUPERVISING process can os._exit(0).
    # Measured in a fresh interpreter: after a full supervise() round, RNS and
    # LXMF are not in its sys.modules.
    child = _child(tmp_path, "print('MF-PROBE-VERDICT 1', flush=True); os._exit(0)")
    drv = tmp_path / "drv.py"
    drv.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('p', {str(SCRIPT)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"code = m.supervise([], cmd={child!r})\n"
        "print('CODE', code, 'RNS' in sys.modules, 'LXMF' in sys.modules)\n")
    p = subprocess.run([sys.executable, str(drv)], capture_output=True, text=True,
                       timeout=60, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    assert "CODE 1 False False" in p.stdout, (p.stdout, p.stderr[-300:])


def test_the_first_marker_is_the_measured_verdict(tmp_path):
    # drill 46828282322: the decision is printed BEFORE teardown; anything a
    # dying teardown prints after it cannot overwrite it
    mod = _load()
    body = ("print('MF-PROBE-VERDICT 0', flush=True); "
            "print('MF-PROBE-VERDICT 2', flush=True); os._exit(0)")
    assert mod.supervise([], cmd=_child(tmp_path, body)) == 0


def test_main_prints_the_marker_once_at_the_decision(tmp_path, monkeypatch, capsys):
    mod = _load()
    monkeypatch.setenv(mod.CHILD_ENV, "1")
    monkeypatch.setattr(GatewayConfig, "get_config_path",
                        classmethod(lambda cls: tmp_path / "gateway.json"))
    assert mod.run([]) == mod.UNKNOWN  # no config: decided inside main()
    out = capsys.readouterr().out
    assert out.count("MF-PROBE-VERDICT") == 1 and "MF-PROBE-VERDICT 2" in out


def test_the_arrival_marker_is_printed_before_teardown(tmp_path, monkeypatch, capsys):
    # the measured ARRIVED reaches stdout before _teardown runs (teardown may
    # end the process in os._exit(0) — RNS LocalInterface)
    mod, argv, router, order, own, _ = _probe_world(tmp_path, monkeypatch)
    import validate_rns_to_mesh as twin
    monkeypatch.setenv(mod.CHILD_ENV, "1")
    seen = []
    monkeypatch.setattr(twin, "_teardown",
                        lambda *a: seen.append(capsys.readouterr().out))
    router.register_delivery_callback.side_effect = lambda cb: setattr(router, "_cb", cb)

    def deliver(*a):
        msg = MagicMock()
        msg.content = f"{mod.PROBE_PREFIX} {argv_nonce[0]}".encode()
        router._cb(msg)
    argv_nonce = []
    real_plan = mod.probe_plan

    def plan(cfg, nonce):
        argv_nonce.append(nonce)
        return real_plan(cfg, nonce)
    monkeypatch.setattr(mod, "probe_plan", plan)
    monkeypatch.setattr(mod, "publish", lambda *a: deliver() or None)
    assert mod.main(argv[:-4] + ["--timeout", "5", "--settle", "0"]) == mod.ARRIVED
    assert seen and "MF-PROBE-VERDICT 0" in seen[0]
