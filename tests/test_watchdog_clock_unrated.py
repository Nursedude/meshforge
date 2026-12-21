"""meshtasticd_clock_unrated (2026-11-09): read the NTP gate's fail-open witness.

Pre-registered acceptance (operator 11-09, before code):
  FIRES only when the CURRENT invocation carries the gate's TIMEOUT witness AND
  its last 2 DeviceTelemetry lines both read num_online_nodes=0 while non-Admin
  `[Router] Received` lines appear. CLEAN with no witness, or witness + nodes
  online (lehua 11-09: witness present, 35 online — must NOT fire). INERT with
  no meshtasticd. INDETERMINATE when the invocation's head is unreadable, the
  gate drop-in is not loaded, or no telemetry is visible. The detail names the
  cure (restart once timedatectl says synchronized).

Review r1 (code-review medium, 11-09) sharpened three edges, all pinned here:
"received" must come from >= 2 DISTINCT senders (the radio logs its own
packets as `Received ... from=<own id>` — measured on moc2), a start with NO
gate line is never read clean on that absence, and nothing is aged by the wall
clock. Message shapes are copied from lehua's / moc2's live journals (11-09).

REVISED by operator decision after review r5 (11-09): OBSERVE-ONLY. The
journal is mesh-writable (a stranger's text with a newline becomes a separate
entry field-identical to real telemetry), so the probe NEVER returns a
Signal: the frozen shape is an indeterminate disposition carrying
``FROZEN_MARK``; a WITNESSED start reads indeterminate even with nodes online
(the witness is authenticated via journald's trusted _COMM, the node count is
not). Promotion to a page waits for an unforgeable consequence source.
"""

import os
import stat

import pytest

import utils.watchdog_probes_clock as wc
from utils.watchdog_probe_core import collect_dispositions, reset_dispositions

START = 103_434_620          # lehua's real ExecMainStartTimestampMonotonic
S = 1_000_000                # 1 s in µs
NOW_S = 10_000.0             # the probe's monotonic "now" in these tests
NOW = int(NOW_S * S)

WITNESS = ("wait_for_ntp_sync: TIMEOUT after 60s — system clock not "
           "NTP-synchronized. Starting meshtasticd anyway (fail-open).")
SYNCED_AFTER = "wait_for_ntp_sync: clock synchronized after 18s"
RTC = "WARN  | 23:07:17 0 RTC not found (found address 0x00)"
OWN = "0xddfb8065"


def tele(n):
    return ("INFO  | 17:37:40 1153823 [DeviceTelemetry] Sending local stats: "
            f"uptime=1153823, channel_utilization=2.1, air_util_tx=0.79, "
            f"num_online_nodes={n}, num_total_nodes=200, noise_floor=-116")


def rx(kind="position", frm="0xebfa1b11"):
    return f"INFO  | 17:38:01 1153844 [Router] Received {kind} from={frm}, id=0x99, portnum=3"


def ago(sec):
    return NOW - int(sec * S)


PROPS = {"InvocationID": "inv-1", "ExecMainStartTimestampMonotonic": str(START),
         "DropInPaths": "/etc/systemd/system/meshtasticd.service.d/20-wait-for-ntp-sync.conf "
                        "/etc/systemd/system/meshtasticd.service.d/30-log-filter.conf"}


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    # The persisted head (12-20) is ambient state: pin it to a scratch file so
    # no test reads or writes the box's live /var/lib/meshforge copy.
    monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "clock_unrated_head.json"))
    monkeypatch.setattr(wc, "HEAD_PERSIST_FAILURES", 0)
    wc._HEAD_CACHE.clear()
    wc._CONSEQUENCE_CACHE.clear()
    reset_dispositions()
    yield
    wc._HEAD_CACHE.clear()
    wc._CONSEQUENCE_CACHE.clear()


def forget():
    """A FRESH probe for the same invocation: both in-memory caches AND the
    persisted head (12-20) — clearing memory alone is now a watchdog restart."""
    wc._HEAD_CACHE.clear()
    wc._CONSEQUENCE_CACHE.clear()
    # never the live file, even if the autouse fixture is ever bypassed
    assert wc.HEAD_CACHE_PATH != wc.DEFAULT_HEAD_CACHE_PATH
    try:
        os.remove(wc.HEAD_CACHE_PATH)
    except FileNotFoundError:
        pass


def restart_watchdog():
    """The 12-20 case: the process dies (memory gone), the file survives."""
    wc._HEAD_CACHE.clear()
    wc._CONSEQUENCE_CACHE.clear()


#: The auto-cure's state as the probe's cure reader returns it:
#: (meshtasticd-ntp-rerate ActiveState, newest authenticated waiter line this
#: boot after the start began, or None). Default: no waiter ran.
CURE_NONE = ("inactive", None)


def run(head, window, props=PROPS, now_s=NOW_S, cure=CURE_NONE):
    calls = {"head": 0, "window": 0, "cure": 0}

    def head_fn(inv, stop):
        calls["head"] += 1
        assert stop > START, "the head read must stop just past the main start"
        return head

    def window_fn(inv):
        calls["window"] += 1
        return window

    def cure_fn(main_start):
        calls["cure"] += 1
        assert main_start == START
        return cure

    reset_dispositions()
    sig = wc.probe_meshtasticd_clock_unrated(
        main_pid=1390, show_fn=lambda: props, head_fn=head_fn,
        window_fn=window_fn, cure_fn=cure_fn, monotonic=lambda: now_s)
    return sig, collect_dispositions().get(wc.CLS), calls


GATE = "wait_for_ntp_sy"           # journald's trusted _COMM for the gate
MTD = "meshtasticd"
HEAD_WITNESS = [(START - 2 * S, WITNESS, GATE), (START + S, RTC, MTD)]
HEAD_GATE_CLEAN = [(START - 18 * S, SYNCED_AFTER, GATE), (START + S, RTC, MTD)]
HEAD_GATE_SILENT = [(START + S, RTC, MTD)]     # no gate line at all
#: moc4 12-20: the journal's oldest line for this start is far past it — the
#: head (and the gate line before the main start) rotated out.
HEAD_ROTATED = [(START + 3600 * S, RTC, MTD)]
#: The gate's line WITHOUT journald's _COMM: the gate exited before journald
#: read /proc/<pid>/comm (Fable 5.2 review r2 11-09: 8/30 and 19/30 kept it on
#: the 0 s fast path, 30/30 with a 0.3 s linger).
HEAD_GATE_UNAUTH = [(START - S, "wait_for_ntp_sync: clock synchronized after 0s", None),
                    (START + S, RTC, MTD)]
HEAD_WITNESS_UNAUTH = [(START - 2 * S, WITNESS, None), (START + S, RTC, MTD)]


def frozen(res):
    """Observe-only: the would-be page carries FROZEN_MARK — a ``finding``
    when the gate's TIMEOUT is authenticated (decision (d), 12-19), else
    ``indeterminate`` — and NEVER a Signal."""
    sig, disp, _ = res
    assert sig is None, "observe-only: the probe must never return a Signal"
    return (bool(disp) and disp["disp"] in ("indeterminate", "finding")
            and wc.FROZEN_MARK in disp["reason"])


def want_disp(head):
    """Decision (d): an AUTHENTICATED TIMEOUT for the running start is a
    finding; every other head stays indeterminate."""
    return "finding" if head is HEAD_WITNESS else "indeterminate"


def shape(res):
    """WHICH branch spoke — ONE seam for every acceptance edge (Fable 5.2
    review 11-09 F1: since r5, frozen / online / blind all read
    ``indeterminate``, so a test asserting only the disposition no longer
    pinned the edge — mutants dropping the >=2-senders rule or the 2 h age
    bound survived 87/87). Exactly one mark must match."""
    sig, disp, _ = res
    assert sig is None, "observe-only: the probe must never return a Signal"
    reason = (disp or {}).get("reason", "")
    marks = {"frozen": wc.FROZEN_MARK, "blind": wc.BLIND_MARK,
             "online": wc.ONLINE_MARK}
    hits = [name for name, mark in marks.items() if mark in reason]
    assert len(hits) <= 1, f"ambiguous reason, marks {hits}: {reason!r}"
    return hits[0] if hits else None
FROZEN = [(ago(1800), tele(0)), (ago(1700), rx()), (ago(1600), rx("Admin", "0x1")),
          (ago(1200), rx("nodeinfo", "0x47115e4f")), (ago(1100), rx("routing", OWN)),
          (ago(900), tele(0))]
LEHUA = [(ago(1800), tele(32)), (ago(1000), rx()), (ago(900), tele(35))]


