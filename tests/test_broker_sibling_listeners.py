"""SEC-3/B twin of MeshAnchor's sibling_listeners (MA f4b36f82, port review r2 M-3).

mosquitto loads mosquitto.conf AND every conf.d/*.conf; a second listener on
one port stops the broker ("Address already in use"). MEASURED 2026-12-04 on
the manager box: /etc/mosquitto/conf.d/01-meshanchor.conf carries
``listener 1883 127.0.0.1`` (MeshAnchor's deploy_noc broker, live) — a
MeshForge Install on 1883 there would take a working broker down.

Two corrections over the MA shape (both MEASURED 2026-12-04, Python 3.13.5):
- ``Path.glob`` on an unreadable directory returns ``[]`` (no error), so MA's
  "unreadable = clash" branch was dead; ``os.scandir`` raises PermissionError.
- the main mosquitto.conf is scanned too (a listener there clashes the same way).
"""
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
import utils.broker_profiles as bp  # noqa: E402
from utils.broker_profiles import create_private_profile  # noqa: E402


def _etc(tmp_path):
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    return etc, etc / "conf.d"


def test_finds_a_conf_d_sibling_and_skips_ours_and_non_conf(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "01-meshanchor.conf").write_text("# x\nlistener 1883 127.0.0.1\n")
    (confd / "02-other.conf").write_text("listener 8883\nport 1884\n")
    (confd / "meshforge.conf").write_text("listener 1883 localhost\n")   # ours
    (confd / "README").write_text("listener 1883\n")                     # not *.conf
    (confd / "03-comment.conf").write_text("# listener 1883\n")          # commented
    assert bp.sibling_listeners(1883, confd) == [
        (str(confd / "01-meshanchor.conf"), "listener 1883 127.0.0.1")]
    assert bp.sibling_listeners(1884, confd) == [
        (str(confd / "02-other.conf"), "port 1884")]
    assert bp.sibling_listeners(1999, confd) == []


def test_a_listener_in_the_main_mosquitto_conf_is_a_sibling_too(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        "pid_file /run/mosquitto/mosquitto.pid\nlistener 1883\n"
        f"include_dir {confd}\n")
    assert bp.sibling_listeners(1883, confd) == [
        (str(etc / "mosquitto.conf"), "listener 1883")]


def test_stock_main_conf_without_a_listener_is_clear(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        "persistence true\npersistence_location /var/lib/mosquitto/\n"
        f"include_dir {confd}\n")
    assert bp.sibling_listeners(1883, confd) == []


def test_a_missing_conf_d_is_clear_not_unknown(tmp_path):
    # install creates conf.d; nothing in it can hold the port
    assert bp.sibling_listeners(1883, tmp_path / "etc-mosquitto" / "conf.d") == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 directory")
def test_an_unreadable_conf_d_is_reported_never_clear(tmp_path):
    """The MA branch that Path.glob made dead: a real 000 directory."""
    etc, confd = _etc(tmp_path)
    (confd / "01-x.conf").write_text("listener 1883\n")
    confd.chmod(0o000)
    try:
        hits = bp.sibling_listeners(1883, confd)
    finally:
        confd.chmod(0o755)
    assert len(hits) == 1
    assert hits[0][0] == str(confd) and "unreadable" in hits[0][1]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 file")
def test_an_unreadable_conf_file_is_reported_never_clear(tmp_path):
    etc, confd = _etc(tmp_path)
    f = confd / "01-x.conf"
    f.write_text("listener 1999\n")
    f.chmod(0o000)
    try:
        hits = bp.sibling_listeners(1883, confd)
    finally:
        f.chmod(0o644)
    assert hits == [(str(f), "unreadable (PermissionError)")]


