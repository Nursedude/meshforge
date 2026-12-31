#!/usr/bin/env python3
"""Prove a mesh text crosses the gateway into RNS and ARRIVES over LXMF.

REL-1 step 2 / 1.0 gate 5 (mesh→RNS leg). The twin of
``validate_rns_to_mesh.py``. Where a clean gateway log is not proof (#34:
green logs, 0 RX), this measures the domain END:

  1. read ``~/.config/meshforge/gateway.json`` with the gateway's own loader
     (a MISSING file is UNKNOWN, never "defaults");
  2. REFUSE while NomadNet is running — this probe receives AS the NomadNet
     identity (the gateway's ``default_lxmf_destination``), and two live
     endpoints for one destination would split delivery;
  3. load that identity (the private key is used in-process only; nothing
     but destination hashes is ever printed) and REFUSE unless its LXMF
     address is the gateway's destination;
  4. join the local rnsd through ``open_reticulum()`` (MF019), register the
     destination and announce it EXACTLY as NomadNet would — its display
     name, its stamp cost, and ITS ratchet file (review r1: a fresh ratchet
     from a temp store would be announced network-wide and then deleted, so
     peers would encrypt to a key nobody holds; a stand-in name would rename
     the operator's node). Anything unreadable there is UNKNOWN, never a
     substitute announce;
  5. publish ONE meshtasticd-shaped JSON text with a fresh nonce to the local
     broker, on the topic shape the gateway subscribes to;
  6. wait for an LXMF message carrying that nonce.

Two processes (review r3): the script you run SUPERVISES a child that does
all of the above and prints its verdict as a marker line; the supervisor never
imports RNS, so an RNS/LXMF os._exit(0) in the child (their signal handlers,
a lost shared instance) can only ever read as UNKNOWN, never as ARRIVED.

Exit: 0 ARRIVED (measured) · 1 NOT ARRIVED within --timeout · 2 UNKNOWN
(could not set up the check — config, deps, rnsd, broker) · 3 REFUSED
(NomadNet running, or the identity is not the gateway's destination).

``--in-nomadnet`` ends in software we did not write: NomadNet stays RUNNING
and the message must land in its own storage/conversations. This probe then
never joins Reticulum. The default mode receives with OUR Reticulum, so it
cannot show that a stock NomadNet does not hear the gateway.

Usage:
    python3 scripts/validate_mesh_to_rns.py [--timeout 60] [--in-nomadnet]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_THIS_DIR.parent / "src"))
sys.path.insert(0, str(_THIS_DIR))

ARRIVED, NOT_ARRIVED, UNKNOWN, REFUSED = 0, 1, 2, 3
VERDICT_MARK = "MF-PROBE-VERDICT"
CHILD_ENV = "MF_MESH_TO_RNS_CHILD"
PROBE_PREFIX = "mf-probe mesh-to-rns"
# A node number no radio uses: the synthetic originator. Never 0 or
# 0xFFFFFFFF (broadcast); the gateway attributes by `from`.
PROBE_NODE = 0x4D465052  # "MFPR"


def _runs_nomadnet(argv: list[str]) -> bool:
    """argv[0] is nomadnet, or an interpreter running it (`python3 …/nomadnet`,
    `python3 -m nomadnet`) — never a later word (`man nomadnet`, `pgrep
    nomadnet`, a tmux session NAMED nomadnet)."""
    if not argv:
        return False
    if os.path.basename(argv[0]) == "nomadnet":
        return True
    if os.path.basename(argv[0]).startswith("python") and len(argv) > 1:
        # nomadnet_wrapper.py: how our own user unit starts it (install_nomadnet.sh)
        if os.path.basename(argv[1]) in ("nomadnet", "nomadnet_wrapper.py"):
            return True
        if argv[1] == "-m" and len(argv) > 2 and argv[2] == "nomadnet":
            return True
    return False


def nomadnet_pids(proc: Path = Path("/proc")) -> tuple[list[int], int]:
    """(PIDs running NomadNet, how many processes could not be read).

    Measured from /proc, not from a unit state: NomadNet runs under tmux, a
    user unit or by hand, and every one of those holds the destination. An
    unreadable cmdline is counted, never read as "not NomadNet" (hfm #2).
    """
    me = os.getpid()
    found, unreadable = [], 0
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except FileNotFoundError:
            continue  # exited between listing and reading
        except OSError:
            unreadable += 1
            continue
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        if _runs_nomadnet(argv):
            found.append(int(entry.name))
    return found, unreadable


def nomadnet_presentation(storage: Path, config: Path, dest_hex: str):
    """((display_name, stamp_cost, ratchet_path), None) or (None, reason).

    What NomadNet itself announces (nomadnet/NomadNetworkApp.py: display name
    from storage/peersettings, stamp cost from [client] required_stamp_cost,
    LXMF store at storage/lxmf → ratchets/<hash>.ratchets).
    """
    from RNS.vendor import umsgpack

    settings = storage / "peersettings"
    try:
        name = umsgpack.unpackb(settings.read_bytes()).get("display_name")
    except (OSError, ValueError, AttributeError, umsgpack.UnpackException) as e:
        return None, f"cannot read NomadNet's display name ({settings}): {e}"
    if not isinstance(name, str) or not name:
        return None, f"NomadNet's peersettings has no display_name ({settings})"
    # NomadNet's own parser and rule (NomadNetworkApp: [client]
    # required_stamp_cost; "none" or <= 0 → None; capped at 255) — r2: a
    # hand parser disagreed on quoted values and nested sections
    from RNS.vendor.configobj import ConfigObj

    cost = None
    if config.exists():
        try:
            client = ConfigObj(str(config)).get("client")
            if client is not None and "required_stamp_cost" in client:
                if str(client["required_stamp_cost"]).lower() != "none":
                    v = client.as_int("required_stamp_cost")
                    cost = min(v, 255) if v > 0 else None
        except Exception as e:  # noqa: BLE001 — any parse failure is "cannot read"
            return None, f"cannot read NomadNet's stamp cost ({config}): {e}"
    ratchets = storage / "lxmf" / "ratchets" / f"{dest_hex}.ratchets"
    return (name, cost, ratchets), None


def probe_plan(cfg, nonce: str) -> dict:
    """Topic + payload the gateway must accept, from ITS config.

    Region-less topic shape (`{root}/2/json/{channel}/!node`) — the gateway
    subscribes to it whatever its region (tests pin this against the real
    subscribe() calls). Broadcast on the configured channel index.
    """
    mq = cfg.mqtt_bridge
    node = f"!{PROBE_NODE:08x}"
    text = f"{PROBE_PREFIX} {nonce}"
    payload = {
        "type": "text",
        "channel": int(cfg.meshtastic.channel),
        "from": PROBE_NODE,
        "sender": node,
        "to": 0xFFFFFFFF,
        "id": int.from_bytes(secrets.token_bytes(4), "big") | 1,
        "payload": {"text": text},
    }
    return {
        "topic": f"{mq.root_topic}/2/json/{mq.channel}/{node}",
        "payload": payload,
        "text": text,
        # one address or a list; this box's own is looked for in main()
        "dests": [d.strip().lower() for d in cfg.rns.get_lxmf_destinations()],
    }


def load_gateway_config():
    """(cfg, None) or (None, reason) — never defaults for a missing file."""
    from gateway.config import GatewayConfig

    path = GatewayConfig.get_config_path()
    if not path.exists():
        return None, f"no gateway config at {path} — run scripts/configure_gateway.sh"
    cfg = GatewayConfig.load()
    if cfg.load_error:
        return None, f"gateway config unreadable ({path}): {cfg.load_error}"
    if not cfg.mqtt_bridge.json_enabled:
        return None, "mqtt_bridge.json_enabled is false — the gateway reads no JSON texts"
    # the gateway builds its MQTT reader only here (rns_bridge.py); any other
    # mode has nobody on the topic, and "NOT ARRIVED" would be a verdict
    # about a path that does not exist (review r1)
    if cfg.bridge_mode != "mqtt_bridge" or not cfg.rns_bridge_enabled:
        return None, (f"this gateway runs no MQTT→RNS leg (bridge_mode="
                      f"{cfg.bridge_mode!r}, rns_bridge_enabled={cfg.rns_bridge_enabled})")
    return cfg, None


def publish(cfg, topic: str, payload: dict) -> str | None:
    """Publish once; None on success, else the reason."""
    try:
        import paho.mqtt.client as mqtt
    except ImportError as e:
        return f"paho-mqtt not importable ({e}) — install requirements/mqtt.txt"

    mq = cfg.mqtt_bridge
    client = None
    try:
        kwargs = {"client_id": f"mf-probe-{secrets.token_hex(3)}",
                  "protocol": mqtt.MQTTv311}
        if hasattr(mqtt, "CallbackAPIVersion"):  # paho >= 2: publish-only, v2 is safe
            kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
        client = mqtt.Client(**kwargs)
        if mq.username:
            client.username_pw_set(mq.username, mq.password or None)
        if mq.use_tls:
            client.tls_set()
        client.connect(mq.broker, int(mq.port), keepalive=30)
        client.loop_start()
        info = client.publish(topic, json.dumps(payload), qos=1)
        info.wait_for_publish(timeout=10)
        if not info.is_published():
            return f"broker {mq.broker}:{mq.port} did not acknowledge the publish"
        return None
    except (OSError, ValueError, RuntimeError) as e:
        return f"broker {mq.broker}:{mq.port}: {e}"
    finally:
        try:
            if client is None:
                raise RuntimeError("no client")
            client.loop_stop()
            client.disconnect()
        except Exception:  # teardown only; the verdict is already decided
            pass


def nomadnet_dir() -> Path:
    """The folder the user's NomadNet really uses (one reader of its order)."""
    from nomadnet_stamp_cost import config_path
    from utils.paths import get_real_user_home
    return config_path(get_real_user_home()).parent


def nonce_in_conversations(conversations: Path, nonce: str) -> tuple[bool, int]:
    """(a stored message carries the nonce, how many places could not be read).

    os.scandir, not glob: glob skips a folder it may not open in silence, and
    "not there" would then mean "could not look" (review 2026-12-29).
    """
    unreadable = 0
    needle = nonce.encode()
    try:
        with os.scandir(conversations) as it:
            folders = [e.path for e in it if e.is_dir()]
    except OSError:
        return False, 1
    for folder in folders:
        try:
            with os.scandir(folder) as it:
                # .tmp.: NomadNet has not finished writing it
                files = [e.path for e in it if e.is_file() and ".tmp." not in e.name]
        except FileNotFoundError:
            continue  # deleted while we looked
        except OSError:
            unreadable += 1
            continue
        for f in files:
            try:
                if needle in Path(f).read_bytes():
                    return True, unreadable
            except FileNotFoundError:
                continue
            except OSError:
                unreadable += 1
    return False, unreadable


def await_in_nomadnet(cfg, plan: dict, nonce: str, storage: Path, timeout: float,
                      poll: float = 1.0) -> int:
    """Publish once; the verdict comes from what the running NomadNet stored."""
    conversations = storage / "conversations"
    if not conversations.is_dir():
        print(f"UNKNOWN — no NomadNet conversations at {conversations}", file=sys.stderr)
        return UNKNOWN
    why = publish(cfg, plan["topic"], plan["payload"])
    if why:
        print(f"UNKNOWN — {why}", file=sys.stderr)
        return UNKNOWN
    print(f"published on {plan['topic']} (nonce {nonce}); watching the running "
          f"NomadNet for {timeout:.0f}s")
    start = time.monotonic()
    while True:
        found, unreadable = nonce_in_conversations(conversations, nonce)
        if found:
            print(f"ARRIVED — nonce {nonce} is in the running NomadNet "
                  f"after {time.monotonic() - start:.0f}s")
            return ARRIVED
        if time.monotonic() - start >= timeout:
            break
        time.sleep(poll)
    if unreadable or not nomadnet_pids()[0]:
        print(f"UNKNOWN — {unreadable} stored message(s) unreadable, or NomadNet "
              "stopped during the check", file=sys.stderr)
        return UNKNOWN
    print(f"NOT ARRIVED — nonce {nonce} is not in the running NomadNet after "
          f"{timeout:.0f}s. Check: bash scripts/install_nomadnet.sh --check",
          file=sys.stderr)
    return NOT_ARRIVED


_VERDICT_SENT = False


def _verdict(code: int) -> int:
    """Print the machine verdict ONCE, at the moment it is decided — before
    teardown (drill 46828282322, trixie: ARRIVED was measured, then teardown
    ended the child in os._exit(0) before a marker printed after run()
    returned; the supervisor rightly said UNKNOWN and a real measurement was
    lost). Only the child prints it (supervise() reads it)."""
    global _VERDICT_SENT
    if not _VERDICT_SENT and os.environ.get(CHILD_ENV) == "1":
        _VERDICT_SENT = True
        print(f"{VERDICT_MARK} {code}", flush=True)
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=float, default=60.0,
                    help="seconds to wait for arrival after the publish (default 60)")
    ap.add_argument("--identity", default=None,
                    help="NomadNet identity file (default ~/.nomadnetwork/storage/identity)")
    ap.add_argument("--nomadnet-config", default=None,
                    help="NomadNet config file (default: beside the identity's storage dir)")
    ap.add_argument("--settle", type=float, default=3.0,
                    help="seconds between our announce and the publish (default 3)")
    ap.add_argument("--in-nomadnet", action="store_true",
                    help="leave NomadNet running and look for the message in ITS storage")
    args = ap.parse_args(argv)

    cfg, why = load_gateway_config()
    if cfg is None:
        print(f"UNKNOWN — {why}", file=sys.stderr)
        return _verdict(UNKNOWN)
    pids, unreadable = nomadnet_pids()
    if unreadable:
        print(f"UNKNOWN — {unreadable} process(es) could not be read; NomadNet may "
              "be among them (run as the user who runs NomadNet)", file=sys.stderr)
        return _verdict(UNKNOWN)
    if args.in_nomadnet and not pids:
        print("UNKNOWN — NomadNet is not running; --in-nomadnet needs it running",
              file=sys.stderr)
        return _verdict(UNKNOWN)
    if pids and not args.in_nomadnet:
        print(f"REFUSED — NomadNet is running (pid {', '.join(map(str, pids))}); "
              "this probe receives as its identity. Stop NomadNet, re-run, "
              "start it again.", file=sys.stderr)
        return _verdict(REFUSED)
    nonce = secrets.token_hex(6)
    plan = probe_plan(cfg, nonce)
    if not any(len(d) == 32 for d in plan["dests"]):
        print("UNKNOWN — gateway.json has no rns.default_lxmf_destination "
              "(32 hex); run scripts/configure_gateway.sh", file=sys.stderr)
        return _verdict(UNKNOWN)
    try:
        import RNS
        import LXMF
    except ImportError as e:
        print(f"UNKNOWN — {e} (install requirements/rns.txt)", file=sys.stderr)
        return _verdict(UNKNOWN)
    id_path = Path(args.identity) if args.identity else (
        nomadnet_dir() / "storage" / "identity")
    if not id_path.exists():
        print(f"UNKNOWN — no NomadNet identity at {id_path} "
              "(start NomadNet once: scripts/install_nomadnet.sh)", file=sys.stderr)
        return _verdict(UNKNOWN)
    identity = RNS.Identity.from_file(str(id_path))
    if identity is None:
        print(f"UNKNOWN — could not load the identity at {id_path}", file=sys.stderr)
        return _verdict(UNKNOWN)
    own_hex = RNS.Destination.hash(identity, "lxmf", "delivery").hex()
    if own_hex not in plan["dests"]:
        print(f"REFUSED — the gateway delivers to {', '.join(plan['dests'])}, this identity "
              f"is {own_hex}; re-run scripts/configure_gateway.sh", file=sys.stderr)
        return _verdict(REFUSED)
    nn_storage = id_path.parent
    if args.in_nomadnet:
        return _verdict(await_in_nomadnet(cfg, plan, nonce, nn_storage,
                                          max(0.0, args.timeout)))
    nn_config = (Path(args.nomadnet_config) if args.nomadnet_config
                 else nn_storage.parent / "config")
    shown, why = nomadnet_presentation(nn_storage, nn_config, own_hex)
    if shown is None:
        print(f"UNKNOWN — {why}; refusing to announce NomadNet's address as anything "
              "other than NomadNet", file=sys.stderr)
        return _verdict(UNKNOWN)
    display_name, stamp_cost, ratchet_path = shown

    global _STARTED
    _STARTED = True
    import tempfile
    import validate_rns_to_mesh as twin  # ONE client config + teardown for both probes

    tmpdir = Path(tempfile.mkdtemp(prefix="meshforge_mesh_to_rns_"))
    twin._TMPDIR = tmpdir
    reticulum = router = None
    got = threading.Event()
    try:
        twin._build_client_config(tmpdir)
        from utils.rns_init import open_reticulum
        try:
            reticulum = open_reticulum(str(tmpdir), loglevel=2)
        except Exception as e:  # noqa: BLE001 — any init failure is UNKNOWN
            print(f"UNKNOWN — RNS init failed: {e}", file=sys.stderr)
            return _verdict(UNKNOWN)
        if reticulum is None:
            print("UNKNOWN — rnsd unavailable or degraded "
                  "(check `systemctl status rnsd`)", file=sys.stderr)
            return _verdict(UNKNOWN)
        if not getattr(reticulum, "is_connected_to_shared_instance", False):
            print("UNKNOWN — not connected to the local rnsd as a shared-instance "
                  "client; the gateway could not reach this probe", file=sys.stderr)
            return _verdict(UNKNOWN)
        storage = tmpdir / "lxmf"
        storage.mkdir(parents=True, exist_ok=True)
        router = LXMF.LXMRouter(storagepath=str(storage))
        # LXMRouter() installs SIGINT/SIGTERM handlers that end in RNS.exit(0)
        # = os._exit(0) = "ARRIVED" (r2: Ctrl-C during the wait read as 0).
        # Ours turn a signal into an exception, which teardown + run() map to
        # UNKNOWN.
        _install_signal_guard()

        def _on_message(message):
            try:
                content = message.content
                text = content.decode("utf-8", "replace") if isinstance(content, bytes) \
                    else str(content)
            except Exception:  # a malformed message is not ours
                return
            if nonce in text:
                got.set()

        router.register_delivery_callback(_on_message)
        dest = router.register_delivery_identity(identity, display_name=display_name,
                                                 stamp_cost=stamp_cost)
        # NomadNet's OWN ratchet file: a rotation lands where NomadNet reads it
        ratchet_path.parent.mkdir(parents=True, exist_ok=True)
        dest.enable_ratchets(str(ratchet_path))
        # enable_ratchets() returns True even when it silently kept the temp
        # file (r2: a valid-msgpack file without signature/ratchets); only
        # ratchets_path proves the switch
        if getattr(dest, "ratchets_path", None) != str(ratchet_path):
            print(f"UNKNOWN — could not switch to NomadNet's ratchets at "
                  f"{ratchet_path}; refusing to announce a stand-in ratchet",
                  file=sys.stderr)
            return _verdict(UNKNOWN)
        print(f"receiving as {dest.hash.hex()} (the gateway's destination), "
              "announced as NomadNet")
        router.announce(dest.hash)
        time.sleep(max(0.0, args.settle))

        why = publish(cfg, plan["topic"], plan["payload"])
        if why:
            print(f"UNKNOWN — {why}", file=sys.stderr)
            return _verdict(UNKNOWN)
        print(f"published on {plan['topic']} (nonce {nonce}); waiting {args.timeout:.0f}s")

        if got.wait(timeout=max(0.0, args.timeout)):
            print(f"ARRIVED — nonce {nonce} came back over LXMF")
            return _verdict(ARRIVED)
        print(f"NOT ARRIVED — nonce {nonce} did not arrive in {args.timeout:.0f}s. "
              "Check: journalctl -u meshforge-gateway (a 'Bridge Mesh→RNS' line?), "
              "docs/GATEWAY_DEPLOYMENT.md 'Green-but-dead'", file=sys.stderr)
        return _verdict(NOT_ARRIVED)
    finally:
        twin._teardown(RNS, reticulum, router, tmpdir)


