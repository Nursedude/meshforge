"""The brief's SD-wear guard holds against per-tick DURATION drift (REL-1 SD).

An active condition's detail is re-rendered every 30 s tick. ~20 producers
embed a live duration ("age=6m", "newest 3 min ago", "for 7 consecutive
ticks"); each tick's new number defeated the unchanged-skip and cost a
tmp+fsync+rename (one jbd2 commit) per tick for as long as the condition held.
Fixed at the ONE seam (the skip), not per producer: a rewrite caused only by
duration-shaped numbers waits until the file's content is
BRIEF_DURATION_REFRESH_S old. Every other change still writes the same tick.

Acceptance (stated before code, 2026-12-18): 7200 s of 30 s ticks with a
duration-only drift → at most 7200 / refresh + 1 writes (was 240); a
non-duration change writes on its tick; a future / malformed / missing
content stamp always writes; the file's "content as of" stamp is always the
time its whole text was rendered.
"""
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mini_dudeai import brief as B  # noqa: E402

T0 = 1_780_000_000.0


def _write_state(path, now, detail, subject="moc3", rule_count=1):
    state = {
        "last_tick_ts": now, "host": "TestBox", "rule_count": rule_count,
        "error_count": 0,
        "rules": {f"r::{subject}": {
            "rule_id": "r", "subject": subject, "currently_active": True,
            "last_detail": detail}},
    }
    with open(path, "w") as f:
        json.dump(state, f)


class _Paths:
    def __init__(self, tmp_path):
        self.state = str(tmp_path / "mini_dudeai_state.json")
        self.hist = str(tmp_path / "mini_dudeai_history.jsonl")
        self.out = str(tmp_path / "brief.md")


def _tick(p, now, detail, **kw):
    """One engine tick: state rewritten, brief re-rendered. True = written."""
    _write_state(p.state, now, detail, **kw)
    before = os.stat(p.out).st_mtime_ns if os.path.exists(p.out) else None
    text_before = open(p.out).read() if os.path.exists(p.out) else None
    B.write_brief(p.state, p.hist, p.out, now_ts=now)
    after_text = open(p.out).read()
    # mtime resolution can tie inside one test second — compare content too
    return (before is None or os.stat(p.out).st_mtime_ns != before
            or after_text != text_before)


def _stamp_in(path):
    for line in open(path).read().splitlines():
        if line.startswith(B.STAMP_PREFIX):
            return line[len(B.STAMP_PREFIX):len(B.STAMP_PREFIX) + 19]
    return None


