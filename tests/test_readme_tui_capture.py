"""scripts/readme_tui_capture.py — the pure parts, no whiptail, no pyte.

The PTY capture itself runs on CI in `.github/workflows/readme_tui_capture.yml`
(real whiptail). What is pinned here: the SVG writer keeps cells on the grid,
and the leak check REFUSES a LAN address, a fleet hostname, and this box's
own hostname (MF015/MF014) — each with a planted violation and a clean control.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import readme_tui_capture as cap  # noqa: E402

COMMITTED = ROOT / "docs" / "img" / "readme" / "tui_main_menu.svg"


def _grid(lines, fg="#000000", bg="#aaaaaa"):
    return [[(c, fg, bg) for c in line] for line in lines]


def test_svg_places_each_chunk_on_its_grid_column():
    svg = cap.grid_to_svg(_grid(["│  1 Dash   x │"]), "t")
    xs = [float(x) for x in re.findall(r'<text x="([\d.]+)"', svg)]
    # chunks split on 2+ spaces: "│", "1 Dash", "x │"
    assert xs == [0.0, round(3 * cap.CELL_W, 1), round(12 * cap.CELL_W, 1)]
    assert "1 Dash" in svg


def test_svg_escapes_markup():
    svg = cap.grid_to_svg(_grid(["<Ok> & <Exit>"]), "a<b")
    assert "&lt;Ok&gt; &amp; &lt;Exit&gt;" in svg
    assert "<title>a&lt;b</title>" in svg


def test_svg_has_no_timestamp_so_it_is_deterministic():
    g = _grid(["abc", "def"])
    assert cap.grid_to_svg(g, "t") == cap.grid_to_svg(g, "t")


def test_leak_check_refuses_a_lan_address():
    for ip in ("192.168.1.20", "10.0.0.5", "172.20.3.4"):
        assert cap.find_leaks(f"web client at {ip}:9443", hostname="x"), ip


def test_leak_check_refuses_a_fleet_hostname():
    assert cap.find_leaks("connected to " + "volcano" + "ai", hostname="x")


def test_leak_check_refuses_this_boxs_hostname():
    assert cap.find_leaks("status of mybox-pi", hostname="mybox-pi.local")


def test_leak_check_passes_a_clean_screen():
    # The control: a check that refuses everything would pass the plants.
    assert cap.find_leaks("MeshForge NOC v0.7.0-beta  1 Dashboard  <Ok>",
                          hostname="mybox-pi") == []


def test_committed_capture_is_leak_free():
    text = " ".join(re.findall(r">([^<]*)</text>", COMMITTED.read_text(encoding="utf-8")))
    assert "Dashboard" in text          # it is the main menu, not an empty file
    assert cap.find_leaks(text) == []
