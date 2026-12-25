"""update.sh adds crash-loop protection to an old rnsd.service, and nothing else.

2026-12-25 (Fable read of the Security screen): it rewrote the whole unit, so
one that ran as the operator became root, and its own start options were lost.
BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
"""
import subprocess
from pathlib import Path

import pytest

UPDATE = Path(__file__).resolve().parent.parent / "scripts" / "update.sh"
UNIT = "/etc/systemd/system/rnsd.service"
OLD = ("[Unit]\nDescription=Reticulum\nAfter=network-online.target\n\n[Service]\nType=simple\n"
       "User=op\nGroup=op\nExecStart=/home/op/venv/bin/rnsd --config /etc/reticulum --service\n"
       "Restart=always\n\n[Install]\nWantedBy=multi-user.target\n")


def _run(unit):
    text = UPDATE.read_text()
    i = text.index("# Update rnsd.service (system-level) if it exists\n")
    block = text[i:text.index("\n# Deploy the rnsd IPv6-DAD", i)]
    assert UNIT in block
    r = subprocess.run(["bash", "-euc", "GREEN=; NC=; YELLOW=; SVC_UPDATED=false\n"
                        + block.replace(UNIT, str(unit)) + "\necho \"updated=$SVC_UPDATED\""],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_an_old_unit_keeps_everything_it_had(tmp_path):
    unit = tmp_path / "rnsd.service"
    unit.write_text(OLD)
    unit.chmod(0o644)
    assert "updated=true" in _run(unit)
    new = unit.read_text().splitlines()
    assert [ln for ln in new if not ln.startswith("StartLimit")] == OLD.splitlines()
    # in [Unit], where systemd reads them
    assert set(new[1:new.index("[Service]")]) >= {"StartLimitIntervalSec=60", "StartLimitBurst=5"}
    assert "User=root" not in new and unit.stat().st_mode & 0o777 == 0o644


def test_a_current_unit_is_not_touched(tmp_path):
    unit = tmp_path / "rnsd.service"
    unit.write_text(OLD.replace("[Unit]\n", "[Unit]\nStartLimitBurst=9\n"))
    before = unit.read_text()
    assert "updated=false" in _run(unit) and unit.read_text() == before


@pytest.mark.parametrize("body", ["", "[Service]\nExecStart=/bin/x\n"])
def test_a_unit_without_a_unit_section_is_left_and_said(tmp_path, body):
    unit = tmp_path / "rnsd.service"
    unit.write_text(body)
    out = _run(unit)
    assert "updated=false" in out and "NOT updated" in out and unit.read_text() == body


def test_no_unit_is_nothing_to_do(tmp_path):
    assert _run(tmp_path / "rnsd.service").strip() == "updated=false"
