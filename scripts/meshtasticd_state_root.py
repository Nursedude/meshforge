#!/usr/bin/env python3
"""Print the meshtasticd unit's state root (fsdir) — the dir holding the node
identity — for fleet_backup.sh. One line on stdout:

    SEEN <abs path> running|stopped|unknown    exit 0
    ABSENT                                     exit 3  (no meshtasticd unit here)
    UNOBSERVABLE <why>                         exit 2

The resolution lives in utils.radio_txpower_truth (one resolver, two
consumers: the radio tx-power pane and the backup). The backup runs this as
root: call it with `python3 -B` so no root-owned __pycache__ lands in the tree.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def main() -> int:
    try:
        from utils.radio_txpower_truth import (_systemctl_show, describe_state_root,
                                               unit_running, unit_state_root)
    except ImportError as e:
        print(f"UNOBSERVABLE resolver unimportable: {e}")
        return 2
    rc, line = describe_state_root(_systemctl_show("LoadState"), unit_state_root(),
                                   unit_running())
    print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main())
