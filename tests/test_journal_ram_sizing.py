"""RAM-journal sizing gate (operator decision 2026-12-09).

The 96 drop-in (Storage=volatile) was installed unconditionally by update.sh.
At journald's default RuntimeMaxUse (10% of /run) the RAM journal holds an
ESTIMATED ~2 h and ~4.7 h on the two smallest-/run boxes, below the windows detectors read
(channel_feed_dark 7 h, drift 6 h). Operator: floor 7 h; raise the cap up to
a ceiling if that reaches the floor, else REFUSE and keep the SD journal.
The box's own journal headers give bytes/hour; nothing is extrapolated from
another box (two boxes measured 12-09: ~1.1 KB/entry vs ~0.55 KB/entry).
"""

import inspect
import re
from pathlib import Path

import pytest

from utils import journal_ram_sizing as jrs

H = 3600 * 1_000_000          # one hour in µs
NOW = 1_800_000_000 * 1_000_000
MIB = 1024 * 1024

HEADER = """\
File path: /var/log/journal/x/system@a.journal
State: ARCHIVED
Head realtime timestamp: Mon 2026-11-16 14:46:05 HST ({h1:x})
Tail realtime timestamp: Thu 2026-11-19 00:50:11 HST ({t1:x})
Entry objects: 102578
Disk usage: 56.7M

File path: /run/log/journal/x/system.journal
State: ONLINE
Head realtime timestamp: Wed 2026-12-09 17:09:08 HST ({h2:x})
Tail realtime timestamp: Wed 2026-12-09 21:00:00 HST ({t2:x})
Entry objects: 9000
Disk usage: 8.0M
"""


def test_header_parse_reads_span_and_bytes():
    txt = HEADER.format(h1=NOW - 90 * H, t1=NOW - 50 * H, h2=NOW - 4 * H, t2=NOW)
    files = jrs.parse_header(txt)
    assert files == [(NOW - 90 * H, NOW - 50 * H, int(56.7 * MIB)),
                     (NOW - 4 * H, NOW, 8 * MIB)]


def test_a_file_without_timestamps_is_skipped_not_guessed():
    files = jrs.parse_header("File path: /x.journal\nDisk usage: 8.0M\n")
    assert files == []


def test_bytes_per_hour_sums_concurrent_files():
    files = [(NOW - 10 * H, NOW, 100 * MIB), (NOW - 10 * H, NOW, 100 * MIB)]
    assert jrs.bytes_per_hour(files, NOW) == pytest.approx(20 * MIB)


def test_bytes_per_hour_ignores_stale_disk_era_files():
    files = [(NOW - 90 * H, NOW - 50 * H, 500 * MIB), (NOW - 4 * H, NOW, 8 * MIB)]
    assert jrs.bytes_per_hour(files, NOW) == pytest.approx(2 * MIB)


def test_bytes_per_hour_prorates_a_file_straddling_the_window():
    # 48 h file, half of it (48 MiB) inside the 24 h window → 2 MiB/h
    files = [(NOW - 48 * H, NOW, 96 * MIB)]
    assert jrs.bytes_per_hour(files, NOW) == pytest.approx(2 * MIB)


def test_bytes_per_hour_unobservable_is_none_not_zero():
    assert jrs.bytes_per_hour([], NOW) is None
    assert jrs.bytes_per_hour([(NOW - 90 * H, NOW - 50 * H, MIB)], NOW) is None
    assert jrs.bytes_per_hour([(NOW - 60_000_000, NOW, MIB)], NOW) is None  # < 10 min


def test_default_cap_is_journalds():
    assert jrs.default_cap(1000 * MIB) == 100 * MIB
    assert jrs.default_cap(100 * 1024 * MIB) == 4 * 1024 * MIB


def test_enough_at_default_installs_default():
    d = jrs.decide(run_bytes=1000 * MIB, bph=5 * MIB)     # 100 MiB / 5 = 20 h
    assert d.verb == "install-default"
    assert d.lookback_h == pytest.approx(100 / 5 * jrs.MARGIN)


