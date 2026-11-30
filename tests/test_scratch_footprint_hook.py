"""The writer sees its own scratch pile (2026-11-29: 7.4 GB of one session's
mutants in tmpfs -> memcg OOM took the user manager)."""

import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

import scratch_footprint_hook as h  # noqa: E402

SID = "9ca589f9-0316-44f7-9b21-63892e5bada9"
NOW = 1_800_000_000.0


@pytest.fixture
def root(tmp_path):
    d = tmp_path / "claude-1000" / "-opt-meshforge" / SID
    d.mkdir(parents=True)
    return tmp_path / "claude-1000", d


def _fs(pct):
    size = 8 << 30
    return lambda path: (pct, int(size * (100 - pct) / 100), size)


class TestMessage:

    def test_quiet_under_both_thresholds(self):
        assert h.message(10 << 20, False, (20.0, 6 << 30, 8 << 30)) is None

    def test_own_pile_over_a_gib_speaks_even_on_an_empty_tmpfs(self):
        m = h.message(2 << 30, False, (9.0, 7 << 30, 8 << 30))
        assert "2048 MB in THIS session's scratch" in m and "~/.cache" in m

    def test_a_full_tmpfs_speaks_even_for_a_small_session(self):
        m = h.message(1 << 20, False, (91.0, 700 << 20, 8 << 30))
        assert "91% used" in m

    def test_a_lower_bound_is_said(self):
        assert "≥" in h.message(2 << 30, True, None)

    def test_unreadable_fill_is_said_not_hidden(self):
        assert "/tmp fill unreadable" in h.message(2 << 30, False, None)


class TestRun:

    def test_planted_pile_fires_then_is_throttled(self, root, monkeypatch):
        r, d = root
        (d / "mutants").mkdir()
        (d / "mutants" / "copy.bin").write_bytes(b"\0" * 4096)
        monkeypatch.setattr(h, "OWN_WARN_BYTES", 4096)
        monkeypatch.setattr(h, "fs_used_pct", _fs(20.0))
        assert h.run({"session_id": SID}, root=str(r), now=NOW)
        assert h.run({"session_id": SID}, root=str(r), now=NOW + 10) is None
        assert h.run({"session_id": SID}, root=str(r), now=NOW + h.REMIND_S + 1)

    def test_walk_is_cached_then_refreshed(self, root, monkeypatch):
        r, d = root
        monkeypatch.setattr(h, "fs_used_pct", _fs(20.0))
        monkeypatch.setattr(h, "OWN_WARN_BYTES", 4096)
        assert h.run({"session_id": SID}, root=str(r), now=NOW) is None
        (d / "big.bin").write_bytes(b"\0" * 8192)
        assert h.run({"session_id": SID}, root=str(r), now=NOW + 5) is None   # cached
        assert h.run({"session_id": SID}, root=str(r), now=NOW + h.WALK_EVERY_S + 1)

    def test_a_clock_step_back_rewalks(self, root, monkeypatch):
        r, d = root
        monkeypatch.setattr(h, "fs_used_pct", _fs(20.0))
        monkeypatch.setattr(h, "OWN_WARN_BYTES", 4096)
        assert h.run({"session_id": SID}, root=str(r), now=NOW) is None
        (d / "big.bin").write_bytes(b"\0" * 8192)
        assert h.run({"session_id": SID}, root=str(r), now=NOW - 3600)

    @pytest.mark.parametrize("sid", ["", "../x", ".", "nope"])
    def test_no_such_session_is_silent(self, root, sid):
        r, _ = root
        assert h.run({"session_id": sid}, root=str(r), now=NOW) is None

    def test_walk_budget_says_lower_bound(self, root):
        _, d = root
        for i in range(5):
            (d / f"f{i}").write_bytes(b"x")
        size, lower = h.walk_size(str(d), budget=2)
        assert lower

    def test_symlinks_are_never_followed(self, root, tmp_path):
        _, d = root
        big = tmp_path / "elsewhere.bin"
        big.write_bytes(b"\0" * 65536)
        os.symlink(big, d / "link")
        assert h.walk_size(str(d))[0] < 65536


def test_the_hook_never_fails_a_tool_call():
    """Garbage stdin -> exit 0, nothing printed (advisory only)."""
    p = subprocess.run([sys.executable, h.__file__], input="not json",
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and p.stdout == ""


def test_output_is_a_posttooluse_envelope(root, monkeypatch, capsys):
    r, d = root
    monkeypatch.setattr(h, "OWN_WARN_BYTES", 0)
    monkeypatch.setattr(h, "fs_used_pct", _fs(20.0))
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(r.parent))
    monkeypatch.setattr(h.os, "getuid", lambda: 1000)
    monkeypatch.setattr(h.sys, "stdin", type("S", (), {"read": lambda self: json.dumps({"session_id": SID})})())
    assert h.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "scratch footprint" in out["hookSpecificOutput"]["additionalContext"]