def test_install_refuses_on_a_sibling_before_any_write(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "01-meshanchor.conf").write_text("listener 1883 127.0.0.1\n")
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.MESHFORGE_CONF_PATH", confd / "meshforge.conf"), \
            patch("utils.broker_profiles.atomic_write_text") as w, \
            patch("utils.broker_profiles.subprocess.run") as run, \
            patch("utils.broker_profiles.os.chown") as chown, \
            patch("utils.broker_profiles.pwd.getpwnam") as getpw:
        ok, msg = bp.install_mosquitto_config(p)
    assert ok is False
    assert "01-meshanchor.conf" in msg and "Address already in use" in msg
    assert "Nothing installed" in msg
    # never tells the operator to delete another app's live broker
    assert "delete it" not in msg
    w.assert_not_called(); run.assert_not_called()
    chown.assert_not_called(); getpw.assert_not_called()


def _broker():
    from handlers.broker import BrokerHandler
    ctx = make_handler_context()
    h = BrokerHandler()
    h.set_context(ctx)
    return h, ctx


_SIB = [("/etc/mosquitto/conf.d/01-meshanchor.conf", "listener 1883 127.0.0.1")]


def test_installed_line_names_the_sibling_when_ours_is_absent():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.sibling_listeners", return_value=_SIB):
        line = BrokerHandler._installed_line(p, ("absent", ""))
    assert "01-meshanchor.conf" in line and "refused" in line


def test_installed_line_without_a_sibling_is_unchanged():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.sibling_listeners", return_value=[]):
        line = BrokerHandler._installed_line(p, ("absent", ""))
    assert line == "Installed: no MeshForge broker config yet"


def test_reach_lines_say_the_port_is_another_files_when_ours_is_absent():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.broker_profiles.sibling_listeners", return_value=_SIB):
        lines = h._reach_lines(p)
    text = "\n".join(lines)
    assert "another" in text and "Install Mosquitto Config first" not in text


def test_reach_lines_without_a_sibling_still_say_install_first():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.broker_profiles.sibling_listeners", return_value=[]):
        lines = h._reach_lines(p)
    assert "Install Mosquitto Config first" in "\n".join(lines)


# --- r1 folds (code-review medium): ONE claim read — clash / unknown / clear ---

def test_port_claim_states(tmp_path):
    etc, confd = _etc(tmp_path)
    assert bp.port_claim(1883, confd) == ("clear", [])
    with patch.object(bp, "sibling_listeners",
                      return_value=[("/a.conf", "unreadable (PermissionError)")]):
        assert bp.port_claim(1883)[0] == "unknown"
    with patch.object(bp, "sibling_listeners",
                      return_value=[("/a.conf", "unreadable (PermissionError)"),
                                    ("/b.conf", "listener 1883")]):
        assert bp.port_claim(1883) == ("clash", [("/b.conf", "listener 1883")])


def test_refusal_for_unknown_never_says_already_uses():
    msg = bp.port_claim_refusal(1883, ("unknown", [("/x/05.conf", "unreadable (PermissionError)")]))
    assert "UNKNOWN" in msg and "already uses" not in msg and "Nothing installed" in msg


def test_refusal_names_meshanchor_only_for_its_file():
    main = bp.port_claim_refusal(1883, ("clash", [("/etc/mosquitto/mosquitto.conf", "listener 1883")]))
    assert "MeshAnchor" not in main and "already uses port 1883" in main
    ma = bp.port_claim_refusal(1883, ("clash", [("/etc/mosquitto/conf.d/01-meshanchor.conf",
                                                 "listener 1883 127.0.0.1")]))
    assert "MeshAnchor" in ma and "rather than removing it" in ma
    assert bp.port_claim_refusal(1883, ("clear", [])) is None


def test_install_on_an_unreadable_sibling_refuses_as_unknown(tmp_path):
    etc, confd = _etc(tmp_path)
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.MESHFORGE_CONF_PATH", confd / "meshforge.conf"), \
            patch.object(bp, "sibling_listeners",
                         return_value=[(str(confd), "unreadable (OSError)")]), \
            patch("utils.broker_profiles.atomic_write_text") as w:
        ok, msg = bp.install_mosquitto_config(p)
    assert ok is False and "UNKNOWN" in msg
    w.assert_not_called()


