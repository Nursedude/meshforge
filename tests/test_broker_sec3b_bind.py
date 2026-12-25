"""SEC-3/B — generated broker binds loopback unless the operator says LAN.

Grill record: ``.claude/plans/mqtt_sec_grill_2026_11_03.md`` (operator-led,
2026-11-03): S1 generated configs bind loopback by default, LAN only on the
operator's word (a WiFi radio needs it), anonymous on a LAN listener REFUSED;
S2 password + TLS off + non-loopback broker -> Save ASKS, default No.

Measured 2026-12-04 on the manager box (mosquitto 2.0.21, scratch config, spare
port, `ss -ltn`):
- ``listener N 127.0.0.1``      -> 127.0.0.1:N only
- ``listener N localhost``      -> 127.0.0.1:N AND [::1]:N (mosquitto's own
  no-listener default; a client resolving localhost to ::1 still connects)
- ``listener N`` + ``bind_address 127.0.0.1`` (the OLD template shape) ->
  "'bind_address' option is now deprecated", then "Address already in use"
  (n=1, with this box's own broker holding 1883). BELIEVED, not measured on
  a clean box: bind_address configures the DEFAULT listener (1883), never the
  ``listener`` line — either way the template's bind line was not the
  control, so the address goes on the listener line.
"""
import os
import sys
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
import utils.broker_profiles as bp  # noqa: E402
import utils.mosquitto_conf_scan as sc  # noqa: E402
from utils.broker_profiles import (  # noqa: E402
    BrokerProfile, create_custom_profile, create_private_profile,
    generate_mosquitto_conf,
)


def _listener_lines(conf):
    return [l.strip() for l in conf.splitlines()
            if l.strip().startswith("listener")]


# --- S1: the generator ------------------------------------------------------

def test_default_private_profile_listens_on_loopback_only():
    conf = generate_mosquitto_conf(create_private_profile(password="pw"))
    assert _listener_lines(conf) == ["listener 1883 localhost"]


def test_template_carries_no_bind_address_line():
    """bind_address never bound the listener (measured, module docstring) —
    a line that reads as the control but is not one must not be written."""
    for lan in (False, True):
        p = create_private_profile(password="pw")
        p.lan_listener = lan
        conf = generate_mosquitto_conf(p)
        assert not [l for l in conf.splitlines()
                    if l.strip().startswith("bind_address")]


def test_lan_listener_with_auth_listens_on_every_interface():
    p = create_private_profile(password="pw")
    p.lan_listener = True
    assert _listener_lines(generate_mosquitto_conf(p)) == ["listener 1883"]


def test_profile_default_is_loopback():
    assert BrokerProfile(name="x", broker_type="private",
                         host="localhost", port=1883).lan_listener is False


def test_store_written_before_the_field_loads_as_loopback():
    old = asdict(create_private_profile(password="pw"))
    old.pop("lan_listener", None)
    assert BrokerProfile(**old).lan_listener is False


@pytest.mark.parametrize("anon,user,pw", [
    (True, "meshforge", "pw"),   # anonymous flag on
    (False, "", ""),             # no account at all
    (False, "meshforge", ""),    # account, no password
])
def test_lan_listener_without_auth_is_refused(anon, user, pw):
    p = create_private_profile(password="x")
    p.lan_listener, p.allow_anonymous = True, anon
    p.username, p.password = user, pw
    assert bp.listener_refusal(p)
    with pytest.raises(bp.BrokerConfigRefused):
        generate_mosquitto_conf(p)


def test_anonymous_on_loopback_is_not_refused():
    p = create_private_profile(password="x")
    p.allow_anonymous = True
    assert bp.listener_refusal(p) is None
    assert "allow_anonymous true" in generate_mosquitto_conf(p)


def test_install_refuses_before_touching_any_file():
    p = create_private_profile(password="x")
    p.lan_listener, p.allow_anonymous = True, True
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.atomic_write_text") as w, \
            patch("utils.broker_profiles.subprocess.run") as run:
        ok, msg = bp.install_mosquitto_config(p)
    assert ok is False
    assert "anonymous" in msg.lower() or "password" in msg.lower()
    w.assert_not_called()
    run.assert_not_called()


# --- S1: the TUI — LAN only on the operator's word ---------------------------

def _broker():
    from handlers.broker import BrokerHandler
    ctx = make_handler_context()
    h = BrokerHandler()
    h.set_context(ctx)
    return h, ctx


def _calls(ctx, kind, title=None):
    return [c for c in ctx.dialog.calls
            if c[0] == kind and (title is None or c[1][0] == title)]


class _Store:
    def __init__(self, profiles):
        self.profiles = dict(profiles)
        self.saves = []

    def load(self):
        return dict(self.profiles)

    def save(self, p):
        self.saves.append({k: asdict(v) for k, v in p.items()})
        self.profiles = dict(p)
        return True


def _detail(store, name, menu, yes=(), installed=("absent", "")):
    # installed_listener pinned: never the real /etc file (ambient state)
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("utils.broker_profiles.installed_listener", return_value=installed), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        h, ctx = _broker()
        ctx.dialog._menu_returns = list(menu) + ["back"]
        ctx.dialog._yesno_returns = list(yes)
        h._profile_detail_menu(name, store.load())
    return ctx


