"""journal_retention — how many hours does this box's RAM journal hold?

Journald slice B-2 (2026-12-10). Measured in MONOTONIC time only: the
oldest retained entry of the running boot vs the box's monotonic now. No
wall-clock enters the answer (honest_failure_modes #6).

Fleet reading 2026-12-10 ~22:30 HST (read-only, three volatile boxes, none
rotated yet): oldest runtime entry at monotonic 8.06 s (moc, up 14.8 h),
7.41 s (moc2, up 14.0 h), 3.41 s (moc4 systemd 252, up 15.1 h).
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from utils import journal_retention as jr  # noqa: E402

H = 3600.0
JSTART = "f77379a8490b408bbe5f6940505a777b"   # "Journal started"


class TestJudge:
    def test_unrotated_ram_journal_is_a_lower_bound_of_the_boot_age(self):
        # moc 2026-12-10: oldest entry 8.06 s into a 14.8 h boot.
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=8.06,
                               now_mono_s=14.8 * H)
        assert r.state == "not_rotated"
        assert r.hours == pytest.approx(14.8, abs=0.01)
        assert "≥14.8 h" in r.text and "since boot" in r.text

    def test_rotated_ram_journal_holds_now_minus_oldest(self):
        # oldest entry 20 h into a 30 h boot: journald dropped the first 20 h.
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=20 * H,
                               now_mono_s=30 * H, era_why="ok")
        assert r.state == "rotating"
        assert r.hours == pytest.approx(10.0)
        assert "holds 10.0 h" in r.text and "≥" not in r.text

    def test_threshold_edges(self):
        at = jr.judge_retention(runtime_files=True,
                                oldest_mono_s=jr.ROTATED_AFTER_S,
                                now_mono_s=10 * H)
        past = jr.judge_retention(runtime_files=True,
                                  oldest_mono_s=jr.ROTATED_AFTER_S + 1,
                                  now_mono_s=10 * H, era_why="ok")
        assert at.state == "not_rotated"
        assert past.state == "rotating"

    def test_no_runtime_files_means_the_sd_journal(self):
        r = jr.judge_retention(runtime_files=False, oldest_mono_s=None,
                               now_mono_s=10 * H)
        assert r.state == "sd"
        assert r.hours is None
        assert "SD" in r.text

    @pytest.mark.parametrize("files,oldest,now,why", [
        (None, None, 10 * H, "runtime journal unreadable"),
        (True, None, 10 * H, "oldest entry unreadable"),
        (True, 5.0, None, "monotonic now unreadable"),
        (True, float("nan"), 10 * H, "oldest entry unreadable"),
        (True, -1.0, 10 * H, "oldest entry unreadable"),
        (True, True, 10 * H, "oldest entry unreadable"),
        (True, 11 * H, 10 * H, "oldest entry after now"),
    ])
    def test_unobservable_is_unknown_never_a_reading(self, files, oldest,
                                                     now, why):
        r = jr.judge_retention(runtime_files=files, oldest_mono_s=oldest,
                               now_mono_s=now)
        assert r.state == "unknown"
        assert r.hours is None
        assert why in r.text


# ------------------------------------------------------------- the reader
MOC_LINE = ('{"__CURSOR":"s=1","__REALTIME_TIMESTAMP":"1765400000000000",'
            '"__MONOTONIC_TIMESTAMP":"8057816","_BOOT_ID":"c87c"}')


def _run_dir(tmp_path, files=("system@x-1-2.journal",)):
    d = tmp_path / "run" / "2c97abc185654b1982cc2f000f93118c"
    d.mkdir(parents=True)
    for f in files:
        (d / f).write_bytes(b"")
    return str(tmp_path / "run")


# Real journalctl for a MESSAGE_ID match with no hit: rc 0, 0 bytes —
# MEASURED 2026-12-10 on systemd 257 (manager box) and 252 (moc4).
NO_MATCH = "exit 0\n"


# The two EXACT command lines the reader may run (after
# ``--directory <run_dir>``), written out here as literals — an independent
# source, not derived from the module. Fable r5 I-1b: membership checks let
# an added filter (PRIORITY=3, --since, -n 0, --reverse) through, and real
# journalctl answers a narrowed era query with rc 0 / 0 bytes = "no start
# record" = a false "rotating".
OLDEST_TAIL = ("-b 0 -o json --output-fields=__MONOTONIC_TIMESTAMP "
               "--no-pager -q")
ERA_TAIL = OLDEST_TAIL + f" MESSAGE_ID={JSTART}"


def _fake_journalctl(tmp_path, body, era_body=NO_MATCH):
    """THE journalctl stand-in (Fable r3 seam, r4 + r5 narrowed). It answers
    ONLY ``--directory <dir> OLDEST_TAIL`` (runs ``body``) and
    ``--directory <dir> ERA_TAIL`` (runs ``era_body``, then exits — no fall
    through). ANY other command line exits 97 with no output. Every call is
    appended to calls.txt; the oldest-entry call's argv goes to argv.txt."""
    p = tmp_path / "journalctl"
    p.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path}/calls.txt"\n'
        '[ "$1" = "--directory" ] && [ -n "$2" ] || exit 97\n'
        'dir="$2"\n'
        f'printf "%s\\n" "$@" > "{tmp_path}/argv.next"\n'
        "shift 2\n"
        'case "$*" in\n'
        f'"{ERA_TAIL}")\n{{\n' + era_body + "\n}\nexit $?;;\n"
        f'"{OLDEST_TAIL}") '
        f'mv "{tmp_path}/argv.next" "{tmp_path}/argv.txt";;\n'
        "*) exit 97;;\n"
        "esac\n" + body)
    p.chmod(0o755)
    return str(p)


