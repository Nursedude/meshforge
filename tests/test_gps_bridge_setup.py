"""The opt-in installer, run for real against a sandboxed /etc."""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SETUP = REPO / "scripts" / "gps_bridge_setup.sh"
SHA = hashlib.sha256((REPO / "scripts/gps_bridge.py").read_bytes()).hexdigest()
UNIT = "etc/systemd/system/meshforge-gps-bridge.service"
DROP = "etc/systemd/system/meshtasticd.service.d/60-gps-bridge.conf"
YAML = "etc/meshtasticd/config.d/meshforge-gps.yaml"


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "root"; (root / "etc/meshtasticd/config.d").mkdir(parents=True)
    (root / "etc/meshtasticd/config.yaml").write_text(
        "GPS:\n#  SerialPath: /dev/ttyS0\nGeneral:\n  ConfigDirectory: /etc/meshtasticd/config.d/\n")
    b = tmp_path / "bin"; b.mkdir()
    for name, body in {"systemctl": 'echo "$*" >> "$SC_LOG"; case "$*" in "is-active --quiet gpsd"*) exit ${GPSD_RC:-0};; is-active*) echo "${UNIT_STATE-active}";; enable*) exit ${EN_RC:-0};; restart*) exit ${RS_RC:-0};; try-restart*) [ -n "${TR_NOOP:-}${TR_RC:-}" ] || echo "$SHA" > "$VERSION"; echo new > "$VERSION.inv"; exit ${TR_RC:-0};; show*InvocationID*) cat "$VERSION.inv" 2>/dev/null || echo old;; esac',
                       "id": "exit ${ID_RC:-0}", "journalctl": 'f="${FEED:-UP}"; case "$*" in *INVOCATION_ID=new*) f="${NEW-$f}";; esac; [ -z "$f" ] || echo "GPS feed $f: x"'}.items():
        (b / name).write_text(f"#!/bin/bash\n{body}\n"); (b / name).chmod(0o755)
    nmea = tmp_path / "nmea"; nmea.write_text("$GPGGA,1*00\n" * 3)

    def full(env):
        return {"PATH": f"{b}:/usr/bin:/bin", "MF_GPS_ROOT": str(root), "MF_GPS_LINK": str(nmea),
                "MF_GPS_WAIT_S": "1", "SC_LOG": str(tmp_path / "sc"),
                "VERSION": str(tmp_path / "version"), "SHA": SHA, **env}

    def run(verb, **env):
        return subprocess.run(["bash", str(SETUP), verb], capture_output=True, text=True, timeout=20, env=full(env))
    run.popen = lambda verb, **env: subprocess.Popen(["bash", str(SETUP), verb], env=full(env))
    run.root, run.nmea, run.log = root, nmea, tmp_path / "sc"
    return run


def left(run):
    return [f for f in (UNIT, DROP, YAML) if (run.root / f).exists()]


def test_install_then_remove(box):
    p = box("install"); assert p.returncode == 0, p.stderr
    assert left(box) == [UNIT, DROP, YAML] and "restart meshtasticd" in p.stdout
    assert f"{REPO}/scripts/gps_bridge.py" in (box.root / UNIT).read_text()
    acts = [ln for ln in box.log.read_text().splitlines() if "restart" in ln]
    assert acts == ["restart meshforge-gps-bridge.service"]   # forgets our own test read; never touches the radio
    assert box("remove").returncode == 0 and left(box) == []


def test_no_gps_data_leaves_nothing_behind(box):
    box.nmea.write_text(""); p = box("install")
    assert p.returncode == 1 and "not touched" in p.stderr and left(box) == []


def test_gpsd_down_is_refused(box):
    p = box("install", GPSD_RC="3"); assert p.returncode == 1 and left(box) == []


@pytest.mark.parametrize("where", ["config.yaml", "config.d/other.yaml"])
@pytest.mark.parametrize("shape", ["GPS:\n  SerialPath: /dev/ttyUSB9\n", "GPS: {SerialPath: /dev/ttyS0}\n", '"GPS":\n  "SerialPath" : /dev/ttyS0\n'])
def test_an_existing_gps_port_is_refused(box, where, shape):
    f = box.root / "etc/meshtasticd" / where
    old = f.read_text() if f.exists() else ""
    f.write_text(shape + old.replace("GPS:\n", ""))
    p = box("install"); assert p.returncode == 1 and "SerialPath" in p.stderr and left(box) == []


