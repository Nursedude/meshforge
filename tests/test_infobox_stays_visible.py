"""The wait notice (``infobox``) must still be on screen while the work runs.

whiptail draws on the terminal's ALTERNATE screen and leaves it on exit. An
infobox exits at once, so on xterm/screen/tmux terminals (most ssh sessions)
every "Working..." notice was wiped as it was drawn: a blank screen until the
work ended (seen live 2026-12-25, Radio Off Root, 28 s with the radio off
the air). The real whiptail runs here, on a real pty: a mock cannot show this.
"""
import os
import pty
import select
import shutil
import sys
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))

import backend
from backend import DialogBackend

LEAVE_ALT = b'\x1b[?1049l'
MARK = 'RADIO-OFF-AIR'
DRAW = ("import sys; sys.path[:0] = sys.argv[1:3]\n"
        "from backend import DialogBackend\n"
        "b = DialogBackend(); b.backend = 'whiptail'\n"
        f"b.infobox('T', '{MARK}')\n")


def _drawn(term):
    """All bytes the real backend + whiptail send to an 80x24 terminal."""
    src = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src'))
    env = dict(os.environ, TERM=term, LINES='24', COLUMNS='80', PYTHONDONTWRITEBYTECODE='1')
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, '-c', DRAW, src,
                                   os.path.join(src, 'launcher_tui')], env)
    out, end = b'', time.monotonic() + 20
    try:
        while time.monotonic() < end:
            if not select.select([fd], [], [], 0.5)[0]:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:         # the child is gone
                break
            if not chunk:
                break
            out += chunk
        else:
            os.kill(pid, 9)
            pytest.fail('the infobox did not end')
    finally:
        os.close(fd)
        os.waitpid(pid, 0)
    return out


@pytest.mark.skipif(not shutil.which('whiptail'), reason='whiptail is not installed')
@pytest.mark.parametrize('term', ['xterm-256color', 'screen-256color', 'vte-256color', 'linux'])
def test_the_notice_stays_on_screen(term):
    out = _drawn(term)
    assert MARK.encode() in out, 'the notice was never drawn'
    assert LEAVE_ALT not in out.split(MARK.encode())[-1], 'drawn, then wiped at once'


def _env_for(args, term, tool='whiptail'):
    b = DialogBackend()
    b.backend = tool
    done = mock.Mock(returncode=0)
    with mock.patch.dict(os.environ, {'TERM': term}), \
            mock.patch.object(backend, 'clear_screen'), \
            mock.patch.object(backend.subprocess, 'run', return_value=done) as run:
        b._run(args)
    return (run.call_args.kwargs['env'] or {}).get('TERM', term)


def test_only_the_wait_notice_changes_terminal():
    """A menu stays on the alternate screen, or old text shows between dialogs."""
    assert _env_for(['--infobox', 'x', '8', '60'], 'xterm-256color') == 'linux'
    assert _env_for(['--menu', '--infobox?', '8', '60', '1'], 'xterm-256color') == 'xterm-256color'


def test_a_terminal_without_an_alternate_screen_keeps_its_own():
    assert _env_for(['--infobox', 'x', '8', '60'], 'vt220') == 'vt220'
    assert _env_for(['--infobox', 'x', '8', '60'], 'vte-256color') == 'linux'     # not a vt terminal


def test_dialog_keeps_the_terminal():
    """dialog(1) leaves its infobox up by itself."""
    assert _env_for(['--infobox', 'x', '8', '60'], 'xterm-256color', 'dialog') == 'xterm-256color'