def _mono_line(us):
    return f"echo '{{\"__MONOTONIC_TIMESTAMP\":\"{us}\"}}'\n"


class TestReader:
    def test_reads_the_oldest_entry_of_the_running_boot(self, tmp_path):
        jctl = _fake_journalctl(
            tmp_path, f"echo '{MOC_LINE}'\necho '{MOC_LINE}'\n")
        rd = _run_dir(tmp_path)
        r = jr.read_retention(run_dir=rd, journalctl_path=jctl,
                              now_mono_s=14.8 * H)
        assert r.state == "not_rotated"
        assert r.hours == pytest.approx(14.8, abs=0.01)
        argv = (tmp_path / "argv.txt").read_text().split("\n")
        assert "--directory" in argv and argv[argv.index("--directory") + 1] == rd
        assert argv[argv.index("-b") + 1] == "0"
        assert argv[argv.index("-o") + 1] == "json"            # r3 Q4
        assert "-r" not in argv and "--reverse" not in argv    # r3 Q5

    def test_rotated_reading(self, tmp_path):
        jctl = _era_journalctl(tmp_path, int(20 * H * 1e6), None)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=30 * H)
        assert r.state == "rotating" and r.hours == pytest.approx(10.0)

    def test_stops_reading_after_the_first_line(self, tmp_path):
        # A big journal streams for a long time; only line 1 is wanted.
        jctl = _fake_journalctl(
            tmp_path, f"echo '{MOC_LINE}'\nexec sleep 30\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H,
                              timeout_s=5)
        assert r.state == "not_rotated"

    def test_no_run_dir_is_the_sd_journal_without_asking_journalctl(
            self, tmp_path):
        jctl = _fake_journalctl(tmp_path, "exit 0\n")
        r = jr.read_retention(run_dir=str(tmp_path / "absent"),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "sd"
        assert not (tmp_path / "argv.txt").exists()

    def test_empty_run_dir_is_the_sd_journal(self, tmp_path):
        # The manager box 2026-12-10: Storage=persistent, /run/log/journal
        # exists and is empty.
        (tmp_path / "run").mkdir()
        jctl = _fake_journalctl(tmp_path, "exit 0\n")
        r = jr.read_retention(run_dir=str(tmp_path / "run"),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "sd"

    @pytest.mark.parametrize("body,why", [
        ("exit 1\n", "rc=1"),
        ("exit 0\n", "no entries"),
        ("echo 'not json'\n", "unparseable"),
        ("echo '{\"__MONOTONIC_TIMESTAMP\":\"-5\"}'\n", "unparseable"),
        ("exec sleep 30\n", "timeout"),
    ])
    def test_a_failed_read_is_unknown_and_says_why(self, tmp_path, body, why):
        jctl = _fake_journalctl(tmp_path, body)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H,
                              timeout_s=1)
        assert r.state == "unknown" and r.hours is None
        assert why in r.text

    def test_journalctl_missing_is_unknown(self, tmp_path):
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=str(tmp_path / "nope"),
                              now_mono_s=10 * H)
        assert r.state == "unknown" and "not runnable" in r.text

    def test_unlistable_run_dir_is_unknown(self, tmp_path, monkeypatch):
        rd = _run_dir(tmp_path)

        def denied(path):
            raise PermissionError(path)
        monkeypatch.setattr(jr.os, "scandir", denied)
        r = jr.read_retention(run_dir=rd, journalctl_path="journalctl",
                              now_mono_s=10 * H)
        assert r.state == "unknown" and "unreadable" in r.text


