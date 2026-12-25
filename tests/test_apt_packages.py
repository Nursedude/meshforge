"""utils.apt_packages — ONE in-app apt install (2026-10-30).

Was a handler-private method in _nomadnet_service_ops.py; the in-app editor
needs the same act (install `dialog`, since whiptail has no editbox), and a
fixed mechanism with copies drifts (honest_failure_modes #5). Pins the argv
(sudo only when not root, argument list, timeout) and the (ok, output)
contract on every failure leg.
"""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from utils import apt_packages  # noqa: E402


def _run_recorder(rc=0, out="done", err=""):
    seen = {}
    def run(argv, **k):
        seen.update(argv=argv, **k)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    return seen, run


def test_non_root_prefixes_sudo(monkeypatch):
    seen, run = _run_recorder()
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 1000)
    ok, out = apt_packages.apt_install("dialog")
    assert ok is True and out == "done"
    assert seen["argv"] == ["sudo", "env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
                           "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "dialog"]
    assert seen["timeout"] > 0 and "shell" not in seen


def test_root_runs_apt_directly(monkeypatch):
    seen, run = _run_recorder()
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    apt_packages.apt_install("dialog")
    assert seen["argv"] == ["env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
                           "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "dialog"]


def test_nonzero_exit_is_failure_with_output(monkeypatch):
    _seen, run = _run_recorder(rc=100, out="", err="E: Unable to locate")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    ok, out = apt_packages.apt_install("dialog")
    assert ok is False and "Unable to locate" in out


def test_timeout_is_failure(monkeypatch):
    def run(argv, **k):
        raise subprocess.TimeoutExpired(argv, 1)
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    ok, out = apt_packages.apt_install("dialog", timeout=1)
    assert ok is False and "timed out" in out


def test_missing_binary_is_failure(monkeypatch):
    def run(argv, **k):
        raise FileNotFoundError("apt-get")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    assert apt_packages.apt_install("dialog")[0] is False


@pytest.mark.parametrize("bad", ["", "-y", "a b", "dialog;rm", "../x", "tmux\n"])
def test_rejects_a_name_apt_would_not_take_as_one_package(bad):
    with pytest.raises(ValueError):
        apt_packages.apt_install(bad)


def test_nomadnet_delegates_instead_of_keeping_a_copy():
    src = (SRC / "launcher_tui" / "handlers" / "_nomadnet_service_ops.py").read_text()
    assert "apt_packages" in src
    assert "['apt-get', 'install'" not in src


def test_unable_to_locate_runs_apt_update_then_retries_once(monkeypatch):
    # A fresh image / cleared lists: "E: Unable to locate package" is a stale
    # index, not a missing package (review round 2 #3).
    calls = []
    def run(argv, **k):
        calls.append(argv)
        if argv[-1] == "update":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        n = sum(1 for c in calls if c[-1] == "dialog")
        rc, err = (100, "E: Unable to locate package dialog") if n == 1 else (0, "")
        return SimpleNamespace(returncode=rc, stdout="", stderr=err)
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, _ = apt_packages.apt_install("dialog")
    assert ok is True
    inst = ["env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "dialog"]
    assert calls == [inst, ["env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update"], inst]


def test_default_timeout_is_not_shorter_than_pip_install():
    # A killed sudo mid-dpkg leaves the lock / an interrupted dpkg; give apt
    # the same room the other in-app installers get.
    import inspect
    sig = inspect.signature(apt_packages.apt_install)
    assert sig.parameters["timeout"].default >= 600


def test_install_never_waits_on_a_prompt_nobody_can_see(monkeypatch):
    # Output is captured, so a debconf question or a conffile prompt would sit
    # unseen until the 600 s kill left dpkg interrupted (review r1, 12-08):
    # noninteractive frontend + keep the operator's conffile.
    seen, run = _run_recorder()
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 1000)
    apt_packages.apt_install("mosquitto")
    argv = seen["argv"]
    assert argv[:4] == ["sudo", "env", "LC_ALL=C", "DEBIAN_FRONTEND=noninteractive"]
    assert "Dpkg::Options::=--force-confold" in argv
    assert "Dpkg::Options::=--force-confdef" in argv
    assert argv[-1] == "mosquitto"


def _stale_index_apt(first_install_err):
    """A fake apt whose install fails with `first_install_err` until `update` ran."""
    calls, state = [], {"updated": False}
    def run(argv, **k):
        calls.append((argv, k.get("timeout")))
        if argv[-1] == "update":
            state["updated"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if state["updated"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=100, stdout="", stderr=first_install_err)
    return calls, run


@pytest.mark.parametrize("err", [
    "E: Unable to locate package mosquitto",
    # lists weeks old: the indexed .deb left the mirror (Fable r2, 12-08) —
    # the mosquitto site's old unconditional update recovered this
    "E: Failed to fetch http://deb.debian.org/pool/m/mosquitto_2.0.11.deb  404  Not Found\n"
    "E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?",
    "E: Package 'mosquitto' has no installation candidate",
])
def test_every_stale_index_failure_refreshes_once_and_retries(monkeypatch, err):
    calls, run = _stale_index_apt(err)
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, _ = apt_packages.apt_install("mosquitto")
    assert ok is True
    assert [a[-1] for a, _t in calls] == ["mosquitto", "update", "mosquitto"]


def test_apt_speaks_english_so_the_retry_trigger_matches_on_any_locale(monkeypatch):
    # a de_DE box says "Paket mosquitto kann nicht gefunden werden" — the
    # trigger only reads apt's C-locale text (Fable r2, 12-08)
    seen, run = _run_recorder()
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 1000)
    apt_packages.apt_install("mosquitto")
    argv = seen["argv"]
    assert "LC_ALL=C" in argv
    assert argv.index("LC_ALL=C") < argv.index("apt-get")
    assert argv.index("env") < argv.index("LC_ALL=C")


def test_a_failed_refresh_is_said_with_both_outputs(monkeypatch):
    def run(argv, **k):
        if argv[-1] == "update":
            return SimpleNamespace(returncode=100, stdout="", stderr="E: Could not get lock /var/lib/apt/lists/lock")
        return SimpleNamespace(returncode=100, stdout="", stderr="E: Unable to locate package mosquitto")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, out = apt_packages.apt_install("mosquitto")
    assert ok is False
    assert "Unable to locate package" in out
    assert "apt-get update also failed" in out and "Could not get lock" in out


def test_the_refresh_gets_the_same_budget_as_the_install(monkeypatch):
    calls, run = _stale_index_apt("E: Unable to locate package mosquitto")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    apt_packages.apt_install("mosquitto", timeout=777)
    assert [t for _a, t in calls] == [777, 777, 777]


def test_a_real_failure_is_not_retried(monkeypatch):
    calls, run = _stale_index_apt("E: dpkg was interrupted, you must manually run 'dpkg --configure -a'")
    monkeypatch.setattr(apt_packages.subprocess, "run", run)
    monkeypatch.setattr(apt_packages.os, "geteuid", lambda: 0)
    ok, out = apt_packages.apt_install("mosquitto")
    assert ok is False and "dpkg was interrupted" in out
    assert len(calls) == 1
