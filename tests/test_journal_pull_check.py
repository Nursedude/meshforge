"""scripts/journal_pull_check.py — RAM-journal boxes must be copied, and
copies must keep up. Founding case (2026-12-22): seven boxes logged to RAM,
one was copied, nothing said so. No ssh and no real crontab here."""

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from utils import journal_pull_view as view

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "journal_pull_check", REPO / "scripts" / "journal_pull_check.py")
jc = importlib.util.module_from_spec(_spec)
sys.modules["journal_pull_check"] = jc
_spec.loader.exec_module(jc)

T = 1_797_964_878_196_366
MIN = 60 * 1_000_000
RAM = jc.Box(True, jc.RAM, T)
DISK = jc.Box(True, jc.DISK, T)
DOWN = jc.Box(False)


def row(**kw):
    return dict({"granted": True, "active": True, "phase": "streaming", "problem": None,
                 "last_realtime": T}, **kw)


def hdr(*files, newest=T):
    text = "".join(f"File path: {p}\nState: {s}\n" for p, s in files)
    return text + (json.dumps({"__REALTIME_TIMESTAMP": str(newest)}) + "\n" if newest else "")


RUN = "/run/log/journal/m/system.journal"
VAR = "/var/log/journal/m/system.journal"


@pytest.mark.parametrize("out,want", [
    (hdr((RUN, "ONLINE")), jc.Box(True, jc.RAM, T)),
    (hdr((VAR, "ONLINE")), jc.Box(True, jc.DISK, T)),
    (hdr((VAR, "ONLINE"), (RUN, "ONLINE")), jc.Box(True, jc.RAM, T)),
    (hdr((RUN, "ARCHIVED"), (VAR, "ONLINE")), jc.Box(True, jc.DISK, T)),
    (hdr((RUN, "OFFLINE")), jc.Box(True, jc.UNKNOWN, T)),
    (hdr((RUN, "ONLINE"), newest=None), jc.Box(True, jc.RAM, None)),
    (hdr((RUN, "ONLINE"), newest=None) + "{broken\n", jc.Box(True, jc.RAM, None)),
    ("", jc.Box(True, jc.UNKNOWN, None)),
])
def test_the_live_file_says_where_a_box_logs(out, want):
    assert jc.parse_box(out) == want


def test_the_founding_case_names_every_uncopied_box():
    rc, lines = jc.judge({"lab": RAM, "a": RAM, "b": RAM, "c": DISK}, {"lab": row()}, {})
    assert rc == 1
    assert "a: logs are in memory only" in lines[-1] and "b: logs are in memory only" in lines[-1]
    assert "c:" not in lines[-1] and "lab:" not in lines[-1]


def test_all_copied_is_ok():
    rc, lines = jc.judge({"a": RAM, "c": DISK}, {"a": row()}, {})
    assert (rc, lines[-1]) == (0, "OK: 1 copied and current, 1 on disk")


@pytest.mark.parametrize("r,b,rc,want", [
    (row(active=False), RAM, 1, "stopped"),
    (row(active=False), DOWN, 1, "stopped"),
    (row(last_realtime=T - 31 * MIN), RAM, 1, "31 min behind"),
    (row(last_realtime=T - 29 * MIN), RAM, 0, "OK"),
    (row(last_realtime=None), RAM, 1, "copied nothing"),
    (row(active=None), RAM, 2, "could not say"),
    (row(problem="bad json"), RAM, 2, "unreadable"),
    (row(last_realtime=T + 31 * MIN), RAM, 2, "clock moved back"),
    (row(), jc.Box(True, jc.RAM, None), 2, "not readable"),
])
def test_a_copy_is_judged_against_the_boxs_own_clock(r, b, rc, want):
    got, lines = jc.judge({"a": b, "c": DISK}, {"a": r}, {})
    assert got == rc and want in lines[-1]


