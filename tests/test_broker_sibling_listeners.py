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
import utils.mosquitto_conf_scan as sc  # noqa: E402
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
    assert sc.sibling_listeners(1883, confd) == [
        (str(confd / "01-meshanchor.conf"), "listener 1883 127.0.0.1")]
    assert sc.sibling_listeners(1884, confd) == [
        (str(confd / "02-other.conf"),
         "port 1884 (opens mosquitto's default listener, port 1884, every interface)")]
    assert sc.sibling_listeners(1999, confd) == []


def test_a_listener_in_the_main_mosquitto_conf_is_a_sibling_too(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        "pid_file /run/mosquitto/mosquitto.pid\nlistener 1883\n"
        f"include_dir {confd}\n")
    assert sc.sibling_listeners(1883, confd) == [
        (str(etc / "mosquitto.conf"), "listener 1883")]


def test_stock_main_conf_without_a_listener_is_clear(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        "persistence true\npersistence_location /var/lib/mosquitto/\n"
        f"include_dir {confd}\n")
    assert sc.sibling_listeners(1883, confd) == []


def test_a_missing_conf_d_is_clear_not_unknown(tmp_path):
    # install creates conf.d; nothing in it can hold the port
    assert sc.sibling_listeners(1883, tmp_path / "etc-mosquitto" / "conf.d") == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 directory")
def test_an_unreadable_conf_d_is_reported_never_clear(tmp_path):
    """The MA branch that Path.glob made dead: a real 000 directory."""
    etc, confd = _etc(tmp_path)
    (confd / "01-x.conf").write_text("listener 1883\n")
    confd.chmod(0o000)
    try:
        hits = sc.sibling_listeners(1883, confd)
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
        hits = sc.sibling_listeners(1883, confd)
    finally:
        f.chmod(0o644)
    assert hits == [(str(f), "unreadable (PermissionError)")]


def test_install_refuses_on_a_sibling_before_any_write(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "01-meshanchor.conf").write_text("listener 1883 127.0.0.1\n")
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", confd / "meshforge.conf"), \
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
    with patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=_SIB):
        line = BrokerHandler._installed_line(p, ("absent", ""))
    assert "01-meshanchor.conf" in line and "refused" in line


def test_installed_line_without_a_sibling_is_unchanged():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    with patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        line = BrokerHandler._installed_line(p, ("absent", ""))
    assert line == "Installed: no MeshForge broker config yet"


def test_reach_lines_say_the_port_is_another_files_when_ours_is_absent():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=_SIB):
        lines = h._reach_lines(p)
    text = "\n".join(lines)
    assert "another" in text and "Install Mosquitto Config first" not in text


def test_reach_lines_without_a_sibling_still_say_install_first():
    h, _ = _broker()
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=("absent", "")), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        lines = h._reach_lines(p)
    assert "Install Mosquitto Config first" in "\n".join(lines)


# --- r1 folds (code-review medium): ONE claim read — clash / unknown / clear ---

def test_port_claim_states(tmp_path):
    etc, confd = _etc(tmp_path)
    assert bp.port_claim(1883, confd) == ("clear", [])
    with patch.object(sc, "sibling_listeners",
                      return_value=[("/a.conf", "unreadable (PermissionError)")]):
        assert bp.port_claim(1883)[0] == "unknown"
    with patch.object(sc, "sibling_listeners",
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
            patch("utils.mosquitto_conf_scan.MESHFORGE_CONF_PATH", confd / "meshforge.conf"), \
            patch.object(sc, "sibling_listeners",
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
    assert sc.sibling_listeners(1883, confd) == [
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
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=_SIB):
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
    assert sc._default_conf_dir() != Path("/etc/mosquitto/conf.d")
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
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=_SIB):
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
        sc._scan_dir, sc.sibling_listeners, sc._include_targets, sc._port_hits,
        sc._read_conf))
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

@pytest.mark.parametrize("tail,want", [("\x00\x00\x00", "unknown"), ("/a\x00b", "unknown")])
def test_an_include_dir_with_nul_bytes_never_crashes(tmp_path, tail, want):
    """r4 I-1: Path.resolve() raised ValueError on an embedded NUL (the
    SD-card torn-write shape) and crashed install + every broker screen.
    r8: a file holding a NUL is UNKNOWN — what mosquitto parses of it
    depends on where the NUL sits (modelled wrong twice; not modelled)."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}{tail}\n")
    assert bp.port_claim(1883, confd)[0] == want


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
    return out.read_bytes().decode()       # never read_text: it turns \r into \n (r2 I-1)


@pytest.mark.parametrize("main,sib", [
    ("include_dir {confd}/gone\x00\x00\x00\n", None),            # r4 I-1 shape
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
    assert "Refused" in shown and "\x00" not in shown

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


def test_a_bom_file_is_one_mosquitto_refuses(tmp_path):
    """The BOM is part of the first token (conf.c:764) — an unknown variable,
    fatal (:2192): UNKNOWN, never a guessed clash or clear."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"\xef\xbb\xbflistener 1883\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "BOM" in hits[0][1]


def test_a_fifo_as_mosquitto_conf_is_unknown_and_never_blocks(tmp_path):
    etc, confd = _etc(tmp_path)
    os.mkfifo(etc / "mosquitto.conf")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and hits[0][0] == str(etc / "mosquitto.conf")


# --- Fable r6 nits slice (2026-12-04): N1 one reader, N2 lone CR, N3 C wrap,
# --- N4 dangling main, N5 ESC left by a NUL-split sequence -------------------

def _installed_in_thread(path):
    """installed_listener with a deadline: a FIFO read blocks forever, so a
    regression must FAIL, never hang the suite."""
    import threading
    out = []
    t = threading.Thread(target=lambda: out.append(bp.installed_listener(path)),
                         daemon=True)
    t.start()
    t.join(5)
    assert out, "installed_listener blocked (FIFO read)"
    return out[0]


def test_n1_a_fifo_at_meshforge_conf_is_unreadable_and_never_blocks(tmp_path):
    f = tmp_path / "meshforge.conf"
    os.mkfifo(f)
    state, detail = _installed_in_thread(f)
    assert state == "unreadable" and "not a regular file" in detail


def test_n1_a_bom_installed_file_is_unreadable_not_loopback(tmp_path):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"\xef\xbb\xbflistener 1883 127.0.0.1\n")
    state, detail = bp.installed_listener(f)
    assert state == "unreadable" and "BOM" in detail


def test_n1_a_nul_line_in_a_newline_file_is_parsed_as_nothing(tmp_path):
    """The NUL line has no EOL within strlen, extends to EOF, and the last
    fgets returns NULL (misc_mosq.c:259-262) — mosquitto parses nothing of
    this file, so the scan finds no listener: UNKNOWN, never loopback."""
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"listener 1883 127.0.0.1\x00\x00junk\n")
    state, detail = bp.installed_listener(f)
    assert state == "unknown" and "no listener line" in detail and "\x00" not in detail


def test_n1_a_dangling_meshforge_conf_is_unreadable_not_absent(tmp_path):
    f = tmp_path / "meshforge.conf"
    f.symlink_to(tmp_path / "gone.conf")
    assert bp.installed_listener(f)[0] == "unreadable"


def test_n1_installed_listener_reads_only_through_the_seam():
    import inspect
    src = inspect.getsource(bp.installed_listener)
    for raw in (".read_text(", "open(", ".is_file(", ".exists(", ".splitlines("):
        assert raw not in src, raw