def test_detail_menu_shows_the_listener_and_offers_the_toggle():
    store = _Store({"meshforge_private": create_private_profile(
        name="meshforge_private", password="pw")})
    ctx = _detail(store, "meshforge_private", [])
    title, text, choices = _calls(ctx, "menu")[0][1]
    assert "Profile setting: LAN listener OFF" in text
    assert "lan" in [t for t, _ in choices]


def test_lan_toggle_on_needs_a_yes_and_saves():
    store = _Store({"meshforge_private": create_private_profile(
        name="meshforge_private", password="pw")})
    _detail(store, "meshforge_private", ["lan"], yes=[True])
    assert store.saves and store.saves[-1]["meshforge_private"]["lan_listener"] is True


def test_lan_toggle_declined_saves_nothing():
    store = _Store({"meshforge_private": create_private_profile(
        name="meshforge_private", password="pw")})
    ctx = _detail(store, "meshforge_private", ["lan"], yes=[False])
    assert not store.saves
    assert _calls(ctx, "yesno")[0][2].get("default_no") is True


def test_lan_toggle_on_an_anonymous_profile_is_refused_and_says_why():
    p = create_private_profile(name="meshforge_private", password="pw")
    p.allow_anonymous = True
    store = _Store({"meshforge_private": p})
    ctx = _detail(store, "meshforge_private", ["lan"], yes=[True])
    assert not store.saves
    assert any("anonymous" in c[1][1].lower() for c in _calls(ctx, "msgbox"))


def test_lan_toggle_off_saves_loopback():
    p = create_private_profile(name="meshforge_private", password="pw")
    p.lan_listener = True
    store = _Store({"meshforge_private": p})
    _detail(store, "meshforge_private", ["lan"], yes=[True])
    assert store.saves[-1]["meshforge_private"]["lan_listener"] is False


def test_conf_preview_of_a_refused_profile_shows_the_refusal_not_a_crash():
    p = create_private_profile(name="meshforge_private", password="pw")
    p.lan_listener, p.allow_anonymous = True, True
    store = _Store({"meshforge_private": p})
    ctx = _detail(store, "meshforge_private", ["conf"])
    assert any("refused" in c[1][1].lower() for c in _calls(ctx, "msgbox"))


# --- item 2: applying a LOCAL broker to THIS box's radio ---------------------
# The apply writes through `meshtastic --host localhost` = meshtasticd on THIS
# box, whose MQTT client runs here. Measured 2026-12-04 (this box's journal):
# meshtasticd "Connecting directly to MQTT server localhost, port: 1883" ->
# "MQTT connected" x3 while mosquitto listened on 127.0.0.1:1883 only. So the
# apply never needs a LAN IP or a LAN listener (review r1 #1/#4/#5); radios on
# OTHER nodes are the Radio MQTT Setup screen's job.

def _apply(profile, store=None):
    store = store or _Store({profile.name: profile})
    seen = {}
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("remediation.propose_remediation",
                  side_effect=lambda c, t, f, a: seen.update(action=a[0], text=f)):
        h, ctx = _broker()
        ctx.get_meshtastic_cli = MagicMock(return_value="/usr/bin/meshtastic")
        with patch("utils.broker_profiles.get_meshtastic_mqtt_setup_argv",
                   wraps=bp.get_meshtastic_mqtt_setup_argv) as argv:
            h._apply_mqtt_to_radio(profile)
    return ctx, store, seen, argv


@pytest.mark.parametrize("make", [
    lambda: create_private_profile(name="meshforge_private", password="pw"),
    lambda: create_custom_profile(name="mine", host="localhost", port=1883),  # anonymous
])
def test_local_broker_apply_uses_localhost_asks_nothing_saves_nothing(make):
    p = make()
    ctx, store, seen, argv = _apply(p)
    assert not _calls(ctx, "inputbox") and not _calls(ctx, "menu")
    assert not _calls(ctx, "yesno")
    assert argv.call_args.kwargs.get("host") is None      # profile.host verbatim
    assert "localhost" in seen["text"]
    assert "action" in seen
    assert not store.saves


def test_apply_success_text_never_says_wifi():
    p = create_private_profile(name="meshforge_private", password="pw")
    _, _, seen, _ = _apply(p)
    with patch("subprocess.run",
               return_value=MagicMock(returncode=0, stdout="", stderr="")):
        ok, msg = seen["action"].apply()
    assert ok is True
    assert "wifi" not in msg.lower()
    assert "localhost" in msg


def _radio_setup(p, installed=("absent", "")):
    p.is_active = True
    store = _Store({p.name: p})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("utils.broker_profiles.installed_listener",
                  return_value=installed):
        h, ctx = _broker()
        h._radio_mqtt_setup()
    return [c for c in _calls(ctx, "msgbox", "Radio MQTT Setup")][0][1][1]


def test_radio_setup_commands_screen_names_a_loopback_private_broker():
    text = _radio_setup(create_private_profile(name="meshforge_private", password="pw"),
                        installed=("loopback", "listener 1883 localhost"))
    assert "loopback only" in text.lower()


