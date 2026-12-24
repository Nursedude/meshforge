"""A PASSED run removes the ``--basetemp`` it filled, when that is RAM.

2026-12-24: two green ad-hoc runs left 383 MB in a tmpfs /tmp; the next full
suite ran out of space at 94 % with 559 false failures, and on a Pi a full /tmp
is a box down. pytest never cleans an explicit ``--basetemp`` at the end (it
only wipes it at the START of the next run), so every such run leaked.

Not ``tmp_path_retention_policy = "failed"``: that frees names DURING the run and
made four tests read another test's files (measured and reverted 2026-07-28).

The same file is in MeshForge and MeshAnchor: change both.
"""
import os
import shutil
import stat
import sys


def fs_type(path, mountinfo="/proc/self/mountinfo"):
    """The filesystem type holding ``path``; None when it cannot be told."""
    try:
        real = os.path.realpath(path)
        best, kind = "", None
        with open(mountinfo) as f:
            for line in f:
                left, _, right = line.partition(" - ")
                mount = left.split()[4].replace("\\040", " ")
                if ((real == mount or real.startswith(mount.rstrip("/") + "/"))
                        and len(mount) >= len(best)):
                    best, kind = mount, right.split()[0]
        return kind
    except (OSError, IndexError, UnicodeDecodeError):
        return None


def clean(config, exitstatus, kind=fs_type):
    """Remove it and return its path, or None when it is not ours to remove."""
    if int(exitstatus) != 0 or hasattr(config, "workerinput"):
        return None                  # a failure keeps its evidence
    if not getattr(config.option, "basetemp", None):
        return None                  # pytest's own numbered dirs have retention
    # Set only once pytest itself wiped and re-made the dir for THIS run. A run
    # that never asked for a temp dir leaves whatever was there alone.
    made = getattr(getattr(config, "_tmp_path_factory", None), "_basetemp", None)
    if made is None or kind(str(made)) not in ("tmpfs", "ramfs"):
        return None
    top = str(made)
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            return None
        # Tests chmod dirs to 0; open real dirs up first, never through a link.
        os.chmod(top, 0o700)
        for base, dirs, _files in os.walk(top):
            for d in dirs:
                p = os.path.join(base, d)
                if stat.S_ISDIR(os.lstat(p).st_mode):
                    os.chmod(p, 0o700)
        shutil.rmtree(top)
    except OSError as e:
        print(f"basetemp_clean: {top} not removed, still in RAM: {e}", file=sys.stderr)
        return None
    return top