def test_n2_a_lone_cr_is_not_a_line_break_and_its_line_is_torn(tmp_path):
    """mosquitto reads lines with fgets (only \\n ends one) and tokens with
    strtok(" "): ``1883\\rlistener`` is ONE token to it. The line is torn —
    UNKNOWN for every port on it, never a clean clash or clear."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"listener 1883\rlistener 1884\n")
    for port in (1883, 1884):
        state, hits = bp.port_claim(port, confd)
        assert state == "unknown" and "torn line" in hits[0][1]
    (confd / "a.conf").write_bytes(b"listener 1885\r\n\t listener 1886 \t\r\n")
    assert bp.port_claim(1885, confd)[0] == "clash"       # CRLF, indent: clean
    assert bp.port_claim(1886, confd)[0] == "clash"


@pytest.mark.parametrize("body,state", [
    (b"listener 1883\r127.0.0.1\n", "unknown"),     # r1 review: mosquitto binds ALL
    (b"listener 1883\t127.0.0.1\n", "unknown"),
    (b"listener 1883 127.0.0.1\r\n", "loopback"),   # CRLF
    (b"\tlistener 1883 127.0.0.1\n", "loopback"),   # indent
    (b"per_listener_settings true\x00\nlistener 1883 127.0.0.1\n", "unknown"),   # r7: never read
    (b"# old listener\x00\nlistener 1883 127.0.0.1\n", "unknown"),   # r7: never read
    (b"listener 1883 127.0.0.1 # \x00 tail\n", "unknown"),   # r8: any NUL
])
def test_r1_installed_listener_torn_is_the_directive_not_the_text(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(body)
    assert bp.installed_listener(f)[0] == state


def test_r1_one_reader_for_both_readers(tmp_path):
    """The same bytes read the same in meshforge.conf AND in a sibling: the
    ported reader parses nothing of `listener\\0 1883\\n` (as mosquitto)."""
    etc, confd = _etc(tmp_path)
    (confd / "01-x.conf").write_bytes(b"listener\x00 1883\n")
    assert bp.port_claim(1883, confd) == ("clear", [])
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"listener\x00 1883 127.0.0.1\n")
    assert bp.installed_listener(f)[0] == "unknown"


@pytest.mark.parametrize("tok,want", [
    ("1883", 1883), ("+1883", 1883), ("01883x", 1883), ("-1883", -1883),
    ("4294969179", 4294969179),
    pytest.param("9" * 5000, sc._OUT_OF_RANGE, id="huge"),    # never a ValueError
    pytest.param("-" + "9" * 5000, -sc._OUT_OF_RANGE, id="-huge"),
    pytest.param("0" * 5000 + "1883", 1883, id="zeros"),
    ("x1883", None), ("", None),
])
def test_n3_atoi_reads_c_digits_and_never_raises(tok, want):
    assert sc._atoi(tok) == want


@pytest.mark.parametrize("tok", ["4294969179", "-4294965413", "9" * 30])
def test_n3_a_port_past_int_range_is_unknown_not_guessed(tmp_path, tok):
    """atoi past int range depends on the BINARY's long size — UNKNOWN."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(f"listener {tok}\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "port out of range" in hits[0][1]


def test_r1_every_probe_kind_but_file_and_missing_is_unreadable(tmp_path):
    """hfm #7: the kind set is closed and pinned; consumers treat every kind
    except file/missing as a read failure."""
    assert set(sc.PROBE_KINDS) == {"file", "dir", "other", "missing", "dangling", "error"}
    etc, confd = _etc(tmp_path)
    made = {"dir": lambda q: q.mkdir(), "other": os.mkfifo,
            "dangling": lambda q: q.symlink_to(tmp_path / "nowhere")}
    for kind, mk in made.items():
        q = confd / f"{kind}.conf"
        mk(q)
        assert sc._probe(q)[0] == kind
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and len(hits) == 3


