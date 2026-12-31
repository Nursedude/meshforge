"""CFG-VERIFY: a config save says "stored" only after the radio said so.

The meshtastic CLI exits 0 when it refused a key or an enum name, when the
firmware dropped the write (MQTT::isValidConfig), and when it turned the value
into another one ("007" -> "7"). The far end here is the CLI's OWN setPref and
getPref on a real LocalConfig, not our idea of what they print: enums come
back as numbers ("lora.modem_preset: 8"), which is why the old check on the
preset screen could never pass on a real radio.
"""
import contextlib
import io
import os
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.dirname(__file__))

mcli = pytest.importorskip("meshtastic.__main__")
from meshtastic.protobuf import channel_pb2, config_pb2, localonly_pb2  # noqa: E402
from meshtastic.util import message_to_json, pskToString  # noqa: E402

from handler_test_utils import make_handler_context  # noqa: E402
from utils import radio_config_write as rcw  # noqa: E402

BASE = ["meshtastic", "--host", "localhost"]


class Radio:
    """A radio behind the real CLI's code. ``drop``: writes the firmware loses."""

    def __init__(self, drop=0, down_reads=0, set_rc=0):
        self.lc, self.mc = localonly_pb2.LocalConfig(), localonly_pb2.LocalModuleConfig()
        self.lc.lora.use_preset = True
        self.lc.lora.hop_limit = 3
        self.lc.lora.tx_power = 28
        self.mc.mqtt.address = "mqtt.meshtastic.org"
        self.mc.mqtt.json_enabled = True
        self.ch = channel_pb2.ChannelSettings(psk=b"\x01")
        self.drop, self.down_reads, self.set_rc = drop, down_reads, set_rc
        self.sets, self.reads, self.timeouts = [], 0, []

    def run(self, argv, **kw):
        self.timeouts.append(kw.get("timeout"))
        a, out = list(argv[3:]), io.StringIO()
        rc = 0
        with contextlib.redirect_stdout(out):
            if "--set" in a or "--ch-set" in a:
                self.sets.append(a)
                rc = self.set_rc
                if self.drop:
                    self.drop -= 1
                elif not rc:
                    self._set(a)
            else:
                self.reads += 1
                if self.down_reads:
                    self.down_reads -= 1
                    return SimpleNamespace(returncode=1, stdout="", stderr="Connection refused")
                self._get(a)
        return SimpleNamespace(returncode=rc, stdout=out.getvalue(),
                               stderr="Connection refused" if rc else "")

    def _set(self, a):
        new_l, new_m, new_c = (type(self.lc)(), type(self.mc)(), type(self.ch)())
        new_l.CopyFrom(self.lc), new_m.CopyFrom(self.mc), new_c.CopyFrom(self.ch)
        found = False
        for i, tok in enumerate(a):
            if tok == "--set":
                sect = a[i + 1].split(".")[0]
                cfg = new_l if sect in new_l.DESCRIPTOR.fields_by_name else new_m
                found = mcli.setPref(cfg, a[i + 1], a[i + 2])
            elif tok == "--ch-set":
                found = mcli.setPref(new_c, a[i + 1], a[i + 2]) or True
        if found:                      # the CLI writes only if the LAST key was found
            self.lc, self.mc, self.ch = new_l, new_m, new_c

    def _get(self, a):
        node = SimpleNamespace(localConfig=self.lc, moduleConfig=self.mc,
                               requestConfig=lambda *_: None)
        print("Connected to radio")
        for i, tok in enumerate(a):
            if tok == "--get":
                mcli.getPref(node, a[i + 1])
        if "--info" in a:
            print("Channels:")
            print(f"  Index 0: PRIMARY psk={pskToString(self.ch.psk)} {message_to_json(self.ch)}")


def _write(radio, prefs):
    with patch("subprocess.run", side_effect=radio.run):
        return rcw.write_prefs(rcw.argv_runner(BASE), prefs)