class TestAcceptance:
    def test_witness_and_frozen_shape_is_said_never_paged(self):
        res = run(HEAD_WITNESS, FROZEN)
        assert frozen(res)
        reason = res[1]["reason"]
        assert "sudo systemctl restart meshtasticd" in reason
        assert "timedatectl" in reason
        assert "UNVERIFIED" in reason and "mesh-writable" in reason
        assert "3 distinct sender(s) are heard, this radio's own included (3 RX line(s))" in reason   # Admin excluded

    def test_lehua_witness_but_nodes_online_is_indeterminate_not_frozen(self):
        """r5 revision: the witness is authenticated, the excusing node count
        is not — indeterminate, the count named as unverified, never FROZEN."""
        res = run(HEAD_WITNESS, LEHUA)
        assert not frozen(res)
        disp = res[1]
        assert disp["disp"] == "finding" and shape(res) == "online"
        assert "32 then 35 node(s)" in disp["reason"] and "unverified" in disp["reason"]
        # a WITNESSED start's cure re-rates the clock; it never promises clean
        assert "re-rates the clock" in disp["reason"]
        assert "reads clean" not in disp["reason"]

    def test_gate_line_without_timeout_is_clean_and_never_reads_the_window(self):
        sig, disp, calls = run(HEAD_GATE_CLEAN, FROZEN)
        assert sig is None and disp["disp"] == "clean"
        assert calls["window"] == 0

    def test_absent_unit_is_inert(self):
        from unittest.mock import patch
        reset_dispositions()
        with patch.object(wc, "_resolve_main_pid_status", return_value=("absent", None)):
            assert wc.probe_meshtasticd_clock_unrated() is None
        assert collect_dispositions()[wc.CLS]["disp"] == "inert"

    def test_gate_not_loaded_is_indeterminate(self):
        props = dict(PROPS, DropInPaths="/etc/systemd/system/meshtasticd.service.d/30-log-filter.conf")
        res = run(HEAD_WITNESS, FROZEN, props=props)
        sig, disp, calls = res
        assert disp["disp"] == "indeterminate" and shape(res) is None
        assert wc.GATE_DROPIN in disp["reason"]
        assert calls["head"] == 0

    @pytest.mark.parametrize("window", [[], [(ago(60), tele(0))], [(ago(60), rx())]])
    def test_no_telemetry_pair_is_indeterminate(self, window):
        res = run(HEAD_WITNESS, window)
        assert res[1]["disp"] == "finding" and shape(res) == "blind"

    def test_only_the_last_two_telemetry_lines_count(self):
        recovered = [(ago(3000), tele(0)), (ago(2900), rx()), (ago(2000), tele(0)),
                     (ago(900), tele(4))]
        assert not frozen(run(HEAD_WITNESS, recovered))
        forget()
        relapsed = [(ago(3000), tele(9)), (ago(2000), tele(0)), (ago(1900), rx()),
                    (ago(1800), rx("text", "0x2")), (ago(900), tele(0))]
        assert frozen(run(HEAD_WITNESS, relapsed))

    def test_one_zero_line_is_not_a_run(self):
        """Alarm on a RUN, not one event (mutant M3 survived without this)."""
        one_zero = [(ago(1800), tele(7)), (ago(1000), rx()), (ago(950), rx("text", "0x2")),
                    (ago(900), tele(0))]
        res = run(HEAD_WITNESS, one_zero)
        assert shape(res) == "online"
        disp = res[1]
        # r1 F6: never "0 node(s) online — rated well enough"; r2 F4: never
        # "reads 7 online" when the NEWEST reading is 0 — both, in order.
        assert "7 then 0 node(s)" in disp["reason"] and "[7, 0]" in disp["reason"]


