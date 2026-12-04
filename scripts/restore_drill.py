#!/usr/bin/env python3
"""RESTORE-1 monthly restore drill — read-only. Logic: src/utils/restore_drill.py.

  restore_drill.py              all legs, writes the result (exit 0 PASS / 1 FAIL / 2 UNKNOWN)
  restore_drill.py --status     last result + age (what the TUI shows)
  restore_drill.py --box NAME   that box's L4 (+ L1-L3 unless --no-offsite); never recorded
  restore_drill.py --cron-line  THE monthly crontab line for the manager box; harness_audit
                                FAILs unless that exact line is installed
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from utils.restore_drill import main  # noqa: E402

if __name__ == "__main__":
    rc = main()
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 — a full/closed stdout must not rewrite the verdict (r4)
        pass
    os._exit(rc)
