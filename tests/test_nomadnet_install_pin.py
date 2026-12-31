"""A new user's NomadNet must be able to hear our gateway (BIC-4, 2026-12-29).

The installer took PyPI's newest NomadNet; its Reticulum 1.6.2 refuses ours, and
the drill stayed green because it stopped NomadNet and received with our own.
"""
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "scripts/install_nomadnet.sh"
_spec = importlib.util.spec_from_file_location("v_m2r", ROOT / "scripts/validate_mesh_to_rns.py")
v = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v)

FUNCTIONS = ("pipx_install_nomadnet", "nomadnet_rns_state", "warn_if_deaf", "do_install", "do_reinstall")


def fn(name):
    return re.search(rf"^{name}\(\) {{\n.*?^}}$", INSTALLER.read_text(), re.M | re.S).group(0)


def sh(tmp_path, body, **env):
    # only the functions under test: the whole script would act on the real home
    script = tmp_path / "t.sh"
    script.write_text("set -euo pipefail\nREAL_USER=x\nrun_as_user() { \"$@\"; }\n"
                      "run_as_user_with_path() { printf '<%s>' \"$@\"; echo; }\n"
                      + "\n".join(fn(n) for n in FUNCTIONS) + "\n" + body + "\n")
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=20,
                          env={"PATH": os.environ["PATH"], **env})


def test_install_takes_the_versions_from_the_file(tmp_path):
    pins = ROOT / "requirements/nomadnet.txt"
    r = sh(tmp_path, "pipx_install_nomadnet", NN_CONSTRAINTS=str(pins))
    assert f"<pipx><install><--pip-args=--constraint {pins}><nomadnet>" in r.stdout
    got = dict(ln.split("==") for ln in pins.read_text().splitlines() if "==" in ln and ln[0] != "#")
    assert set(got) == {"nomadnet", "rns", "lxmf"}
    assert tuple(map(int, got["rns"].split("."))) < (1, 6, 2)
    # a bot must not offer the version this file exists to refuse
    bot = (ROOT / ".github/dependabot.yml").read_text()
    assert all(f"- dependency-name: {name}\n" in bot for name in got)


def test_no_versions_file_installs_nothing(tmp_path):
    r = sh(tmp_path, "pipx_install_nomadnet", NN_CONSTRAINTS=str(tmp_path / "gone"))
    assert r.returncode == 1 and "<pipx>" not in r.stdout


def test_a_reinstall_is_pinned_and_removes_nothing_it_cannot_replace(tmp_path):
    stubs = "WIPE_IDENTITY=no; IDENTITY_DIR=x; ensure_pipx() { :; }; pipx_uninstall_nomadnet() { echo GONE; }\n"
    stubs += "set_aside_foreign_launcher() { :; }; owe_restart() { :; }; SET_ASIDE=\n"
    pins = str(ROOT / "requirements/nomadnet.txt")
    ok = sh(tmp_path, stubs + "do_reinstall", NN_CONSTRAINTS=pins, MF_NOMADNET_NEWEST="0")
    assert "GONE" in ok.stdout and f"--constraint {pins}" in ok.stdout
    r = sh(tmp_path, stubs + "do_reinstall", NN_CONSTRAINTS=str(tmp_path / "gone"))
    assert r.returncode == 1 and "GONE" not in r.stdout


def test_install_and_check_both_look_at_an_installed_nomadnet(tmp_path):
    stubs = "detect_install_method() { echo pipx; }; warn_if_deaf() { echo LOOKED; return 1; }\n"
    r = sh(tmp_path, stubs + "do_install")
    assert r.returncode == 0 and "LOOKED" in r.stdout
    check = fn("do_check").replace("do_check()", "do_check_t()")
    r = sh(tmp_path, stubs + "canonical_exec_command() { echo x; }; wrapper_is_current() { :; }\n"
           "unit_is_current() { :; }; rns_alignment_ok() { :; }\n" + check + "\ndo_check_t",
           WRAPPER_DEST="w", UNIT_DEST="u")
    assert r.returncode == 1 and "LOOKED" in r.stdout and "drifted (1" in r.stdout


