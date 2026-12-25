"""Every installer: the radio is not root, and never comes back as a new node.

BYTE-IDENTICAL in MeshForge and MeshAnchor (MeshForge scripts/parity_check.py).
Until 2026-12-25 four places in each app wrote ``User=root`` for the daemon that
listens on the network, hiding the Debian package's own unit.
"""
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (REPO / "src", REPO / "src" / "launcher_tui", REPO / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from utils import meshtasticd_setup as setup  # noqa: E402

PLACEHOLDER = '[Service]\nType=oneshot\nExecStart=/bin/echo "No radio detected."\n'
ROOT_UNIT = "[Service]\nUser=root\nExecStart=/usr/bin/meshtasticd\n"
CHOWN = ["chown", "-R", "--no-dereference", "meshtasticd:meshtasticd"]
RELOAD = ["systemctl", "daemon-reload"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box in a folder: commands are recorded, `test`, `rm` and `true` are real."""
    b = SimpleNamespace(etc=tmp_path / "etc", local=tmp_path / "local.service",
                        pkg=tmp_path / "pkg.service", root=tmp_path / "device.proto",
                        home=tmp_path / "home", ran=[], fail=None, enabled=True,
                        user=True, groups=("spi", "dialout"))
    b.etc.mkdir()
    (b.etc / "config.yaml").write_text("Lora:\n  Module: auto\n")
    b.pkg.write_text("[Service]\nUser=meshtasticd\n")
    for name, value in (("MAIN_CONFIG", b.etc / "config.yaml"), ("LOCAL_UNIT", b.local),
                        ("PACKAGE_UNITS", (b.pkg,)), ("ROOT_NODE", b.root), ("HOME", b.home),
                        ("_sudo_cmd", lambda c: c)):
        monkeypatch.setattr(setup, name, value)

    def write(path, content):
        b.ran.append(["WRITE", path])
        if b.fail == "WRITE":
            return False, "read-only file system"
        Path(path).write_text(content)
        return True, "wrote"

    def run(argv, **k):
        assert k.get("timeout"), argv
        b.ran.append(list(argv))
        rc = 0
        if b.fail and b.fail in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="refused")
        if argv[0] == "test" and "-nt" in argv:
            rc = 0 if Path(argv[1]).stat().st_mtime > Path(argv[3]).stat().st_mtime else 1
        elif argv[0] == "test":
            rc = 0 if Path(argv[-1]).exists() else 1
        elif argv[0] == "rm":
            Path(argv[-1]).unlink(missing_ok=True)
        elif argv[0] == "getent":
            rc = 0 if argv[-1] in b.groups else 2
        elif "is-enabled" in argv:
            rc = 0 if b.enabled else 1
        return SimpleNamespace(returncode=rc, stdout="41" if "MainPID" in argv else "", stderr="")

    def known(name):
        if name == "meshtasticd" and not b.user:
            raise KeyError(name)
        return SimpleNamespace(pw_name=name, pw_dir=str(tmp_path))
    monkeypatch.setattr(setup, "_sudo_write", write)
    monkeypatch.setattr(setup.subprocess, "run", run)
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    monkeypatch.setattr(setup.pwd, "getpwnam", known)
    monkeypatch.setattr(setup.shutil, "which", lambda n: "/usr/local/bin/meshtasticd")
    return b


def _changes(box):
    """What it did, the questions left out."""
    asks = ("test", "true", "getent")
    return [c for c in box.ran if c[0] not in asks and "is-enabled" not in c]


def test_a_new_box_with_the_package_gets_no_unit_from_us(box):
    ok, msg = setup.settle_unit()
    assert ok and msg == "using the package's own service" and not box.local.exists()
    assert _changes(box) == [CHOWN + [str(box.etc)], ["systemctl", "daemon-reload"]]


def test_a_root_radio_is_left_alone(box):
    """A re-run of the installer on a box with its node under /root."""
    box.local.write_text(ROOT_UNIT)
    box.root.write_text("node")
    ok, msg = setup.settle_unit()
    assert ok and "kept" in msg
    assert box.local.read_text() == ROOT_UNIT and box.ran == [RELOAD]


def test_a_self_built_binary_gets_a_unit_for_the_radios_own_user(box):
    box.pkg.unlink()
    ok, msg = setup.settle_unit()
    text = box.local.read_text()
    assert ok and "runs as the meshtasticd user" in msg
    assert "\nUser=meshtasticd\nGroup=meshtasticd\n" in text and "root" not in text
    assert "ExecStart=/usr/local/bin/meshtasticd -c" in text and "@" not in text
    did = _changes(box)
    # the user can read its settings before the service can start
    assert did.index(CHOWN + [str(box.etc)]) < did.index(["systemctl", "daemon-reload"])
    assert did.index(["WRITE", str(box.local)]) < did.index(["systemctl", "daemon-reload"])
    assert not any(c[0] == "useradd" for c in did)


def test_the_user_is_made_when_the_package_did_not(box):
    box.pkg.unlink()
    box.user = False
    assert setup.settle_unit()[0]
    did = _changes(box)
    assert did[0][:2] == ["useradd", "--system"] and did[0][-1] == "meshtasticd"
    assert did[1] == ["usermod", "-a", "-G", "spi,dialout", "meshtasticd"]
    assert did[2][0] == "install" and did[2][-1] == str(box.home)
    box.groups = ()
    box.ran.clear()
    assert setup.ensure_user()[0] and not any(c[0] == "usermod" for c in box.ran)


@pytest.mark.parametrize("step", ["useradd", "usermod", "install", "chown", "WRITE",
                                  "daemon-reload"])
def test_a_step_that_fails_is_said_and_never_falls_back_to_root(box, step):
    box.pkg.unlink()
    box.user, box.fail = False, step
    ok, msg = setup.settle_unit()
    assert not ok and ("refused" in msg or "read-only" in msg)
    assert not box.local.exists() or "root" not in box.local.read_text()


@pytest.mark.parametrize("package", [True, False])
def test_a_placeholder_over_a_root_node_keeps_the_node(box, package):
    """The placeholder replaced a root unit once; the node is still in /root."""
    if not package:
        box.pkg.unlink()
    box.local.write_text(PLACEHOLDER)
    box.root.write_text("node")
    ok, msg = setup.settle_unit()
    text = box.local.read_text()
    assert ok and "same node" in msg and "Radio Off Root" in msg
    assert "\nUser=root\n" in text and "User=meshtasticd" not in text and "Group=" not in text
    did = _changes(box)
    assert ["systemctl", "stop", "meshtasticd"] in did and not any(c[0] == "chown" for c in did)


def _own_node(box, age):
    own = box.home / ".portduino" / "default" / "prefs" / "device.proto"
    own.parent.mkdir(parents=True)
    own.write_text("node")
    box.root.write_text("node")
    now = own.stat().st_mtime
    os.utime(own, (now, now))
    os.utime(box.root, (now - age, now - age))


@pytest.mark.parametrize("age, root", [(3600, False), (-3600, True)])
def test_with_a_node_in_both_homes_the_last_one_written_is_ours(box, age, root):
    """The package's migration copies and leaves root's behind: that one is old."""
    box.local.write_text(PLACEHOLDER)
    _own_node(box, age)
    assert setup.settle_unit()[0]
    assert box.local.exists() is root


def test_the_packages_service_is_never_flipped_once_it_has_a_node(box):
    _own_node(box, -3600)               # root's is newer: somebody ran it by hand
    ok, msg = setup.settle_unit()
    assert ok and not box.local.exists()
    assert "Another node's data" in msg and str(box.root.parents[1]) in msg


def test_a_dropin_beside_our_own_unit_is_not_talked_over(box):
    box.pkg.unlink()
    folder = box.local.with_name(box.local.name + ".d")
    folder.mkdir()
    (folder / "x.conf").write_text("[Service]\nUser=root\n")
    ok, msg = setup.settle_unit()
    assert ok and "own drop-in" in msg and "as the meshtasticd user" not in msg


def test_a_package_that_would_start_a_new_node_does_not(box):
    box.root.write_text("node")
    ok, msg = setup.settle_unit()
    assert ok and "same node" in msg and "\nUser=root\n" in box.local.read_text()


@pytest.mark.parametrize("local", [True, False])
def test_a_dropin_that_picks_a_user_is_a_choice(box, local):
    if local:
        box.local.write_text(PLACEHOLDER)
    folder = box.local.with_name(box.local.name + ".d")
    folder.mkdir()
    (folder / "x.conf").write_text("[Service]\nUser=bob\n")
    ok, msg = setup.settle_unit()
    assert ok and "kept" in msg and box.ran == [RELOAD]
    (folder / "x.conf").write_text("[Service]\nExecStartPre=/bin/true\n")
    assert setup.settle_unit()[0] and not box.local.exists()


@pytest.mark.parametrize("package, node, steps", [
    (False, False, ("install", "chown", "stop", "WRITE", "daemon-reload")),
    (True, True, ("stop", "WRITE", "daemon-reload")),
    (True, False, ("chown", "stop", "rm", "daemon-reload"))])
def test_a_repair_that_failed_half_way_is_finished_by_the_next_try(box, package, node, steps):
    for step in steps:
        box.local.write_text(PLACEHOLDER)
        if not package:
            box.pkg.unlink(missing_ok=True)
        if node:
            box.root.write_text("node")
        box.ran.clear()
        box.fail = step
        assert not setup.settle_unit()[0], step
        box.fail = None
        assert setup.settle_unit()[0], step
        did = _changes(box)
        assert did[-1] == RELOAD or did[-1][1] == "reenable", (step, did)
        assert not box.local.exists() or not setup.is_placeholder(box.local.read_text())
        # stopped before the new file could be taken for a finished one
        if ["WRITE", str(box.local)] in did:
            assert did.index(["systemctl", "stop", "meshtasticd"]) < did.index(["WRITE", str(box.local)])


def test_the_repair_does_not_switch_on_start_at_boot(box):
    box.local.write_text(PLACEHOLDER)
    box.enabled = False
    assert setup.settle_unit()[0] and not any("reenable" in c for c in box.ran)


@pytest.mark.parametrize("text, expected", [
    ("ExecStart=/bin/echo x", True), ("[Service]\n", False),
    ("ExecStart=/bin/echo a\nExecStart=/usr/bin/meshtasticd", False)])
def test_what_counts_as_a_placeholder(text, expected):
    assert setup.is_placeholder(text) is expected


def test_an_unanswered_question_about_roots_data_changes_nothing(box):
    box.local.write_text(PLACEHOLDER)
    box.fail = "true"                   # sudo refused: `test` would say "no node"
    ok, msg = setup.settle_unit()
    assert not ok and "could not be checked" in msg
    assert box.local.read_text() == PLACEHOLDER and _changes(box) == []


def test_a_placeholder_gives_way_to_the_package(box):
    box.local.write_text(PLACEHOLDER)
    assert setup.settle_unit()[0] and not box.local.exists()
    assert _changes(box) == [
        CHOWN + [str(box.etc)], ["systemctl", "stop", "meshtasticd"],
        ["rm", "-f", str(box.local)], ["systemctl", "daemon-reload"],
        ["systemctl", "reenable", "meshtasticd"]]


def test_no_program_no_unit(box, monkeypatch):
    box.pkg.unlink()
    monkeypatch.setattr(setup.shutil, "which", lambda n: None)
    ok, msg = setup.settle_unit()
    assert not ok and "no meshtasticd program" in msg and not box.local.exists()


def test_finish_install_starts_only_a_settled_service(box):
    enable = MagicMock(return_value=(True, "ok"))
    done = setup.finish_install(enable)
    assert done.running is True and done.problems == []
    enable.assert_called_once_with("meshtasticd", start=True)
    enable.reset_mock()
    box.local.symlink_to("/dev/null")
    done = setup.finish_install(enable)
    assert not done.running and "masked" in done.problems[0]
    enable.assert_not_called()


def test_the_in_app_install_writes_no_unit_and_says_how_it_ended(box):
    from handler_test_utils import make_handler_context
    from handlers import service_menu
    h = service_menu.ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    for enable, title in (((True, "ok"), "Success"), ((False, "unit is masked"), "Installed")):
        with patch.object(service_menu, "enable_service", MagicMock(return_value=enable)), \
             patch.dict(sys.modules, {"core.meshtasticd_config": MagicMock()}):
            h._install_native_meshtasticd()
        said = h.ctx.dialog.msgbox.call_args.args
        assert said[0].startswith(title), said
        assert not box.local.exists()


@pytest.mark.parametrize("there", [True, False])
def test_the_second_radio_an_existing_unit_is_kept(box, tmp_path, monkeypatch, there):
    from handler_test_utils import make_handler_context
    from handlers import dual_radio_failover as dual
    alt = tmp_path / "alt.service"
    if there:
        alt.write_text(ROOT_UNIT)
    wrote = {}
    monkeypatch.setattr(dual, "ALT_UNIT", alt)
    monkeypatch.setattr(dual, "_sudo_write", lambda p, c: (wrote.setdefault(p, c), (True, "ok"))[1])
    monkeypatch.setattr(dual, "_sudo_cmd", lambda c: c)
    monkeypatch.setattr(dual, "enable_service", MagicMock(return_value=(True, "ok")))
    monkeypatch.setattr(dual, "check_service", lambda n: SimpleNamespace(available=True, message=""))
    h = dual.DualRadioFailoverHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    h._deploy_secondary()
    said = h.ctx.dialog.msgbox.call_args.args
    assert said[0] == "Deploy Complete", said
    assert (str(alt) in wrote) is not there
    assert ("Kept the existing" in said[1]) is there
    if not there:
        assert "User=meshtasticd" in wrote[str(alt)]
        assert any(c[0] == "install" for c in box.ran)      # the user was made sure of


def test_the_orchestrator_asks_the_same_place(box):
    from core import orchestrator as orch
    o = orch.ServiceOrchestrator.__new__(orch.ServiceOrchestrator)
    o.SERVICES = {"meshtasticd": orch.ServiceConfig(
        name="meshtasticd", systemd_name="meshtasticd", check_binary="meshtasticd")}

    def run(argv, **k):
        return SimpleNamespace(returncode=0, stdout='ExecStart=/bin/echo "x"', stderr="")
    for answer in (True, False):
        with patch.object(orch.subprocess, "run", run), \
             patch.object(setup, "settle_unit", return_value=(answer, "x")) as settle:
            assert o._fix_stale_placeholder("meshtasticd") is answer
        settle.assert_called_once_with()


# --- the shell installer -----------------------------------------------------

INSTALLER = (REPO / "scripts" / "install_noc.sh").read_text()


def _function(name):
    found = re.search(rf"^{name}\(\) \{{.*?(?:^\}}|\}}$)", INSTALLER, re.M | re.S)
    assert found, name
    return found.group(0)


def test_no_shipped_meshtasticd_unit_runs_as_root():
    for unit in ("meshtasticd-native", "meshtasticd-alt"):
        text = (REPO / "templates" / "systemd" / f"{unit}.service").read_text()
        assert "\nUser=meshtasticd\n" in text and "root" not in text, unit
    for path in [REPO / "scripts" / "install_noc.sh", *(REPO / "src").rglob("*.py")]:
        for unit in re.findall(r"\[Service\].*?\[Install\]", path.read_text(), re.S):
            if re.search(r"ExecStart=\S*(meshtasticd|MESHTASTICD_BIN|binary_path)", unit, re.I):
                assert "User=root" not in unit, path


def test_the_second_radio_has_its_own_data():
    text = (REPO / "templates" / "systemd" / "meshtasticd-alt.service").read_text()
    assert "StateDirectory=meshtasticd-alt\n" in text
    assert "--fsdir=/var/lib/meshtasticd-alt\n" in text


@pytest.mark.parametrize("rc", [0, 1])
def test_the_installer_says_what_the_module_said(tmp_path, rc):
    (tmp_path / "src" / "utils").mkdir(parents=True)
    (tmp_path / "src" / "utils" / "meshtasticd_setup.py").write_text(
        f"import sys\nprint('the reason')\nsys.exit({rc})\n")
    script = (f"set -e\nDRY_RUN=false\nINSTALL_DIR='{tmp_path}'\nREAL_INSTALL_DIR='{tmp_path}'\n"
              "MESHTASTICD_UNIT_OK=true\n" + _function("settle_meshtasticd_unit")
              + "\nsettle_meshtasticd_unit || true\necho \"OK=$MESHTASTICD_UNIT_OK\"\n")
    out = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, timeout=30)
    assert "the reason" in out.stdout + out.stderr
    assert f"OK={'true' if rc == 0 else 'false'}" in out.stdout, out


def test_a_placeholder_never_replaces_a_service(tmp_path):
    """Both placeholders are behind the question whether a service exists."""
    before = INSTALLER.split("<< 'SPI_NEEDS_NATIVE'")[0].splitlines()[-2]
    assert before.strip() == "if no_meshtasticd_unit; then"
    for rc in (0, 1):
        script = (f"systemctl() {{ return {rc}; }}\n" + _function("no_meshtasticd_unit")
                  + "\nno_meshtasticd_unit && echo none || echo there\n")
        out = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, timeout=30)
        assert out.stdout.strip() == ("there" if rc == 0 else "none")


@pytest.mark.skipif(os.geteuid() == 0, reason="root may")
def test_run_as_a_script_without_root_it_refuses():
    r = subprocess.run([sys.executable, "-B", str(REPO / "src" / "utils" / "meshtasticd_setup.py")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "needs root" in r.stderr
