#!/usr/bin/env python3
"""Drive the real Software Updates screen on a THROWAWAY box, answering Yes.

Used by .github/workflows/repair_drill.yml. It installs packages for real, so
it refuses to run unless MF_THROWAWAY_BOX=1. Exit 0 = the screen said
Repaired and named Reticulum.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path[:0] = [str(SRC), str(SRC / "launcher_tui")]


class Dialog:
    """Prints every screen; picks "Update MeshForge" once, then Back."""

    def __init__(self):
        self.picks = ["meshforge", "back"]
        self.repaired = ""

    def menu(self, title, text, choices, **kw):
        return self.picks.pop(0)

    def _show(self, title, text, **kw):
        if title == "Repaired":
            self.repaired = text
        print(f"--- {title}\n{text}\n", flush=True)

    msgbox = infobox = textbox = _show

    def yesno(self, title, text, **kw):
        self._show(title, text)
        # never let a newer origin/main change the code under test
        return title == "Repair / Reinstall"


def main() -> int:
    if os.environ.get("MF_THROWAWAY_BOX") != "1":
        print("refused: this installs packages; set MF_THROWAWAY_BOX=1 on a box to throw away")
        return 2
    from handlers.updates import UpdatesHandler
    dialog = Dialog()
    handler = UpdatesHandler()
    handler.ctx = SimpleNamespace(dialog=dialog, safe_call=lambda label, fn: fn())
    handler.execute("updates")
    return 0 if "[OK  ] Reticulum" in dialog.repaired else 1


if __name__ == "__main__":
    sys.exit(main())
