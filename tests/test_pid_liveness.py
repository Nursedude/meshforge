"""One seam for "did that process die?" in tests (CI flake, 2026-12-09).

`TestDumpDomIsBounded::test_a_grandchild_holding_the_pipe_cannot_outlive_the_bound`
failed on CI twice (11-23 `3eb8a939`, 12-09 `07b78b63` run 48459948795 attempt
1: "grandchild(ren) leaked past the timeout: [117380]"). The group SIGKILL
worked; the grandchild's parent died with it, so the grandchild was a ZOMBIE
waiting for init to reap it — and `os.kill(pid, 0)` succeeds on a zombie.
A zombie has released its memory, fds and pipe: it is dead for every purpose
those tests ask about. The sibling (`test_lab_propagation_soak`) polled
instead; two private copies of one question drift, so both now ask here.
"""

import os
import subprocess
import time

import pytest

from tests._pid_liveness import pid_gone, pid_state

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc/self"),
                                reason="needs Linux /proc")


def _zombie():
    """Our own exited, un-reaped child: a zombie until we wait() it."""
    p = subprocess.Popen(["/bin/true"])
    deadline = time.monotonic() + 5
    while pid_state(p.pid) != "Z" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pid_state(p.pid) == "Z", "fixture never produced a zombie"
    return p


def test_the_old_check_calls_a_zombie_alive():
    """The defect, pinned: this is what both tests used to ask."""
    p = _zombie()
    try:
        os.kill(p.pid, 0)                    # no ProcessLookupError: "alive"
    finally:
        p.wait()


def test_a_zombie_is_gone():
    p = _zombie()
    try:
        t0 = time.monotonic()
        assert pid_gone(p.pid, timeout_s=5.0)
        assert time.monotonic() - t0 < 1.0, "a zombie must not wait out the bound"
    finally:
        p.wait()


def test_a_running_process_is_not_gone():
    p = subprocess.Popen(["sleep", "30"])
    try:
        t0 = time.monotonic()
        assert not pid_gone(p.pid, timeout_s=0.3)
        assert time.monotonic() - t0 >= 0.3, "gave up before its bound"
    finally:
        p.kill()
        p.wait()


def test_a_reaped_pid_is_gone():
    p = subprocess.Popen(["/bin/true"])
    p.wait()
    assert pid_gone(p.pid, timeout_s=0.5)


def test_a_process_that_dies_inside_the_bound_is_gone():
    p = subprocess.Popen(["sleep", "0.3"])
    try:
        assert pid_gone(p.pid, timeout_s=5.0)
    finally:
        p.wait()


def test_r1_a_foreign_zombie_is_gone(monkeypatch):
    """EPERM says the entry exists — it may still be a zombie (review r1)."""
    from tests import _pid_liveness as pl

    def eperm(pid, sig):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(pl.os, "kill", eperm)
    monkeypatch.setattr(pl, "pid_state", lambda pid: "Z")
    assert pl.pid_gone(12345, timeout_s=0)
    monkeypatch.setattr(pl, "pid_state", lambda pid: "S")
    assert not pl.pid_gone(12345, timeout_s=0)
