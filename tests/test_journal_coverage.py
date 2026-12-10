"""journal_coverage — the newest CONTIGUOUS run of a box's journal.

Live reproduction (2026-12-10, after the dbus reboots): moc2's journal held
boot -1 ending 12-09 11:59:17 and boot 0 starting 12-10 08:10:09 — a 20 h
hole (RAM-journal era lost) — yet ``journalctl --until -6h -n 1`` found the
pre-hole line 12-09 11:58:48, so ``_journal_covers_window`` said "covered"
and ``channel_feed_dark`` fired on a 55-minute-old journal. moc5: same
shape, 17.9 h hole. Fixtures below are those measured boundaries (µs).
"""
import json
import os
import subprocess
import time as time_mod
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from utils.journal_coverage import (  # noqa: E402
    MAX_BOOT_GAP_S,
    MAX_BOOT_OVERLAP_S,
    contiguous_run_start,
    journal_reaches_back,
    read_boots,
)

US = 1_000_000


def _boot(idx, first_s, last_s):
    return {"index": idx, "boot_id": f"b{idx}",
            "first_entry": int(first_s * US), "last_entry": int(last_s * US)}


# moc2 12-10, measured (HST epoch seconds)
MOC2_BOOT_M1_LAST = 1796853557.0      # 2026-12-09 11:59:17 HST
MOC2_BOOT_0_FIRST = 1796926209.0      # 2026-12-10 08:10:09 HST
MOC2_NOW = 1796929473.0               # 2026-12-10 09:04:33 HST


def _moc2():
    return [
        _boot(-2, 1795189777.0, 1796823347.0),
        _boot(-1, 1796823349.0, MOC2_BOOT_M1_LAST),
        _boot(0, MOC2_BOOT_0_FIRST, MOC2_NOW),
    ]


class TestContiguousRunStart:
    def test_moc2_hole_stops_the_run_at_the_current_boot(self):
        """THE live reproduction: a 20 h hole is not contiguous."""
        assert contiguous_run_start(_moc2()) == pytest.approx(MOC2_BOOT_0_FIRST)

    def test_moc2_reads_not_covered_for_the_6h_window(self):
        start = contiguous_run_start(_moc2())
        assert not (start <= MOC2_NOW - 6 * 3600)

    def test_manager_box_negative_overlap_is_contiguous(self):
        """Measured 12-10: boot 0 first entry 12 s BEFORE boot -1's last
        (RTC-less clock / shutdown flush ordering). A healthy reboot."""
        boots = [
            {"index": -2, "first_entry": 1794463681570815,
             "last_entry": 1796373247228156},
            {"index": -1, "first_entry": 1796373244092712,
             "last_entry": 1796929039542147},
            {"index": 0, "first_entry": 1796929027096190,
             "last_entry": 1796929561365443},
        ]
        assert contiguous_run_start(boots) == pytest.approx(1794463681.570815)

    def test_measured_reboot_gaps_are_contiguous(self):
        """Fleet 12-10 reboots took 49-263 s; the gap must bridge them."""
        boots = [_boot(-1, 1000.0, 100_000.0), _boot(0, 100_263.0, 120_000.0)]
        assert contiguous_run_start(boots) == 1000.0

    def test_gap_bound_is_exclusive_of_a_real_hole(self):
        boots = [_boot(-1, 1000.0, 100_000.0),
                 _boot(0, 100_000.0 + MAX_BOOT_GAP_S + 1, 200_000.0)]
        assert contiguous_run_start(boots) == 100_000.0 + MAX_BOOT_GAP_S + 1

    def test_large_clock_step_back_breaks_the_run(self):
        """honest_failure_modes #6: a big negative gap is a forged clock,
        not a contiguous journal — never bridge it."""
        boots = [_boot(-1, 1000.0, 100_000.0),
                 _boot(0, 100_000.0 - MAX_BOOT_OVERLAP_S - 1, 200_000.0)]
        assert contiguous_run_start(boots) == 100_000.0 - MAX_BOOT_OVERLAP_S - 1

    def test_run_walks_back_until_the_first_hole(self):
        boots = [_boot(-3, 10.0, 500.0),            # hole after this one
                 _boot(-2, 50_000.0, 60_000.0),
                 _boot(-1, 60_030.0, 70_000.0),
                 _boot(0, 70_040.0, 80_000.0)]
        assert contiguous_run_start(boots) == 50_000.0

    def test_unordered_input_is_sorted_by_index(self):
        boots = [_boot(0, 70_040.0, 80_000.0), _boot(-1, 60_030.0, 70_000.0)]
        assert contiguous_run_start(boots) == 60_030.0

    @pytest.mark.parametrize("bad", [
        [],
        None,
        [{"index": 0}],
        [{"index": 0, "first_entry": "x", "last_entry": 5}],
        [{"index": 0, "first_entry": 10 * US, "last_entry": 5 * US}],
        [{"index": 0, "first_entry": True, "last_entry": 5 * US}],
        [_boot(0, 1.0, 2.0), _boot(0, 1.0, 2.0)],
        "nope",
    ])
    def test_malformed_is_unknown_never_a_start(self, bad):
        assert contiguous_run_start(bad) is None

    def test_malformed_older_boot_stops_the_walk_not_the_answer(self):
        """A corrupt older entry can only shorten the run (conservative)."""
        boots = [{"index": -1, "first_entry": "?", "last_entry": "?"},
                 _boot(0, 5000.0, 9000.0)]
        assert contiguous_run_start(boots) == 5000.0