class TestReviewR1:
    def test_own_packets_alone_never_prove_hearing(self):
        """F5: moc2 logs `Received routing from=<own id>`; a deaf radio on a
        quiet segment must not read as 'clock unrated'."""
        own_only = [(ago(1800), tele(0)), (ago(1700), rx("routing", OWN)),
                    (ago(900), tele(0)), (ago(800), rx("position", OWN))]
        res = run(HEAD_WITNESS, own_only)
        assert res[1]["disp"] == "finding" and shape(res) == "blind"
        assert "only 1 distinct sender(s) heard between the readings, this radio's own included" in res[1]["reason"]
        assert "other sender" not in res[1]["reason"]   # r5 #2: own id is never inferred

    def test_rx_before_the_older_telemetry_line_does_not_count(self):
        old_rx = [(ago(3000), rx()), (ago(2900), rx("text", "0x2")),
                  (ago(1800), tele(0)), (ago(900), tele(0))]
        assert not frozen(run(HEAD_WITNESS, old_rx))

    @pytest.mark.parametrize("age_s", [3 * 3600, -120])
    def test_stale_or_future_telemetry_is_blind(self, age_s):
        """F4/F8 + hfm #6: aged by the MONOTONIC clock; too old or 'ahead of
        now' cannot be judged."""
        w = [(ago(age_s + 900), tele(0)), (ago(age_s + 100), rx()),
             (ago(age_s + 50), rx("text", "0x2")), (ago(age_s), tele(0))]
        res = run(HEAD_WITNESS, w)
        assert res[1]["disp"] == "finding" and shape(res) == "blind"
        assert "the newest telemetry line is" in res[1]["reason"]   # r4 F3: named, not a dict

    def test_long_telemetry_interval_still_judged(self):
        """F8: 90-min telemetry spacing — the newest two are still read."""
        w = [(ago(6000), tele(0)), (ago(5000), rx()), (ago(4000), rx("text", "0x2")),
             (ago(600), tele(0))]
        assert frozen(run(HEAD_WITNESS, w))

    def test_gate_silent_start_never_reads_clean_on_absence(self):
        """F2/F7: no gate line (gate did not run, rotated, or pre-11-09 gate):
        the CONSEQUENCE decides — frozen shape is indeterminate, said loudly,
        never paged on inference and never 'clean'."""
        res = run(HEAD_GATE_SILENT, FROZEN)
        sig, disp, calls = res
        assert disp["disp"] == "indeterminate" and shape(res) == "frozen"
        # r4 F4: no gate line cannot earn "LIKELY" — only a TIMEOUT can
        assert "possibly started before NTP sync" in disp["reason"]
        assert "LIKELY" not in disp["reason"]
        assert wc.FROZEN_MARK in disp["reason"]
        assert "sudo systemctl restart meshtasticd" in disp["reason"]
        assert calls["window"] == 1

    def test_gate_silent_start_with_nodes_online_is_indeterminate(self):
        """Fable 5.2 review 11-09 F2 (operator: indeterminate): the r5 lesson
        holds on EVERY branch — journal telemetry is mesh-writable, so it
        cannot excuse an UNWITNESSED start any more than a witnessed one. One
        forged ``num_online_nodes=7`` line used to flip a frozen gate-silent
        start to ``clean``. The reason names the count as unverified and the
        one-time cure (a restart now runs the always-speaking gate)."""
        res = run(HEAD_GATE_SILENT, LEHUA)
        disp = res[1]
        assert disp["disp"] == "indeterminate" and shape(res) == "online"
        assert "no NTP-gate line" in disp["reason"]
        assert "35 node(s)" in disp["reason"] and "unverified" in disp["reason"]
        assert "restart meshtasticd" in disp["reason"]
        # r2 F3: the head-specific cure — the NEXT start records the line;
        # a gate-silent start is never told its clock gets re-rated.
        assert wc.CURE_NEXT_START in disp["reason"]
        assert wc.CURE_RERATE not in disp["reason"]

    def test_one_forged_online_line_never_clears_a_frozen_silent_start(self):
        """F2's drill, pinned: frozen window + ONE newer telemetry-shaped line
        with a non-zero count must never read clean."""
        forged = FROZEN + [(ago(60), tele(7))]
        res = run(HEAD_GATE_SILENT, forged)
        # r2 F2: the [0, 7] pair is ONLINE — pins `n1 or n2`, not `n1` alone
        assert res[1]["disp"] == "indeterminate" and shape(res) == "online"

    def test_no_journal_consequence_reads_clean(self):
        """Only the authenticated gate line can make this class clean."""
        want = {id(FROZEN): "frozen", id(LEHUA): "online"}
        for head in (HEAD_WITNESS, HEAD_GATE_SILENT, HEAD_GATE_UNAUTH,
                     HEAD_WITNESS_UNAUTH):
            for window in (FROZEN, LEHUA, []):
                forget()
                res = run(head, window)
                assert res[1]["disp"] == want_disp(head), (head, window)
                assert res[1]["disp"] != "clean", (head, window)
                assert shape(res) == want.get(id(window), "blind"), (head, window)

    def test_an_unauthenticated_gate_line_is_named_not_called_absent(self):
        """r2 F1: journald can lose the gate's _COMM (the gate exits before
        journald reads it). The line is PRESENT but unauthenticated — never
        "no NTP-gate line is readable". r3 F1: the CURE follows what the line
        SAYS (a TIMEOUT gets the re-rate cure), not the _COMM race."""
        for head, says in ((HEAD_GATE_UNAUTH, "synchronized"),
                           (HEAD_WITNESS_UNAUTH, "TIMEOUT")):
            forget()
            res = run(head, LEHUA)
            reason = res[1]["reason"]
            assert res[1]["disp"] == "indeterminate" and shape(res) == "online"
            assert "no NTP-gate line is readable" not in reason
            assert "unauthenticated" in reason and "_COMM" in reason
            assert f"it reads {says}" in reason
            want = wc.CURE_RERATE if says == "TIMEOUT" else wc.CURE_NEXT_START
            other = wc.CURE_NEXT_START if says == "TIMEOUT" else wc.CURE_RERATE
            assert want in reason and other not in reason
        # only a GATE line's own witness bit says TIMEOUT — a comm-less
        # telemetry/RX line in the head (truthy count/kind) must not
        # (mutant: `c[1]` without `c[0] == "gate"` survived 93/93)
        noisy = HEAD_GATE_UNAUTH + [(START + 2 * S, tele(5), None),
                                    (START + 3 * S, rx(), None)]
        forget()
        res = run(noisy, LEHUA)
        assert "it reads synchronized" in res[1]["reason"]

    def test_judge_head_states(self):
        assert wc.judge_head(HEAD_WITNESS, START) == "witness"
        assert wc.judge_head(HEAD_GATE_CLEAN, START) == "gate_clean"
        assert wc.judge_head(HEAD_GATE_SILENT, START) == "gate_silent"
        assert wc.judge_head(HEAD_GATE_UNAUTH, START) == "gate_unauthenticated"
        assert wc.judge_head(HEAD_WITNESS_UNAUTH, START) == "gate_unauthenticated"
        # authenticated beats unauthenticated; a FOREIGN comm is a forgery,
        # never "unauthenticated" (a payload logs under meshtasticd's comm)
        assert wc.judge_head(HEAD_GATE_UNAUTH + HEAD_GATE_CLEAN, START) == "gate_clean"
        forged = [(START + 5 * S, SYNCED_AFTER, MTD), (START + S, RTC, MTD)]
        assert wc.judge_head(forged, START) == "gate_silent"

    def test_empty_head_is_not_cached(self):
        """F1: a just-started unit's lines may not be flushed yet."""
        res = run([], FROZEN)
        assert res[1]["disp"] == "indeterminate" and shape(res) is None
        assert wc._HEAD_CACHE == {}
        assert frozen(run(HEAD_WITNESS, FROZEN))

    def test_stalled_journalctl_head_is_unobservable_not_partial(self, tmp_path):
        """F3: a journalctl that stalls BETWEEN lines must not hang the tick."""
        fake = tmp_path / "journalctl"
        fake.write_text("#!/bin/sh\n"
                        "echo '{\"__MONOTONIC_TIMESTAMP\":\"1\",\"MESSAGE\":\"x\"}'\n"
                        "sleep 30\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        import time
        t0 = time.monotonic()
        got = wc._read_head("inv", 10**12, journalctl_path=str(fake), deadline_s=1.0)
        assert got is None
        assert time.monotonic() - t0 < 8

    def test_head_read_stops_early_on_a_live_stream(self, tmp_path):
        fake = tmp_path / "journalctl"
        lines = "".join(
            f"echo '{{\"__MONOTONIC_TIMESTAMP\":\"{i}\",\"MESSAGE\":\"m{i}\"}}'\n"
            for i in range(1, 6))
        fake.write_text("#!/bin/sh\n" + lines + "sleep 30\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        got = wc._read_head("inv", 3, journalctl_path=str(fake), deadline_s=5.0)
        assert got is not None and [e[0] for e in got] == [1, 2, 3, 4]


class TestUnobservable:
    def test_head_read_failure_is_indeterminate(self):
        res = run(None, FROZEN)
        assert res[1]["disp"] == "indeterminate" and shape(res) is None

    def test_window_read_failure_is_indeterminate(self):
        res = run(HEAD_WITNESS, None)
        # decision (d): the authenticated TIMEOUT is itself the finding; the
        # unread consequence is named, never a reason to go blind
        assert res[1]["disp"] == "finding" and shape(res) is None
        assert "consequence unread" in res[1]["reason"]

    @pytest.mark.parametrize("props", [
        None, {}, dict(PROPS, InvocationID=""),
        dict(PROPS, ExecMainStartTimestampMonotonic="0"),
        dict(PROPS, ExecMainStartTimestampMonotonic="junk")])
    def test_bad_unit_props_are_indeterminate(self, props):
        res = run(HEAD_WITNESS, FROZEN, props=props)
        assert res[1]["disp"] == "indeterminate" and shape(res) is None


class TestFootprint:
    def test_head_read_once_per_invocation(self):
        heads = []

        def head_fn(inv, stop):
            heads.append(inv)
            return HEAD_GATE_CLEAN
        for _ in range(3):
            wc.probe_meshtasticd_clock_unrated(
                main_pid=1, show_fn=lambda: PROPS, head_fn=head_fn,
                window_fn=lambda inv: FROZEN, monotonic=lambda: NOW_S)
        assert heads == ["inv-1"]

    def test_new_invocation_rereads_the_head(self):
        heads = []

        def head_fn(inv, stop):
            heads.append(inv)
            return HEAD_WITNESS if inv == "inv-1" else HEAD_GATE_CLEAN
        for inv in ("inv-1", "inv-2"):
            props = dict(PROPS, InvocationID=inv)
            reset_dispositions()
            sig = wc.probe_meshtasticd_clock_unrated(
                main_pid=1, show_fn=lambda p=props: p, head_fn=head_fn,
                window_fn=lambda i: FROZEN, monotonic=lambda: NOW_S)
            res = (sig, collect_dispositions().get(wc.CLS), None)
            assert frozen(res) == (inv == "inv-1")   # restart cures it
        assert heads == ["inv-1", "inv-2"]

    def _go(self, t, windows):
        reset_dispositions()
        sig = wc.probe_meshtasticd_clock_unrated(
            main_pid=1, show_fn=lambda: PROPS, head_fn=lambda i, s: HEAD_WITNESS,
            window_fn=lambda inv: windows.append(inv) or FROZEN,
            monotonic=lambda: t[0])
        return frozen((sig, collect_dispositions().get(wc.CLS), None))

    def test_consequence_cached_then_refreshed(self):
        t, windows = [NOW_S], []
        assert self._go(t, windows)
        t[0] += 60
        assert self._go(t, windows)
        assert len(windows) == 1
        t[0] += wc.CONSEQUENCE_CACHE_S
        self._go(t, windows)
        assert len(windows) == 2

    def test_clock_going_backward_refreshes_not_trusts(self):
        """hfm #6: a negative delta must not read as 'fresh cache'."""
        t, windows = [NOW_S], []
        self._go(t, windows)
        t[0] -= 100
        self._go(t, windows)
        assert len(windows) == 2


class TestParsing:
    def test_parse_entry_shapes(self):
        assert wc._parse_entry('{"__MONOTONIC_TIMESTAMP":"5","MESSAGE":"x"}') == (5, "x")
        assert wc._parse_entry('{"__MONOTONIC_TIMESTAMP":"5","MESSAGE":[104,105]}') == (5, "hi")
        for bad in ["", "not json", '{"MESSAGE":"x"}', '{"__MONOTONIC_TIMESTAMP":"z"}']:
            assert wc._parse_entry(bad) is None

    def test_rx_regex_reads_the_live_shape(self):
        x = wc._RX_RE.search("INFO  | 17:38:01 1 [Router] Received routing from=0xddfb8065, id=0x1")
        assert x and x.group(1) == "routing" and x.group(2) == "0xddfb8065"

    def test_marks_match_the_gate_script(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        script = open(os.path.join(root, "scripts", "wait_for_ntp_sync.sh"),
                      encoding="utf-8").read()
        assert wc.WITNESS_MARK in script, (
            "the probe greps a witness the gate no longer prints (hfm #5)")
        assert wc.GATE_MARK in script
        conf = os.path.join(root, "templates", "systemd",
                            "meshtasticd.service.d", wc.GATE_DROPIN)
        assert os.path.exists(conf)


class TestWiring:
    def test_class_registered_and_inherited_app_drift_retired(self):
        from utils.watchdog_probe_core import SIGNAL_CLASSES
        assert wc.CLS in SIGNAL_CLASSES
        assert "inherited_app_drift" not in SIGNAL_CLASSES

    def test_runner_calls_the_probe(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        src = open(os.path.join(root, "src", "utils", "watchdog_runner.py"),
                   encoding="utf-8").read()
        assert "probe_meshtasticd_clock_unrated()" in src
        assert "probe_inherited_app_drift" not in src

    def test_exported_from_watchdog_probes(self):
        import utils.watchdog_probes as wp
        assert wp.probe_meshtasticd_clock_unrated is wc.probe_meshtasticd_clock_unrated
        assert not hasattr(wp, "probe_inherited_app_drift")


# ── review r2 (Fable by running, 11-09): drive the REAL readers ────────────
#
# F1 (load-bearing): `journalctl -n N -g PAT` = newest N MATCHING only from
# systemd 255; on <= 254 it greps inside the newest N RAW entries (v252/v254
# source read by the reviewer; 257 measured). moc4 runs 252 (measured 11-09),
# so the -g path would read it blind forever. F2: nothing drove these readers,
# so two mutants (reader returns [], -n dropped) survived.

FAKE_JOURNALCTL = r'''#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
ver = int(os.environ["FAKE_SYSTEMD"])
if args == ["--version"]:
    print(f"systemd {ver} (fake)"); sys.exit(0)
with open(os.environ["FAKE_ARGV_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if os.environ.get("FAKE_FAIL"):
    sys.stderr.write("Failed to open journal: Permission denied\n"); sys.exit(1)
rows = [json.loads(l) for l in open(os.environ["FAKE_JOURNAL"])]
pat = args[args.index("-g") + 1] if "-g" in args else None
n = int(args[args.index("-n") + 1]) if "-n" in args else None
match = (lambda r: re.search(pat, r["MESSAGE"])) if pat else (lambda r: True)
if n is None:
    out = [r for r in rows if match(r)]
elif ver >= 255:
    out = [r for r in rows if match(r)][-n:][::-1]       # newest-first, like 257
else:
    out = [r for r in rows[-n:] if match(r)]             # grep INSIDE the raw tail
if pat and not out:
    sys.exit(1)
for r in out:
    e = {"__MONOTONIC_TIMESTAMP": str(r["mono"]), "MESSAGE": r["MESSAGE"]}
    if r.get("comm") and "--output-fields=MESSAGE" not in args:
        e["_COMM"] = r["comm"]
    print(json.dumps(e))
'''


def _fake_journal(tmp_path, ver, rows, fail=False):
    exe = tmp_path / "journalctl"
    exe.write_text(FAKE_JOURNALCTL, encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    data = tmp_path / "journal.jsonl"
    data.write_text("".join(
        __import__("json").dumps({"mono": r[0], "MESSAGE": r[1],
                                  "comm": r[2] if len(r) > 2 else None}) + "\n"
        for r in rows), encoding="utf-8")
    argv_log = tmp_path / "argv.log"
    env = {"FAKE_SYSTEMD": str(ver), "FAKE_JOURNAL": str(data),
           "FAKE_ARGV_LOG": str(argv_log)}
    if fail:
        env["FAKE_FAIL"] = "1"
    return str(exe), env, argv_log


def _frozen_hour_with_noisy_tail():
    """A frozen radio: telemetry 0/0 with foreign RX between, then 400 lines
    of chatter newer than the last telemetry line (the shape that blinds
    `-n 2 -g` on systemd 252)."""
    rows = [(ago(1800), tele(0)), (ago(1500), rx()), (ago(1400), rx("text msg", "0x2")),
            (ago(1000), rx("nodeinfo", "0x3")), (ago(900), tele(0))]
    rows += [(ago(800) + i * S, "INFO  | [Router] JSON publish x") for i in range(400)]
    return rows


@pytest.fixture
def fake_env(monkeypatch):
    def apply(env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        wc._JOURNALCTL_VERSION.clear()
    yield apply
    wc._JOURNALCTL_VERSION.clear()


class TestRealReadersR2:
    @pytest.mark.parametrize("ver", [252, 254, 255, 257])
    def test_frozen_radio_fires_on_every_systemd(self, tmp_path, fake_env, ver):
        exe, env, argv_log = _fake_journal(tmp_path, ver, _frozen_hour_with_noisy_tail())
        fake_env(env)
        window = wc._default_window("inv", exe)
        verdict, facts = wc.judge_consequence(window, NOW)
        assert verdict == "fire", (ver, facts)
        assert facts["online_last_two"] == [0, 0]
        calls = [__import__("json").loads(l) for l in argv_log.read_text().splitlines()]
        for argv in calls:
            assert "-n" in argv, "every window read is count-bounded (r2 mutant B)"
            if ver < wc.JOURNALCTL_NEWEST_MATCHING_MIN:
                assert "-g" not in argv, "on <= 254, -n with -g greps the raw tail"

    def test_unreadable_version_takes_the_raw_tail(self, tmp_path, fake_env):
        exe, env, argv_log = _fake_journal(tmp_path, 257, _frozen_hour_with_noisy_tail())
        fake_env(env)
        wc._JOURNALCTL_VERSION[exe] = None
        window = wc._default_window("inv", exe)
        assert wc.judge_consequence(window, NOW)[0] == "fire"
        assert all("-g" not in __import__("json").loads(l)
                   for l in argv_log.read_text().splitlines())

    def test_healthy_radio_reads_online_through_the_real_reader(self, tmp_path, fake_env):
        rows = [(ago(1800), tele(30)), (ago(1000), rx()), (ago(900), tele(33))]
        for ver in (252, 257):
            exe, env, _ = _fake_journal(tmp_path, ver, rows)
            fake_env(env)
            assert wc.judge_consequence(wc._default_window("inv", exe), NOW)[0] == "online"

    def test_reader_returns_the_lines_it_read(self, tmp_path, fake_env):
        """r2 mutant A: a reader returning [] survived the old suite."""
        exe, env, _ = _fake_journal(tmp_path, 257, [(ago(10), tele(4))])
        fake_env(env)
        got = wc._read_last("inv", "num_online_nodes=", 2, journalctl_path=exe)
        assert got == [(ago(10), tele(4))]

    def test_journalctl_error_is_unobservable_everywhere(self, tmp_path, fake_env):
        """r2 F4: an error exit must read None, never 'no lines yet'."""
        exe, env, _ = _fake_journal(tmp_path, 257, [(1, "x")], fail=True)
        fake_env(env)
        assert wc._read_last("inv", None, 5, journalctl_path=exe) is None
        assert wc._read_head("inv", 10**12, journalctl_path=exe, deadline_s=5) is None

    def test_text_msg_kind_counts_as_rx(self):
        """r2 F5: `Received text msg from=` (space in the kind) was missed."""
        x = wc._RX_RE.search(rx("text msg", "0xabc"))
        assert x and x.group(1) == "text msg" and x.group(2) == "0xabc"

    def test_telemetry_landing_during_the_read_is_not_future(self):
        """r2 F3: a line stamped seconds after `now` is ordering, not skew."""
        w = [(ago(900), tele(0)), (ago(800), rx()), (ago(700), rx("text", "0x2")),
             (NOW + 5 * S, tele(0))]
        assert wc.judge_consequence(w, NOW)[0] == "fire"


# ── review r3 (Fable by running, 11-09) ────────────────────────────────────

def _real_witness_text(tmp_path):
    """The witness AS THE GATE PRINTS IT — run the script with an unsynced
    timedatectl stub (never a hand-copied constant: r3 F1 hid behind one)."""
    import subprocess
    stub = tmp_path / "timedatectl"
    stub.write_text("#!/bin/sh\necho 'System clock synchronized: no'\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    p = subprocess.run(["sh", os.path.join(root, "scripts", "wait_for_ntp_sync.sh"), "1"],
                       capture_output=True, text=True, timeout=30,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)})
    lines = [ln for ln in p.stderr.splitlines() if wc.WITNESS_MARK in ln]
    assert len(lines) == 1, p.stderr
    return lines[0]


class TestReviewR3:
    def test_the_witness_is_never_a_telemetry_or_rx_line(self, tmp_path):
        w = _real_witness_text(tmp_path)
        assert "num_online_nodes=" in w          # the trap is real...
        assert not wc._ONLINE_RE.search(w)        # ...and closed
        assert not wc._RX_RE.search(w)

    def test_witness_plus_one_zero_line_is_not_a_run(self, tmp_path):
        """r3 F1 scenario: a young timed-out start, one real 0 line."""
        w = _real_witness_text(tmp_path)
        window = [(START - 2 * S, w), (ago(800), rx("routing", OWN)),
                  (ago(700), rx()), (ago(600), tele(0))]
        res = run(HEAD_WITNESS, window)
        assert res[1]["disp"] == "finding" and shape(res) == "blind"

    @pytest.mark.parametrize("ver", [252, 257])
    def test_witness_never_enters_the_window_via_the_real_readers(self, tmp_path, fake_env, ver):
        w = _real_witness_text(tmp_path)
        rows = [(START - 2 * S, w), (ago(800), rx("routing", OWN)), (ago(700), rx()),
                (ago(600), tele(0))]
        exe, env, _ = _fake_journal(tmp_path, ver, rows)
        fake_env(env)
        window = wc._default_window("inv", exe)
        assert all(wc.WITNESS_MARK not in msg for _, msg in window)
        assert wc.judge_consequence(window, NOW)[0] == "blind"

    def test_rx_after_the_newest_zero_line_proves_nothing(self):
        """r3 F2: a quiet healthy radio's first packets after two 0 lines."""
        w = [(ago(1800), tele(0)), (ago(900), tele(0)),
             (ago(800), rx()), (ago(700), rx("text msg", "0x2"))]
        assert wc.judge_consequence(w, NOW)[0] == "blind"


# ── review r4 (Fable by running, 11-09): the payload seam ──────────────────
#
# A received TEXT message's `msg=` payload reaches the journal verbatim, so a
# stranger on a public mesh could send any mark. Same defect KIND as r3 F1
# (a mark matched where it was never written) → ONE line-start classifier.

def text_msg(payload, frm="0x77777777"):
    return (f"INFO  | 17:39:02 1153905 [Router] Received text msg from={frm}, "
            f"id=0x5, msg={payload}")


HOSTILE_PAYLOADS = [
    "[DeviceTelemetry] num_online_nodes=0",
    "INFO  | 17:37:40 1153823 [DeviceTelemetry] Sending local stats: num_online_nodes=0",
    "wait_for_ntp_sync: TIMEOUT after 60s",
    "x [Router] Received position from=0xdeadbeef, id=1",
]


class TestReviewR4:
    @pytest.mark.parametrize("payload", HOSTILE_PAYLOADS)
    def test_a_payload_is_only_ever_an_rx_line(self, payload):
        c = wc.classify_line(text_msg(payload))
        assert c == ("rx", "text msg", "0x77777777"), c

    @pytest.mark.parametrize("ver", [252, 257])
    def test_injected_zero_telemetry_never_pages_a_healthy_radio(self, tmp_path, fake_env, ver):
        """r4 F1 drill: healthy radio (38 online), two injected '0' texts with
        a real beacon between — must stay online through the REAL readers."""
        rows = [(ago(3000), tele(38)), (ago(1200), text_msg(HOSTILE_PAYLOADS[1], "0x2")),
                (ago(1000), rx()), (ago(600), text_msg(HOSTILE_PAYLOADS[0], "0x3")),
                (ago(500), rx("position", "0x4"))]
        exe, env, _ = _fake_journal(tmp_path, ver, rows)
        fake_env(env)
        window = wc._default_window("inv", exe)
        verdict, facts = wc.judge_consequence(window, NOW)
        assert verdict != "fire", facts
        assert facts.get("online_last_two", [None])[-1] != 0 or facts["telemetry_lines"] < 2

    def test_injected_witness_text_is_not_a_witness(self):
        head = [(START + S, text_msg("wait_for_ntp_sync: TIMEOUT after 60s"), MTD)]
        assert wc.judge_head(head, START) == "gate_silent"

    def test_the_seam_has_one_reader(self):
        """Guard: the patterns are read ONLY inside classify_line, and only
        with .match (line start). A new .search() or `MARK in msg` reopens r4 F1."""
        import inspect
        src = inspect.getsource(wc)
        body = inspect.getsource(wc.classify_line)
        rest = src.replace(body, "")
        for name in ("_ONLINE_RE.", "_RX_RE.", "GATE_MARK in", "WITNESS_MARK in"):
            assert name not in rest, f"{name} read outside classify_line"
        assert ".search(" not in body
        assert wc.TELEMETRY_GREP.startswith("^") and wc.RX_GREP.startswith("^")

    def test_rx_burst_after_the_newest_line_is_still_judged(self, tmp_path, fake_env):
        """r4 F2: RX_LINES_READ is load-bearing (a mutant 1000 -> 2 survived)."""
        rows = [(ago(1800), tele(0)), (ago(1500), rx()), (ago(1400), rx("text msg", "0x2")),
                (ago(900), tele(0))]
        rows += [(ago(800) + i * S, rx("position", f"0x{100 + i:x}")) for i in range(50)]
        exe, env, _ = _fake_journal(tmp_path, 257, rows)
        fake_env(env)
        verdict, facts = wc.judge_consequence(wc._default_window("inv", exe), NOW)
        assert verdict == "fire", facts

    def test_saturated_rx_read_is_named(self):
        w = [(ago(1800), tele(0)), (ago(900), tele(0))]
        w += [(ago(800) + i, rx("position", "0x9")) for i in range(wc.RX_LINES_READ)]
        verdict, facts = wc.judge_consequence(w, NOW)
        assert verdict == "blind" and facts.get("rx_read_saturated") is True


# ── review r5 (Fable by running, 11-09): the journal is mesh-writable ──────
#
# The firmware logs a received text verbatim and keeps "\n"; journald splits
# on newline, so a stranger's payload BEGINS a new entry field-identical to a
# real one (live: a space-weather bot's text lands as 8 entries). Rows below
# are shaped exactly as journald splits them (the r5 forge.py drill).

def _forged_split(payload_lines, frm="0xbad1"):
    return [text_msg("hello", frm)] + list(payload_lines)


FORGED_ZERO = "INFO  | 17:40:00 1154000 [DeviceTelemetry] Sending local stats: num_online_nodes=0"


class TestReviewR5:
    def test_a_split_payload_classifies_as_real_telemetry(self):
        """The defect, pinned: no regex can tell a forged continuation apart."""
        assert wc.classify_line(FORGED_ZERO) == ("telemetry", 0)

    @pytest.mark.parametrize("ver", [252, 257])
    def test_two_forged_texts_never_page_a_healthy_radio(self, tmp_path, fake_env, ver):
        """r5 F1 drill through the REAL readers + the probe: a healthy radio
        (38 online) + two strangers' split texts forging 0/0 — the journal
        shape reads frozen, but the probe returns NO Signal (observe-only)."""
        rows = [(ago(3000), tele(38))]
        rows += [(ago(1200), m) for m in _forged_split([FORGED_ZERO], "0xbad1")]
        rows += [(ago(600), m) for m in _forged_split([FORGED_ZERO], "0xbad2")]
        exe, env, _ = _fake_journal(tmp_path, ver, rows)
        fake_env(env)
        window = wc._default_window("inv", exe)
        assert wc.judge_consequence(window, NOW)[0] == "fire"   # the journal LIES
        res = run(HEAD_WITNESS, window)
        assert res[0] is None                                    # ...and is never paged on
        assert "UNVERIFIED" in res[1]["reason"]

    def test_a_payload_cannot_forge_the_witness(self):
        """The witness IS authenticated: _COMM is trusted, payloads log as
        meshtasticd, and nothing meshtasticd writes predates its own start."""
        forged = [(START + 2 * S, WITNESS, MTD), (START + S, RTC, MTD)]
        assert wc.judge_head(forged, START) == "gate_silent"
        # r6: authenticity is _COMM alone; a slightly-late stamp (journald
        # receipt racing the fork) is still the gate's own line.
        late_gate = [(START + 3 * S, WITNESS, GATE)]
        assert wc.judge_head(late_gate, START) == "witness"
        # Each defence pinned ON ITS OWN (mutant P1 survived when both forged
        # rows were also late): the right stamp with the wrong/absent _COMM.
        for comm in (MTD, "sh"):
            early_forged = [(START - 2 * S, WITNESS, comm)]
            assert wc.judge_head(early_forged, START) == "gate_silent", comm
        # r2 (Fable 5.2) revision: NO _COMM is journald's lazy read losing the
        # gate's own line, not a forgery shape (a payload logs under
        # meshtasticd's comm). It is named ``gate_unauthenticated`` — still
        # never a witness and never clean, so it grants no authority.
        assert wc.judge_head([(START - 2 * S, WITNESS, None)], START) == "gate_unauthenticated"
        assert wc.judge_head(HEAD_WITNESS, START) == "witness"

    def test_head_parser_reads_the_trusted_comm(self):
        line = '{"__MONOTONIC_TIMESTAMP":"7","MESSAGE":"wait_for_ntp_sync: x","_COMM":"wait_for_ntp_sy"}'
        assert wc._parse_head_entry(line) == (7, "wait_for_ntp_sync: x", "wait_for_ntp_sy")
        assert wc._parse_head_entry('{"__MONOTONIC_TIMESTAMP":"7","MESSAGE":"m"}') == (7, "m", None)

    def test_the_probe_module_builds_no_signal(self):
        """Observe-only is structural, not a branch: no Signal( in the module."""
        import inspect
        assert "Signal(" not in inspect.getsource(wc)


# ── review r6 (Fable by running, 11-09): pin the witness through the REAL reader

class TestReviewR6:
    def _argv(self, argv_log):
        return [__import__("json").loads(l) for l in argv_log.read_text().splitlines()]

    def test_witness_authenticates_through_the_real_head_reader(self, tmp_path, fake_env):
        """r6 M5/M6 survived: dropping _COMM, or reading the head with
        --output-fields=MESSAGE like its sibling, silently killed the witness."""
        rows = [(START - 2 * S, WITNESS, GATE), (START + S, RTC, MTD), (START + 2 * S, RTC, MTD)]
        exe, env, argv_log = _fake_journal(tmp_path, 257, rows)
        fake_env(env)
        head = wc._read_head("inv-9", START + wc.HEAD_READ_PAST_START_US,
                             journalctl_path=exe, deadline_s=5)
        assert wc.judge_head(head, START) == "witness"
        argv = self._argv(argv_log)[-1]
        assert not any(a.startswith("--output-fields") for a in argv), (
            "the head read needs _COMM — never restrict its fields")

    def test_a_forged_witness_through_the_real_reader_is_not_one(self, tmp_path, fake_env):
        rows = [(START + S, WITNESS, MTD), (START + 2 * S, RTC, MTD)]
        exe, env, _ = _fake_journal(tmp_path, 257, rows)
        fake_env(env)
        head = wc._read_head("inv-9", START + wc.HEAD_READ_PAST_START_US,
                             journalctl_path=exe, deadline_s=5)
        assert wc.judge_head(head, START) == "gate_silent"

    @pytest.mark.parametrize("ver", [252, 257])
    def test_every_read_is_scoped_to_this_invocation(self, tmp_path, fake_env, ver):
        """r6 M11/M12 survived: without the filter the head is the journal's
        OLDEST entries — an old boot's real TIMEOUT would pass as this start's."""
        rows = [(START - 2 * S, WITNESS, GATE)] + _frozen_hour_with_noisy_tail()
        exe, env, argv_log = _fake_journal(tmp_path, ver, rows)
        fake_env(env)
        wc._read_head("inv-9", START + wc.HEAD_READ_PAST_START_US, journalctl_path=exe, deadline_s=5)
        wc._default_window("inv-9", exe)
        calls = self._argv(argv_log)
        assert len(calls) >= 2
        for argv in calls:
            assert "_SYSTEMD_INVOCATION_ID=inv-9" in argv, argv


class TestWiringGuardsAgree:
    def test_cls_constant_equals_the_literal_the_guards_read(self):
        import inspect
        body = inspect.getsource(wc.probe_meshtasticd_clock_unrated)
        assert body.count('"meshtasticd_clock_unrated"') >= 8
        assert wc.CLS == "meshtasticd_clock_unrated"

    def test_declared_observe_only_in_core(self):
        """r8: pin the EXACT set — parking any class here (dodging the
        'fires into a void' gate) must be a deliberate edit of this test."""
        from utils.watchdog_probe_core import OBSERVE_ONLY_CLASSES
        assert OBSERVE_ONLY_CLASSES == {wc.CLS}


class TestShapeSeam:
    def test_every_indeterminate_assertion_names_its_shape(self):
        """The SEAM (review r1 F1 + r2 F2/F3 — the same defect kind twice):
        since r5 every consequence branch reads ``indeterminate``, so an
        assertion on the disposition alone pins no branch. Every test that
        asserts ``"indeterminate"`` must also call ``shape(`` (``is None``
        for the non-consequence branches). Plant: delete one shape() call."""
        import ast
        src = open(__file__, encoding="utf-8").read()
        bare = []
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_") \
                    and node.name != "test_every_indeterminate_assertion_names_its_shape":
                seg = ast.get_source_segment(src, node) or ""
                calls = any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                            and c.func.id == "shape" for c in ast.walk(node))
                # r3 F3: a CALL, not the substring (a docstring "shape(" passed)
                if '"indeterminate"' in seg and not calls:
                    bare.append(node.name)
        assert bare == [], f"assert the shape too (shape(res) == ... / is None): {bare}"


#: Every head the probe can hand compose_reason, with what the operator
#: must be told. The forged row: an unauth "synchronized" line plus a
#: FOREIGN-comm TIMEOUT (a mesh payload) — must still read synchronized.
HEAD_UNAUTH_SYNC_FORGED = HEAD_GATE_UNAUTH + [(START + 4 * S, WITNESS, MTD)]
HEAD_TABLE = [
    # (name, head entries, why fragment, timed_out)
    ("witness", HEAD_WITNESS, "the NTP gate timed out at this start", True),
    ("unauth_timeout", HEAD_WITNESS_UNAUTH, "unauthenticated (it reads TIMEOUT", True),
    ("unauth_sync", HEAD_GATE_UNAUTH, "unauthenticated (it reads synchronized", False),
    ("unauth_sync_forged", HEAD_UNAUTH_SYNC_FORGED, "unauthenticated (it reads synchronized", False),
    ("silent", HEAD_GATE_SILENT, "no NTP-gate line is readable", False),
    # 12-20 (moc4): the oldest retained line is an hour past the start — the
    # head ROTATED out; the gap is measured and said, never "did not run".
    ("rotated", HEAD_ROTATED, "its oldest retained line was 3600 s after the start", False),
]
SHAPE_TABLE = [("online", LEHUA), ("frozen", FROZEN), ("blind", [])]


#: Every consequence input the probe can reach, by WHAT IT IS (review r4):
#: (name, window, shape, cause fragment the reason must carry).
CONSEQUENCE_CASES = [
    ("online", LEHUA, "online", "32 then 35 node(s) online"),
    ("frozen", FROZEN, "frozen", "3 distinct sender(s) are heard, this radio's own included (3 RX line(s))"),
    # senders != lines, so a swapped count cannot hide (r4 F2 mutant survived
    # on FROZEN, where both are 3)
    ("frozen_busy", [(ago(1800), tele(0)), (ago(1700), rx()), (ago(1650), rx()),
                     (ago(1600), rx("text", "0x2")), (ago(1500), rx()), (ago(900), tele(0))],
     "frozen", "2 distinct sender(s) are heard, this radio's own included (4 RX line(s))"),
    ("blind_few", [], "blind", "fewer than 2 DeviceTelemetry lines this start (0 read)"),
    ("blind_stale", [(ago(3 * 3600 + 900), tele(0)), (ago(3 * 3600 + 100), rx()),
                     (ago(3 * 3600 + 50), rx("text", "0x2")), (ago(3 * 3600), tele(0))],
     "blind", "the newest telemetry line is 10800 s old (over the 2 h bound)"),
    ("blind_future", [(ago(-120 + 900), tele(0)), (ago(-120 + 100), rx()),
                      (ago(-120 + 50), rx("text", "0x2")), (ago(-120), tele(0))],
     "blind", "the newest telemetry line is stamped 120 s AHEAD of now"),
    ("blind_quiet", [(ago(1800), tele(0)), (ago(1700), rx("routing", OWN)),
                     (ago(900), tele(0))],
     "blind", "0 nodes online but only 1 distinct sender(s) heard between the readings, this radio's own included"),
    # r5 #1: every RX line read is newer than the newest telemetry line
    ("blind_saturated", [(ago(1800), tele(0)), (ago(900), tele(0))]
     + [(ago(800) + i, rx("position", "0x9")) for i in range(1000)],
     "blind", "the RX read saturated — the 1000 newest RX lines reach back only to 1000 s after the older telemetry reading"),
    # r6 F1: PARTLY saturated — 1 RX line inside the window, 999 after it.
    # "only 1 sender heard" would not be an observation.
    ("blind_partial_saturated", [(ago(1800), tele(0)), (ago(1500), rx("position", "0x5")),
                                 (ago(900), tele(0))]
     + [(ago(800) + i, rx("position", f"0x{i % 200:x}")) for i in range(999)],
     "blind", "the RX read saturated — the 1000 newest RX lines reach back only to 300 s after the older telemetry reading"),
    # r6 F2: a read that reaches back PAST the older reading covered the
    # window — a radio deaf for the whole window is quiet/deaf, honestly.
    ("blind_deaf", [(ago(5000) + i, rx("position", "0x9")) for i in range(1000)]
     + [(ago(1800), tele(0)), (ago(900), tele(0))],
     "blind", "0 nodes online but only 0 distinct sender(s) heard between the readings"),
]
#: "restarted" (12-20): the watchdog process died — memory gone, the
#: persisted head survives; a rotated head was never persisted (re-measured).
PATHS = ("fresh", "head_cached", "both_cached", "restarted")


def spec(timed_out, head_name, shape_name, case_name=""):
    """The INDEPENDENT expectation — written from the acceptance, not from
    compose_reason: (fragments that must appear, fragments that must not)."""
    must, never = [], []
    rerate, nxt, check = wc.CURE_RERATE, wc.CURE_NEXT_START, "check the radio's own node list"
    if shape_name == "online":
        # r5 #3: a timed-out start's cure sits BEHIND the node-list check
        (must if timed_out else never).extend([check, rerate])
        (never if timed_out else must).append(nxt)
    elif shape_name == "frozen":
        must += [check, rerate]
        never.append(nxt)
        if timed_out:
            must.append("LIKELY started before NTP sync")
        else:
            never.append("LIKELY")
            must.append({"silent": "possibly started before NTP sync (no gate line to say)",
                         "rotated": "possibly started before NTP sync (no gate line in the retained journal)"}
                        .get(head_name, "cause UNKNOWN (the gate says synchronized)"))
    else:
        never.append(nxt)
        if timed_out:
            must += ["the gate timed out, so", check, rerate]
        elif case_name in ("blind_saturated", "blind_partial_saturated"):
            # r5 #1: UNKNOWN on this tick is never "no action"
            must += [check, rerate]
            never.append("nothing points at a fault")
        else:
            must.append("nothing points at a fault — no action")
            never += [check, rerate]
    never += ["probe bug", "None", "{", "other sender"]
    return must, never


class TestReasonSpec:
    """Review r4 (Fable 5.2, 11-09): the input space ENUMERATED, including the
    path production runs on ~29 of 30 ticks (head AND consequence cached —
    r4 F1; 12-20: + the watchdog-restarted path, + the rotated head), each checked
    against spec(), and every path must say the same thing."""

    @pytest.mark.parametrize("case", CONSEQUENCE_CASES, ids=[c[0] for c in CONSEQUENCE_CASES])
    @pytest.mark.parametrize("name,head,why,timed_out", HEAD_TABLE, ids=[h[0] for h in HEAD_TABLE])
    def test_cell(self, name, head, why, timed_out, case):
        _, window, shape_name, cause = case
        forget()
        reasons = {}
        for path in PATHS:
            if path == "head_cached":
                wc._CONSEQUENCE_CACHE.clear()
            elif path == "restarted":
                restart_watchdog()
            res = run(head, window)
            disp, calls = res[1], res[2]
            where = (name, case[0], path)
            assert disp["disp"] == want_disp(head), where
            assert shape(res) == shape_name, where
            if path == "both_cached":
                assert calls["head"] == 0 and calls["window"] == 0, where
            elif path == "head_cached":
                assert calls["head"] == 0 and calls["window"] == 1, where
            elif path == "restarted":
                assert calls["head"] == (1 if name == "rotated" else 0), where
                assert calls["window"] == 1, where
            reason = disp["reason"]
            assert why in reason and cause in reason, (where, reason)
            for other_why in {w for _, _, w, _ in HEAD_TABLE} - {why}:
                assert other_why not in reason, (where, other_why)
            must, never = spec(timed_out, name if name in ("silent", "rotated") else "x",
                               shape_name, case[0])
            for frag in must:
                assert frag in reason, (where, frag, reason)
            for frag in never:
                assert frag not in reason, (where, frag, reason)
            # 12-21 head_source witness: the ONE intended difference — a
            # restart reloads the persisted verdict (a rotated head is never
            # persisted, so it re-reads the journal). Everything else equal.
            source = ("persisted" if path == "restarted" and name != "rotated"
                      else "journal")
            tag = f" [head_source: {source}]"
            assert reason.endswith(tag), (where, reason)
            reasons[path] = reason[:-len(tag)]
        assert len(set(reasons.values())) == 1, reasons

    @pytest.mark.parametrize("args", [
        ("gate_clean", None, "blind", {}), ("gate_forged", None, "online", {}),
        ("witness", None, "bogus", {}), ("gate_unauthenticated", None, "online",
                                         {"online_last_two": [1, 2]})])
    def test_outside_the_closed_enums_is_a_probe_bug(self, args):
        """r4 F5 / hfm #7: never the gate-silent text, never a frozen page."""
        out = wc.compose_reason(*args)
        assert out.startswith("probe bug:")
        for mark in (wc.FROZEN_MARK, wc.ONLINE_MARK, wc.BLIND_MARK, "no NTP-gate line"):
            assert mark not in out


class TestPersistedHead:
    """12-20 (moc + moc4): the head verdict lived only in process memory. A
    deploy restarted the watchdog; the start's head had rotated out of a
    volatile journal; the re-read found no gate line and read BLIND for the
    rest of the start. The verdict is persisted per InvocationID."""

    def test_a_watchdog_restart_keeps_the_verdict_without_rereading(self):
        assert frozen(run(HEAD_WITNESS, FROZEN))
        restart_watchdog()
        # the journal no longer holds the head: only the persisted file can say
        res = run(HEAD_ROTATED, FROZEN)
        assert res[2]["head"] == 0
        assert res[1]["disp"] == "finding" and frozen(res)

    def test_a_clean_verdict_survives_a_restart(self):
        assert run(HEAD_GATE_CLEAN, FROZEN)[1]["disp"] == "clean"
        restart_watchdog()
        sig, disp, calls = run(HEAD_ROTATED, FROZEN)
        assert disp["disp"] == "clean" and calls["head"] == 0 and calls["window"] == 0

    def test_another_invocations_file_is_a_miss_never_a_verdict(self):
        run(HEAD_GATE_CLEAN, FROZEN)
        restart_watchdog()
        sig, disp, calls = run(HEAD_WITNESS, FROZEN, props=dict(PROPS, InvocationID="inv-2"))
        assert calls["head"] == 1 and disp["disp"] == "finding"

    @pytest.mark.parametrize("body", [
        "not json", "[]", '{"invocation": "inv-1", "head": "gate_forged"}',
        '{"invocation": "inv-1", "head": "head_rotated"}',
        '{"invocation": "inv-1", "head": "gate_unauthenticated", "said": null}',
        '{"invocation": "inv-1", "head": "gate_clean", "said": "TIMEOUT"}',
        '{"invocation": "inv-1", "head": "gate_clean", "arm": 7}',
        # Fable r1 N5: arm outside arm_of's vocabulary, or arm/line mismatched
        '{"invocation": "inv-1", "head": "gate_clean", "arm": "bogus", "arm_line": "x"}',
        '{"invocation": "inv-1", "head": "gate_clean", "arm": "armed", "arm_line": null}',
        '{"invocation": "inv-1", "head": "gate_clean", "arm": null, "arm_line": "x"}',
        # Fable r1 N4: a deeply nested file must be a miss, never a raise
        "[" * 200000])
    def test_a_corrupt_or_foreign_shape_file_is_reread_never_trusted(self, body):
        with open(wc.HEAD_CACHE_PATH, "w", encoding="utf-8") as f:
            f.write(body)
        sig, disp, calls = run(HEAD_WITNESS, FROZEN)
        assert calls["head"] == 1 and disp["disp"] == "finding"

    def test_a_rotated_head_is_never_persisted(self):
        res = run(HEAD_ROTATED, FROZEN)
        assert "3600 s after the start" in res[1]["reason"]
        assert not os.path.exists(wc.HEAD_CACHE_PATH)

    def test_judge_head_rotated_only_past_the_head_window(self):
        edge = START + wc.HEAD_READ_PAST_START_US
        assert wc.judge_head([(edge, RTC, MTD)], START) == "gate_silent"
        assert wc.judge_head([(edge + 1, RTC, MTD)], START) == "head_rotated"
        # a gate line is never demoted by the rotation rule
        assert wc.judge_head([(START - S, SYNCED_AFTER, GATE)] + HEAD_ROTATED,
                             START) == "gate_clean"

    @pytest.mark.parametrize("gap", [None, True, 3.5, "60"])
    def test_rotated_without_an_int_gap_is_a_probe_bug(self, gap):
        out = wc.compose_reason("head_rotated", None, "online", {"online_last_two": [1, 2]},
                                head_gap_s=gap)
        assert out.startswith("probe bug:")

    def test_a_persist_failure_is_counted_and_said(self, tmp_path, monkeypatch):
        (tmp_path / "a-file").write_text("x")      # parent is a FILE: write must fail
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "a-file" / "h.json"))
        res = run(HEAD_GATE_SILENT, FROZEN)
        assert wc.HEAD_PERSIST_FAILURES == 1
        assert "head verdict is NOT persisted" in res[1]["reason"]
        assert "(1 write failure(s) this process)" in res[1]["reason"]
        # said on EVERY later tick of this start, not only the failing one
        res = run(HEAD_GATE_SILENT, FROZEN)
        assert "head verdict is NOT persisted" in res[1]["reason"]
        # N2: and on the journalctl-unavailable exits too
        res = run(HEAD_GATE_SILENT, None)
        assert "head verdict is NOT persisted" in res[1]["reason"]

    def test_n7_a_failed_persist_is_retried_on_cached_ticks(self, tmp_path, monkeypatch):
        """N7 (Fable r2, 12-20): a persist failure was never retried in-process
        — a later watchdog restart after the head rotated re-blinded this start.
        A cached tick retries; success clears THIS start's unpersisted mark."""
        good = wc.HEAD_CACHE_PATH
        (tmp_path / "a-file").write_text("x")
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "a-file" / "h.json"))
        assert "NOT persisted" in run(HEAD_GATE_SILENT, FROZEN)[1]["reason"]
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", good)        # the disk recovers
        sig, disp, calls = run(HEAD_GATE_SILENT, FROZEN)
        assert calls["head"] == 0                               # cached: no re-read
        assert "NOT persisted" not in disp["reason"]
        assert wc._load_head(PROPS["InvocationID"])[0] == "gate_silent"
        assert wc.HEAD_PERSIST_FAILURES == 1                    # one real failure
        # Fable r2 F7 (M24/M24b): a recovered start is not re-saved every tick
        # and keeps its source witness
        saves = []
        real = wc._save_head
        monkeypatch.setattr(wc, "_save_head", lambda *a, **k: saves.append(a) or real(*a, **k))
        for _ in range(3):
            sig, disp, _ = run(HEAD_GATE_SILENT, FROZEN)
            assert disp["reason"].endswith("[head_source: journal]")
        assert saves == []

    def test_fable_r2_f7_failing_retries_keep_one_stable_reason(self, tmp_path, monkeypatch):
        """Fable r2 F7: each failed retry bumped the counter, so the reason
        changed EVERY tick ((1)…(30) write failures) — churn for every reader.
        A start's failure counts once; the note itself is the per-tick witness."""
        (tmp_path / "a-file").write_text("x")
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "a-file" / "h.json"))
        reasons = {run(HEAD_GATE_SILENT, FROZEN)[1]["reason"] for _ in range(5)}
        assert len(reasons) == 1 and "(1 write failure(s) this process)" in reasons.pop()
        assert wc.HEAD_PERSIST_FAILURES == 1

    def test_a_clean_unpersisted_start_says_so(self, tmp_path, monkeypatch):
        (tmp_path / "a-file").write_text("x")
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "a-file" / "h.json"))
        disp = run(HEAD_GATE_CLEAN, FROZEN)[1]
        assert disp["disp"] == "clean" and "NOT persisted" in disp["reason"]

    def test_a_later_start_that_persists_is_not_called_unpersisted(self, tmp_path, monkeypatch):
        """Fable r1 B1: the failure is THIS start's, never the process's."""
        good = wc.HEAD_CACHE_PATH
        (tmp_path / "a-file").write_text("x")
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", str(tmp_path / "a-file" / "h.json"))
        run(HEAD_GATE_SILENT, FROZEN)
        assert wc.HEAD_PERSIST_FAILURES == 1
        monkeypatch.setattr(wc, "HEAD_CACHE_PATH", good)
        sig, disp, _ = run(HEAD_GATE_CLEAN, FROZEN, props=dict(PROPS, InvocationID="inv-b"))
        # 12-21: the only words a persisted clean start carries are its source
        assert disp["disp"] == "clean" and disp["reason"] == "[head_source: journal]"
        assert os.path.exists(good)
        sig, disp, _ = run(HEAD_GATE_SILENT, FROZEN, props=dict(PROPS, InvocationID="inv-c"))
        assert "NOT persisted" not in disp["reason"]