def test_a_silent_box_is_named_not_judged_and_no_answers_is_not_ok():
    rc, lines = jc.judge({"a": RAM, "b": DOWN}, {"a": row()}, {})
    assert rc == 0 and "1 did not answer" in lines[-1] and any("b" in x for x in lines[:-1])
    assert jc.judge({"a": DOWN, "b": DOWN}, {"a": row()}, {})[0] == 2
    assert jc.judge({}, {}, {})[0] == 2


def test_unknown_storage_is_never_a_pass():
    rc, lines = jc.judge({"a": jc.Box(True), "c": DISK}, {}, {})
    assert rc == 2 and "a: could not tell" in lines[-1]


def test_a_finding_is_not_hidden_by_a_blind_box():
    rc, lines = jc.judge({"a": RAM, "b": jc.Box(True)}, {}, {})
    assert rc == 1 and "a:" in lines[-1] and "b:" in lines[-1]


# ── check(): order, recheck, refusals ───────────────────────────────────

@pytest.fixture
def world(monkeypatch, tmp_path):
    log = []
    w = {"log": log, "center": [{"a": row()}], "boxes": {"a": RAM}, "hosts": ["a"],
         "home": str(tmp_path)}

    def center(at):
        log.append("center")
        c = w["center"][0] if len(w["center"]) == 1 else w["center"].pop(0)
        return (c, "") if c is not None else (None, "ssh said no")

    def box(name):
        log.append(name)
        return w["boxes"][name]
    monkeypatch.setattr(jc.view, "where", lambda home: ("hub", None))
    monkeypatch.setattr(jc, "ask_center", center)
    monkeypatch.setattr(jc, "ask_box", box)
    monkeypatch.setattr(jc, "resolve_fleet_hosts", lambda repo: w["hosts"])
    w["slept"] = []
    w["go"] = lambda: jc.check(w["home"], sleep=w["slept"].append)
    return w


def test_the_center_is_asked_after_the_boxes(world):
    assert world["go"]()[0] == 0
    assert world["log"][-1] == "center" and world["slept"] == []


def test_a_copy_that_catches_up_on_the_second_look_is_ok(world):
    late = {"a": row(last_realtime=T - 60 * MIN)}
    world["center"] = [late, late, {"a": row()}]
    assert world["go"]()[0] == 0 and world["slept"] == [jc.RECHECK_S]


def test_a_copy_still_behind_is_reported(world):
    world["center"] = [{"a": row(last_realtime=T - 180 * MIN)}]
    rc, lines = world["go"]()
    assert rc == 1 and "3 h behind" in lines[-1]


def test_a_pulled_box_missing_from_the_fleet_list_is_still_checked(world):
    world["hosts"], world["boxes"]["b"] = ["b"], RAM
    rc, lines = world["go"]()
    assert rc == 1 and "b:" in lines[-1] and "a" in world["log"]


@pytest.mark.parametrize("center", [[None], [{"a": row()}, None]])
def test_a_silent_center_is_unknown(world, center):
    world["center"] = center
    rc, lines = world["go"]()
    assert rc == 2 and "UNKNOWN" in lines[-1]


def test_an_unreadable_fleet_list_is_unknown(world, monkeypatch):
    from utils.fleet_hosts import FleetHostsUnreadable
    monkeypatch.setattr(jc, "resolve_fleet_hosts",
                        lambda repo: (_ for _ in ()).throw(FleetHostsUnreadable("/x", "denied")))
    assert world["go"]()[0] == 2


def test_a_dormant_box_is_skipped_and_named(world, monkeypatch):
    world["hosts"] = ["a", "b"]
    off = type("P", (), {"state": "dormant"})()
    monkeypatch.setattr(jc.fleet_posture, "silenced_peer", lambda n, p: off if n == "b" else None)
    rc, lines = world["go"]()
    assert rc == 0 and "b" not in world["log"]
    assert "skipped b: declared dormant" in lines


@pytest.mark.parametrize("where,rc", [((None, None), 0), ((None, "record unreadable"), 2)])
def test_no_pull_set_up_is_inert_and_a_bad_record_is_not(monkeypatch, tmp_path, where, rc):
    monkeypatch.setattr(jc.view, "where", lambda home: where)
    assert jc.check(str(tmp_path))[0] == rc


