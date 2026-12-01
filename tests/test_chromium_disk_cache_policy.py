"""update.sh caps Chromium's disk cache with a MANAGED POLICY, so the cap lives
in the repo and is re-applied by every update — never a hand-placed file or a
manual `rm` (operator 2026-12-01: "i need this to be maintainable and not a
manual rm").

Measured that day on the manager (the one desktop box): ~/.cache/chromium =
2.5 GB (Cache 1.9 GB + Code Cache 635 MB), root fs 72%. Chromium enforces the
cap itself (evicting as it goes); deleting a live browser's cache from a cron
would race the browser. Installed only where Chromium is installed — the
headless fleet gets nothing. ⚠️ DiskCacheSize bounds the HTTP cache only;
Code Cache (js/wasm) sizes itself separately (Fable r1, unmeasured) — so this
is not a cap on the whole ~/.cache/chromium.

Runs the REAL update.sh block with its paths pointed at a sandbox.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO = Path(__file__).parent.parent
UPDATE = REPO / "scripts" / "update.sh"
POLICY = REPO / "templates" / "chromium" / "policies" / "managed" / "meshforge-disk-cache.json"
START = "# Cap Chromium's disk cache with a managed policy."


def _block() -> str:
    text = UPDATE.read_text()
    i = text.index(START)
    j = text.index("\nfi\n", i) + len("\nfi\n")
    return text[i:j]


def _run(tmp_path: Path, *, chromium: bool) -> tuple[subprocess.CompletedProcess, Path]:
    etc = tmp_path / "etc-chromium"
    if chromium:
        etc.mkdir(exist_ok=True)
    block = _block().replace("/etc/chromium", str(etc))
    script = f'GREEN=""; NC=""; INSTALL_DIR="{REPO}"\n{block}\n'
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    return p, etc / "policies" / "managed" / POLICY.name


def test_the_policy_sets_only_a_bounded_disk_cache():
    doc = json.loads(POLICY.read_text())
    assert list(doc) == ["DiskCacheSize"]
    # bounded, and big enough to still be a cache: 64 MB .. 1 GB
    assert 64 * 2**20 <= doc["DiskCacheSize"] <= 2**30


def test_installs_once_then_is_idempotent(tmp_path):
    first, dst = _run(tmp_path, chromium=True)
    assert first.returncode == 0, first.stderr
    assert dst.read_text() == POLICY.read_text()
    assert "installed" in first.stdout
    second, _ = _run(tmp_path, chromium=True)
    assert second.returncode == 0, second.stderr
    assert "already current" in second.stdout


def test_a_box_without_chromium_gets_nothing(tmp_path):
    p, dst = _run(tmp_path, chromium=False)
    assert p.returncode == 0, p.stderr
    assert not dst.exists()
    assert not (tmp_path / "etc-chromium").exists()


def test_never_restarts_or_kills_the_browser():
    b = _block()
    for word in ("systemctl", "pkill", "kill ", "rm "):
        assert word not in b, word
