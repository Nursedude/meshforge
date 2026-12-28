"""Ham screens that ask an outside service: callsign lookup, ionosonde, VOACAP.

Found 2026-12-28 by asking the real services. The FCC address answered 403 and
the screen said "No results found". The ionosonde screen read fields the service
does not send and averaged stations silent for years. VOACAP's address was 404.
The answers below are shaped like the real ones, taken that day.
"""
import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "launcher_tui"))

from amateur.callsign import CallsignInfo, CallsignManager  # noqa: E402
from commands import propagation  # noqa: E402
from handler_test_utils import make_handler_context  # noqa: E402

CLUB = {
    "status": "VALID", "type": "CLUB",
    "current": {"callsign": "W1AW", "operClass": ""},
    "name": "ARRL HQ OPERATORS CLUB",
    "address": {"line1": "225 MAIN ST", "line2": "NEWINGTON, CT 06111", "attn": ""},
    "location": {"latitude": "41.7147", "longitude": "-72.7284", "gridsquare": "FN31pr"},
    "otherInfo": {"grantDate": "12/08/2020", "expiryDate": "02/26/2031", "frn": "0004511143"},
}


class _Resp(io.BytesIO):
    status = 200
    headers = {}


def _answer(payload):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Resp(body))


def _http_error(code):
    return patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
        "https://callook.info/", code, "Forbidden", {}, None))


@pytest.fixture
def mgr(tmp_path):
    return CallsignManager(config_dir=tmp_path)


class TestCallsignLookup:
    def test_a_real_answer_is_read(self, mgr):
        with _answer(CLUB) as net:
            info = mgr.lookup_callsign("w1aw")
        assert net.call_args[0][0].full_url == "https://callook.info/W1AW/json"
        assert (info.callsign, info.name) == ("W1AW", "ARRL HQ OPERATORS CLUB")
        assert (info.city, info.state, info.zip_code) == ("NEWINGTON", "CT", "06111")
        assert (info.grant_date, info.expiration_date) == ("2020-12-08", "2031-02-26")
        assert info.grid_square == "FN31pr" and info.frn == "0004511143"
        assert not info.is_expired()

    def test_operator_class_is_readable(self, mgr):
        person = dict(CLUB, current={"callsign": "K1JT", "operClass": "EXTRA"})
        with _answer(person):
            assert mgr.lookup_callsign("K1JT").license_class == "Amateur Extra"

    def test_control_characters_never_reach_the_terminal(self, mgr):
        with _answer(dict(CLUB, name="EVIL\x1b[2J\nNAME")):
            assert mgr.lookup_callsign("W1AW").name == "EVIL[2JNAME"

    def test_not_found_is_none(self, mgr):
        with _answer({"status": "INVALID"}):
            assert mgr.lookup_callsign("W1AW") is None

    @pytest.mark.parametrize("net", [
        _http_error(403), _http_error(404),
        patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no route")),
        patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")),
        _answer(b"<html>Access Denied</html>"), _answer({"status": "UPDATING"}),
        _answer({}), _answer([]), _answer({"status": "VALID"}),
    ], ids=["403", "404", "offline", "timeout", "html", "updating", "empty", "list", "no-name"])
    def test_a_failed_lookup_is_never_not_found(self, mgr, net):
        from amateur.callsign import CallsignLookupError
        with net, pytest.raises(CallsignLookupError):
            mgr.lookup_callsign("W1AW")

    @pytest.mark.parametrize("bad", ["", "../x", "W1AW/json?x", "W1 AW", "A" * 20, "12345", "HELLO"])
    def test_text_that_is_not_a_callsign_is_never_sent(self, mgr, bad):
        with _answer(CLUB) as net, pytest.raises(ValueError):
            mgr.lookup_callsign(bad)
        net.assert_not_called()


class TestCallsignScreen:
    def _run(self, tmp_path, net, saved=None, call="w1aw"):
        from handlers.amateur_radio import AmateurRadioHandler
        mgr = CallsignManager(config_dir=tmp_path)
        if saved:
            mgr._cache["W1AW"] = saved
        h = AmateurRadioHandler()
        h.set_context(make_handler_context())
        h.ctx.dialog._inputbox_returns = [call]
        h.ctx.wait_for_enter = lambda *a, **k: None
        with patch("handlers.amateur_radio.clear_screen"), \
                patch("handlers.amateur_radio.CallsignManager", return_value=mgr), net:
            h._callsign_lookup()

    def test_failure_says_failed_and_why(self, tmp_path, capsys):
        self._run(tmp_path, _http_error(403))
        out = capsys.readouterr().out
        assert "Lookup failed" in out and "403" in out
        assert "does not mean the callsign does not exist" in out
        assert "No US license" not in out and "No results" not in out

    def test_not_found_says_us_only(self, tmp_path, capsys):
        self._run(tmp_path, _answer({"status": "INVALID"}), call="ve3xyz")
        out = capsys.readouterr().out
        assert "No US license found for VE3XYZ" in out and "Lookup failed" not in out

    def test_a_real_not_found_never_shows_the_saved_copy(self, tmp_path, capsys):
        self._run(tmp_path, _answer({"status": "INVALID"}),
                  saved=CallsignInfo("W1AW", name="OLD NAME"))
        out = capsys.readouterr().out
        assert "No US license found for W1AW" in out and "OLD NAME" not in out

    def test_an_expired_license_says_so(self, tmp_path, capsys):
        old = dict(CLUB, otherInfo={"grantDate": "12/08/2010", "expiryDate": "02/26/2021"})
        self._run(tmp_path, _answer(old))
        assert "2021-02-26 (EXPIRED)" in capsys.readouterr().out

    def test_offline_shows_the_saved_copy_as_saved(self, tmp_path, capsys):
        self._run(tmp_path, _http_error(503), saved=CallsignInfo("W1AW", name="OLD NAME"))
        out = capsys.readouterr().out
        assert "Lookup failed" in out and "OLD NAME" in out
        assert "may be out of date" in out

    def test_a_live_answer_beats_the_saved_copy(self, tmp_path, capsys):
        self._run(tmp_path, _answer(CLUB), saved=CallsignInfo("W1AW", name="OLD NAME"))
        out = capsys.readouterr().out
        assert "ARRL HQ" in out and "OLD NAME" not in out

    def test_the_screen_names_who_is_asked(self, tmp_path, capsys):
        self._run(tmp_path, _answer(CLUB))
        assert "callook.info" in capsys.readouterr().out


