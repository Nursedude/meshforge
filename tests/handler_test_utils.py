"""
Shared test utilities for TUI handler unit tests.

Import FakeDialog and make_handler_context from here rather than conftest.
"""

from types import SimpleNamespace
import os
import sys

# Ensure src and launcher_tui are importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from handler_protocol import TUIContext


class FakeDialog:
    """Full-featured dialog stub for handler unit testing.

    Supports programmable return sequences for menu/inputbox/yesno,
    call recording for assertion, and attribute tracking.
    """

    def __init__(self):
        self.calls = []
        self._menu_returns = []
        self._inputbox_returns = []
        self._yesno_returns = []
        self._checklist_returns = []
        self._editbox_returns = []
        self.last_msgbox_title = None
        self.last_msgbox_text = None

    @staticmethod
    def _reject_ansi(*parts):
        """whiptail/dialog never interpret ANSI escapes — they render as
        literal bytes on screen (audit W13). Asserting here makes every
        handler test a regression net for free."""
        for p in parts:
            assert '\033' not in str(p), (
                f"ANSI escape in dialog text — whiptail shows it as literal "
                f"garbage: {p!r}"
            )

    def msgbox(self, title, text, **kwargs):
        self._reject_ansi(title, text)
        self.calls.append(('msgbox', (title, text), kwargs))
        self.last_msgbox_title = title
        self.last_msgbox_text = text

    def menu(self, title, text, choices, **kwargs):
        self._reject_ansi(title, text, *(c for pair in choices for c in pair))
        d = kwargs.get('default_item')
        assert d is None or any(t == d for t, _ in choices), (
            f"menu '{title}': default_item {d!r} is not a tag")   # phantom default
        self.calls.append(('menu', (title, text, choices), kwargs))
        if self._menu_returns:
            return self._menu_returns.pop(0)
        return None

    def yesno(self, title, text, **kwargs):
        self._reject_ansi(title, text)
        self.calls.append(('yesno', (title, text), kwargs))
        if self._yesno_returns:
            return self._yesno_returns.pop(0)
        return False

    def inputbox(self, title, text, init="", **kwargs):
        self._reject_ansi(title, text)
        self.calls.append(('inputbox', (title, text), {'init': init, **kwargs}))
        if self._inputbox_returns:
            return self._inputbox_returns.pop(0)
        return init

    def passwordbox(self, title, text, **kwargs):
        """Mirror backend.passwordbox: masked, no init. Answers come from the
        SAME ordered queue as inputbox (one queue of typed answers), so a
        handler's prompt order stays the test's order; the call is recorded
        as 'passwordbox' so a test can tell a masked prompt from an echoed one."""
        self._reject_ansi(title, text)
        self.calls.append(('passwordbox', (title, text), kwargs))
        if self._inputbox_returns:
            return self._inputbox_returns.pop(0)
        return ""

    def checklist(self, title, text, choices, **kwargs):
        self._reject_ansi(title, text, *(c for tup in choices for c in tup))
        self.calls.append(('checklist', (title, text, choices), kwargs))
        if self._checklist_returns:
            return self._checklist_returns.pop(0)
        return []

    def textbox_text_columns(self, width=None):
        """Mirror backend.textbox_text_columns: what a 78-wide box shows on
        an 80-column terminal (no terminal here, so the default box)."""
        return 78 - 4 if width is None else width - 4

    def textbox(self, title, text, **kwargs):
        """Mirror backend.textbox(title, text): show read-only scrollable text."""
        self._reject_ansi(title, text)
        self.calls.append(('textbox', (title, text), kwargs))
        self.last_msgbox_title = title
        self.last_msgbox_text = text

    def editbox(self, title, file_path, **kwargs):
        """Mirror backend.editbox(title, file_path): edit a file in-app.

        Returns the next programmed value, or the file's current content
        (unchanged edit), or None on unreadable file — like the backend.
        """
        self._reject_ansi(title)
        self.calls.append(('editbox', (title, file_path), kwargs))
        if self._editbox_returns:
            return self._editbox_returns.pop(0)
        try:
            with open(file_path, 'r', encoding='utf-8') as fh:
                return fh.read()
        except OSError:
            return None

    def infobox(self, title_or_text, text=None, **kwargs):
        self._reject_ansi(title_or_text, text if text is not None else "")
        self.calls.append(('infobox', (title_or_text, text), kwargs))

    def set_status_bar(self, bar):
        self.calls.append(('set_status_bar', (bar,), {}))


def make_handler_context(**overrides):
    """Factory for TUIContext with test defaults."""
    defaults = dict(
        dialog=FakeDialog(),
        feature_flags={},
    )
    defaults.update(overrides)
    return TUIContext(**defaults)


class EchoRadio:
    """``subprocess.run`` for the meshtastic CLI: keeps what is --set and gives
    it back on --get / --info. ``deaf``: exit 0, keeps nothing. For tests of
    WORDING; tests/test_radio_config_write.py drives the real CLI's code."""

    def __init__(self, deaf=False):
        self.deaf, self.values, self.calls = deaf, {}, []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        out = []
        for i, tok in enumerate(argv):
            if tok in ("--set", "--ch-set") and not self.deaf:
                self.values[argv[i + 1]] = argv[i + 2]
            elif tok == "--get":
                out.append(f"{argv[i + 1]}: {self.values.get(argv[i + 1], 'old')}")
            elif tok == "--info":
                flags = ", ".join(
                    f'"{n}Enabled": {self.values.get(n + "_enabled", "false")}'
                    for n in ("uplink", "downlink"))
                out += ["Channels:", "  Index 0: PRIMARY psk=default {" + flags + "}"]
        return SimpleNamespace(returncode=0, stdout="\n".join(out), stderr="")