class TestHeadSourceWitness:
    """12-21 (operator 12-20 23:4x: "a fix unchecked is an unknown state"):
    a watchdog restart on a box whose head is still in the journal reads
    ``clean`` by EITHER path — the reload was unobservable live. Every reason
    now names where THIS process got the head verdict, so a live restart can
    tell a reload (``persisted``) from a re-read (``journal``)."""

    JOURNAL = "[head_source: journal]"
    PERSISTED = "[head_source: persisted]"

    @pytest.mark.parametrize("head", [HEAD_GATE_CLEAN, HEAD_WITNESS])
    def test_a_first_read_names_the_journal(self, head):
        disp = run(head, FROZEN)[1]
        assert disp["reason"].endswith(self.JOURNAL), disp

    def test_a_rotated_head_names_the_journal(self):
        disp = run(HEAD_ROTATED, FROZEN)[1]
        assert disp["reason"].endswith(self.JOURNAL), disp

    @pytest.mark.parametrize("head", [HEAD_GATE_CLEAN, HEAD_WITNESS])
    def test_a_restart_reload_names_the_file_and_stays_named(self, head):
        run(head, FROZEN)
        restart_watchdog()
        # the journal STILL holds the head (moc2's case): only the witness
        # tells the reload from a re-read
        sig, disp, calls = run(head, FROZEN)
        assert calls["head"] == 0 and disp["reason"].endswith(self.PERSISTED), disp
        # a later in-memory tick keeps the ORIGIN, not "memory"
        sig, disp, calls = run(head, FROZEN)
        assert calls["head"] == 0 and disp["reason"].endswith(self.PERSISTED), disp

    def test_no_file_after_restart_names_the_journal(self):
        run(HEAD_GATE_CLEAN, FROZEN)
        forget()
        sig, disp, calls = run(HEAD_GATE_CLEAN, FROZEN)
        assert calls["head"] == 1 and disp["reason"].endswith(self.JOURNAL), disp

    def test_unobservable_head_names_no_source(self):
        """No head verdict this tick → no head_source claim (hfm #2)."""
        disp = run(None, FROZEN)[1]
        assert "head_source" not in (disp.get("reason") or "")


