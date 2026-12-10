"""Test helper: did a process we signalled actually die? (CI flake 2026-12-09)

`os.kill(pid, 0)` answers "does a process-table entry exist" — and a ZOMBIE
has one until its parent (often init, asynchronously) reaps it. A zombie has
already released its memory, fds and pipes, so for every question the tests
ask ("did the group kill land?", "does anything still hold the pipe?") it is
dead. Asking os.kill read a correctly-killed grandchild as "leaked" on CI
(TestDumpDomIsBounded, 11-23 + 12-09). One seam, bounded poll, Z = gone.
Pinned by tests/test_pid_liveness.py.
"""

import os
import time
from typing import Optional


def pid_state(pid: int) -> Optional[str]:
    """The one-letter state from /proc/<pid>/stat ('R', 'S', 'Z', ...), or
    None when the pid is gone or /proc cannot say. The comm field may hold
    spaces or ')' — split after the LAST ')'."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return None


def _gone_now(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:                 # exists, owned by someone else —
        return pid_state(pid) in ("Z", "X")  # …and may itself be a zombie (r1)
    # The entry exists: a zombie ('Z') or dead ('X') entry is not a process.
    return pid_state(pid) in ("Z", "X")


def pid_gone(pid: int, timeout_s: float = 5.0, poll_s: float = 0.05) -> bool:
    """True once `pid` is gone or a zombie, polling up to `timeout_s`
    (monotonic). False = still a live process at the deadline."""
    deadline = time.monotonic() + timeout_s
    while True:
        if _gone_now(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)