def test_config_directory_not_loaded_is_refused(box):
    (box.root / "etc/meshtasticd/config.yaml").write_text("GPS:\n")
    assert box("install").returncode == 1 and left(box) == []


def test_refresh_never_installs_and_repairs_drift(box):
    assert "not installed" in box("refresh").stdout and left(box) == []
    box("install"); (box.root / UNIT).write_text("old\n")
    assert "updated" in box("refresh").stdout and "Type=notify" in (box.root / UNIT).read_text()
    assert "already current" in box("refresh").stdout


def test_update_sh_only_refreshes():
    s = (REPO / "scripts/update.sh").read_text(); i = s.index("# Refresh the GPS bridge"); blk = s[i:s.index("\nfi\n", i)]
    assert "if [[ -f /etc/systemd/system/meshforge-gps-bridge.service ]]" in blk
    assert 'gps_bridge_setup.sh" refresh' in blk and "systemctl" not in blk


def test_failed_start_or_missing_user_leaves_nothing(box):
    assert box("install", EN_RC="1").returncode == 1 and left(box) == []
    assert box("install", RS_RC="1").returncode == 1 and left(box) == []
    assert box("install", ID_RC="1").returncode == 1 and left(box) == []


def test_unwritable_radio_config_leaves_nothing(box):
    d = box.root / "etc/meshtasticd/config.d"; d.chmod(0o555)
    try:
        if os.access(d, os.W_OK): pytest.skip("root ignores modes")
        assert box("install").returncode == 1 and left(box) == []
    finally:
        d.chmod(0o755)


def test_interrupted_install_leaves_nothing(box):
    import signal
    import time
    os.unlink(box.nmea); os.mkfifo(box.nmea)                     # the feed check waits
    p = box.popen("install", MF_GPS_WAIT_S="3"); end = time.time() + 5
    while UNIT not in left(box) and time.time() < end: time.sleep(.02)
    assert UNIT in left(box); p.send_signal(signal.SIGTERM); assert p.wait(timeout=10) == 1 and left(box) == []


def test_reinstall_on_a_working_box_does_no_harm(box):
    box("install"); box.nmea.write_text("")                      # the radio took the data
    assert box("install").returncode == 0 and left(box) == [UNIT, DROP, YAML]
    assert box("install", FEED="DOWN").returncode == 1 and left(box) == [UNIT, DROP, YAML]


def test_a_failed_finish_of_a_partial_setup_leaves_nothing(box):
    box("install"); (box.root / YAML).unlink(); box.nmea.write_text("")
    assert box("install").returncode == 1 and left(box) == []


def test_status_verb(box):
    assert box("status").stdout.strip() == "absent"
    box("install"); assert box("status").stdout.startswith("active: GPS feed UP")
    assert box("status", UNIT_STATE="failed", FEED="DOWN").stdout.startswith("failed: GPS feed DOWN")
    assert box("status", UNIT_STATE="").stdout.startswith("unknown:")
    (box.root / UNIT).unlink(); assert box("status").stdout.startswith("partial:")


def running(box, what):
    """What the running bridge said about itself when it started."""
    v = box.nmea.parent / "version"
    v.unlink(missing_ok=True)
    if what is not None:
        v.write_text({"current": SHA, "other": "0" * 64}[what] + "\n")
    box.log.write_text("")


def restarts(box):
    log = box.log.read_text()
    assert "restart meshtasticd" not in log                       # never the radio
    return log.count("try-restart meshforge-gps-bridge.service")


@pytest.mark.parametrize("verb", ["install", "refresh"])
@pytest.mark.parametrize("what,n", [("current", 0), ("other", 1), (None, 0)])
def test_a_running_bridge_of_another_version_is_renewed_or_named(box, verb, what, n):
    """kiai 2026-12-21: install said OK while the old program ran on. One too
    old to state its version may drop the radio's port, so it is only named."""
    box("install"); running(box, what)
    p = box(verb); assert p.returncode == 0 and restarts(box) == n
    assert ("DIFFERENT VERSION" in p.stdout) is (what is None)
    assert ("  sudo systemctl restart meshforge-gps-bridge\n  sudo systemctl restart meshtasticd\n" in p.stdout) is (what is None)


@pytest.mark.parametrize("what,said", [("current", False), ("other", True), (None, True)])
def test_status_names_it_and_changes_nothing(box, what, said):
    box("install"); running(box, what); out = box("status").stdout
    assert ("DIFFERENT VERSION" in out) is said and restarts(box) == 0
    assert ("restart meshtasticd" in out) is (what is None)


