"""scripts/power_capture.sh — the per-minute power/throttle record.

Origin (2026-12-09, measured on moc2): the ring-buffer trim ran on EVERY
sample once the log reached its cap, so each minute rewrote the whole
~1.1 MB file — ~1.6 GB/day of SD writes per box, on its own over the
1-2 GB/day per-box write budget. The record must still keep 14 days and
stay on disk (it is the evidence that survives a hard reset).

Seam: the script run the way cron runs it, with a scratch HOME and a fake
vcgencmd on PATH. Observed: the log's lines and its inode (same inode = not
rewritten).
"""
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "power_capture.sh"
MAX_LINES = 20160          # 14 days at one sample a minute (the script's cap)


def _fake_vcgencmd(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    f = bindir / "vcgencmd"
    f.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  get_throttled) echo throttled=0x0 ;;\n"
        "  measure_temp) echo temp=48.0\\'C ;;\n"
        "  pmic_read_adc) echo 'EXT5V_V volt(24)=5.06000000V' ;;\n"
        "esac\n"
    )
    f.chmod(0o755)


def _run(home: Path) -> subprocess.CompletedProcess:
    bindir = home / "bin"
    _fake_vcgencmd(bindir)
    env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin", "LC_ALL": "C"}
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True,
                          text=True, timeout=30)


def _seed(log: Path, n: int) -> None:
    log.write_text("".join(
        f"2026-11-25T00:{i % 60:02d}:00Z throttled=0x0 temp=47.0'C ext5v=5.05 seq={i}\n"
        for i in range(n)))


def _lines(log: Path) -> list:
    return log.read_text().splitlines()


def test_a_sample_at_the_cap_appends_without_rewriting_the_file(tmp_path):
    log = tmp_path / "power_history.log"
    _seed(log, MAX_LINES)
    inode = os.stat(log).st_ino

    r = _run(tmp_path)

    assert r.returncode == 0, r.stderr
    assert os.stat(log).st_ino == inode, "the whole log was rewritten for one sample"
    lines = _lines(log)
    assert len(lines) == MAX_LINES + 1
    assert lines[0].endswith("seq=0")
    assert lines[-1].startswith("20") and "throttled=0x0" in lines[-1]


def test_a_log_a_day_over_the_cap_is_trimmed_to_14_days_keeping_the_newest(tmp_path):
    log = tmp_path / "power_history.log"
    day = 1440
    _seed(log, MAX_LINES + day)          # this run's sample makes it a day + 1 over

    r = _run(tmp_path)

    assert r.returncode == 0, r.stderr
    lines = _lines(log)
    assert len(lines) == MAX_LINES
    assert lines[0].endswith(f"seq={day + 1}"), "the OLDEST lines must be the ones dropped"
    assert "throttled=0x0" in lines[-1] and "seq=" not in lines[-1], "this run's sample is kept"


def test_exactly_a_day_over_the_cap_is_not_yet_trimmed(tmp_path):
    # The boundary: a trim happens on the line AFTER a full day over, not at it.
    log = tmp_path / "power_history.log"
    _seed(log, MAX_LINES + 1440 - 1)      # this run's sample makes it exactly a day over
    inode = os.stat(log).st_ino
    assert _run(tmp_path).returncode == 0
    assert os.stat(log).st_ino == inode
    assert len(_lines(log)) == MAX_LINES + 1440


def test_a_trim_keeps_the_logs_permissions(tmp_path):
    # Fable r1 nit: mktemp + mv turned a 0644 log into 0600.
    log = tmp_path / "power_history.log"
    _seed(log, MAX_LINES + 1440)
    log.chmod(0o644)
    assert _run(tmp_path).returncode == 0
    assert len(_lines(log)) == MAX_LINES
    assert (log.stat().st_mode & 0o777) == 0o644


def test_overlapping_runs_at_the_trim_lose_no_sample(tmp_path):
    # Fable r1: 20 parallel runs at the trim point kept 3/20 new samples.
    log = tmp_path / "power_history.log"
    _seed(log, MAX_LINES + 1440)
    bindir = tmp_path / "bin"
    _fake_vcgencmd(bindir)
    env = {"HOME": str(tmp_path), "PATH": f"{bindir}:/usr/bin:/bin", "LC_ALL": "C"}
    procs = [subprocess.Popen(["bash", str(SCRIPT)], env=env) for _ in range(20)]
    for p in procs:
        assert p.wait(timeout=60) == 0
    new = [l for l in _lines(log) if "seq=" not in l]
    assert len(new) == 20, f"kept {len(new)}/20 new samples"


def test_the_log_never_holds_more_than_a_day_over_the_cap(tmp_path):
    # Bounded: however long it runs, the file stays within cap + one day.
    log = tmp_path / "power_history.log"
    _seed(log, MAX_LINES + 1440 - 3)
    for _ in range(6):
        assert _run(tmp_path).returncode == 0
        assert len(_lines(log)) <= MAX_LINES + 1440