@pytest.mark.parametrize("ver, state", [
    ("1.6.2", "deaf 1.6.2"), ("1.10.0", "deaf 1.10.0"), ("1.6.1", "ok 1.6.1"),
    ("1.3.9+mf.1", "ok 1.3.9+mf.1"), ("1.6.2+mf.0", "ok 1.6.2+mf.0"), ("", "unknown")])
def test_an_installed_nomadnet_that_cannot_hear_us_is_named(tmp_path, ver, state):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "nomadnet").write_text("")
    (d / "python3").write_text(f"#!/bin/sh\necho '{ver}'\n")
    (d / "python3").chmod(0o755)
    env = {"NN_BIN": str(d / "nomadnet")}
    assert sh(tmp_path, "nomadnet_rns_state", **env).stdout.strip() == state
    assert (sh(tmp_path, "warn_if_deaf", **env).returncode == 0) == state.startswith("ok")


def test_the_nomadnet_our_own_unit_starts_is_seen():
    # drills 52517751431 / 52517771403: running under our wrapper, read as "not running"
    dest = re.search(r'^WRAPPER_DEST="(.*)"$', INSTALLER.read_text(), re.M).group(1)
    argv = ["/home/ham/.local/share/pipx/venvs/nomadnet/bin/python3",
            dest.replace("${REAL_HOME}", "/home/ham"), "--rnsconfig", "/etc/reticulum"]
    assert v._runs_nomadnet(argv)
    assert not v._runs_nomadnet(["/usr/bin/tmux", "new-session", " ".join(argv)])
    assert not v._runs_nomadnet(["vim", argv[1]])


def test_no_hint_sends_a_user_around_the_installer():
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "src").rglob("*.py")
            if re.search(r"pipx (re)?install nomadnet", p.read_text(encoding="utf-8"))]
    assert hits == []


@pytest.mark.parametrize("stored, running, want", [
    (b"\x82text NONCE", [7], v.ARRIVED), (b"other", [7], v.NOT_ARRIVED), (b"other", [], v.UNKNOWN)])
def test_the_verdict_is_what_nomadnet_stored(tmp_path, monkeypatch, stored, running, want):
    conv = tmp_path / "conversations" / ("ab" * 16)
    conv.mkdir(parents=True)

    def publish(*_):
        (conv / "m").write_bytes(stored)

    monkeypatch.setattr(v, "nomadnet_pids", lambda: (running, 0))
    monkeypatch.setattr(v, "publish", publish)
    assert v.await_in_nomadnet(None, {"topic": "t", "payload": {}}, "NONCE", tmp_path, 0.05, 0.01) == want


def test_a_folder_it_may_not_open_is_unknown_never_not_arrived(tmp_path, monkeypatch):
    (tmp_path / "conversations/a").mkdir(parents=True)
    real = v.os.scandir
    shut = ["/a"]

    def scandir(p):
        if str(p).endswith(tuple(shut)):
            raise PermissionError(p)
        return real(p)

    monkeypatch.setattr(v.os, "scandir", scandir)
    monkeypatch.setattr(v, "nomadnet_pids", lambda: ([7], 0))
    monkeypatch.setattr(v, "publish", lambda *a: None)
    plan = {"topic": "t", "payload": {}}
    assert v.await_in_nomadnet(None, plan, "NONCE", tmp_path, 0.02, 0.01) == v.UNKNOWN
    shut[:] = ["/conversations"]
    assert v.await_in_nomadnet(None, plan, "NONCE", tmp_path, 0.02, 0.01) == v.UNKNOWN
    assert v.await_in_nomadnet(None, plan, "NONCE", tmp_path / "gone", 0.02, 0.01) == v.UNKNOWN
    shut[:] = ["/nothing is shut now"]
    assert v.await_in_nomadnet(None, plan, "NONCE", tmp_path, 0.02, 0.01) == v.NOT_ARRIVED
    monkeypatch.setattr(v, "publish", lambda *a: "no broker")
    assert v.await_in_nomadnet(None, plan, "NONCE", tmp_path, 0.02, 0.01) == v.UNKNOWN


