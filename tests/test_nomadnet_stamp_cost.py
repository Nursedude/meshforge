"""A new NomadNet must not make the gateway solve a puzzle for every message.

Stranger drill 52428774934 (2026-12-28): NomadNet 1.5.2's own default,
required_stamp_cost = 20, and a message that had not arrived after 5 minutes.
"""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("nomadnet_stamp_cost", ROOT / "scripts/nomadnet_stamp_cost.py")
s = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s)

# the lines NomadNet 1.5.2 writes, around the setting
CONFIG = """[logging]
loglevel = 4

[client]
enable_client = yes
# of 30 could take several minutes, even on
# a fast computer.
required_stamp_cost = 20

# required_stamp_cost = 20 in a comment is not a setting
accept_invalid_stamps = False

[textui]
theme = dark
"""


def box(tmp_path, text=CONFIG, mode=0o600):
    d = tmp_path / ".nomadnetwork"
    d.mkdir()
    (d / "config").write_text(text)
    (d / "config").chmod(mode)
    return d / "config"


def test_the_default_is_turned_off_and_nothing_else_changes(tmp_path, capsys):
    cfg = box(tmp_path)
    assert s.run(tmp_path) == s.CHANGED
    assert cfg.read_text() == CONFIG.replace("\nrequired_stamp_cost = 20\n", "\nrequired_stamp_cost = None\n")
    assert cfg.stat().st_mode & 0o777 == 0o600
    backup, = cfg.parent.glob("config.bak.*")
    assert backup.read_text() == CONFIG and backup.stat().st_mode & 0o777 == 0o600
    said = capsys.readouterr().out
    assert "anyone on Reticulum can write" in said and str(backup) in said
    assert s.run(tmp_path) == s.OFF                      # a second run finds nothing to do
    assert len(list(cfg.parent.iterdir())) == 2


@pytest.mark.parametrize("value, rc", [
    ("None", s.OFF), ("none", s.OFF), ("0", s.OFF), ("-1", s.OFF), ("+0", s.OFF),
    ("16", s.CHOSEN), ("21", s.CHOSEN), ("200", s.CHOSEN),
    ("", s.UNKNOWN), ("20, 21", s.UNKNOWN)])
def test_any_other_value_is_left_alone(tmp_path, value, rc):
    text = CONFIG.replace("\nrequired_stamp_cost = 20\n", f"\nrequired_stamp_cost = {value}\n")
    cfg = box(tmp_path, text)
    assert s.run(tmp_path) == rc
    assert cfg.read_text() == text and len(list(cfg.parent.iterdir())) == 1


@pytest.mark.parametrize("line", ["required_stamp_cost = 20", "  required_stamp_cost=20", "required_stamp_cost = '20'",
                                  "required_stamp_cost = 20  # mine", "required_stamp_cost = 020"])
def test_the_ways_the_default_can_be_written(tmp_path, line):
    cfg = box(tmp_path, f"[client]\r\n{line}\r\nx = 1\r\n")
    assert s.run(tmp_path) == s.CHANGED
    new = cfg.read_bytes().decode()
    assert "None" in new and "20" not in new and new.endswith("\r\nx = 1\r\n")
    assert ("# mine" in new) == ("# mine" in line)


def test_not_set_or_set_in_another_section_is_off(tmp_path):
    text = "[client]\na = 1\n[other]\nrequired_stamp_cost = 20\n"
    cfg = box(tmp_path, text)
    assert s.run(tmp_path) == s.OFF and cfg.read_text() == text


def test_a_key_in_a_section_inside_client_is_not_clients(tmp_path):
    text = "[client]\na = 1\n[[sub]]\nrequired_stamp_cost = 20\n"
    cfg = box(tmp_path, text)
    assert s.run(tmp_path) == s.OFF and cfg.read_text() == text


