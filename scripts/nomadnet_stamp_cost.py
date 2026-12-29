#!/usr/bin/env python3
"""Turn off NomadNet's costly stamp for the inbox a MeshForge gateway delivers to.

NomadNet 1.5.2 writes `required_stamp_cost = 20` into every NEW user's config:
each sender must first find a stamp, about a million tries. The gateway is a
sender. On the drill boxes one message took 8 s to over 5 min (2026-12-28), and
LXMF finds stamps one message at a time, holding the rest in memory. With no
stamp the fleet's median is 0.1 s.

Only the default (20) is changed, after a backup. Another value was chosen by a
person: it is reported and left alone. Run as the user who owns the config.

    nomadnet_stamp_cost.py --home /home/<user> [--dry-run]

Exit: 0 no stamp is asked for / 10 it was 20 and is off now (or would be, with
--dry-run) / 3 another cost is set, left alone / 2 UNKNOWN, nothing changed.
"""
import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_COST = 20
OFF, CHANGED, CHOSEN, UNKNOWN = 0, 10, 3, 2
_SECTION = re.compile(r"^\s*(\[+)\s*([^\[\]]+?)\s*\]+\s*(?:#.*)?$")
_KEY = re.compile(r"""^(\s*required_stamp_cost\s*=\s*)(["']?)([^#"'\s]*)\2(\s*(?:#.*)?)$""")


def find(lines):
    """[(line number, value)] of the setting inside [client]; it counts nowhere else."""
    section, hits = None, []
    for n, line in enumerate(lines):
        if m := _SECTION.match(line):
            section = m.group(2) if m.group(1) == "[" else None     # [[x]] is inside another
        elif section == "client" and re.match(r"^\s*required_stamp_cost\b", line):
            k = _KEY.match(line)
            hits.append((n, k.group(3) if k else None))
    return hits


def cost(value):
    """As NomadNet reads it: 0 for none or a number not above 0; None = not a number."""
    if value.lower() == "none":
        return 0
    return max(0, int(value)) if re.fullmatch(r"[+-]?\d+", value) else None


def config_path(home, etc=Path("/etc/nomadnetwork")):
    """The config NomadNet loads: the first of these folders that has one."""
    home = Path(home)
    for folder in (etc, home / ".config" / "nomadnetwork"):
        if (folder / "config").exists():
            return folder / "config"
    return home / ".nomadnetwork" / "config"


def replace(path, text):
    """All of it or none of it, with the mode it had."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".stamp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(home, dry_run=False):
    path = Path(home) / ".nomadnetwork" / "config"
    try:
        path = config_path(home)
        path = path.resolve(strict=True)                # a symlink stays one
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"UNKNOWN: could not read NomadNet's config {path}: {e}")
        return UNKNOWN
    lines = text.splitlines(keepends=True)
    hits = find([ln.rstrip("\r\n") for ln in lines])
    if not hits:
        print(f"NomadNet asks senders for no stamp (not set in {path}).")
        return OFF
    value = cost(hits[0][1]) if len(hits) == 1 and hits[0][1] else None
    if value is None:
        print(f"UNKNOWN: required_stamp_cost in {path} could not be read; nothing changed.")
        return UNKNOWN
    n = hits[0][0]
    if value == 0:
        print(f"NomadNet asks senders for no stamp ({path}).")
        return OFF
    if value != DEFAULT_COST:
        print(f"NomadNet asks every sender for a stamp of cost {value}. You chose that, so it stays.")
        print("The gateway must find one per message: about 18 is quick, each step above doubles the time.")
        print(f"To turn it off: set required_stamp_cost = None in {path}, then restart NomadNet.")
        return CHOSEN
    if dry_run:
        print(f"(dry-run) would set required_stamp_cost = None (now {value}) in {path}")
        return CHANGED
    body = lines[n].rstrip("\r\n")
    lines[n] = _KEY.sub(r"\g<1>None\g<4>", body) + lines[n][len(body):]
    backup = path.with_name(f"{path.name}.bak.{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        with open(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, path.stat().st_mode & 0o777),
                  "w", encoding="utf-8", newline="") as f:
            f.write(text)
        replace(path, "".join(lines))
    except OSError as e:
        print(f"UNKNOWN: could not change {path}: {e}")
        return UNKNOWN
    print(f"Turned off NomadNet's stamp (required_stamp_cost was {value}, its default) in {path}.")
    print("Why: the gateway had to solve a puzzle for every message, seconds to minutes each.")
    print("What it means: anyone on Reticulum can write to this inbox without solving one.")
    print(f"Backup: {backup}. To undo, set it back to {value} and restart NomadNet.")
    return CHANGED


def main(argv=None):
    ap = argparse.ArgumentParser(description="Turn off NomadNet's default stamp cost for a gateway's inbox.")
    ap.add_argument("--home", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    return run(a.home, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