def _station(name, minutes_ago, fof2=8.6, mufd=28.8, **extra):
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return dict({"time": t.strftime("%Y-%m-%dT%H:%M:%S"), "fof2": fof2, "mufd": mufd,
                 "hmf2": 241.8, "station": {"name": name, "latitude": "30.4",
                                            "longitude": "262.3", "code": "XX"}}, **extra)


class TestIonosonde:
    def _get(self, rows):
        with _answer(rows):
            return propagation.get_ionosonde_data()

    def test_reads_the_fields_the_service_sends(self):
        s = self._get([_station("Austin, TX, USA", 10)]).data["stations"][0]
        assert (s["name"], s["fof2"], s["muf"]) == ("Austin, TX, USA", 8.6, 28.8)
        assert 9 <= s["age_min"] <= 11

    def test_old_stations_are_counted_not_shown(self):
        rows = [_station("Dead", 60 * 24 * 400, mufd=99.0)] * 40 + [_station("Live", 10)]
        r = self._get(rows)
        assert [s["name"] for s in r.data["stations"]] == ["Live"]
        assert (r.data["count"], r.data["total"]) == (1, 41)
        assert "99" not in r.message

    def test_the_limit_is_two_hours_and_the_newest_is_first(self):
        r = self._get([_station("B", 110), _station("Late", 130), _station("A", 5)])
        assert [s["name"] for s in r.data["stations"]] == ["A", "B"]
        assert "last 2 hours" in r.message

    def test_all_old_is_a_failure_that_says_so(self):
        r = self._get([_station("Dead", 60 * 24 * 400)])
        assert not r.success and "1 station" in r.message and "clock" in r.message

    def test_a_time_ahead_or_unreadable_is_not_current(self):
        r = self._get([_station("Ahead", -120), _station("Bad", 5, time="soon"),
                       _station("NoTime", 5, time=None), "junk", _station("Live", 5)])
        assert [s["name"] for s in r.data["stations"]] == ["Live"]

    def test_text_from_outside_is_cleaned_and_never_a_number(self):
        s = self._get([_station("A\x1b[2J", 5, fof2="n/a", mufd=True)]).data["stations"][0]
        assert (s["name"], s["fof2"], s["muf"]) == ("A[2J", None, None)

    def test_missing_values_stay_missing(self):
        s = self._get([_station("Live", 5, fof2=None, mufd=None)]).data["stations"][0]
        assert s["fof2"] is None and s["muf"] is None

    def test_no_worldwide_average(self):
        r = self._get([_station("Day", 5, mufd=30.0), _station("Night", 5, mufd=10.0)])
        assert "avg_muf" not in r.data and "20.0" not in r.message

    def test_screen_shows_names_ages_and_the_left_out(self):
        from handlers.propagation import PropagationHandler
        h = PropagationHandler()
        h.set_context(make_handler_context())
        seen = []
        h.ctx.dialog.textbox = lambda title, text, **k: seen.append(text)  # it scrolls
        with _answer([_station("Austin, TX, USA", 10), _station("Dead", 99999)]):
            h._show_ionosonde()
        head = next(ln for ln in seen[0].splitlines() if ln.startswith("Station"))
        row = next(ln for ln in seen[0].splitlines() if ln.startswith("Austin, TX, USA"))
        assert head.split()[1:3] == ["foF2", "MUF"]
        assert row.split()[3:] == ["8.6", "28.8", "10", "min", "ago"]
        assert "1 of 2" in seen[0] and "Average" not in seen[0]


def test_voacap_is_not_offered_without_a_service():
    from handlers.propagation import PropagationHandler
    h = PropagationHandler()
    h.set_context(make_handler_context())
    tags = []
    h.ctx.dialog.menu = lambda t, m, choices, **k: tags.extend(c[0] for c in choices)
    h._propagation_menu()
    assert "ionosonde" in tags and "voacap" not in tags
    assert not hasattr(propagation, "get_voacap_online")
