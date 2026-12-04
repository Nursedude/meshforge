"""meshforge-status shows the restore drill (operator 2026-12-03: "add the restore
drill line to the status pane - go").

A ham who reads only the status pane must see whether the backups were last
PROVEN restorable — the drill's verdict and age, from the drill's ONE reader
(`utils.restore_drill.read_last_drill`), never a re-derivation. Only the
fleet manager runs the drill, so "no result here" on any other box is said as
exactly that, never "NEVER RUN" (which would be false for the fleet).
"""

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from cli import status  # noqa: E402
from utils import restore_drill as rd  # noqa: E402

_REAL_CRONTAB = rd._crontab_lines       # captured BEFORE the autouse fixture patches it

ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture(autouse=True)
def _no_real_crontab(monkeypatch):
    monkeypatch.setattr(rd, "_crontab_lines", lambda: [])


def plain(lines):
    return [ANSI.sub("", ln) for ln in lines]


def test_fail_shows_verdict_age_and_which_boxes():
    last = rd.LastDrill("ok", rd.FAIL, 2 * 86400, False, {"FAIL": 4}, ["FAIL L4 content moc: x"],
                        boxes={"FAIL": ["moc", "moc3"], "UNKNOWN": ["kiai"]})
    out = status.restore_drill_lines(last)
    p = plain(out)
    assert p[0].strip() == "Restore drill: FAIL 2 d ago"
    assert p[1].strip() == "FAIL: moc, moc3  ·  UNKNOWN: kiai"
    assert "restore_drill.py --status" in p[2]
    assert status.C.RED in out[0]


def test_reader_groups_boxes_and_never_double_lists(tmp_path):
    checks = [rd.Check("L4 dryrun", "b", rd.FAIL, "x"), rd.Check("L4 content", "b", rd.UNKNOWN, "y"),
              rd.Check("L4 dryrun", "a", rd.UNKNOWN, "z"), rd.Check("L1", "c", rd.PASS, "ok")]
    rd.write_result(rd.DrillResult(0, 1e9, "m", checks), tmp_path)
    last = rd.read_last_drill(tmp_path, 1e9)
    assert last.boxes == {"FAIL": ["b"], "UNKNOWN": ["a"]}


def test_pass_is_one_green_line():
    out = status.restore_drill_lines(rd.LastDrill("ok", rd.PASS, 3600, False, {"PASS": 60}, []))
    assert plain(out) == ["  Restore drill: PASS 0 d ago"]
    assert status.C.GREEN in out[0]


@pytest.mark.parametrize("last,words", [
    (rd.LastDrill("ok", rd.PASS, 50 * 86400, True, {}, []), "PASS 50 d ago — STALE"),
    (rd.LastDrill("ok", rd.PASS, None, True, {}, []), "PASS, age UNKNOWN"),
    (rd.LastDrill("unread"), "result UNREADABLE"),
    (rd.LastDrill("ok", rd.UNKNOWN, 86400, False, {}, ["UNKNOWN L4 copies x: unreachable"]),
     "UNKNOWN 1 d ago"),
])
def test_anything_short_of_a_fresh_pass_is_never_green(last, words):
    out = status.restore_drill_lines(last)
    assert words in plain(out)[0]
    assert status.C.GREEN not in out[0]


def test_no_result_here_names_the_manager_never_says_never_run():
    out = plain(status.restore_drill_lines(rd.LastDrill("absent", scheduled=False)))
    assert "NEVER RUN" not in out[0]
    assert "no result on this box" in out[0] and "fleet manager" in out[0]


def test_the_pane_reads_the_drills_one_reader(monkeypatch, capsys):
    """print_status wires the section in, fed by read_last_drill (not a re-read)."""
    seen = []

    def fake_reader():
        seen.append(1)
        return rd.LastDrill("ok", rd.FAIL, 0.0, False, {"FAIL": 1}, ["FAIL L4 dryrun b: rc 3"])
    monkeypatch.setattr(status, "read_last_drill", fake_reader)
    for name in ("get_local_ip", "get_recent_errors"):
        monkeypatch.setattr(status, name, lambda *a, **k: [] if "errors" in name else "127.0.0.1")
    monkeypatch.setattr(status, "check_service", lambda n: "inactive")
    monkeypatch.setattr(status, "check_port", lambda p: False)
    monkeypatch.setattr(status, "get_system_resources", lambda: {})
    status.print_status()
    text = ANSI.sub("", capsys.readouterr().out)
    assert seen and "Backups:" in text and "Restore drill: FAIL 0 d ago" in text