_STARTED = False  # set once the probe touches RNS; see run()


def _interrupted(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def _install_signal_guard() -> None:
    import signal
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _interrupted)


def run(argv=None) -> int:
    """main() with ANY escape mapped to UNKNOWN: an exception that left here
    would end in RNS's atexit os._exit(0) — exit 0 is ARRIVED (review r1)."""
    try:
        return main(argv)
    except SystemExit as e:
        # argparse (--help / a bad flag) before anything ran: its own code.
        # After RNS started, no SystemExit is a verdict.
        if not _STARTED and isinstance(e.code, int):
            return _verdict(e.code) if e.code in (0, 1, 2, 3) else e.code
        print("UNKNOWN — the probe exited before a verdict", file=sys.stderr)
        return _verdict(UNKNOWN)
    except BaseException:  # noqa: BLE001 — every escape is a non-verdict
        import traceback
        traceback.print_exc()
        print("UNKNOWN — the probe failed before a verdict (traceback above)",
              file=sys.stderr)
        return _verdict(UNKNOWN)


def verdict_from(output: str) -> int:
    """The code the child MEASURED, or UNKNOWN when it printed none."""
    for line in output.splitlines():  # the first marker = the decision
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] == VERDICT_MARK and parts[1] in ("0", "1", "2", "3"):
            return int(parts[1])
    return UNKNOWN


