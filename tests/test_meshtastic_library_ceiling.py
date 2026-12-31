"""A new install takes the meshtastic library we tested, never "the newest".

Firmware 2.8 gives every node a new number; library 2.8 is not on PyPI yet
(2026-12-30), and the installer asked for plain `meshtastic`. ONE line decides:
requirements/core.txt.
"""
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts/lib/install_common.sh"


def test_the_shell_and_the_app_read_the_same_line():
    from utils.requirements_floor import meshtastic_spec, read_floor
    r = subprocess.run(["bash", "-c", f'MF_SCRIPT_DIR="{REPO}/scripts"; . "{LIB}"; mf_meshtastic_spec'],
                       capture_output=True, text=True, timeout=20)
    assert r.stdout.strip() == meshtastic_spec() == "meshtastic>=2.7.11,<2.8"
    assert meshtastic_spec("cli") == "meshtastic[cli]>=2.7.11,<2.8"
    assert read_floor("meshtastic") == "2.7.11"       # the Updates screen's reader


def test_an_unreadable_file_still_has_a_ceiling(tmp_path):
    from utils.requirements_floor import meshtastic_spec
    assert "<" in meshtastic_spec(path=tmp_path / "none")
    r = subprocess.run(["bash", "-c", f'MF_SCRIPT_DIR="{tmp_path}"; . "{LIB}"; mf_meshtastic_spec'],
                       capture_output=True, text=True, timeout=20)
    assert "<" in r.stdout


#: a command that runs or is shown, with the library's name and no range on it
_BARE = re.compile(
    r"""(?:\bpipx? install|\bpip3 install|pipx upgrade|ignore-installed|--upgrade|'install'|pip_install\(\[|^\s*spec = )"""
    r"""[^#\n]*?['" ]meshtastic(?:\[cli\])?(?![\w<>=~/.\[-])""")
#: not a command of ours: prose about the old fault, a planted string
_PROSE = {"scripts/guard_drill.py": 1, "src/launcher_tui/handlers/updates.py": 1}


def test_nothing_installs_or_suggests_the_newest():
    from utils.requirements_floor import meshtastic_spec
    ceiling = meshtastic_spec().split(",")[1]
    seen, bad = {}, []
    files = [p for top in ("src", "scripts", "docs") for p in (REPO / top).rglob("*")
             if p.suffix in (".py", ".sh", ".md") and "substack" not in p.parts]
    for p in files:
        rel = str(p.relative_to(REPO))
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if _BARE.search(ln):
                seen[rel] = seen.get(rel, 0) + 1
                bad.append(f"{rel}: {ln.strip()}")
            for hint in re.findall(r"install[^\n]*'meshtastic(?:\[cli\])?(<[\d.]+)'", ln):
                assert hint == ceiling, (rel, ln)
    assert seen == _PROSE, bad


@pytest.mark.parametrize("clock,dry,left_n", [("", "false", 20), ("20250101T000000Z", "false", 21),
                                              ("", "true", 31)])
def test_install_logs_are_kept_to_twenty(tmp_path, clock, dry, left_n):
    """20250101: a Pi without a clock battery; its own log sorts as the oldest."""
    logs = tmp_path / ".cache/meshforge/logs"
    logs.mkdir(parents=True)
    for i in range(30):
        (logs / f"install-202611{i:02d}T000000Z.log").write_text("x")
    (logs / "traffic.log").write_text("keep")
    (logs / "install-notes.txt").write_text("keep")
    r = subprocess.run(["bash", "-c", f'. "{LIB}"; DRY_RUN={dry}; [ -z "{clock}" ] || date() {{ echo "{clock}"; }}; '
                        'mf_log_init; mf_log_flush'], text=True,
                       capture_output=True, timeout=20, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    left = sorted(p.name for p in logs.glob("install-2*.log"))
    assert len(left) == left_n and ("install-20261100T000000Z.log" in left) is (dry == "true")
    assert (logs / "traffic.log").exists() and (logs / "install-notes.txt").exists()
    assert (logs / "install-latest.log").resolve(strict=True).name in left
