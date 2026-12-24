"""tests/basetemp_clean.py: a passed run leaves no --basetemp behind in RAM."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import basetemp_clean

ROOT = Path(__file__).resolve().parent.parent


def _config(made, given=True, **extra):
    return SimpleNamespace(option=SimpleNamespace(basetemp=str(made) if given else None),
                           _tmp_path_factory=SimpleNamespace(_basetemp=made), **extra)


@pytest.fixture
def made(tmp_path):
    d = tmp_path / "bt"
    (d / "a" / "b").mkdir(parents=True)
    (d / "a" / "b" / "f").write_text("x")
    return d


def _ram(_path):
    return "tmpfs"


def test_a_passed_run_in_ram_is_removed_even_with_a_mode_zero_dir(made):
    (made / "a" / "b").chmod(0)
    assert basetemp_clean.clean(_config(made), 0, _ram) == str(made)
    assert not made.exists()


@pytest.mark.parametrize("rc", [1, 2, 3, 5])
def test_anything_but_a_pass_keeps_its_files(made, rc):
    assert basetemp_clean.clean(_config(made), rc, _ram) is None
    assert (made / "a" / "b" / "f").exists()


@pytest.mark.parametrize("kind", ["ext4", None])
def test_on_disk_or_unknown_is_left_alone(made, kind):
    assert basetemp_clean.clean(_config(made), 0, lambda p: kind) is None
    assert made.exists()


def test_a_folder_pytest_did_not_make_is_never_touched(made):
    cfg = _config(made)
    cfg._tmp_path_factory._basetemp = None      # no test asked for a temp dir
    assert basetemp_clean.clean(cfg, 0, _ram) is None
    assert made.exists()


def test_pytests_own_dirs_and_xdist_workers_are_left_alone(made):
    assert basetemp_clean.clean(_config(made, given=False), 0, _ram) is None
    assert basetemp_clean.clean(_config(made, workerinput={}), 0, _ram) is None
    assert made.exists()


def test_a_link_inside_is_removed_not_followed(made, tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir(mode=0o500)
    (made / "link").symlink_to(keep)
    assert basetemp_clean.clean(_config(made), 0, _ram)
    assert keep.is_dir() and keep.stat().st_mode & 0o777 == 0o500


def test_fs_type_takes_the_deepest_mount(tmp_path):
    m = tmp_path / "mountinfo"
    m.write_text("1 0 8:1 / / rw - ext4 /dev/x rw\n"
                 "2 1 0:9 / /t rw shared:3 - tmpfs tmpfs rw\n")
    assert basetemp_clean.fs_type("/t/x", str(m)) == "tmpfs"
    assert basetemp_clean.fs_type("/tx", str(m)) == "ext4"
    assert basetemp_clean.fs_type("/t", str(tmp_path / "absent")) is None


@pytest.mark.skipif(basetemp_clean.fs_type("/dev/shm") != "tmpfs",
                    reason="/dev/shm is not a tmpfs here")
def test_a_real_run_through_this_repos_conftest(tmp_path):
    """The wiring: a real pytest, a real tmpfs, this repo's own conftest."""
    import tempfile
    with tempfile.TemporaryDirectory(dir="/dev/shm") as shm:
        bt = Path(shm) / "bt"
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "--basetemp", str(bt),
             "tests/test_basetemp_clean.py::test_fs_type_takes_the_deepest_mount"],
            cwd=ROOT, capture_output=True, text=True, timeout=25)
        assert r.returncode == 0, r.stdout + r.stderr
        assert not bt.exists()
