#!/usr/bin/env python3
"""state_audit.py — is every persistent path on THIS box in a backup layer?

Box-side half of utils.state_inventory (the repo half is
tests/test_state_inventory.py). Scans the live roots and prints PATHS ONLY —
never file contents (the scan touches key files; it stats them, never reads).

Exit: 0 clean · 1 findings (unlisted path / identity no layer captures)
      2 UNKNOWN (a root, the identity manifest, or a dir below the scan
        depth could not be read — never a pass)

Fix a finding by adding a StateSpec (with a layer, or a written reason) to
src/utils/state_inventory.py — or by teaching a layer's writer to capture it.

Usage: scripts/state_audit.py [--home DIR] [--etc DIR]
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from utils.paths import get_real_user_home  # noqa: E402
from utils.state_inventory import INVENTORY, audit  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--home", type=Path, default=None)
    ap.add_argument("--etc", type=Path, default=Path("/etc"))
    a = ap.parse_args(argv)
    home = a.home or get_real_user_home()
    r = audit(home=home, etc=a.etc)
    verdict = {0: "CLEAN", 1: "FINDINGS", 2: "UNKNOWN"}[r.exit_code]
    print(f"state_audit: {verdict} — {len(r.findings)} finding(s), "
          f"{len(r.unreadable)} unreadable, {len(r.truncated)} too deep, "
          f"{r.scanned_files} files walked, "
          f"{len(INVENTORY)} specs · identity_backup layer: {r.identity_layer}")
    for kind, path in r.findings:
        print(f"  ✗ {kind:<19} {path}")
    for kind, path in r.notices:
        print(f"  i {kind:<19} {path}  (old copy: memory repo git history)")
    for path in r.unreadable:
        print(f"  ? unreadable          {path}")
    for path in r.truncated:
        print(f"  ? too deep (unscanned) {path}")
    return r.exit_code


if __name__ == "__main__":
    sys.exit(main())
