"""The first-run wizard makes an rnsd service for the operator, never for root.

2026-12-26: it wrote a unit with no User=, which systemd runs as root, for an
rnsd the operator had running as themselves.
"""
import getpass
import os
import re
from pathlib import Path

import pytest

import setup_wizard as sw

ME = getpass.getuser()


@pytest.fixture
def wizard(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "SHARED_RNS_CONFIG", tmp_path / "absent", raising=False)
    monkeypatch.setattr(sw, "_rnsd_uids", lambda: set(), raising=False)
    w = object.__new__(sw.SetupWizard)
    w.said, w.units, w.trees = [], {}, []
    w._print = lambda text, *_: w.said.append(text)
    w._record_decision = lambda *a: None
    monkeypatch.setattr(sw, "_sudo_write", lambda p, t: (w.units.__setitem__(p, t), (True, ""))[1])
    monkeypatch.setattr(sw, "_enable_service", lambda n: (True, ""))
    monkeypatch.setattr(sw, "apply_logfile_perms", lambda u: w.trees.append(u), raising=False)
    monkeypatch.setattr(sw, "get_real_username", lambda: ME, raising=False)
    return w


@pytest.mark.skipif(ME == "root", reason="needs a login that is not root")
def test_the_unit_names_the_operator(wizard):
    assert wizard._create_rnsd_service() is True
    (text,) = wizard.units.values()
    service = text[text.index("[Service]"):text.index("[Install]")].splitlines()
    assert f"User={ME}" in service


@pytest.mark.parametrize("who", ["root", "unknown", "", "no-such-login-here", "x\nUser=root"])
def test_no_operator_makes_no_unit_and_says_why(wizard, monkeypatch, who):
    monkeypatch.setattr(sw, "get_real_username", lambda: who, raising=False)
    assert wizard._create_rnsd_service() is False
    assert wizard.units == {} and "root" in " ".join(wizard.said)


@pytest.mark.skipif(ME == "root", reason="needs a login that is not root")
@pytest.mark.parametrize("shared", [True, False])
def test_the_shared_config_tree_goes_to_the_operator_first(wizard, monkeypatch, tmp_path, shared):
    config = tmp_path / "config"
    if shared:
        config.write_text("[reticulum]\n")
    monkeypatch.setattr(sw, "SHARED_RNS_CONFIG", config, raising=False)
    assert wizard._create_rnsd_service() is True
    assert wizard.trees == ([ME] if shared else [])


@pytest.mark.skipif(ME == "root", reason="needs a login that is not root")
def test_a_tree_that_cannot_be_handed_over_makes_no_unit(wizard, monkeypatch, tmp_path):
    config = tmp_path / "config"
    config.write_text("[reticulum]\n")

    def refuse(_user):
        raise OSError("no")
    monkeypatch.setattr(sw, "SHARED_RNS_CONFIG", config, raising=False)
    monkeypatch.setattr(sw, "apply_logfile_perms", refuse, raising=False)
    assert wizard._create_rnsd_service() is False and wizard.units == {}


@pytest.mark.parametrize("where", ["system", "packaged", "user"])
def test_a_service_in_any_place_is_not_offered_a_twin(wizard, monkeypatch, tmp_path, where):
    """Two rnsd on one box fight for the shared instance (#69)."""
    places = {n: tmp_path / n for n in ("system", "packaged", "user")}
    for p in places.values():
        p.mkdir()
    monkeypatch.setattr(sw, "_unit_dirs", lambda: list(places.values()), raising=False)
    assert wizard._check_systemd_exists("rnsd") is False
    (places[where] / "rnsd.service").write_text("[Service]\n")
    assert wizard._check_systemd_exists("rnsd") is True


def test_the_places_looked_in():
    assert {Path("/etc/systemd/system"), Path("/usr/lib/systemd/system")} <= set(sw._unit_dirs())
    assert any(p.parts[-3:] == (".config", "systemd", "user") for p in sw._unit_dirs())


@pytest.mark.skipif(ME == "root", reason="needs a login that is not root")
@pytest.mark.parametrize("uids,made", [(set(), True), ({os.getuid()}, True), ({0}, False),
                                       ({os.getuid(), 0}, False)])
def test_an_rnsd_somebody_else_runs_is_not_taken_over(wizard, monkeypatch, uids, made):
    monkeypatch.setattr(sw, "_rnsd_uids", lambda: uids, raising=False)
    assert wizard._create_rnsd_service() is made and bool(wizard.units) is made


def test_a_masked_or_dangling_unit_is_a_service(wizard, monkeypatch, tmp_path):
    (tmp_path / "rnsd.service").symlink_to("/nowhere/rnsd.service")
    monkeypatch.setattr(sw, "_unit_dirs", lambda: [tmp_path], raising=False)
    assert wizard._check_systemd_exists("rnsd") is True


def test_rns_comes_from_the_pinned_list(wizard, monkeypatch):
    """2026-12-26, pip dry run: a bare `rns` is stock, not the version this app pins."""
    import utils.pip_install as pip
    calls = []
    monkeypatch.setattr(pip, "pip_install",
                        lambda packages, **k: (calls.append((list(packages), k)), pip.PipResult(True))[1])
    assert wizard._install_rns() is True
    ((packages, options),) = calls
    listed = Path(options["requirements_file"])
    assert packages == [] and listed.parts[-2:] == ("requirements", "rns.txt")
    assert re.search(r"^rns @ git\+https://github.com/Nursedude/reticulum", listed.read_text(), re.M)


def test_no_caller_asks_for_bare_rns():
    assert "_install_package('rns'" not in Path(sw.__file__).read_text()