def test_n4_a_dangling_symlink_main_conf_is_unknown_not_clear(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").symlink_to(tmp_path / "gone.conf")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown"
    assert hits == [(str(etc / "mosquitto.conf"), "unreadable (dangling symlink)")]


@pytest.mark.parametrize("text", ["\x1b[31\x00m red", "lone \x1b here", "\x1b\x00[1m",
                                  "c1 \x9b31m", "over\rwrite", "bs\x08 bel\x07 del\x7f"])
def test_n5_no_control_reaches_the_dialog_argv(tmp_path, text):
    import unicodedata
    shown = _argv_through_the_real_backend(tmp_path, text + "\nline2\ttab")
    assert not [c for c in shown if c not in "\n\t" and unicodedata.category(c) == "Cc"]
    assert "line2\ttab" in shown


# --- r2 (Fable, by running) folds ------------------------------------------

@pytest.mark.parametrize("body,state", [
    (b"listener 1883 127.0.0.1\nport 1884\n", "lan"),       # I-2: default listener, all ifaces
    (b"port 1883\n", "lan"),
    (b"port 1883 127.0.0.1\n", "lan"),        # port takes no address: never loopback
    (b"listener 1883 127.0.0.1\nport\t1884\n", "unknown"),  # torn port line
    (b"listener 8883\nlistener 1883\t127.0.0.1\n", "lan"),  # N-b: measured lan wins
])
def test_r2_port_lines_and_measured_lan_first(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(body)
    assert bp.installed_listener(f)[0] == state


def test_r2_a_read_failure_after_a_good_probe_is_unreadable(tmp_path):
    """N-a: the viewer-mode path (mode 0600 root file) — chmod is a no-op as
    root, so the read itself is made to fail."""
    f = tmp_path / "meshforge.conf"
    f.write_text("listener 1883 127.0.0.1\n")
    with patch.object(sc, "_read_conf",
                      return_value=(None, [(str(f), "unreadable (PermissionError)")])):
        state, detail = bp.installed_listener(f)
    assert state == "unreadable" and "PermissionError" in detail


def test_r2_torn_detail_names_the_rule(tmp_path):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"listener 1883\x0c127.0.0.1\n")                # FF
    state, detail = bp.installed_listener(f)
    assert state == "unknown" and "whitespace other than a space" in detail


def test_r2_an_include_dir_path_with_a_hash_is_unknown(tmp_path):
    """N-d: mosquitto cuts comments at column 0 only (BELIEVED) — a '#' in an
    include_dir path is not a comment we may cut; it is UNKNOWN."""
    etc, confd = _etc(tmp_path)
    (tmp_path / "oth").mkdir()
    (tmp_path / "oth#x").mkdir()
    (tmp_path / "oth#x" / "a.conf").write_text("listener 1883\n")
    (etc / "mosquitto.conf").write_text(f"include_dir {tmp_path}/oth#x\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"


def test_r2_a_file_swapped_to_a_fifo_after_the_probe_never_blocks(tmp_path):
    """N-h: _read_conf opens non-blocking and checks what it opened."""
    import threading
    q = tmp_path / "x.conf"
    os.mkfifo(q)
    out = []
    t = threading.Thread(target=lambda: out.append(sc._read_conf(q)), daemon=True)
    t.start()
    t.join(5)
    assert out, "_read_conf blocked on a FIFO"
    text, hits = out[0]
    assert text is None and "not a regular file" in hits[0][1]


@pytest.mark.parametrize("text", ["sur\ud800rogate", "raw\udc9bbyte", "bidi\u202eevil",
                                  "line\u2028sep", "para\u2029sep"])
def test_r2_no_surrogate_or_bidi_or_line_separator_reaches_argv(tmp_path, text):
    shown = _argv_through_the_real_backend(tmp_path, text)
    import unicodedata
    assert not [c for c in shown if unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp")
                and c not in "\n\t"]
    assert "\u202e" not in shown


# --- r3 (Fable, by running) folds: the DEFAULT listener is one seam ----------
# Same kind three times (r2 `port`, r3 `bind_address`, r4 per_listener_settings)
# → the seam follows the pinned source: mosquitto 2.0.21 src/conf.c:424-454
# (READ 2026-12-04, never run): port 1883 unless `port`, every interface
# unless `bind_address`; openers set cur_listener, the default until the first
# `listener` of EACH file (:736).

@pytest.mark.parametrize("body,state", [
    (b"bind_address 0.0.0.0\nlistener 1884 127.0.0.1\n", "lan"),          # F1
    (b"bind_address 127.0.0.1\nlistener 1884 127.0.0.1\n", "loopback"),
    (b"bind_address 127.0.0.1\nport 1884\nlistener 1885 ::1\n", "loopback"),
    (b"bind_address\t0.0.0.0\nlistener 1883 127.0.0.1\n", "unknown"),     # torn
    (b"max_connections 5\nlistener 1884 127.0.0.1\n", "lan"),             # opener (:446)
    (b"max_connections -1\nmax_qos 2\nprotocol mqtt\nlistener 1884 127.0.0.1\n", "loopback"),
    (b"listener 1884 127.0.0.1\nmax_connections 5\n", "loopback"),        # scoped to the listener
    (b"allow_anonymous false\npersistence true\nlistener 1883 127.0.0.1\n", "loopback"),
    (b"per_listener_settings true\nallow_anonymous false\nlistener 1883 127.0.0.1\n", "loopback"),
    (b"per_listener_settings true\npassword_file /x\nlistener 1883 127.0.0.1\n", "unknown"),
    (b"password_file /x\nlistener 1883 127.0.0.1\n", "unknown"),         # flag may be elsewhere
    (b"listener 1883 127.0.0.1\npassword_file /x\n", "loopback"),         # the generated order
    (b"acl_file /x\nallow_anonymous true\nlistener 1883 127.0.0.1\n", "loopback"),
    (b"bind_interface eth0\nlistener 1883 127.0.0.1\n", "lan"),
    (b"connection br\naddress h:1883\ntopic # both 0\nlistener 1884 127.0.0.1\n", "loopback"),
])
def test_r3_default_listener_in_installed_listener(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(body)
    assert bp.installed_listener(f)[0] == state


def test_r3_the_generated_loopback_config_still_reads_loopback(tmp_path):
    f = tmp_path / "meshforge.conf"
    f.write_text(bp.MOSQUITTO_CONF_TEMPLATE.split("allow_anonymous")[0].format(
        listener_note="x", listener_spec="1883 127.0.0.1")
        + "allow_anonymous false\n")
    assert bp.installed_listener(f)[0] == "loopback"


@pytest.mark.parametrize("sib,p1883,p1884", [
    ("bind_address 127.0.0.1\n", "clash", "clear"),        # default listener :1883
    ("bind_address 0.0.0.0\nport 1884\n", "clear", "clash"),
    ("max_connections 5\n", "clash", "clear"),             # opener → default :1883
    ("max_connections 5\nport 1884\n", "clear", "clash"),
    ("persistence true\nlog_dest stdout\n", "clear", "clear"),
    ("listener 1884\nmax_connections 5\n", "clear", "clash"),
])
def test_r3_default_listener_in_the_sibling_scan(tmp_path, sib, p1883, p1884):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(sib)
    assert bp.port_claim(1883, confd)[0] == p1883
    assert bp.port_claim(1884, confd)[0] == p1884


@pytest.mark.parametrize("suffix", [" ", "\x0c", "\x0b", "　", " ", " "])
def test_r3_include_dir_trailing_odd_whitespace_is_unknown(tmp_path, suffix):
    """F2: strip() ate NBSP/FF/… and scanned a different directory."""
    etc, confd = _etc(tmp_path)
    (tmp_path / "extra").mkdir()
    (tmp_path / f"extra{suffix}").mkdir(exist_ok=True)
    (tmp_path / f"extra{suffix}" / "a.conf").write_text("listener 1883\n")
    (etc / "mosquitto.conf").write_text(f"include_dir {tmp_path}/extra{suffix}\n")
    state, hits = bp.port_claim(1883, confd)      # which dir mosquitto opens is
    assert state == "unknown" and "whitespace in the path" in hits[0][1]   # unmeasured


def test_r3_include_dir_crlf_and_tab_still_read(tmp_path):
    etc, confd = _etc(tmp_path)
    (tmp_path / "extra").mkdir()
    (tmp_path / "extra" / "a.conf").write_text("listener 1883\n")
    (etc / "mosquitto.conf").write_bytes(f"include_dir\t{tmp_path}/extra\r\n".encode())
    assert bp.port_claim(1883, confd)[0] == "clash"


@pytest.mark.parametrize("text", ["a⁧b", "a‏b", "a؜b", "a﻿b",
                                  "a​b", "a­b", "a\U000e0001b"])
def test_r3_format_controls_never_reach_argv(tmp_path, text):
    """F3/F4: every Cf (bidi marks, ZW space, BOM, tags) is escaped."""
    import unicodedata
    shown = _argv_through_the_real_backend(tmp_path, text)
    assert not [c for c in shown if unicodedata.category(c) == "Cf"]


def test_r3_zwj_in_an_emoji_name_is_kept(tmp_path):
    shown = _argv_through_the_real_backend(tmp_path, "node \U0001f9d1‍\U0001f527")
    assert "\U0001f9d1‍\U0001f527" in shown


def test_r3_read_conf_never_leaks_or_double_closes_an_fd(tmp_path):
    """F5: fd ownership passes to the file object exactly once."""
    reg = tmp_path / "r.conf"
    reg.write_text("listener 1883\n")
    fifo = tmp_path / "f.conf"
    os.mkfifo(fifo)
    targets = [reg, fifo, tmp_path, tmp_path / "missing.conf", Path("/proc/self/mem")]
    before = len(os.listdir("/proc/self/fd"))
    closes = []
    real_close = os.close
    with patch.object(sc.os, "close", side_effect=lambda fd: (closes.append(fd), real_close(fd))):
        for _ in range(50):
            for t in targets:
                sc._read_conf(t)
    assert len(os.listdir("/proc/self/fd")) == before


def test_r3_read_conf_close_is_never_called_on_a_closed_fd(tmp_path):
    """F5: a read error after the file object owns the fd must not os.close it."""
    reg = tmp_path / "r.conf"
    reg.write_text("listener 1883\n")
    import builtins
    owned = []

    class _EioFile:
        def __init__(self, *a, **kw):
            self._f = builtins.open(*a, **kw)
            owned.append(self._f)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()

        def read(self, n=-1):
            raise OSError(5, "EIO")

    with patch.object(sc.os, "close", side_effect=AssertionError("explicit close of an owned fd")), \
            patch.object(sc, "open", _EioFile, create=True):
        text, hits = sc._read_conf(reg)
    assert text is None and "OSError" in hits[0][1]
    assert owned and owned[0].closed            # the owner closed it, once


def test_r3_a_huge_config_is_unreadable_not_a_memoryerror(tmp_path):
    big = tmp_path / "big.conf"
    with open(big, "wb") as f:
        f.truncate(sc._MAX_CONF_BYTES + 1)          # sparse: no real disk use
    text, hits = sc._read_conf(big)
    assert text is None and "too large" in hits[0][1]



# --- r4 (Fable, by running) folds: the default listener spans files ---------

def test_r4_per_listener_settings_in_main_reaches_a_sibling(tmp_path):
    """I-1 (a): the flag is global; each file restarts at the default listener."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"per_listener_settings true\ninclude_dir {confd}\n")
    (confd / "auth.conf").write_text("allow_anonymous false\npassword_file /etc/x\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "clash" and "default listener" in hits[0][1]
    assert bp.port_claim(1884, confd) == ("clear", [])


@pytest.mark.parametrize("flag,state", [("1", "clash"), ("true", "clash"),
                                        ("0", "clear"), ("false", "clear")])
def test_r4_per_listener_settings_bool_spellings(tmp_path, flag, state):
    """I-1 (b): conf__parse_bool takes true|1 (conf.c:2344)."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(f"per_listener_settings {flag}\npassword_file /x\n"
                                  "listener 1884 127.0.0.1\n")
    assert bp.port_claim(1883, confd)[0] == state


@pytest.mark.parametrize("sib", [
    "connection br\naddress 10.0.0.9:1883\ntopic # both 0\n",
    "bridge_cafile /x\n", "websockets_log_level 0\n", "websockets_headers_size 4096\n",
    "retained_persistence true\n", "store_clean_interval 10\n",
    "acl_file /x\nallow_anonymous true\n",
    "pid_file /run/mosquitto/mosquitto.pid\npersistence true\n"
    "persistence_location /var/lib/mosquitto/\nlog_dest file /var/log/mosquitto/mosquitto.log\n",
])
def test_r4_non_openers_read_clear_again(tmp_path, sib):
    """I-2: bridge/general options never open the default listener — the r3
    allowlist turned these UNKNOWN and refused Install on 1883."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(sib)
    assert bp.port_claim(1883, confd) == ("clear", [])


def test_r4_the_opener_list_is_the_sources():
    """Pinned against conf.c:424-454 (2.0.21) — a name added or dropped here
    must be checked against the source again."""
    assert set(sc._OPENERS) == {
        "max_connections", "max_qos", "maximum_qos", "mount_point", "protocol",
        "socket_domain", "bind_interface", "use_username_as_clientid",
        "use_identity_as_username", "use_subject_as_username", "require_certificate",
        "tls_keyform", "cafile", "capath", "certfile", "keyfile", "tls_engine",
        "tls_engine_kpass_sha1", "ciphers", "ciphers_tls1.3", "dhparamfile",
        "psk_hint", "crlfile"}
    assert set(sc._SECURITY_OPENERS) == {
        "password_file", "psk_file", "auth_plugin", "plugin", "allow_zero_length_clientid"}
    for never in ("acl_file", "allow_anonymous", "connection", "persistence"):
        assert never not in sc._OPENERS and never not in sc._SECURITY_OPENERS


def test_r4_default_listener_port_and_host_span_files(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"port 1890\ninclude_dir {confd}\n")
    (confd / "a.conf").write_text("bind_address 127.0.0.1\n")
    assert bp.port_claim(1890, confd)[0] == "clash"
    assert bp.port_claim(1883, confd) == ("clear", [])


def test_r4_scan_reports_a_torn_bind_address(tmp_path):
    """N-1 M26."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"bind_address\t127.0.0.1\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"


def test_r4_interior_odd_whitespace_in_an_include_dir_path_is_unknown(tmp_path):
    """N-1 M15b."""
    etc, confd = _etc(tmp_path)
    (tmp_path / "ex\u00a0tra").mkdir()
    (etc / "mosquitto.conf").write_text(f"include_dir {tmp_path}/ex\u00a0tra\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"


def test_r4_size_cap_boundary(tmp_path):
    """N-1 M24: exactly the cap reads."""
    f = tmp_path / "cap.conf"
    f.write_bytes(b"#" * sc._MAX_CONF_BYTES)
    text, hits = sc._read_conf(f)
    assert text is not None and hits == []


def test_r4_screen_text_is_clipped(tmp_path):
    """N-2: a 2 MiB port token never becomes a 2 MiB argv."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("listener " + "9" * (2 * 1024 * 1024) + "\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and all(len(a) + len(b) < 2 * sc._CLIP + 100 for a, b in hits)
    f = tmp_path / "meshforge.conf"
    f.write_text("listener 1883 127.0.0.1\n" * 50000)
    assert len(bp.installed_listener(f)[1]) < sc._CLIP + 100


def test_r4_newline_and_tab_are_never_escaped(tmp_path):
    """N-1 B7."""
    shown = _argv_through_the_real_backend(tmp_path, "a\nb\tc")
    assert "\\n" not in shown and "\\t" not in shown and "b\tc" in shown


def test_r4_the_default_listener_hit_names_its_bind_address(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"port 1890\ninclude_dir {confd}\n")
    (confd / "a.conf").write_text("bind_address 127.0.0.1\n")
    state, hits = bp.port_claim(1890, confd)
    assert state == "clash" and "127.0.0.1" in hits[0][1]


def test_r4_a_torn_opener_line_is_unknown_on_the_default_port(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"max_connections\t5\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "torn default-listener line" in hits[0][1]
    assert bp.port_claim(1884, confd) == ("clear", [])


def test_r4_the_cap_holds_on_bytes_read_not_just_the_stat(tmp_path):
    """N-3: a file that grows after the fstat is still capped."""
    big = tmp_path / "grow.conf"
    big.write_bytes(b"#" * (sc._MAX_CONF_BYTES + 10))
    real_fstat = os.fstat

    class _Small:
        def __init__(self, st):
            self.st_mode, self.st_size = st.st_mode, 1

    with patch.object(sc.os, "fstat", side_effect=lambda fd: _Small(real_fstat(fd))):
        text, hits = sc._read_conf(big)
    assert text is None and "too large" in hits[0][1]



# --- r5 (Fable, by running, against conf.c 2.0.21) folds -------------------

_DIRECTIVES = {l.strip() for l in (Path(__file__).parent / "fixtures" /
               "mosquitto_2_0_21_directives.txt").read_text().splitlines()
               if l.strip() and not l.startswith("#")}


def test_r5_every_opener_key_is_a_real_conf_c_directive():
    """I-1: the r4 list carried the FIELD ciphers_tls13 for the directive
    ciphers_tls1.3 — a hand copy cannot pin a transcription."""
    assert len(_DIRECTIVES) > 100
    keys = set(sc._OPENERS) | set(sc._SECURITY_OPENERS) | {"port", "bind_address",
                                                           "listener", "per_listener_settings"}
    assert keys - _DIRECTIVES == set()


def test_r5_ciphers_tls1_3_opens_the_default_listener(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("ciphers_tls1.3 TLS_AES_256_GCM_SHA384\n")
    assert bp.port_claim(1883, confd)[0] == "clash"
    f = tmp_path / "meshforge.conf"
    f.write_text("ciphers_tls1.3 X\nlistener 1883 127.0.0.1\n")
    assert bp.installed_listener(f)[0] == "lan"


@pytest.mark.parametrize("main_tail,inc,port_ok", [
    ("port 1884\n", "port 1885\n", (1884, 1885)),     # include parsed INLINE first
])
def test_r5_every_named_port_is_a_candidate_never_scan_order(tmp_path, main_tail, inc, port_ok):
    """I-2: mosquitto parses include_dir files inline (conf.c:1326-1349), so
    'last port wins' is not the scan order — every port named is claimed."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\n" + main_tail)
    (confd / "a.conf").write_text(inc)
    for p in port_ok:
        state, hits = bp.port_claim(p, confd)
        assert state == "clash" and "if it is the last 'port'" in hits[0][1]
    assert bp.port_claim(1883, confd) == ("clear", [])


def test_r5_two_include_dirs_both_ports_claimed(tmp_path):
    etc, confd = _etc(tmp_path)
    zz = tmp_path / "zz"
    zz.mkdir()
    (zz / "a.conf").write_text("port 1884\n")
    (confd / "a.conf").write_text("port 1885\n")
    (etc / "mosquitto.conf").write_text(f"include_dir {zz}\ninclude_dir {confd}\n")
    assert bp.port_claim(1884, confd)[0] == "clash"
    assert bp.port_claim(1885, confd)[0] == "clash"


def test_r5_the_hit_list_is_capped_with_a_count(tmp_path):
    """N-1: 150k sibling lines made a 15 MB refusal."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("".join(f"listener 1883 h{i}\n" for i in range(500)))
    state, hits = bp.port_claim(1883, confd)
    assert state == "clash" and len(hits) == sc._MAX_HITS + 1
    assert hits[-1] == ("…", f"and {500 - sc._MAX_HITS} more")
    assert len(bp.port_claim_refusal(1883, (state, hits))) < 20000
    (confd / "a.conf").write_bytes(b"".join(b"listener\t%d\n" % i for i in range(500)))
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and hits[-1][1].startswith(sc.UNREADABLE)


def test_r5_per_listener_flag_in_one_conf_d_file_reaches_another(tmp_path):
    """N-2: the r4 'global over ALL files' fold, flag NOT in main."""
    etc, confd = _etc(tmp_path)
    (confd / "00-auth.conf").write_text("password_file /x\n")       # opener FIRST,
    (confd / "10-flag.conf").write_text("per_listener_settings true\n")   # flag in the LAST file
    assert bp.port_claim(1883, confd)[0] == "clash"


@pytest.mark.parametrize("body,state", [
    (b"protocol websockets\nlistener 1883 127.0.0.1\n", "lan"),
    (b"allow_zero_length_clientid false\nlistener 1883 127.0.0.1\n", "unknown"),
    (b"allow_zero_length_clientid 1\nlistener 1883 127.0.0.1\n", "loopback"),
    (b"require_certificate 0\nlistener 1883 127.0.0.1\n", "loopback"),
    (b"require_certificate true\nlistener 1883 127.0.0.1\n", "lan"),
    (b"bind_address 127.0.0.1\n", "loopback"),          # a bind_address-only file
    (b"bind_address 127.0.0.1\nbind_address 0.0.0.0\nlistener 1883 127.0.0.1\n", "lan"),
    # r6 I-1: the scan cannot see mosquitto's "empty" (it cuts '#', trims tabs)
    # — a bare opener stays an opener: the recorded safe-side over-report
    (b"protocol\nmax_connections\nlistener 1883 127.0.0.1\n", "lan"),
])
def test_r5_opener_values_in_installed_listener(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(body)
    assert bp.installed_listener(f)[0] == state



# --- r6 (Fable) folds: the scan never decides a value is "empty" -------------

@pytest.mark.parametrize("line", [
    "max_connections #5", "max_connections \t", "max_qos #1", "maximum_qos \t",
    "ciphers #HIGH", "psk_hint #x", "dhparamfile #x", "crlfile #x", "ciphers_tls1.3 #x",
])
def test_r6_a_value_mosquitto_reads_is_never_dropped(tmp_path, line):
    """I-1: conf.c treats '#' as a comment only at column 0 (:753) and reads
    the raw rest of the line — `max_connections #5` opens the default
    listener (atoi → 0 ≠ -1, :446)."""
    etc, confd = _etc(tmp_path)
    (confd / "other.conf").write_text(line + "\n")
    assert bp.port_claim(1883, confd)[0] in ("clash", "unknown")
    f = tmp_path / "meshforge.conf"
    f.write_text(line + "\nlistener 1884 127.0.0.1\n")
    assert bp.installed_listener(f)[0] in ("lan", "unknown")


@pytest.mark.parametrize("line", ["password_file #x", "psk_file #x", "plugin #x"])
def test_r6_a_security_opener_with_a_hash_value(tmp_path, line):
    etc, confd = _etc(tmp_path)
    (confd / "other.conf").write_text(f"per_listener_settings true\n{line}\n")
    assert bp.port_claim(1883, confd)[0] in ("clash", "unknown")
    f = tmp_path / "meshforge.conf"
    f.write_text(f"{line}\nlistener 1884 127.0.0.1\n")
    assert bp.installed_listener(f)[0] == "unknown"


def test_r6_the_meshanchor_note_survives_the_cap(tmp_path):
    """N-1: 20 earlier files on 1883 pushed 01-meshanchor.conf past the cap."""
    etc, confd = _etc(tmp_path)
    for i in range(20):
        (confd / f"00-a{i:02d}.conf").write_text("listener 1883 127.0.0.1\n")
    (confd / sc.MESHANCHOR_CONF_NAME).write_text("listener 1883 127.0.0.1\n")
    claim = bp.port_claim(1883, confd)
    assert claim[0] == "clash" and len(claim[1]) == sc._MAX_HITS + 1
    assert "point this profile at it" in bp.port_claim_refusal(1883, claim)


def test_r6_every_bind_address_counts_lan_first(tmp_path):
    """N-2: pinned in both orders."""
    f = tmp_path / "meshforge.conf"
    f.write_text("bind_address 0.0.0.0\nbind_address 127.0.0.1\nlistener 1883 127.0.0.1\n")
    assert bp.installed_listener(f)[0] == "lan"


@pytest.mark.parametrize("body", [
    "listener 1884 127.0.0.1\nbind_interface eth0\n",
    "bind_address 127.0.0.1\nbind_interface eth0\nlistener 1884 127.0.0.1\n",
])
def test_r6_bind_interface_is_unknown_not_loopback(tmp_path, body):
    """N-3: interface vs address is decided in net.c, outside the pinned source."""
    f = tmp_path / "meshforge.conf"
    f.write_text(body)
    assert bp.installed_listener(f)[0] in ("unknown", "lan")
    assert bp.installed_listener(f)[0] != "loopback"



def test_r7_lines_after_a_nul_line_are_dropped_exactly(tmp_path):
    """r7 I-1, by the ported reader: the NUL line swallows the rest of the
    file and the final fgets returns NULL — `port 1884` is never parsed, so
    max_connections' default listener is on 1883, every interface."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"max_connections 5\n# note\x00\nport 1884\n")
    assert bp.port_claim(1883, confd)[0] == "clash"
    assert bp.port_claim(1884, confd) == ("clear", [])


@pytest.mark.parametrize("tail", ["eth0\x0b", "\teth0", "eth0\x0c"])
def test_r7_a_torn_bind_interface_is_unknown_too(tmp_path, tail):
    """N-1: conf__parse_string trims isspace (misc_mosq.c:229-244)."""
    f = tmp_path / "meshforge.conf"
    f.write_text(f"listener 1883 127.0.0.1\nbind_interface {tail}\n")
    assert bp.installed_listener(f)[0] == "unknown"


#: the default each opener is compared against — conf.c:446-454 (+ the
#: listener__set_defaults values those lines imply); None = any value opens
_SOURCE_DEFAULTS = {
    "max_connections": ("-1",), "max_qos": ("2",), "maximum_qos": ("2",),
    "protocol": ("mqtt",), "tls_keyform": ("pem",),
    "use_username_as_clientid": ("false", "0"), "use_identity_as_username": ("false", "0"),
    "use_subject_as_username": ("false", "0"), "require_certificate": ("false", "0"),
    "allow_zero_length_clientid": ("true", "1"),
}
_BOOLS = {k for k, v in _SOURCE_DEFAULTS.items() if v == ("false", "0")}
#: realistic NON-default values from each directive's own domain in conf.c
_NON_DEFAULT = {"max_connections": ["5", "0"], "max_qos": ["0", "1"], "maximum_qos": ["0", "1"],
                "protocol": ["websockets"], "tls_keyform": ["engine"],
                "allow_zero_length_clientid": ["false", "0"],
                **{b: ["true", "1"] for b in _BOOLS}}


@pytest.mark.parametrize("name", sorted(set(sc._OPENERS) | set(sc._SECURITY_OPENERS)))
def test_r7_every_opener_default_and_non_default_value(tmp_path, name):
    """N-2: each opener's `keep` tuple IS the source's default, every
    realistic non-default value opens the default listener on 1883, and
    the default value opens nothing."""
    keep = sc._OPENERS.get(name, sc._SECURITY_OPENERS.get(name))
    assert keep == _SOURCE_DEFAULTS.get(name), name
    flag = "per_listener_settings true\n" if name in sc._SECURITY_OPENERS else ""
    etc, confd = _etc(tmp_path)
    for v in _NON_DEFAULT.get(name, ["x"]):
        (confd / "a.conf").write_text(f"{flag}{name} {v}\n")
        assert bp.port_claim(1883, confd)[0] == "clash", (name, v)
    for v in (keep or ()):
        (confd / "a.conf").write_text(f"{flag}{name} {v}\n")
        assert bp.port_claim(1883, confd) == ("clear", []), (name, v)


@pytest.mark.parametrize("torn", [b"port\x0b1883\n", b"bind_address\x0b127.0.0.1\n"])
def test_r7_a_torn_port_or_bind_address_beside_a_clean_port_is_unknown(tmp_path, torn):
    """N-3: the torn hit keeps a clean `port 1884` elsewhere from reading clear."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(torn)
    (confd / "b.conf").write_text("port 1884\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "torn line" in hits[0][1]



# --- r8 (Fable, C harness from misc_mosq.c) folds: a NUL is not modelled -----

@pytest.mark.parametrize("body,state", [
    (b"\x00junk\nlistener 1883\n", "clash"),            # line-start NUL: parsing resumes
    (b"# c\n\x00\nlistener 1883 0.0.0.0\n", "clash"),
    (b"\x00" + b"p" * 998 + b"listener 1883\n", "clash"),  # fgets splits at 999 bytes
    (b"listener 1883\x00\nlistener 1884\n", "clear"),     # swallowed to EOF: nothing parsed
])
def test_r8_a_nul_file_reads_what_mosquitto_parses(tmp_path, body, state):
    """r8 I-1/I-2, exact by the ported reader (golden-tested vs the C)."""
    etc, confd = _etc(tmp_path)
    (confd / "x.conf").write_bytes(body)
    assert bp.port_claim(1883, confd)[0] == state


@pytest.mark.parametrize("body", [b"\x00\nport 1883\n", b"\x00\nlistener 1883\n"])
def test_r8_a_nul_main_conf_is_never_clear(tmp_path, body):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_bytes(body)
    assert bp.port_claim(1883, confd)[0] != "clear"


def test_r8_a_nul_suffixed_port_line_never_hides_the_default_1883(tmp_path):
    """I-2: `port 1884\\0\\n` may parse as nothing — the default stays 1883."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("bind_address 0.0.0.0\n")
    (confd / "b.conf").write_bytes(b"port 1884\x00\n")
    assert bp.port_claim(1883, confd)[0] != "clear"


@pytest.mark.parametrize("body,state", [
    (b"listener 1883 127.0.0.1\n\x00\nlistener 1884 0.0.0.0\n", "lan"),   # measured lan wins
    (b"port 1883\nbind_address 127.0.0.1\x00\n", "lan"),                  # torn host: default
    (b"listener 1883 127.0.0.1\n\x00\n", "loopback"),   # the NUL line is skipped
    ("listener 1883 127.0.0.1\n".encode("utf-16"), "unknown"),            # N-3 UTF-16
])
def test_r8_installed_listener_never_loopback_with_a_nul(tmp_path, body, state):
    f = tmp_path / "meshforge.conf"
    f.write_bytes(body)
    assert bp.installed_listener(f)[0] == state


# --- r9 (Fable) folds: only what main loads counts ---------------------------

@pytest.mark.parametrize("opener", ["max_connections 5\n", "bind_address 0.0.0.0\n"])
def test_r9_a_conf_d_main_never_loads_cannot_move_the_default_port(tmp_path, opener):
    """F1: main opens the default listener (1883) and never includes conf.d —
    a `port 1884` there is never parsed (conf.c:1326-1349); 1883 never clear."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(opener)
    (confd / "x.conf").write_text("port 1884\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "clash"
    assert any("never loads it" in b for _, b in sc.sibling_listeners(1883, confd))


def test_r9_main_without_conf_d_says_our_config_would_not_load(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text("persistence true\n")
    state, hits = bp.port_claim(1884, confd)
    assert state == "unknown" and "never loads it" in hits[0][1]


def test_r9_main_including_conf_d_by_another_spelling_still_counts(tmp_path):
    etc, confd = _etc(tmp_path)
    alias = tmp_path / "alias.d"
    alias.symlink_to(confd)
    (etc / "mosquitto.conf").write_text(f"include_dir {alias}\n")
    (confd / "x.conf").write_text("listener 1883\n")
    assert bp.port_claim(1883, confd)[0] == "clash"
    assert bp.port_claim(1884, confd) == ("clear", [])


def test_r9_a_bare_listener_is_unknown_in_both_readers(tmp_path):
    """F3: conf.c:1482 "Empty listener value" — fatal, never lan, never a crash."""
    etc, confd = _etc(tmp_path)
    (confd / "x.conf").write_text("listener\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "no port" in hits[0][1]
    f = tmp_path / "meshforge.conf"
    f.write_text("listener\n")
    assert bp.installed_listener(f)[0] == "unknown"


# --- the reader is a PORT of mosquitto's (operator 2026-12-05) ---------------
# The scan's line reader drifted from mosquitto's 3x (CR r1, NUL r7/r8, a
# 999-byte tail r10). _mosquitto_lines ports fgets_extending + the conf.c
# line loop; the golden cases were produced by that C compiled verbatim.

_GOLDEN = __import__("json").loads(
    (Path(__file__).parent / "fixtures" / "mosquitto_reader_golden.json").read_text())


def test_the_reader_matches_mosquittos_compiled_reader():
    assert len(_GOLDEN["cases"]) >= 150
    for i, case in enumerate(_GOLDEN["cases"]):
        got = [ln.hex() for ln in sc._mosquitto_lines(bytes.fromhex(case["in"]))]
        assert got == case["lines"], (i, case["in"][:80])


@pytest.mark.parametrize("pad,dropped", [(999, True), (1999, True), (1000, False)])
def test_r10_an_unterminated_999_byte_tail_is_what_mosquitto_drops(tmp_path, pad, dropped):
    """r10 I-1: the tail exactly fills the buffer, the next fgets hits EOF and
    returns NULL — mosquitto never parses it; the scan agrees, byte for byte."""
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"port 1883\n" + b"bind_address 127.0.0.1".ljust(pad, b" "))
    assert bp.installed_listener(f)[0] == ("lan" if dropped else "loopback")


def test_a_cr_led_port_line_is_skipped_as_mosquitto_does(tmp_path):
    """r10 nit: conf.c:752 skips a line starting with CR."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"max_connections 5\n\rport 1884\n")
    assert bp.port_claim(1883, confd)[0] == "clash"
    assert bp.port_claim(1884, confd) == ("clear", [])


def test_screen_text_has_an_absolute_bound(tmp_path):
    """r10 nit: bound against a number, not against sc._CLIP itself."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("listener " + "9" * 100000 + "\n")
    assert all(len(a) + len(b) < 1000 for a, b in bp.port_claim(1883, confd)[1])


@pytest.mark.parametrize("line", ["include_dir {confd}#x", "include_dir relative.d",
                                  "include_dir {confd}/gone"])
def test_r10_an_undecided_include_never_claims_conf_d_unloaded(tmp_path, line):
    """r10 #2: a target the scan could not judge leaves 'does mosquitto load
    conf.d' UNKNOWN — conf.d is still scanned, its clash still measured."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(line.format(confd=confd) + "\n")
    (confd / sc.MESHANCHOR_CONF_NAME).write_text("listener 1883 0.0.0.0\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "clash"
    texts = [b for _, b in sc.sibling_listeners(1883, confd)]
    assert not any("never loads it" in t for t in texts)
    assert any("is UNKNOWN" in t for t in texts)


def test_r10_include_dir_with_trailing_crs_is_conf_d(tmp_path):
    """r10 #2: conf.c:756-762 strips EVERY trailing CR — the ported reader too."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_bytes(f"include_dir {confd}\r\r\n".encode())
    (confd / "a.conf").write_text("listener 1883 0.0.0.0\n")
    assert bp.port_claim(1883, confd) == ("clash", [(str(confd / "a.conf"), "listener 1883 0.0.0.0")])


def test_r10_conf_d_included_twice_is_unknown(tmp_path):
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {confd}/\n")
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "included 2 times" in hits[0][1]


# --- r11 (Fable, own compiled C) folds ---------------------------------------

def test_r11_the_reader_never_materialises_the_c_buffer():
    """F1: a NUL then 400k lines grew a real bytearray to ~400 MB (4 MiB → ~4 GB)."""
    import time
    import tracemalloc
    tracemalloc.start()
    t0 = time.monotonic()
    assert sc._mosquitto_lines(b"a\x00" + b"\n" * 4_000_000) == []
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # counted, not looped: ~2.5 s here vs ~28 s per-line (Pi 5) — a wide
    # margin both ways (r12 N5); 4 MiB ≈ 4 GB before r11
    assert peak < 200_000_000 and time.monotonic() - t0 < 15


def test_r11_r12_a_line_only_a_huge_realloc_delivers_is_unknown(tmp_path):
    """r11 F1 / r12 F1: after a NUL, delivering the line needs every realloc
    up to buflen (misc_mosq.c:276-278: failure DROPS it) — past what a NUL-free
    4 MiB file needs, that is box-dependent: UNKNOWN, never loopback/clear."""
    etc, confd = _etc(tmp_path)
    tail = b"\n" * 5000 + b"x"                     # got: the last fgets returns data
    (confd / "a.conf").write_bytes(b"max_connections 5\nport 1884\x00\n" + tail)
    assert bp.port_claim(1883, confd)[0] == "unknown"
    f = tmp_path / "meshforge.conf"
    f.write_bytes(b"max_connections 5\nbind_address 127.0.0.1\x00\n" + tail)
    assert bp.installed_listener(f)[0] == "unreadable"
    f.write_bytes(b"max_connections 5\nbind_address 127.0.0.1\x00\n" + b"\n" * 5000)
    assert bp.installed_listener(f)[0] == "lan"     # dropped either way: exact


def test_r11_an_include_dir_path_keeps_its_raw_bytes(tmp_path):
    """F2: 'replace' decoding reached a decoy U+FFFD directory and read clear."""
    etc, confd = _etc(tmp_path)
    raw = os.fsencode(str(etc)) + b"/x\xff"
    os.mkdir(raw)
    with open(raw + b"/a.conf", "wb") as fh:
        fh.write(b"listener 1883\n")
    (etc / "x�").mkdir()                       # the decoy
    (etc / "mosquitto.conf").write_bytes(
        b"include_dir " + os.fsencode(str(confd)) + b"\ninclude_dir " + raw + b"\n")
    assert bp.port_claim(1883, confd)[0] == "clash"


def test_r11_an_undecodable_byte_stops_atoi_as_c_does(tmp_path):
    """F2 test gap: 'ignore' would read `port 18\\xff83` as 1883; atoi reads 18."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"listener 18\xff83\n")
    assert bp.port_claim(1883, confd) == ("clear", [])
    assert bp.port_claim(18, confd)[0] == "clash"


def test_r11_bom_is_judged_on_the_parsed_lines(tmp_path):
    """nit 1: BOM then a NUL line swallows the file — mosquitto parses
    nothing, so nothing refuses; a parsed BOM-led line is fatal."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"\xef\xbb\xbf\x00\nlistener 1883\n")
    assert bp.port_claim(1883, confd) == ("clear", [])
    (confd / "a.conf").write_bytes(b"# c\n\xef\xbb\xbfport 1884\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"


def test_r11_a_kelvin_sign_name_is_not_loopback():
    assert bp.is_loopback_host("ip6-loopbacK") is False
    assert bp.is_loopback_host("ip6-loopback") is True


def test_r11_conf_d_twice_by_identity_and_a_whitespace_target(tmp_path):
    """nit 3 survivors: the identity branch counts; whitespace is undecided."""
    etc, confd = _etc(tmp_path)
    alias = tmp_path / "alias.d"
    alias.symlink_to(confd)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {alias}\n")
    assert "included 2 times" in bp.port_claim(1883, confd)[1][0][1]
    (etc / "mosquitto.conf").write_text(f"include_dir {confd} \n")
    texts = [b for _, b in sc.sibling_listeners(1883, confd)]
    assert any("is UNKNOWN" in t for t in texts) and not any("never loads" in t for t in texts)



# --- r12 (Fable) folds ---------------------------------------------------------

def test_r12_a_long_line_then_many_short_ones_is_linear():
    """F2: each fgets sliced buflen bytes after one long line — 507 s on 4 MiB."""
    import time
    t0 = time.monotonic()
    sc._mosquitto_lines(b"a" * (1 << 20) + b"\n" + b"\n" * (1 << 20))
    assert time.monotonic() - t0 < 15             # ~0.5 s now, ~10 s quadratic


def test_r12_a_degenerate_line_count_is_unknown_not_slow(tmp_path):
    """N1: per-line work downstream (18.6 s, 662 MB) — capped."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"persistence true\n" * (sc._MAX_CONF_LINES + 1))
    state, hits = bp.port_claim(1883, confd)
    assert state == "unknown" and "lines" in hits[0][1]
    (confd / "a.conf").write_bytes(b"persistence true\n" * sc._MAX_CONF_LINES)
    assert bp.port_claim(1883, confd) == ("clear", [])


def test_r12_the_realloc_floor_boundary():
    """N2: delivered exactly up to _REALLOC_SURE, UNKNOWN one step past it."""
    # entry buflen 1000; m newlines + the "x" tail = m + 1 counted reads, each
    # after a +1000 extension: final buflen = 1000 * (m + 2)
    m_ok = sc._REALLOC_SURE // 1000 - 2
    assert sc._mosquitto_lines(b"a\x00\n" + b"\n" * m_ok + b"x") == [b"a"]
    with pytest.raises(sc._ReaderOverflow):
        sc._mosquitto_lines(b"a\x00\n" + b"\n" * (m_ok + 1) + b"x")
    # a buffer already grown by an earlier long line (to 2000) is where it
    # starts: 2000 + 1000 * m — m_ok - 1 lands exactly on the floor, m_ok past it
    assert sc._mosquitto_lines(b"y" * 1500 + b"\na\x00\n" + b"\n" * (m_ok - 1) + b"x") \
        == [b"y" * 1500, b"a"]
    with pytest.raises(sc._ReaderOverflow):
        sc._mosquitto_lines(b"y" * 1500 + b"\na\x00\n" + b"\n" * m_ok + b"x")


_BUFLEN_FIXTURE = Path(__file__).parent / "fixtures" / "mosquitto_reader_buflen.json"


def _c_buflen_cases(key="cases"):
    import json
    return json.loads(_BUFLEN_FIXTURE.read_text())[key]


def test_r12_the_realloc_floor_is_what_a_nul_free_max_file_reaches():
    """The floor is not a guess: the biggest NUL-free file grows the PORT's
    buflen to exactly it (r13 review: this used to pass for any floor)."""
    big = b"z" * sc._MAX_CONF_BYTES          # one unterminated line, the cap
    assert sc._mosquitto_read(big) == ([big], sc._REALLOC_SURE)


def test_r13_n1_the_port_grows_its_buffer_exactly_as_the_compiled_c():
    """Witness for the floor: final buflen + lines delivered, per length, as
    mosquitto 2.0.21's own reader measured them (fixture _source)."""
    for case in _c_buflen_cases():
        lines, buflen = sc._mosquitto_read(b"z" * case["len"])
        assert (buflen, len(lines)) == (case["buflen"], case["lines"]), case


def test_r13_n1_the_realloc_floor_is_tight():
    """Fable r13 N1: the floor is the MOST the compiled C grows the buffer on
    any NUL-free file within the cap — derived from the C fixture, not from
    the formula. One step past it only a NUL line asks: UNKNOWN."""
    within = [c["buflen"] for c in _c_buflen_cases() if c["len"] <= sc._MAX_CONF_BYTES]
    assert sc._REALLOC_SURE == max(within) == 4_195_000


def test_r13_r2_n2_the_floor_formula_holds_at_every_measured_length():
    """Fable r13 r2 N2: pinned as GENERAL, not only at the 4 MiB cap (where
    dropping the inner +1 gives the same value): buflen is monotone in L, so
    the floor of a cap of L bytes is the C's own buflen at L."""
    for case in _c_buflen_cases():
        assert sc._realloc_floor(case["len"]) == case["buflen"], case


def _gen_fixture_module():
    """The generator's own recipe — writer and reader share ONE nul_input."""
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "scripts" / "gen_mosquitto_buflen_fixture.py"
    spec = importlib.util.spec_from_file_location("gen_mosquitto_buflen_fixture", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_r13_r3_the_fixture_was_generated_for_this_floor_and_grid():
    """A fixture regenerated for another floor, or hand-edited off the grid,
    is not the witness these tests assume."""
    import json
    doc = json.loads(_BUFLEN_FIXTURE.read_text())
    gen = _gen_fixture_module()
    assert doc["realloc_sure"] == sc._REALLOC_SURE
    keys = ("lead", "first", "nulrun", "seg", "k", "tail")
    assert [tuple(c[k] for k in keys) for c in doc["nul_cases"]] == \
        [tuple(c[k] for k in keys) for c in gen.nul_grid()]
    assert [c["len"] for c in doc["cases"]] == list(gen.NUL_FREE_LENS)


@pytest.mark.parametrize("seg", [0, 1, 998, 999, 1000, 1001, 1999, 2000, 2001])
def test_r13_r3_the_nul_fast_forward_matches_the_compiled_c(seg):
    """Fable r13 r2 N1 + r3 F1: the NUL fast-forward's read count, swept over
    the generator's grid (segment lengths at every 1000-byte boundary, counts
    straddling the floor, tails, a lead line, a SKIPPED `#` NUL line). The
    reader returning a line through a buffer past the floor → UNKNOWN (r3
    F2: the port's predicate, not "the line was parsed"); otherwise lines +
    final buflen exactly as the compiled C."""
    gen = _gen_fixture_module()
    cases = [c for c in _c_buflen_cases("nul_cases") if c["seg"] == seg]
    assert cases
    raised = 0
    for c in cases:
        data = gen.nul_input(c["lead"], c["first"], c["nulrun"], c["seg"], c["k"], c["tail"])
        if c["returned_past"]:
            with pytest.raises(sc._ReaderOverflow):
                sc._mosquitto_read(data)
            raised += 1
            continue
        lines, buflen = sc._mosquitto_read(data)
        assert (buflen, len(lines)) == (c["buflen"], c["lines"]), c
    assert 0 < raised < len(cases)          # both sides of the floor exercised


@pytest.mark.parametrize("chunk", range(6))
def test_r13_r4_seeded_random_inputs_match_the_compiled_c(chunk):
    """Fable r13 r4 F1: a bounded grid leaves the counting unpinned one step
    past its edge (8 wrong ports passed it). Seeded random inputs — several
    NULs, a NUL past the first chunk, CR, long segments/tails/leads, a third
    near the floor — measured on the compiled C. The sha256 proves the bytes
    are the ones C measured (a different `random` fails here, loudly)."""
    import hashlib
    gen = _gen_fixture_module()
    cases = _c_buflen_cases("random_cases")[chunk::6]
    assert cases
    for c in cases:
        data = gen.random_input(c["seed"])
        assert hashlib.sha256(data).hexdigest() == c["sha256"], \
            f"seed {c['seed']}: this Python's random builds other bytes than C measured"
        if c["returned_past"]:
            with pytest.raises(sc._ReaderOverflow):
                sc._mosquitto_read(data)
            continue
        lines, buflen = sc._mosquitto_read(data)
        assert (buflen, len(lines)) == (c["buflen"], c["lines"]), c["seed"]


def test_r13_r4_the_random_block_exercises_both_sides_of_the_floor():
    gen = _gen_fixture_module()
    cases = _c_buflen_cases("random_cases")
    assert [c["seed"] for c in cases] == list(gen.RANDOM_SEEDS)
    assert 0 < sum(c["returned_past"] for c in cases) < len(cases)


def test_r12_a_bom_on_a_later_parsed_line_is_fatal_too(tmp_path):
    """N3: conf.c:2191-2192 for EVERY parsed line, not only the first."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"persistence true\n\xef\xbb\xbfport 1884\n")
    assert bp.port_claim(1883, confd)[0] == "unknown"