def test_radio_setup_warning_is_private_only():
    """r1 nit: a CUSTOM localhost broker is not MeshForge's to configure —
    no 'LAN listener' menu exists for it."""
    text = _radio_setup(create_custom_profile(name="mine", host="localhost", port=1883),
                        installed=("loopback", "listener 1883 localhost"))
    assert "loopback only" not in text.lower()


def test_to_mqtt_config_uses_the_one_loopback_rule():
    """r1 nit (hfm #5): ::1 is loopback everywhere or nowhere."""
    p = create_custom_profile(name="v6", host="::1", port=1883)
    assert p.to_mqtt_config()["reconnect_delay"] == \
        create_custom_profile(name="v4", host="localhost", port=1883).to_mqtt_config()["reconnect_delay"]


# --- r1 #2: the INSTALLED listener, measured — never the profile's intent ----

@pytest.mark.parametrize("body,state", [
    ("listener 1883 localhost\n", "loopback"),
    ("listener 1883 127.0.0.1\nlistener 1883 ::1\n", "loopback"),
    ("listener 1883\nbind_address 0.0.0.0\n", "lan"),          # pre-0.8.0 file
    ("listener 1883 localhost\nlistener 8883\n", "lan"),       # any open one
    ("listener 1883 192.168.1.5\n", "lan"),
    ("# listener 1883\nprotocol mqtt\n", "unknown"),            # no listener line
])
def test_installed_listener_reads_the_file(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_text(body)
    assert bp.installed_listener(f)[0] == state


def test_installed_listener_absent_and_unreadable(tmp_path):
    assert bp.installed_listener(tmp_path / "nope.conf")[0] == "absent"
    d = tmp_path / "dir.conf"
    d.mkdir()                                  # reading a directory -> OSError
    assert bp.installed_listener(d)[0] == "unreadable"


def test_detail_menu_says_when_the_installed_config_differs():
    """The pre-0.8.0 upgrade case: profile loads loopback, the installed
    file still listens everywhere. The screen must say the INSTALLED truth."""
    store = _Store({"meshforge_private": create_private_profile(
        name="meshforge_private", password="pw")})
    ctx = _detail(store, "meshforge_private", [], installed=("lan", "listener 1883"))
    text = _calls(ctx, "menu")[0][1][1]
    assert "Installed: LAN" in text
    assert "differs" in text.lower()


@pytest.mark.parametrize("state", ["unreadable", "unknown"])
def test_detail_menu_says_unknown_never_loopback_when_unobservable(state):
    store = _Store({"meshforge_private": create_private_profile(
        name="meshforge_private", password="pw")})
    ctx = _detail(store, "meshforge_private", [], installed=(state, "x"))
    text = _calls(ctx, "menu")[0][1][1]
    assert "Installed: UNKNOWN" in text


# --- r1 #3: an install that NARROWS a LAN broker asks first ----------------

def _install(profile, installed, yes=()):
    with patch("utils.broker_profiles.installed_listener", return_value=installed), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]), \
            patch("handlers.broker.install_mosquitto_config",
                  return_value=(True, "written")) as inst:
        h, ctx = _broker()
        ctx.dialog._yesno_returns = list(yes)
        h._install_broker_config(profile)
    return ctx, inst


def test_install_narrowing_lan_to_loopback_asks_default_no_and_no_writes_nothing():
    p = create_private_profile(name="meshforge_private", password="pw")
    ctx, inst = _install(p, ("lan", "listener 1883"), yes=[False])
    (q,) = _calls(ctx, "yesno", "Broker Leaves the LAN")
    assert q[2].get("default_no") is True
    inst.assert_not_called()


def test_install_narrowing_yes_installs():
    p = create_private_profile(name="meshforge_private", password="pw")
    ctx, inst = _install(p, ("lan", "listener 1883"), yes=[True, False])
    inst.assert_called_once()


@pytest.mark.parametrize("installed", [("loopback", ""), ("absent", "")])
def test_install_that_does_not_narrow_never_asks(installed):
    p = create_private_profile(name="meshforge_private", password="pw")
    ctx, inst = _install(p, installed, yes=[False])
    assert not _calls(ctx, "yesno", "Broker Leaves the LAN")
    inst.assert_called_once()


def test_private_setup_rerun_keeps_an_earlier_lan_choice():
    old = create_private_profile(name="meshforge_private", password="old")
    old.lan_listener = True
    store = _Store({"meshforge_private": old})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.os.geteuid", return_value=1000), \
            patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch.object(__import__("handlers.broker", fromlist=["x"]).BrokerHandler,
                         "_apply_profile_to_mqtt"):
        h, ctx = _broker()
        ctx.dialog._inputbox_returns = ["LongFast", "US", "meshforge", "newpw"]
        ctx.dialog._yesno_returns = [True]           # Replace Profile? -> yes
        h._setup_private_broker()
    assert store.saves[-1]["meshforge_private"]["lan_listener"] is True
    assert store.saves[-1]["meshforge_private"]["password"] == "newpw"