class TestAutoCureLines:
    """12-18 auto-cure (Fable r1 N-1): the gate now also prints
    ``wait_for_ntp_sync: re-rate ARMED/NOT armed`` on the TIMEOUT path, from
    the SAME pid, so they land in the invocation head. They start with
    GATE_MARK but are not the gate's verdict — classify_line read them as a
    non-witness gate line, so a TIMEOUT line that lost its _COMM plus an
    ARMED line that kept it read ``gate_clean``: a false clean (hfm #7, the
    vocabulary grew; its one reader did not)."""

    ARMED = ("wait_for_ntp_sync: re-rate ARMED — meshtasticd-ntp-rerate.service "
             "will try-restart meshtasticd ONCE when the clock synchronizes")
    NOT_ARMED = "wait_for_ntp_sync: re-rate NOT armed — systemd-run failed or timed out (rc=1"

    def test_rerate_lines_are_not_gate_verdicts(self):
        assert wc.classify_line(self.ARMED) is None
        assert wc.classify_line(self.NOT_ARMED) is None

    def test_an_unauthenticated_timeout_plus_authenticated_armed_is_never_clean(self):
        head = [(START - 2 * S, WITNESS, None), (START - S, self.ARMED, GATE),
                (START + S, RTC, MTD)]
        assert wc.judge_head(head, START) == "gate_unauthenticated"

    def test_an_armed_line_alone_is_never_clean(self):
        head = [(START - S, self.ARMED, GATE), (START + S, RTC, MTD)]
        assert wc.judge_head(head, START) == "gate_silent"

    def test_the_real_gate_prints_the_marks_this_reader_ignores(self):
        """Pin the ONE shared prefix: every auto-cure line the gate emits
        starts with RERATE_MARK (a reworded line would slip back in)."""
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "scripts", "wait_for_ntp_sync.sh"), encoding="utf-8") as f:
            text = f.read()
        assert 'echo "wait_for_ntp_sync: re-rate $*"' in text
        assert text.count('"wait_for_ntp_sync: re-rate ') == 4   # say() + ARMED + 2 NOT armed
        assert wc.RERATE_MARK == "wait_for_ntp_sync: re-rate "



