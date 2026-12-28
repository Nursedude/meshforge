"""Screens that show outside data, checked against the REAL answers (2026-12-28).

Each fixture below is cut from what the service sent that day, not from what
the parser expected.
"""
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
for _p in (_SRC, _SRC / "launcher_tui"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from commands import propagation  # noqa: E402
from utils.space_weather import SpaceWeatherAPI  # noqa: E402

# f107_cm_flux.json: NEWEST FIRST. The old reader took the last row, so the
# screens showed 2026-11-17's 120 on 2026-12-28.
F107 = [
    {"time_tag": "2026-12-27T22:00:00", "flux": 102.0, "reporting_schedule": "Afternoon"},
    {"time_tag": "2026-12-27T20:00:00", "flux": 103.0, "reporting_schedule": "Noon"},
    {"time_tag": "2026-11-17T17:00:00", "flux": 120.0, "reporting_schedule": "Morning"},
]
XRAY = [
    {"time_tag": "2026-12-28T19:16:00Z", "flux": 3.719563608228782e-07, "energy": "0.1-0.8nm"},
    {"time_tag": "2026-12-28T19:16:00Z", "flux": 9.999999717180685e-10, "energy": "0.05-0.4nm"},
]


class _Dialog:
    def __init__(self, inputs=()):
        self.shown = []
        self.inputs = list(inputs)

    def msgbox(self, title, text, **_k):
        self.shown.append((title, text))

    textbox = msgbox

    def infobox(self, *_a, **_k):
        pass

    def inputbox(self, *_a, **_k):
        return self.inputs.pop(0)

    @property
    def text(self):
        return "\n".join(f"{t}\n{b}" for t, b in self.shown)


def _handler(cls, inputs=()):
    h = cls()
    h.ctx = SimpleNamespace(dialog=_Dialog(inputs), wait_for_enter=lambda *a: None)
    return h


# --- space weather ---------------------------------------------------------

@pytest.mark.parametrize("rows", [F107, F107[::-1]])
def test_solar_flux_is_the_newest_reading_in_either_order(rows):
    api = SpaceWeatherAPI()
    with patch.object(SpaceWeatherAPI, "_fetch_json", return_value=rows):
        assert api.get_solar_flux() == 102.0
        assert api.solar_flux_time == "2026-12-27T22:00:00"


def test_solar_flux_skips_rows_without_a_reading():
    rows = [{"time_tag": "2026-12-28T17:00:00", "flux": None}, "junk", {"flux": 99}] + F107
    with patch.object(SpaceWeatherAPI, "_fetch_json", return_value=rows):
        assert SpaceWeatherAPI().get_solar_flux() == 102.0


@pytest.mark.parametrize("rows", [XRAY, XRAY[::-1]])
def test_xray_class_comes_from_the_long_band(rows):
    # flare classes are defined on 0.1-0.8 nm; the other band reads A0.1 here
    with patch.object(SpaceWeatherAPI, "_fetch_json", return_value=rows):
        assert SpaceWeatherAPI().get_xray_flux() == "B3.7"


def test_quick_summary_treats_k_zero_as_a_reading():
    with patch.multiple(SpaceWeatherAPI, get_k_index=lambda s: (0, None),
                        get_a_index=lambda s: 5, get_solar_flux=lambda s: 150.0,
                        get_xray_flux=lambda s: None, get_sunspot_number=lambda s: None):
        assert "Good HF" in SpaceWeatherAPI().get_quick_summary()


def _weather(**over):
    d = {"solar_flux": 102.0, "solar_flux_time": "2026-12-27T22:00:00", "k_index": 2,
         "k_index_time": "2026-12-28T19:14:00", "a_index": 6, "xray_flux": "B3.7",
         "xray_class": "B", "sunspot_number": 61, "geomag_storm": "Quiet",
         "band_conditions": {}, "source": "NOAA SWPC", "updated": None, **over}
    return SimpleNamespace(success=True, message="", data=d)


def test_weather_screens_say_when_the_flux_was_measured():
    from handlers.dashboard import DashboardHandler
    from handlers.propagation import PropagationHandler
    with patch.object(propagation, "get_space_weather", return_value=_weather()):
        a, b = _handler(PropagationHandler), _handler(DashboardHandler)
        a._show_space_weather()
        b._dashboard_space_weather()
    for h in (a, b):
        assert "2026-12-27 22:00 UTC" in h.ctx.dialog.text
        assert "B3.7" in h.ctx.dialog.text


def test_dashboard_weather_never_prints_none():
    from handlers.dashboard import DashboardHandler
    h = _handler(DashboardHandler)
    with patch.object(propagation, "get_space_weather",
                      return_value=_weather(solar_flux=None, solar_flux_time=None, a_index=None)):
        h._dashboard_space_weather()
    assert "None" not in h.ctx.dialog.text


def test_the_other_weather_screens_never_print_none(capsys):
    from handlers.quick_actions import QuickActionsHandler
    from handlers.settings import SettingsHandler
    a, b = _handler(QuickActionsHandler), _handler(SettingsHandler)
    with patch.object(propagation, "get_space_weather",
                      return_value=_weather(solar_flux=None, solar_flux_time=None, a_index=None)), \
            patch.object(propagation, "check_source", return_value=SimpleNamespace(success=True)), \
            patch("handlers.quick_actions.clear_screen"):
        a._qa_space_weather()
        b._test_noaa_source()
    for text in (capsys.readouterr().out, b.ctx.dialog.text):
        assert "None" not in text and "unavailable" in text and "time unknown" in text


@pytest.mark.parametrize("sfi, kp", [(None, 2), (102.0, None), (102.0, 2)])
def test_no_band_table_without_both_inputs(capsys, sfi, kp):
    from handlers.dashboard import DashboardHandler
    from handlers.quick_actions import QuickActionsHandler
    from handlers.settings import SettingsHandler
    api = SpaceWeatherAPI()
    now = SimpleNamespace(
        sources_answered=1, solar_flux=sfi, solar_flux_time=None, sunspot_number=None, k_index=kp,
        k_index_time=None, a_index=5, xray_flux=None, xray_class=None, updated=None,
        geomag_storm=api.k_to_storm_level(kp or 0), band_conditions=api.assess_band_conditions(sfi, kp))
    a, b, c = _handler(QuickActionsHandler), _handler(SettingsHandler), _handler(DashboardHandler)
    with patch.object(propagation.SpaceWeatherAPI, "get_current_conditions", return_value=now), \
            patch.object(propagation, "check_source", return_value=SimpleNamespace(success=True)), \
            patch("handlers.quick_actions.clear_screen"):
        a._qa_space_weather()
        b._test_noaa_source()
        c._dashboard_space_weather()
    full = sfi is not None and kp is not None
    for text in (capsys.readouterr().out, b.ctx.dialog.text, c.ctx.dialog.text):
        assert ("20m" in text) is full
        assert ("needs solar flux and Kp" in text) is not full


def test_noaa_messages_are_not_called_active():
    # the feed is a log of what was ISSUED; on 12-28 it led with 12-24 warnings
    from handlers.propagation import PropagationHandler
    h = _handler(PropagationHandler)
    alerts = [{"message": "WARNING: Geomagnetic K-index of 6 expected\r\nValid To: 2026 Dec 24 2359 UTC",
               "issue_datetime": "2026-12-24 17:47:41.247"}]
    res = SimpleNamespace(success=True, message="", data={"alerts": alerts, "count": 1})
    with patch.object(propagation, "get_alerts", return_value=res):
        h._show_noaa_alerts()
    text = h.ctx.dialog.text
    assert "Active" not in text and "may be over" in text
    assert "2026-12-24 17:47 UTC" in text and "\r" not in text


# --- DX spots --------------------------------------------------------------

class _Sock:
    def __init__(self, chunks):
        self.chunks, self.sent = list(chunks), []

    def settimeout(self, _t): pass
    def connect(self, _a): pass
    def sendall(self, b): self.sent.append(b)
    def close(self): pass

    def recv(self, _n):
        if not self.chunks:
            raise socket.timeout()
        return self.chunks.pop(0)


def test_dx_login_refused_says_so():
    s = _Sock([b"Enter your callsign\r\n\r\nlogin: ", b""])
    with patch("socket.socket", return_value=s):
        r = propagation.get_dx_spots_telnet(callsign="N0CALL")
    assert not r.success and "closed the connection" in r.message


def test_dx_real_spot_lines_parse():
    s = _Sock([b"Please enter your call: ",
               b"DX de K3LR-#:   14039.80  K9MA           CW    22 dB  24 WPM  CQ      1919Z\r\n"])
    with patch("socket.socket", return_value=s):
        r = propagation.get_dx_spots_telnet(callsign="W1AW", max_spots=1)
    spot = r.data["spots"][0]
    assert s.sent[0] == b"W1AW\r\n"
    assert (spot["spotter"], spot["frequency"], spot["dx_call"], spot["time"]) == (
        "K3LR-#", "14039.80", "K9MA", "1919Z")


@pytest.mark.parametrize("typed", [None, "", "   ", "N0CALL", "HELLO", "W1AW\nBYE", "\u00df1aw", "SH/DX"])
def test_dx_screen_sends_nothing_without_a_callsign(typed):
    from handlers.propagation import PropagationHandler
    h = _handler(PropagationHandler, [typed])
    with patch.object(propagation, "get_dx_spots_telnet") as fetch:
        h._show_dx_spots()
    fetch.assert_not_called()


@pytest.mark.parametrize("typed", ["w1aw", "WH6GXZ", "VE3/K1ABC", "2E0ABC", "K1ABC-2", "GB100RSGB",
                                   "HF2025NY", "R1941POBEDA", "K1ABC/P/QRP"])
def test_dx_screen_logs_in_with_the_typed_callsign(typed):
    from handlers.propagation import PropagationHandler
    h = _handler(PropagationHandler, [typed])
    res = SimpleNamespace(success=False, message="x", data={})
    with patch.object(propagation, "get_dx_spots_telnet", return_value=res) as fetch:
        h._show_dx_spots()
    assert fetch.call_args.kwargs["callsign"] == typed.upper()


# --- AREDN (firmware 4.26.10.0, api 2.0) -----------------------------------

SYSINFO = {
    "api_version": "2.0", "node": "N0CALL-1", "link_info": {},
    "meshrf": {"status": "on", "ssid": "AREDN-10-v3", "channel": -2, "chanbw": 10, "freq": 2397},
    "services_local": [{"name": "Map [map]", "protocol": "tcp", "link": "http://N0CALL-1:8082/map"}],
    "services": [{"name": "Map [map]", "protocol": "tcp", "link": "http://N0CALL-1:8082/map"}],
}


def test_aredn_service_address_is_read_from_link():
    from utils.aredn import AREDNClient
    c = AREDNClient("192.0.2.1")
    with patch.object(AREDNClient, "_make_request", return_value=SYSINFO):
        assert c.get_node_info().services[0].url == "http://N0CALL-1:8082/map"


def test_aredn_screens_show_address_and_units(capsys):
    from handlers.aredn import AREDNHandler
    from utils.aredn import AREDNClient
    h = _handler(AREDNHandler)
    with patch.object(AREDNClient, "_make_request", return_value=SYSINFO), \
            patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="192.0.2.1"), \
            patch("handlers.aredn.clear_screen"):
        h._aredn_services()
        h._aredn_node_status()
    out = capsys.readouterr().out
    assert "http://N0CALL-1:8082/map" in out
    assert "2397 MHz" in out and "10 MHz" in out


