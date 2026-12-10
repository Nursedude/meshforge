"""scripts/ensure_power_capture.sh — point a box's hand-installed power_capture
at the repo copy, so a fix reaches it on the next pull (2026-12-09).

The per-minute power record was hand-copied to ~/power_capture.sh on six boxes
and lived in no repo; its every-minute full-file rewrite (~1.6 GB/day of SD
writes per box) could only be fixed box by box. The helper never edits the
crontab and never adds the cron where none runs it (absence is a decision).

Seam: the helper run as a process with a fake crontab(1) and a scratch HOME.
Observed: its one status line, its exit code, and what the cron's path is
afterwards.
"""
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "scripts" / "ensure_power_capture.sh"
REPO_SCRIPT = REPO / "scripts" / "power_capture.sh"
HAND = "#!/bin/bash\n# hand copy\necho old\n"


def _box(tmp_path, crontab=None, list_fail=False):
    home = tmp_path / "home"
    home.mkdir()
    store = tmp_path / "crontab.store"
    if crontab is not None:
        store.write_text(crontab)
    stub = tmp_path / "crontab"
    stub.write_text(
        "#!/bin/sh\n"
        f'[ "{int(list_fail)}" = 1 ] && {{ echo "crontab: permission denied" >&2; exit 1; }}\n'
        f'[ "$1" = "-l" ] || {{ echo "this helper must never install a crontab" >&2; exit 9; }}\n'
        f'[ -f "{store}" ] || {{ echo "no crontab for tester" >&2; exit 1; }}\n'
        f'cat "{store}"\n'
    )
    stub.chmod(0o755)
    return home, stub, store


def _run(home, stub, *args):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CRONTAB_BIN": str(stub), "LC_ALL": "C"}
    return subprocess.run(["bash", str(HELPER), *args], env=env, capture_output=True,
                          text=True, timeout=30)