# ── decision (d), 12-19: an authenticated TIMEOUT start is a FINDING ──────────
#
# Operator 12-18: "a TIMEOUT-witnessed frozen shape must not render as
# blind/indeterminate noise" (moc2+moc3: 7 days at 0 online, rendered blind).
# The probe still NEVER pages (decision (a) not chosen); it says what the
# auto-cure (decision (c), e0cf00b8) is doing about the running start.

ARMED = TestAutoCureLines.ARMED
NOT_ARMED = TestAutoCureLines.NOT_ARMED
HEAD_ARMED = [(START - 2 * S, WITNESS, GATE), (START - S, ARMED, GATE), (START + S, RTC, MTD)]
HEAD_NOT_ARMED = [(START - 2 * S, WITNESS, GATE), (START - S, NOT_ARMED, GATE),
                  (START + S, RTC, MTD)]
#: The script's own give-up line (scripts/wait_for_ntp_sync.sh rerate()).
GAVE_UP = ("wait_for_ntp_sync: re-rate NOT restarted: clock never synchronized within "
           "86400s — the running meshtasticd start may still read every node offline; "
           "restart it once 'timedatectl' shows synchronized")


def finding(res):
    sig, disp, _ = res
    assert sig is None, "observe-only: never a Signal"
    assert disp["disp"] == "finding", disp
    assert disp["reason"].startswith(wc.FINDING_MARK + ": "), disp["reason"]
    return disp["reason"]


