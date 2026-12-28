"""TUI "Open map in browser" opens the LIVE map.

It used to write a snapshot copy of web/node_map.html, and looked for it in
src/web/, which does not exist: the item always ended in "Map Not Found". The
page's libraries are relative since MAP-OFF slice 1, so a copy in the home
folder could not draw either. The item now opens the map server's own page and
offers to start the server when it is stopped.
"""
from unittest.mock import patch

import pytest

from launcher_tui.handlers.ai_tools import AIToolsHandler

IPS = "utils.map_data_service.get_all_ips"
PORT = "utils.service_check.check_port"


class _Dialog:
    def __init__(self, yes=True):
        self.yes, self.boxes, self.asked = yes, [], []

    def msgbox(self, title, text, **kw):
        self.boxes.append(f"{title}\n{text}")

    def infobox(self, *a, **kw):
        pass

    def yesno(self, title, text, default_no=False, **kw):
        self.default_no = default_no
        self.asked.append(f"{title}\n{text}")
        return self.yes


class _Ctx:
    def __init__(self, yes):
        self.dialog = _Dialog(yes)


def _run(monkeypatch, tmp_path, *, up, headless=False, yes=True, start_works=True,
         lan=True):
    """Run the item; `up` is whether :5000 answers. Returns (dialog, opened, starts)."""
    h = AIToolsHandler()
    h.ctx = _Ctx(yes)
    state, opened, starts = {"up": up}, [], []

    def start():
        starts.append(1)
        state["up"] = start_works

    monkeypatch.setattr(h, "_open_in_browser", opened.append)
    monkeypatch.setattr(h, "_start_map_server", start)
    monkeypatch.setattr(h, "_is_headless", lambda: headless)
    monkeypatch.setattr("utils.paths.get_real_user_home", lambda: tmp_path)
    with patch(PORT, side_effect=lambda port, host="localhost", **k: port == 5000
                  and state["up"] and (lan or host.startswith("127."))), \
            patch(IPS, return_value=["192.0.2.7", "2001:db8::7", "127.0.1.1"]):
        h._open_live_map_browser()
    assert not list(tmp_path.rglob("*.html")), "a snapshot copy was written"
    return h.ctx.dialog, opened, starts


def test_running_server_is_opened_live(monkeypatch, tmp_path):
    dialog, opened, starts = _run(monkeypatch, tmp_path, up=True)
    assert opened == ["http://127.0.0.1:5000/"]
    assert not starts and not dialog.asked
    assert "http://192.0.2.7:5000" in dialog.boxes[0]


def test_headless_names_addresses_another_device_can_open(monkeypatch, tmp_path):
    dialog, opened, _ = _run(monkeypatch, tmp_path, up=True, headless=True)
    assert opened == []                      # nothing here can show a page
    text = "\n".join(dialog.boxes)
    assert "http://192.0.2.7:5000" in text
    assert "127.0.0.1" not in text           # that is the reader's own device
    assert "2001:db8" not in text            # the server listens on IPv4 only


def test_stopped_server_is_started_only_after_yes(monkeypatch, tmp_path):
    dialog, opened, starts = _run(monkeypatch, tmp_path, up=False)
    assert dialog.asked and starts == [1]
    assert opened == ["http://127.0.0.1:5000/"]


def test_no_leaves_the_server_stopped(monkeypatch, tmp_path):
    _, opened, starts = _run(monkeypatch, tmp_path, up=False, yes=False)
    assert not starts and not opened


@pytest.mark.parametrize("headless", [False, True])
def test_a_failed_start_opens_nothing(monkeypatch, tmp_path, headless):
    dialog, opened, starts = _run(monkeypatch, tmp_path, up=False,
                                  start_works=False, headless=headless)
    assert starts == [1] and not opened
    assert not any("192.0.2.7" in b for b in dialog.boxes)


@pytest.mark.parametrize("headless", [False, True])
def test_a_loopback_only_server_promises_no_lan_address(monkeypatch, tmp_path, headless):
    dialog, opened, _ = _run(monkeypatch, tmp_path, up=True, lan=False, headless=headless)
    text = "\n".join(dialog.boxes)
    assert "192.0.2.7" not in text and "only on this box" in text
    assert bool(opened) is (not headless)


def test_the_menu_row_reaches_the_item(monkeypatch):
    h = AIToolsHandler()
    h.ctx = _Ctx(True)
    picks = iter(["browser", "back"])
    h.ctx.dialog.menu = lambda *a, **k: next(picks)
    ran = []
    h.ctx.safe_call = lambda label, fn: ran.append(fn)
    with patch(PORT, return_value=False):
        h._open_live_map()
    assert ran == [h._open_live_map_browser]