# --- MQTT ------------------------------------------------------------------

def _connect(config):
    """Run _connect with a fake paho client; return the login it set."""
    from monitoring import mqtt_subscriber as m
    logins = []

    class _Client:
        def __init__(self, *a, **k): pass
        def username_pw_set(self, u, p): logins.append((u, p))
        def tls_set_context(self, *_a): pass
        def connect_async(self, *a, **k): pass
        def loop_start(self): pass

    sub = m.MQTTNodelessSubscriber(config={**config, "connect_timeout": 0})
    sub._atexit_registered = True
    with patch("paho.mqtt.client.Client", _Client):
        sub._connect()
    return logins


def test_public_broker_defaults_use_the_published_login():
    # measured 2026-12-28: mqtt.meshtastic.org answers rc=4 to an empty login
    pytest.importorskip("paho.mqtt.client")
    from monitoring import mqtt_settings as ms
    from utils import mqtt_defaults as d
    guest = [(d.MESHTASTIC_PUBLIC_USERNAME, d.MESHTASTIC_PUBLIC_PASSWORD)]
    cfg = ms.subscriber_config(ms.defaults())
    assert _connect(cfg) == guest
    assert _connect({**cfg, "broker": " MQTT.Meshtastic.org "}) == guest
    assert _connect({**cfg, "username": "me", "password": "x"}) == [("me", "x")]
    assert _connect({**cfg, "broker": "localhost"}) == []
    assert _connect({**cfg, "broker": "mqtt.example.org"}) == []