class _Proc:
    def __init__(self, rc, out):
        self.returncode, self.stdout = rc, out


class TestReadBoots:
    def test_parses_json(self, monkeypatch):
        data = [_boot(0, 1.0, 2.0)]
        monkeypatch.setattr(subprocess, "run",
                            lambda *a, **k: _Proc(0, json.dumps(data)))
        assert read_boots() == data

    @pytest.mark.parametrize("proc", [_Proc(1, "[]"), _Proc(0, "not json"),
                                      _Proc(0, "{}"), _Proc(0, "")])
    def test_failure_is_none(self, monkeypatch, proc):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: proc)
        assert read_boots() is None

    def test_timeout_is_none(self, monkeypatch):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired("journalctl", 10)
        monkeypatch.setattr(subprocess, "run", boom)
        assert read_boots() is None

    def test_passes_a_timeout(self, monkeypatch):
        seen = {}

        def fake(argv, **k):
            seen.update(k, argv=argv)
            return _Proc(0, "[]")
        monkeypatch.setattr(subprocess, "run", fake)
        read_boots()
        assert seen["timeout"] > 0 and "--list-boots" in seen["argv"]


class TestJournalReachesBack:
    def test_moc2_live_shape_is_false(self):
        assert journal_reaches_back(
            6 * 3600, now=MOC2_NOW, boots=_moc2()) is False

    def test_contiguous_long_run_is_true(self):
        boots = [_boot(-1, 1000.0, 50_000.0), _boot(0, 50_060.0, 99_000.0)]
        assert journal_reaches_back(6 * 3600, now=99_000.0, boots=boots) is True

    def test_unreadable_is_none(self):
        assert journal_reaches_back(3600, now=99_000.0, boots=None) is None
        assert journal_reaches_back(3600, now=99_000.0, boots=[]) is None

    def test_run_start_in_the_future_is_none(self):
        """Clock went backward since the run began — unknown, not covered."""
        boots = [_boot(0, 200_000.0, 300_000.0)]
        assert journal_reaches_back(60, now=100_000.0, boots=boots) is None


