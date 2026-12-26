"""Repair RNS mends the broken lines of rnsd.service and keeps the rest.

2026-12-26 (Fable review of the v0.8.0 notes): the repair wrote a whole new
unit with no User=, so an rnsd that ran as the operator came back as root,
with its --config and every other option gone. And a unit that could not be
read or written was followed by "Service file: OK".
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

import launcher_tui.handlers._rns_repair as rr

UNIT = "/etc/systemd/system/rnsd.service"
REAL_PATH = Path


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box in a folder: the unit, the app's rnsd, and an RNS config."""
    unit, venv = tmp_path / "rnsd.service", tmp_path / "venv-rnsd"
    own = tmp_path / "own-rnsd"
    for binary in (venv, own):
        binary.write_text("#!/bin/sh\n")
    config = tmp_path / "config"
    config.write_text("[reticulum]\n[interfaces]\n")
    places = {UNIT: unit, "/opt/meshforge/venv/bin/rnsd": venv,
              "/opt/meshanchor/venv/bin/rnsd": venv}
    monkeypatch.setattr(rr, "Path", lambda p: places.get(str(p), REAL_PATH(p)))
    calls = []

    def write(path, text):
        calls.append("write")
        places.get(path, REAL_PATH(path)).write_text(text)
        return True, "ok"

    monkeypatch.setattr(rr, "_sudo_write", write)
    monkeypatch.setattr(rr, "daemon_reload", lambda: (calls.append("reload"), (True, ""))[1])
    monkeypatch.setattr(rr, "enable_service", lambda n: (calls.append("enable"), (True, ""))[1])
    monkeypatch.setattr(rr.ReticulumPaths, "get_config_file", lambda: config)
    return SimpleNamespace(unit=unit, venv=venv, own=own, config=config, calls=calls,
                           meshtastic=lambda: config.write_text(
                               "[reticulum]\n[interfaces]\n  [[Meshtastic Interface]]\n"))


def _unit(binary, *, unit_extra="After=network-online.target meshtasticd.service\n",
          service_extra="", args="--config /etc/reticulum --service"):
    return ("[Unit]\nDescription=mine\n" + unit_extra
            + "\n[Service]\nType=simple\nUser=op\nGroup=op\n"
            + f"ExecStart={binary} {args}\n" + service_extra
            + "Environment=A=b\nRestart=always\n\n[Install]\nWantedBy=multi-user.target\n")


def _section(text, name):
    out, here = [], None
    for ln in text.splitlines():
        if ln.startswith("["):
            here = ln
        elif here == f"[{name}]" and ln:
            out.append(ln)
    return out


def test_a_missing_binary_is_replaced_and_nothing_else(box, capsys):
    before = _unit("/gone/rnsd")
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is True
    assert box.unit.read_text() == before.replace("/gone/rnsd", str(box.venv))
    assert box.calls == ["write", "reload", "enable"]


def test_missing_ordering_adds_one_line_and_nothing_else(box):
    before = _unit(box.own, unit_extra="After=network-online.target\n")
    box.unit.write_text(before)
    box.meshtastic()
    assert rr.validate_rnsd_service_file() is True
    new = box.unit.read_text().splitlines()
    assert [ln for ln in new if ln != "After=meshtasticd.service"] == before.splitlines()
    assert "After=meshtasticd.service" in _section(box.unit.read_text(), "Unit")


def test_misplaced_limits_move_with_their_values(box):
    box.unit.write_text(_unit(box.own, service_extra="StartLimitIntervalSec=90\nStartLimitBurst=7\n"))
    assert rr.validate_rnsd_service_file() is True
    text = box.unit.read_text()
    assert {"StartLimitIntervalSec=90", "StartLimitBurst=7"} <= set(_section(text, "Unit"))
    assert not [ln for ln in _section(text, "Service") if ln.startswith("StartLimit")]
    assert {"User=op", "Group=op", "Environment=A=b", "Restart=always"} <= set(_section(text, "Service"))


def test_a_limit_already_in_unit_wins_over_the_misplaced_one(box):
    box.unit.write_text(_unit(box.own, unit_extra="After=meshtasticd.service\nStartLimitBurst=3\n",
                              service_extra="StartLimitBurst=7\n"))
    assert rr.validate_rnsd_service_file() is True
    assert box.unit.read_text().count("StartLimitBurst") == 1
    assert "StartLimitBurst=3" in _section(box.unit.read_text(), "Unit")


@pytest.mark.parametrize("binary", ["{own}", "-{own}", '"{own}"', "%h/bin/rnsd", "rnsd"])
def test_a_binary_that_is_there_or_cannot_be_judged_is_left(box, capsys, binary):
    before = _unit(binary.format(own=box.own))
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == before and box.calls == []


@pytest.mark.parametrize("shape", ["-{}", '"{}"', "@{}"])
def test_prefix_and_quotes_survive_a_replaced_binary(box, shape):
    before = _unit(shape.format("/gone/rnsd"))
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is True
    assert box.unit.read_text() == before.replace("/gone/rnsd", str(box.venv))


def test_comments_are_not_directives(box):
    before = _unit(box.own, service_extra="# ExecStart=/gone/rnsd\n# StartLimitBurst=5\n")
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == before