def test_include_dir_in_the_main_conf_is_followed(tmp_path):
    etc, confd = _etc(tmp_path)
    extra = tmp_path / "extra.d"
    extra.mkdir()
    (extra / "a.conf").write_text("listener 1883\n")
    (extra / "meshforge.conf").write_text("listener 1883\n")   # not ours: other dir
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {extra}\n")
    assert bp.sibling_listeners(1883, confd) == [
        (str(extra / "a.conf"), "listener 1883"),
        (str(extra / "meshforge.conf"), "listener 1883")]


def test_a_dangling_conf_symlink_is_unknown_not_skipped(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "09-gone.conf").symlink_to(tmp_path / "nowhere.conf")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and hits[0][0] == str(confd / "09-gone.conf")


def test_installed_line_unknown_absent_never_says_refused():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    line = BrokerHandler._installed_line(
        p, ("absent", ""), ("unknown", [("/etc/mosquitto/conf.d/05.conf", "unreadable (PermissionError)")]))
    assert "UNKNOWN" in line and "refused" not in line and "already uses" not in line


def test_installed_loopback_with_a_clash_says_the_broker_cannot_start():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener",
               return_value=("loopback", "listener 1883 localhost")), \
            patch("utils.broker_profiles.sibling_listeners", return_value=_SIB):
        lines = h._reach_lines(p)
    assert "ALSO claims port 1883" in lines[0]
    assert any("cannot start" in l for l in lines)


def test_reach_lines_read_the_claim_once():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.broker_profiles.port_claim",
                  side_effect=[("clash", _SIB), ("clear", [])]) as pc:
        lines = h._reach_lines(p)
    assert pc.call_count == 1
    assert "01-meshanchor.conf" in lines[0] and "another" in "\n".join(lines)


# --- Fable r2 folds (by running) ---------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 directory")
@pytest.mark.parametrize("make", ["loop", "target_000"])
def test_a_symlink_that_raises_is_unknown_not_a_crash(tmp_path, make):
    """I-1: DirEntry.is_file() raised OSError(40)/PermissionError and crashed
    install + every TUI screen."""
    etc, confd = _etc(tmp_path)
    locked = tmp_path / "locked"
    locked.mkdir()
    if make == "loop":
        (confd / "a.conf").symlink_to(confd / "a.conf")
    else:
        (confd / "a.conf").symlink_to(locked / "t.conf")
        locked.chmod(0o000)
    try:
        state, hits = bp.port_claim(1883, confd)
    finally:
        locked.chmod(0o755)
    assert state == "unknown" and hits[0][0] == str(confd / "a.conf")


def test_the_suite_never_scans_the_real_etc():
    """I-2: conftest pins the default scan to an empty tmp tree — on the
    manager box the real /etc holds a live sibling on 1883."""
    assert bp._default_conf_dir() != Path("/etc/mosquitto/conf.d")
    assert bp.port_claim(1883) == ("clear", [])


@pytest.mark.parametrize("spelling", ["01883", "1883abc", "+1883"])
def test_port_spellings_mosquitto_accepts_are_a_clash(tmp_path, spelling):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(f"listener {spelling}\n")
    assert bp.port_claim(1883, confd)[0] == "clash"


def test_include_dir_with_a_space_is_followed(tmp_path):
    etc, confd = _etc(tmp_path)
    d = tmp_path / "o d"
    d.mkdir()
    (d / "a.conf").write_text("listener 1883\n")
    (etc / "mosquitto.conf").write_text(f"include_dir {d}\n")
    assert bp.port_claim(1883, confd) == ("clash", [(str(d / "a.conf"), "listener 1883")])