def test_ssh_failure_is_silence_not_an_answer(monkeypatch):
    calls = []
    monkeypatch.setattr(jc, "_run", lambda argv, t=0: calls.append(argv) or (255, "", "no route"))
    assert jc.ask_box("a") == DOWN and len(calls) == 2


@pytest.mark.parametrize("ans", [(0, "not json", ""), (0, "{}", ""), (2, "", "usage"), (None, "", "t")])
def test_a_center_that_answers_badly_is_unknown(monkeypatch, ans):
    monkeypatch.setattr(jc, "_run", lambda argv, t=0: ans)
    assert jc.ask_center("hub")[0] is None


def test_status_json_feeds_the_check(monkeypatch, tmp_path, capsys):
    """Reader and writer, together: the real `status --json` document."""
    spec = importlib.util.spec_from_file_location("jp_json", REPO / "scripts" / "journal_pull.py")
    jp = importlib.util.module_from_spec(spec)
    sys.modules["jp_json"] = jp
    spec.loader.exec_module(jp)
    c = tmp_path / ".config/meshforge/journal_pull/hosts"
    c.mkdir(parents=True)
    for box in ("a", "b", "never-started"):
        (c / f"{box}.conf").write_text("")
        (c / f"{box}.known_hosts").write_text("")
    d = tmp_path / ".local/share/meshforge/journal_pull"
    (d / "revoked").mkdir(parents=True)
    for box, text in (("a", json.dumps({"phase": "streaming", "last_realtime": T})), ("b", "{")):
        (d / box).mkdir(parents=True)
        (d / box / "state.json").write_text(text)
    monkeypatch.setattr(jp, "_unit_active", 
                        lambda box: {"a": "active", "b": None}.get(box, "not active"))
    monkeypatch.setattr(jp, "get_real_user_home", lambda: tmp_path)
    assert jp.main(["status", "--json"]) == 0
    out = capsys.readouterr().out
    monkeypatch.setattr(jc, "_run", lambda argv, t=0: (0, out, ""))
    got, _ = jc.ask_center("hub")
    assert got["a"]["active"] is True and got["a"]["last_realtime"] == T
    assert got["b"]["active"] is None and got["b"]["problem"]
    assert set(got) == {"a", "b", "never-started"}, "kept data after --revoke is not a pull"
    rc, lines = jc.judge({"never-started": RAM, "revoked": DISK},
                         {"never-started": got["never-started"]}, {})
    assert rc == 1 and "never-started: collection is stopped" in lines[-1]


def test_a_unit_is_readable_from_cron(monkeypatch):
    spec = importlib.util.spec_from_file_location("jp_env", REPO / "scripts" / "journal_pull.py")
    jp = importlib.util.module_from_spec(spec)
    sys.modules["jp_env"] = jp
    spec.loader.exec_module(jp)
    from utils import service_check
    seen = []
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(service_check, "is_user_unit_active",
                        lambda u: seen.append(os.environ.get("XDG_RUNTIME_DIR")) or True)
    try:
        assert jp._unit_active("a") == "active" and seen == [f"/run/user/{os.getuid()}"]
    finally:
        os.environ.pop("XDG_RUNTIME_DIR", None)


@pytest.mark.parametrize("bad", [{"last_realtime": "123"}, {"active": "yes"}, {"granted": None},
                                 {"last_realtime": True}])
def test_a_junk_row_is_unknown_not_a_crash(monkeypatch, bad):
    doc = json.dumps({"boxes": [dict(row(**bad), box="a")]})
    monkeypatch.setattr(jc, "_run", lambda argv, t=0: (0, doc, ""))
    assert jc.ask_center("hub")[0] is None


def test_a_failed_center_is_unknown_even_with_a_document(monkeypatch):
    doc = json.dumps({"boxes": [dict(row(), box="a")]})
    monkeypatch.setattr(jc, "_run", lambda argv, t=0: (1, doc, "boom"))
    assert jc.ask_center("hub") == (None, "boom")