# --- S2: password in the clear to a non-loopback broker ---------------------

def _custom(inputs, yes=()):
    store = _Store({})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch.object(__import__("handlers.broker", fromlist=["x"]).BrokerHandler,
                         "_apply_profile_to_mqtt"):
        h, ctx = _broker()
        ctx.dialog._inputbox_returns = list(inputs)
        ctx.dialog._yesno_returns = list(yes)
        h._setup_custom_broker()
    return ctx, store


PLAIN_PW_REMOTE = ["mine", "mqtt.b.example", "1883", "bob", "bobpw", "US", "LongFast", ""]


def test_s2_plaintext_password_to_a_remote_broker_asks_default_no():
    ctx, store = _custom(PLAIN_PW_REMOTE, yes=[False])
    (q,) = _calls(ctx, "yesno", "Password Sent Unencrypted")
    assert q[2].get("default_no") is True
    assert "mqtt.b.example:1883" in q[1][1]
    assert "bobpw" not in q[1][1]
    assert not store.saves


def test_s2_yes_saves():
    ctx, store = _custom(PLAIN_PW_REMOTE, yes=[True])
    assert store.saves and store.saves[-1]["mine"]["password"] == "bobpw"


@pytest.mark.parametrize("inputs", [
    ["mine", "mqtt.b.example", "8883", "bob", "bobpw", "US", "LongFast", ""],  # TLS
    ["mine", "localhost", "1883", "bob", "bobpw", "US", "LongFast", ""],       # loopback
    ["mine", "127.0.0.1", "1883", "bob", "bobpw", "US", "LongFast", ""],
    ["mine", "mqtt.b.example", "1883", "", "US", "LongFast", ""],              # no password
])
def test_s2_no_question_when_nothing_is_sent_in_the_clear(inputs):
    ctx, store = _custom(inputs)
    assert not _calls(ctx, "yesno", "Password Sent Unencrypted")
    assert store.saves


def test_private_setup_summary_says_the_listener():
    store = _Store({})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.os.geteuid", return_value=1000), \
            patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]), \
            patch.object(__import__("handlers.broker", fromlist=["x"]).BrokerHandler,
                         "_apply_profile_to_mqtt"):
        h, ctx = _broker()
        ctx.dialog._inputbox_returns = ["LongFast", "US", "meshforge", "typedpw"]
        h._setup_private_broker()
    (box,) = _calls(ctx, "msgbox", "Setup Complete")
    assert "Profile setting: LAN listener OFF" in box[1][1]
    assert "Installed: no MeshForge broker config yet" in box[1][1]
    assert store.saves[-1]["meshforge_private"]["lan_listener"] is False


# --- r2 (Fable, by running) — ONE reach rule for every screen ---------------
# r2 #1 important: Radio MQTT Setup said "LOOPBACK ONLY" from the profile's
# INTENT under "Installed: LAN" / "Installed: UNKNOWN" — the same defect kind
# as r1 #2 at a second site -> the seam: what OTHER nodes can reach is read
# from the installed file, one helper, every screen.

@pytest.mark.parametrize("installed,must,must_not", [
    (("lan", "listener 1883"), [], ["loopback only"]),
    (("loopback", "listener 1883 localhost"), ["loopback only"], []),
    (("unreadable", "PermissionError"), ["unknown"], ["loopback only"]),
    (("unknown", "no listener line"), ["unknown"], ["loopback only"]),
    (("absent", ""), ["no meshforge broker config"], ["loopback only"]),
])
def test_radio_setup_reach_comes_from_the_installed_file(installed, must, must_not):
    p = create_private_profile(name="meshforge_private", password="pw")
    p.is_active = True
    store = _Store({p.name: p})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("utils.broker_profiles.installed_listener", return_value=installed), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        h, ctx = _broker()
        h._radio_mqtt_setup()
    text = _calls(ctx, "msgbox", "Radio MQTT Setup")[0][1][1].lower()
    for m in must:
        assert m in text
    for m in must_not:
        assert m not in text
    assert "installed:" in text                      # r2 M35: the line is pinned


@pytest.mark.parametrize("installed", [("unknown", "x"), ("unreadable", "x")])
def test_install_over_an_unobservable_config_asks_too(installed):
    """r2 #2: unreadable/unknown may be LAN — ask, default No, never assume."""
    p = create_private_profile(name="meshforge_private", password="pw")
    ctx, inst = _install(p, installed, yes=[False])
    (q,) = _calls(ctx, "yesno", "Broker Leaves the LAN")
    assert q[2].get("default_no") is True
    inst.assert_not_called()


def test_install_of_a_lan_profile_over_lan_never_asks():
    """r2 M29: only a NARROWING asks."""
    p = create_private_profile(name="meshforge_private", password="pw")
    p.lan_listener = True
    ctx, inst = _install(p, ("lan", "listener 1883"), yes=[False])
    assert not _calls(ctx, "yesno", "Broker Leaves the LAN")
    inst.assert_called_once()