def test_short_at_default_raises_cap_within_ceiling():
    # 84 MiB /run (the smallest box): default 8.4 MiB; floor 7 h at 2 MiB/h needs 17.5 MiB
    d = jrs.decide(run_bytes=84 * MIB, bph=2 * MIB)
    assert d.verb == "install-cap"
    need = jrs.MIN_LOOKBACK_H * 2 * MIB / jrs.MARGIN
    assert need <= d.cap_bytes <= jrs.CEILING_FRAC * 84 * MIB
    assert d.cap_bytes % MIB == 0
    assert d.lookback_h >= jrs.MIN_LOOKBACK_H


def test_beyond_the_ceiling_refuses_and_says_what_it_could_hold():
    d = jrs.decide(run_bytes=84 * MIB, bph=10 * MIB)
    assert d.verb == "refuse"
    assert d.lookback_h < jrs.MIN_LOOKBACK_H
    assert f"{jrs.MIN_LOOKBACK_H:g} h" in d.reason


def test_unmeasurable_is_unknown_never_install():
    assert jrs.decide(run_bytes=84 * MIB, bph=None).verb == "unknown"
    assert jrs.decide(run_bytes=None, bph=2 * MIB).verb == "unknown"
    assert jrs.decide(run_bytes=0, bph=2 * MIB).verb == "unknown"


def test_plan_line_is_one_verb_from_a_closed_set():
    for d in (jrs.decide(run_bytes=1000 * MIB, bph=5 * MIB),
              jrs.decide(run_bytes=84 * MIB, bph=2 * MIB),
              jrs.decide(run_bytes=84 * MIB, bph=10 * MIB),
              jrs.decide(run_bytes=None, bph=None)):
        line = d.plan_line()
        assert "\n" not in line
        assert line.split()[0] in jrs.VERBS