# ------------------------------------------------------------- the CLI
class TestCli:
    @pytest.mark.parametrize("state,rc", [
        ("not_rotated", 0), ("rotating", 0), ("sd", 0), ("unknown", 2)])
    def test_prints_the_reading_and_unknown_is_never_exit_0(
            self, monkeypatch, capsys, state, rc):
        monkeypatch.setattr(jr, "read_retention",
                            lambda **k: jr.Retention(state, None, "TXT"))
        assert jr.main([]) == rc
        out = capsys.readouterr().out
        assert "Journal:" in out and "TXT" in out


# ------------------------------------------------------------- the TUI line
def test_update_readiness_shows_the_journal_line(monkeypatch):
    import test_platform_posture_updates as tpu
    monkeypatch.setattr(jr, "read_retention", lambda **k: jr.Retention(
        "rotating", 10.0, "RAM, rotating: holds 10.0 h now (measured)"))
    text = tpu._render(monkeypatch, stamp_present=True, upd_h=1)
    assert "Journal:  RAM, rotating: holds 10.0 h now (measured)" in text


def test_update_readiness_unknown_journal_says_unknown(monkeypatch):
    import test_platform_posture_updates as tpu
    monkeypatch.setattr(jr, "read_retention", lambda **k: jr.Retention(
        "unknown", None, "UNKNOWN — runtime journal unreadable (x)"))
    text = tpu._render(monkeypatch, stamp_present=True, upd_h=1)
    assert "Journal:  UNKNOWN — runtime journal unreadable (x)" in text


# ------------------------------------------- review r1 fold (code-review medium)


class TestJournaldStartedMidBoot:
    """r1 #1: a RAM journal switched on mid-boot (the 96 drop-in + a journald
    restart — the planned roll itself) starts hours into the boot with
    NOTHING dropped. Measured 12-10: the head of a journald era is its
    "Journal started" record, 0.05 s after the oldest entry (moc 8.058 /
    8.111 s; moc4 3.41 / 3.46 s)."""

    def test_era_head_retained_is_a_lower_bound_not_a_rotation(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H,
                               era_start_mono_s=18 * H + 0.05, era_why="ok")
        assert r.state == "not_rotated"
        assert r.hours == pytest.approx(2.0)
        assert "≥2.0 h" in r.text
        assert "since journald started 18.0 h into the boot" in r.text

    def test_no_journald_start_retained_is_a_rotation(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H, era_start_mono_s=None,
                               era_why="ok")
        assert r.state == "rotating" and r.hours == pytest.approx(2.0)

    def test_a_later_journald_restart_does_not_hide_a_rotation(self):
        # a systemd upgrade restarted journald at 19 h; the head before it
        # was already dropped
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H,
                               era_start_mono_s=19 * H, era_why="ok")
        assert r.state == "rotating"

    def test_start_record_unreadable_is_unknown(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H, era_start_mono_s=None,
                               era_why="journalctl timeout (3 s)")
        assert r.state == "unknown" and r.hours is None
        assert "cannot tell" in r.text and "timeout" in r.text

    def test_start_record_before_the_oldest_entry_is_unknown(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H,
                               era_start_mono_s=17 * H, era_why="ok")
        assert r.state == "unknown"