class TestChannelFeedDarkUsesContiguity:
    """The consumer of record: _journal_covers_window must say NOT covered
    on the moc2 shape even though a pre-hole unit line exists."""

    def test_pre_hole_unit_line_no_longer_reads_covered(self, monkeypatch):
        from utils import watchdog_probes_channel as ch

        def fake_run(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(_moc2()))
            # the old per-unit query: a pre-hole line exists
            return _Proc(0, f"{MOC2_BOOT_M1_LAST - 29:.6f} moc2 meshtasticd[1]: x\n")
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(ch.time, "time", lambda: MOC2_NOW)
        monkeypatch.setattr(ch.time, "clock_gettime",
                            lambda clk: MOC2_NOW - MOC2_BOOT_0_FIRST + 10)
        assert ch._journal_covers_window("meshtasticd.service", 6 * 3600) is False

    def test_contiguous_and_unit_line_reads_covered(self, monkeypatch):
        from utils import watchdog_probes_channel as ch
        boots = [_boot(-1, MOC2_NOW - 3 * 86400, MOC2_NOW - 86400),
                 _boot(0, MOC2_NOW - 86400 + 60, MOC2_NOW)]

        def fake_run(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(boots))
            return _Proc(0, f"{MOC2_NOW - 7 * 3600:.6f} moc2 meshtasticd[1]: x\n")
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(ch.time, "time", lambda: MOC2_NOW)
        # Pin the box's boot age to the fixture's boot 0 (never the real
        # machine's CLOCK_BOOTTIME — that is ambient state).
        monkeypatch.setattr(ch.time, "clock_gettime",
                            lambda clk: 86400.0 - 30)
        assert ch._journal_covers_window("meshtasticd.service", 6 * 3600) is True

    def test_boots_unreadable_is_none(self, monkeypatch):
        from utils import watchdog_probes_channel as ch

        def fake_run(argv, **k):
            if "--list-boots" in argv:
                return _Proc(1, "")
            return _Proc(0, f"{MOC2_NOW - 7 * 3600:.6f} h u[1]: x\n")
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(ch.time, "time", lambda: MOC2_NOW)
        monkeypatch.setattr(ch.time, "clock_gettime", lambda clk: 86400.0)
        assert ch._journal_covers_window("meshtasticd.service", 6 * 3600) is None