def test_refused_login_reaches_the_screen_and_clears_on_connect():
    from handlers.mqtt import MQTTHandler
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    sub = MQTTNodelessSubscriber(config={"broker": "b", "port": 1883})
    h = _handler(MQTTHandler)
    h._mqtt_subscriber = sub
    sub._on_connect(None, None, None, 4)
    h._show_mqtt_status()
    assert "Bad username or password" in h.ctx.dialog.text
    with patch.object(sub, "_subscribe_topics"):
        sub._on_connect(None, None, None, 0)
    h.ctx.dialog.shown.clear()
    h._show_mqtt_status()
    assert "Bad username" not in h.ctx.dialog.text


def _cached(**props):
    return {"properties": {"id": "!0000abcd", "name": "Node A", "last_seen": "17s ago", **props}}


def test_saved_nodes_show_their_age_now_not_when_saved():
    from handlers.mqtt import MQTTHandler
    h = _handler(MQTTHandler)
    seen = []
    h.ctx.dialog.menu = lambda title, text, choices: seen.append((title, text, choices))
    nodes = [_cached(last_heard=time.time() - 3 * 86400), _cached(last_heard=None)]
    with patch.object(MQTTHandler, "_load_mqtt_cache", return_value=nodes):
        h._show_mqtt_nodes()
    title, text, choices = seen[0]
    assert "saved" in text.lower()
    assert "3d ago" in choices[0][1]
    assert "17s ago" not in choices[0][1] + choices[1][1]
    h._show_mqtt_node_details(nodes[0])
    assert "3d ago" in h.ctx.dialog.text


