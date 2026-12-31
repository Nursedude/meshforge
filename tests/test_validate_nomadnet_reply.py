"""scripts/validate_nomadnet_reply.py: only the radio's own report is an arrival."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "validate_nomadnet_reply.py"
_SPEC = importlib.util.spec_from_file_location("validate_nomadnet_reply", SCRIPT)
v = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(v)
ME, TOPIC = 0x1234ABCD, "msh/2/json/meshforge/!1234abcd"


def _report(**over):
    d = {"type": "text", "from": ME, "sender": "!1234abcd", "to": 0xFFFFFFFF, "id": 7,
         "payload": {"text": "[RNS:1131] mf-probe nomadnet-to-mesh n0nce"}, **over}
    return json.dumps(d).encode()


@pytest.mark.parametrize("topic, payload, want", [
    (TOPIC, _report(), 7),
    (TOPIC, _report(**{"from": 0x99}), None),                       # only heard it, from someone else
    ("msh/2/json/meshforge/!00000099", _report(), None),            # not the radio that says so
    (TOPIC, _report(payload={"text": "mf-probe nomadnet-to-mesh older"}), None),
    (TOPIC, _report(sender="!00000099"), None),
    (TOPIC, _report(type="nodeinfo"), None), (TOPIC, _report(payload="n0nce"), None),
    (TOPIC, b"\x08n0nce", None), (TOPIC, b"[]", None)])
def test_only_the_radios_own_report_counts(topic, payload, want):
    assert v.radio_sent(topic, payload, "n0nce") == want


@pytest.mark.parametrize("packet_id, child, want", [
    (7, "delivered", v.ARRIVED), (7, "", v.ARRIVED),
    (None, "delivered", v.NOT_ARRIVED), (None, "handed", v.NOT_ARRIVED), (None, "failed", v.NOT_ARRIVED),
    (None, "no-path", v.NOT_ARRIVED), (None, "", v.UNKNOWN), (None, "error X: y", v.UNKNOWN)])
def test_nomadnets_own_word_is_never_an_arrival(packet_id, child, want):
    assert v.verdict(packet_id, child, 120)[0] == want
    # blind for a moment: a miss proves nothing, an arrival still does
    assert v.verdict(packet_id, child, 120, lost=True)[0] == (v.ARRIVED if packet_id else v.UNKNOWN)


FAKE_NOMADNET = '''
import os, time
class LXM: state = 4
class Message:
    lxm = None
    def load(self): self.lxm = LXM(); self.lxm.state = int(os.environ["STATE"])
class Conversation:
    asked = 0
    def __init__(self, to, app, initiator=False): self.to, self.messages = to, []
    def send(self, text):
        Conversation.asked += 1
        if Conversation.asked <= int(os.environ["DEAF"]): return False
        print("SENT", self.to, text, flush=True); self.messages.append(Message()); return True
class NomadNetworkApp:
    _shared_instance = None
    def __init__(self, configdir=None, rnsconfigdir=None, daemon=False, force_console=False):
        assert daemon and rnsconfigdir is None
        if os.environ.get("BREAK"): Conversation.send = None
        self.lxmf_destination = 1; NomadNetworkApp._shared_instance = self
'''


@pytest.mark.parametrize("state, deaf, broken, last", [
    (8, 1, "", "delivered"), (255, 0, "", "failed"), (4, 0, "", "not-confirmed"),
    (4, 99, "", "no-path"), (8, 0, "1", "error TypeError")])
def test_the_part_that_runs_inside_nomadnet(tmp_path, state, deaf, broken, last):
    pkg = tmp_path / "nomadnet"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(               # as the real one: the class hides the module
        "from .NomadNetworkApp import NomadNetworkApp\nfrom .Conversation import Conversation\n")
    (pkg / "app.py").write_text(FAKE_NOMADNET)
    (pkg / "Conversation.py").write_text("from nomadnet.app import Conversation\n")
    (pkg / "NomadNetworkApp.py").write_text("from nomadnet.app import NomadNetworkApp\n")
    (tmp_path / "LXMF.py").write_text("class LXMessage: DELIVERED = 8; FAILED = 255\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "STATE": str(state), "DEAF": str(deaf), "BREAK": broken}
    r = subprocess.run([sys.executable, str(SCRIPT), "--as-nomadnet", "ab" * 16, "hello", "", "4"],
                       env=env, capture_output=True, text=True, timeout=25)
    marks = [x for x in r.stdout.splitlines() if x.startswith(v.SENT_MARK)]
    assert marks and marks[-1].startswith(f"{v.SENT_MARK} {last}"), r.stdout + r.stderr
    assert (f"SENT {'ab' * 16} hello" in r.stdout) == (last not in ("no-path", "error TypeError"))


def test_a_box_without_a_gateway_is_unknown(tmp_path):
    env = {k: x for k, x in os.environ.items() if k not in ("SUDO_USER", "LOGNAME")}
    r = subprocess.run([sys.executable, str(SCRIPT), "--timeout", "1"], env={**env, "HOME": str(tmp_path)},
                       capture_output=True, text=True, timeout=25)
    assert r.returncode == v.UNKNOWN and "configure_gateway.sh" in r.stderr