@pytest.mark.parametrize("host,loop", [
    ("127.0.0.2", True), ("LOCALHOST", True), ("localhost.", True),
    ("ip6-localhost", True), ("[::1]", True), ("0:0:0:0:0:0:0:1", True),
    ("127.example.com", False), ("127.", False), ("192.0.2.5", False),
    ("0.0.0.0", False), ("::", False), ("mqtt.example.net", False), ("", False),
])
def test_is_loopback_host_is_an_address_rule_not_a_prefix(host, loop):
    """r2 #3/#4 + M08/M14."""
    assert bp.is_loopback_host(host) is loop


@pytest.mark.parametrize("body,state", [
    ("listener 1883 127.example.com\n", "lan"),                 # r2 #3
    ("listener 0 /run/mosquitto/mqtt.sock\n", "loopback"),      # r2 #4 unix socket
    ("listener 1883 [::1]\n", "loopback"),
    ("listener 1883 127.0.0.2\n", "loopback"),                  # M08
    ("listener 1883 localhost # listener 1884\n", "loopback"),  # M11 comment
    ("listener 1883 # localhost\n", "lan"),                     # M11 comment hides no address
])
def test_installed_listener_r2_forms(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_text(body)
    assert bp.installed_listener(f)[0] == state


@pytest.mark.parametrize("body,state", [
    ("listener 1883 /run/m.sock\n", "lan"),
    ("listener 1883 /run/m.sock\nlistener 1884 127.0.0.1\n", "lan"),
    ("listener 1883 /run/m.sock #\t\nlistener #x \t#127.0.0.1\n", "lan"),  # Fable r4 repro
    ("listener #x \t#127.0.0.1\n", "loopback"),        # control: the repro's line 2
    ("listener 0 /run/m.sock\n", "loopback"),          # port 0: a socket path (:1474)
    ("listener 0 /run/m.sock\nlistener 1883 127.0.0.1\n", "loopback"),
])
def test_a_path_after_a_nonzero_port_is_a_tcp_host_not_a_socket(tmp_path, body, state):
    """SEC-3/B r2-r4 pre-existing: mosquitto 2.0.21 conf.c:1473-1478 makes the
    token a unix socket path ONLY when the port is 0; otherwise it is the TCP
    bind HOST (`cur_listener->host = token`). `listener 1883 /run/m.sock` read
    loopback — an unearned safe verdict. Now the one non-numeric-host rule
    (r2 #3 `127.example.com` → lan): a host the scan cannot prove loopback
    reads lan — never under-report. Known over-report, BY that rule: glibc
    getaddrinfo("/run/m.sock") = EAI_NONAME (measured 2026-12-06), so
    net.c:724-727 fails the listener and mosquitto.c:366-370 exits — no
    broker. Resolution-aware UNKNOWN for EVERY non-numeric host is a separate
    design call (code-review r1 N1), not this fix."""
    f = tmp_path / "meshforge.conf"
    f.write_text(body)
    assert bp.installed_listener(f)[0] == state


@pytest.mark.parametrize("user,pw", [("", "pw"), (" ", " "), ("meshforge", "  ")])
def test_lan_refusal_needs_real_credentials(user, pw):
    """r2 #5 + M04: blank-after-strip is no credential."""
    p = create_private_profile(password="x")
    p.lan_listener, p.allow_anonymous = True, False
    p.username, p.password = user, pw
    assert bp.listener_refusal(p)


@pytest.mark.parametrize("bad", [
    {"lan_listener": "false"}, {"lan_listener": 1}, {"lan_listener": None},
    {"port": "1883"}, {"port": "1883\nallow_anonymous true"}, {"port": 0},
    {"port": 70000}, {"port": True},
])
def test_store_values_the_author_cannot_have_meant_are_rejected_at_load(bad):
    """r2 #6 + #11 (hfm #3): a malformed profile is refused at the parse
    boundary (TypeError -> _parse_raw keeps it on disk, unshown) instead of
    generating a LAN listener or injecting config lines."""
    d = asdict(create_private_profile(password="pw"))
    d.update(bad)
    with pytest.raises(TypeError):
        BrokerProfile(**d)


def test_lan_toggle_failed_save_leaves_the_profile_loopback():
    """r2 M21."""
    p = create_private_profile(name="meshforge_private", password="pw")
    store = _Store({p.name: p})
    store.save = lambda prof: False
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("utils.broker_profiles.installed_listener", return_value=("absent", "")):
        h, ctx = _broker()
        ctx.dialog._yesno_returns = [True]
        ok = h._toggle_lan_listener(p.name, p, store.load())
    assert ok is False and p.lan_listener is False


def test_apply_text_never_claims_a_port_the_radio_is_not_given():
    """r2 #7: the argv sets mqtt.address only — say the host, not host:port."""
    p = create_custom_profile(name="mine", host="mqtt.b.example", port=1884)
    _, _, seen, _ = _apply(p)
    assert "mqtt.b.example" in seen["text"] and ":1884" not in seen["text"]


# --- install: passwd failure is a failure; the config is world-readable ----

_BROKER_PW = MagicMock(pw_uid=111, pw_gid=116)


def _real_install(tmp_path, passwd_rc, chowns=None, broker_user=_BROKER_PW,
                  profile=None, runs=None, chown_fails_on=None,
                  mosquitto_present=True):
    etc = tmp_path / "etc-mosquitto"
    conf = etc / "conf.d" / "meshforge.conf"
    if mosquitto_present:
        conf.parent.mkdir(parents=True)
    writes, chmods = [], []
    chowns = [] if chowns is None else chowns
    runs = [] if runs is None else runs
    p = profile or create_private_profile(password="pw")
    lookup = ({"side_effect": KeyError("mosquitto")} if broker_user is None
              else {"return_value": broker_user})

    def _chown(path, u, g):
        if chown_fails_on and str(path).endswith(chown_fails_on):
            raise OSError(1, "Operation not permitted")
        chowns.append((str(path), u, g))

    def _run(argv, **kw):
        runs.append(argv)
        return MagicMock(returncode=passwd_rc, stderr="boom", stdout="")

    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.pwd.getpwnam", **lookup) as getpw, \
            patch("utils.broker_profiles.os.chown", side_effect=_chown), \
            patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", conf), \
            patch("utils.broker_profiles.atomic_write_text",
                  side_effect=lambda path, text: writes.append(str(path))), \
            patch("utils.broker_profiles.os.chmod",
                  side_effect=lambda path, mode: chmods.append((str(path), mode))), \
            patch("utils.broker_profiles.subprocess.run", side_effect=_run):
        ok, msg = bp.install_mosquitto_config(p)
    _real_install.getpw_calls = getpw.call_count
    return ok, msg, writes, chmods, str(conf)