def test_zero_readings_are_shown():
    from handlers.mqtt import MQTTHandler
    from monitoring._mqtt_types import MQTTNode
    h = _handler(MQTTHandler)
    h._show_mqtt_node_details(MQTTNode(node_id="!0000abcd", snr=0.0, temperature=0.0,
                                       channel_utilization=0.0))
    text = h.ctx.dialog.text
    assert "SNR:        0.0 dB" in text
    assert "Temperature: 0.0C" in text
    assert "ChUtil:     0.0%" in text


def test_voltage_zero_is_not_a_measurement():
    # firmware fills voltage with 0 when it has none
    from handlers.mqtt import MQTTHandler
    from monitoring._mqtt_types import MQTTNode
    h = _handler(MQTTHandler)
    h._show_mqtt_node_details(MQTTNode(node_id="!0000abcd", voltage=0, channel_utilization=4.2))
    assert "Voltage" not in h.ctx.dialog.text and "ChUtil:     4.2%" in h.ctx.dialog.text


@pytest.mark.parametrize("heard", [None, 0, -5, float("nan"), "x", True, time.time() + 9999])
def test_saved_age_without_a_usable_time_is_unknown(heard):
    from handlers.mqtt import _saved_age
    assert _saved_age({"last_heard": heard}) == "time unknown"


def test_null_rows_from_noaa_do_not_crash():
    from handlers.propagation import PropagationHandler
    with patch.object(SpaceWeatherAPI, "_fetch_json", return_value=[None, "junk"]):
        assert SpaceWeatherAPI().get_xray_flux() is None
    h = _handler(PropagationHandler)
    res = SimpleNamespace(success=True, message="", data={
        "alerts": [{"message": None, "issue_datetime": None}], "count": 1})
    with patch.object(propagation, "get_alerts", return_value=res):
        h._show_noaa_alerts()
    assert "(no text)" in h.ctx.dialog.text and "time unknown" in h.ctx.dialog.text