@pytest.mark.parametrize("target", ["other.d", "MISSING"])
def test_relative_or_missing_include_dir_is_unknown(tmp_path, target):
    etc, confd = _etc(tmp_path)
    t = target if target == "other.d" else str(tmp_path / "nope.d")
    (etc / "mosquitto.conf").write_text(f"include_dir {t}\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"


def test_unreadable_own_config_still_names_the_clash():
    """N-1: the reach block said '(above)' about a line that never named it."""
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    line = BrokerHandler._installed_line(p, ("unreadable", "PermissionError"), ("clash", _SIB))
    assert line.startswith("Installed: UNKNOWN") and "01-meshanchor.conf" in line


def test_installed_clash_never_claims_cannot_start_as_fact_nor_offers_install():
    """I-3 (bind addresses not compared) + N-5 (Install would refuse)."""
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener",
               return_value=("loopback", "listener 1883 localhost")), \
            patch("utils.broker_profiles.sibling_listeners", return_value=_SIB):
        lines = h._reach_lines(p)
    assert "may not start" in lines[0]
    assert not any("mosquitto cannot start" in l for l in lines)
    assert not any("Install Mosquitto Config again" in l for l in lines)


# --- Fable r3 folds (by running) ---------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a 000 directory")
def test_include_dir_under_an_untraversable_parent_is_unknown_not_a_crash(tmp_path):
    """r3 I-1: Path.exists() let EACCES escape — same kind as r2 I-1, so the
    scan's every filesystem probe now goes through _probe()."""
    etc, confd = _etc(tmp_path)
    lock = tmp_path / "lock"
    (lock / "sub").mkdir(parents=True)
    (etc / "mosquitto.conf").write_text(f"include_dir {lock / 'sub'}\n")
    lock.chmod(0o000)
    try:
        state, hits = bp.port_claim(1883, confd)
    finally:
        lock.chmod(0o755)
    assert state == "unknown" and "PermissionError" in hits[0][1]


def test_the_scan_makes_no_raw_existence_probe():
    """The seam: is_file/exists/is_dir in the scan are how r2 I-1 and r3 I-1
    crashed — the scan region reaches the filesystem only through _probe."""
    import inspect
    src = "".join(inspect.getsource(f) for f in (
        bp._scan_dir, bp.sibling_listeners, bp._include_targets, bp._port_hits,
        bp._read_conf))
    for raw in (".is_file(", ".exists(", ".is_dir(", ".is_symlink(", ".resolve("):
        assert raw not in src, raw


def test_unknown_refusal_gives_no_permissions_advice():
    msg = bp.port_claim_refusal(1883, ("unknown", [("/etc/mosquitto/mosquitto.conf: include_dir x.d",
                                                    "unreadable (relative path)")]))
    assert "permissions" not in msg and "could not be checked" in msg