def _era_journalctl(tmp_path, oldest_us, start_us):
    """oldest entry query → ``oldest_us``; the MESSAGE_ID query → ``start_us``
    (None = no match: rc 0, no output). Each call appended to calls.txt."""
    return _fake_journalctl(
        tmp_path, _mono_line(oldest_us),
        era_body=NO_MATCH if start_us is None else _mono_line(start_us))


class TestReaderEra:
    def test_mid_boot_switch_reads_as_a_lower_bound(self, tmp_path):
        jctl = _era_journalctl(tmp_path, int(18 * H * 1e6),
                               int((18 * H + 0.05) * 1e6))
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H)
        assert r.state == "not_rotated" and "since journald started" in r.text

    def test_no_start_record_reads_as_rotating(self, tmp_path):
        jctl = _era_journalctl(tmp_path, int(18 * H * 1e6), None)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H)
        assert r.state == "rotating"

    def test_the_common_case_asks_journalctl_once(self, tmp_path):
        jctl = _era_journalctl(tmp_path, 8057816, None)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "not_rotated"
        calls = (tmp_path / "calls.txt").read_text().splitlines()
        assert len(calls) == 1 and "MESSAGE_ID" not in calls[0]


class TestR1Nits:
    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_unreadable_journal_files_name_the_permission(self, tmp_path):
        rd = _run_dir(tmp_path)
        for root, _, files in os.walk(rd):
            for f in files:
                os.chmod(os.path.join(root, f), 0)
        r = jr.read_retention(run_dir=rd, journalctl_path="journalctl",
                              now_mono_s=10 * H)
        assert r.state == "unknown" and "not readable as this user" in r.text

    def test_huge_monotonic_value_is_unparseable_not_a_crash(self, tmp_path):
        jctl = _fake_journalctl(
            tmp_path, "echo '{\"__MONOTONIC_TIMESTAMP\":\"" + "9" * 400 + "\"}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "unknown" and "unparseable" in r.text

    def test_tui_read_is_short(self, monkeypatch):
        import test_platform_posture_updates as tpu
        seen = {}

        def fake(**k):
            seen.update(k)
            return jr.Retention("sd", None, "x")
        monkeypatch.setattr(jr, "read_retention", fake)
        tpu._render(monkeypatch, stamp_present=True, upd_h=1)
        assert 0 < seen.get("timeout_s", 99) <= 3

    def test_the_suite_never_reads_this_boxs_journal(self):
        # r1 #2: conftest pins the default run dir off this box (a check
        # that holds on an SD box too, where the live read also says "sd")
        assert jr.RUN_DIR != "/run/log/journal"
        r = jr.read_retention(now_mono_s=10 * H)
        assert r.state == "sd"


# --------------------------------------------- Fable r2 fold (by running)
class TestFableR2EraFailures:
    """r2 #1 (IMPORTANT): an era read that FAILED must never read as "no
    start record retained" — that is the only path to a false "rotating"
    (mutants R4/R5/R6/T8 survived r1's tests)."""

    @pytest.mark.parametrize("start_branch,why", [
        ("exec sleep 30\n", "timeout"),
        ("exit 1\n", "rc=1"),
        ("echo junk\n", "unparseable"),
        ("echo\nexit 0\n", "unparseable"),
    ])
    def test_failed_era_read_is_unknown(self, tmp_path, start_branch, why):
        jctl = _fake_journalctl(tmp_path, _mono_line(int(18 * H * 1e6)),
                                era_body=start_branch)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H,
                              timeout_s=1)
        assert r.state == "unknown" and r.hours is None
        assert "cannot tell" in r.text and why in r.text

    def test_budget_spent_by_the_first_read_is_unknown(self, tmp_path,
                                                       monkeypatch):
        jctl = _era_journalctl(tmp_path, int(18 * H * 1e6), None)
        real = jr._first_line
        clock = {"t": 0.0}
        monkeypatch.setattr(jr.time, "monotonic", lambda: clock["t"])

        def slow_first(argv, timeout_s):
            out = real(argv, 5)
            clock["t"] += 99.0          # the first read ate the budget
            return out
        monkeypatch.setattr(jr, "_first_line", slow_first)
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H,
                              timeout_s=3)
        assert r.state == "unknown" and "timeout" in r.text

    def test_judge_default_era_is_not_ok(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=18 * H,
                               now_mono_s=20 * H)
        assert r.state == "unknown"