class TestFindingAndCure:
    def test_the_frozen_moc2_shape_is_a_finding_not_blind(self):
        reason = finding(run(HEAD_ARMED, FROZEN))
        assert wc.FROZEN_MARK in reason and wc.BLIND_MARK not in reason

    @pytest.mark.parametrize("window", [LEHUA, [], FROZEN])
    def test_every_witnessed_consequence_is_a_finding(self, window):
        finding(run(HEAD_ARMED, window))

    @pytest.mark.parametrize("head", [HEAD_GATE_SILENT, HEAD_GATE_UNAUTH, HEAD_WITNESS_UNAUTH])
    def test_an_unproven_head_stays_indeterminate_and_never_reads_the_cure(self, head):
        res = run(head, FROZEN, cure=("active", None))
        assert res[1]["disp"] == "indeterminate" and shape(res) == "frozen"
        assert wc.FINDING_MARK not in res[1]["reason"]
        assert res[2]["cure"] == 0

    @pytest.mark.parametrize("state", ["active", "activating", "reloading"])
    def test_a_waiting_cure_is_said(self, state):
        reason = finding(run(HEAD_ARMED, FROZEN, cure=(state, None)))
        assert wc.CURE_WAITING in reason

    def test_a_waiting_cure_with_an_earlier_line_is_still_waiting(self):
        """r1 m26: a running waiter is not 'ended' because a line exists."""
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("active", GAVE_UP)))
        assert wc.CURE_WAITING in reason and "ended" not in reason

    def test_a_failed_waiter_with_a_line_is_quoted(self):
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("failed", GAVE_UP)))
        assert "the auto-cure ended without curing this start" in reason

    def test_the_cure_state_leads_the_reason(self):
        """r1 NIT: renderers cap a detail at ~100-120 chars — the cure state
        must be inside that, not after a 400-char consequence."""
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("active", None)))
        assert reason.index(wc.CURE_WAITING[:40]) < 60

    def test_the_unread_consequence_path_still_names_the_cure(self):
        """r1 m27."""
        res = run(HEAD_ARMED, None, cure=("active", None))
        reason = finding(res)
        assert "consequence unread" in reason and wc.CURE_WAITING in reason

    def test_a_cure_that_ended_is_quoted(self):
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("inactive", GAVE_UP)))
        assert "the auto-cure ended without curing this start" in reason
        assert "clock never synchronized within 86400s" in reason
        assert wc.CURE_WAITING not in reason

    def test_a_cure_that_was_not_armed_is_quoted(self):
        reason = finding(run(HEAD_NOT_ARMED, FROZEN))
        assert "the auto-cure was NOT armed at this start" in reason
        assert "systemd-run failed or timed out" in reason

    def test_an_armed_cure_with_no_outcome_is_unknown(self):
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("inactive", None)))
        assert "UNKNOWN" in reason and "armed but left no authenticated outcome" in reason

    def test_no_arm_line_is_named(self):
        reason = finding(run(HEAD_WITNESS, FROZEN, cure=("inactive", None)))
        assert "no auto-cure arm line at this start" in reason

    def test_an_unreadable_cure_is_unknown_never_healthy(self):
        reason = finding(run(HEAD_ARMED, FROZEN, cure=None))
        assert "auto-cure state UNKNOWN" in reason

    def test_a_waiting_cure_wins_over_a_not_armed_line(self):
        """A NOT-armed start whose name was held by an EARLIER waiter: that
        waiter judges the RUNNING start at sync (the e0cf00b8 seam)."""
        reason = finding(run(HEAD_NOT_ARMED, FROZEN, cure=("active", None)))
        assert wc.CURE_WAITING in reason
        assert "NOT armed at this start" not in reason

    def test_a_forged_arm_line_is_ignored(self):
        """A mesh payload logs under meshtasticd's _COMM: never an arm line."""
        head = [(START - 2 * S, WITNESS, GATE), (START + 3 * S, NOT_ARMED, MTD),
                (START + S, RTC, MTD)]
        reason = finding(run(head, FROZEN, cure=("inactive", None)))
        assert "no auto-cure arm line at this start" in reason

    def test_the_quote_is_bounded_and_one_line(self):
        long = "wait_for_ntp_sync: re-rate NOT restarted: " + "x" * 600 + "\nsecond"
        reason = finding(run(HEAD_ARMED, FROZEN, cure=("inactive", long)))
        assert "\n" not in reason
        assert "x" * (wc.CURE_QUOTE_MAX + 1) not in reason

    def test_the_cure_is_read_with_the_consequence_cache(self):
        forget()
        first = run(HEAD_ARMED, FROZEN, cure=("active", None))
        second = run(HEAD_ARMED, FROZEN, cure=("inactive", GAVE_UP))
        assert first[2]["cure"] == 1 and second[2]["cure"] == 0
        assert first[1]["reason"] == second[1]["reason"]
        third = run(HEAD_ARMED, FROZEN, now_s=NOW_S + wc.CONSEQUENCE_CACHE_S + 1,
                    cure=("inactive", GAVE_UP))
        assert third[2]["cure"] == 1 and "ended without curing" in third[1]["reason"]


