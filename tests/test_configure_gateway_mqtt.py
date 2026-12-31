"""configure_gateway.sh, the radio's MQTT step: a new radio must end up talking to the gateway.

2026-12-30: a radio leaves the factory with mqtt.enabled off, and the firmware
publishes nothing then (Router::send, MQTT::onSend). The step set the address
and JSON only, so mesh to NomadNet stayed silent on every new box, and the
drill never saw it: its probe publishes to the broker itself.
"""
import os
import subprocess
from pathlib import Path

import pytest

SH = (Path(__file__).resolve().parent.parent / "scripts/configure_gateway.sh").read_text(encoding="utf-8")
STEP = SH[SH.index('step "Ensuring meshtasticd publishes JSON'):SH.index("# Render gateway.json")]
FACTORY = {"mqtt.enabled": "False", "mqtt.json_enabled": "False", "mqtt.address": "mqtt.meshtastic.org"}
RIGHT = {"mqtt.enabled": "True", "mqtt.json_enabled": "True", "mqtt.address": "localhost"}

# a radio in a folder: one file per setting; every --set call is one line in the log
CLI = """#!/bin/bash
D="$(dirname "$0")"; shift 2
case "$1" in
--get) [ -e "$D/deaf" ] && { echo "Error connecting"; exit 1; }
       echo "Connected to radio"; echo "$2: $(cat "$D/$2")"; echo "Completed getting preferences" ;;
--set) echo "$*" >> "$D/sets"; [ -e "$D/stuck" ] && exit 0
       while [ "$1" = --set ]; do v="$3"; case "$v" in true) v=True;; false) v=False;; esac
         echo "$v" > "$D/$2"; shift 3; done ;;
esac
"""


def _run(tmp_path, radio, *flags, dry="0"):
    for k, v in radio.items():
        (tmp_path / k).write_text(v + "\n")
    for f in flags:
        (tmp_path / f).write_text("")
    cli = tmp_path / "meshtastic"
    cli.write_text(CLI)
    cli.chmod(0o755)
    script = f"""step() {{ echo "==> $1"; }}; warn() {{ echo "WARN: $1"; }}; sleep() {{ :; }}
sudo() {{ shift 2; "$@"; }}
DRY_RUN={dry}; TARGET_USER=ham; MESH_CLI='{cli}'
{STEP}
echo WENT-ON"""
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True,
                       timeout=60, env={"PATH": os.environ["PATH"]})
    assert r.returncode == 0 and "WENT-ON" in r.stdout, r.stdout + r.stderr
    sets = (tmp_path / "sets").read_text().splitlines() if (tmp_path / "sets").exists() else []
    return r.stdout, sets, {k: (tmp_path / k).read_text().strip() for k in radio}


@pytest.mark.parametrize("wrong", [
    FACTORY, {"mqtt.enabled": "False"}, {"mqtt.json_enabled": "False"}, {"mqtt.address": "mqtt.meshtastic.org"}])
def test_the_radio_ends_up_publishing_to_this_box(tmp_path, wrong):
    out, sets, after = _run(tmp_path, {**RIGHT, **wrong})
    assert after == RIGHT and "WARN: The radio did not" not in out
    # one write: switched on in one call and pointed here in another, the radio
    # would be live on the public server in between
    assert len(sets) == 1, sets


def test_a_radio_that_is_right_is_left_alone(tmp_path):
    out, sets, _ = _run(tmp_path, RIGHT)
    assert sets == [] and "already" in out


@pytest.mark.parametrize("address", ["mqtt.meshtastic.org", ""])
def test_leaving_another_broker_is_said(tmp_path, address):
    out = _run(tmp_path, {**FACTORY, "mqtt.enabled": "True", "mqtt.address": address})[0]
    assert f"WARN: the radio was publishing to '{address}'" in out


@pytest.mark.parametrize("flag", ["stuck", "deaf"])
def test_a_radio_that_did_not_take_it_is_never_called_done(tmp_path, flag):
    out, _, _ = _run(tmp_path, FACTORY, flag)
    assert "WARN" in out and "--set mqtt.enabled true" in out


def test_a_preview_writes_nothing(tmp_path):
    out, sets, _ = _run(tmp_path, FACTORY, dry="1")
    assert sets == [] and "mqtt.enabled" in out
