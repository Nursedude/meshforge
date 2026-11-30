"""BIC-2 step 2, the operator's condition (2026-11-29): this radio's channel
keys live in the map's memory ONLY -- no :5000 endpoint echoes key material.

Two layers:
* STRUCTURAL -- only the ack witness (``keys_for``) and the inbox text leg
  (``text_keys_for``, slice 1) read keys; only the
  map's TCP drain writes them; the inbox reads constants and status. A new
  reader anywhere in ``src/`` fails here before it can reach a response.
* END TO END -- a key loaded through the real registry and used by the real
  witness, then the real handler on a real server: no response body carries
  the key in hex, base64 or raw bytes.
"""

import base64
import json
import os
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from commands.base import CommandResult  # noqa: E402
from utils import dm_ack_witness, inbox_api  # noqa: E402
from utils import own_channel_keys as ock  # noqa: E402
from utils.meshtastic_se_crypto import crypto_available  # noqa: E402

SRC = os.path.join(os.path.dirname(__file__), '..', 'src')
SECRET = bytes(range(0xA0, 0xB0))
SECRET_B64 = base64.b64encode(SECRET).decode()


def _src_files():
    for root, _, files in os.walk(SRC):
        for f in files:
            if f.endswith(".py"):
                p = os.path.join(root, f)
                yield os.path.relpath(p, SRC), open(p, encoding="utf-8").read()


class TestOnlyTheWitnessReadsKeys:

    def test_keys_for_has_one_caller(self):
        callers = {rel for rel, text in _src_files()
                   if re.search(r"\bkeys_for\s*\(", text)}
        assert callers == {"utils/own_channel_keys.py", "utils/dm_ack_witness.py"}

    def test_text_keys_for_has_one_caller(self):
        """Inbox slice 1: the ``/e/`` text leg is the second (and only
        other) reader -- a third must be added HERE, on purpose."""
        callers = {rel for rel, text in _src_files()
                   if re.search(r"\btext_keys_for\s*\(", text)}
        assert callers == {"utils/own_channel_keys.py", "monitoring/_mqtt_own_key_leg.py"}

    def test_the_text_leg_never_logs(self):
        text = open(os.path.join(SRC, "monitoring", "_mqtt_own_key_leg.py"),
                    encoding="utf-8").read()
        assert "logger" not in text and "logging" not in text and "print(" not in text

    def test_the_registry_has_exactly_four_importers(self):
        imp = re.compile(r"^\s*(?:from\s+utils\.own_channel_keys\s+import|"
                         r"from\s+utils\s+import\s+[^\n]*\bown_channel_keys\b|"
                         r"import\s+utils\.own_channel_keys)", re.M)
        users = {rel for rel, text in _src_files()
                 if imp.search(text) and rel != "utils/own_channel_keys.py"}
        assert users == {"utils/dm_ack_witness.py", "utils/inbox_api.py",
                         "utils/_map_collector_meshtastic.py",
                         "monitoring/_mqtt_own_key_leg.py"}

    def test_the_inbox_never_calls_into_the_key_path(self):
        text = open(os.path.join(SRC, "utils", "inbox_api.py"), encoding="utf-8").read()
        for banned in ("keys_for", "ChannelKey", ".raw", "note_channels", "build_table"):
            assert banned not in text, banned

    def test_the_registry_never_logs(self):
        text = open(os.path.join(SRC, "utils", "own_channel_keys.py"), encoding="utf-8").read()
        assert "logger" not in text and "logging" not in text and "print(" not in text


@pytest.fixture
def loaded_witness(monkeypatch):
    """The real registry holds SECRET for 'meshforge'; the real witness has
    opened an ack under it and failed a default-key try elsewhere."""
    if not crypto_available():
        pytest.skip("meshtastic protobufs / cryptography not installed")
    from meshtastic.protobuf import channel_pb2, config_pb2
    from tests.test_dm_ack_witness import DM_ID, ME, P5, _env
    ock._reset()
    p = channel_pb2.Channel(index=0, role=1)
    p.settings.psk = b"\x01"
    s = channel_pb2.Channel(index=1, role=2)
    s.settings.name, s.settings.psk = "meshforge", SECRET
    ock.note_channels(SimpleNamespace(
        hostname="localhost", portNumber=4403,
        localNode=SimpleNamespace(channels=[p, s], localConfig=SimpleNamespace(
            lora=config_pb2.Config.LoRaConfig(use_preset=True)))))
    w = dm_ack_witness.AckWitness()
    w.started()
    w.observe("t", _env(frm=P5, to=ME, pid=0x5151, request_id=DM_ID,
                        channel="meshforge", key_b64=SECRET_B64))
    w.observe("t", _env(frm=P5, to=ME, pid=0x5152, request_id=DM_ID,
                        channel="Other", key_b64=SECRET_B64))
    monkeypatch.setattr(dm_ack_witness, "_WITNESS", w)
    assert "meshforge" in w.snapshot()["decrypted"]      # the key was USED
    yield w
    ock._reset()


def _forms():
    return [SECRET.hex(), SECRET.hex().upper(), SECRET_B64,
            base64.urlsafe_b64encode(SECRET).decode(), repr(SECRET)]


def test_the_inbox_line_names_the_key_source_and_carries_no_key(loaded_witness):
    snap = loaded_witness.snapshot()
    out = inbox_api._witness_line(snap, snap["witness"].since + 5, 0)
    assert "meshforge" in out["channels"]
    text = json.dumps(out, default=str)
    for form in _forms():
        assert form not in text


def test_no_get_endpoint_echoes_the_key(loaded_witness, server):
    from tests.test_inbox_api import _req
    srv, _, _ = server
    with patch.object(inbox_api.messaging, "get_messages",
                      return_value=CommandResult.ok("ok", data={"messages": []})):
        bodies = {}
        # /api/radio/channels and /api/status open their OWN radio connection
        # (the test fence refuses it); neither imports this registry -- the
        # structural tests above pin that -- and radio/channels exports psk
        # as a bool (meshtastic_connection.get_channels)
        for path in ("/api/inbox", "/api/settings", "/inbox"):
            status, body, _ = _req(srv, "GET", path)
            bodies[path] = (status, body)
    assert bodies["/api/inbox"][0] == 200, bodies["/api/inbox"]
    assert b"meshforge" in bodies["/api/inbox"][1]       # the witness line rode along
    for path, (_, body) in bodies.items():
        for form in _forms():
            assert form.encode() not in body, f"KEY LEAKED on {path}"
        assert SECRET not in body, f"KEY LEAKED on {path}"


def test_the_guard_fails_on_a_planted_leak(loaded_witness, server, monkeypatch):
    """A guard that never failed is not evidence: plant the key in the
    witness snapshot (where a careless field would put it) and the endpoint
    check must refuse."""
    orig = dm_ack_witness.AckWitness.snapshot

    def leaky(self, **kw):
        s = orig(self, **kw)
        s["counts"] = dict(s["counts"], leak=SECRET.hex())
        return s
    monkeypatch.setattr(dm_ack_witness.AckWitness, "snapshot", leaky)
    with pytest.raises(AssertionError, match="KEY LEAKED on /api/inbox"):
        test_no_get_endpoint_echoes_the_key(loaded_witness, server)


from tests.test_inbox_api import server  # noqa: E402,F401  (fixture)