class TestReviewR1Fold:
    """code-review medium r1 (2026-12-10): 2 important + 4 nits."""

    def test_clock_step_inside_newest_boot_is_a_hole(self):
        """r1 #1: an RTC-less box off 20 h restores its SAVED clock, so boot
        0's first entry sits seconds after boot -1's last (gap ~0) and NTP
        then steps forward INSIDE boot 0. The box's own boot age (CLOCK_
        BOOTTIME) is the truth: boot 0 really began 1 h ago."""
        now = 1_000_000.0
        boots = [_boot(-1, now - 5 * 86400, now - 21 * 3600),
                 _boot(0, now - 21 * 3600 + 30, now)]   # saved-clock stamp
        assert journal_reaches_back(
            6 * 3600, now=now, boots=boots, boot_age_s=3600.0) is False

    def test_no_saved_clock_build_date_is_not_years_of_coverage(self):
        now = 1_000_000_000.0
        boots = [_boot(0, 1_600_000.0, now)]            # systemd build date
        assert journal_reaches_back(
            6 * 3600, now=now, boots=boots, boot_age_s=1800.0) is False

    def test_healthy_reboot_with_true_boot_age_still_bridges(self):
        now = 1_000_000.0
        boots = [_boot(-1, now - 5 * 86400, now - 3600 - 120),
                 _boot(0, now - 3600 + 20, now)]
        assert journal_reaches_back(
            6 * 3600, now=now, boots=boots, boot_age_s=3600.0) is True

    def test_run_start_never_moves_later(self):
        """r1 #6: an older boot whose span starts AFTER the current start is
        an impossible timeline — break, never chain it in."""
        boots = [_boot(-1, 1050.0, 1060.0), _boot(0, 1000.0, 9000.0)]
        assert contiguous_run_start(boots) == 1000.0

    @pytest.mark.parametrize("proc,reason", [
        (_Proc(1, ""), "rc=1"),
        (_Proc(0, "not json"), "unparseable"),
        (_Proc(0, "{}"), "not a list"),
    ])
    def test_unreadable_says_why(self, monkeypatch, proc, reason):
        """r1 #2/#3 (honest_failure_modes #9): the swallow carries a reason."""
        from utils.journal_coverage import journal_coverage
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: proc)
        verdict, why = journal_coverage(3600, now=99_000.0, boot_age_s=99.0)
        assert verdict is None and reason in why

    def test_timeout_says_timeout(self, monkeypatch):
        from utils.journal_coverage import journal_coverage

        def boom(*a, **k):
            raise subprocess.TimeoutExpired("journalctl", 10)
        monkeypatch.setattr(subprocess, "run", boom)
        verdict, why = journal_coverage(3600, now=99_000.0, boot_age_s=99.0)
        assert verdict is None and "timeout" in why

    def test_consumer_reason_names_the_leg(self, monkeypatch):
        """r1 #4: the disposition says WHICH leg was short."""
        from utils import watchdog_probes_channel as ch

        def fake_run(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(_moc2()))
            return _Proc(0, "")
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(ch.time, "time", lambda: MOC2_NOW)
        monkeypatch.setattr(ch.time, "clock_gettime",
                            lambda clk: MOC2_NOW - MOC2_BOOT_0_FIRST + 10)
        verdict, why = ch._journal_coverage("meshtasticd.service", 6 * 3600)
        assert verdict is False and "unbroken" in why
        assert "reboot" not in why.split("(")[0]

    def test_consumer_unit_leg_reason(self, monkeypatch):
        from utils import watchdog_probes_channel as ch
        boots = [_boot(0, MOC2_NOW - 3 * 86400, MOC2_NOW)]

        def fake_run(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(boots))
            return _Proc(0, "")                    # no unit line that old
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(ch.time, "time", lambda: MOC2_NOW)
        monkeypatch.setattr(ch.time, "clock_gettime",
                            lambda clk: 3 * 86400.0)
        verdict, why = ch._journal_coverage("meshtasticd.service", 6 * 3600)
        assert verdict is False and "meshtasticd.service" in why


# ---------------------------------------------------------------- Fable r2
def _fake_journal(boots, *, anchors=None, unit_line="", anchor_rc=0,
                  calls=None):
    """subprocess.run stand-in: --list-boots → ``boots``; ``-b <id>`` → that
    boot's last entry (realtime, monotonic) from ``anchors`` (µs); ``-u`` →
    ``unit_line``."""
    anchors = anchors or {}

    def run(argv, **k):
        if calls is not None:
            calls.append(list(argv))
        if "--list-boots" in argv:
            return _Proc(0, json.dumps(boots))
        if "-b" in argv:
            bid = argv[argv.index("-b") + 1]
            if anchor_rc or bid not in anchors:
                return _Proc(anchor_rc or 1, "")
            rt, mono = anchors[bid]
            return _Proc(0, json.dumps({"__REALTIME_TIMESTAMP": str(rt),
                                        "__MONOTONIC_TIMESTAMP": str(mono)}))
        return _Proc(0, unit_line)
    return run


def _live(monkeypatch, ch, now, boot_age):
    monkeypatch.setattr(ch.time, "time", lambda: now)
    monkeypatch.setattr(ch.time, "clock_gettime", lambda clk: boot_age)


