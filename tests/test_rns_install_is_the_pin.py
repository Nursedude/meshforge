"""Everything that installs RNS, or tells a user how to, uses requirements/rns.txt.

`pipx install rns` was the advice on a dozen screens until 2026-12-26. It is
stock RNS, not the pinned fork, and pipx hides it from the app, so the screen
that said "RNS not installed" still said it afterwards.

Identical in MeshForge and MeshAnchor.
"""
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from core import orchestrator  # noqa: E402
from utils import pip_install  # noqa: E402

# `pip install ... rns`, and the list form ['pipx', 'install', 'rns']
STOCK = re.compile(r"""pip[x3]?['", ]+install\b[^#|\n]*?[\s'"](?:rns|lxmf)(?![\w./-])""")


def _shipped():
    out = subprocess.run(["git", "ls-files", "src", "scripts", "templates", "docs", "README.md"],
                         cwd=ROOT, capture_output=True, text=True, timeout=30, check=True).stdout
    return [f for f in out.split("\n") if f.endswith((".py", ".sh", ".json", ".conf", ".service", ".md"))
            and not f.endswith("__version__.py") and not f.startswith("docs/substack")]


def test_the_pattern_sees_every_shape_it_replaced():
    for bad in ("pipx install rns", "pip3 install --user --break-system-packages rns",
                "['pipx', 'install', 'rns']", "pip3 install rns nomadnet", "pip install lxmf"):
        assert STOCK.search(bad), bad
    assert not STOCK.search(pip_install.RNS_INSTALL_CMD)


def test_nothing_shipped_installs_or_advises_stock_rns():
    files = _shipped()
    assert len(files) > 300
    bad = [f"{f}:{n}: {line.strip()[:120]}" for f in files
           for n, line in enumerate((ROOT / f).read_text(errors="replace").split("\n"), 1)
           if STOCK.search(line)]
    assert not bad, "\n".join(bad)


def test_the_command_names_a_file_that_carries_the_pin():
    assert pip_install.PINNED_RNS == ROOT / "requirements" / "rns.txt"
    assert str(pip_install.PINNED_RNS) in pip_install.RNS_INSTALL_CMD
    assert re.search(r"^rns @ git\+https", pip_install.PINNED_RNS.read_text(), re.M)


def _install_missing(result):
    with patch.object(orchestrator.ServiceOrchestrator, "is_installed",
                      lambda self, name: name != "rnsd"), \
         patch("utils.pip_install.pip_install", return_value=result) as pip, \
         patch.object(orchestrator.subprocess, "run",
                      side_effect=AssertionError("raw install")):
        ok = orchestrator.ServiceOrchestrator().install_missing()
    return ok, pip


def test_the_orchestrator_installs_the_pin_and_checks_it_imports():
    ok, pip = _install_missing(pip_install.PipResult(True))
    assert ok is True
    assert pip.call_args.args == ([],)
    kw = pip.call_args.kwargs
    assert kw["requirements_file"] == pip_install.PINNED_RNS and kw["verify_import"] == "RNS"
    # where rnsd runs, as the installer does: the system python, as root
    assert kw["python"] == "python3" and kw["sudo"] is True and kw["ignore_installed"] is True


def test_a_failed_rns_install_is_a_failure():
    ok, _ = _install_missing(pip_install.PipResult(False, detail="no network"))
    assert ok is False
