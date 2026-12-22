"""SSH journal pull — the manager-side installer's pure parts + the TUI view.

journal_pull_key_install.py: the pull ssh config pins everything that keeps a
pull key a pull key (its own identity only, no agent, no forwarding, a host
key copied from the manager — never learned on first use); the grant goes
through the ONE writer as kind journal. journal_pull_view.py: the TUI shows
exactly what `journal_pull.py status` printed, or UNKNOWN — never a blank.
No ssh, no box touched.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from utils import journal_pull_view as view

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "journal_pull_key_install", REPO / "scripts" / "journal_pull_key_install.py")
ki = importlib.util.module_from_spec(_spec)
sys.modules["journal_pull_key_install"] = ki
_spec.loader.exec_module(ki)
_REAL_RUN = ki.run

G = "hostname 10.0.0.7\nport 22\nuser wh6gxz\nhostkeyalias meshforge-lab\nforwardagent no\n"
KH = "|1|abc=|def= ssh-ed25519 AAAAC3Nza\n"


@pytest.fixture(autouse=True)
def no_real_ssh_state(monkeypatch):
    """Fable r4: three tests ran the REAL `ssh -G` / `ssh-keygen -F` against
    the developer's ~/.ssh — green here, red in CI. Every local command the
    installer runs is faked; a test that needs other answers overrides it."""
    def fake_run(argv, **kw):
        if argv[:2] == ["ssh", "-G"]:
            return SimpleNamespace(returncode=0, stdout=G, stderr="")
        if argv[:2] == ["ssh-keygen", "-F"]:
            return SimpleNamespace(returncode=0, stdout=KH, stderr="")
        raise AssertionError(f"unexpected local command {argv}")
    monkeypatch.setattr(ki, "run", fake_run)


def test_ssh_g_parsed_and_refuses_options_in_values():
    assert ki.parse_ssh_g(G) == {"hostname": "10.0.0.7", "port": "22", "user": "wh6gxz",
                                 "hostkeyalias": "meshforge-lab"}
    for bad in (G.replace("10.0.0.7", "-oProxyCommand=x"),
                G.replace("10.0.0.7", "a b"),
                G.replace("port 22", "port x"),
                G.replace("user wh6gxz", "user -x"),
                "port 22\nuser u\n"):
        with pytest.raises(ValueError):
            ki.parse_ssh_g(bad)


def test_host_conf_pins_the_key_and_the_host_key():
    conf = ki.render_host_conf("meshforge-lab", ki.parse_ssh_g(G))
    for pin in ("Host jp-meshforge-lab", "HostName 10.0.0.7", "HostKeyAlias meshforge-lab",
                f"IdentityFile {ki.KEY}", "IdentitiesOnly yes", "IdentityAgent none",
                "ForwardAgent no", "ClearAllForwardings yes", "StrictHostKeyChecking yes",
                "GlobalKnownHostsFile /dev/null", "UpdateHostKeys no",
                f"UserKnownHostsFile {ki.CFG_DIR}/hosts/meshforge-lab.known_hosts",
                "ControlPath none", "RequestTTY no"):
        assert f"\n  {pin}\n" in conf or conf.startswith(pin) or f"\n{pin}\n" in conf, pin


def test_known_host_lines_only_plain_entries():
    good = "|1|abc=|def= ssh-ed25519 AAAAC3Nza\n# Host x found: line 3\n"
    assert ki.known_host_lines(good) == ["|1|abc=|def= ssh-ed25519 AAAAC3Nza"]
    for bad in ("", "# only a comment\n", "@cert-authority * ssh-ed25519 AAAA\n",
                "host ssh-ed25519 AAAA extra-field\n"):
        with pytest.raises(ValueError):
            ki.known_host_lines(bad)


def test_grant_goes_through_the_one_writer_as_kind_journal():
    cmd = ki.grant_add_cmd("ssh-ed25519 AAAA journal:pro", "pro", "abcdefgh")
    assert cmd.startswith("python3 /opt/meshforge/scripts/box_truth_grant.py add --kind journal ")
    assert "'ssh-ed25519 AAAA journal:pro'" in cmd


@pytest.mark.parametrize("argv", [["--box", "status"], ["--box=-oProxyCommand=x"],
                                  ["--box", "lab", "--center", "a b"]])
def test_aliases_validated(argv, capsys):
    assert ki.main(argv) == 2


def test_dry_run_touches_nothing(capsys, monkeypatch):
    monkeypatch.setattr(ki, "run", lambda *a, **k: pytest.fail("dry run ran a command"))
    assert ki.main(["--box", "meshforge-lab"]) == 0
    assert "DRY RUN" in capsys.readouterr().out


# ── view ─────────────────────────────────────────────────────────────────

def test_view_not_set_up(tmp_path):
    assert view.status_text(str(tmp_path)) == view.NOT_SET_UP


def _center(tmp_path, alias="meshforge-pro"):
    f = Path(view.center_file(str(tmp_path)))
    f.parent.mkdir(parents=True)
    f.write_text(alias + "\n")


def test_view_asks_the_recorded_center_and_shows_its_text(tmp_path):
    _center(tmp_path)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout=b"lab: active \xe2\x80\xa6\x1b[31m", stderr=b"")
    text = view.status_text(str(tmp_path), run=run)
    assert seen["cmd"][-2:] == ["meshforge-pro", view.REMOTE_STATUS]
    assert "BatchMode=yes" in seen["cmd"]
    assert text.startswith("Journal history on center meshforge-pro:")
    assert "<U+001B>" in text and "\x1b" not in text


@pytest.mark.parametrize("result,want", [
    (SimpleNamespace(returncode=255, stdout=b"", stderr=b"ssh: no route"), "status exit 255"),
    (SimpleNamespace(returncode=0, stdout=b"", stderr=b""), "no output"),
    (subprocess.TimeoutExpired("ssh", 30), "did not answer"),
    (OSError("no ssh"), "could not ask"),
])
def test_view_unknown_never_blank(tmp_path, result, want):
    _center(tmp_path)

    def run(cmd, **kw):
        if isinstance(result, BaseException):
            raise result
        return result
    text = view.status_text(str(tmp_path), run=run)
    assert text.startswith("UNKNOWN") and want in text


def test_view_refuses_a_center_record_that_is_not_an_alias(tmp_path):
    _center(tmp_path, "-oProxyCommand=sh")
    assert view.status_text(str(tmp_path)).startswith("UNKNOWN")


def test_view_local_when_this_box_holds_pulls(tmp_path):
    (tmp_path / ".local/share/meshforge/journal_pull").mkdir(parents=True)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout=b"no box is pulled to this host yet", stderr=b"")
    assert "this box" in view.status_text(str(tmp_path), run=run)
    assert seen["cmd"][-1] == "status" and "-I" in seen["cmd"]


# ── the TUI surface: Logs ▸ Journal History ──────────────────────────────

def test_logs_menu_routes_journal_history_to_the_view(monkeypatch):
    from unittest.mock import MagicMock
    src = REPO / "src" / "launcher_tui"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from handlers.logs import LogsHandler
    h = LogsHandler()
    h.ctx = MagicMock()
    h.ctx.dialog.menu.side_effect = ["history", "back"]
    h.ctx.safe_call.side_effect = lambda title, fn, *a, **k: fn(*a, **k)
    monkeypatch.setattr(view, "status_text", lambda: "Journal history on center x:\n\nlab: active")
    h.execute("logs")
    h.ctx.notify_unwired.assert_not_called()
    h.ctx.dialog.textbox.assert_called_once_with(
        "Journal History", "Journal history on center x:\n\nlab: active")


@pytest.mark.parametrize("euid,sudo_user,want", [
    (1000, None, None),                                  # the operator: as is
    (0, "opuser", ["sudo", "-n", "-u", "opuser", "-H", "env", "XDG_RUNTIME_DIR=/run/user/4242"]),
])
def test_view_runs_as_the_operator(tmp_path, euid, sudo_user, want, monkeypatch):
    monkeypatch.setattr(view.pwd, "getpwnam", lambda n: SimpleNamespace(pw_uid=4242))
    _center(tmp_path)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout=b"lab: active", stderr=b"")
    view.status_text(str(tmp_path), run=run, euid=euid, sudo_user=sudo_user)
    if want is None:
        assert seen["cmd"][0] == "ssh"
    else:
        assert seen["cmd"][:7] == want and seen["cmd"][7] == "ssh"


@pytest.mark.parametrize("sudo_user", ["", "root"])
def test_view_refuses_plain_root(tmp_path, sudo_user):
    _center(tmp_path)
    text = view.status_text(str(tmp_path), run=lambda *a, **k: pytest.fail("ran as root"),
                            euid=0, sudo_user=sudo_user)
    assert text.startswith("UNKNOWN") and "plain root" in text


def test_installer_refuses_a_center_without_journal_remote(monkeypatch, capsys):
    """Round 1: --apply --start reported success on a center with no
    systemd-journal-remote; the unit then crash-looped forever."""
    calls = []
    answers = iter([
        SimpleNamespace(returncode=0, stdout="ssh-ed25519 AAAA journal:meshforge-pro\nmeshforge-pro\n", stderr=""),
        SimpleNamespace(returncode=0, stdout="ok\n", stderr=""),   # puller + template present
        SimpleNamespace(returncode=1, stdout="", stderr=""),       # test -x journal-remote
    ])

    def fake(host, remote, **kw):
        calls.append((host, remote))
        return next(answers)
    monkeypatch.setattr(ki, "admin_ssh", fake)
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert ki.JOURNAL_REMOTE in calls[-1][1]
    assert "systemd-journal-remote" in capsys.readouterr().err
    assert all(h == "meshforge-pro" for h, _ in calls), "nothing may touch the box first"


def test_view_refuses_an_unknown_sudo_user(tmp_path, monkeypatch):
    _center(tmp_path)

    def nouser(n):
        raise KeyError(n)
    monkeypatch.setattr(view.pwd, "getpwnam", nouser)
    text = view.status_text(str(tmp_path), run=lambda *a, **k: pytest.fail("ran"),
                            euid=0, sudo_user="ghost")
    assert text.startswith("UNKNOWN") and "ghost" in text


@pytest.mark.parametrize("g", [G + "proxyjump hop\n", G + "proxycommand nc %h %p\n"])
def test_a_proxied_box_is_refused_not_silently_unproxied(g):
    with pytest.raises(ValueError, match="proxy"):
        ki.parse_ssh_g(g)


def test_proxyjump_none_is_fine():
    assert ki.parse_ssh_g(G + "proxyjump none\n")["hostname"] == "10.0.0.7"


def _script(monkeypatch, answers):
    """Fake admin ssh: each call pops the first (host, needle, stdout, rc)
    whose host+needle match; records every call."""
    calls = []

    def fake(host, remote, **kw):
        calls.append((host, remote))
        for i, (h, needle, out, rc) in enumerate(answers):
            if h == host and needle in remote:
                answers.pop(i)
                return SimpleNamespace(returncode=rc, stdout=out, stderr="")
        raise AssertionError(f"unexpected call {host}: {remote}")
    monkeypatch.setattr(ki, "admin_ssh", fake)
    return calls


PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB journal:meshforge-pro"


def test_installer_refuses_a_center_without_linger(monkeypatch, capsys):
    calls = _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "no\n", 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert "linger is no" in capsys.readouterr().err
    assert all(h == "meshforge-pro" for h, _ in calls)


def test_installer_refuses_a_box_user_that_cannot_read_the_system_journal(monkeypatch, capsys):
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "yes\n", 0),
        ("meshforge-lab", "test -f", "ok\n", 0),
        ("meshforge-lab", "id -u", "1000\nwh6gxz sudo users\n", 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert "neither adm nor systemd-journal" in capsys.readouterr().err


def test_revoke_is_idempotent_and_read_back(monkeypatch, capsys):
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "disable --now", "", 0),
        ("meshforge-pro", "is-active", "inactive\ndisabled\n", 0),
        ("meshforge-pro", "rm -f", "ok\n", 0),
        ("meshforge-lab", "box_truth_grant.py list", "no NOC read grants on this box\n", 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--revoke", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "already revoked" in out and "disabled + inactive (read back)" in out


def test_revoke_refuses_when_the_unit_is_still_running(monkeypatch, capsys):
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "disable --now", "", 1),
        ("meshforge-pro", "is-active", "deactivating\nenabled\n", 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--revoke", "--apply"]) == 1
    assert "still running" in capsys.readouterr().err


def test_installer_writes_NOTHING_anywhere_before_local_checks_pass(monkeypatch, capsys):
    """Fable r3: a box behind ProxyJump / with no known host key was refused
    only AFTER its grant was written."""
    calls = []
    monkeypatch.setattr(ki, "admin_ssh", lambda h, r, **k: calls.append((h, r)) or
                        pytest.fail("touched a remote before the local checks"))
    monkeypatch.setattr(ki, "run", lambda argv, **k: SimpleNamespace(
        returncode=0, stdout=G + "proxyjump hop\n", stderr=""))
    # the center's key read happens first — let it through, then nothing else
    seq = iter([SimpleNamespace(returncode=0, stdout=PUB + "\nmeshforge-pro\n", stderr="")])
    monkeypatch.setattr(ki, "admin_ssh", lambda h, r, **k: (calls.append((h, r)), next(seq))[1])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert "proxy" in capsys.readouterr().err
    assert [h for h, _ in calls] == ["meshforge-pro"] and "cat" in calls[0][1]


def test_a_timeout_is_a_result_not_a_traceback(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("ssh", 60)
    monkeypatch.setattr(ki.subprocess, "run", boom)
    monkeypatch.setattr(ki, "run", _REAL_RUN)
    r = ki.admin_ssh("meshforge-pro", "true")
    assert r.returncode == 124 and "timed out" in r.stderr


def test_revoke_refuses_while_an_old_key_grant_for_the_center_remains(monkeypatch, capsys):
    old_fp = "SHA256:" + "Z" * 43
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "disable --now", "", 0),
        ("meshforge-pro", "is-active", "inactive\ndisabled\n", 0),
        ("meshforge-pro", "rm -f", "ok\n", 0),
        ("meshforge-lab", "box_truth_grant.py list",
         f"{old_fp}  journal journal:meshforge-pro  reads audited in x  [authorized_keys:3]\n", 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--revoke", "--apply"]) == 1
    assert old_fp in capsys.readouterr().err


def test_revoke_with_the_center_down_points_at_the_by_hand_path(monkeypatch, capsys):
    _script(monkeypatch, [("meshforge-pro", "cat ~/.ssh", "", 255)])
    assert ki.main(["--box", "meshforge-lab", "--revoke", "--apply"]) == 1
    assert "revoke --fp" in capsys.readouterr().err


def test_installer_box_checks_come_BEFORE_the_center_key_is_made(monkeypatch, capsys):
    """Fable r4: a refused box left a freshly generated center key behind."""
    calls = _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", "meshforge-pro\n", 0),     # no key yet
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "yes\n", 0),
        ("meshforge-lab", "test -f", "\n", 1),                    # no wrapper on the box
    ])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert not any("ssh-keygen" in r for _, r in calls)


def test_an_existing_grant_prints_no_touch_line(monkeypatch, capsys):
    from utils import box_truth as bt
    fp = bt.parse_noc_pubkey(PUB, kind=bt.KIND_JOURNAL).fingerprint
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "yes\n", 0),
        ("meshforge-lab", "test -f", "ok\n", 0),
        ("meshforge-lab", "id -u", "1000\nwh6gxz adm\n", 0),
        ("meshforge-lab", "journalctl --header", "CFG Storage=volatile\n"
         "File path: /run/log/journal/m/system.journal\nState: ONLINE\n", 0),
        ("meshforge-lab", "box_truth_grant.py list",
         f"{fp}  journal journal:meshforge-pro  reads audited in x  [authorized_keys:1]\n", 0),
        ("meshforge-pro", "mkdir -p", "", 1),        # first put fails → stop here
    ])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    out, err = capsys.readouterr()
    assert "already present (read back) — nothing written" in out and "TOUCH" not in out
    assert "IS installed" in err


# ── step 5: the resume check exercises the relay's OWN request ────────────

C1 = ("s=" + "a" * 32 + ";i=1;b=" + "b" * 32 + ";m=1;t=1;x=1")
C2 = C1.replace("i=1;", "i=2;")


@pytest.mark.parametrize("exclusive,want", [(True, (1, None)),
                                            (False, (None, "not exclusive"))])
def test_resume_check_runs_the_after_cursor_request(tmp_path, exclusive, want):
    """A fake box: '' → two entries; --after-cursor=C1 → the entries after
    C1 (or, when not exclusive, C1 again too). The shell snippet is the one
    the installer sends; its C never leaves double quotes."""
    jp = tmp_path / "jp"
    after = (f"__CURSOR={C1}\\n\\n" if not exclusive else "") + f"__CURSOR={C2}\\n\\n"
    jp.write_text("#!/bin/bash\n"
                  f'echo "$@" >> {tmp_path}/asked\n'
                  'if [ -z "${1-}" ]; then printf "__CURSOR=%s\\n\\n__CURSOR=%s\\n\\n" '
                  f'"{C1}" "{C2}"; '
                  f'elif [ "$1" = "--after-cursor={C1}" ]; then printf "{after}"; fi\n')
    jp.chmod(0o755)
    p = subprocess.run(["bash", "-c", ki.resume_check_cmd(str(jp))], capture_output=True,
                       text=True, timeout=30)
    n, why = ki.resume_check_verdict(p.stdout)
    assert n == want[0] and (why is None if want[1] is None else want[1] in why)
    assert (tmp_path / "asked").read_text().splitlines() == ["", f"--after-cursor={C1}"]


@pytest.mark.parametrize("out,want", [
    ("none\n", "streamed no export entry"),
    ("ok 0 0\n", "streamed nothing"),
    ("", "unreadable"),
    ("ok x 0\n", "unreadable"),
])
def test_resume_check_verdict_names_every_failure(out, want):
    n, why = ki.resume_check_verdict(out)
    assert n is None and want in why


# ── RAM-journal boxes only (Fable r8; operator 12-09 scope) ───────────────

DISK_HDR = ("CFG Storage=persistent\nCFG Storage=persistent\n"
            "File path: /var/log/journal/c8/system@x.journal\nState: ARCHIVED\n"
            "File path: /var/log/journal/c8/system.journal\nState: ONLINE\n"
            "File path: /var/log/journal/c8/user-1000.journal\nState: ONLINE\n")
RAM_FILES = ("File path: /var/log/journal/c8/system@old.journal\nState: ARCHIVED\n"
             "File path: /run/log/journal/c8/system.journal\nState: ONLINE\n")
RAM_HDR = "CFG Storage=persistent\nCFG Storage=volatile\n" + RAM_FILES       # last wins
STALE = "File path: /var/log/journal/c8/system.journal\nState: ONLINE\n"


@pytest.mark.parametrize("out,ok,want", [
    (RAM_HDR, True, None),                     # old disk archives are history, not live
    (RAM_HDR + STALE, True, None),             # r9 #4: a power-cut leftover is not where journald writes
    (DISK_HDR, False, "Storage=persistent"),   # the measured shape, 12-09
    ("CFG Storage=volatile\nCFG Storage=persistent\n" + RAM_FILES, False, "ON DISK"),  # last wins
    (RAM_FILES, False, "not set"),             # r9 #5: auto before its flush looks like RAM
    ("CFG Storage=auto\n" + RAM_FILES, False, "Storage=auto"),
    ("CFG Storage=volatile\n" + STALE, False, "restart systemd-journald"),
    ("CFG Storage=volatile\n", False, "UNKNOWN"),
    ("", False, "ON DISK"),
    ("CFG Storage=volatile  # comment\n" + RAM_FILES, False, "ON DISK"),   # journald ignores it
])
def test_journal_storage_verdict(out, ok, want):
    live, why = ki.journal_storage_verdict(out)
    assert (live is not None) == ok and (want is None or want in why)


def test_installer_refuses_a_disk_journal_box_before_any_key(monkeypatch, capsys):
    calls = _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", "meshforge-pro\n", 0),
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "yes\n", 0),
        ("meshforge-lab", "test -f", "ok\n", 0),
        ("meshforge-lab", "id -u", "1000\nwh6gxz adm\n", 0),
        ("meshforge-lab", "journalctl --header", DISK_HDR, 0),
    ])
    assert ki.main(["--box", "meshforge-lab", "--apply"]) == 1
    assert "ON DISK" in capsys.readouterr().err
    assert not any("ssh-keygen" in r for _, r in calls)
    assert any("systemd-analyze cat-config" in r for _, r in calls)


@pytest.mark.parametrize("rc,out,want", [(0, "added: x", (True, "added: x")),
                                         (1, "error: crontab unreadable", (False, "error: crontab unreadable")),
                                         (124, "", (False, "no output"))])
def test_starting_a_pull_schedules_its_check(monkeypatch, rc, out, want):
    seen = []
    monkeypatch.setattr(ki, "run", lambda argv, **k: seen.append(argv) or SimpleNamespace(
        returncode=rc, stdout=out, stderr=""))
    assert ki.schedule_check() == want
    assert Path(seen[0][1]).is_file() and seen[0][2:] == ["--ensure-cron", "--apply"]


@pytest.mark.parametrize("sched,rc", [((True, "added: x"), 0), ((False, "error: no"), 1)])
def test_apply_start_ends_with_the_check_scheduled_or_says_so(monkeypatch, tmp_path, capsys, sched, rc):
    from utils import box_truth as bt
    fp = bt.parse_noc_pubkey(PUB, kind=bt.KIND_JOURNAL).fingerprint
    _script(monkeypatch, [
        ("meshforge-pro", "cat ~/.ssh", PUB + "\nmeshforge-pro\n", 0),
        ("meshforge-pro", "test -f", "ok\n", 0),
        ("meshforge-pro", "test -x", "ok\n", 0),
        ("meshforge-pro", "Linger", "yes\n", 0),
        ("meshforge-lab", "test -f", "ok\n", 0),
        ("meshforge-lab", "id -u", "1000\nwh6gxz adm\n", 0),
        ("meshforge-lab", "journalctl --header", "CFG Storage=volatile\n"
         "File path: /run/log/journal/m/system.journal\nState: ONLINE\n", 0),
        ("meshforge-lab", "box_truth_grant.py list",
         f"{fp}  journal journal:meshforge-pro  reads audited in x  [authorized_keys:1]\n", 0),
        ("meshforge-pro", "daemon-reload", "ok\n", 0),
        ("meshforge-pro", "id >/dev/null", "rc=126\n", 0),
        ("meshforge-pro", "after-cursor", "x", 0),
        ("meshforge-pro", "enable --now", "active\n", 0),
    ])
    monkeypatch.setattr(ki, "put", lambda *a, **k: True)
    monkeypatch.setattr(ki, "resume_check_verdict", lambda out: (3, None))
    monkeypatch.setattr(ki, "get_real_user_home", lambda: tmp_path)
    monkeypatch.setattr(ki, "schedule_check", lambda: sched)
    assert ki.main(["--box", "meshforge-lab", "--apply", "--start"]) == rc
    out = capsys.readouterr()
    assert sched[1] in (out.out if rc == 0 else out.err)