def test_install_passwd_failure_fails_and_writes_no_config(tmp_path):
    """r2 #9 (pre-existing): ok=True + a config whose password file was
    never written. Now the passwd file comes first; its failure is the
    install's failure and no listener config is written."""
    ok, msg, writes, _, conf = _real_install(tmp_path, passwd_rc=1)
    assert ok is False
    assert conf not in writes


def test_install_config_is_world_readable_so_viewer_mode_can_read_it(tmp_path):
    """r2 #8: atomic_write_text leaves 0600 -> a non-root TUI read UNKNOWN
    forever. The listener config carries no secret (password_file is a path)."""
    ok, msg, writes, chmods, conf = _real_install(tmp_path, passwd_rc=0)
    assert ok is True and conf in writes
    assert (conf, 0o644) in chmods


# --- the broker must be able to READ its secrets (measured 12-04) ------------
# mosquitto 2.0 drops root to its run user as soon as the config is read
# (package changelog, 2.0.0), then opens password_file/acl_file; an
# unreadable one is fatal (measured on 2.0.21: rc 13 "Unable to open
# acl_file"/"pwfile"). The install wrote both root-only (passwd root 0640,
# ACL mkstemp 0600) -> a first private-broker install never started.

_PASSWD = "/etc/mosquitto/meshforge_passwd"
_ACL = "/etc/mosquitto/meshforge_acl"


def test_install_hands_both_secret_files_to_the_broker_user_0600(tmp_path):
    chowns = []
    ok, msg, writes, chmods, _ = _real_install(tmp_path, 0, chowns)
    assert ok is True, msg
    for path in (_PASSWD, _ACL):
        assert (path, 111, 116) in chowns, path
        assert (path, 0o600) in chmods, path
        # never wider than the owner: the files carry the account
        assert not [m for pth, m in chmods if pth == path and m != 0o600]


def test_install_without_the_broker_user_refuses_before_any_write(tmp_path):
    runs = []
    ok, msg, writes, chmods, conf = _real_install(tmp_path, 0, broker_user=None,
                                                  runs=runs)
    assert ok is False
    assert "mosquitto" in msg and "user" in msg.lower()
    # review r1 #6: the password file is written by mosquitto_passwd, not
    # atomic_write_text — it must not have run either
    assert writes == [] and chmods == [] and runs == []


def test_mosquitto_not_installed_says_install_not_reinstall(tmp_path):
    """review r1 #1 important: the user lookup ran first and shadowed the
    not-installed branch (no package = no user) -> 'reinstall' advice for a
    package that was never there."""
    ok, msg, *_ = _real_install(tmp_path, 0, broker_user=None,
                                mosquitto_present=False)
    assert ok is False
    assert "not installed" in msg.lower() and "--reinstall" not in msg


def test_anonymous_install_never_needs_the_broker_user(tmp_path):
    """review r1 #2: an anonymous profile writes no passwd/ACL file."""
    p = create_private_profile(password="pw")
    p.allow_anonymous = True
    ok, msg, writes, chmods, conf = _real_install(tmp_path, 0, broker_user=None,
                                                  profile=p)
    assert _real_install.getpw_calls == 0
    assert "system user" not in msg
    assert ok is True, msg          # Fable r2 #6: not merely "not refused"


def test_acl_handoff_failure_says_the_acl_was_already_replaced(tmp_path):
    """review r1 #7: the new ACL is on disk (root 0600, unreadable by the
    broker) when its chown fails — the message must say so."""
    ok, msg, writes, *_ = _real_install(tmp_path, 0,
                                        chown_fails_on="meshforge_acl")
    assert ok is False
    assert "acl file was already replaced" in msg.lower()
    assert "password file was already updated" in msg.lower()
    # Fable r2 #7: the file on disk is root-only now — say what to do
    assert "re-run install mosquitto config" in msg.lower()