def test_the_floor_covers_the_detectors_journal_windows():
    """hfm #5: the floor and the windows it protects must not drift apart."""
    from utils.watchdog_probes_channel import probe_channel_feed_dark
    from utils.watchdog_probes_drift import probe_mqtt_root_drift
    dark = inspect.signature(probe_channel_feed_dark).parameters["dark_after_s"].default
    channel_h = int(dark // 3600) + 1          # the probe's own lookback rule
    drift = inspect.signature(probe_mqtt_root_drift).parameters["lookback"].default
    drift_h = int(re.fullmatch(r"(\d+)h", drift).group(1))
    assert jrs.MIN_LOOKBACK_H >= max(channel_h, drift_h)


def test_update_sh_handles_every_verb():
    """hfm #7: a closed enum needs a closed consumer."""
    sh = (Path(__file__).resolve().parent.parent / "scripts" / "update.sh").read_text()
    assert "utils.journal_ram_sizing plan" in sh
    block = sh[sh.index('JD_RAM_TMPL="$INSTALL_DIR'):sh.index("# Deploy the no-MPTCP")]
    labels = set()
    for m in re.finditer(r"^\s*([a-z|*-]+)\)\s*$", block, re.M):
        labels.update(m.group(1).split("|"))
    for verb in jrs.VERBS:
        assert verb in labels, f"update.sh has no branch for {verb}"


# ── the update.sh block itself, run per verb (temp dir, stubbed tools) ─────

import subprocess  # noqa: E402

_SH = Path(__file__).resolve().parent.parent / "scripts" / "update.sh"


def _block():
    src = _SH.read_text()
    start = src.index('JD_RAM_TMPL="$INSTALL_DIR')
    end = src.index("# Deploy the no-MPTCP")
    return src[start:end]


def _run_block(tmp_path, plan, *, have96=False, have97=False, tmpl=True):
    etc = tmp_path / "etc"
    etc.mkdir(exist_ok=True)
    inst = tmp_path / "inst"
    t = inst / "templates/systemd/journald.conf.d"
    t.mkdir(parents=True, exist_ok=True)
    tmpl_f = t / "96-meshforge-journal-volatile.conf"
    if tmpl:
        tmpl_f.write_text("[Journal]\nStorage=volatile\n")
    if have96:
        (etc / "96-meshforge-journal-volatile.conf").write_text("[Journal]\nStorage=volatile\n")
    if have97:
        (etc / "97-meshforge-journal-ram-cap.conf").write_text("[Journal]\nRuntimeMaxUse=99M\n")
    restarts = tmp_path / "restarts"
    body = (_block()
            .replace("/etc/systemd/journald.conf.d", str(etc))
            .replace('PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$INSTALL_DIR/src" '
                     'timeout 60 python3 -m utils.journal_ram_sizing plan',
                     'printf "%s" "$FAKE_PLAN"'))
    script = (f'set -e\nINSTALL_DIR="{inst}"\nGREEN=; YELLOW=; NC=\n'
              f'systemctl() {{ echo "$*" >> "{restarts}"; }}\n' + body)
    r = subprocess.run(["bash", "-c", script], env={"FAKE_PLAN": plan, "PATH": "/usr/bin:/bin"},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    n = len(restarts.read_text().splitlines()) if restarts.exists() else 0
    return etc, r.stdout, n


def test_block_install_default_places_96_and_drops_a_stale_97(tmp_path):
    etc, out, n = _run_block(tmp_path, "install-default - default cap 100 MiB holds ~16 h",
                             have97=True)
    assert (etc / "96-meshforge-journal-volatile.conf").exists()
    assert not (etc / "97-meshforge-journal-ram-cap.conf").exists()
    assert n == 1 and "holds ~16 h" in out


def test_block_install_cap_writes_the_cap_and_is_idempotent(tmp_path):
    plan = f"install-cap {18 * MIB} default 8 MiB holds only ~3.4 h"
    etc, _out, n = _run_block(tmp_path, plan)
    cap = (etc / "97-meshforge-journal-ram-cap.conf").read_text()
    assert "RuntimeMaxUse=18M" in cap
    assert n == 1
    _etc, out2, n2 = _run_block(tmp_path, plan)         # second run: no change
    assert n2 == 1 and "already current" in out2       # no extra restart


def test_block_refuse_reverts_a_ram_box_to_the_sd_journal(tmp_path):
    etc, out, n = _run_block(tmp_path, "refuse - even 21 MiB holds only ~2.1 h",
                             have96=True, have97=True)
    assert not (etc / "96-meshforge-journal-volatile.conf").exists()
    assert not (etc / "97-meshforge-journal-ram-cap.conf").exists()
    assert n == 1 and "SD card" in out


def test_block_refuse_on_a_disk_box_changes_nothing(tmp_path):
    etc, out, n = _run_block(tmp_path, "refuse - even 21 MiB holds only ~2.1 h")
    assert not any(etc.iterdir()) and n == 0 and "kept on the SD card" in out


def test_block_unknown_holds_prior_state(tmp_path):
    etc, out, n = _run_block(tmp_path, "unknown - journal write rate unmeasurable",
                             have96=True, have97=True)
    assert (etc / "96-meshforge-journal-volatile.conf").exists()
    assert (etc / "97-meshforge-journal-ram-cap.conf").exists()
    assert n == 0 and "UNKNOWN" in out


def test_block_garbage_plan_holds_prior_state(tmp_path):
    etc, out, n = _run_block(tmp_path, "Traceback (most recent call last):", have96=True)
    assert (etc / "96-meshforge-journal-volatile.conf").exists()
    assert n == 0 and "no verdict" in out


def test_block_withdrawn_template_removes_96_and_97(tmp_path):
    etc, _out, n = _run_block(tmp_path, "install-default - x", have96=True, have97=True,
                              tmpl=False)
    assert not any(etc.iterdir()) and n == 1