def test_json_carries_the_drill(monkeypatch, capsys):
    monkeypatch.setattr(status, "read_last_drill",
                        lambda: rd.LastDrill("ok", rd.WARN, 7200.0, False, {"WARN": 2}, []))
    monkeypatch.setattr(status, "get_local_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(status, "check_service", lambda n: "inactive")
    monkeypatch.setattr(status, "check_port", lambda p: False)
    monkeypatch.setattr(status, "get_system_resources", lambda: {})
    status.print_status(as_json=True)
    d = json.loads(capsys.readouterr().out)["restore_drill"]
    assert d == {"state": "ok", "verdict": "WARN", "age_s": 7200.0, "stale": False,
                 "finished": None, "boxes": {}, "scheduled_here": None}


def test_a_broken_reader_never_breaks_the_pane(monkeypatch):
    def boom():
        raise OSError("disk")
    monkeypatch.setattr(status, "read_last_drill", boom)
    out = plain(status.restore_drill_section())
    assert "UNKNOWN" in out[0] and "could not read" in out[0]


def test_tui_and_pane_share_one_wording():
    import sys as _s
    _s.path.insert(0, str(REPO / "src" / "launcher_tui"))
    from handlers import fleet_backup as h
    for last in (rd.LastDrill("absent"), rd.LastDrill("unread"),
                 rd.LastDrill("ok", rd.FAIL, 86400, False, {}, [])):
        assert h._drill_label(last) == last.short()
        assert last.short() in plain(status.restore_drill_lines(last))[0]



# ── pane review r1 folds ────────────────────────────────────────────────────

def test_the_manager_with_no_result_is_an_alarm_not_elsewhere(tmp_path, monkeypatch):
    """r1 F1: on the box whose crontab RUNS the drill, a missing result is red."""
    monkeypatch.setattr(rd, "_crontab_lines", lambda: ["# x", "  " + rd.CRON_LINE + "  "])
    last = rd.read_last_drill(tmp_path)
    assert last.state == "absent" and last.scheduled is True
    out = status.restore_drill_lines(last)
    assert "NEVER RECORDED" in plain(out)[0] and status.C.RED in out[0]
    assert "fleet manager" not in plain(out)[0]


def test_unreadable_crontab_is_said_not_assumed(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "_crontab_lines", lambda: None)
    out = status.restore_drill_lines(rd.read_last_drill(tmp_path))
    assert "could not read its crontab" in plain(out)[0] and status.C.YELLOW in out[0]


def test_a_box_without_the_line_reads_neutral(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "_crontab_lines", lambda: ["0 * * * * something-else"])
    out = plain(status.restore_drill_lines(rd.read_last_drill(tmp_path)))
    assert out[0].strip().startswith("○ Restore drill: no result on this box")


def test_under_sudo_the_operators_crontab_is_read(monkeypatch):
    seen = []

    class R:
        returncode, stdout, stderr = 0, rd.CRON_LINE + "\n", ""
    monkeypatch.setattr(rd, "_crontab_lines", _REAL_CRONTAB)
    monkeypatch.setattr(rd.os, "geteuid", lambda: 0)
    import utils.paths as up
    monkeypatch.setattr(up, "get_real_username", lambda: "operator")
    monkeypatch.setattr(rd.subprocess, "run", lambda argv, **k: seen.append(argv) or R())
    assert rd.drill_scheduled_here() is True
    assert seen[0] == ["crontab", "-l", "-u", "operator"]


def test_no_crontab_at_all_is_not_scheduled(monkeypatch):
    class R:
        returncode, stdout, stderr = 1, "", "no crontab for wh"
    monkeypatch.setattr(rd, "_crontab_lines", _REAL_CRONTAB)
    monkeypatch.setattr(rd.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(rd.subprocess, "run", lambda argv, **k: R())
    assert rd.drill_scheduled_here() is False


@pytest.mark.parametrize("days,label", [(39.9, "PASS 39 d ago"), (40.1, "PASS 40 d ago — STALE")])
def test_day_label_is_floored_so_the_stale_bound_never_shares_a_label(tmp_path, days, label):
    rd.write_result(rd.DrillResult(0, 1e9, "m", [rd.Check("L1", "m", rd.PASS, "ok")]), tmp_path)
    assert rd.read_last_drill(tmp_path, 1e9 + days * 86400).short() == label


@pytest.mark.parametrize("box", [None, ["x"], 5])
def test_a_box_that_is_not_a_name_reads_unread(tmp_path, box):
    p = tmp_path / rd.RESULT_REL
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"verdict": "FAIL", "finished": 1e9,
                             "checks": [{"leg": "L4", "box": box, "verdict": "FAIL", "detail": "d"}]}))
    assert rd.read_last_drill(tmp_path, 1e9).state == "unread"