def test_passwd_handoff_failure_says_the_password_file_already_changed(tmp_path):
    """Fable r2 #6: a mutant moving ``passwd_written = True`` after the
    hand-off survived — nothing failed the chown on the password file."""
    ok, msg, writes, *_ = _real_install(tmp_path, 0,
                                        chown_fails_on="meshforge_passwd")
    assert ok is False
    assert "password file was already updated" in msg.lower()
    assert "acl" not in msg.lower().split("operation not permitted")[-1]


def test_acl_only_install_still_needs_and_uses_the_broker_user(tmp_path):
    """Fable r2 #6: guard narrowed to ``if writes_passwd`` survived — a
    non-anonymous ACL profile with a blank password writes ONLY the ACL."""
    p = create_private_profile(password="pw")
    p.password = ""
    chowns, runs = [], []
    ok, msg, writes, chmods, _ = _real_install(tmp_path, 0, chowns, profile=p,
                                               runs=runs)
    assert ok is True, msg
    assert runs == []                                    # no passwd file
    assert (_ACL, 111, 116) in chowns and (_ACL, 0o600) in chmods
    ok, msg, *_ = _real_install(tmp_path / "b", 0, broker_user=None, profile=p)
    assert ok is False and "system user" in msg


# --- r3 (Fable, by running) — intent never carries a reach claim ------------
# r3 #1 important: "Setup Complete" said "loopback only (... WiFi radios
# cannot reach it)" while the installed file listened on every interface —
# the same defect kind a THIRD time (r1 #2, r2 #1). Seam: _listener_line is
# the profile SETTING only and says nothing about reach; reach is
# _reach_lines / _installed_line alone.

def test_the_intent_line_makes_no_reach_claim():
    from handlers.broker import BrokerHandler
    for lan in (False, True):
        p = create_private_profile(password="pw")
        p.lan_listener = lan
        line = BrokerHandler._listener_line(p).lower()
        assert line.startswith("profile setting:")
        for word in ("reach", "cannot", "listens"):
            assert word not in line


def test_setup_complete_shows_the_installed_reach_not_intent():
    store = _Store({})
    with patch("handlers.broker.load_profiles", side_effect=store.load), \
            patch("handlers.broker.save_profiles", side_effect=store.save), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.os.geteuid", return_value=1000), \
            patch("utils.broker_profiles.installed_listener",
                  return_value=("lan", "listener 1883")), \
            patch.object(__import__("handlers.broker", fromlist=["x"]).BrokerHandler,
                         "_apply_profile_to_mqtt"):
        h, ctx = _broker()
        ctx.dialog._inputbox_returns = ["LongFast", "US", "meshforge", "typedpw"]
        h._setup_private_broker()
    (box,) = _calls(ctx, "msgbox", "Setup Complete")
    text = box[1][1]
    assert "Installed: LAN" in text
    assert "loopback only" not in text.lower()


@pytest.mark.parametrize("installed,bang", [
    (("loopback", "listener 1883 localhost"), "!! The installed config listens on LOOPBACK ONLY"),
    (("absent", ""), "!! No MeshForge broker config is installed yet"),
    (("unreadable", "PermissionError"), "!! Whether other nodes can reach this broker is UNKNOWN"),
    (("unknown", "no listener line"), "!! Whether other nodes can reach this broker is UNKNOWN"),
])
def test_reach_warning_lines_are_pinned(installed, bang):
    """r3 M-H05/H06/H18: the '!!' lines survived deletion — the needles were
    satisfied by the Installed: line."""
    from handlers.broker import BrokerHandler
    h = BrokerHandler()
    with patch("utils.broker_profiles.installed_listener", return_value=installed), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):   # pin: never the box's real /etc
        lines = h._reach_lines(create_private_profile(password="pw"))
    assert any(l.startswith(bang) for l in lines)


def test_reach_lan_has_no_warning():
    from handlers.broker import BrokerHandler
    with patch("utils.broker_profiles.installed_listener",
               return_value=("lan", "listener 1883")), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        lines = BrokerHandler()._reach_lines(create_private_profile(password="pw"))
    assert not [l for l in lines if l.startswith("!!")]


@pytest.mark.parametrize("port,ok", [(1, True), (65535, True), (65536, False), (0, False)])
def test_port_bounds(port, ok):
    """r3 B04."""
    d = asdict(create_private_profile(password="pw"))
    d["port"] = port
    if ok:
        assert BrokerProfile(**d).port == port
    else:
        with pytest.raises(TypeError):
            BrokerProfile(**d)


def test_whitespace_username_with_a_real_password_is_refused():
    """r3 B09."""
    p = create_private_profile(password="realpw")
    p.lan_listener, p.username = True, "  "
    assert bp.listener_refusal(p)


def test_padded_loopback_host_is_loopback():
    """r3 B19."""
    assert bp.is_loopback_host("  localhost ") is True