def test_unicode_digits_are_not_a_port(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("listener ١٨٨٣\n", encoding="utf-8")
    assert bp.port_claim(1883, confd) == ("clear", [])


def test_include_dir_of_mains_own_dir_reports_each_hit_once(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"listener 1883\ninclude_dir {etc}\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "clash" and len(hits) == len(set(hits)) == 1


def test_a_string_port_still_matches(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("listener 1883\n")
    assert bp.port_claim("1883", confd)[0] == "clash"


def test_installed_listener_default_never_reads_the_real_etc():
    """r3 P-1: the def-time default read /etc/mosquitto/conf.d/meshforge.conf."""
    state, detail = bp.installed_listener()
    assert state == "absent" and not detail.startswith("/etc/")


@pytest.mark.parametrize("installed,claim", [
    (("lan", "listener 1883"), ("clash", _SIB)),
    (("loopback", "listener 1883 localhost"), ("unknown", [("/x.conf", "unreadable (PermissionError)")])),
])
def test_no_install_advice_unless_the_port_is_clear(installed, claim):
    """r3 N-2: Install refuses on clash AND unknown — no screen advises it."""
    h, _ = _broker()
    p = create_private_profile(password="pw")   # lan_listener False: lan differs
    with patch("utils.broker_profiles.installed_listener", return_value=installed), \
            patch("utils.broker_profiles.port_claim", return_value=claim):
        lines = h._reach_lines(p)
    assert not [l for l in lines if "Install Mosquitto Config" in l]


# --- Fable r4 folds (by running) ---------------------------------------------

@pytest.mark.parametrize("tail", ["\x00\x00\x00", "/a\x00b"])
def test_an_include_dir_with_nul_bytes_is_unknown_not_a_crash(tmp_path, tail):
    """r4 I-1: Path.resolve() raised ValueError on an embedded NUL (the
    SD-card torn-write shape) and crashed install + every broker screen."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}{tail}\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "ValueError" in hits[0][1]


def test_include_dir_naming_conf_d_by_a_symlink_is_one_dir(tmp_path):
    etc, confd = _etc(tmp_path)
    alias = tmp_path / "alias.d"
    alias.symlink_to(confd)
    (confd / "meshforge.conf").write_text("listener 1883\n")        # ours: skipped
    (etc / "mosquitto.conf").write_text(f"include_dir {alias}\n")
    assert bp.port_claim(1883, confd) == ("clear", [])


@pytest.mark.parametrize("claim", [
    ("clash", _SIB),
    ("unknown", [("/x.conf", "unreadable (PermissionError)")]),
])
def test_loopback_fact_survives_any_claim_but_advice_does_not(claim):
    """r4 I-2: gating the whole block on 'clear' dropped the measured fact."""
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener",
               return_value=("loopback", "listener 1883 localhost")), \
            patch("utils.broker_profiles.port_claim", return_value=claim):
        lines = h._reach_lines(p)
    assert any(l.startswith("!! The installed config listens on LOOPBACK ONLY") for l in lines)
    assert not [l for l in lines if "Install Mosquitto Config" in l]


def test_a_directory_named_conf_says_why_and_a_bare_dot_conf_is_skipped(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "x.conf").mkdir()
    (confd / ".conf").write_text("listener 1883\n")     # mosquitto does not load it
    assert bp.port_claim(1883, confd) == (
        "unknown", [(str(confd / "x.conf"), "unreadable (is a directory)")])


# --- Fable r5 folds (by running): the consumer END is the dialog argv --------

def _argv_through_the_real_backend(tmp_path, text):
    """Push text through DialogBackend._run with a stub binary (absolute
    path) that records its argv — the hop that raised 'embedded null byte'."""
    from backend import DialogBackend
    out = tmp_path / "argv.txt"
    stub = tmp_path / "stub.sh"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {out}\n')
    stub.chmod(0o755)
    be = DialogBackend.__new__(DialogBackend)
    be.backend, be.width, be.height, be.list_height = str(stub), 78, 22, 14
    be._status_bar = None
    with patch("backend.clear_screen"):
        be.msgbox("Broker", text)
    return out.read_text()


@pytest.mark.parametrize("main,sib", [
    ("include_dir {confd}\x00\x00\x00\n", None),                 # r4 I-1 shape
    ("", "listener 1883 127.0.0.1\x00\x00\n"),                    # clash path
])
def test_a_torn_file_is_named_on_the_screen_not_a_valueerror(tmp_path, main, sib):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(main.format(confd=confd))
    if sib:
        (confd / "a.conf").write_text(sib)
    claim = bp.port_claim(1883, confd)
    assert claim[0] in ("clash", "unknown")
    assert not any("\x00" in a or "\x00" in b for a, b in claim[1])
    refusal = bp.port_claim_refusal(1883, claim)
    shown = _argv_through_the_real_backend(tmp_path, refusal)
    assert "Refused" in shown and "\\x00" in shown

    from handlers.broker import BrokerHandler
    h = BrokerHandler()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.broker_profiles.port_claim", return_value=claim):
        lines = h._reach_lines(p)
    shown = _argv_through_the_real_backend(tmp_path, "\n".join(lines))
    assert "Installed:" in shown


def test_the_backend_escapes_a_nul_from_any_caller(tmp_path):
    shown = _argv_through_the_real_backend(tmp_path, "a\x00b")
    assert "a\\x00b" in shown


def test_a_bom_never_hides_a_first_line_listener(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"\xef\xbb\xbflistener 1883\n")
    assert bp.port_claim(1883, confd)[0] == "clash"


def test_a_fifo_as_mosquitto_conf_is_unknown_and_never_blocks(tmp_path):
    etc, confd = _etc(tmp_path)
    os.mkfifo(etc / "mosquitto.conf")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and hits[0][0] == str(etc / "mosquitto.conf")