# ------------------------------------------------- the start it leads into
def _start(monkeypatch, *, installed, enabled, yes=False, comes_up=True, enable_ok=True,
           lan=True, refused="", slow=0, port=5000, up=False, call="_start_map_server"):
    """Drive the real start code; returns (dialog, what it did, in order)."""
    h = AIToolsHandler()
    h.ctx = _Ctx(yes)
    did, st = [], {"up": up, "enabled": enabled, "wait": 0}

    def start(name, *a, **k):
        did.append(f"start {name}")
        if refused:
            return False, refused
        st["up"], st["wait"] = comes_up, slow
        return True, ""

    def answers(p, host="localhost", **k):
        if st["up"] and st["wait"]:
            st["wait"] -= 1
            return False
        return p == port and st["up"] and (lan or not host.startswith("192."))

    def enable(name, *a, **k):
        did.append(f"enable {name}")
        st["enabled"] = enable_ok
        return enable_ok, "" if enable_ok else "unit is masked"

    class Server:
        def __init__(self, port):
            did.append("in-process")

        def start_background(self):
            st["up"] = True

    mod = "launcher_tui.handlers.ai_tools."
    monkeypatch.setattr(mod + "is_service_unit_installed", lambda n: installed)
    monkeypatch.setattr(mod + "start_service", start)
    monkeypatch.setattr(mod + "time.sleep", lambda s: None)
    monkeypatch.setattr("utils.service_check.is_service_unit_installed", lambda n: installed)
    monkeypatch.setattr("utils.service_check.enable_service", enable)
    monkeypatch.setattr("utils.service_check.check_systemd_service",
                        lambda n, *a, **k: (st["up"], st["enabled"]))
    monkeypatch.setattr("utils.map_data_service.MapServer", Server)
    with patch(PORT, side_effect=answers), \
            patch(IPS, return_value=["192.0.2.7", "2001:db8::7"]):
        getattr(h, call)()
    return h.ctx.dialog, did


def test_a_switched_off_service_stays_off_without_a_yes(monkeypatch):
    dialog, did = _start(monkeypatch, installed=True, enabled=False)
    assert did == []                          # above all: no second server
    assert "switched off" in dialog.asked[0] and dialog.default_no
    assert not dialog.boxes                   # and no "failed to start"


def test_a_switched_off_service_is_switched_on_after_a_yes(monkeypatch):
    dialog, did = _start(monkeypatch, installed=True, enabled=False, yes=True)
    assert did == ["enable meshforge-map", "start meshforge-map"]
    assert "192.0.2.7" in dialog.boxes[-1] and "2001:db8" not in dialog.boxes[-1]


def test_a_refused_switch_on_says_why(monkeypatch):
    dialog, did = _start(monkeypatch, installed=True, enabled=False, yes=True, enable_ok=False)
    assert did == ["enable meshforge-map"] and "unit is masked" in dialog.boxes[-1]


def test_a_service_that_does_not_answer_gets_no_second_server(monkeypatch):
    dialog, did = _start(monkeypatch, installed=True, enabled=True, comes_up=False)
    assert did == ["start meshforge-map"] and not dialog.asked
    assert "will start at every boot" not in dialog.boxes[-1]
    assert "Not Answering" in dialog.boxes[-1]


@pytest.mark.parametrize("lan", [False, True])
def test_no_service_uses_the_in_process_server(monkeypatch, lan):
    dialog, did = _start(monkeypatch, installed=False, enabled=False, lan=lan)
    assert did == ["in-process"]
    assert ("192.0.2.7" in dialog.boxes[-1]) is lan


@pytest.mark.parametrize("enabled,want", [(False, []), (True, ["start meshforge-map"])])
def test_auto_start_never_adds_a_server_beside_the_service(monkeypatch, tmp_path, enabled, want):
    cfg = tmp_path / "map_settings.json"
    cfg.write_text('{"auto_open_map": true}')
    monkeypatch.setattr(AIToolsHandler, "_get_map_settings_file", lambda self: cfg)
    dialog, did = _start(monkeypatch, installed=True, enabled=enabled, comes_up=False,
                         call="_maybe_auto_start_map")
    assert did == want and not dialog.boxes


def test_auto_start_needs_the_setting(monkeypatch, tmp_path):
    cfg = tmp_path / "map_settings.json"
    cfg.write_text('{"auto_open_map": false}')
    monkeypatch.setattr(AIToolsHandler, "_get_map_settings_file", lambda self: cfg)
    _, did = _start(monkeypatch, installed=True, enabled=True, call="_maybe_auto_start_map")
    assert did == []


def test_a_refused_start_gives_the_reason_not_a_slow_box(monkeypatch):
    dialog, _ = _start(monkeypatch, installed=True, enabled=True, refused="authentication required")
    assert "authentication required" in dialog.boxes[-1] and "slow" not in dialog.boxes[-1]


def test_a_map_that_needs_some_seconds_is_waited_for(monkeypatch):
    dialog, _ = _start(monkeypatch, installed=True, enabled=True, slow=12)
    assert "Map Server Started" in dialog.boxes[-1]


def test_switched_on_but_silent_says_it_stays_on(monkeypatch):
    dialog, _ = _start(monkeypatch, installed=True, enabled=False, yes=True, comes_up=False)
    assert "Not Answering" in dialog.boxes[-1] and "will start at every boot" in dialog.boxes[-1]


@pytest.mark.parametrize("lan", [False, True])
def test_already_running_names_only_what_answers(monkeypatch, lan):
    dialog, did = _start(monkeypatch, installed=True, enabled=True, up=True, lan=lan)
    assert did == [] and "already running" in dialog.boxes[-1]
    assert ("192.0.2.7" in dialog.boxes[-1]) is lan