@pytest.mark.parametrize("verb", ["install", "refresh"])
def test_a_changed_unit_file_alone_also_renews(box, verb):        # Fable r1 F1
    box("install"); running(box, "current"); (box.root / UNIT).write_text("old\n")
    assert box(verb).returncode == 0 and restarts(box) == 1
    running(box, "current"); (box.root / DROP).write_text("old\n")   # the radio's file, not the bridge's
    assert box(verb).returncode == 0 and restarts(box) == 0


def test_install_names_it_even_when_no_data_flows(box):            # Fable r1 F2
    box("install"); running(box, None); p = box("install", FEED="SILENT")
    assert p.returncode == 1 and "DIFFERENT VERSION" in p.stdout


@pytest.mark.parametrize("old,new,rc", [("SILENT", "WAITING", 0), ("UP", "DOWN", 1), ("UP", "", 1)])
def test_after_a_restart_only_the_new_process_is_believed(box, old, new, rc):   # Fable r2 N1
    box("install"); running(box, "other")
    p = box("install", FEED=old, NEW=new)
    assert restarts(box) == 1 and p.returncode == rc and ("installed and feeding" in p.stdout) is (rc == 0)


def test_a_stopped_bridge_is_neither_named_nor_restarted(box):
    box("install"); running(box, None)
    assert "DIFFERENT" not in box("status", UNIT_STATE="failed", FEED="DOWN").stdout
    running(box, "other"); box("refresh", UNIT_STATE="inactive"); assert restarts(box) == 0


@pytest.mark.parametrize("env,said", [({"TR_RC": "1"}, "did not restart"), ({"TR_NOOP": "1"}, "still not this version")])
def test_a_restart_that_did_not_help_is_a_failure(box, env, said):
    box("install"); running(box, "other")
    p = box("refresh", **env); assert p.returncode == 1 and said in p.stderr


def test_a_version_that_cannot_be_checked_is_unknown(box):
    b = box.nmea.parent / "bin" / "sha256sum"; b.write_text("#!/bin/bash\nexit 1\n"); b.chmod(0o755)
    box("install"); running(box, None)
    assert "UNKNOWN" in box("status").stdout and box("refresh").returncode == 0 and restarts(box) == 0


def test_update_sh_does_not_call_it_a_success(tmp_path):
    src = (REPO / "scripts/update.sh").read_text(); a = src.index("    if GPSB_OUT="); b = src.index("\nfi\n", a)
    (tmp_path / "scripts").mkdir()
    for out, colour in (("already current", "GREEN"), ("already current\nbridge is running a DIFFERENT VERSION", "YELLOW"), ("x UNKNOWN y", "YELLOW")):
        (tmp_path / "scripts/gps_bridge_setup.sh").write_text(f"cat <<'E'\n{out}\nE\n")
        (tmp_path / "t.sh").write_text(f"set -e; GREEN=GREEN YELLOW=YELLOW NC= INSTALL_DIR={tmp_path}\n" + src[a:b] + "\n")
        p = subprocess.run(["bash", str(tmp_path / "t.sh")], capture_output=True, text=True, timeout=10)
        assert p.returncode == 0 and p.stdout.strip().startswith(colour) and out in p.stdout


def test_check_has_no_side_effects(box):
    assert box("check").returncode == 0 and left(box) == [] and "enable" not in box.log.read_text()
    assert box("check", GPSD_RC="3").returncode == 1


def test_refresh_only_rewrites_and_remove_disables(box):
    box("install"); box.log.write_text(""); (box.root / UNIT).write_text("old\n"); box("refresh")
    acts = [ln for ln in box.log.read_text().splitlines() if not ln.startswith("is-active")]   # reads change nothing
    assert acts == ["daemon-reload"]
    box("remove"); assert "disable --now" in box.log.read_text()


def test_remove_that_could_not_remove_says_so(box):
    box("install"); d = box.root / "etc/meshtasticd/config.d"; d.chmod(0o555)
    try:
        if os.access(d, os.W_OK): pytest.skip("root ignores modes")
        p = box("remove"); assert p.returncode == 1 and "NOT fully removed" in p.stderr
    finally:
        d.chmod(0o755)


@pytest.mark.parametrize("rc,out,want", [
    (0, "absent", "absent"), (0, "active: GPS feed UP: x", "up"), (0, "active: GPS feed SILENT: x", "down"),
    (0, "active: GPS feed UNREAD: x", "down"), (0, "failed: GPS feed UP: x", "down"), (0, "active: GPS feed WAITING: x", "waiting"), (0, "partial: x", "partial"),
    (0, "active: no feed state in the journal, UNKNOWN", "unknown"), (0, "unknown: GPS feed UP: x", "unknown"),
    (0, "", "unknown"), (-1, "boom", "unknown"), (1, "active: GPS feed UP: x", "unknown")])