@pytest.mark.parametrize("dest, running, want, sent", [
    ("own", [7], v.ARRIVED, 1), ("own", [], v.UNKNOWN, 0), ("", [7], v.UNKNOWN, 0), ("cd" * 16, [7], v.REFUSED, 0)])
def test_in_nomadnet_publishes_only_to_this_nomadnet(tmp_path, monkeypatch, dest, running, want, sent):
    RNS = pytest.importorskip("RNS")
    pytest.importorskip("LXMF")
    from types import SimpleNamespace
    ident = RNS.Identity()
    # a second folder NomadNet would load first: the old one must not be read
    live = tmp_path / ".config/nomadnetwork"
    (live / "storage/conversations").mkdir(parents=True)
    (live / "config").write_text("")
    ident.to_file(str(live / "storage/identity"))
    (tmp_path / ".nomadnetwork/storage/conversations").mkdir(parents=True)
    if dest == "own":
        dest = RNS.Destination.hash(ident, "lxmf", "delivery").hex()
    asked = []
    monkeypatch.setattr("utils.paths.get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(v, "load_gateway_config", lambda: (SimpleNamespace(), None))
    monkeypatch.setattr(v, "nomadnet_pids", lambda: (running, 0))
    monkeypatch.setattr(v, "probe_plan", lambda c, n: {"dests": [dest], "topic": "t", "payload": {}})
    monkeypatch.setattr(v, "await_in_nomadnet",
                        lambda c, p, n, storage, t: asked.append(storage) or v.ARRIVED)
    assert v.main(["--in-nomadnet"]) == want
    assert asked == [live / "storage"] * sent


def test_an_unfinished_file_is_not_arrival(tmp_path):
    (tmp_path / "c").mkdir()
    (tmp_path / "c/m.tmp.1").write_bytes(b"NONCE")
    assert v.nonce_in_conversations(tmp_path, "NONCE") == (False, 0)


def whole_script(tmp_path, *args, launcher="pip-user", pipx_ok=True, aligned=True, restart_ok=True):
    """The real script, start to end, on a pretend home. pipx is a stand-in with
    the one rule that matters: it never replaces a file it did not make."""
    home, stub = tmp_path / "home", tmp_path / "stub"
    for d in (home / ".local/bin", home / ".config/meshforge", stub):
        d.mkdir(parents=True, exist_ok=True)
    nn, venv = home / ".local/bin/nomadnet", home / ".local/share/pipx/venvs/nomadnet/bin"
    if launcher == "pip-user":
        nn.write_text("#!/usr/bin/python3\n# old one\n")
    elif launcher in ("own-venv", "other-pipx"):
        own = home / ("myvenv/bin" if launcher == "own-venv" else "old/pipx/venvs/nomadnet/bin")
        own.mkdir(parents=True)
        for f in ("nomadnet", "python3"):
            (own / f).write_text("#!/bin/sh\n# old one\n")
            (own / f).chmod(0o755)
        nn.symlink_to(own / "nomadnet")
    elif launcher == "pipx":
        venv.mkdir(parents=True, exist_ok=True)
        for f in ("nomadnet", "python3"):
            (venv / f).write_text("#!/bin/sh\necho 1.6.1\n")
            (venv / f).chmod(0o755)
        if not nn.is_symlink():
            nn.symlink_to(venv / "nomadnet")
    log = tmp_path / "calls"
    log.write_text("")
    for name, body in {
        "install": """# as Ubuntu 26.04's Rust install(1): no pipe over a file that is there
for last; do :; done
case " $* " in *" /dev/stdin "*) [ ! -e "$last" ] || { echo "install: No such file or directory" >&2; exit 1; };; esac
exec /usr/bin/install "$@\"""",
        "getent": f'echo "u:x:1:1::{home}:/bin/sh"',
        "pipx": f"""echo "pipx $1" >>{log}
[ "$1" = install ] || exit 0
{"exit 1" if not pipx_ok else ""}
mkdir -p {venv}; for f in nomadnet python3; do printf '#!/bin/sh\\necho 1.6.1\\n' >{venv}/$f; chmod +x {venv}/$f; done
[ -e {nn} ] || ln -s {venv}/nomadnet {nn}""",
        "systemctl": f'echo "systemctl $*" >>{log}\ncase "$*" in *restart*) exit {0 if restart_ok else 1};; esac',
        "sudo": "exit 0", "loginctl": "exit 0", "tmux": "exit 0",
        "python3": "exit 0" if aligned else "exit 1", "sleep": "exit 0",
    }.items():
        (stub / name).write_text("#!/bin/sh\n" + body + "\n")
        (stub / name).chmod(0o755)
    r = subprocess.run(["bash", str(INSTALLER), *args], capture_output=True, text=True, timeout=25,
                       env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(home)})
    unit = home / ".config/systemd/user/nomadnet.service"
    return r, nn, unit, log.read_text()