class TestFableR2Fold:
    """Fable r2 by running (2026-12-10): I1 older-boot clock step, I2 the r1
    folds unpinned at the consumer, nits N1-N6."""

    T0 = 1_000_000.0

    def _stepped_older_boot(self):
        """attack A: boot -2 ends T0; box off 20 h; boot -1's first entry is
        the SAVED clock (T0+5); NTP steps +20 h inside boot -1; a healthy
        reboot 1 h ago. The window (6 h) truly holds ~2 h of journal."""
        t0 = self.T0
        now = t0 + 20 * 3600 + 3 * 3600
        boots = [
            {"index": -2, "boot_id": "a" * 32,
             "first_entry": int((t0 - 5 * 86400) * US),
             "last_entry": int(t0 * US)},
            {"index": -1, "boot_id": "b" * 32,
             "first_entry": int((t0 + 5) * US),                # saved clock
             "last_entry": int((now - 3600 - 60) * US)},
            {"index": 0, "boot_id": "c" * 32,
             "first_entry": int((now - 3600) * US),
             "last_entry": int(now * US)},
        ]
        # boot -1 truly began 2 h before its last entry (monotonic 2 h)
        last_m1 = now - 3600 - 60
        anchors = {"b" * 32: (int(last_m1 * US), int(7200 * US)),
                   "a" * 32: (int(t0 * US), int(5 * 86400 * US))}
        return now, boots, anchors

    def test_i1_older_boot_clock_step_is_a_hole(self, monkeypatch):
        from utils import watchdog_probes_channel as ch
        now, boots, anchors = self._stepped_older_boot()
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            boots, anchors=anchors, unit_line=f"{now - 7 * 3600} h u[1]: x\n"))
        _live(monkeypatch, ch, now, 3600.0)
        verdict, why = ch._journal_coverage("meshtasticd.service", 6 * 3600)
        assert verdict is False, why

    def test_i1_unanchorable_older_boot_is_never_chained(self, monkeypatch):
        """Can't read an older boot's monotonic anchor → the run stops at the
        last anchored boot (shorter, never covered by assumption)."""
        from utils import watchdog_probes_channel as ch
        now, boots, _ = self._stepped_older_boot()
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            boots, anchors={}, unit_line=f"{now - 7 * 3600} h u[1]: x\n"))
        _live(monkeypatch, ch, now, 3600.0)
        verdict, why = ch._journal_coverage("meshtasticd.service", 6 * 3600)
        assert verdict is False and "anchor" in why

    def test_i1_healthy_older_boots_anchor_and_cover(self, monkeypatch):
        from utils import watchdog_probes_channel as ch
        now = self.T0 + 86400
        boots = [
            {"index": -1, "boot_id": "b" * 32,
             "first_entry": int((now - 3 * 86400) * US),
             "last_entry": int((now - 3600 - 120) * US)},
            {"index": 0, "boot_id": "c" * 32,
             "first_entry": int((now - 3600 + 5) * US),
             "last_entry": int(now * US)},
        ]
        anchors = {"b" * 32: (int((now - 3600 - 120) * US),
                              int((3 * 86400 - 3600 - 120 + 8) * US))}
        calls = []
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            boots, anchors=anchors, calls=calls,
            unit_line=f"{now - 7 * 3600} h u[1]: x\n"))
        _live(monkeypatch, ch, now, 3600.0)
        verdict, why = ch._journal_coverage("meshtasticd.service", 6 * 3600)
        assert verdict is True, why
        assert sum("-b" in c for c in calls) == 1

    def test_no_anchor_query_when_newest_boot_covers(self, monkeypatch):
        """The common case costs ZERO per-boot queries (measured 0.2-0.9 s
        cold each on moc3)."""
        from utils import watchdog_probes_channel as ch
        now = self.T0 + 86400
        boots = [{"index": -1, "boot_id": "b" * 32, "first_entry": 1,
                  "last_entry": int((now - 2 * 86400) * US)},
                 {"index": 0, "boot_id": "c" * 32,
                  "first_entry": int((now - 86400) * US),
                  "last_entry": int(now * US)}]
        calls = []
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            boots, calls=calls, unit_line=f"{now - 7 * 3600} h u[1]: x\n"))
        _live(monkeypatch, ch, now, 86400.0 + 5)
        assert ch._journal_coverage("u", 6 * 3600)[0] is True
        assert not any("-b" in c for c in calls)

    def test_i2_saved_clock_newest_boot_at_consumer(self, monkeypatch):
        """r1 #1 pinned on the LIVE path (clock_gettime patched)."""
        from utils import watchdog_probes_channel as ch
        now = self.T0 + 86400
        boots = [{"index": -1, "boot_id": "b" * 32,
                  "first_entry": int((now - 5 * 86400) * US),
                  "last_entry": int((now - 21 * 3600) * US)},
                 {"index": 0, "boot_id": "c" * 32,
                  "first_entry": int((now - 21 * 3600 + 30) * US),
                  "last_entry": int(now * US)}]
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            boots, unit_line=f"{now - 22 * 3600} h u[1]: x\n"))
        _live(monkeypatch, ch, now, 3600.0)
        assert ch._journal_coverage("u", 6 * 3600)[0] is False

    def test_i2_probe_default_cov_fn_moc2_never_blind(self, monkeypatch):
        """C5/C8: the PROBE, default cov_fn, moc2 shape → indeterminate with
        the coverage reason in the disposition — never BLIND."""
        from utils import watchdog_probes_channel as ch
        from utils.watchdog_probe_core import (collect_dispositions,
                                               reset_dispositions)
        monkeypatch.setattr(subprocess, "run", _fake_journal(
            _moc2(), unit_line=f"{MOC2_BOOT_M1_LAST - 29} h u[1]: x\n"))
        _live(monkeypatch, ch, MOC2_NOW, MOC2_NOW - MOC2_BOOT_0_FIRST + 10)
        reset_dispositions()
        sig = ch.probe_channel_feed_dark(
            main_pid=1, newest_line_fn=lambda p: None, now=MOC2_NOW,
            expectation_fn=lambda: ("declared", "x"))
        got = collect_dispositions()["channel_feed_dark"]
        assert sig is None
        assert got["disp"] == "indeterminate"
        assert "BLIND" not in got["reason"]
        assert "unbroken" in got["reason"]

    def test_i2_probe_default_cov_fn_unobservable_names_why(self, monkeypatch):
        from utils import watchdog_probes_channel as ch
        from utils.watchdog_probe_core import (collect_dispositions,
                                               reset_dispositions)

        def run(argv, **k):
            if "--list-boots" in argv:
                raise subprocess.TimeoutExpired("journalctl", 10)
            return _Proc(0, "")
        monkeypatch.setattr(subprocess, "run", run)
        _live(monkeypatch, ch, MOC2_NOW, 3600.0)
        reset_dispositions()
        ch.probe_channel_feed_dark(
            main_pid=1, newest_line_fn=lambda p: None, now=MOC2_NOW,
            expectation_fn=lambda: ("declared", "x"))
        reason = collect_dispositions()["channel_feed_dark"]["reason"]
        assert "BLIND" not in reason and "timeout" in reason

    def test_unit_leg_rc_and_exception(self, monkeypatch):
        """C4/C6: leg 2 failure is None (unknown), never False/True."""
        from utils import watchdog_probes_channel as ch
        boots = [_boot(0, MOC2_NOW - 3 * 86400, MOC2_NOW)]

        def rc2(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(boots))
            return _Proc(2, "")
        monkeypatch.setattr(subprocess, "run", rc2)
        _live(monkeypatch, ch, MOC2_NOW, 3 * 86400.0)
        assert ch._journal_coverage("u", 6 * 3600)[0] is None

        def boom(argv, **k):
            if "--list-boots" in argv:
                return _Proc(0, json.dumps(boots))
            raise OSError("x")
        monkeypatch.setattr(subprocess, "run", boom)
        assert ch._journal_coverage("u", 6 * 3600)[0] is None

    # --- nits
    def test_n1_newest_boot_ended_long_ago_is_not_coverage(self):
        now = 1_000_000.0
        boots = [_boot(0, now - 10 * 86400, now - 8 * 3600)]
        assert journal_reaches_back(6 * 3600, now=now, boots=boots) is False

    @pytest.mark.parametrize("age", [float("nan"), float("inf")])
    def test_n2_non_finite_boot_age_is_unknown(self, age):
        now = 1_000_000.0
        boots = [_boot(0, now - 5 * 86400, now)]
        assert journal_reaches_back(
            6 * 3600, now=now, boots=boots, boot_age_s=age) is None

    @pytest.mark.parametrize("w", [float("nan"), float("inf"), -1.0])
    def test_n2_non_finite_window_is_unknown(self, w):
        now = 1_000_000.0
        assert journal_reaches_back(
            w, now=now, boots=[_boot(0, now - 5 * 86400, now)]) is None

    def test_n3_short_first_boot_does_not_claim_a_hole(self):
        from utils.journal_coverage import journal_coverage
        now = 1_000_000.0
        verdict, why = journal_coverage(
            6 * 3600, now=now, boots=[_boot(0, now - 3600, now)])
        assert verdict is False and "hole" not in why and "(" not in why

    def test_n3_short_run_after_a_gap_names_the_hole(self):
        from utils.journal_coverage import journal_coverage
        now = 1_000_000.0
        verdict, why = journal_coverage(6 * 3600, now=now, boots=[
            _boot(-1, now - 9 * 86400, now - 20 * 3600),
            _boot(0, now - 3600, now)])
        assert verdict is False and "hole" in why

    def test_n5_newest_boot_first_after_last_names_the_clock(self):
        from utils.journal_coverage import journal_coverage
        verdict, why = journal_coverage(
            3600, now=500.0,
            boots=[{"index": 0, "first_entry": 400 * US,
                    "last_entry": 300 * US}])
        assert verdict is None and "clock" in why

    @pytest.mark.parametrize("gap,joined", [
        (MAX_BOOT_GAP_S, True), (MAX_BOOT_GAP_S + 0.5, False),
        (3600.0, False), (-MAX_BOOT_OVERLAP_S, True),
        (-MAX_BOOT_OVERLAP_S - 0.5, False), (0.0, True)])
    def test_n6_concrete_bounds(self, gap, joined):
        """Concrete numbers (a 1 h hole breaks), not just ±1 of the
        constant — GAP=9000 / OVERLAP=12000 mutants must die."""
        boots = [_boot(-1, 1000.0, 100_000.0),
                 _boot(0, 100_000.0 + gap, 200_000.0)]
        assert (contiguous_run_start(boots) == 1000.0) is joined

    def test_n6_constants_pinned_to_the_measurements(self):
        """263 s worst measured reboot gap, 12 s worst measured overlap."""
        assert 263 < MAX_BOOT_GAP_S <= 900
        assert 12 < MAX_BOOT_OVERLAP_S <= 120

    def test_n6_bad_older_boot_stops_even_if_a_good_one_is_beyond(self):
        boots = [_boot(-2, 1000.0, 50_000.0),
                 {"index": -1, "first_entry": "?", "last_entry": "?"},
                 _boot(0, 50_010.0, 99_000.0)]
        assert contiguous_run_start(boots) == 50_010.0