def test_a_hand_copy_the_cron_runs_is_replaced_by_a_link_to_the_repo_script(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"* * * * * {home}/power_capture.sh >/dev/null 2>&1\n")
    hand = home / "power_capture.sh"
    hand.write_text(HAND)

    r = _run(home, stub, "--apply")

    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.startswith("linked"), r.stdout
    assert hand.is_symlink() and hand.resolve() == REPO_SCRIPT.resolve()
    backups = list((home / ".local/state/meshforge").glob("power_capture.sh.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == HAND


def test_no_cron_line_means_absent_and_nothing_is_created(tmp_path):
    home, stub, store = _box(tmp_path, crontab="*/5 * * * * /usr/bin/true\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("absent"), r.stdout
    assert not (home / "power_capture.sh").exists()


def test_no_crontab_at_all_is_absent(tmp_path):
    home, stub, _ = _box(tmp_path)
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("absent"), r.stdout


def test_a_commented_out_line_is_absent_and_the_file_is_kept(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"# * * * * * {home}/power_capture.sh\n")
    hand = home / "power_capture.sh"
    hand.write_text(HAND)
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("absent"), r.stdout
    assert not hand.is_symlink() and hand.read_text() == HAND


def test_dry_run_reports_would_link_and_touches_nothing(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"* * * * * {home}/power_capture.sh >/dev/null 2>&1\n")
    hand = home / "power_capture.sh"
    hand.write_text(HAND)
    r = _run(home, stub)
    assert r.returncode == 0 and r.stdout.startswith("would_link"), r.stdout
    assert not hand.is_symlink() and hand.read_text() == HAND
    assert not (home / ".local").exists()


def test_second_apply_is_present_and_makes_no_second_backup(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"* * * * * {home}/power_capture.sh\n")
    (home / "power_capture.sh").write_text(HAND)
    assert _run(home, stub, "--apply").stdout.startswith("linked")
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("present"), r.stdout
    assert len(list((home / ".local/state/meshforge").glob("power_capture.sh.bak-*"))) == 1


def test_tilde_and_HOME_forms_resolve_to_the_same_hand_copy(tmp_path):
    for i, form in enumerate(("~/power_capture.sh", "$HOME/power_capture.sh",
                              "${HOME}/power_capture.sh")):
        sub = tmp_path / f"form{i}"
        sub.mkdir()
        home, stub, store = _box(sub)
        store.write_text(f"* * * * * {form} >/dev/null 2>&1\n")
        (home / "power_capture.sh").write_text(HAND)
        r = _run(home, stub, "--apply")
        assert r.stdout.startswith("linked"), (form, r.stdout)
        assert (home / "power_capture.sh").resolve() == REPO_SCRIPT.resolve()


def test_an_unreadable_crontab_is_an_error_and_nothing_is_touched(tmp_path):
    home, stub, _ = _box(tmp_path, list_fail=True)
    hand = home / "power_capture.sh"
    hand.write_text(HAND)
    r = _run(home, stub, "--apply")
    assert r.returncode == 1 and r.stdout.startswith("error"), r.stdout
    assert not hand.is_symlink()


def test_a_missing_path_is_an_error_not_a_new_link(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"* * * * * {home}/power_capture.sh\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 1 and r.stdout.startswith("error"), r.stdout
    assert not (home / "power_capture.sh").exists()


def test_two_different_paths_is_an_error_and_nothing_is_touched(tmp_path):
    home, stub, store = _box(tmp_path)
    (home / "power_capture.sh").write_text(HAND)
    store.write_text(f"* * * * * {home}/power_capture.sh\n*/2 * * * * /opt/x/power_capture.sh\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 1 and r.stdout.startswith("error"), r.stdout
    assert "more than one" in r.stdout, "the refusal must say WHY (two runs of the record)"
    assert not (home / "power_capture.sh").is_symlink()


def test_a_cron_already_running_the_repo_script_is_present(tmp_path):
    home, stub, store = _box(tmp_path)
    store.write_text(f"* * * * * {REPO_SCRIPT} >/dev/null 2>&1\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("present"), r.stdout


def test_a_link_to_some_other_script_is_an_error_and_is_left_pointing_there(tmp_path):
    home, stub, store = _box(tmp_path)
    other = tmp_path / "elsewhere_power_capture.sh"
    other.write_text(HAND)
    (home / "power_capture.sh").symlink_to(other)
    store.write_text(f"* * * * * {home}/power_capture.sh\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 1 and r.stdout.startswith("error"), r.stdout
    assert os.readlink(home / "power_capture.sh") == str(other)
    assert other.read_text() == HAND


def test_a_differently_named_script_is_not_the_record_and_is_never_replaced(tmp_path):
    # Fable r1 (2026-12-09): `my_power_capture.sh` matched and was LINKED.
    for i, name in enumerate(("my_power_capture.sh", "old_power_capture.sh", "x-power_capture.sh")):
        sub = tmp_path / f"n{i}"
        sub.mkdir()
        home, stub, store = _box(sub)
        other = home / name
        other.write_text(HAND)
        store.write_text(f"* * * * * {other} >/dev/null 2>&1\n")
        r = _run(home, stub, "--apply")
        assert r.returncode == 0 and r.stdout.startswith("absent"), (name, r.stdout)
        assert not other.is_symlink() and other.read_text() == HAND


def test_a_path_only_in_a_trailing_comment_is_not_a_run(tmp_path):
    home, stub, store = _box(tmp_path)
    hand = home / "power_capture.sh"
    hand.write_text(HAND)
    store.write_text(f"* * * * * /usr/bin/true # was: {hand}\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("absent"), r.stdout
    assert not hand.is_symlink()


def test_a_relative_path_is_refused_and_nothing_is_touched(tmp_path):
    home, stub, store = _box(tmp_path)
    hand = home / "power_capture.sh"
    hand.write_text(HAND)
    store.write_text("* * * * * cd ~ && ./power_capture.sh\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 1 and "relative" in r.stdout, r.stdout
    assert not hand.is_symlink()


def test_the_power_capture_log_name_alone_is_not_a_run(tmp_path):
    # `power_capture.sh.log` / `my_power_capture.sh` mention the name but do not run it.
    home, stub, store = _box(tmp_path)
    store.write_text("* * * * * tail -1 /var/log/power_capture.sh.log >/dev/null\n")
    r = _run(home, stub, "--apply")
    assert r.returncode == 0 and r.stdout.startswith("absent"), r.stdout