# ---- the three answers -----------------------------------------------------
@pytest.mark.parametrize("key,value", [
    ("mqtt.enabled", "true"), ("mqtt.enabled", "false"), ("mqtt.address", "localhost"),
    ("lora.region", "US"), ("lora.modem_preset", "SHORT_TURBO"),
    ("lora.modem_preset", "LONG_FAST"),        # 0, the value a protobuf leaves out
    ("lora.channel_num", "8"), ("lora.tx_power", "22"), ("device.role", "ROUTER"),
])
def test_a_value_the_radio_took_is_stored(key, value):
    radio = Radio()
    got = _write(radio, [(key, value)])
    assert got.stored, got.text()
    assert len(radio.sets) == 1                # no second write when the first took


@pytest.mark.parametrize("key,value,state,said", [
    ("lora.region", "NOPE", rcw.NOT_STORED, "does not have an enum called NOPE"),
    ("mqtt.root_topic", "msh", rcw.NOT_STORED, "do not have attribute root_topic"),
    ("mqtt.username", "007", rcw.NOT_STORED, "the radio has 7"),   # made a number
    ("mqtt.username", "false", rcw.NOT_STORED, "the radio has False"),   # text, not a switch
])
def test_exit_0_is_not_stored(key, value, state, said):
    radio = Radio()
    got = _write(radio, [(key, value)])
    assert got.state == state and said in got.text(), got.text()
    assert radio.reads <= 2           # a refusal is not a restart to wait for


def test_one_key_never_vouches_for_another():
    """The old check looked for the value anywhere in the section: json_enabled
    True "verified" enabled, and hop_limit 3 "verified" slot 3."""
    assert _write(Radio(drop=9), [("mqtt.enabled", "true")]).state == rcw.NOT_STORED
    assert _write(Radio(drop=9), [("lora.channel_num", "3")]).state == rcw.NOT_STORED


def test_only_what_did_not_take_is_sent_again():
    radio = Radio(drop=1)
    radio.mc.mqtt.address = "localhost"
    got = _write(radio, [("mqtt.address", "localhost"), ("mqtt.enabled", "true")])
    assert got.stored
    assert radio.sets == [["--set", "mqtt.address", "localhost", "--set", "mqtt.enabled", "true"],
                          ["--set", "mqtt.enabled", "true"]]


def test_a_restarting_radio_is_waited_for():
    assert _write(Radio(down_reads=3), [("mqtt.enabled", "true")]).stored


def test_a_radio_that_never_answers_again_is_unknown_not_failed():
    got = _write(Radio(down_reads=99), [("mqtt.enabled", "true")])
    assert got.state == rcw.UNKNOWN and "Connection refused" in got.text()


def test_a_refused_connection_does_not_wait_out_a_restart():
    radio = Radio(down_reads=99, set_rc=1)
    assert _write(radio, [("mqtt.enabled", "true")]).state == rcw.UNKNOWN
    assert radio.reads == 1 and len(radio.sets) == 1


def test_a_channel_flag_is_read_back_from_the_channel():
    radio = Radio()
    with patch("subprocess.run", side_effect=radio.run):
        run = rcw.argv_runner(BASE)
        assert rcw.write_channel(run, 0, [("uplink_enabled", "true")]).stored
        radio.drop = 9
        got = rcw.write_channel(run, 0, [("downlink_enabled", "true")])
    assert got.state == rcw.NOT_STORED


def test_the_password_is_compared_and_never_shown():
    for value in ("0x41", "s3cret"):
        got = _write(Radio(drop=0 if value == "0x41" else 9), [("mqtt.password", value)])
        assert got.state == rcw.NOT_STORED
        assert value not in got.text() and value not in repr(got)
    radio = Radio()

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    with patch("subprocess.run", side_effect=hang):
        got = rcw.write_prefs(rcw.argv_runner(BASE), [("mqtt.password", "s3cret")])
    assert got.state == rcw.UNKNOWN and "s3cret" not in got.text() + repr(got)
    assert radio.sets == []


def test_the_radios_old_password_is_not_shown_either():
    def run(args):
        return (0, "", "") if "--set" in args else (1, "mqtt.password: OLDPASS", "")
    assert "OLDPASS" not in rcw.write_prefs(run, [("mqtt.password", "newpass1x")]).text()


def test_spaces_the_radio_kept_are_not_a_difference():
    assert _write(Radio(), [("mqtt.username", " al ")]).stored