def test_it_changes_the_config_nomadnet_loads(tmp_path):
    """NomadNet takes /etc/nomadnetwork, then ~/.config/nomadnetwork, then ~/.nomadnetwork."""
    dead = box(tmp_path)
    live = tmp_path / ".config/nomadnetwork/config"
    live.parent.mkdir(parents=True)
    live.write_text(CONFIG)
    assert s.run(tmp_path) == s.CHANGED
    assert "= None" in live.read_text() and dead.read_text() == CONFIG
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "config").write_text(CONFIG)
    assert s.config_path(tmp_path, etc) == etc / "config"


@pytest.fixture(autouse=True)
def _no_etc_on_this_box(monkeypatch, tmp_path_factory):
    none = tmp_path_factory.mktemp("no-etc")
    monkeypatch.setattr(s.config_path, "__defaults__", (none,))


def test_set_twice_is_unknown(tmp_path):
    text = "[client]\nrequired_stamp_cost = 20\nrequired_stamp_cost = 5\n"
    cfg = box(tmp_path, text)
    assert s.run(tmp_path) == s.UNKNOWN and cfg.read_text() == text


def test_no_file_is_unknown_never_off(tmp_path):
    assert s.run(tmp_path) == s.UNKNOWN


def test_a_dry_run_and_a_failed_write_change_nothing(tmp_path, monkeypatch):
    cfg = box(tmp_path)
    assert s.run(tmp_path, dry_run=True) == s.CHANGED
    assert cfg.read_text() == CONFIG and len(list(cfg.parent.iterdir())) == 1
    monkeypatch.setattr(s.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    assert s.run(tmp_path) == s.UNKNOWN
    assert cfg.read_text() == CONFIG and not list(cfg.parent.glob(".stamp-*"))


def test_a_symlink_stays_one(tmp_path):
    cfg = box(tmp_path)
    real = tmp_path / "real-config"
    cfg.rename(real)
    cfg.symlink_to(real)
    assert s.run(tmp_path) == s.CHANGED
    assert cfg.is_symlink() and "= None" in real.read_text()


def test_nomadnets_own_parser_reads_it_as_none(tmp_path):
    configobj = pytest.importorskip("RNS.vendor.configobj")
    cfg = box(tmp_path)
    s.run(tmp_path)
    assert configobj.ConfigObj(str(cfg))["client"]["required_stamp_cost"].lower() == "none"


SH = (ROOT / "scripts/configure_gateway.sh").read_text(encoding="utf-8")
STEP = SH[SH.index('step "Checking what NomadNet asks of senders"'):SH.index("# Detect meshforge channel index")]


@pytest.mark.parametrize("rc, dry, active, restart, says, restarts", [
    (0, "0", 0, 0, "    WHY", False),
    (10, "0", 0, 0, "NomadNet restarted. A running gateway stops", True),
    (10, "0", 3, 0, "NomadNet was not restarted here", False),
    (10, "0", 0, 1, "NomadNet was not restarted here", True),
    (10, "1", 0, 0, "    WHY", False),
    (3, "0", 0, 0, "WARN: WHY", False),
    (2, "0", 0, 0, "WARN: WHY", False)])
def test_the_setup_step(tmp_path, rc, dry, active, restart, says, restarts):
    script = f"""
step() {{ echo "==> $1"; }}; warn() {{ echo "WARN: $1"; }}
sudo() {{ shift 2; case "$*" in *nomadnet_stamp_cost.py*) echo "ARGS $*" >&3; echo WHY; return {rc};;
  *is-active*) return {active};; *"--user restart nomadnet"*) echo RESTART >&3; return {restart};; esac; echo "ODD $*"; }}
id() {{ echo 1000; }}
DRY_RUN={dry}; TARGET_HOME=/home/ham; TARGET_USER=ham; SYS_PY=py; REPO_ROOT=/r
{STEP}
echo WENT-ON"""
    log = tmp_path / "log"
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", f"exec 3>'{log}'\n{script}"],
                       capture_output=True, text=True, timeout=30, env={"PATH": os.environ["PATH"]})
    assert r.returncode == 0 and says in r.stdout and "WENT-ON" in r.stdout and "ODD" not in r.stdout, r.stdout + r.stderr
    calls = log.read_text()
    assert ("RESTART" in calls) == restarts and ("--dry-run" in calls) == (dry == "1")