def _label(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def test_duration_drift_is_bounded_over_two_hours(tmp_path):
    p = _Paths(tmp_path)
    writes = 0
    for i in range(240):                     # 7200 s of 30 s ticks
        now = T0 + 30 * i
        age_s = 600 + 30 * i                  # the producer's growing age
        detail = (f"age={age_s // 60}m (>10m threshold) · newest "
                  f"{age_s}s ago · held for {i + 2} consecutive ticks")
        writes += _tick(p, now, detail)
    bound = int(7200 / B.BRIEF_DURATION_REFRESH_S) + 1
    assert writes <= bound, f"{writes} writes > {bound} (240 = guard defeated)"
    assert writes >= 2, "durations must still refresh eventually"


def test_unchanged_text_at_contract_offsets_is_one_write(tmp_path):
    p = _Paths(tmp_path)
    detail = "router scout degraded: alaula: agent dark (stamped 12-18 13:05)"
    assert _tick(p, T0, detail)
    for off in (30, 600, 7200):
        assert not _tick(p, T0 + off, detail), f"rewrote at +{off}s"


def test_non_duration_change_writes_the_same_tick(tmp_path):
    p = _Paths(tmp_path)
    assert _tick(p, T0, "router scout degraded: moc2: agent dark")
    # a second device named — material, never held for the refresh window
    assert _tick(p, T0 + 30,
                 "router scout degraded: moc2: agent dark; moc3: agent dark")
    # a count that is not a duration — material
    assert _tick(p, T0 + 60,
                 "router scout degraded: moc2: agent dark; moc3: agent dark",
                 rule_count=2)


def test_skipped_file_keeps_its_own_render_stamp(tmp_path):
    """The header stays exactly true: everything in the file is as of it."""
    p = _Paths(tmp_path)
    _tick(p, T0, "newest 60s ago")
    _tick(p, T0 + 30, "newest 90s ago")           # held
    assert _stamp_in(p.out) == _label(T0)
    assert "newest 60s ago" in open(p.out).read()
    assert _tick(p, T0 + B.BRIEF_DURATION_REFRESH_S + 30,
                 f"newest {int(60 + B.BRIEF_DURATION_REFRESH_S + 30)}s ago")
    assert _stamp_in(p.out) == _label(T0 + B.BRIEF_DURATION_REFRESH_S + 30)


def test_future_content_stamp_writes(tmp_path):
    """Clock went backward: the existing content claims a later time than
    now — hfm #6. Never hold on a forged age; write and re-anchor."""
    p = _Paths(tmp_path)
    _tick(p, T0, "newest 60s ago")
    assert _tick(p, T0 - 3600, "newest 61s ago")
    assert _stamp_in(p.out) == _label(T0 - 3600)


def test_small_backward_clock_step_writes(tmp_path):
    """Fable r1 IMP-1: stamp_age's default 900 s forward slop read a stamp
    up to 15 min ahead as OK with a negative age → held up to 1500 s. Any
    stamp ahead of now is a clock artifact here."""
    for step in (60, 300, 899):
        p = _Paths(tmp_path / f"s{step}")
        os.makedirs(tmp_path / f"s{step}")
        _tick(p, T0, "newest 60s ago")
        assert _tick(p, T0 - step, "newest 61s ago"), f"held after -{step}s"
        assert _stamp_in(p.out) == _label(T0 - step)


def test_truncated_count_is_not_a_duration():
    """Fable r1 NIT-2: details are sliced with no ellipsis; a count cut after
    its noun's first letter must stay material."""
    m = B._mask_durations
    for a, b in [("KILLED 2 s", "KILLED 3 s"), ("lost 3 m", "lost 4 m"),
                 ("dark on 1 d", "dark on 2 d"),
                 ("x · lost 3 m\nnext", "x · lost 4 m\nnext")]:
        assert m(a) != m(b), (a, b)
    # a duration mid-line still masks
    assert m("newest 3 min ago") == m("newest 9 min ago")


def test_unparseable_content_stamp_writes(tmp_path):
    p = _Paths(tmp_path)
    _tick(p, T0, "newest 60s ago")
    text = open(p.out).read().replace(_label(T0), "9999-99-99 99:99:99")
    with open(p.out, "w") as f:
        f.write(text)
    assert _tick(p, T0 + 30, "newest 90s ago")


def test_missing_stamp_line_writes(tmp_path):
    p = _Paths(tmp_path)
    _tick(p, T0, "newest 60s ago")
    text = "\n".join(l for l in open(p.out).read().splitlines()
                     if not l.startswith(B.STAMP_PREFIX))
    with open(p.out, "w") as f:
        f.write(text)
    assert _tick(p, T0 + 30, "newest 90s ago")


def test_mask_durations_vocabulary():
    m = B._mask_durations
    drift = [
        ("age=5m (>10m threshold)", "age=6m (>10m threshold)"),
        ("newest 3 min ago", "newest 4 min ago"),
        ("last announced 1.5h ago", "last announced 1.6h ago"),
        ("tick was already 421s old", "tick was already 451s old"),
        ("for 7 consecutive ticks", "for 8 consecutive ticks"),
        ("12 ticks running", "13 ticks running"),
        ("newest 0.3d ago", "newest 0.4d ago"),
        ("eval · 2313h ago", "eval · 2314h ago"),
        ("took 15ms", "took 16ms"),
        ("silent 10 minutes", "silent 11 minutes"),
    ]
    for a, b in drift:
        assert m(a) == m(b), (a, b)
    material = [
        ("moc2: agent dark", "moc3: agent dark"),
        ("src_errors=0 this tick", "src_errors=1 this tick"),
        ("77 rules", "78 rules"),
        ("down 1.5Mbps", "down 2.5Mbps"),
        ("obstructed 0.76%", "obstructed 0.80%"),
        ("hash a3f9", "hash a4f9"),
        ("3 sources", "4 sources"),
        ("22/159 ratified", "23/159 ratified"),
    ]
    for a, b in material:
        assert m(a) != m(b), (a, b)
