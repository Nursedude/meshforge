#!/usr/bin/env python3
"""Prove a message written in NomadNet reaches the mesh side of the gateway.

The other direction of validate_mesh_to_rns.py. Stop NomadNet first, run this as
the user who runs NomadNet, start it again after:

    systemctl --user stop nomadnet
    python3 scripts/validate_nomadnet_reply.py
    systemctl --user start nomadnet

It SENDS one line on the gateway's mesh channel: everybody there reads it.

  1. NomadNet itself, headless, on its own Python and its own Reticulum, writes to
     this box's gateway with NomadNet's own send().
  2. This process listens on the local broker, where the RADIO reports each packet
     it sends. The gateway never writes there in JSON, so only the radio's own
     report counts, never a line in a log of ours.

What it does not show: that it went on the air, or that another radio heard it. The
radio reports a packet when it takes it for sending; the rest takes a second radio.
The line stays in NomadNet's conversation with the gateway.

Exit: 0 ARRIVED at the radio / 1 NOT ARRIVED in --timeout / 2 UNKNOWN, the check
could not run / 3 REFUSED, NomadNet is running.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

ARRIVED, NOT_ARRIVED, UNKNOWN, REFUSED = 0, 1, 2, 3
PREFIX = "mf-probe nomadnet-to-mesh"
SENT_MARK = "MF-REPLY"            # child: "MF-REPLY handed" / "MF-REPLY delivered" / ...


# --- the child: runs on NOMADNET's Python, where none of our code is importable ---

def as_nomadnet(gateway: str, text: str, rnsconfig: str, wait_s: float) -> None:
    """Start the real NomadNet headless and use its own Conversation.send()."""
    import nomadnet
    from LXMF import LXMessage
    from nomadnet.Conversation import Conversation
    from nomadnet.NomadNetworkApp import NomadNetworkApp

    def say(word: str) -> None:
        print(f"{SENT_MARK} {word}", flush=True)

    def write() -> None:
        end = time.monotonic() + wait_s
        chat = message = None
        try:
            while time.monotonic() < end:
                time.sleep(1)
                app = NomadNetworkApp._shared_instance
                if app is None or not hasattr(app, "lxmf_destination"):
                    continue
                if chat is None:
                    chat = Conversation(gateway, app, initiator=True)
                if message is None:
                    # False = no path yet; send() asks the network for one itself
                    if chat.send(text):
                        say("handed")
                        message = chat.messages[-1]
                    continue
                message.load()  # from the file NomadNet updates when it hears back
                state = getattr(message.lxm, "state", None)
                if state in (LXMessage.DELIVERED, LXMessage.FAILED):
                    say("delivered" if state == LXMessage.DELIVERED else "failed")
                    break
            else:
                say("no-path" if message is None else "not-confirmed")
        except Exception as e:  # noqa: BLE001 - the parent must hear of it
            say(f"error {type(e).__name__}: {e}")
        sys.stdout.flush()
        os._exit(0)             # the verdict is never this exit code

    threading.Thread(target=write, daemon=True).start()
    nomadnet.NomadNetworkApp(rnsconfigdir=rnsconfig or None, daemon=True, force_console=True)
    while True:
        time.sleep(1)


# --- the parent -------------------------------------------------------------------

def radio_sent(topic: str, payload: bytes, nonce: str):
    """The radio's packet id when IT reports sending our text, else None.

    from == sender == the topic's node: a radio reports its OWN packet. Anything
    it only heard has another `from`."""
    try:
        d = json.loads(payload)
        me = topic.rsplit("/", 1)[1]
        said = d.get("payload")
        text = said.get("text", "") if isinstance(said, dict) else ""
        if d.get("type") == "text" and d.get("sender") == me and f"!{int(d['from']):08x}" == me \
                and nonce in str(text):
            return int(d.get("id", 0))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return None


def verdict(packet_id, child: str, timeout: float, lost: bool = False) -> tuple:
    """(code, words) from what the radio reported and what NomadNet said."""
    if packet_id is not None:
        return ARRIVED, f"the radio reports sending it, packet 0x{packet_id:08x}"
    if lost:
        return UNKNOWN, "the broker connection dropped during the wait, so a report could be missed"
    if child in ("delivered", "handed", "not-confirmed"):
        got = "the gateway has it" if child == "delivered" else "NomadNet handed it over, unconfirmed"
        return NOT_ARRIVED, (f"{got}, and the radio did not report sending it in {timeout:.0f}s. Check "
                             "journalctl -u meshforge-gateway (a 'Bridge RNS→Mesh' line?), and that the radio "
                             "reports here at all: meshtastic --host localhost --get mqtt.enabled")
    if child == "failed":
        return NOT_ARRIVED, "NomadNet says its message to the gateway failed"
    if child == "no-path":
        return NOT_ARRIVED, "NomadNet never heard the gateway, so it could not write to it"
    return UNKNOWN, f"NomadNet could not be used for the check ({child or 'it said nothing'})"


def nomadnet_python(home: Path):
    """The Python NomadNet is installed in: beside the real file of its command."""
    for name in (home / ".local/bin/nomadnet", Path("/usr/local/bin/nomadnet")):
        if name.exists():
            for py in ("python3", "python"):
                found = name.resolve().parent / py
                if found.exists():
                    return found
    return None


def gateway_address(identity: Path):
    import RNS
    ident = RNS.Identity.from_file(str(identity))
    return None if ident is None else RNS.Destination.hash_from_name_and_identity("lxmf.delivery", ident).hex()


def listen(cfg, nonce: str, heard: list, ready: threading.Event, lost: threading.Event):
    import paho.mqtt.client as mqtt
    mq = cfg.mqtt_bridge
    kwargs = {"client_id": f"mf-reply-{secrets.token_hex(3)}", "protocol": mqtt.MQTTv311}
    if hasattr(mqtt, "CallbackAPIVersion"):
        kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
    client = mqtt.Client(**kwargs)
    if mq.username:
        client.username_pw_set(mq.username, mq.password or None)
    if mq.use_tls:
        client.tls_set()

    def on_message(_c, _u, msg):
        packet_id = radio_sent(msg.topic, msg.payload, nonce)
        if packet_id is not None:
            heard.append(packet_id)

    client.on_message = on_message
    client.on_connect = lambda c, *_a: c.subscribe(f"{mq.root_topic}/#", qos=0)
    client.on_subscribe = lambda *_a: ready.set()
    client.on_disconnect = lambda *_a: lost.set()
    client.connect(mq.broker, int(mq.port), keepalive=30)
    client.loop_start()
    return client


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=float, default=120.0, help="seconds to wait (default 120)")
    args = ap.parse_args(argv)

    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here.parent / "src"), str(here)]
    import validate_mesh_to_rns as twin     # ONE reader of the config, ONE process check
    from utils.paths import get_real_user_home
    home = get_real_user_home()

    def end(code: int, words: str) -> int:
        name = ("ARRIVED", "NOT ARRIVED", "UNKNOWN", "REFUSED")[code]
        print(f"{name}: {words}", file=sys.stdout if code == ARRIVED else sys.stderr)
        return code

    cfg, why = twin.load_gateway_config()
    if cfg is None:
        return end(UNKNOWN, why)
    pids, unreadable = twin.nomadnet_pids()
    if pids:
        return end(REFUSED, f"NomadNet is running (pid {', '.join(map(str, pids))}); this check writes "
                            "as it. Stop it, run this again, start it again.")
    if unreadable:
        return end(UNKNOWN, f"{unreadable} process(es) could not be read; NomadNet may be one of them")
    python = nomadnet_python(home)
    if python is None:
        return end(UNKNOWN, "NomadNet is not installed for this user: bash scripts/install_nomadnet.sh")
    identity = home / ".config" / "meshforge" / "gateway_identity"
    if not identity.exists():
        return end(UNKNOWN, f"the gateway has no address yet ({identity}): start it once")
    nonce, heard, ready, lost = secrets.token_hex(6), [], threading.Event(), threading.Event()
    client = child = None
    try:
        try:
            address = gateway_address(identity)
            client = listen(cfg, nonce, heard, ready, lost)
        except (ImportError, OSError, ValueError) as e:
            return end(UNKNOWN, f"{type(e).__name__}: {e}")
        if address is None:
            return end(UNKNOWN, f"could not read the gateway's address from {identity}")
        if not ready.wait(10):
            return end(UNKNOWN, "the broker took no subscription in 10 s")
        rnsconfig = "/etc/reticulum" if Path("/etc/reticulum/config").exists() else ""
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        child = subprocess.Popen(
            [str(python), str(Path(__file__).resolve()), "--as-nomadnet", address,
             f"{PREFIX} {nonce}", rnsconfig, str(args.timeout)],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace")
        said = []
        threading.Thread(target=lambda: said.extend(child.stdout), daemon=True).start()
        print(f"NomadNet writes to {address} (nonce {nonce}); waiting up to {args.timeout:.0f}s")
        stop = time.monotonic() + args.timeout + 20  # NomadNet's last word comes after its own wait
        gone = None
        while not heard and time.monotonic() < stop:
            if child.poll() is not None:
                # the radio's turn comes after NomadNet's: give it 30 s more
                gone = gone or time.monotonic()
                if time.monotonic() - gone > 30:
                    break
            time.sleep(0.5)
        words = [x.split(None, 1)[1].strip() for x in list(said) if x.startswith(SENT_MARK + " ")]
        if not heard and not words:
            sys.stderr.write("".join(said[-15:]))
        return end(*verdict(heard[0] if heard else None, words[-1] if words else "", args.timeout, lost.is_set()))
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
        if client is not None:
            client.loop_stop()
            client.disconnect()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--as-nomadnet"]:
        as_nomadnet(sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5]))
    sys.exit(main())
