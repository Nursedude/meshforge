"""DialogBackend._run — the dialog child's locale, and what an exit is logged as.

1. LOCALE SEAM (2026-12-15). whiptail/newt sizes and draws text by the
   CHILD's LC_CTYPE. Under ``LC_ALL=C``, ``LANG=C``, or a UTF-8 name that is
   not generated on the box (glibc then falls back to C), a non-ASCII journal
   line or title clips or ends early on screen. glibc's
   ``setlocale(LC_ALL, "")`` is all-or-nothing (Fable r1), so EVERY category
   decides: any unloadable name → ``LC_ALL=C.UTF-8`` (the child was all-C
   anyway); all loadable with a C/POSIX CTYPE → CTYPE only (``LC_ALL``'s value
   moves to ``LANG``, messages/collation kept); otherwise inherit untouched.

2. EXIT LOGGING. Cancel (1) and a plain Escape (255), both with EMPTY output,
   are the operator's answers, not faults — they log at DEBUG. Exit 1/255
   carrying the tool's own error text (a usage error, no tty) and any other
   non-zero code stay WARNING: that warning is the witness for a broken dialog.
"""

import logging
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))

import pytest

import backend
from backend import DialogBackend, _dialog_env

AVAIL = frozenset({'C', 'C.utf8', 'POSIX', 'en_US.utf8'})  # locale -a spelling, glibc-normalized


# --------------------------------------------------------------------------
# 1. the pure decision
# --------------------------------------------------------------------------

class TestDialogEnv:
    def test_generated_utf8_lang_inherits_untouched(self):
        assert _dialog_env({'LANG': 'en_US.UTF-8'}, AVAIL) is None

    def test_utf8_lc_ctype_wins_over_c_lang(self):
        assert _dialog_env({'LANG': 'C', 'LC_CTYPE': 'C.UTF-8'}, AVAIL) is None

    def test_spelling_utf8_without_dash_matches(self):
        assert _dialog_env({'LANG': 'en_US.utf8'}, AVAIL) is None

    def test_lang_c_gets_utf8_ctype_only(self):
        env = _dialog_env({'LANG': 'C', 'PATH': '/bin'}, AVAIL)
        assert env == {'LANG': 'C', 'PATH': '/bin', 'LC_CTYPE': 'C.UTF-8'}

    def test_empty_locale_gets_utf8_ctype(self):
        assert _dialog_env({'PATH': '/bin'}, AVAIL) == {
            'PATH': '/bin', 'LC_CTYPE': 'C.UTF-8'}

    def test_lc_all_c_moves_to_lang_and_drops_overridden_categories(self):
        src = {'LC_ALL': 'C', 'LANG': 'en_US.UTF-8',
               'LC_MESSAGES': 'de_DE.UTF-8', 'PATH': '/bin'}
        env = _dialog_env(src, AVAIL)
        # every category the operator had (LC_ALL=C) is kept but CTYPE
        assert env == {'LANG': 'C', 'LC_CTYPE': 'C.UTF-8', 'PATH': '/bin'}
        assert 'LC_ALL' not in env

    # glibc's setlocale(LC_ALL, "") is ALL OR NOTHING: one unloadable
    # category leaves the child entirely C — a CTYPE-only override is lost
    # (Fable r1 F1/F2, measured on real whiptail + dialog). LC_ALL=C.UTF-8
    # is the only fix, and loses nothing: the child was all-C anyway.
    @pytest.mark.parametrize('src', [
        {'LANG': 'haw_US.UTF-8'},                                 # F1
        {'LC_ALL': 'haw_US.UTF-8'},                               # F1
        {'LANG': 'en_US.UTF-8', 'LC_TIME': 'haw_US.UTF-8'},       # F2 SendEnv
        {'LANG': 'en_US.UTF-8', 'LC_MESSAGES': 'de_DE.UTF-8'},    # F2
        {'LC_CTYPE': 'en_US.UTF-8', 'LANG': 'haw_US.UTF-8'},      # F2
        {'LANG': 'en_US.UTF-8@euro'},
        {'LANG': 'EN_us.utf8'},                                   # F4 case
    ])
    def test_any_unloadable_category_forces_lc_all_utf8(self, src):
        env = _dialog_env(src, AVAIL)
        assert env == {**src, 'LC_ALL': 'C.UTF-8'}

    def test_generated_latin1_is_the_operators_choice(self):
        avail = AVAIL | {'en_US.iso88591'}
        assert _dialog_env({'LANG': 'en_US.ISO-8859-1'}, avail) is None

    def test_no_c_utf8_on_the_box_inherits(self):
        # adding an unloadable C.UTF-8 would knock a working LC_MESSAGES to C
        avail = frozenset({'C', 'POSIX', 'de_DE.utf8'})
        assert _dialog_env({'LANG': 'C', 'LC_MESSAGES': 'de_DE.UTF-8'},
                           avail) is None

    def test_unknown_availability_inherits_a_named_locale(self):
        # `locale -a` unreadable: loadability cannot be judged, so a named
        # CTYPE is left alone (no claim either way) ...
        assert _dialog_env({'LANG': 'en_US.UTF-8'}, None) is None

    def test_unknown_availability_still_fixes_a_c_ctype(self):
        # ... but C/POSIX is KNOWN to clip, and CTYPE-only cannot hurt.
        assert _dialog_env({'LANG': 'C'}, None) == {
            'LANG': 'C', 'LC_CTYPE': 'C.UTF-8'}

    @pytest.mark.parametrize('raw,norm', [
        ('en_US.UTF-8', 'en_US.utf8'), ('C.UTF-8', 'C.utf8'),
        ('en_US.ISO-8859-1', 'en_US.iso88591'), ('EN_us.utf8', 'EN_us.utf8'),
        ('de_DE.UTF-8@euro', 'de_DE.utf8@euro'), ('POSIX', 'POSIX'), ('', ''),
    ])
    def test_norm_folds_only_the_codeset(self, raw, norm):
        assert backend._norm_locale(raw) == norm

    def test_input_mapping_is_not_mutated(self):
        src = {'LC_ALL': 'C', 'LC_NUMERIC': 'C'}
        before = dict(src)
        _dialog_env(src, AVAIL)
        assert src == before