@pytest.mark.parametrize("launcher", ["pip-user", "own-venv", "other-pipx"])
def test_a_nomadnet_pipx_did_not_install_can_be_reinstalled(tmp_path, launcher):
    """2026-12-31: the script told pip-user people to run --reinstall,
    and pipx then left their old launcher in place, so no unit could be written."""
    r, nn, unit, calls = whole_script(tmp_path, "--reinstall", launcher=launcher)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ".local/share/pipx/venvs/nomadnet" in str(nn.resolve())
    assert ".local/share/pipx/venvs/nomadnet/bin/python3" in unit.read_text()
    # the old one is kept, and the person is told where
    kept = nn.with_name("nomadnet.before-pipx")
    assert "old one" in kept.read_text() and str(kept) in r.stdout
    # NomadNet was running: "start" would leave the old program up
    assert "systemctl --user restart nomadnet" in calls


def test_a_failed_reinstall_puts_the_old_nomadnet_back(tmp_path):
    r, nn, unit, calls = whole_script(tmp_path, "--reinstall", pipx_ok=False)
    assert r.returncode != 0 and "old one" in nn.read_text()
    assert not unit.exists() and "restart" not in calls
    assert not list(tmp_path.rglob("*.restart-owed"))


def test_a_plain_run_on_pip_user_changes_nothing_and_says_what_to_do(tmp_path):
    r, nn, unit, calls = whole_script(tmp_path)
    assert r.returncode != 0 and "--reinstall" in r.stderr and "Nothing was changed" in r.stderr
    assert "old one" in nn.read_text() and not unit.exists() and calls == ""
    assert not (tmp_path / "home/.config/meshforge/nomadnet_wrapper.py").exists()
    # the app's "Reinstall NomadNet" reads this line to pick what to run
    r = whole_script(tmp_path, "--check")[0]
    assert re.search(r"install method:\s+(\S+)", r.stdout).group(1) == "pip-user"


def test_a_refresh_restarts_nomadnet_only_when_something_changed(tmp_path):
    _, _, _, first = whole_script(tmp_path, "--refresh", launcher="pipx")
    assert "systemctl --user restart nomadnet" in first
    r, _, _, second = whole_script(tmp_path, "--refresh", launcher="pipx")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "restart" not in second and "systemctl --user start nomadnet" in second
    # nothing differs on disk after a reinstall, but the program is a new one
    _, _, _, third = whole_script(tmp_path, "--reinstall", launcher="pipx")
    assert "systemctl --user restart nomadnet" in third


def test_a_reinstall_that_stopped_half_way_still_restarts_on_the_next_run(tmp_path):
    whole_script(tmp_path, "--refresh", launcher="pipx")
    r, _, _, calls = whole_script(tmp_path, "--reinstall", launcher="pipx", aligned=False)
    assert r.returncode == 3 and "restart" not in calls and "--refresh" in r.stderr
    # a restart that failed is still owed
    assert whole_script(tmp_path, "--refresh", launcher="pipx", restart_ok=False)[0].returncode != 0
    r, _, _, calls = whole_script(tmp_path, "--refresh", launcher="pipx")
    assert r.returncode == 0 and "systemctl --user restart nomadnet" in calls
    _, _, _, calls = whole_script(tmp_path, "--refresh", launcher="pipx")
    assert "restart" not in calls
