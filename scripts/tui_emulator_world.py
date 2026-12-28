"""A lived-in box for the menu emulator: nodes, channels, saved files.

An empty box leaves about a quarter of the menus shut: they need something to
list. Everything here is saved by the app's OWN writers, so a format cannot
drift from the real one. What a command prints is kept in the shape the real
one prints. Every name, id and place is made up.
"""
import io
import json
import tarfile
import time
from pathlib import Path

#: Ports that answer on this box: meshtasticd (API, web server) and the map.
OPEN_PORTS = {4403, 9443, 5000}

_NODES = [  # as the meshtastic library's nodeDB holds them
    {"num": 0x0000A001, "user": {"id": "!0000a001", "longName": "Test Base", "shortName": "BASE",
                                 "hwModel": "PORTDUINO", "role": "CLIENT"},
     "position": {"latitude": 10.5, "longitude": 20.5, "altitude": 12},
     "deviceMetrics": {"batteryLevel": 101, "voltage": 4.2, "channelUtilization": 3.1},
     "snr": 6.25, "hopsAway": 0, "isFavorite": True},
    {"num": 0x0000A002, "user": {"id": "!0000a002", "longName": "Test Hill \u014d", "shortName": "HILL",
                                 "hwModel": "RAK4631", "role": "ROUTER"},
     "snr": -12.0, "hopsAway": 2},
    {"num": 0x0000A003, "user": {"id": "!0000a003"}},      # heard, never named
]

_INFO = """Connected to radio

Owner: Test Base (BASE)
Channels:
  Index 0: PRIMARY psk=default { "psk": "AQ==", "name": "", "channelNum": 0 }
  Index 1: SECONDARY psk=secret { "psk": "", "name": "Test", "channelNum": 0 }
"""


def answer(argv):
    """(exit code, output) for a command on this box, or None for the default."""
    if isinstance(argv, str):
        argv = argv.split()
    argv = [str(a) for a in argv]
    name, rest = argv[0].rsplit("/", 1)[-1], argv[1:]
    if name == "sudo":
        rest = [a for a in rest if a != "-n"]
        return answer(rest) if rest else None
    if name == "meshtastic" and "--info" in rest:
        return 0, _INFO
    if name == "systemctl":
        if "is-active" in rest:
            return 0, "active\n"
        if "is-enabled" in rest:
            return 0, "enabled\n"
        if "show" in rest and not any(a == "--value" for a in rest):
            return 0, "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=4242\n"
    if name == "python3" and any(a.endswith("fleet_power.py") for a in rest) and "members" in rest:
        return 0, "test-box-1\ntest-box-2\n"
    return None


def seed(home, repo):
    """Fill ``home`` the way using the app would. Returns what could not be made."""
    home, problems = Path(home), []

    def step(name, fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - each is reported by name
            problems.append(f"{name}: {type(e).__name__}: {e}")

    for name, fn in (("nodes", _nodes), ("node inventory", _inventory), ("MQTT nodes", _mqtt),
                     ("webhooks", _webhooks), ("backups", _backups), ("sweeps", _sweeps),
                     ("captures", _captures), ("logs", lambda h: _logs(h)),
                     ("fleet backups", _fleet_backups)):
        step(name, lambda: fn(home))
    step("rules", lambda: _rules(home, Path(repo)))
    return problems


def _heard(node):
    return {**node, "lastHeard": int(time.time()) - 60}


def _nodes(_home):
    from gateway.node_models import UnifiedNode
    from gateway.node_tracker import get_node_tracker
    t = get_node_tracker()
    for i, n in enumerate(_NODES):
        t.add_node(UnifiedNode.from_meshtastic(_heard(n), is_local=i == 0))
    t.add_node(UnifiedNode.from_rns(bytes(range(16)), name="Test RNS"))
    t._save_cache()


def _inventory(_home):
    from utils.node_inventory import NodeInventory
    inv = NodeInventory()
    for n in _NODES:
        u = n["user"]
        inv.update_node(u["id"], long_name=u.get("longName", ""), short_name=u.get("shortName", ""))
    inv._save(force=True)


def _mqtt(_home):
    from datetime import datetime
    from monitoring._mqtt_types import MQTTNode
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    s = MQTTNodelessSubscriber(config={"broker": "localhost", "port": 1883})
    for i, n in enumerate(_NODES[:2]):
        s._nodes[n["user"]["id"]] = MQTTNode(
            node_id=n["user"]["id"], long_name=n["user"]["longName"], latitude=10.5 + i,
            longitude=20.5, snr=0.0, last_heard=time.time() - 60, last_seen=datetime.now())
    s._persist_map_cache()


def _webhooks(_home):
    from utils.webhooks import WebhookEndpoint, get_webhook_manager
    get_webhook_manager().add_endpoint(WebhookEndpoint(url="https://example.invalid/hook", name="Test"))


def _backups(_home):
    from commands.device_backup import BackupMetadata, DeviceBackup, get_backup_dir
    b = DeviceBackup(BackupMetadata("test_1", "2026-12-28T09:00:00", "!0000a001", "Test Base",
                                    "2.7.15", "PORTDUINO", "full"),
                     config={}, channels=[], owner={"longName": "Test Base"})
    (get_backup_dir() / "test_1.json").write_text(json.dumps(b.to_dict()))


def _sweeps(_home):
    from types import SimpleNamespace as NS
    from handlers.nanovna import NanoVNAHandler
    pts = [NS(frequency_hz=902_000_000 + i * 1_000_000, s11_real=0.1, s11_imag=0.05) for i in range(5)]
    ok, why = NanoVNAHandler()._save_baseline("test", NS(device_info="NanoVNA-H", points=pts))
    if not ok:
        raise RuntimeError(why)


def _captures(_home):
    from monitoring.traffic_inspector import get_traffic_inspector
    t = get_traffic_inspector()
    for i in range(3):
        t.capture(b"\x01\x02\x03", {"from": 0xA001, "to": 0xFFFFFFFF, "id": 100 + i, "channel": 0,
                                    "hopLimit": 3, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "test"}})


def _logs(home):
    d = home / ".config" / "meshforge" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    for day in ("20261227", "20261228"):
        (d / f"meshforge_{day}.log").write_text("2026-12-28 09:00:00 INFO test: started\n")
    n = home / ".nomadnetwork"
    n.mkdir(exist_ok=True)
    (n / "logfile").write_text("[2026-12-28 09:00:00] started\n")


def _fleet_backups(home):
    d = home / ".meshforge-fleet-backups" / "test-box-1"
    d.mkdir(parents=True)
    good = d / "test-box-1_20261227.tar.gz"
    with tarfile.open(good, "w:gz") as t:
        info = tarfile.TarInfo("manifest.json")
        info.size = 2
        t.addfile(info, io.BytesIO(b"{}"))
    # and one whose copy was cut off, which is what Verify is for
    (d / "test-box-1_20261228.tar.gz").write_bytes(good.read_bytes()[:40])


def _rules(home, repo):
    from mini_dudeai.candidate import seed_rules_path
    (home / "mini_dudeai_rules.json").write_text(Path(seed_rules_path(str(repo), "fleet_gateway")).read_text())