def test_an_old_center_is_named_and_the_verdict_is_one_line(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(jc.view, "where", lambda home: ("hub", None))
    monkeypatch.setattr(jc, "get_real_user_home", lambda: tmp_path)
    for err, want in (("usage: x\nx: error: unrecognized arguments: --json", "older than"),
                      ("line one\nline two", "line one line two")):
        monkeypatch.setattr(jc, "_run", lambda argv, t=0, e=err: (2, "", e))
        assert jc.main([]) == 2
        out = capsys.readouterr().out.strip().splitlines()
        assert len(out) == 1 and out[0].startswith("UNKNOWN") and want in out[0]


def test_no_fleet_list_is_not_ok(world):
    world["hosts"] = []
    rc, lines = world["go"]()
    assert rc == 2 and "no fleet list" in lines[-1]


# ── the cron line ───────────────────────────────────────────────────────

@pytest.fixture
def cron(tmp_path):
    tab, fake = tmp_path / "tab", tmp_path / "crontab"
    fake.write_text('#!/bin/bash\nT="%s"\nif [ "$1" = -l ]; then\n'
                    '  [ -e "$T.deny" ] && { echo "permission denied" >&2; exit 1; }\n'
                    '  [ -e "$T" ] || { echo "no crontab for x" >&2; exit 1; }\n'
                    '  cat "$T"\nelse cat >"$T"; fi\n' % tab)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return tab, lambda apply=True: jc.ensure_cron(str(tmp_path), apply, str(fake))


def test_cron_added_once_and_the_rest_kept(cron):
    tab, go = cron
    tab.write_text("1 * * * * other")           # no trailing newline
    assert go(False)[1].startswith("would_add") and tab.read_text() == "1 * * * * other"
    assert go()[1].startswith("added")
    assert go()[1] == "present"
    lines = tab.read_text().splitlines()
    assert lines == ["1 * * * * other", jc.cron_line()]


def test_cron_into_an_empty_crontab(cron):
    tab, go = cron
    assert go()[1].startswith("added") and tab.read_text() == jc.cron_line() + "\n"


def test_cron_comment_is_a_decision_and_unreadable_is_an_error(cron):
    tab, go = cron
    tab.write_text("#" + jc.cron_line() + "\n")
    assert go()[1].startswith("opted_out")
    Path(str(tab) + ".deny").write_text("")
    rc, line = go()
    assert rc == 1 and "unreadable" in line


def test_cron_keeps_undecodable_bytes_and_a_private_backup(cron, tmp_path):
    tab, go = cron
    raw = b"# caf\xe9\n# TODO look at journal_pull_check some day\n"
    tab.write_bytes(raw)
    assert go()[1].startswith("added")
    assert tab.read_bytes() == raw + jc.cron_line().encode() + b"\n"
    (bak,) = (tmp_path / ".local/state/meshforge").glob("crontab.bak-*")
    assert bak.read_bytes() == raw and stat.S_IMODE(bak.stat().st_mode) == 0o600


def test_a_refused_crontab_is_an_error(cron, tmp_path):
    tab, go = cron
    fake = tmp_path / "crontab"
    fake.write_text(fake.read_text().replace('else cat >"$T"; fi', "else exit 1; fi"))
    rc, line = go()
    assert rc == 1 and "refused" in line


def test_root_is_refused(cron, monkeypatch):
    monkeypatch.setattr(jc.os, "geteuid", lambda: 0)
    assert cron[1]()[0] == 1 and not cron[0].exists()


@pytest.mark.parametrize("rc,want", [(0, "OK"), (1, "FAIL(1)"), (2, "FAIL(2)")])
def test_the_cron_line_run_for_real_leaves_a_verdict_and_the_screens_file(tmp_path, rc, want):
    """The line itself, run by sh as cron does, with a stand-in check."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/cron_verdict.sh").symlink_to(REPO / "scripts/cron_verdict.sh")
    chk = repo / "scripts/journal_pull_check.py"
    chk.write_text(f"#!/bin/sh\necho verdict-line\nexit {rc}\n")
    chk.chmod(0o755)
    (tmp_path / ".local/state/meshforge/cron_out").mkdir(parents=True)
    subprocess.run(["sh", "-c", jc.cron_line(str(repo)).split(None, 5)[5]], timeout=20,
                   env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]}, check=False)
    log = (tmp_path / "cron_verdicts.log").read_text().split()
    assert log[1:3] == [jc.CRON_NAME, want]
    assert "verdict-line" in view.last_check(str(tmp_path))


def test_update_sh_schedules_the_check_only_with_a_center_record(tmp_path):
    text = (REPO / "scripts/update.sh").read_text()
    block = text[text.index("# The hourly log-copy check"):]
    block = block[:block.index("\nfi\n") + 4]
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/journal_pull_check.py").write_text("print('added: x')\n")
    sh = tmp_path / "t.sh"
    sh.write_text('set -e\nREAL_USER="$(id -un)"\nINSTALL_DIR="%s"\nGREEN= YELLOW= NC=\n'
                  'getent() { echo "u:x:1:1::%s:/bin/sh"; }\n%s\necho reached-end\n'
                  % (tmp_path, tmp_path, block))
    go = lambda: subprocess.run(["bash", str(sh)], capture_output=True, text=True, timeout=20).stdout
    assert go().split() == ["reached-end"]
    (tmp_path / ".config/meshforge/journal_pull").mkdir(parents=True)
    (tmp_path / ".config/meshforge/journal_pull/center").write_text("hub\n")
    assert "log-copy check: added" in go() and "reached-end" in go()
    (tmp_path / "scripts/journal_pull_check.py").write_text("raise SystemExit('error: no')\n")
    assert "⚠ log-copy check: error: no" in go() and "reached-end" in go()


def test_the_watchdog_reads_this_cron_as_hourly_and_wired():
    from utils.fleet_snapshot import _verdict_names_in_command
    from utils.watchdog_probes_cron import CRON_VERDICT_CONFIRM_MAX_CADENCE_S, _cron_max_interval
    line = jc.cron_line()
    assert _cron_max_interval(" ".join(line.split()[:5])) <= CRON_VERDICT_CONFIRM_MAX_CADENCE_S
    assert jc.CRON_NAME in _verdict_names_in_command(line.split(None, 5)[5])


# ── the TUI line ────────────────────────────────────────────────────────

def _out(tmp_path, text, age):
    p = tmp_path / ".local/state/meshforge/cron_out/journal_pull_check.out"
    p.parent.mkdir(parents=True)
    p.write_text(text)
    os.utime(p, (1000, 1000))
    return view.last_check(str(tmp_path), now=lambda: 1000 + age)


@pytest.mark.parametrize("text,age,want,never", [
    ("detail\nOK: 7 copied\n", 600, r"10 min ago:\n  OK: 7 copied", "STALE"),
    ("OK: 7 copied\n", 4 * 3600, r"STALE.*240 min ago", None),
    ("OK: 7 copied\n", -3600, r"STALE.*future", None),
    ("", 60, r"UNKNOWN - no result", "OK"),
])
def test_the_screen_shows_the_last_result_with_its_age(tmp_path, text, age, want, never):
    got = _out(tmp_path, text, age)
    assert re.search(want, got, re.S)
    assert never is None or never not in got


def test_the_screen_says_when_the_check_never_ran(tmp_path):
    assert "runs on the manager" in view.last_check(str(tmp_path))
    (tmp_path / ".config/meshforge/journal_pull").mkdir(parents=True)
    (tmp_path / ".config/meshforge/journal_pull/center").write_text("hub\n")
    ans = subprocess.CompletedProcess([], 0, b"a: active", b"")
    text = view.status_text(str(tmp_path), run=lambda *a, **k: ans, euid=1000)
    assert "a: active" in text and "has not run" in text