def test_status_reading(monkeypatch, rc, out, want):
    from utils import gps_bridge
    monkeypatch.setattr(gps_bridge, "_run", lambda *a, **k: (rc, out))
    assert gps_bridge.status()[0] == want


def test_the_tui_line_carries_the_older_version_notice(monkeypatch):
    from utils import gps_bridge
    monkeypatch.setattr(gps_bridge, "_run", lambda *a, **k: (0, "active: GPS feed UP: x\nDIFFERENT VERSION\n  sudo z"))
    line = gps_bridge.status()[1]
    assert line.startswith("live") and line.endswith("\n  DIFFERENT VERSION\n    sudo z")


def test_a_check_that_cannot_run_is_unknown_and_root_goes_through_sudo(monkeypatch):
    from utils import gps_bridge
    seen = []
    def boom(cmd, **k): seen.append(cmd); raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(gps_bridge.subprocess, "run", boom); monkeypatch.setattr(gps_bridge, "_sudo_cmd", lambda c: ["sudo"] + c)
    assert gps_bridge.status()[0] == gps_bridge.UNKNOWN and gps_bridge.install()[0] is False and gps_bridge.can_install() is False
    assert [c[0] for c in seen] == ["bash", "sudo", "bash"]


@pytest.fixture
def tui(monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    import sys
    sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
    from handlers import quick_actions as qa
    from utils import gps_bridge

    def go(state="absent", yes=(), gpsd=True, can=True, unit=False, ok=True):
        log = []; h = qa.QuickActionsHandler.__new__(qa.QuickActionsHandler); h.ctx = MagicMock()
        h.ctx.dialog.yesno.side_effect = list(yes)
        unit_file = tmp_path / "unit"; unit_file.touch() if unit else unit_file.unlink(missing_ok=True)
        monkeypatch.setattr(gps_bridge, "UNIT_FILE", unit_file)
        monkeypatch.setattr(gps_bridge, "declined_marker", lambda: tmp_path / "c" / "declined")
        monkeypatch.setattr(gps_bridge, "status", lambda: (log.append("status"), (state, "d"))[1])
        monkeypatch.setattr(gps_bridge, "can_install", lambda: (log.append("can"), can)[1])
        monkeypatch.setattr(gps_bridge, "install", lambda: (log.append("install"), (ok, "m"))[1])
        monkeypatch.setattr(qa, "restart_service", lambda n: (log.append("restart " + n), (True, "ok"))[1])
        h._gps_bridge_section(gpsd); return log
    return go


def test_tui_install_and_restart_only_on_yes(tui):
    assert tui(yes=(True, True)) == ["can", "status", "install", "restart meshtasticd"]
    assert tui(yes=(True, False)) == ["can", "status", "install"]
    assert tui(yes=(True,), ok=False) == ["can", "status", "install"]
    assert tui("partial", yes=(True, False), unit=True) == ["status", "install"]


def test_tui_partial_setup_can_always_be_finished_but_needs_gpsd(tui):
    assert tui(yes=(False,)) and tui("partial", yes=(False,), unit=True) == ["status"]
    assert tui("partial", yes=(True, False), unit=True) == ["status", "install"]
    assert tui("partial", unit=True, gpsd=False) == ["status"]


def test_tui_remembers_no(tui, capsys):
    assert tui(yes=(False,)) == ["can", "status"]
    assert tui() == ["can", "status"] and "gps_bridge_setup.sh install" in capsys.readouterr().out


def test_tui_does_not_nag_when_the_answer_cannot_be_read(tui, tmp_path):
    d = tmp_path / "c"; d.mkdir(); d.chmod(0)                    # really unreadable
    try:
        if os.access(d, os.X_OK): pytest.skip("root ignores modes")
        assert tui() == ["can", "status"]                       # a dialog here would raise StopIteration
    finally:
        d.chmod(0o755)


def test_tui_is_silent_where_the_bridge_does_not_apply(tui, capsys):
    assert tui(gpsd=False) == [] and tui(can=False) == ["can"] and capsys.readouterr().out == ""


@pytest.mark.parametrize("state", ["up", "waiting", "down", "unknown"])
def test_tui_offers_nothing_when_installed(tui, state):
    assert tui(state, unit=True) == ["status"]