class TestAvailableLocales:
    @pytest.fixture(autouse=True)
    def _empty_cache(self, monkeypatch):
        monkeypatch.setattr(backend, '_LOCALES_CACHE', [])

    def _patch(self, monkeypatch, result=None, exc=None):
        calls = []

        def fake(*a, **k):
            calls.append(a)
            if exc:
                raise exc
            return result
        monkeypatch.setattr(backend.subprocess, 'run', fake)
        return calls

    def test_real_listing_is_normalized_and_cached(self, monkeypatch):
        calls = self._patch(monkeypatch, mock.Mock(
            returncode=0, stdout='C\nC.utf8\nen_US.UTF-8\nPOSIX\n'))
        got = backend._available_locales()
        assert got == frozenset({'C', 'C.utf8', 'en_US.utf8', 'POSIX'})
        assert backend._available_locales() is got
        assert len(calls) == 1

    @pytest.mark.parametrize('result', [
        mock.Mock(returncode=1, stdout='C\n'),
        mock.Mock(returncode=0, stdout=''),
        type('NoStdout', (), {'returncode': 0})(),   # a test fake's shape
    ])
    def test_odd_reads_are_unknown_and_not_cached(self, monkeypatch, result):
        calls = self._patch(monkeypatch, result)
        assert backend._available_locales() is None
        assert backend._available_locales() is None
        assert len(calls) == 2          # retried, never pinned as unknown

    def test_missing_binary_is_unknown(self, monkeypatch):
        self._patch(monkeypatch, exc=FileNotFoundError('locale'))
        assert backend._available_locales() is None


# --------------------------------------------------------------------------
# 2. the consumer: what the real _run hands subprocess.run, and logs
# --------------------------------------------------------------------------

def _real_backend():
    be = DialogBackend.__new__(DialogBackend)
    be.backend = 'whiptail'
    be.width, be.height, be.list_height = 78, 22, 14
    be._status_bar = None
    return be


def _run_with(code, stderr_text, environ):
    """Drive the REAL _run; return (result, kwargs subprocess.run got)."""
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        kw['stderr'].write(stderr_text)
        return mock.Mock(returncode=code)

    with mock.patch.object(backend.subprocess, 'run', side_effect=fake_run), \
            mock.patch.object(backend, 'clear_screen'), \
            mock.patch.object(backend.termios, 'tcflush'), \
            mock.patch.object(backend, '_available_locales', return_value=AVAIL), \
            mock.patch.dict(backend.os.environ, environ, clear=True):
        result = _real_backend()._run(['--msgbox', 'hi', '8', '40'])
    return result, seen


class TestRunPassesEnv:
    def test_c_locale_child_gets_utf8_ctype(self):
        _, kw = _run_with(0, '', {'LC_ALL': 'C', 'PATH': '/bin'})
        assert kw['env']['LC_CTYPE'] == 'C.UTF-8'
        assert 'LC_ALL' not in kw['env']

    def test_healthy_locale_child_inherits(self):
        _, kw = _run_with(0, '', {'LANG': 'en_US.UTF-8', 'PATH': '/bin'})
        assert kw.get('env') is None


class TestExitLogging:
    @pytest.mark.parametrize('code,text', [(1, ''), (255, '')])
    def test_operator_answers_are_not_warnings(self, code, text, caplog):
        caplog.set_level(logging.DEBUG, logger=backend.logger.name)
        result, _ = _run_with(code, text, {'LANG': 'en_US.UTF-8'})
        assert result == (code, '')
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any('Dialog exited' in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize('code,text', [
        (255, 'Error: Failed to open terminal'), (2, ''), (3, ''),
        (1, '--editbox: unknown option'),   # Fable r1 F3: a usage error, not Cancel
    ])
    def test_faults_stay_warnings(self, code, text, caplog):
        caplog.set_level(logging.DEBUG, logger=backend.logger.name)
        _run_with(code, text, {'LANG': 'en_US.UTF-8'})
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warns and 'Dialog exited %d' % code in warns[0].getMessage()