@pytest.mark.parametrize("field,bad", [
    ("username", 5), ("password", ["x"]), ("host", None), ("name", 3),
    ("allow_anonymous", "false"), ("acl_enabled", 0),
])
def test_r3_more_values_the_author_cannot_have_meant(field, bad):
    """r3 #5: username 5 loaded, then crashed listener_refusal; a string
    allow_anonymous loaded truthy."""
    d = asdict(create_private_profile(password="pw"))
    d[field] = bad
    with pytest.raises(TypeError):
        BrokerProfile(**d)


# --- r3 #2/#3: mosquitto_passwd -b never creates the file; -c always ----------
# Measured 2026-12-04 (mosquitto_passwd 2.0.21, scratch files): `-b` on a
# missing file -> rc 1 (a first install could never succeed); `-c -b`
# creates it; `-c -b` on an existing file REPLACES it with exactly one
# account (an old username no longer authenticates).

def _passwd_argv(tmp_path):
    conf = tmp_path / "conf.d" / "meshforge.conf"
    conf.parent.mkdir()
    seen = []
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.pwd.getpwnam", return_value=MagicMock(pw_uid=111, pw_gid=116)), \
            patch("utils.broker_profiles.os.chown"), \
            patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", conf), \
            patch("utils.broker_profiles.atomic_write_text"), \
            patch("utils.broker_profiles.os.chmod"), \
            patch("utils.broker_profiles.subprocess.run",
                  side_effect=lambda argv, **kw: seen.append(argv) or
                  MagicMock(returncode=0, stderr="", stdout="")):
        ok, _ = bp.install_mosquitto_config(p)
    return ok, seen


def test_installer_creates_the_password_file_fresh(tmp_path):
    ok, seen = _passwd_argv(tmp_path)
    assert ok is True
    (argv,) = seen
    assert argv[:3] == ["mosquitto_passwd", "-c", "-b"]


def test_installer_partial_failure_says_the_password_file_already_changed(tmp_path):
    """r3 #7: passwd written, then the ACL write fails -> say so."""
    conf = tmp_path / "conf.d" / "meshforge.conf"
    conf.parent.mkdir()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.pwd.getpwnam", return_value=MagicMock(pw_uid=111, pw_gid=116)), \
            patch("utils.broker_profiles.os.chown"), \
            patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", conf), \
            patch("utils.broker_profiles.atomic_write_text",
                  side_effect=OSError(28, "No space left on device")), \
            patch("utils.broker_profiles.os.chmod"), \
            patch("utils.broker_profiles.subprocess.run",
                  return_value=MagicMock(returncode=0, stderr="", stdout="")):
        ok, msg = bp.install_mosquitto_config(p)
    assert ok is False
    assert "password file was already updated" in msg.lower()


def test_status_screen_reads_the_one_conf_path_constant(tmp_path):
    """r3 #8 (hfm #5): the status screen hardcoded the path beside
    MESHFORGE_CONF_PATH."""
    conf = tmp_path / "meshforge.conf"
    conf.write_text("listener 1883 localhost\n")
    with patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", conf), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.check_mosquitto_running", return_value=(True, "ok")), \
            patch("handlers.broker.subprocess.run",
                  return_value=MagicMock(returncode=0, stdout="", stderr="")):
        h, ctx = _broker()
        h._show_mosquitto_status()
    text = _calls(ctx, "textbox", "Mosquitto Status")[0][1][1]
    assert "MeshForge config: Installed" in text


@pytest.mark.parametrize("make,want", [
    (lambda c: None, "MeshForge config: Not installed"),
    (lambda c: c.symlink_to(c.parent / "gone"), "MeshForge config: UNKNOWN ("),
])
def test_status_screen_never_calls_an_unreadable_conf_not_installed(tmp_path, make, want):
    """Fable r1 #7 (hfm #1): exists() is False for a dangling link."""
    conf = tmp_path / "meshforge.conf"
    make(conf)
    with patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", conf), \
            patch("handlers.broker.check_mosquitto_installed", return_value=(True, "ok")), \
            patch("handlers.broker.check_mosquitto_running", return_value=(True, "ok")), \
            patch("handlers.broker.subprocess.run",
                  return_value=MagicMock(returncode=0, stdout="", stderr="")):
        h, ctx = _broker()
        h._show_mosquitto_status()
    assert want in _calls(ctx, "textbox", "Mosquitto Status")[0][1][1]



def test_shipped_example_conf_has_no_bind_address_and_requires_auth():
    """r3 #9: the gateway-pair example is copied to meshforge.conf by hand
    (templates/gateway-pair/moc-mqtt-bridge.md). It listens on the LAN on
    purpose (MOC2 subscribes to MOC1) — so it must require auth and carry
    no bind_address line that reads as a control it is not."""
    ex = os.path.join(os.path.dirname(__file__), "..", "examples", "configs",
                      "broker-private.conf")
    body = open(ex, encoding="utf-8").read()
    live = [l.split("#", 1)[0].strip() for l in body.splitlines()]
    assert not [l for l in live if l.startswith("bind_address")]
    assert "allow_anonymous false" in live
    assert any(l.startswith("password_file") for l in live)