def test_enum_tables_match_the_library():
    real = {"lora.region": config_pb2.Config.LoRaConfig.RegionCode,
            "lora.modem_preset": config_pb2.Config.LoRaConfig.ModemPreset,
            "device.role": config_pb2.Config.DeviceConfig.Role}
    assert set(real) == set(rcw.ENUMS)
    for key, enum in real.items():
        for name, number in rcw.ENUMS[key].items():
            assert enum.Value(name) == number, (key, name)


# ---- the screens -----------------------------------------------------------
def _screen(handler, call, radio, saved=True, **returns):
    ctx = make_handler_context()
    ctx._meshtastic_path = "meshtastic"
    handler.set_context(ctx)
    for k, v in returns.items():
        setattr(ctx.dialog, f"_{k}_returns", v)
    with patch("subprocess.run", side_effect=radio.run), \
            patch.object(type(ctx), "wait_for_enter", lambda *a, **k: None), \
            patch("utils.device_config_store.save_device_setting",
                  return_value=saved) as save, \
            patch("builtins.input", return_value=""):
        call(handler)
    boxes = [c[1] for c in ctx.dialog.calls if c[0] == "msgbox"]
    return boxes[-1][0], boxes[-1][1], save


def _mqtt():
    from handlers.meshtasticd_mqtt import MeshtasticdDeviceMQTTHandler
    return MeshtasticdDeviceMQTTHandler()


def _radio_menu():
    from handlers.radio_menu import RadioMenuHandler
    return RadioMenuHandler()


SCREENS = [
    ("enable", _mqtt, lambda h: h._mqtt_set_enabled(True), {"yesno": [True]}),
    ("broker", _mqtt, lambda h: h._mqtt_set_broker(), {"inputbox": ["localhost"]}),
    ("creds", _mqtt, lambda h: h._mqtt_set_credentials(), {"inputbox": ["al", "s3cret"]}),
    ("encrypted", _mqtt, lambda h: h._mqtt_set_encryption(), {"menu": ["encrypted"]}),
    ("uplink", _mqtt, lambda h: h._mqtt_configure_uplink(), {"yesno": [True]}),
    ("downlink", _mqtt, lambda h: h._mqtt_configure_downlink(), {"yesno": [True]}),
    ("region", _radio_menu, lambda h: h._radio_set_region(), {"menu": ["US"], "yesno": [True]}),
    ("power", _radio_menu, lambda h: h._radio_set_tx_power(), {"menu": ["22"], "yesno": [True]}),
]


@pytest.mark.parametrize("name,make,call,returns", SCREENS, ids=[s[0] for s in SCREENS])
def test_a_screen_says_success_only_when_the_radio_has_it(name, make, call, returns):
    title, text, _ = _screen(make(), call, Radio(), **{k: list(v) for k, v in returns.items()})
    assert title == "Success", text
    title, text, save = _screen(make(), call, Radio(drop=9),
                                **{k: list(v) for k, v in returns.items()})
    assert title == "Not Stored", text
    assert "s3cret" not in text
    save.assert_not_called()          # a refused value is not replayed after a restart


def test_local_mqtt_setup_sends_one_write_and_needs_the_read_back():
    """Three writes in a row: the radio restarts 7 s after the first."""
    from handlers.service_menu import ServiceMenuHandler
    for radio, want in ((Radio(), True), (Radio(drop=9), False)):
        h = ServiceMenuHandler()
        h.set_context(make_handler_context())
        with patch("subprocess.run", side_effect=radio.run), \
                patch("builtins.input", return_value=""):
            assert h._configure_meshtasticd_mqtt_local("x") is want
        assert sum("--set" in s for s in radio.sets) == (1 if want else 2)