def test_a_second_repair_changes_nothing(box):
    box.unit.write_text(_unit("/gone/rnsd", unit_extra="After=network-online.target\n",
                              service_extra="StartLimitBurst=7\n"))
    box.meshtastic()
    assert rr.validate_rnsd_service_file() is True
    once = box.unit.read_text()
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == once


def test_a_unit_that_names_no_user_is_not_given_one(box):
    """Who rnsd runs as is the "Fix rnsd to run as" screen's choice, never this one's."""
    before = _unit("/gone/rnsd").replace("User=op\nGroup=op\n", "")
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is True
    assert "User=" not in box.unit.read_text()


def test_no_rnsd_to_point_at_is_said_and_the_line_is_left(box, monkeypatch, capsys):
    box.venv.unlink()
    monkeypatch.setattr(rr.shutil, "which", lambda n: None)
    before = _unit("/gone/rnsd")
    box.unit.write_text(before)
    if REAL_PATH("/usr/local/bin/rnsd").exists():
        real = rr.Path
        monkeypatch.setattr(rr, "Path", lambda p: box.unit.parent / "absent"
                            if str(p) == "/usr/local/bin/rnsd" else real(p))
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert box.unit.read_text() == before
    assert "No rnsd binary found" in out and "Service file: OK" not in out


def test_ok_is_said_only_for_a_unit_that_was_judged(box, monkeypatch, capsys):
    box.unit.write_text(_unit(box.own))
    assert rr.validate_rnsd_service_file() is False
    assert "Service file: OK" in capsys.readouterr().out

    box.unit.write_text(_unit("/gone/rnsd"))
    monkeypatch.setattr(rr, "_sudo_write", lambda p, t: (False, "read-only"))
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert "read-only" in out and "Service file: OK" not in out

    box.unit.write_bytes(b"\xff\xfe[Unit]\n")
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert "could not be read" in out and "Service file: OK" not in out


def test_no_caller_says_ok_for_it():
    here = REAL_PATH(rr.__file__).parent
    for name in ("_rns_repair.py", "rns_diagnostics.py"):
        assert "if not service_fixed" not in (here / name).read_text()


def test_a_quoted_path_with_a_space(box):
    """Review r1: the path was cut at the space, and a working unit broken."""
    folder = box.unit.parent / "my dir"
    folder.mkdir()
    (folder / "rnsd").write_text("#!/bin/sh\n")
    before = _unit(f'"{folder}/rnsd"')
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == before
    (folder / "rnsd").unlink()
    assert rr.validate_rnsd_service_file() is True
    assert box.unit.read_text() == before.replace(f"{folder}/rnsd", str(box.venv))


@pytest.mark.parametrize("masked", [True, False])
def test_a_masked_or_empty_unit_is_left_and_said(box, capsys, masked):
    """Review r1: it became a unit with no ExecStart, enabled, and "Fixed"."""
    if masked:
        box.unit.symlink_to("/dev/null")
    else:
        box.unit.write_text("")
    box.meshtastic()
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert box.calls == [] and "NOT checked" in out and "Service file: OK" not in out


def test_unit_header_as_the_last_line(box):
    box.unit.write_text("[Service]\nUser=op\nStartLimitBurst=7\n"
                        f"ExecStart={box.own} --service\n[Unit]")
    assert rr.validate_rnsd_service_file() is True
    assert box.unit.read_text().endswith("[Unit]\nStartLimitBurst=7\n")


@pytest.mark.parametrize("line", [
    "ExecStart=/gone/venv/bin/python3 -m RNS.Utilities.rnsd", "ExecStart=%h/bin/rnsd",
    "ExecStart=\\\n  /gone/rnsd --service", "# nothing starts it"])
def test_what_was_not_judged_is_said_never_ok(box, capsys, line):
    before = _unit(box.own).replace(f"ExecStart={box.own} --config /etc/reticulum --service", line)
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert box.unit.read_text() == before
    assert "NOT fixed" in out and "Service file: OK" not in out


def test_a_binary_we_may_not_look_at_is_not_missing(box, monkeypatch, capsys):
    class Hidden:
        name = "rnsd"

        def exists(self):
            raise PermissionError("no")
    known = rr.Path
    monkeypatch.setattr(rr, "Path", lambda p: Hidden() if str(p) == "/hidden/rnsd" else known(p))
    before = _unit("/hidden/rnsd")
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == before and "NOT fixed" in capsys.readouterr().out


def test_ordering_is_added_only_for_a_meshtastic_interface(box, capsys):
    before = _unit(box.own, unit_extra="# After=meshtasticd.service\nWants=meshtasticd.service\n")
    box.unit.write_text(before)
    assert rr.validate_rnsd_service_file() is False
    assert box.unit.read_text() == before and "Service file: OK" in capsys.readouterr().out
    box.meshtastic()   # a comment or a Wants= is no ordering
    assert rr.validate_rnsd_service_file() is True


def test_an_rns_config_that_cannot_be_read_is_said(box, monkeypatch, capsys):
    def boom():
        raise PermissionError("no")
    monkeypatch.setattr(rr.ReticulumPaths, "get_config_file", boom)
    box.unit.write_text(_unit(box.own))
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert "order after meshtasticd was not checked" in out and "Service file: OK" not in out


def test_no_unit_is_said(box, capsys):
    assert rr.validate_rnsd_service_file() is False
    out = capsys.readouterr().out
    assert "not installed" in out and "Service file: OK" not in out
