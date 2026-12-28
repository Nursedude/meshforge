"""The bugs the menu emulator found on its first run (2026-12-28)."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
for _p in (_SRC, _SRC / "launcher_tui"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


class _Dialog:
    def __init__(self, inputs=()):
        self.inputs, self.shown = list(inputs), []

    def msgbox(self, title, text, **_k):
        self.shown.append((title, text))

    def infobox(self, *_a, **_k):
        pass

    def inputbox(self, *_a, **_k):
        return self.inputs.pop(0)

    def menu(self, *_a, **_k):
        return "stock_whip"


def _handler(cls, inputs=()):
    h = cls()
    h.ctx = SimpleNamespace(dialog=_Dialog(inputs), wait_for_enter=lambda *a: None)
    return h


@pytest.mark.parametrize("question", ["What is SNR?", "How does LoRa modulation work?"])
def test_knowledge_base_answers(question):
    from handlers.ai_tools import AIToolsHandler
    h = _handler(AIToolsHandler)
    h._query_knowledge(question)
    title, text = h.ctx.dialog.shown[-1]
    assert title == "Knowledge Base Results" and "--- Result 1: " in text


@pytest.mark.parametrize("inputs", [["test"], ["0", "test"], ["0", "0"], ["nan"], ["0", "-5"]])
@pytest.mark.parametrize("screen", ["_antenna_compare_all", "_antenna_coverage_estimate"])
def test_antenna_tools_refuse_what_is_not_a_number(screen, inputs):
    from handlers.rf_tools import RFToolsHandler
    h = _handler(RFToolsHandler, inputs)
    getattr(h, screen)()
    assert h.ctx.dialog.shown[-1][0] == "Invalid number"


def test_fresnel_at_zero_mhz_is_an_invalid_number():
    from handlers.rf_tools import RFToolsHandler
    h = _handler(RFToolsHandler, ["5", "0"])
    h._calc_fresnel()
    assert "Invalid number" in h.ctx.dialog.shown[-1][1]


def test_repair_goes_on_when_a_folder_cannot_be_read(tmp_path, capsys):
    # Without sudo, looking in /root raised AFTER rnsd and its clients had been
    # stopped, so the repair ended there and left RNS down.
    from handlers import _rns_repair as rr
    mine = tmp_path / ".reticulum" / "storage"
    mine.mkdir(parents=True)
    (mine / "shared_instance_x").write_text("k")
    (mine / "identity").write_text("keep")
    real = rr.os.listdir

    def listdir(p):
        if str(p).startswith(("/root", "/etc")):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p)
    with patch.object(rr, "get_real_user_home", return_value=tmp_path), \
            patch.object(rr.os, "listdir", listdir), \
            patch.object(Path, "exists", side_effect=PermissionError(13, "x")):
        assert rr._clear_stale_auth_files() == 1
    assert not list(mine.glob("shared_instance_*")) and (mine / "identity").exists() is True
    assert "Could not look in /root/.reticulum/storage" in capsys.readouterr().out


@pytest.mark.parametrize("damage", [lambda b: b[:40], lambda b: b[:2], lambda b: b[:60] + b"\xff" * 40])
def test_a_damaged_backup_is_called_corrupted(tmp_path, damage):
    import io
    import os
    import tarfile
    from commands.fleet_backup import verify_backup
    good = tmp_path / "a.tar.gz"
    with tarfile.open(good, "w:gz") as t:
        info = tarfile.TarInfo("manifest.json")
        info.size = 5000
        t.addfile(info, io.BytesIO(os.urandom(5000)))
    assert verify_backup(str(good)).success
    bad = tmp_path / "b.tar.gz"
    bad.write_bytes(damage(good.read_bytes()))
    r = verify_backup(str(bad))
    assert not r.success and r.message == "Archive is corrupted"


@pytest.mark.parametrize("error, expect", [
    (PermissionError(13, "Permission denied"), None),
    (FileNotFoundError(2, "No such file"), False),
    (None, True),
])
def test_certificate_state_without_sudo_is_unknown_not_a_crash(error, expect):
    from handlers.web_client import WebClientHandler
    from utils import ssl_cert
    with patch("os.stat", side_effect=error, return_value=object()):
        assert ssl_cert.is_cert_installed() is expect
    h = _handler(WebClientHandler)
    said = []
    h.ctx.dialog.menu = lambda title, text, *_a, **_k: said.append(text)
    with patch.object(ssl_cert, "is_cert_installed", return_value=expect):
        h._show_ssl_certificate_help("192.0.2.1")
    assert {None: "cannot tell without sudo", False: "NOT installed", True: "INSTALLED"}[expect] in said[0]
