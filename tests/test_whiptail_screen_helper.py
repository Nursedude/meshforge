"""tests/_whiptail_screen.render must capture a SLOW whiptail, not a blank.

12-14 13:0x: honest_status FAILED on 5 consecutive screen cases of
test_compute_handler::test_f4_the_screen_shows_one_true_verdict_at_every_width
— every drawn row EMPTY — while the same cases pass 48/48 on an idle box. The
capture was a fixed 1.5 s wall-clock drain: a loaded box (a suite plus the
session's own scratch pytest) drew later than that, and the screen read blank.
A wall-clock bound measures the runner, not the code. The capture now waits for
whiptail's first output and then for the output to go idle.
"""
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _whiptail_screen as wt  # noqa: E402


@pytest.mark.skipif(not wt.available(), reason="whiptail not installed")
def test_a_whiptail_that_draws_late_is_still_captured(tmp_path, monkeypatch):
    real = shutil.which("whiptail")
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "whiptail").write_text(f"#!/bin/sh\nsleep 2.5\nexec {real} \"$@\"\n")
    (shim / "whiptail").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    rows = wt.render("hello late screen\n", tmp_path, title="LATE")
    assert any("LATE" in r for r in rows), "\n".join(rows)
    assert any("hello late screen" in r for r in rows), "\n".join(rows)


@pytest.mark.skipif(not wt.available(), reason="whiptail not installed")
def test_a_stall_between_backdrop_and_dialog_is_not_a_blank_screen(tmp_path, monkeypatch):
    # Fable 12-14: whiptail writes a blank backdrop, then the dialog. A stall
    # longer than IDLE_S between the two ended the capture on the backdrop.
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "whiptail").write_text(
        "#!/bin/sh\n"
        "printf '\\033[H\\033[2J'\n"          # a blank backdrop: clear screen
        "sleep 1.5\n"
        "printf 'STALLED-THEN-DRAWN\\r\\n'\n"
        "exec sleep 30\n")
    (shim / "whiptail").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    rows = wt.render("x\n", tmp_path, title="T")
    assert any("STALLED-THEN-DRAWN" in r for r in rows), "\n".join(rows)


@pytest.mark.skipif(not wt.available(), reason="whiptail not installed")
def test_a_whiptail_that_never_draws_is_still_blank_never_invented(tmp_path, monkeypatch):
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "whiptail").write_text("#!/bin/sh\nexec sleep 60\n")
    (shim / "whiptail").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(wt, "FIRST_OUTPUT_S", 1.0)
    rows = wt.render("x\n", tmp_path, title="NEVER")
    assert all(r == "" for r in rows)
