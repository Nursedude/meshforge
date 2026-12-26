"""
Dialog Backend for MeshForge TUI Launcher

Provides a whiptail/dialog backend for terminal UI dialogs.
Works over SSH, without X display, on any terminal.
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import termios
import unicodedata
from pathlib import Path
from typing import Tuple, Optional, List

logger = logging.getLogger(__name__)

# whiptail/dialog never interpret ANSI escapes — they render as literal
# bytes. Central sanitizer so no caller can leak them (2026-08-14 review F9).
_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def _is_raw_control(c: str) -> bool:
    """A character a terminal must not get raw: C0/C1 controls (Cc) other
    than newline and tab, lone surrogates (Cs — they raised UnicodeEncodeError
    or became raw 0x80-0xFF bytes), line/paragraph separators (Zl/Zp), and
    every format control (Cf: bidi overrides/isolates/marks, zero-width
    space, BOM, tags — Fable r2 N-f, r3 F3) except the zero-width joiner,
    which emoji node names need."""
    if c in "\n\t\u200d":
        return False
    return unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")


class DialogError(Exception):
    """The dialog subprocess died or produced an unusable answer.

    Raised by INPUT-collecting primitives (menu/yesno/inputbox/editbox/
    checklist) so a dead dialog layer can never fabricate a user answer —
    returning False/None there would record a choice the operator never
    made (honest_failure_modes #1: the degraded value must not overlap the
    healthy domain). Display-only primitives (msgbox/infobox/textbox) stay
    best-effort and log instead.
    """


class EditorUnavailable(DialogError):
    """No installed dialog tool can edit a file in-app.

    whiptail has NO --editbox: it exits 1 "--editbox: unknown option",
    which editbox() used to read as CANCEL — "Edit Config" silently did
    nothing on every whiptail-only box from 2026-06-16 to 2026-10-30. The
    caller (config_edit) OFFERS the install in-app (MF018) — this exception
    names the gap, never a shell command.
    """


#: The apt package that gives a whiptail-only box an in-app editor.
EDITOR_PACKAGE = "dialog"


def blank_secret(typed: Optional[str]) -> Optional[str]:
    """A masked box is NOT stripped (a secret's own spaces are part of it),
    so at a "blank = none" prompt a whitespace-only answer must still mean
    none: ONE rule for every such prompt (review r2, 11-24). None (Esc)
    passes through."""
    if typed is not None and not typed.strip():
        return ""
    return typed


#: ONE posture line (operator 11-24: "one posture line", single operator on
#: every box). Shown in the HEADER of each menu where an MQTT password is set
#: or used — menu text grows to fit, so it cannot be clipped, and every flow
#: under those menus is covered without listing it (3 review rounds of
#: per-site notes each found another silent site).
def _argv_posture(what: str, tools: str) -> str:
    """ONE template for every posture line (hfm #5: one wording)."""
    return (f"{what} used here are passed to {tools} on the command line; "
            f"ps on this box can read them while the command runs.")


ARGV_SECRET_POSTURE = _argv_posture("Passwords", "meshtastic / mosquitto tools")
#: the same residual for channel keys (operator 11-24: "yes posture line for
#: channel PSK/URL too"): `--ch-set psk <key>` and `--seturl <url>` (the URL
#: encodes the channel keys). Radio Info still SHOWS the URL — sharing it is
#: how a new node joins; the ruling covers the argv exposure.
ARGV_CHANNEL_KEY_POSTURE = _argv_posture("Channel keys (custom PSK, channel URLs)",
                                         "the meshtastic tool")


#: The CTYPE a dialog child gets when its inherited one cannot draw UTF-8.
#: C.UTF-8 ships with glibc (measured on all 10 fleet boxes 2026-12-15).
DIALOG_UTF8_CTYPE = 'C.UTF-8'


#: Every category ``setlocale(LC_ALL, "")`` loads. glibc's call is ALL OR
#: NOTHING: one unloadable name leaves the child entirely in C (Fable r1 F1).
_LC_CATEGORIES = ('LC_CTYPE', 'LC_NUMERIC', 'LC_TIME', 'LC_COLLATE',
                  'LC_MONETARY', 'LC_MESSAGES', 'LC_PAPER', 'LC_NAME',
                  'LC_ADDRESS', 'LC_TELEPHONE', 'LC_MEASUREMENT',
                  'LC_IDENTIFICATION')
_ALWAYS_LOADABLE = frozenset({'C', 'POSIX', ''})


def _norm_locale(name: str) -> str:
    """glibc's normalization: only the CODESET is case/punctuation-folded
    ('en_US.UTF-8' == 'en_US.utf8'); language, territory and @modifier stay
    case-sensitive (Fable r1 F4: 'EN_us.utf8' does not load)."""
    name = name.strip()
    lang, at, modifier = name.partition('@')
    base, dot, codeset = lang.partition('.')
    if dot:
        codeset = ''.join(c for c in codeset.lower() if c.isalnum())
    return base + dot + codeset + at + modifier


_LOCALES_CACHE: List[frozenset] = []


def _available_locales() -> Optional[frozenset]:
    """Normalized ``locale -a`` names; None = unknown (never cached, so one
    failed or odd read cannot pin "unknown" for the life of the TUI)."""
    if _LOCALES_CACHE:
        return _LOCALES_CACHE[0]
    try:
        out = subprocess.run(['locale', '-a'], capture_output=True,
                             text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    stdout = getattr(out, 'stdout', None)
    if getattr(out, 'returncode', None) != 0 or not isinstance(stdout, str):
        return None
    names = frozenset(_norm_locale(n) for n in stdout.split())
    if not names:
        return None
    _LOCALES_CACHE.append(names)
    return names


def _dialog_env(environ, available: Optional[frozenset]) -> Optional[dict]:
    """The environment for a dialog child, or None to inherit unchanged.

    whiptail/dialog call ``setlocale(LC_ALL, "")`` and draw by the resulting
    CTYPE; under C/POSIX any non-ASCII title or line clips or ends early.
    glibc's call is all-or-nothing, so EVERY category's effective name
    (LC_ALL > LC_<cat> > LANG) decides, not CTYPE alone (Fable r1 F1/F2):

    * any name unloadable → the child was going to be all-C anyway, so
      ``LC_ALL=C.UTF-8`` loses nothing and draws UTF-8;
    * all loadable, CTYPE C/POSIX → change CTYPE ONLY (LC_ALL's value moves
      to LANG, the LC_* it overrode dropped), messages/collation kept;
    * all loadable, CTYPE anything else (UTF-8, or a deliberately generated
      Latin-1) → inherit: the operator's choice works.

    ``available`` None (``locale -a`` unreadable) cannot judge loadability:
    only a C/POSIX CTYPE gets the CTYPE-only change. If C.UTF-8 is known NOT
    to exist, inherit — adding an unloadable name would make things worse.
    """
    def effective(cat: str) -> str:
        return (environ.get('LC_ALL') or environ.get(cat)
                or environ.get('LANG') or '')

    if available is not None and 'C.utf8' not in available:
        return None
    ctype = _norm_locale(effective('LC_CTYPE'))
    if available is not None:
        unloadable = [
            c for c in _LC_CATEGORIES
            if _norm_locale(effective(c)) not in _ALWAYS_LOADABLE
            and _norm_locale(effective(c)) not in available]
        if unloadable:
            env = dict(environ)
            env['LC_ALL'] = DIALOG_UTF8_CTYPE
            return env
    if ctype not in _ALWAYS_LOADABLE:
        return None
    env = dict(environ)
    lc_all = env.pop('LC_ALL', '')
    if lc_all:
        for key in [k for k in env if k.startswith('LC_')]:
            del env[key]
        env['LANG'] = lc_all
    env['LC_CTYPE'] = DIALOG_UTF8_CTYPE
    return env


def _is_tool_error(code: int, output: str) -> bool:
    """True when exit 255 is the TOOL's own error, not the operator's Escape.

    dialog/whiptail report their own failures ('Failed to open terminal',
    'Can't make new window') as 255 — the same code as Esc — with the reason
    on stderr, which _run captures as output. Esc leaves it empty. Reading
    every 255 as an answer made a no-TTY launch spin forever between the main
    menu and 'Exit MeshForge?' (deferred row tui-no-tty-dialog-spin). ONE
    discriminator for every input primitive, so they cannot drift apart.
    """
    return code == 255 and bool(output and output.strip())


def clear_screen() -> None:
    """Clear the terminal including scrollback buffer.

    Uses three ANSI sequences:
    - \\033[H     Move cursor to home position (top-left)
    - \\033[2J    Clear the visible viewport
    - \\033[3J    Clear the scrollback buffer

    The scrollback clear (\\033[3J) prevents "screen roll" where old
    print() output bleeds through when whiptail/dialog redraws.
    """
    sys.stdout.write('\033[H\033[2J\033[3J')
    sys.stdout.flush()


def _infobox_env(env):
    """whiptail leaves the alternate screen as it exits, and an infobox exits at
    once: on xterm/screen/tmux the notice was wiped as it was drawn, a blank
    screen while the work ran. ``linux`` has no alternate screen (ncurses-base,
    always installed). A terminal without one keeps its own type."""
    if env.get('TERM', '').startswith(('linux', 'vt', 'ansi', 'dumb')):
        return dict(env)
    return dict(env, TERM='linux')


class DialogBackend:
    """Backend for whiptail/dialog TUI dialogs."""

    def __init__(self):
        self.backend = self._detect_backend()
        self.width = 78
        self.height = 22
        self.list_height = 14
        self._status_bar = None

    def set_status_bar(self, status_bar) -> None:
        """Set a StatusBar instance for persistent --backtitle display.

        Args:
            status_bar: StatusBar instance (from status_bar module).
        """
        self._status_bar = status_bar

    def _detect_backend(self) -> Optional[str]:
        """Detect available dialog backend."""
        # Prefer whiptail (Debian/Ubuntu default, like raspi-config)
        if shutil.which('whiptail'):
            return 'whiptail'
        elif shutil.which('dialog'):
            return 'dialog'
        return None

    @property
    def available(self) -> bool:
        return self.backend is not None

    @staticmethod
    def _fit_width(w: int) -> int:
        """Clamp a requested width to the live terminal (Q5 consistency arc).

        Every primitive used a fixed 78-column default; on a narrower
        terminal (phone SSH, split pane) whiptail overflowed or failed.
        Floor of 40 keeps dialogs legible; no-op when size is unknowable.
        """
        try:
            cols = os.get_terminal_size().columns
        except (ValueError, OSError):
            return w
        if cols <= 0:   # a 0x0 tty (serial console) reports no size, not a
            return w    # 0-column one (Fable r6, COMPUTE-1)
        return max(40, min(w, cols - 2))

    def _run(self, args: List[str], timeout: Optional[int] = None, *,
             tool: Optional[str] = None,
             strip: bool = True) -> Tuple[int, str]:
        """
        Run dialog/whiptail command and return (returncode, output).

        whiptail uses stderr for returning selection.
        newt library opens /dev/tty directly for ncurses display.
        stderr is redirected to a temp file to capture the selection.

        Args:
            args: Command arguments for the dialog backend.
            timeout: Optional subprocess timeout in seconds. Defaults to
                None (no timeout). whiptail/dialog opens /dev/tty directly,
                so when the terminal disconnects the process receives SIGHUP
                and terminates naturally — no timeout needed for orphan
                prevention.
            tool: Run THIS binary instead of ``self.backend`` — editbox
                needs ``dialog`` on a whiptail box (whiptail has no
                --editbox).
            strip: Strip the captured output (right for a menu tag; wrong
                for an edited file body, whose first-line indent matters).
        """
        import tempfile

        # Create temp file to capture selection output
        fd, tmp_path = tempfile.mkstemp(suffix='.txt', prefix='meshforge_')
        os.close(fd)

        try:
            # Inject --backtitle from status bar if available
            full_args = list(args)
            if self._status_bar is not None:
                try:
                    backtitle = self._status_bar.get_status_line()
                    try:
                        _cols = os.get_terminal_size().columns
                        if backtitle and len(backtitle) > _cols - 2:
                            backtitle = backtitle[:_cols - 5] + '...'
                    except (ValueError, OSError):
                        pass
                    if backtitle:
                        full_args = ['--backtitle', backtitle] + full_args
                except Exception as e:
                    logger.debug("Status bar update failed: %s", e)

            # Strip ANSI escapes — whiptail/dialog render them as literal
            # bytes on screen. Central enforcement so no handler can leak
            # them through ANY primitive (review F9); the warning is the
            # witness that a caller needs fixing.
            str_args = [str(a) for a in full_args]
            if any('\x1b' in a for a in str_args):
                logger.warning(
                    "ANSI escapes stripped from dialog args — fix the caller "
                    "(whiptail shows escapes as literal bytes)")
                str_args = [_ANSI_RE.sub('', a) for a in str_args]
            # A NUL cannot ride an argv (subprocess: ValueError) and no screen
            # can show one: escape it so the dialog still opens and the text
            # still names the item (Fable r5 I-1, a torn mosquitto.conf).
            if any('\x00' in a for a in str_args):
                logger.warning("NUL escaped in dialog args — fix the caller")
                str_args = [a.replace('\x00', '\\x00') for a in str_args]
            # Any control character left — an ESC the strip could not match (a
            # NUL split the sequence), C1 CSI \x9b, CR, BS, BEL — is shown
            # escaped, never sent raw (Fable r6 N5 + r1 review). \n/\t stay.
            # (The NUL stage above is kept for its warning — the witness.)
            if any(_is_raw_control(c) for a in str_args for c in a):
                str_args = [''.join(repr(c)[1:-1] if _is_raw_control(c) else c
                                    for c in a) for a in str_args]

            # Build command as list args (safe, no shell needed)
            cmd_parts = [tool or self.backend] + str_args

            # Flush stale input from terminal before launching dialog.
            # Without this, leftover keystrokes (Enter, ESC sequences) from
            # the previous menu interaction can be read by the new whiptail
            # instance, causing it to immediately exit or select an item.
            try:
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
            except (termios.error, ValueError, OSError):
                pass  # Not a terminal or already closed

            # Clear screen before launching dialog so whiptail saves a clean
            # main buffer. Without this, whiptail saves whatever print() output
            # was on the main buffer and restores it on exit — causing the
            # "screen roll" where old text bleeds through between dialogs.
            clear_screen()

            # Run with stderr redirected to file to capture selection.
            # No default timeout — whiptail opens /dev/tty so SIGHUP
            # handles terminal disconnect. The old 3600s timeout caused
            # the TUI to silently exit after 1 hour of idle.
            # A UTF-8 CTYPE for the child when the inherited one can't draw it
            # (LC_ALL=C, sudo's C, an ungenerated LANG) — None inherits as-is.
            child_env = _dialog_env(os.environ, _available_locales())
            if '--infobox' in str_args and cmd_parts[0] == 'whiptail':
                child_env = _infobox_env(child_env or os.environ)
            with open(tmp_path, 'w') as stderr_file:
                result = subprocess.run(
                    cmd_parts, stderr=stderr_file, timeout=timeout,
                    env=child_env,
                )

            # Read the captured selection
            # utf-8 explicitly: an edited body may carry '°' or an emoji node
            # name, and the locale (sudo, latin-1) must not decide; replace
            # matches how config_edit read the original.
            with open(tmp_path, 'r', encoding='utf-8', errors='replace') as f:
                output = f.read()
            if strip:
                output = output.strip()

            if result.returncode != 0:
                try:
                    term_size = os.get_terminal_size()
                    term_info = f"{term_size.lines}x{term_size.columns}"
                except (ValueError, OSError):
                    term_info = "unknown"
                # Cancel (1) and a plain Escape (255, no tool text) are the
                # operator's answers — DEBUG. A tool error or any other code
                # stays WARNING: the witness for a broken dialog.
                # Exit 1 with text is whiptail's usage error ('--editbox:
                # unknown option'), not a Cancel (Fable r1 F3).
                answered = (result.returncode in (1, 255)
                            and not (output and output.strip()))
                logger.log(
                    logging.DEBUG if answered else logging.WARNING,
                    "Dialog exited %d (cmd=%s, term=%s, output=%r)",
                    result.returncode,
                    ' '.join(cmd_parts[:6]),
                    term_info,
                    output[:80] if output else '',
                )

            return result.returncode, output

        except subprocess.TimeoutExpired:
            logger.warning("Dialog subprocess timed out after %ss", timeout)
            # -1: subprocess-level failure, distinguishable from whiptail's
            # Cancel (1) / Escape (255) so callers never treat a dead dialog
            # as a user cancel (or retry a user cancel as a failure).
            return -1, ""
        except OSError as e:
            logger.error("Dialog subprocess failed: %s", e)
            return -1, ""
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def msgbox(self, title: str, text: str, height: int = None, width: int = None) -> None:
        """Display a message box. Best-effort, but a failed display leaves a
        log witness — msgboxes carry failure reports (e.g. the RNS-repair
        half-state dialog) and must not vanish untraced (review F7)."""
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        code, _ = self._run([
            '--title', title,
            '--msgbox', text,
            str(h), str(w)
        ])
        if code == -1:
            logger.warning("msgbox '%s' could not be displayed; its text was: %s",
                           title, text[:400])

    def yesno(self, title: str, text: str, default_no: bool = False,
              height: int = None, width: int = None) -> bool:
        """Display yes/no dialog. Returns True for yes."""
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        args = ['--title', title]
        if default_no:
            args.append('--defaultno')
        args += ['--yesno', text, str(h), str(w)]
        code, output = self._run(args)
        if code == -1:
            # A dead dialog must not answer "No" on the operator's behalf —
            # for a confirm-to-keep flow that fabricated answer is
            # destructive (review F7).
            raise DialogError(f"yesno '{title}' failed (subprocess died)")
        if _is_tool_error(code, output):
            raise DialogError(f"yesno '{title}' failed: {output.strip()[:300]}")
        return code == 0

    def _cancel_flag(self, label: str) -> List[str]:
        """Relabel the always-painted Cancel button.

        The button is CHROME, so unlike a list row it can never scroll off
        a short terminal — which is why it, not the row, is the escape
        hatch a 24x80 newcomer actually sees (TUI audit Phase 5).
        whiptail and dialog spell the flag differently; an unrecognised
        backend gets NOTHING, because an unsupported flag kills the dialog
        and a mislabelled button is survivable while a dead menu is not.
        """
        if self.backend == 'whiptail':
            return ['--cancel-button', label]
        if self.backend == 'dialog':
            return ['--cancel-label', label]
        return []

    #: Sentinel for "no explicit label given — infer one from the choices".
    #: A plain None cannot do this job: None is also how a caller says
    #: "emit no flag at all", and the two need to stay distinguishable.
    _AUTO_CANCEL = object()

    #: The tag every navigational menu uses for its return-to-parent row.
    BACK_TAG = 'back'

    #: Rows a whiptail --menu box spends on everything that is not text or
    #: list: borders, title, the gaps above/below the list, the button row.
    #: MEASURED 2026-09-18 against real whiptail (newt 0.52.25) under a pty
    #: at 24 and 40 rows — this was 6 from 2026-03-07 to 2026-09-18, and 6
    #: is one short: a 2-line subtitle painted 1 line, 3 painted 2, 6
    #: painted 5, and a 21-row menu at 24 rows painted ZERO subtitle lines
    #: (18 list rows). With 7 every subtitle line renders and the list
    #: gives up exactly one row when the terminal binds. Text cannot
    #: scroll; the list can — so the row belongs to the text. The
    #: scripts/tui_smoke.py stub records list rows only and was blind to
    #: this for six months; the witness that is not ours is whiptail's own
    #: bytes. dialog(1) NOT measured (not installed on the measuring box).
    MENU_CHROME_ROWS = 7

    def _infer_cancel_label(self, choices, cancel_label):
        """Derive the Cancel button's label from the menu's own rows.

        A navigational menu carries a ``back`` row AND maps menu()'s None
        to that same row, so the row and the button are ONE control with
        two faces — but only the row can scroll off a short terminal.
        Deriving the label from the choices means the two faces cannot
        disagree (honest_failure_modes #5 satisfied structurally, not by
        a constant two places have to keep in sync).

        Inference, NOT a sweep: an operational picker has no ``back`` row,
        so it keeps whiptail's "Cancel" — which is correct, because
        cancelling an operation is not navigating back.

        Measured 2026-09-18 across both repos: the "None means back"
        contract is written at least five different ways
        (``is None or x == "back"``, ``x in (None, "back")``,
        ``if choice and choice != "back"``, …), so no regex over call
        sites can classify these reliably — but the presence of the
        ``back`` ROW is unambiguous. That is why this is inferred here
        rather than passed at ~284 call sites that would drift.

        An explicit ``cancel_label`` always wins, including
        ``cancel_label="Cancel"`` as the deliberate opt-out.
        """
        if cancel_label is not self._AUTO_CANCEL:
            return cancel_label
        for row in choices or ():
            try:
                if row[0] == self.BACK_TAG:
                    return 'Back'
            except (IndexError, TypeError):
                continue
        return None

    def menu(self, title: str, text: str, choices: List[Tuple[str, str]],
             height: int = None, width: int = None, list_height: int = None,
             cancel_label=_AUTO_CANCEL,
             default_item: Optional[str] = None) -> Optional[str]:
        """
        Display a menu and return selected tag.

        Args:
            title: Window title
            text: Description text
            choices: List of (tag, description) tuples
            height: Optional dialog height (uses default if not specified)
            width: Optional dialog width (uses default if not specified)
            list_height: Optional list height (uses default if not specified)
            cancel_label: Text for the Cancel button. Left unset it is
                INFERRED from the choices: a menu carrying a ``back`` row
                gets "Back", anything else keeps whiptail's "Cancel" (an
                operational picker should say Cancel — aborting an
                operation is not navigating back). Pass a string to
                override, including cancel_label="Cancel" as the
                deliberate opt-out for a menu that has a ``back`` row but
                whose Cancel genuinely is not a back. Pass None to emit no
                flag at all. See _infer_cancel_label().
            default_item: Tag to HIGHLIGHT initially (``--default-item``,
                same spelling in whiptail and dialog), so a keep-current
                menu can keep a stable row order and still make Enter keep
                the current value. A tag not among ``choices`` emits nothing
                (and warns) — a stale default must never kill a live menu.

        Returns:
            Selected tag or None if cancelled
        """
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        lh = list_height if list_height is not None else self.list_height

        # Auto-fit: shrink list_height/height to fit within terminal.
        # Without this, menus with multi-line text overflow height=22
        # on 24-row terminals when backtitle is active (2 lines overhead).
        try:
            term_rows = os.get_terminal_size().lines
        except (ValueError, OSError):
            term_rows = 24
        backtitle_overhead = 2 if self._status_bar else 0
        max_h = term_rows - backtitle_overhead
        # Estimate text lines (account for \n and line wrapping)
        inner_w = max(w - 4, 20)
        text_lines = sum(
            max(1, (len(line) + inner_w - 1) // inner_w)
            for line in text.split('\n')
        )
        # Chrome rows: see MENU_CHROME_ROWS — MEASURED, not derived.
        chrome = self.MENU_CHROME_ROWS
        # GROW the box to fit its content up to the terminal, then shrink
        # the list if it still doesn't fit. The old fit only shrank on
        # small terminals: a multi-line panel (NOC Home) inside the fixed
        # 22-row box was clipped even on a 40-row terminal (review F3).
        #
        # "Content" is BOTH the text panel and the LIST. Until 2026-09-16
        # `needed` was computed from the DEFAULT list_height (14) rather
        # than len(choices), so the grow step only ever grew the box to
        # fit 14 rows and `lh` appeared nowhere but the shrink branch.
        # Measured with scripts/tui_smoke.py against real whiptail:
        # list_h read 14 at 24, 30, 40 AND 60 rows, so a 22-item menu
        # scrolled identically on a 60-row terminal that could show every
        # row with space to spare. F3 fixed the text half of this fit and
        # left the list half. Small terminals are unaffected: when
        # avail_lh is the binding constraint this computes exactly what
        # the old shrink branch did.
        wanted_lh = max(lh, len(choices))
        avail_lh = max(4, max_h - chrome - text_lines)
        lh = min(wanted_lh, avail_lh)
        h = min(max(h, chrome + text_lines + lh), max_h)

        args = ['--title', title]
        # Must precede the --menu box option: whiptail/dialog parse
        # [options] --menu text h w lh [tag item]...
        _label = self._infer_cancel_label(choices, cancel_label)
        args.extend(self._cancel_flag(_label) if _label else [])
        if default_item is not None:
            if any(tag == default_item for tag, _ in choices):
                args.extend(['--default-item', default_item])
            else:
                logger.warning("menu '%s': default_item %r is not a tag — "
                               "ignored", title, default_item)
        args.extend([
            '--menu', text,
            str(h), str(w), str(lh),
            '--',  # End of options — menu items are positional args
        ])
        for tag, desc in choices:
            args.extend([tag, desc])

        code, output = self._run(args)
        if code == 0:
            return output
        if code in (1, 255) and not _is_tool_error(code, output):
            # User pressed Cancel (1) or Escape (255) — an answer, not a
            # failure. Never retry it: retrying made every Escape need two
            # presses. The stale-input problem the old blanket retry papered
            # over is fixed at the source by tcflush in _run.
            return None

        # Retry once on genuine dialog failure (subprocess death/timeout,
        # the tool's own 255 error, exotic exit codes) — the case the
        # original retry was added for.
        logger.debug("Menu '%s' failed (code=%d), retrying once", title, code)
        code, output = self._run(args)
        if code == 0:
            return output
        if code in (1, 255) and not _is_tool_error(code, output):
            return None
        # Still dead after the retry: raise, never return None — None means
        # "the user cancelled", and a dead dialog must not impersonate a
        # user answer (review F4/F7).
        reason = f": {output.strip()[:300]}" if _is_tool_error(code, output) else ""
        raise DialogError(f"menu '{title}' failed (code={code}){reason}")

    def inputbox(self, title: str, text: str, init: str = "",
                 height: int = None, width: int = None) -> Optional[str]:
        """Display input box and return text."""
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        args = [
            '--title', title,
            '--inputbox', text,
            str(h), str(w),
            init
        ]
        code, output = self._run(args)
        if code == 0:
            return output
        if code == -1:
            raise DialogError(f"inputbox '{title}' failed (subprocess died)")
        return None

    def passwordbox(self, title: str, text: str,
                    height: int = None, width: int = None) -> Optional[str]:
        """Masked input for a SECRET (whiptail and dialog both have
        --passwordbox): what is typed never echoes to the terminal, tmux
        scrollback or a screen share. No ``init``: a default would ride
        argv, where ``ps`` shows it. Not stripped: a secret's own leading
        or trailing space is part of it."""
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        args = ['--title', title, '--passwordbox', text, str(h), str(w)]
        if self.backend == 'dialog':
            # dialog echoes NOTHING by default (no cursor feedback at all);
            # --insecure shows one '*' per key, as whiptail does (r2)
            args.insert(0, '--insecure')
        code, output = self._run(args, strip=False)
        if code == 0:
            return output
        if code == -1:
            raise DialogError(f"passwordbox '{title}' failed (subprocess died)")
        if _is_tool_error(code, output):
            # the TOOL failed (255 + a reason), not the operator's Esc
            raise DialogError(f"passwordbox '{title}' failed: {output.strip()[:200]}")
        return None

    def editbox(self, title: str, file_path: str, height: int = None,
                width: int = None) -> Optional[str]:
        """Edit a text file IN-APP (whiptail/dialog --editbox) and return the
        edited text, or None on cancel.

        The In-Domain alternative to spawning nano/vi (MF018): the operator
        never leaves the TUI to fix a config. Does NOT write the file — the
        caller (config_edit.edit_config_in_app) persists the returned text, so
        it controls permissions / atomic write / validation.
        """
        # whiptail has NO --editbox (exits 1 "unknown option" — which this
        # method used to return as CANCEL). Use dialog for this one call
        # when it is installed; otherwise refuse LOUDLY (the caller offers
        # the install in-app). which() per call, not cached at detection:
        # an in-app install must be seen by the very next call.
        if self.backend == 'dialog' or shutil.which('dialog'):
            tool = 'dialog'
        else:
            raise EditorUnavailable(
                f"No in-app editor on this box: "
                f"{self.backend or 'no dialog tool'} cannot edit files "
                f"(whiptail has no editbox); the '{EDITOR_PACKAGE}' package "
                f"provides one.")
        h = height if height is not None else max(self.height, 20)
        try:   # dialog errors out (255) on a window taller than the tty
            h = max(8, min(h, os.get_terminal_size().lines - 2))
        except (ValueError, OSError):
            pass
        w = self._fit_width(width if width is not None else max(self.width, 72))
        # The editor is dialog even on a whiptail-themed TUI: Enter inserts
        # a newline, Tab reaches OK, Esc discards. Say it where they look.
        shown = f"{title}  (Tab: OK · Esc: discard)"
        code, output = self._run([
            '--title', shown,
            '--editbox', str(file_path),
            str(h), str(w),
        ], tool=tool, strip=False)
        if code == 0:
            return output
        if code == -1:
            raise DialogError(f"editbox '{title}' failed (subprocess died)")
        if code < 0:
            # Killed by a signal — never an operator's cancel.
            raise DialogError(f"editbox '{title}' killed by signal {-code}")
        if _is_tool_error(code, output):
            # dialog reports ITS OWN errors as 255 — the same code as Esc —
            # with the reason on stderr; Esc leaves stderr empty.
            raise DialogError(f"editbox '{title}' failed: {output.strip()[:300]}")
        return None

    #: Columns a --textbox frame, padding and scrollbar take from its width:
    #: measured on whiptail (newt 0.52) — a 78-wide box shows 74 characters,
    #: the 75th wraps (COMPUTE-1 Fable r4, 2026-12-07).
    TEXTBOX_FRAME_COLS = 4

    def _textbox_width(self, width: int = None) -> int:
        return self._fit_width(width if width is not None else max(self.width, 78))

    def textbox_text_columns(self, width: int = None) -> int:
        """Characters per line ``textbox`` shows WITHOUT wrapping, on the
        terminal as it is now. A screen that must not wrap (a line whose start
        carries meaning) renders to this, never to a guessed constant — on a
        phone SSH or split pane the box is narrower than 78."""
        return self._textbox_width(width) - self.TEXTBOX_FRAME_COLS

    def textbox(self, title: str, text: str, height: int = None,
                width: int = None) -> None:
        """Show read-only, scrollable text IN-APP (whiptail/dialog --textbox).

        The In-Domain alternative to dumping logs / command output to the
        terminal (MF018 Class 3): captured output stays inside the TUI in a
        scrollable pane. --textbox reads a file, so the text is written to a
        temp file, shown, and removed. Blank input shows "(no output)" — an
        empty pane must never read as a clean result.
        """
        import tempfile
        h = height if height is not None else max(self.height, 22)
        try:   # a box taller than the tty is drawn centred and CLIPPED: its
            # first lines sit off-screen and scrolling never brings them
            # back (a pane's first verdict row, Fable r5)
            lines = os.get_terminal_size().lines
            if lines > 0:   # 0x0 tty = size unknown (Fable r6)
                h = max(8, min(h, lines - 2))
        except (ValueError, OSError):
            pass
        w = self._textbox_width(width)
        fd, tmp = tempfile.mkstemp(suffix='.txt', prefix='meshforge_log_')
        try:
            # UTF-8 whatever the locale: a legacy charset raised out of
            # the caller on any non-ASCII text (Fable r5)
            with os.fdopen(fd, 'w', encoding='utf-8', errors='replace') as f:
                f.write(text if text else "(no output)")
            code, _ = self._run(['--title', title, '--scrolltext',
                                 '--textbox', tmp, str(h), str(w)])
            if code == -1:
                logger.warning("textbox '%s' could not be displayed "
                               "(%d chars of output unseen)", title, len(text or ""))
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def infobox(self, title: str, text: str) -> None:
        """Display info box (no wait for input)."""
        self._run([
            '--title', title,
            '--infobox', text,
            str(8), str(self._fit_width(self.width))
        ])

    def checklist(self, title: str, text: str,
                  choices: List[Tuple[str, str, bool]],
                  height: int = None, width: int = None, list_height: int = None) -> Optional[List[str]]:
        """
        Display checklist dialog.

        Args:
            choices: List of (tag, description, selected) tuples
            height: Optional dialog height (uses default if not specified)
            width: Optional dialog width (uses default if not specified)
            list_height: Optional list height (uses default if not specified)

        Returns:
            List of selected tags or None if cancelled
        """
        h = height if height is not None else self.height
        w = self._fit_width(width if width is not None else self.width)
        lh = list_height if list_height is not None else self.list_height

        args = [
            '--title', title,
            '--checklist', text,
            str(h), str(w), str(lh),
            '--',  # End of options — checklist items are positional args
        ]
        for tag, desc, selected in choices:
            status = 'ON' if selected else 'OFF'
            args.extend([tag, desc, status])

        code, output = self._run(args)
        if code == 0:
            # whiptail emits selections as quoted, space-separated tokens;
            # shlex honors the quoting so a tag containing a space survives.
            try:
                return shlex.split(output)
            except ValueError:
                # An OK press whose selections we cannot read is an ERROR,
                # not a cancel — None here would silently drop the user's
                # choices (review F7).
                raise DialogError(
                    f"checklist '{title}' output unparseable: {output[:80]!r}")
        if code == -1:
            raise DialogError(f"checklist '{title}' failed (subprocess died)")
        return None


# Alias for convenience
Dialog = DialogBackend
