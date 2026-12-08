"""device_config_store's strict reader never reads an untraversable store as
absent — on ANY Python.

Python 3.14 changed ``Path.exists()`` to RETURN False on a PermissionError
(3.13 raised it; measured 2026-12-07, 3.13.5 vs 3.14.10). ``_load_strict``
gated on ``exists()``, so on the 3.14 workers an untraversable config dir
read as "nothing stored": ``forget_secret_settings()`` answered ``[]`` (no
stored secret) while the file still held one (hfm #2). It now gates on
``utils.paths.path_present`` (MeshAnchor port: the same fix rode the
device_config_store data-loss port, 2026-12-07).
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from utils import device_config_store as dcs


def _py314_exists(self, *, follow_symlinks=True):
    """Python 3.14 Path.exists(): never raises; EACCES reads False."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


@pytest.fixture
def locked_store(tmp_path, monkeypatch):
    d = tmp_path / "cfg"
    d.mkdir()
    path = d / "device_config.yaml"
    path.write_text("mqtt:\n  password: s3cret\n")
    monkeypatch.setattr(Path, "exists", _py314_exists)
    d.chmod(0)
    try:
        with patch("utils.device_config_store._get_config_path", return_value=path), \
                patch("utils.device_config_store._fix_file_ownership"):
            yield path
    finally:
        d.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 dir")
def test_the_314_trap_is_live(locked_store):
    assert locked_store.exists() is False          # the stub really emulates 3.14


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 dir")
@pytest.mark.parametrize("call", [
    lambda: dcs._load_strict(),
    lambda: dcs.forget_secret_settings(),
    lambda: dcs.forget_device_settings("mqtt", ["password"]),
], ids=["load_strict", "forget_secret", "forget_device"])
def test_an_untraversable_store_raises_never_reads_nothing_stored(locked_store, call):
    with pytest.raises(OSError):
        call()


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 dir")
def test_a_save_into_an_untraversable_store_reports_failure(locked_store):
    assert dcs.save_device_setting("mqtt", "address", "m") is False