class TestFableR2Pins:
    def test_threshold_literals(self):
        # r2 #2: pin the VALUE, not the symbol (T1/T2 survived)
        def j(oldest, **k):
            return jr.judge_retention(runtime_files=True, oldest_mono_s=oldest,
                                      now_mono_s=10 * H, era_why="ok", **k)
        assert j(299.0).state == "not_rotated"
        assert j(301.0).state == "rotating"
        assert j(2 * H, era_start_mono_s=2 * H + 299).state == "not_rotated"
        assert j(2 * H, era_start_mono_s=2 * H + 301).state == "rotating"
        assert j(2 * H, era_start_mono_s=2 * H).state == "not_rotated"

    def test_default_run_dir_follows_RUN_DIR_at_call_time(self, tmp_path,
                                                          monkeypatch):
        # r2 #3: a hardcoded /run/log/journal would read the host (R10)
        rd = _run_dir(tmp_path)
        monkeypatch.setattr(jr, "RUN_DIR", rd)
        jctl = _fake_journalctl(tmp_path, f"echo '{MOC_LINE}'\n")
        r = jr.read_retention(journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "not_rotated"
        argv = (tmp_path / "argv.txt").read_text().split("\n")
        assert argv[argv.index("--directory") + 1] == rd

    def test_now_is_the_monotonic_clock_not_wall_clock(self, tmp_path,
                                                       monkeypatch):
        # R11: wall clock must never enter the reading
        monkeypatch.setattr(jr.time, "time", lambda: 1.8e9)
        real_mono = jr.time.monotonic
        monkeypatch.setattr(jr.time, "monotonic",
                            lambda: real_mono() + 0 * 0 + _MONO_SHIFT)
        jctl = _fake_journalctl(tmp_path, f"echo '{MOC_LINE}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path), journalctl_path=jctl)
        assert r.hours == pytest.approx((real_mono() + _MONO_SHIFT) / 3600.0,
                                        abs=0.01)

    def test_first_line_is_the_first_entry_not_the_last_of_the_chunk(
            self, tmp_path):
        # L10: both lines arrive in one chunk
        later = MOC_LINE.replace("8057816", str(int(20 * H * 1e6)))
        jctl = _fake_journalctl(tmp_path, f"printf '%s\\n%s\\n' '{MOC_LINE}' '{later}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=30 * H)
        # r3 #2: the era query answers NO_MATCH, so the 20 h line read as
        # the oldest would turn this into "rotating"
        assert r.state == "not_rotated" and "since boot" in r.text

    def test_a_streaming_journalctl_is_killed_after_line_one(self, tmp_path):
        # L2: without the kill, the finally's wait burns its full 2 s
        import time as _t
        jctl = _fake_journalctl(tmp_path, f"echo '{MOC_LINE}'\nexec sleep 30\n")
        t0 = _t.monotonic()
        jr.read_retention(run_dir=_run_dir(tmp_path), journalctl_path=jctl,
                          now_mono_s=10 * H, timeout_s=5)
        assert _t.monotonic() - t0 < 1.5

    @pytest.mark.parametrize("value", ["true", "[1]", "1.5", '"1e3"'])
    def test_parser_takes_only_an_integer_string(self, tmp_path, value):
        # r2 #5: JSON true read as 1 µs
        jctl = _fake_journalctl(
            tmp_path, "echo '{\"__MONOTONIC_TIMESTAMP\":" + value + "}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "unknown" and "unparseable" in r.text

    def test_deeply_nested_json_is_unparseable_not_a_crash(self, tmp_path):
        # r2 #4: RecursionError escaped
        # r3 #1: the shell tr never made '[' — write the bytes from Python
        # and prove the payload really recurses before using it
        import json as _json
        nested = tmp_path / "nested.json"
        nested.write_text("[" * 200000 + "\n")
        with pytest.raises(RecursionError):
            _json.loads(nested.read_text())
        jctl = _fake_journalctl(tmp_path, f"cat '{nested}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "unknown" and "unparseable" in r.text

    @pytest.mark.parametrize("files", [0, 1, "yes"])
    def test_judge_runtime_files_is_a_strict_tri_state(self, files):
        r = jr.judge_retention(runtime_files=files, oldest_mono_s=5.0,
                               now_mono_s=10 * H)
        assert r.state == "unknown"

    def test_judge_huge_int_is_unknown_not_a_crash(self):
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=10 ** 400,
                               now_mono_s=10 * H)
        assert r.state == "unknown"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_one_unreadable_journal_file_is_unknown(self, tmp_path):
        # r2 #7: a hidden head archive must not leave a later file to be
        # read as the "oldest" entry
        rd = _run_dir(tmp_path, files=("system@a-1-2.journal",
                                       "system@a-9-9.journal"))
        for root, _, files in os.walk(rd):
            for f in files:
                if "-1-" in f:
                    os.chmod(os.path.join(root, f), 0)
        r = jr.read_retention(run_dir=rd, journalctl_path="journalctl",
                              now_mono_s=10 * H)
        assert r.state == "unknown" and "not readable" in r.text

    def test_tui_line_survives_a_reader_that_raises(self, monkeypatch):
        import test_platform_posture_updates as tpu

        def boom(**k):
            raise RuntimeError("x")
        monkeypatch.setattr(jr, "read_retention", boom)
        text = tpu._render(monkeypatch, stamp_present=True, upd_h=1)
        assert "Journal:  UNKNOWN" in text


_MONO_SHIFT = 7 * H


# ----------------------------------------------- Fable r3 fold (the seam)
class TestTheFakeItself:
    """r3: twice, a test's fake could not express the mutant it named. The
    fake is now ONE helper; these pin its contract against the measured
    real journalctl, so a test built on it can fail."""

    def _run(self, jctl, *args):
        import subprocess
        p = subprocess.run([jctl, *args], capture_output=True, timeout=10)
        return p.returncode, p.stdout

    def _q(self, tail, extra=()):
        return ["--directory", "/d", *tail.split(), *extra]

    def test_era_query_defaults_to_the_measured_no_match(self, tmp_path):
        jctl = _fake_journalctl(tmp_path, _mono_line(5))
        assert self._run(jctl, *self._q(ERA_TAIL)) == (0, b"")

    def test_the_two_queries_answer_distinctly(self, tmp_path):
        jctl = _fake_journalctl(tmp_path, _mono_line(5),
                                era_body=_mono_line(7))
        assert b'"5"' in self._run(jctl, *self._q(OLDEST_TAIL))[1]
        out = self._run(jctl, *self._q(ERA_TAIL))[1]
        assert b'"7"' in out and b'"5"' not in out

    def test_a_failing_era_body_never_falls_through(self, tmp_path):
        jctl = _fake_journalctl(tmp_path, _mono_line(5), era_body="echo junk")
        assert self._run(jctl, *self._q(ERA_TAIL)) == (0, b"junk\n")

    @pytest.mark.parametrize("extra", [
        ["PRIORITY=3"], ["--since=-1h"], ["-n", "0"], ["-n", "1"],
        ["--reverse"], ["-r"]])
    @pytest.mark.parametrize("tail", ["OLDEST", "ERA"])
    def test_any_other_command_line_is_refused(self, tmp_path, extra, tail):
        # r5 I-1b: an added filter must not be answered as either query
        jctl = _fake_journalctl(tmp_path, _mono_line(5),
                                era_body=_mono_line(7))
        t = OLDEST_TAIL if tail == "OLDEST" else ERA_TAIL
        assert self._run(jctl, *self._q(t, extra)) == (97, b"")
        assert self._run(jctl, *self._q(t)[2:]) == (97, b"")   # no --directory

    def test_dropped_arguments_are_refused(self, tmp_path):
        jctl = _fake_journalctl(tmp_path, _mono_line(5))
        for drop in ("-q", "--no-pager", "--output-fields=__MONOTONIC_TIMESTAMP"):
            args = [a for a in self._q(OLDEST_TAIL) if a != drop]
            assert self._run(jctl, *args) == (97, b""), drop


class TestFableR3Fold:
    def test_since_boot_hours_are_now_minus_oldest(self):
        # r3 #6 (T16): the journal reaches back to its oldest entry
        r = jr.judge_retention(runtime_files=True, oldest_mono_s=299.0,
                               now_mono_s=H)
        assert r.hours == pytest.approx((H - 299.0) / H)

    def test_a_subdir_vanishing_mid_walk_is_unknown_not_sd(self, tmp_path,
                                                            monkeypatch):
        # r3 #3: a degraded walk must not read as "no RAM journal"
        rd = _run_dir(tmp_path)
        real = jr.os.scandir

        def flaky(path):
            if path != rd:
                raise FileNotFoundError(path)
            return real(path)
        monkeypatch.setattr(jr.os, "scandir", flaky)
        r = jr.read_retention(run_dir=rd, journalctl_path="journalctl",
                              now_mono_s=10 * H)
        assert r.state == "unknown"

    @pytest.mark.parametrize("t", [float("nan"), float("inf"), 0, -1])
    def test_a_nonsense_timeout_is_unknown_not_a_raise(self, tmp_path, t):
        # r3 #9
        jctl = _fake_journalctl(tmp_path, _mono_line(8057816))
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H,
                              timeout_s=t)
        assert r.state == "unknown" and "timeout" in r.text

    def test_a_newline_less_flood_is_capped(self, tmp_path):
        # r3 #8: stop buffering at the cap, not at the deadline
        import time as _t
        jctl = _fake_journalctl(tmp_path, "exec cat /dev/zero\n")
        t0 = _t.monotonic()
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H,
                              timeout_s=5)
        assert r.state == "unknown" and "too long" in r.text
        assert _t.monotonic() - t0 < 3


# ----------------------------------------------- Fable r4 fold
class TestFableR4Fold:
    def test_the_start_id_is_systemds(self):
        # I-1: an INDEPENDENT source — systemd's sd-messages.h
        # SD_MESSAGE_JOURNAL_START, and the record measured live 12-10
        assert jr.JOURNAL_START_ID == "f77379a8490b408bbe5f6940505a777b"

    def test_fake_refuses_a_wrong_id(self, tmp_path):
        import subprocess
        jctl = _fake_journalctl(tmp_path, _mono_line(5),
                                era_body=_mono_line(7))
        p = subprocess.run([jctl, "--directory", "/d", *OLDEST_TAIL.split(),
                            "MESSAGE_ID=" + "0" * 32],
                           capture_output=True, timeout=10)
        assert p.returncode == 97 and p.stdout == b""

    def test_era_query_argv_is_pinned(self, tmp_path):
        rd = _run_dir(tmp_path)
        jctl = _era_journalctl(tmp_path, int(18 * H * 1e6), None)
        r = jr.read_retention(run_dir=rd, journalctl_path=jctl,
                              now_mono_s=20 * H)
        assert r.state == "rotating"
        era = [c for c in (tmp_path / "calls.txt").read_text().splitlines()
               if "MESSAGE_ID" in c]
        assert len(era) == 1
        a = era[0].split()
        assert f"MESSAGE_ID={JSTART}" in a
        assert a[a.index("-b") + 1] == "0"
        assert a[a.index("--directory") + 1] == rd
        assert a[a.index("-o") + 1] == "json" and "-r" not in a

    def test_era_stdout_closed_then_hang_is_unknown(self, tmp_path):
        # N-2 (r3 L9): EOF without an exit must not read as "no match"
        jctl = _fake_journalctl(tmp_path, _mono_line(int(18 * H * 1e6)),
                                era_body="exec 1>&-\nexec sleep 30")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H,
                              timeout_s=1)
        assert r.state == "unknown" and "timeout" in r.text

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists any dir")
    def test_unlistable_machine_id_dir_names_the_permission(self, tmp_path):
        # N-1: the real dir is root:systemd-journal 2750
        rd = _run_dir(tmp_path)
        sub = os.path.join(rd, os.listdir(rd)[0])
        os.chmod(sub, 0)
        try:
            r = jr.read_retention(run_dir=rd, journalctl_path="journalctl",
                                  now_mono_s=10 * H)
        finally:
            os.chmod(sub, 0o755)
        assert r.state == "unknown" and "not readable as this user" in r.text

    def test_bad_timeout_text_names_the_timeout(self, tmp_path):
        # N-5: not "runtime journal unreadable"; no 400-digit echo
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path="journalctl",
                              now_mono_s=10 * H, timeout_s=10 ** 400)
        assert r.state == "unknown"
        assert "runtime journal unreadable" not in r.text
        assert "timeout" in r.text and len(r.text) < 200


