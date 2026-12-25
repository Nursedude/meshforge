"""Radio Off Root — run meshtasticd as its own user, check first, way back kept.

A surface over utils/radio_account.py, which does the work and proves it. The
switch and the way back run in a systemd unit of their own: closing this app or
losing the ssh session never stops them half way.

MeshAnchor carries the same file (MeshForge scripts/parity_check.py).
"""
import os
import subprocess
import sys

from handler_protocol import BaseHandler

TITLE = "Radio Off Root"
TOOL_UNIT = "meshtasticd-own-user-run"
_CHECK_TIMEOUT_S = 180
_WORK_TIMEOUT_S = 900       # stop, two copies, start, proof; and the same again back
_WHY = ("meshtasticd listens on the network. An older install runs it as root, so a "
        "flaw in it could reach the whole box. This moves it to its own user, with the "
        "node's identity, keys and channels.")


class RadioAccountHandler(BaseHandler):
    """Check, switch, and put back which user the radio service runs as."""

    handler_id = "radio_account"
    menu_section = "system"

    def menu_items(self):
        return [("radio_account", "Radio Off Root      meshtasticd as its own user", None)]

    def execute(self, action):
        if action == "radio_account":
            self._menu()

    def _menu(self):
        if os.geteuid() != 0:
            self.ctx.dialog.msgbox(TITLE, "This needs Admin mode: start the app with sudo.")
            return
        while True:
            choice = self.ctx.dialog.menu(TITLE, _WHY, [
                ("check", "Check        can this box switch? changes nothing"),
                ("switch", "Switch       off root, proven or put back"),
                ("undo", "Put Back     root again, same node"),
                ("back", "Back"),
            ])
            if choice in (None, "back"):
                return
            {"check": self._check, "switch": self._switch, "undo": self._undo}[choice]()

    # --- running the tool ----------------------------------------------------

    @staticmethod
    def _argv(*args):
        from utils import radio_account
        return [sys.executable, "-B", radio_account.__file__, *args]

    @staticmethod
    def _run(argv, timeout):
        """(exit code, text); None = no answer in time, or interrupted."""
        try:
            r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               stdin=subprocess.DEVNULL, timeout=timeout, start_new_session=True)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            return None, ""
        except OSError as e:
            return 127, f"{argv[0]} could not be started: {e}"
        return r.returncode, r.stdout.strip()

    def _work(self, *args):
        """In its own unit; one at a time, because the name is taken while it runs."""
        self.ctx.dialog.infobox(TITLE, "Working. The radio is off the air for a few "
                                "minutes.\nClosing the app does not stop this.")
        rc, text = self._run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                              f"--unit={TOOL_UNIT}", *self._argv(*args)], _WORK_TIMEOUT_S)
        if rc is None:
            text = ("UNKNOWN how it ended: it is still working, or this screen stopped waiting. "
                    "Wait a few minutes, then use Check: it says which user the radio runs "
                    "as, or that a run was cut off and how to put it back.")
        title = self._ended(rc, text)
        if title == "UNKNOWN" and rc is not None:
            text = f"The tool did not finish (exit {rc}). Use Check to see where the box is.\n\n{text}"
        self.ctx.dialog.textbox(title, text)

    @staticmethod
    def _ended(rc, text):
        """The exit code AND the tool's own last words: systemd-run also answers 0
        for a program that a signal ended, and 1 when it started nothing."""
        if rc == 1 and "Failed to start transient service unit" in text:
            return "Not started"        # the name is taken: another run is working
        for code, title, words in ((0, "Done", " runs as "), (1, "FAILED", "FAILED: "),
                                   (2, "Nothing changed", "Nothing changed: ")):
            if rc == code and words in text:
                return title
        return "UNKNOWN"

    def _ask_tool(self):
        """The tool's own check: (exit code, text)."""
        self.ctx.dialog.infobox(TITLE, "Checking. This reads the radio's log since its last "
                                "start\nand can take a minute.")
        rc, text = self._run(self._argv("check"), _CHECK_TIMEOUT_S)
        if rc is None:
            text = (f"No answer: stopped, or longer than {_CHECK_TIMEOUT_S} seconds. "
                    "Check changes nothing.")
        return rc, text

    # --- the three actions ---------------------------------------------------

    def _check(self):
        rc, text = self._ask_tool()
        if rc == 0:
            text = "This box can switch. Nothing was changed.\n\n" + text
        self.ctx.dialog.textbox("Check" if rc in (0, 2) else "Check did not finish", text)

    def _switch(self):
        rc, text = self._ask_tool()
        if rc != 0:
            self.ctx.dialog.textbox("Not switched", text)
            return
        node = text.split(":", 1)[0]        # "node !xxxxxxxx"
        if self.ctx.dialog.yesno(
                "Switch the radio off root?",
                f"{node}\n\nThe radio stops, its data is backed up and moved, and it starts "
                "as the user 'meshtasticd'. It is off the air for a few minutes. If "
                "the same node, settings, ports and radio hardware do not come back, "
                "everything is put back as it was.\n\nThe backup stays in /var/backups. It "
                "holds the node's keys.", default_no=True):
            self._work("apply")

    def _undo(self):
        from utils.radio_account import Refused, backups
        try:
            found = backups()
        except Refused as e:
            self.ctx.dialog.msgbox("Put Back", str(e))
            return
        if not found:
            self.ctx.dialog.msgbox("Put Back", "There is no backup of a switch on this box, so "
                                   "there is nothing to put back.")
            return
        pick = self.ctx.dialog.menu(
            "Put Back", "Which switch? The newest is first. The radio's settings go back as "
            "they are NOW, not as they were in the backup.",
            [(str(i), p.name) for i, p in enumerate(found, 1)] + [("back", "Back")])
        if pick in (None, "back"):
            return
        keep = found[int(pick) - 1]
        if self.ctx.dialog.yesno(
                "Run the radio as root again?",
                f"{keep.name}\n\nIt stays the same node. A service that listens on the network "
                "then runs as root again. It is off the air for a few minutes.",
                default_no=True):
            self._work("undo", str(keep))