def test_the_preset_screen_can_say_success_and_sends_once():
    """It read "Partial Success, UNVERIFIED" on every real radio: it looked
    for the preset's NAME where the CLI prints its number."""
    from core.meshtastic_cli import MeshtasticCLI
    from handlers.meshtasticd_radio import MeshtasticdRadioHandler
    for radio, want in ((Radio(), "Success"), (Radio(drop=9), "Not Stored")):
        h = MeshtasticdRadioHandler()
        h.set_context(make_handler_context())
        h.ctx.dialog._inputbox_returns = ["8"]
        h.ctx.dialog._yesno_returns = [True]
        with patch("subprocess.run", side_effect=radio.run), \
                patch("handlers.meshtasticd_radio._get_cli",
                      return_value=MeshtasticCLI(cli_path="meshtastic")), \
                patch("utils.device_config_store.save_device_settings",
                      return_value=True) as save:
            h._apply_radio_preset("SHORT_TURBO")
        box = [c[1] for c in h.ctx.dialog.calls if c[0] == "msgbox"][-1]
        assert box[0] == want, box
        assert save.called is (want == "Success")
        assert radio.sets[0] == ["--set", "lora.modem_preset", "SHORT_TURBO",
                                 "--set", "lora.channel_num", "8"]


def test_ctrl_c_through_the_cli_wrapper_sends_nothing_more():
    """MeshtasticCLI.run turns Ctrl-C into a failed result: the save went on."""
    from core.meshtastic_cli import MeshtasticCLI
    run = MagicMock(side_effect=KeyboardInterrupt)
    with patch("subprocess.run", run), pytest.raises(KeyboardInterrupt):
        rcw.write_prefs(rcw.cli_runner(MeshtasticCLI(cli_path="meshtastic")),
                        [("lora.region", "US")])
    assert run.call_count == 1


def test_the_replay_waits_for_a_radio_that_is_still_starting():
    from core.meshtastic_cli import MeshtasticCLI
    from utils import device_config_store as dcs
    radio, refused = Radio(), [3]

    def run(argv, **kw):
        if refused[0]:
            refused[0] -= 1
            return SimpleNamespace(returncode=1, stdout="", stderr="Connection refused")
        return radio.run(argv, **kw)
    with patch("subprocess.run", side_effect=run), \
            patch.object(dcs, "load_device_config", return_value={"lora": {"region": "US"}}):
        ok, msg = dcs.apply_saved_config(MeshtasticCLI(cli_path="meshtastic"))
    assert ok, msg


def test_the_replay_after_a_restart_reads_back():
    from core.meshtastic_cli import MeshtasticCLI
    from utils import device_config_store as dcs
    saved = {"mqtt": {"enabled": True, "address": "localhost"}, "lora": {"region": "US"}}
    for radio, want in ((Radio(), True), (Radio(drop=9), False)):
        with patch("subprocess.run", side_effect=radio.run), \
                patch.object(dcs, "load_device_config", return_value=saved):
            ok, msg = dcs.apply_saved_config(MeshtasticCLI(cli_path="meshtastic"))
        assert ok is want, msg
        assert "mqtt.enabled=true: " + ("OK" if want else "FAILED") in msg


# Files that still write a radio setting without reading it back. May only
# shrink: a new save goes through utils.radio_config_write.
UNREAD_WRITERS = {
    "commands/meshtastic.py",            # channel name / key, owner, role, hops, wifi, position
    "commands/device_backup.py", "utils/device_backup.py",        # restore
    "config/lora.py", "config/config_file_manager.py",            # the old console wizard
    "core/meshtastic_cli.py", "utils/device_config_store.py",     # owner name, position
    "diagnostics/site_planner.py", "launcher_tui/handlers/radio_menu.py",     # position
    "launcher_tui/handlers/channel_config.py",    # channel role, disable
}
NOT_WRITERS = {"utils/radio_config_write.py",
               "utils/broker_profiles.py",        # builds the commands ...
               "launcher_tui/handlers/broker.py",       # ... and hands them to the writer
               "launcher_tui/handlers/gateway_preflight.py"}      # shows a command
_WRITE_FLAG = re.compile(
    r"""['"]--(?:ch-set|set|seturl|setlat|set-owner|set-owner-short)['" ]""")


def test_no_new_screen_saves_without_reading_back():
    src = os.path.join(os.path.dirname(__file__), "..", "src")
    found = set()
    for root, _, files in os.walk(src):
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as fh:
                    if _WRITE_FLAG.search(fh.read()):
                        found.add(os.path.relpath(path, src))
    assert found - NOT_WRITERS == UNREAD_WRITERS