# ----------------------------------------------- Fable r5 fold
class TestFableR5Fold:
    def test_reader_argv_is_exactly_the_two_command_lines(self, tmp_path):
        # I-1b end to end: the reader's own calls, compared as whole lines
        rd = _run_dir(tmp_path)
        jctl = _era_journalctl(tmp_path, int(18 * H * 1e6), None)
        jr.read_retention(run_dir=rd, journalctl_path=jctl, now_mono_s=20 * H)
        calls = (tmp_path / "calls.txt").read_text().splitlines()
        assert calls == [f"--directory {rd} {OLDEST_TAIL}",
                         f"--directory {rd} {ERA_TAIL}"]

    @pytest.mark.parametrize("line", ["{}", "5", "null", '"x"', "[]"])
    def test_a_malformed_first_line_is_unknown(self, tmp_path, line):
        # nits P4/P5: TypeError / KeyError must not escape the CLI
        jctl = _fake_journalctl(tmp_path, f"echo '{line}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "unknown" and "unparseable" in r.text

    def test_the_era_query_gets_only_the_remaining_budget(self, tmp_path):
        # nit R7: one budget for both reads (TUI promise: 3 s)
        import time as _t
        jctl = _fake_journalctl(
            tmp_path, "sleep 1.2\n" + _mono_line(int(18 * H * 1e6)),
            era_body="exec sleep 30")
        t0 = _t.monotonic()
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=20 * H,
                              timeout_s=2)
        assert r.state == "unknown"
        assert _t.monotonic() - t0 < 2.8

    def test_a_newline_less_last_line_with_rc_0_is_read(self, tmp_path):
        # nit L7
        jctl = _fake_journalctl(
            tmp_path, "printf '%s' '{\"__MONOTONIC_TIMESTAMP\":\"8057816\"}'\n")
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path=jctl, now_mono_s=10 * H)
        assert r.state == "not_rotated"

    def test_an_hour_plus_timeout_is_refused(self, tmp_path):
        # nit N-V2: the upper bound
        r = jr.read_retention(run_dir=_run_dir(tmp_path),
                              journalctl_path="journalctl",
                              now_mono_s=10 * H, timeout_s=3601)
        assert r.state == "unknown" and "timeout" in r.text
