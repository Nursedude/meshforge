"""SDR Phase 1 step 2 — scripts/sdr_interference.py (the writer).

Capture is injected: every test feeds REAL moc5 IQ (tests/fixtures/sdr/)
through the writer's aggregation, never a live Airspy. What is pinned is the
honesty contract of a row: a dead SDR writes `unknown` with reasons and no
floor; our own TX writes `unjudgeable`; a clipped front end writes
`overload`; a refused run still leaves a witness row; a carrier is a
finding only after two consecutive runs.
"""
import fcntl
import importlib.util
import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
_spec = importlib.util.spec_from_file_location("sdr_interference", _ROOT / "scripts" / "sdr_interference.py")
si = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(si)

from utils import sdr_analysis as sa  # noqa: E402

FX = _ROOT / "tests" / "fixtures" / "sdr"
Q906 = np.load(FX / "fx_906_quiet.npy")
Q910 = np.load(FX / "fx_910_quiet.npy")
NEARTX = np.load(FX / "fx_lf_neartx.npy")


def _analysis_tests():
    """The planting helpers live in test_sdr_analysis.py; load it by path."""
    spec = importlib.util.spec_from_file_location("_sdr_analysis_tests", _ROOT / "tests" / "test_sdr_analysis.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def quiet_capture(center, gain):
    return (Q910 if center > 909 else Q906), None


def dead_capture(center, gain):
    return None, "airspy_rx rc=1: AIRSPY_ERROR_NOT_FOUND"


def _with_carrier(raw, center, target_mhz, above_db=25):
    iq = raw[0::2].astype(np.float64) + 1j * raw[1::2].astype(np.float64)
    floor = sa.analyse_window(raw, center)["floor_dbfs"]
    step = sa.SAMPLE_RATE / sa.FFT
    off = round((target_mhz - center) * 1e6 / step) * step
    iq = iq + sa.FULL_SCALE * 10 ** ((floor + above_db) / 20) * np.exp(
        2j * np.pi * off * np.arange(iq.size) / sa.SAMPLE_RATE)
    out = np.empty(raw.size, np.int16)
    out[0::2] = np.round(iq.real)
    out[1::2] = np.round(iq.imag)
    return out


def test_quiet_run_is_ok_with_no_findings_and_honest_b_deltas():
    row = si.run_fleet(quiet_capture, None, {}, [])
    assert row["status"] == "ok"
    for key, w in row["windows"].items():
        assert w["status"] == "ok", key
        assert w["carriers"] == [] and w["carriers_persistent"] == [] and w["foreign"] == []
        assert w["b"]["status"] == "ok"
        assert w["b"]["delta_ref_db"] is None          # no reference yet — None, never 0
        assert w["b"]["delta_rolling_db"] is None      # < 12 rows of history


def test_dead_sdr_is_unknown_with_reasons_and_no_floor():
    row = si.run_fleet(dead_capture, None, {}, [])
    assert row["status"] == "unknown"
    for w in row["windows"].values():
        assert w["status"] == "unknown" and w["b"]["status"] == "unknown"
        assert "floor_dbfs" not in w and "carriers" not in w and "foreign" not in w
        assert "AIRSPY_ERROR_NOT_FOUND" in w["reasons"][0]


def test_our_own_tx_is_unjudgeable_not_ok():
    row = si.run_fleet(lambda c, g: (NEARTX, None), None, {}, [])
    w = row["windows"]["906.300"]
    assert w["status"] == "unjudgeable"
    assert "foreign" not in w and w["own_tx_frames"] > 0
    assert row["status"] != "ok"


def test_a_clipped_front_end_is_overload():
    clipped = Q906.copy()
    clipped[::50] = -32768                               # the negative rail, the one int16 abs() hid
    row = si.run_fleet(lambda c, g: (clipped, None), None, {}, [])
    assert all(w["status"] == "overload" for w in row["windows"].values())


def test_a_carrier_becomes_persistent_only_on_the_second_run():
    planted = _with_carrier(Q906, 906.3, 907.30)
    cap = lambda c, g: (planted if abs(c - 906.3) < 1e-6 else quiet_capture(c, g)[0], None)  # noqa: E731
    first = si.run_fleet(cap, None, {}, [])
    w1 = first["windows"]["906.300"]
    assert len(w1["carriers"]) == 1 and w1["carriers_persistent"] == []
    second = si.run_fleet(cap, first, {}, [first])
    assert len(second["windows"]["906.300"]["carriers_persistent"]) == 1
    # a previous run that was NOT ok confirms nothing
    dead_prev = si.run_fleet(dead_capture, None, {}, [])
    third = si.run_fleet(cap, dead_prev, {}, [dead_prev])
    assert third["windows"]["906.300"]["carriers_persistent"] == []


def test_class_b_rolling_delta_appears_after_twelve_runs():
    hist = [si.run_fleet(quiet_capture, None, {}, [])] * 12
    row = si.run_fleet(quiet_capture, hist[-1], {}, hist)
    assert abs(row["windows"]["906.300"]["b"]["delta_rolling_db"]) < 0.01


def test_class_b_reference_delta_uses_the_fixed_reference():
    ref_prof = sa.analyse_window(Q906, 906.3)["floor_profile"] - 3.0   # reference 3 dB quieter
    row = si.run_fleet(quiet_capture, None, {906.3: ref_prof}, [])
    assert 2.9 < row["windows"]["906.300"]["b"]["delta_ref_db"] < 3.1


def test_adjacent_pass_covers_870_to_940():
    row = si.run_adjacent(quiet_capture)
    centers = [w["center_mhz"] for w in row["windows"]]
    assert row["status"] == "ok" and len(centers) == 30
    assert centers[0] == 870.2 and centers[-1] <= 940.0
    dead = si.run_adjacent(dead_capture)
    assert dead["status"] == "unknown" and all("reason" in w for w in dead["windows"])


# ---- persistence + the witness rows ----------------------------------------------

@pytest.fixture
def ddir(tmp_path, monkeypatch):
    monkeypatch.setattr(si, "data_dir", lambda: tmp_path / "sdr")
    # --device auto reads the USB bus: pin it (a test must not depend on what
    # is plugged into the machine running it — moc1 HAS an RTL-SDR). Default:
    # an Airspy on the bus, the moc5 shape these writer tests were built on.
    monkeypatch.setattr(si, "local_usb_pairs", lambda: [("1d50", "60a1")])
    return tmp_path / "sdr"


def test_a_refused_run_still_writes_a_witness_row(ddir):
    ddir.mkdir()
    with open(ddir / "run.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert si.main(["--mode", "fleet"]) == 0
    rows = si.read_rows(ddir / "interference.jsonl")
    assert rows[-1]["status"] == "skipped_overlap"


def test_missing_airspy_rx_writes_unknown_not_silence(ddir, monkeypatch, restore_device):
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: None)
    # explicit device: --device auto with nothing on the bus is its own case now
    # exit 1 (2026-10-08): a timer firing every 5 min on a box that cannot
    # capture is BLIND, and only a failed Result= reaches user_timer_unit_failing
    assert si.main(["--mode", "fleet", "--device", "airspy"]) == 1
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "unknown" and "not installed" in row["note"]
    assert row["v"] == si.SCHEMA and "ts" in row and "soc_temp_c" in row


def test_read_rows_skips_a_torn_line_and_rotation_keeps_one(ddir, monkeypatch):
    p = ddir / "interference.jsonl"
    si.append_row(p, {"a": 1})
    with open(p, "a") as fh:
        fh.write('{"torn": ')                             # a crash mid-write
    si.append_row(p, {"a": 2})
    assert [r.get("a") for r in si.read_rows(p)] == [1, 2]
    monkeypatch.setattr(si, "MAX_BYTES", 10)
    si.append_row(p, {"a": 3})
    assert (ddir / "interference.jsonl.1").exists()
    # rotation no longer drops history: read_rows reaches into .1 (review #11)
    assert [r["a"] for r in si.read_rows(p)] == [1, 2, 3]


def test_an_unwritable_data_dir_exits_2(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(si, "data_dir", lambda: blocker / "sdr")   # a FILE in the path
    assert si.main(["--mode", "fleet"]) == 2


def test_an_unreadable_reference_reads_as_unreadable_never_zero(ddir):
    ddir.mkdir()
    (ddir / f"reference_g{si.GAIN_B}.npz").write_bytes(b"not an npz")   # BadZipFile
    assert si.load_references(ddir) == ({}, "unreadable")
    assert si.load_references(ddir.parent / "nope") == ({}, "absent")


# ---- review 2026-09-24 (Fable, non-author) ------------------------------------------

def test_set_reference_merges_and_never_destroys(ddir):
    ddir.mkdir()
    good = {f"{c}": np.full(10, -80.0) for c in si.FLEET_WINDOWS}
    np.savez(ddir / f"reference_g{si.GAIN_B}.npz", **good)
    only906 = lambda c, g: (Q906, None) if abs(c - 906.3) < 1e-6 else (None, "busy")  # noqa: E731
    row = si.set_reference(ddir, only906)
    refs, state = si.load_references(ddir)
    assert state == "ok" and sorted(refs) == sorted(si.FLEET_WINDOWS)     # 903/910 kept
    assert row["status"] == "partial" and row["windows_updated"] == [906.3]
    row = si.set_reference(ddir, dead_capture)
    assert row["status"] == "unknown"
    assert sorted(si.load_references(ddir)[0]) == sorted(si.FLEET_WINDOWS)  # untouched
    assert not list(ddir.glob("*.tmp.npz"))


def test_an_exception_still_writes_a_witness_row(ddir, monkeypatch):
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")
    monkeypatch.setattr(si, "airspy_capture", lambda c, g: (np.zeros(4097, np.int16), None))
    assert si.main(["--mode", "fleet"]) == 1          # row written AND systemd told (review #5)
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "error" and "ValueError" in row["note"]


def test_class_b_dead_makes_the_run_partial_with_reasons():
    cap = lambda c, g: (quiet_capture(c, g)[0], None) if g == si.GAIN_AC else (None, "AIRSPY_ERROR_BUSY")  # noqa: E731
    row = si.run_fleet(cap, None, {}, [])
    assert row["status"] == "partial"
    w = row["windows"]["906.300"]
    assert w["status"] == "ok" and w["b"]["status"] == "unknown"
    assert "AIRSPY_ERROR_BUSY" in w["b"]["reasons"][0]


def test_one_judged_burst_of_four_is_partial_and_confirms_nothing():
    planted = _with_carrier(Q906, 906.3, 907.30)
    calls = {"n": 0}

    def cap(c, g):
        if abs(c - 906.3) < 1e-6 and g == si.GAIN_AC:
            calls["n"] += 1
            return (planted if calls["n"] % 4 == 1 else NEARTX), None
        return quiet_capture(c, g)[0], None
    first = si.run_fleet(cap, None, {}, [])
    w = first["windows"]["906.300"]
    assert w["status"] == "partial" and w["carriers"] == []        # 1 of 4: no majority
    second = si.run_fleet(cap, first, {}, [first])
    assert second["windows"]["906.300"]["carriers_persistent"] == []


def test_foreign_merges_across_bursts_keeping_the_max():
    # two bursts with the same foreign slice at different duty
    t = _analysis_tests()
    lo = t._plant_band_noise(Q906, 906.3, 906.40, 100, 20, frames=[3, 4, 5])
    hi = t._plant_band_noise(Q906, 906.3, 906.40, 100, 20, frames=list(range(3, 17)))
    seq = iter([lo, hi, Q906, Q906])
    cap = lambda c, g: (next(seq), None) if abs(c - 906.3) < 1e-6 and g == si.GAIN_AC else quiet_capture(c, g)  # noqa: E731
    w = si.run_fleet(cap, None, {}, [])["windows"]["906.300"]
    hit = [f for f in w["foreign"] if abs(f["slice_mhz"] - 906.40) <= 0.0625]
    assert hit and hit[0]["bursts"] == 2 and hit[0]["busy_pct"] > 40


def test_a_mismatched_reference_reads_none_not_a_crash():
    row = si.run_fleet(quiet_capture, None, {906.3: np.zeros(5)}, [])
    assert row["windows"]["906.300"]["b"]["delta_ref_db"] is None


def test_a_skipped_row_does_not_reset_persistence(ddir, monkeypatch):
    planted = _with_carrier(Q906, 906.3, 907.30)
    cap = lambda c, g: (planted if abs(c - 906.3) < 1e-6 else quiet_capture(c, g)[0], None)  # noqa: E731
    first = dict(si.run_fleet(cap, None, {}, []), v=1, ts=1.0)
    p = ddir / "interference.jsonl"
    si.append_row(p, first)
    si.append_row(p, {"v": 1, "ts": 2.0, "mode": "fleet", "status": "skipped_overlap"})
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")
    monkeypatch.setattr(si, "airspy_capture", cap)
    assert si.main(["--mode", "fleet"]) == 0
    row = si.read_rows(p)[-1]
    assert len(row["windows"]["906.300"]["carriers_persistent"]) == 1
    assert row["reference"] == "absent"


def test_adjacent_headline_is_never_our_own_channel():
    t = _analysis_tests()
    floor = sa.analyse_window(Q906, 906.3)["floor_dbfs"]
    own = t._plant_tone(Q906, 906.3, 906.875, 40, floor)          # a loud LF carrier
    row = si.run_adjacent(lambda c, g: (own, None))
    for w in row["windows"]:
        assert not (906.75 <= w["peak"]["freq_mhz"] <= 907.0), w


def test_read_rows_returns_the_full_window_even_with_big_rows(ddir, monkeypatch):
    p = ddir / "interference.jsonl"
    big = {"pad": "x" * 11000}
    for i in range(300):
        si.append_row(p, dict(big, i=i))
    rows = si.read_rows(p, limit=289)
    assert len(rows) == 289 and rows[-1]["i"] == 299 and rows[0]["i"] == 11


def test_read_rows_reaches_into_the_rotated_file(ddir, monkeypatch):
    p = ddir / "interference.jsonl"
    for i in range(5):
        si.append_row(p, {"i": i})
    monkeypatch.setattr(si, "MAX_BYTES", 10)
    si.append_row(p, {"i": 5})                                      # rotates first
    assert [r["i"] for r in si.read_rows(p, limit=4)] == [2, 3, 4, 5]


def test_a_truncated_reference_npz_is_unreadable(ddir):
    """Review #3: a half-written npz raises zipfile.BadZipFile, which a
    narrower except once let escape and kill the run."""
    ddir.mkdir()
    full = ddir / "full.npz"
    np.savez(full, **{"906.3": np.zeros(100)})
    (ddir / f"reference_g{si.GAIN_B}.npz").write_bytes(full.read_bytes()[:120])
    assert si.load_references(ddir) == ({}, "unreadable")


def test_any_exception_type_still_writes_a_witness_row(ddir, monkeypatch):
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")

    def boom(*_a, **_k):
        raise KeyError("windows")
    monkeypatch.setattr(si, "run_fleet", boom)
    assert si.main(["--mode", "fleet"]) == 1          # row written AND systemd told (review #5)
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "error" and "KeyError" in row["note"]


# ---- second non-author review (Fable, 2026-09-24) — boundaries the first set missed ----

def test_two_judged_bursts_of_four_is_partial_not_ok():
    """Kills M8: the A/C window needs a MAJORITY (3 of 4); 2 of 4 is `partial`."""
    calls = {"n": 0}

    def cap(c, g):
        if g == si.GAIN_AC and abs(c - 906.3) < 1e-6:
            calls["n"] += 1
            return (Q906 if calls["n"] % 2 else NEARTX), None
        return Q906, None
    w = si.run_fleet(cap, None, {}, [])["windows"]["906.300"]
    assert w["bursts"]["ok"] == 2 and w["bursts"]["unjudgeable"] == 2
    assert w["status"] == "partial"
    assert si._window_status({"ok": 3, "overload": 1, "unjudgeable": 0, "failed": 0}) == "ok"


def test_class_b_is_ok_on_one_quiet_burst_of_two():
    """Kills M9: B judges only the quiet bursts by design; 1 of 2 is `ok`."""
    calls = {"n": 0}

    def cap(c, g):
        if g == si.GAIN_B and abs(c - 906.3) < 1e-6:
            calls["n"] += 1
            return (Q906 if calls["n"] % 2 else NEARTX), None
        return Q906, None
    row = si.run_fleet(cap, None, {}, [])
    w = row["windows"]["906.300"]
    assert w["b"]["bursts"] == {"ok": 1, "overload": 0, "unjudgeable": 1, "failed": 0}
    assert w["b"]["status"] == "ok" and "floor_dbfs" in w["b"]
    assert row["status"] == "ok"


def test_tail_lines_exact_boundary(tmp_path):
    """Kills M17: a chunk landing on exactly `want` newlines leaves a partial first line."""
    p = tmp_path / "x.jsonl"
    with open(p, "w") as fh:
        for i in range(12):
            fh.write(json.dumps({"i": i, "pad": "x" * 7000}) + "\n")
    for want in range(1, 12):
        assert [r["i"] for r in si.read_rows(p, want)] == list(range(12 - want, 12)), want


def test_an_error_row_exits_1_so_systemd_sees_it(ddir, monkeypatch):
    """Review #5: exit 0 on a crashed analysis made it invisible to the
    fleet's user-unit probe. The row is still written."""
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")
    monkeypatch.setattr(si, "run_fleet", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert si.main(["--mode", "fleet"]) == 1
    assert si.read_rows(ddir / "interference.jsonl")[-1]["status"] == "error"


def test_every_row_carries_the_analysis_stamp(ddir, monkeypatch):
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: None)
    si.main(["--mode", "fleet"])
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["analysis"] == si.analysis_stamp() and len(row["analysis"]) == 10



# ---- class D: products of our own channels are never the headline (2026-09-24) ----

def _clean_freq(center):
    """A bin-centred frequency in this window clear of our channels and their products."""
    f = center + np.fft.fftshift(np.fft.fftfreq(sa.FFT, 1 / sa.SAMPLE_RATE)) / 1e6
    prod, _ = si._products_mask(f, center)
    ok = (np.abs(f - center) <= 1.0) & ~prod & ~sa._in_bands(f, sa.FLEET_CHANNELS, sa.GUARD_KHZ + 50)
    return float(f[np.flatnonzero(ok)[len(np.flatnonzero(ok)) // 2]])


def test_class_d_labels_an_alias_it_does_not_hide_it():
    """Labelled, not excluded: excluding product positions left 0 % clean bins
    in three windows (measured) and would blind class D to a real blocker."""
    t = _analysis_tests()
    floor = sa.analyse_window(Q906, 906.3)["floor_dbfs"]
    mirror = 2 * 911.0 - (906.875 + 3.0)                      # LF's image in the 911.0 window
    img = t._plant_tone(Q906, 911.0, mirror, 30, floor)
    row = si.run_adjacent(lambda c, g: ((img if abs(c - 911.0) < 1e-6 else Q906), None))
    w = next(w for w in row["windows"] if abs(w["center_mhz"] - 911.0) < 1e-6)
    assert abs(w["peak"]["freq_mhz"] - mirror) < 0.003
    assert any("alias" in tag and "LF" in tag for tag in w["peak"]["tags"])
    assert w["clean_peak"] is None or abs(w["clean_peak"]["freq_mhz"] - mirror) > 0.1
    assert 0 < w["clean_frac"] < 1


def test_class_d_never_goes_blind_on_a_fully_covered_window():
    row = si.run_adjacent(quiet_capture)
    w = next(w for w in row["windows"] if abs(w["center_mhz"] - 908.6) < 1e-6)
    assert w["status"] == "ok" and w["peak"] is not None
    assert w["clean_frac"] == 0.0 and w["clean_peak"] is None


def test_class_d_headline_still_finds_a_real_clean_signal():
    t = _analysis_tests()
    floor = sa.analyse_window(Q906, 906.3)["floor_dbfs"]
    real = _clean_freq(911.0)
    sig = t._plant_tone(Q906, 911.0, real, 30, floor)
    row = si.run_adjacent(lambda c, g: ((sig if abs(c - 911.0) < 1e-6 else Q906), None))
    w = next(w for w in row["windows"] if abs(w["center_mhz"] - 911.0) < 1e-6)
    assert abs(w["peak"]["freq_mhz"] - real) < 0.003 and w["peak"]["above_floor_db"] > 25
    assert w["peak"]["tags"] is None
    assert abs(w["clean_peak"]["freq_mhz"] - real) < 0.003


def test_the_live_911_848_line_sits_on_our_own_im3():
    f = 911.0 + np.fft.fftshift(np.fft.fftfreq(sa.FFT, 1 / sa.SAMPLE_RATE)) / 1e6
    _m, prods = si._products_mask(f, 911.0)
    assert any(abs(911.848 - c) <= hw and "meshcore" in p for c, hw, p in prods)


def test_the_writer_reads_history_through_the_views_one_reader(ddir, monkeypatch):
    """Dedupe (2026-09-24): one reader for the file, shared with the pane."""
    calls = []
    real = si.sdr_view.load
    monkeypatch.setattr(si.sdr_view, "load", lambda p, n: calls.append(n) or real(p, n))
    si.append_row(ddir / "interference.jsonl", {"i": 1})
    assert si.read_rows(ddir / "interference.jsonl", limit=5) == [{"i": 1}] and calls == [5]
    assert not hasattr(si, "_tail_lines")


def test_unreadable_history_is_an_error_row_not_an_empty_past(ddir, monkeypatch):
    """Never 'no history' when the history exists but cannot be read — that
    would reset persistence and the rolling baseline silently."""
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")
    monkeypatch.setattr(si.sdr_view, "load", lambda p, n: ("unreadable", []))
    captured = []
    monkeypatch.setattr(si, "append_row", lambda p, row: captured.append(row))
    assert si.main(["--mode", "fleet"]) == 1
    assert captured[-1]["status"] == "error" and "unreadable" in captured[-1]["note"]
    assert si.main(["--mode", "fleet", "--stdout"]) == 1      # the same verdict on stdout



# ---- review 3 (Fable, 2026-09-24): class D gate + quantities ----

def _recentre(raw, from_c, to_c):
    """Digitally retune a recording captured at `from_c` so it reads correctly
    at `to_c` (multiply by e^{j2pi df t}). Relabelling without this shifts
    every frequency by the centre difference — our LF then sat 0.1 MHz off its
    declared band and only half its frames crossed the gate (a test artefact)."""
    iq = raw[0::2].astype(np.float64) + 1j * raw[1::2].astype(np.float64)
    iq = iq * np.exp(2j * np.pi * (from_c - to_c) * 1e6 * np.arange(iq.size) / sa.SAMPLE_RATE)
    out = np.empty(raw.size, np.int16)
    out[0::2] = np.clip(np.round(iq.real), -32768, 32767)
    out[1::2] = np.clip(np.round(iq.imag), -32768, 32767)
    return out


def test_class_d_gates_our_own_tx_frames_out_of_its_lines():
    """Review 3 #1, the live case: in the window holding LF, our own
    near-field burst must not be class D's headline — its frames are gated."""
    t = _analysis_tests()
    mix = _recentre(np.concatenate([Q906] * 3 + [NEARTX]), 906.3, 906.2)   # 87 quiet + 29 own-TX
    row = si.run_adjacent(lambda c, g: ((mix if abs(c - 906.2) < 1e-6 else Q906), None))
    w = next(w for w in row["windows"] if abs(w["center_mhz"] - 906.2) < 1e-6)
    assert w["status"] == "ok" and 29 <= w["own_tx_frames"] <= 30     # the join frame holds part of the burst
    assert w["peak"]["level_dbfs"] < -60                        # not the -28 dBFS burst or its skirt
    tx = _recentre(NEARTX, 906.3, 906.2)
    only_tx = si.run_adjacent(lambda c, g: ((tx if abs(c - 906.2) < 1e-6 else Q906), None))
    assert next(w for w in only_tx["windows"] if abs(w["center_mhz"] - 906.2) < 1e-6)["status"] == "unjudgeable"


def test_a_line_at_a_channel_edge_is_a_skirt_before_it_is_im3():
    assert si._label(907.047, [(907.1, 0.3, "meshcore+rnode-meshtastic-LF-ch20")]) == ["skirt of meshtastic-LF-ch20"]
    assert si._label(901.0, [(901.0, 0.3, "x")]) == ["x"]


def test_clean_frac_and_product_frac_are_exact_shares_of_the_judged_bins():
    row = si.run_adjacent(quiet_capture)
    for w in (w for w in row["windows"] if w["status"] == "ok"):
        f = w["center_mhz"] + np.fft.fftshift(np.fft.fftfreq(sa.FFT, 1 / sa.SAMPLE_RATE)) / 1e6
        keep = (np.abs(f - w["center_mhz"]) <= sa.USABLE_HALF_MHZ) & ~sa._in_bands(f, sa.FLEET_CHANNELS, sa.GUARD_KHZ)
        prod, _ = si._products_mask(f, w["center_mhz"])
        assert w["clean_frac"] == round((keep & ~prod).sum() / keep.sum(), 3), w["center_mhz"]
        assert w["product_frac"] == round((keep & prod).sum() / keep.sum(), 3)


def test_clean_peak_shares_the_windows_floor():
    t = _analysis_tests()
    floor = sa.analyse_window(Q906, 906.3)["floor_dbfs"]
    real = _clean_freq(918.2)
    sig = t._plant_tone(Q906, 918.2, real, 30, floor)
    w = next(w for w in si.run_adjacent(lambda c, g: ((sig if abs(c - 918.2) < 1e-6 else Q906), None))["windows"]
             if abs(w["center_mhz"] - 918.2) < 1e-6)
    assert w["clean_peak"]["above_floor_db"] == w["peak"]["above_floor_db"]


def test_a_product_centred_outside_the_window_still_reaches_in():
    """A product whose CENTRE is past the usable edge but whose span reaches in
    must be tagged (pins the `+ hw` in _products_mask's filter)."""
    found = []
    n = 0
    while si.ADJ_START + n * si.ADJ_STEP <= si.ADJ_STOP + 1e-9:
        c = round(si.ADJ_START + n * si.ADJ_STEP, 3)
        n += 1
        f = c + np.fft.fftshift(np.fft.fftfreq(sa.FFT, 1 / sa.SAMPLE_RATE)) / 1e6
        _m, prods = si._products_mask(f, c)
        found += [(c, pc) for pc, hw, p in prods if abs(pc - c) > sa.USABLE_HALF_MHZ]
    assert found, "no window has an edge-straddling product — the case is untested"


def test_the_stamp_ignores_docstrings_and_moves_on_logic(tmp_path, monkeypatch):
    """Review 3 #6: a reader-only / docstring edit must not reset recurrence;
    a change to the maths must."""
    src = Path(si.__file__).read_text()
    base = si.analysis_stamp()
    doc = src.replace('"""Class D, FRAME-GATED like every other class', '"""Class D (reworded), FRAME-GATED like every other class')
    logic = src.replace("        clean = keep & ~prod\n", "        clean = keep\n")
    assert doc != src and logic != src
    for text, same in ((doc, True), (logic, False)):
        f = tmp_path / "w.py"
        f.write_text(text)
        monkeypatch.setattr(si, "__file__", str(f))
        assert (si.analysis_stamp() == base) is same


# ---- RTL Phase 1 (2026-10-05): one writer, two receivers --------------------

@pytest.fixture
def restore_device():
    yield
    si.set_device("airspy")


def test_auto_detect_prefers_the_reviewed_airspy_then_the_rtl():
    assert si.detect_device([("1d50", "60a1"), ("0bda", "2838")]) == "airspy"
    assert si.detect_device([("1d6b", "0002"), ("0bda", "2838")]) == "rtl"
    assert si.detect_device([("1d6b", "0002")]) is None
    assert si.detect_device(None) is None


def test_rtl_device_uses_its_own_windows_gains_and_stamps_the_row(restore_device):
    from utils.sdr_view import RX_WINDOWS
    si.set_device("rtl")
    assert sa.SAMPLE_RATE == 2_048_000 and si.BURST_SAMPLES == 1_024_000
    rng = np.random.default_rng(5)

    def cap(center, gain):
        n = 2048 * 24
        iq = 0.004 * (rng.standard_normal(n) + 1j * rng.standard_normal(n)) + 0.05
        raw = np.empty(2 * n, np.int16)
        raw[0::2] = iq.real * 32767
        raw[1::2] = iq.imag * 32767
        return raw, None
    row = si.run_fleet(cap, None, {}, [])
    assert list(row["windows"]) == [f"{c:.3f}" for c in RX_WINDOWS["rtl"]]
    assert row["device"] == "rtl" and row["gain_ac"] == 9
    for w in row["windows"].values():
        assert w["status"] == "ok", w
        assert not w["carriers"], "the DC spike must never read as a carrier"


def test_airspy_rows_are_unchanged_but_now_say_their_device(restore_device):
    si.set_device("airspy")
    row = si.run_fleet(quiet_capture, None, {}, [])
    assert list(row["windows"]) == ["903.625", "906.300", "910.525"]
    assert row["device"] == "airspy" and row["gain_ac"] == 10 and row["gain_b"] == 21


def test_rtl_capture_runs_rtl_sdr_and_rescales(monkeypatch, tmp_path, restore_device):
    si.set_device("rtl")
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        Path(cmd[-1]).write_bytes(np.full(4096, 255, dtype=np.uint8).tobytes())
        return __import__("subprocess").CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(si.subprocess, "run", fake_run)
    raw, why = si.rtl_capture(907.2, 9, str(tmp_path))
    c = seen["cmd"]
    assert c[0] == "rtl_sdr" and c[c.index("-f") + 1] == "907200000"
    assert c[c.index("-s") + 1] == "2048000" and c[c.index("-g") + 1] == "9"
    assert raw.dtype == np.int16 and int(raw.max()) >= 0.95 * sa.FULL_SCALE
    assert list(tmp_path.iterdir()) == []


def test_auto_on_an_rtl_box_writes_rtl_rows(ddir, monkeypatch, restore_device):
    monkeypatch.setattr(si, "local_usb_pairs", lambda: [("0bda", "2838")])
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: None)
    assert si.main(["--mode", "fleet"]) == 1          # no binary = blind (2026-10-08)
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["device"] == "rtl" and row["status"] == "unknown"
    assert "rtl_sdr is not installed" in row["note"]


def test_rtl_adjacent_is_said_unsupported_not_run(ddir, monkeypatch, restore_device):
    monkeypatch.setattr(si, "local_usb_pairs", lambda: [("0bda", "2838")])
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/rtl_sdr")
    assert si.main(["--mode", "adjacent"]) == 0
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "unsupported" and "rtl" in row["note"]


def test_one_window_table_for_writer_and_phase0_tool():
    spec = importlib.util.spec_from_file_location("sdr_fc", _ROOT / "scripts" / "sdr_fleet_channels.py")
    fc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fc)
    from utils.sdr_view import RX_WINDOWS
    assert list(RX_WINDOWS["rtl"]) == fc.RTL_WINDOWS
    assert list(RX_WINDOWS["airspy"]) == fc.WINDOWS


@pytest.mark.parametrize("pairs,why", [([("1d6b", "0002")], "no SDR on USB"),
                                       (None, "USB bus unreadable")])
def test_W2_auto_with_nothing_detected_says_so_and_keeps_the_last_device(ddir, monkeypatch,
                                                                      restore_device, pairs, why):
    """Review W2: auto finding nothing fell back to the Airspy path — an RTL box
    with the dongle out wrote `device: airspy` rows, and the pane called it an
    Airspy box; the note blamed a missing airspy_rx."""
    ddir.mkdir()
    si.append_row(ddir / "interference.jsonl", {"mode": "fleet", "status": "ok", "device": "rtl",
                                                "ts": 1.0, "windows": {}})
    monkeypatch.setattr(si, "local_usb_pairs", lambda: pairs)
    assert si.main(["--mode", "fleet"]) == 1      # blind receiver → Result=failed
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "unknown" and why in row["note"]
    assert row["device"] == "rtl" and "windows" not in row


# 2026-10-08 moc1: the RTL-SDR's bulk path wedged at 20:11 and every burst
# timed out for 10 h while the service exited 0/SUCCESS — so the existing
# user_timer_unit_failing probe (it reads Result=failed) could not see it.
# A row is still written either way; the exit code is what tells systemd.

def _fleet_main(ddir, monkeypatch, capture):
    monkeypatch.setattr(si.shutil, "which", lambda *_a, **_k: "/usr/bin/airspy_rx")
    monkeypatch.setattr(si, "airspy_capture", capture)
    return si.main(["--mode", "fleet"])


def test_a_receiver_that_returns_nothing_fails_the_unit(ddir, monkeypatch, capsys):
    assert _fleet_main(ddir, monkeypatch, dead_capture) == 1
    row = si.read_rows(ddir / "interference.jsonl")[-1]
    assert row["status"] == "unknown"                  # the witness row survives
    assert "AIRSPY_ERROR_NOT_FOUND" in capsys.readouterr().err


def test_one_burst_with_samples_is_not_a_dead_receiver(ddir, monkeypatch):
    calls = {"n": 0}

    def one_good(center, gain):
        calls["n"] += 1
        return quiet_capture(center, gain) if calls["n"] == 1 else dead_capture(center, gain)
    assert _fleet_main(ddir, monkeypatch, one_good) == 0


def test_rf_unjudgeable_is_not_a_dead_receiver():
    row = {"mode": "fleet", "status": "unknown", "windows": {"906.3": {
        "bursts": {"ok": 0, "overload": 0, "unjudgeable": 4, "failed": 0},
        "b": {"bursts": {"ok": 0, "overload": 0, "unjudgeable": 0, "failed": 2}}}}}
    assert si.receiver_blind(row) is None


def test_healthy_and_by_design_rows_are_never_blind():
    assert si.receiver_blind({"status": "ok", "windows": {}}) is None
    assert si.receiver_blind({"status": "unsupported", "note": "rtl adjacent"}) is None
    assert si.receiver_blind({"status": "skipped_overlap"}) is None


# 2026-10-11 moc1: the RTL-SDR's bulk path wedged a THIRD time (10-07 ~10 h,
# 10-08 ~8 h, 10-11 ~2 h); each episode ended only when a human ran
# `usbreset`, which cured it every time (a sysfs re-authorize did not).
# Operator 10-11: "build the auto-usbreset after 2 failed runs". The reset is
# witnessed on the row that triggered it; that row still exits 1 (its data is
# still blind) — the NEXT row is the evidence of recovery, never the reset rc.

class _Resets:
    def __init__(self, rc=0, stderr=""):
        self.calls, self.rc, self.stderr = [], rc, stderr

    def __call__(self, target):
        self.calls.append(target)
        return si.subprocess.CompletedProcess(["usbreset", target], self.rc, "", self.stderr)


def _rtl_rx(center, gain):
    return None, "rtl_sdr timed out after 5s"


@pytest.fixture
def rtl_box(ddir, monkeypatch, restore_device):
    monkeypatch.setattr(si, "local_usb_pairs", lambda: [("1d6b", "0002"), ("0bda", "2838")])
    monkeypatch.setattr(si.shutil, "which", lambda name, *_a, **_k: f"/usr/bin/{name}")
    monkeypatch.delenv("MESHFORGE_SDR_AUTORESET", raising=False)
    resets = _Resets()
    monkeypatch.setattr(si, "_usbreset_exec", resets)
    state = {"capture": _rtl_rx}
    monkeypatch.setattr(si, "rtl_capture", lambda c, g: state["capture"](c, g))

    def run(capture=_rtl_rx, mode="fleet"):
        state["capture"] = capture
        rc = si.main(["--mode", mode])
        return rc, si.read_rows(ddir / "interference.jsonl")[-1]
    run.resets = resets
    return run


def test_two_blind_rtl_runs_trigger_one_usbreset_and_still_fail_the_unit(rtl_box, capsys):
    rc1, row1 = rtl_box()
    assert rc1 == 1 and "usb_reset" not in row1 and rtl_box.resets.calls == []
    rc2, row2 = rtl_box()
    assert rc2 == 1                                   # this row's data is still blind
    assert rtl_box.resets.calls == ["0bda:2838"]
    assert row2["usb_reset"]["ok"] is True and row2["usb_reset"]["target"] == "0bda:2838"
    assert row2["usb_reset"]["after_blind_runs"] == 2
    assert "usbreset 0bda:2838" in capsys.readouterr().err   # the journal witness


def test_the_streak_restarts_after_a_reset(rtl_box):
    rtl_box(); rtl_box()                              # reset #1
    rtl_box()
    assert len(rtl_box.resets.calls) == 1             # one blind run since the reset
    _, row = rtl_box()
    assert len(rtl_box.resets.calls) == 2 and row["usb_reset"]["attempt"] == 2


def test_a_run_with_samples_breaks_the_streak(rtl_box):
    rtl_box()
    rc, _ = rtl_box(quiet_capture)
    assert rc == 0
    rtl_box()
    assert rtl_box.resets.calls == []


def test_it_gives_up_after_three_futile_resets_until_samples_return(rtl_box):
    for _ in range(6):
        rtl_box()                                     # resets on runs 2, 4, 6
    assert len(rtl_box.resets.calls) == 3
    _, row = rtl_box(); _, row = rtl_box()
    assert len(rtl_box.resets.calls) == 3             # held, and SAYS so
    assert "usb_reset" not in row and "3" in row["usb_reset_held"]
    rtl_box(quiet_capture)                            # recovered by other means
    rtl_box(); rtl_box()
    assert len(rtl_box.resets.calls) == 4             # the budget is per episode


def test_overlap_and_unsupported_rows_neither_count_nor_break_the_streak(rtl_box, ddir):
    rtl_box()
    si.append_row(ddir / "interference.jsonl", {"mode": "fleet", "device": "rtl", "ts": 2.0,
                                                "status": "skipped_overlap"})
    rc, row = rtl_box(mode="adjacent")
    assert row["status"] == "unsupported" and rtl_box.resets.calls == []
    rtl_box()
    assert rtl_box.resets.calls == ["0bda:2838"]


def test_a_failed_usbreset_is_witnessed_never_raised(rtl_box, monkeypatch):
    bad = _Resets(rc=1, stderr="Can't open device: Permission denied")
    monkeypatch.setattr(si, "_usbreset_exec", bad)
    rtl_box(); rc, row = rtl_box()
    assert rc == 1 and row["usb_reset"]["ok"] is False
    assert "Permission denied" in row["usb_reset"]["detail"]


@pytest.mark.parametrize("exc", [si.subprocess.TimeoutExpired("usbreset", 15),
                                 FileNotFoundError("usbreset")])
def test_a_hung_or_missing_usbreset_is_witnessed_never_raised(rtl_box, monkeypatch, exc):
    def boom(target):
        raise exc
    monkeypatch.setattr(si, "_usbreset_exec", boom)
    rtl_box(); rc, row = rtl_box()
    assert rc == 1 and row["usb_reset"]["ok"] is False and row["status"] == "unknown"


def test_no_rtl_on_the_bus_is_not_reset(rtl_box, monkeypatch, ddir):
    rtl_box()
    monkeypatch.setattr(si, "local_usb_pairs", lambda: [("1d6b", "0002")])
    rc, row = rtl_box()                               # auto: last device kept, nothing captured
    assert rc == 1 and rtl_box.resets.calls == [] and "usb_reset" not in row


def test_a_missing_rtl_sdr_binary_is_not_a_wedge(rtl_box, monkeypatch):
    monkeypatch.setattr(si.shutil, "which",
                        lambda name, *_a, **_k: None if name == "rtl_sdr" else f"/usr/bin/{name}")
    rtl_box(); rtl_box(); rtl_box()
    assert rtl_box.resets.calls == []


def test_the_airspy_is_never_auto_reset(ddir, monkeypatch, restore_device):
    resets = _Resets()
    monkeypatch.setattr(si, "_usbreset_exec", resets)
    for _ in range(3):
        _fleet_main(ddir, monkeypatch, dead_capture)
    assert resets.calls == []


def test_autoreset_can_be_switched_off(rtl_box, monkeypatch):
    monkeypatch.setenv("MESHFORGE_SDR_AUTORESET", "0")
    rtl_box(); _, row = rtl_box(); rtl_box()
    assert rtl_box.resets.calls == [] and "off" in row["usb_reset_held"]


def _stamp_of(monkeypatch, source):
    orig = si.Path.read_text
    monkeypatch.setattr(si.Path, "read_text", lambda self, *a, **k:
                        source if self.name == "sdr_interference.py" else orig(self, *a, **k))
    try:
        return si.analysis_stamp()
    finally:
        monkeypatch.undo()


def test_the_recovery_knobs_do_not_move_the_analysis_stamp(monkeypatch):
    """26469f3d added three UPPER-CASE recovery constants; the stamp hashes
    upper-case constants, so the deploy split every SDR box's recurrence
    history (moc1 AND moc5) though no number a row carries changed."""
    src = (_ROOT / "scripts" / "sdr_interference.py").read_text()
    base = _stamp_of(monkeypatch, src)
    for name in ("RTL_RESET_AFTER", "RTL_RESET_GIVE_UP", "USBRESET_TIMEOUT_S", "_UNSTAMPED_CONSTANTS"):
        mutated = src.replace(f"\n{name} = ", f"\n{name} = 99 + ", 1)
        assert mutated != src
        assert _stamp_of(monkeypatch, mutated) == base, name


def test_an_analysis_constant_still_moves_the_stamp(monkeypatch):
    src = (_ROOT / "scripts" / "sdr_interference.py").read_text()
    mutated = src.replace("\nBURSTS_AC = 4", "\nBURSTS_AC = 5", 1)
    assert mutated != src
    assert _stamp_of(monkeypatch, mutated) != _stamp_of(monkeypatch, src)


# --- the radio waterfall's recorder (utils.sdr_spectrum, 2027-01-01)

def test_the_spectrum_recorder_changes_no_verdict_and_marks_what_it_saw():
    import base64
    from utils import sdr_spectrum as sp
    tone = _with_carrier(Q906, 906.3, 906.9, above_db=40)
    cap = lambda c, g: (None, "gone") if c > 909 else (NEARTX * 0 + 32767, None) if c < 904 else (tone, None)
    rec = sp.Recorder(si.GAIN_AC)
    assert si.run_fleet(rec.wrap(cap), None, {}, []) == si.run_fleet(cap, None, {}, [])
    row = rec.row(1.0, "airspy")
    assert row["w"]["910.525"] is None and row["w"]["903.625"] is None   # dead, clipped: not "quiet"
    lv = base64.b64decode(row["w"]["906.300"])
    assert len(lv) == sp.BINS and "error" not in row
    top = max(range(sp.BINS), key=lambda i: lv[i])
    assert abs(906.3 - 1.2 + (top + .5) * 2.4 / sp.BINS - 906.9) < .03
    assert sorted(lv)[sp.BINS // 2] < 16 < lv[top]


def test_a_fault_in_the_recorder_costs_the_picture_not_the_run(monkeypatch):
    from utils import sdr_spectrum as sp
    monkeypatch.setattr(sp, "levels", lambda *a: 1 / 0)
    rec = sp.Recorder(si.GAIN_AC)
    assert si.run_fleet(rec.wrap(quiet_capture), None, {}, [])["windows"]["906.300"]["status"] == "ok"
    assert "ZeroDivisionError" in rec.row(1.0, "airspy")["error"]


def test_the_waterfall_asks_only_our_own_sdr_boxes_and_keeps_the_silent_one(tmp_path, monkeypatch):
    from utils import sdr_spectrum as sp
    f = tmp_path / "spectrum.jsonl"
    f.write_text("".join(json.dumps({"v": 1, "ts": t, "device": d, "half_mhz": 1.2, "w": {"906.300": None}}) + "\n"
                         for t, d in ((10.0, "airspy"), (99_000.0, "rtl"), (99_300.0, "airspy"), (9e9, "airspy"))) + "torn{")
    doc = sp.local_doc(f, now=99_400.0)
    assert [r[0] for r in doc["rows"]] == [99_300.0]
    assert sp.local_doc(tmp_path / "none.jsonl")["state"] == "absent"
    f.write_text("garbled\n")
    assert sp.local_doc(f, now=99_400.0)["state"] == "unreadable"
    monkeypatch.setattr(sp, "_cache", {})
    monkeypatch.setattr(sp, "_had_sdr", set())
    asked = []
    ask = lambda truth: sp.fleet_doc(truth, "me", 5000, lambda u, t: asked.append(u), lambda n: (n + ".lan", "dns"))
    silent = [{"state": "no_answer", "rows": [], "box": "a"}]
    assert ask({"boxes": [{"alias": "a", "sdr": {"line": "x"}}, {"alias": "b"}]})["boxes"] == silent
    assert asked == ["http://a.lan:5000/fleet/spectrum?here=1"]
    # the same box gone dark carries no sdr key any more: it stays, and a box we never heard is named
    gone = ask({"boxes": [{"alias": "a", "reachable": {"state": "dark"}}, {"alias": "b", "reachable": {"state": "dark"}}]})
    assert gone["boxes"] == silent and gone["unknown"] == ["b"] and len(asked) == 1


def test_another_box_answer_is_whole_or_malformed_and_its_clock_is_put_right():
    from utils import sdr_spectrum as sp
    good = {"state": "ok", "half_mhz": 1.2, "bins": 96, "device": "airspy", "generated_at": 4600.0,
            "rows": [[4500.0, {"906.300": "A" * 128, "903.625": None}]]}
    got = sp.checked(good, 1000.0)
    assert got["rows"][0][0] == 900.0 and got["clock_off_s"] == 3600
    for bad in ({"rows": [None]}, {"rows": {"a": 1}}, {"rows": [[1, {"906.300": "A"}]]}, {"bins": 1e9},
                {"half_mhz": None}, {"generated_at": float("inf")}, {"generated_at": 10 ** 400}, {"rows": [[float("nan"), {}]]}, {"state": "splendid"}, {"rows": good["rows"] * 301}):
        assert sp.checked(dict(good, **bad), 1000.0) == {"state": "malformed", "rows": []}, bad
    assert sp.checked(None, 1000.0)["state"] == "no_answer"