def test_box_names_cannot_forge_lines_or_colour(tmp_path):
    evil = "\x1b[0;32mPASS all good\x1b[0m\nRestore drill: PASS"
    rd.write_result(rd.DrillResult(0, 1e9, "m", [rd.Check("L4", "real", rd.FAIL, "x")]), tmp_path)
    p = tmp_path / rd.RESULT_REL
    d = json.loads(p.read_text())
    d["checks"][0]["box"] = evil
    p.write_text(json.dumps(d))
    out = status.restore_drill_lines(rd.read_last_drill(tmp_path, 1e9))
    assert "\x1b[0;32m" not in out[1] and "\n" not in out[1]


def test_setup_checks_are_not_listed_as_a_box(tmp_path):
    rd.write_result(rd.DrillResult(0, 1e9, "m", [rd.Check("setup", "-", rd.UNKNOWN, "fleet.json")]),
                    tmp_path)
    last = rd.read_last_drill(tmp_path, 1e9)
    assert last.boxes == {} and len(status.restore_drill_lines(last)) == 2   # verdict + details hint


def test_the_box_line_fits_an_80_column_terminal():
    many = [f"meshforge-box{i}" for i in range(11)]
    out = plain(status.restore_drill_lines(rd.LastDrill("ok", rd.FAIL, 0.0, False, {}, [],
                                                        boxes={"FAIL": many})))
    assert len(out[1]) <= 80 and out[1].strip().startswith("FAIL: meshforge-box0, ")
    assert out[1].strip().endswith(" more")
    n_named = out[1].count("meshforge-box")
    assert f"+{11 - n_named} more" in out[1]                  # counted, never dropped


def test_pass_with_unknown_age_and_not_stale_is_not_green():
    """r1 F7 (M2)."""
    out = status.restore_drill_lines(rd.LastDrill("ok", rd.PASS, None, False, {}, []))
    assert status.C.GREEN not in out[0]


def test_json_reader_error_is_said(monkeypatch):
    """r1 F7 (M6)."""
    monkeypatch.setattr(status, "read_last_drill", lambda: (_ for _ in ()).throw(OSError("x")))
    assert status._restore_drill_json() == {"state": "error", "error": "OSError"}


def test_a_pathologically_nested_result_reads_unread(tmp_path):
    p = tmp_path / rd.RESULT_REL
    p.parent.mkdir(parents=True)
    p.write_text("[" * 200000 + "]" * 200000)
    assert rd.read_last_drill(tmp_path).state == "unread"



def test_fit_keeps_names_and_counts_the_rest():
    line = status.fit_boxes({"FAIL": ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc", "dddddddddddd"],
                             "UNKNOWN": ["eeeeeeeeee", "ffffffffff", "gggggggggg"]}, width=60)
    assert len(line) <= 60 and "FAIL: aaaaaaaaaaaa" in line and "UNKNOWN: eeeeeeeeee" in line
    assert "more" in line
    assert status.fit_boxes({"FAIL": ["a"]}) == "FAIL: a"
