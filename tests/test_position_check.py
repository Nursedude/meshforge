"""No exact map position in the repository (lint MF031).

BYTE-IDENTICAL in MeshForge and MeshAnchor. The positions here are put together
from pieces: written whole, they would trip the check they test.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("position_check", ROOT / "scripts" / "position_check.py")
pc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pc)

LAT, LON = "48." + "858370", "2." + "294481"          # a tower everybody knows
WEST = "-122." + "419416"


@pytest.mark.parametrize("line", [
    f"latitude={LAT}", f'"lat": {LAT},', f"  Longitude: {WEST}", f"lng = '{WEST}'",
    f"--setlat {LAT} --setlon {LON}", f"Example: {LAT}, {LON}", f"[{WEST}, {LAT}]",
    f"spot(48.8583,{WEST})", "latitude_i: 488" + "583701", '"latitudeI": 488' + "583701",
    f"radio_lat={LAT}", f"homeLat: {LAT}", f"LAT_HOME = {LAT}", f"| kiosk | {LAT} | {LON} |",
    f"?mlat={LAT}&x", f"{LAT};{LON}", f"q={LAT}%2C{LON}", f"latDeg = {LAT}", f"lon | {LON}",
    # how Python prints latitudeI * 1e-7
    f'"latitude": {LAT}0000003,', f"--setlat {LAT}0000003", f"lat, lon = {LAT}, {LON}0000004", '"longitude_i": -1224' + "194163",
])
def test_an_exact_position_is_found(line):
    assert pc.exact_positions("first\n" + line) == [2]


def test_a_prompt_that_names_it_on_an_earlier_line():
    """The two screens that showed a home for a year were written like this."""
    text = f'inputbox(\n    "Latitude",\n    "Enter it in degrees:"\n    "Example: {LAT}",\n)'
    assert pc.exact_positions(text) == [4]


@pytest.mark.parametrize("line", [
    "latitude=48.8584, longitude=2.2945", "Example: 21.3069, -157.8583", "lat 48.86",
    "latitude_i: 488584000", "freq = 906.875000", "ratio 0." + "621371192 of it",
    "x in (72." + "79951338656247, 49." + "996234150603414)", "MAX_MERCATOR_LAT = 85." + "0511287798",
    "version 1.3.9, 20.3.12345", "the flat rate is late",
    "latency 12." + "345678", "LongFast 12." + "34567", "7.07400, 14.07400", "lat ok, voltage=4.122000",
    "latitude = 906.123456", "lat = 48.8584" + "00000001",
])
def test_a_public_place_or_another_number_passes(line):
    assert pc.exact_positions(line) == []


def test_this_repository_has_none():
    assert pc.check(ROOT) == []


def _repo(tmp_path, name, body):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, timeout=30)
    return tmp_path


@pytest.mark.parametrize("name", [".claude/research/notes.md", "docs/a b.md", "src/x.py", "t.yaml"])
def test_every_tracked_text_file_is_read(tmp_path, name):
    root = _repo(tmp_path, name, f"one\nlat: {LAT}\n".encode() + b"\xff")
    assert pc.check(root) == [(name, 2)]


@pytest.mark.parametrize("name", ["a.json", "a.html", "a.csv", "a.txt"])
def test_data_files_are_read(tmp_path, name):
    assert pc.check(_repo(tmp_path, name, f"lat: {LAT}\n".encode())) == [(name, 1)]


@pytest.mark.parametrize("line", ["lat: 48." + "85837", "latitude_i: 488" + "583701"])
def test_every_shape_gets_through_the_whole_check(tmp_path, line):
    assert pc.check(_repo(tmp_path, "a.md", line.encode())) == [("a.md", 1)]


def test_a_drawing_is_left_out(tmp_path):
    assert pc.check(_repo(tmp_path, "a.svg", f"lat: {LAT}".encode())) == []


@pytest.mark.parametrize("how", ["color", "attribute", "info"])
def test_no_git_setting_hides_a_file(tmp_path, how):
    """Review r2: `git grep` picked the files, and these made it find none."""
    root = _repo(tmp_path, "notes/a.md", f"lat: {LAT}\n".encode())
    if how == "color":
        subprocess.run(["git", "-C", str(root), "config", "color.ui", "always"], check=True, timeout=30)
    elif how == "attribute":
        (root / ".gitattributes").write_text("notes/*.md binary\n")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, timeout=30)
    else:
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "attributes").write_text("*.md -diff\n")
    assert pc.check(root) == [("notes/a.md", 1)]


def test_nothing_to_look_at_is_could_not_look(tmp_path, monkeypatch):
    root = _repo(tmp_path, "a.md", f"lat: {LAT}\n".encode())
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "no-such-index"))
    with pytest.raises(OSError):
        pc.check(root)


def test_a_file_git_cannot_give_is_could_not_look(tmp_path):
    root = _repo(tmp_path, "a.md", f"lat: {LAT}\n".encode())
    sha = subprocess.run(["git", "-C", str(root), "rev-parse", ":a.md"], check=True,
                         capture_output=True, text=True, timeout=30).stdout.strip()
    (root / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    with pytest.raises(OSError):
        pc.check(root)


def test_what_is_committed_is_read_not_what_is_on_disk(tmp_path):
    """Review r1: refused, mended on disk, committed again without `git add`:
    the commit still held the position."""
    root = _repo(tmp_path, "a.md", f"lat: {LAT}\n".encode())
    (root / "a.md").write_text("lat: 48.86\n")
    assert pc.check(root) == [("a.md", 1)]
    (root / "a.md").unlink()
    assert pc.check(root) == [("a.md", 1)]


def test_a_name_that_is_not_utf8_is_still_reported(tmp_path, monkeypatch, capsys):
    import os
    root = _repo(tmp_path, "scripts/x.md", b"x\n")
    with open(os.fsencode(str(root)) + b"/caf\xe9.md", "wb") as f:
        f.write(f"lat: {LAT}\n".encode())
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, timeout=30)
    monkeypatch.setattr(pc, "__file__", str(root / "scripts" / "position_check.py"))
    assert pc.main() == 1 and "caf" in capsys.readouterr().out


def test_a_picture_is_not_text(tmp_path):
    assert pc.check(_repo(tmp_path, "p.bin", b"\0\0" + f"lat: {LAT}".encode())) == []


def test_the_report_never_repeats_the_position(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path, "scripts/a.md", f"lat: {LAT}\n".encode())
    monkeypatch.setattr(pc, "__file__", str(root / "scripts" / "position_check.py"))
    assert pc.main() == 1
    out = capsys.readouterr().out
    assert "scripts/a.md:1" in out and LAT[:6] not in out


def test_could_not_look_is_not_a_pass(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pc, "__file__", str(tmp_path / "no" / "position_check.py"))
    assert pc.main() == 2 and "UNKNOWN" in capsys.readouterr().out


@pytest.mark.parametrize("planted", [True, False])
def test_the_commit_gate_stops_a_commit_of_notes_alone(tmp_path, planted):
    """The real lint.py, as the hook calls it, on a repository of ours."""
    where = LAT if planted else "48.86"
    root = _repo(tmp_path, ".claude/research/notes.md", f"lat: {where}\n".encode())
    (root / "scripts").mkdir()
    for name in ("lint.py", "position_check.py"):
        (root / "scripts" / name).write_text((ROOT / "scripts" / name).read_text())
    r = subprocess.run([sys.executable, "scripts/lint.py", "--staged", "--severity", "error"],
                       cwd=root, capture_output=True, text=True, timeout=60)
    assert ("MF031" in r.stdout) is planted, r.stdout + r.stderr
    assert "Traceback" not in r.stderr
    if planted:     # (without one, MeshForge's other rules still refuse an empty repository)
        assert r.returncode != 0


def test_the_commit_gate_does_not_pass_what_it_could_not_look_at(tmp_path):
    root = _repo(tmp_path, "notes.md", b"nothing here\n")
    (root / "scripts").mkdir()
    (root / "scripts" / "lint.py").write_text((ROOT / "scripts" / "lint.py").read_text())
    r = subprocess.run([sys.executable, "scripts/lint.py", "--staged", "--severity", "error"],
                       cwd=root, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "MF031" in r.stdout and "could not look" in r.stdout


def test_a_job_runs_it_on_every_branch():
    """Research branches are pushed from sessions that never run our hooks."""
    text = (ROOT / ".github" / "workflows" / "private_details.yml").read_text()
    assert "branches: ['**']" in text and "run: python3 -I scripts/position_check.py\n" in text
    assert "continue-on-error" not in text and "\n    if:" not in text