# ---------------------------------------------------------------- Fable r3
class TestFableR3Pins:
    """Fable r3 by running (2026-12-10): the seam is right, these pin it."""

    def test_m19_boot_age_unreadable_is_unknown_on_live_path(self, monkeypatch):
        from utils import journal_coverage as jc

        def boom(clk):
            raise OSError("no clock")
        monkeypatch.setattr(jc.time, "clock_gettime", boom)
        monkeypatch.setattr(subprocess, "run", _fake_journal(_moc2()))
        verdict, why = jc.journal_coverage(6 * 3600)
        assert verdict is None and "CLOCK_BOOTTIME" in why

    def test_m27_reads_boottime_not_monotonic(self, monkeypatch):
        """CLOCK_MONOTONIC stops across suspend; BOOTTIME is the boot age."""
        from utils import journal_coverage as jc
        seen = []
        monkeypatch.setattr(jc.time, "clock_gettime",
                            lambda clk: seen.append(clk) or 3600.0)
        monkeypatch.setattr(subprocess, "run", _fake_journal(_moc2()))
        jc.journal_coverage(6 * 3600)
        assert seen == [time_mod.CLOCK_BOOTTIME]

    def test_r17_anchor_reads_the_boots_LAST_entry(self, monkeypatch):
        """The seam rests on the LAST entry (post-NTP-step). `-n +1` or a
        missing `-n 1` would anchor on the pre-step FIRST entry."""
        from utils.journal_coverage import live_anchor_fn
        calls = []

        def run(argv, **k):
            calls.append(list(argv))
            return _Proc(0, json.dumps({"__REALTIME_TIMESTAMP": "5000000",
                                        "__MONOTONIC_TIMESTAMP": "1000000"}))
        monkeypatch.setattr(subprocess, "run", run)
        why, start = live_anchor_fn()({"boot_id": "b" * 32})
        assert (why, start) == ("ok", 4.0)
        argv = calls[0]
        i = argv.index("-n")
        assert argv[i + 1] == "1"
        assert argv[argv.index("-b") + 1] == "b" * 32
        assert "-r" not in argv and "--reverse" not in argv
        assert argv[argv.index("-o") + 1] == "json"

    def test_r12_r13_one_shared_budget(self, monkeypatch):
        """Budget is SHARED: per-call timeout = what is left; once spent, no
        further subprocess call at all."""
        from utils import journal_coverage as jc
        clock = {"t": 100.0}
        monkeypatch.setattr(jc.time, "monotonic", lambda: clock["t"])
        timeouts = []

        def run(argv, **k):
            timeouts.append(k["timeout"])
            clock["t"] += 4.0                      # each query costs 4 s
            return _Proc(0, json.dumps({"__REALTIME_TIMESTAMP": "5000000",
                                        "__MONOTONIC_TIMESTAMP": "1000000"}))
        monkeypatch.setattr(subprocess, "run", run)
        anchor = jc.live_anchor_fn(budget_s=10.0)
        results = [anchor({"boot_id": c * 32})[0] for c in "abcd"]
        assert timeouts == [10.0, 6.0, 2.0]
        assert results[:3] == ["ok", "ok", "ok"]
        assert "budget" in results[3]

    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), "7"])
    def test_r4_non_finite_anchor_never_chains(self, bad):
        """N4: a NaN anchor must never chain (it would be the dangerous
        direction), and the reason must not read 'ok'."""
        from utils.journal_coverage import journal_coverage
        now = 1_000_000.0
        boots = [_boot(-1, now - 9 * 86400, now - 3600 - 60),
                 _boot(0, now - 3600, now)]
        verdict, why = journal_coverage(
            6 * 3600, now=now, boots=boots,
            anchor_fn=lambda b: ("ok", bad))
        assert verdict is False
        assert "not counted: ok" not in why

    def test_stale_threshold_is_the_gap_constant(self):
        """R7b: stale is judged at MAX_BOOT_GAP_S, not 10x it."""
        from utils.journal_coverage import journal_coverage
        now = 1_000_000.0
        boots = [_boot(0, now - 9 * 86400, now - MAX_BOOT_GAP_S - 60)]
        assert journal_coverage(6 * 3600, now=now, boots=boots)[0] is False
        boots = [_boot(0, now - 9 * 86400, now - MAX_BOOT_GAP_S + 60)]
        assert journal_coverage(6 * 3600, now=now, boots=boots)[0] is True

    def test_n3_consumer_reason_does_not_stack_or_misname(self, monkeypatch):
        """'too short to judge' is wrong for a stale journal; one dash."""
        from utils import watchdog_probes_channel as ch
        from utils.watchdog_probe_core import (collect_dispositions,
                                               reset_dispositions)
        now = 1_000_000.0
        reset_dispositions()
        ch.probe_channel_feed_dark(
            main_pid=1, newest_line_fn=lambda p: None, now=now,
            expectation_fn=lambda: ("declared", "x"),
            coverage_fn=lambda: (False, "newest journal entry is 8.0h old"))
        reason = collect_dispositions()["channel_feed_dark"]["reason"]
        assert "too short" not in reason
        assert reason.count(" — ") == 1 and "8.0h old" in reason