def supervise(argv=None, cmd=None, grace: float = 30.0) -> int:
    """Run the probe in a CHILD and return only the verdict it printed.

    The seam (review r3, the same defect kind a third time): RNS.Reticulum()
    (r3), LXMRouter() (r2), an exception reaching RNS's atexit (r1) and
    LocalInterface teardown on a lost rnsd each end the process in
    os._exit(0) — every one read as ARRIVED. Guarding door by door kept
    missing doors. This process never imports RNS, so nothing can rewrite
    ITS exit code; the child prints `MF-PROBE-VERDICT <code>` only after
    main() returned, and a child that ends any other way is UNKNOWN.
    """
    import signal
    import subprocess

    argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in argv or "--help" in argv:
        return run(argv)  # argparse prints and returns 0; no RNS touched
    cmd = cmd or [sys.executable, str(Path(__file__).resolve())]
    env = dict(os.environ, **{CHILD_ENV: "1"})
    child = subprocess.Popen(cmd + argv, env=env, stdout=subprocess.PIPE,
                             stderr=None, text=True, errors="replace")
    out: list[str] = []

    def _pump():
        for line in child.stdout:
            out.append(line)
            if not line.startswith(VERDICT_MARK):
                sys.stdout.write(line)
                sys.stdout.flush()
    pump = threading.Thread(target=_pump, daemon=True)
    pump.start()

    def _forward(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _forward)
    try:
        child.wait()
    except KeyboardInterrupt:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        pump.join(timeout=5)
        print("UNKNOWN — interrupted before a verdict", file=sys.stderr)
        return UNKNOWN
    pump.join(timeout=5)
    code = verdict_from("".join(out))
    if code == UNKNOWN and VERDICT_MARK not in "".join(out):
        print(f"UNKNOWN — the probe ended (rc={child.returncode}) without a verdict",
              file=sys.stderr)
    return code


if __name__ == "__main__" and os.environ.get(CHILD_ENV) != "1":
    sys.exit(supervise())

if __name__ == "__main__":
    _code = run()
    # The CHILD: print the measured verdict for supervise(), then leave via
    # os._exit — NOT sys.exit(): RNS's atexit handler ends in os._exit(0)
    # (the twin measured that, validate_rns_to_mesh __main__, 2026-09-17).
    _verdict(_code)  # no-op when main() already printed it at the decision
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.flush()
        except Exception:  # noqa: BLE001
            pass
    try:
        import shutil
        import validate_rns_to_mesh as _twin
        if _twin._TMPDIR is not None:
            shutil.rmtree(_twin._TMPDIR, ignore_errors=True)
    except ImportError:
        pass
    os._exit(_code)
