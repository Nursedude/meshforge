#!/usr/bin/env python3
"""PostToolUse hook: the session that WRITES scratch sees its own pile.

Why (2026-11-29 12:34 HST, the lab Pi): one session's scratchpad grew to
7.4 GB of mutant copies and reruns in /tmp -- tmpfs, charged to
user-1000.slice under its 8 GB MemoryMax. The memcg OOM killed nomadnet,
then the user manager itself (every user unit + timer down). The warm-start
scratch block (``mini_dudeai.session_scratch``) deliberately leaves out the
CALLER's own working set, so the writer never saw a word about its pile.

What it says, and when (silence otherwise -- a line every call trains the
reader to skip it):

* this session's scratch >= ``OWN_WARN_BYTES``, or
* the tmpfs holding it >= ``FS_WARN_PCT`` used,

at most once per ``REMIND_S``. The size walk is budgeted (a lower bound is
SAID, never passed off as the total) and cached for ``WALK_EVERY_S``; the
filesystem reading is one ``statvfs``. Never raises, never blocks a tool:
any fault exits 0 with nothing printed (the hook is advisory; the page lives
in mini's ``memory_cap_engaged`` rule).
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Optional, Tuple

OWN_WARN_BYTES = 1 << 30          # 1 GiB of one session's scratch
FS_WARN_PCT = 70.0                # the tmpfs this sits on
WALK_EVERY_S = 120.0
REMIND_S = 300.0
WALK_BUDGET = 200_000             # entries; past it the size is a lower bound
STATE_NAME = ".footprint_hook.json"


def own_dir(root: str, session_id: str) -> Optional[str]:
    """``<root>/<project>/<session_id>`` for this session, or None."""
    if not session_id or "/" in session_id or session_id in (".", ".."):
        return None
    try:
        for proj in os.scandir(root):
            if proj.is_dir(follow_symlinks=False):
                p = os.path.join(proj.path, session_id)
                if os.path.isdir(p) and not os.path.islink(p):
                    return p
    except OSError:
        return None
    return None


def walk_size(path: str, budget: int = WALK_BUDGET) -> Tuple[int, bool]:
    """(bytes, lower_bound). Symlinks are never followed; hard links count once."""
    total, seen, n, stack = 0, set(), 0, [path]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            return total, True
        with it:
            for e in it:
                n += 1
                if n > budget:
                    return total, True
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    key = (st.st_dev, st.st_ino)
                    if key not in seen:
                        seen.add(key)
                        total += st.st_blocks * 512
    return total, False


def fs_used_pct(path: str) -> Optional[Tuple[float, int, int]]:
    """(used %, free bytes, size bytes) of the filesystem holding ``path``."""
    try:
        sv = os.statvfs(path)
    except OSError:
        return None
    size = sv.f_blocks * sv.f_frsize
    if size <= 0:
        return None
    free = sv.f_bavail * sv.f_frsize
    return 100.0 * (size - sv.f_bfree * sv.f_frsize) / size, free, size


def message(own_bytes: int, lower: bool, fs: Optional[Tuple[float, int, int]]) -> Optional[str]:
    """The warning, or None when under both thresholds."""
    over_own = own_bytes >= OWN_WARN_BYTES
    over_fs = fs is not None and fs[0] >= FS_WARN_PCT
    if not (over_own or over_fs):
        return None
    mb = own_bytes // (1 << 20)
    own = f"{'≥' if lower else ''}{mb} MB in THIS session's scratch"
    where = (f"/tmp tmpfs {fs[0]:.0f}% used ({fs[1] // (1 << 20)} MB free of "
             f"{fs[2] // (1 << 20)} MB)") if fs else "/tmp fill unreadable"
    return (f"🧹 scratch footprint: {own} · {where}. tmpfs is RAM charged to "
            "user-1000.slice — at the cap the OOM killer took the user manager "
            "(11-29). Put bulky copies (mutants, exports, reruns) under "
            "~/.cache/<name>/ and delete each when its round ends.")


def run(envelope: dict, *, root: str, now: float) -> Optional[str]:
    d = own_dir(root, str(envelope.get("session_id") or ""))
    if d is None:
        return None
    state_p = os.path.join(d, STATE_NAME)
    try:
        with open(state_p, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    walked = state.get("walked")
    if (not isinstance(walked, (int, float)) or not (0 <= now - walked < WALK_EVERY_S)):
        size, lower = walk_size(d)
        state.update(walked=now, size=size, lower=lower)
    msg = message(int(state.get("size") or 0), bool(state.get("lower")), fs_used_pct(d))
    said = state.get("said")
    if msg and isinstance(said, (int, float)) and 0 <= now - said < REMIND_S:
        msg = None
    if msg:
        state["said"] = now
    try:
        tmp = f"{state_p}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, state_p)
    except OSError:
        pass                     # a full tmpfs: still say it, just uncached
    return msg


def main() -> int:
    try:
        envelope = json.loads(sys.stdin.read() or "{}")
        root = os.path.join(os.environ.get("CLAUDE_CODE_TMPDIR") or "/tmp",
                            f"claude-{os.getuid()}")
        msg = run(envelope if isinstance(envelope, dict) else {}, root=root,
                  now=time.time())
    except Exception:
        return 0
    if msg:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": msg}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