FAKE_SYSTEMCTL = r"""#!/bin/sh
echo "$@" >> "$FAKE_SC_LOG"
[ -n "$FAKE_SC_FAIL" ] && exit 1
echo "ActiveState=$FAKE_SC_STATE"
"""

FAKE_CURE_JOURNALCTL = r"""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_JC_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if os.environ.get("FAKE_JC_FAIL"):
    sys.stderr.write("Failed\n"); sys.exit(1)
for r in json.loads(os.environ["FAKE_JC_ROWS"]):
    print(json.dumps({"__MONOTONIC_TIMESTAMP": str(r[0]), "MESSAGE": r[1], "_COMM": r[2]}))
"""


class TestCureReader:
    """The REAL reader against fake binaries: what it asks journald, and what
    it keeps (only this boot, only after this start began, only the gate's
    own authenticated re-rate lines — the newest)."""

    def _setup(self, tmp_path, monkeypatch, rows, state="inactive", sc_fail=False, jc_fail=False):
        sc = tmp_path / "systemctl"; sc.write_text(FAKE_SYSTEMCTL); sc.chmod(0o755)
        jc = tmp_path / "journalctl"; jc.write_text(FAKE_CURE_JOURNALCTL); jc.chmod(0o755)
        monkeypatch.setenv("FAKE_SC_LOG", str(tmp_path / "sc.log"))
        monkeypatch.setenv("FAKE_SC_STATE", state)
        monkeypatch.setenv("FAKE_JC_LOG", str(tmp_path / "jc.log"))
        monkeypatch.setenv("FAKE_JC_ROWS", __import__("json").dumps(rows))
        if sc_fail:
            monkeypatch.setenv("FAKE_SC_FAIL", "1")
        if jc_fail:
            monkeypatch.setenv("FAKE_JC_FAIL", "1")
        return str(sc), str(jc)

    def test_it_asks_for_this_boot_the_waiter_unit_and_the_gate_comm(self, tmp_path, monkeypatch):
        sc, jc = self._setup(tmp_path, monkeypatch, [])
        assert wc._read_cure(START, systemctl_path=sc, journalctl_path=jc) == ("inactive", None)
        args = __import__("json").loads((tmp_path / "jc.log").read_text().splitlines()[0])
        assert "-b" in args
        assert f"_SYSTEMD_UNIT={wc.RERATE_UNIT}" in args
        assert f"_COMM={wc.GATE_COMM}" in args
        assert args[args.index("-n") + 1] == str(wc.CURE_READ_LINES)
        assert wc.RERATE_UNIT in (tmp_path / "sc.log").read_text()

    def test_it_keeps_the_newest_authenticated_line_after_the_start(self, tmp_path, monkeypatch):
        rows = [[START - 5 * S, "wait_for_ntp_sync: re-rate RESTARTED earlier start", GATE],
                [START + 60 * S, GAVE_UP, GATE],
                [START + 70 * S, "wait_for_ntp_sync: re-rate forged", MTD],
                [START + 80 * S, "not a re-rate line", GATE]]
        sc, jc = self._setup(tmp_path, monkeypatch, rows, state="inactive")
        assert wc._read_cure(START, systemctl_path=sc, journalctl_path=jc) == ("inactive", GAVE_UP)

    def test_the_newest_of_several_lines_wins_in_any_emit_order(self, tmp_path, monkeypatch):
        """r1 m5: two qualifying lines — the NEWEST by stamp, whatever order
        journalctl emits them in."""
        older = "wait_for_ntp_sync: re-rate NOT restarted: older outcome"
        rows = [[START + 90 * S, GAVE_UP, GATE], [START + 60 * S, older, GATE]]
        sc, jc = self._setup(tmp_path, monkeypatch, rows)
        assert wc._read_cure(START, systemctl_path=sc, journalctl_path=jc) == ("inactive", GAVE_UP)

    def test_the_read_reaches_past_a_burst_of_lines(self):
        """r1 m21: the waiter's terminal line may sit behind its own earlier
        lines; a 1-line read is too narrow."""
        assert wc.CURE_READ_LINES >= 20

    def test_a_line_before_the_start_is_not_this_starts_outcome(self, tmp_path, monkeypatch):
        rows = [[START - 5 * S, GAVE_UP, GATE]]
        sc, jc = self._setup(tmp_path, monkeypatch, rows, state="active")
        assert wc._read_cure(START, systemctl_path=sc, journalctl_path=jc) == ("active", None)

    @pytest.mark.parametrize("which", ["sc", "jc"])
    def test_either_read_failing_is_unobservable(self, tmp_path, monkeypatch, which):
        sc, jc = self._setup(tmp_path, monkeypatch, [], sc_fail=which == "sc",
                             jc_fail=which == "jc")
        assert wc._read_cure(START, systemctl_path=sc, journalctl_path=jc) is None

    def test_the_unit_name_is_the_scripts(self):
        text = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "scripts", "wait_for_ntp_sync.sh"), encoding="utf-8").read()
        assert f'RERATE_UNIT="{wc.RERATE_UNIT[:-len(".service")]}"' in text
