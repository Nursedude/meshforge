#!/usr/bin/env python3
"""Remove ONE suite run's private temp dir — run_suite.sh's ExecStopPost (2026-12-14).

Usage::

    suite_tmp_clean.py <MF_SUITE_TMP_BASE>/mf-suite-<id>

Runs from the transient unit's ExecStopPost, so it fires after success,
failure, SIGINT, an OOM kill or SIGKILL — the cases pytest's own atexit
cleanup misses here (a stranded run is ~1.1 GB of a 3 GB tmpfs = RAM).

It deletes ONLY a dir that is provably a suite run dir: an absolute,
normalized path whose parent is exactly the (realpath'd) base
(``MF_SUITE_TMP_BASE``, default ``/tmp``) and whose name fully matches
``mf-suite-<[A-Za-z0-9._-]+>``; never a symlink (lstat), never anything else.
Tests chmod dirs to 0 / 0500, so every real dir in the tree is made 0700
BEFORE the delete (r1: a retry-on-error hook crashed on a mode-0 dir under
Python 3.13 and stranded the run). Links are never chmod'ed or followed.
Exit: 0 removed or already absent, 1 removal failed, 2 refused.
"""

import os
import re
import shutil
import stat
import sys

NAME = re.compile(r"mf-suite-[A-Za-z0-9._-]+")


def _refuse(why: str) -> int:
    print("suite_tmp_clean: REFUSED: %s" % why, file=sys.stderr)
    return 2


def _open_up(top: str) -> None:
    """chmod 0700 every real directory under top, top-down, before listing it."""
    os.chmod(top, 0o700)
    for dirpath, dirnames, _files in os.walk(top, topdown=True, followlinks=False):
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if stat.S_ISDIR(os.lstat(p).st_mode):
                os.chmod(p, 0o700)


def main(argv) -> int:
    if len(argv) != 2:
        return _refuse("usage: suite_tmp_clean.py <base>/mf-suite-<id>")
    path = argv[1]
    base = os.path.realpath(os.environ.get("MF_SUITE_TMP_BASE", "/tmp"))
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        return _refuse("%r is not an absolute normalized path" % path)
    if os.path.dirname(path) != base:
        return _refuse("%r is not directly under %s" % (path, base))
    if not NAME.fullmatch(os.path.basename(path)):
        return _refuse("%r is not named mf-suite-<id>" % path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return _refuse("%r is a symlink or not a directory" % path)
    try:
        _open_up(path)
        shutil.rmtree(path)
    except OSError as e:
        print("suite_tmp_clean: could not remove %s: %s" % (path, e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
