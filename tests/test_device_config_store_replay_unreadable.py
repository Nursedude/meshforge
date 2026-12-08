"""A saved-settings store that EXISTS but cannot be read is never replayed
as "nothing saved" — on ANY Python (hfm #1/#2).

Before: ``load_device_config`` mapped a parse error, a non-mapping file and
(on Python 3.14, where ``Path.exists()`` returns False on EACCES) an
untraversable config dir to ``{}``. ``apply_saved_config`` then answered
``(True, "No saved device settings to apply")`` and the TUI restart flow
said "meshtasticd restarted." under a Success title — the operator's lora /
owner settings were silently never re-applied after the restart.

Now there is ONE reader: ``load_device_config`` is tri-state (absent -> {},
present -> the mapping, present-and-unreadable -> RAISES), and both
consumers say the settings were NOT re-applied.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
from utils import device_config_store as dcs  # noqa: E402


def _py314_exists(self, *, follow_symlinks=True):
    """Python 3.14 Path.exists(): never raises; EACCES reads False."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "cfg" / "device_config.yaml"
    path.parent.mkdir()
    with patch("utils.device_config_store._get_config_path", return_value=path), \
            patch("utils.device_config_store._fix_file_ownership"):
        yield path


@pytest.fixture
def locked_store(store, monkeypatch):
    store.write_text("lora:\n  modem_preset: SHORT_TURBO\n")
    monkeypatch.setattr(Path, "exists", _py314_exists)
    store.parent.chmod(0)
    try:
        yield store
    finally:
        store.parent.chmod(0o700)


DAMAGED = {"parse_error": "lora: [unclosed\n", "not_a_mapping": "- a\n- b\n"}
needs_non_root = pytest.mark.skipif(os.geteuid() == 0,
                                    reason="root traverses a mode-000 dir")


# ---- the reader ---------------------------------------------------------

def test_absent_store_reads_empty(store):
    assert dcs.load_device_config() == {}


def test_empty_file_reads_empty(store):
    store.write_text("")
    assert dcs.load_device_config() == {}


@pytest.mark.parametrize("text", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_damaged_store_raises_never_reads_empty(store, text):
    store.write_text(text)
    with pytest.raises(dcs.DeviceConfigUnreadable):
        dcs.load_device_config()


@needs_non_root
def test_an_untraversable_store_raises_never_reads_empty(locked_store):
    assert locked_store.exists() is False          # the 3.14 trap is live
    with pytest.raises(OSError):
        dcs.load_device_config()


# ---- consumer 1: apply_saved_config -------------------------------------

@pytest.mark.parametrize("text", DAMAGED.values(), ids=DAMAGED.keys())
def test_replay_of_a_damaged_store_fails_and_says_so(store, text):
    store.write_text(text)
    cli = MagicMock()
    ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "not re-applied" in msg.lower() and "No saved device settings" not in msg
    cli.run.assert_not_called()


@needs_non_root
def test_replay_of_an_untraversable_store_fails_and_says_so(locked_store):
    cli = MagicMock()
    ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "not re-applied" in msg.lower() and "PermissionError" in msg
    cli.run.assert_not_called()


def test_replay_of_an_absent_store_is_still_a_clean_noop(store):
    cli = MagicMock()
    assert dcs.apply_saved_config(cli) == (True, "No saved device settings to apply")
    cli.run.assert_not_called()


# ---- consumer 2: the TUI restart flow -----------------------------------

def _restart():
    from handlers.meshtasticd_config import MeshtasticdConfigHandler
    h = MeshtasticdConfigHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog._yesno_returns = [True, False]
    with patch("handlers.meshtasticd_config.apply_config_and_restart",
               return_value=(True, "ok")):
        h._restart_meshtasticd()
    return h.ctx.dialog.calls


def _boxes(calls):
    return [c for c in calls if c[0] == "msgbox"]


@pytest.mark.parametrize("text", DAMAGED.values(), ids=DAMAGED.keys())
def test_restart_with_a_damaged_store_never_says_plain_success(store, text):
    store.write_text(text)
    boxes = _boxes(_restart())
    assert boxes, "the restart flow showed no result at all"
    title, body = boxes[-1][1]
    assert title != "Success"
    assert "restarted" in body and "NOT re-applied" in body
    # the purge's caveat rides the same box (Fable r1: an early return dropped it)
    assert "may still hold a password" in body


@needs_non_root
def test_restart_with_an_untraversable_store_never_says_plain_success(locked_store):
    boxes = _boxes(_restart())
    title, body = boxes[-1][1]
    assert title != "Success"
    assert "NOT re-applied" in body


# ---- a mis-shaped SECTION (Fable r1 pre_existing, folded) ----------------
# `lora: 5` raised AttributeError out of the replay; the TUI then said
# "Restart failed" for a restart that succeeded. A bare `lora:` is empty.

@pytest.mark.parametrize("text", ["lora: 5\nowner:\n  long_name: keep\n",
                                  "lora: [a]\nowner:\n  long_name: keep\n"],
                         ids=["scalar", "list"])
def test_a_misshaped_section_is_named_and_the_rest_replays(store, text):
    store.write_text(text)
    cli = MagicMock()
    cli.run.return_value = MagicMock(success=True)
    with patch("utils.device_config_store.time.sleep"):
        ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "lora: not a settings list" in msg and "NOT re-applied" in msg
    assert "long_name=keep: OK" in msg


def test_a_bare_section_reads_empty_not_failed(store):
    store.write_text("lora:\nowner:\n  long_name: keep\n")
    cli = MagicMock()
    cli.run.return_value = MagicMock(success=True)
    with patch("utils.device_config_store.time.sleep"):
        ok, msg = dcs.apply_saved_config(cli)
    assert ok is True and "long_name=keep: OK" in msg
